"""What a material is for: its author's code, over the real app and database.

* ``PATCH /documents/{id}`` writes, changes and takes off the code; every answer
  that shows the author a material's name shows it, and so does the student's
  course tree — of a task too, where it tells one homework from another.
* Any material takes any code, a test written in the system too; an unknown code
  is refused by the request's schema, and by the database past the application.
* The code is no part of what a material teaches: nothing is recomputed, nothing
  is queued, and a reviewed work stays in force.
* The migration goes down and up over the rows of a live course.

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from httpx import AsyncClient, Response
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.api.app import app
from course_supporter.api.deps import get_s3_client
from course_supporter.auth.student_session import issue_session_token
from course_supporter.config import get_settings
from course_supporter.homework.attempt_ledger import record_attempt
from course_supporter.homework.doors import DoorReading
from course_supporter.homework.path_config import ServedBy
from course_supporter.homework.test_object import (
    DraftBody,
    DraftOption,
    DraftQuestion,
    published_form,
    version_digests,
)
from course_supporter.models.source import MaterialPurpose
from course_supporter.storage.content_hash import ContentHashService
from course_supporter.storage.orm import (
    AuthoredDocument,
    Base,
    CourseNode,
    HomeworkSubmission,
    Job,
    StudentEnrollment,
)
from course_supporter.storage.test_object_repository import TestObjectRepository
from tests._helpers.open_courses import (
    FakeArq,
    World,
    add_login,
    app_client,
    auth,
    drop_world,
    make_world,
)
from tests._helpers.work_cleanup import drop_work_of_tenant

pytestmark = pytest.mark.requires_db

type Sessions = async_sessionmaker[AsyncSession]

REVISION = "material_purpose_and_opened"
BELOW = "authored_text_copy_key"

# Spelled out: the portal has words for exactly these.
CODES = (
    "lecture_video",
    "short_test",
    "slides",
    "notes",
    "lesson_test",
    "homework",
    "extra_homework",
    "task_data",
)

_NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


@dataclass
class Course:
    """Author A's course over the app, and a student enrolled in it."""

    client: AsyncClient
    world: World
    sessions: Sessions
    arq: FakeArq
    student: uuid.UUID

    async def add(self, **fields: Any) -> uuid.UUID:
        """A material straight in the database; a text unless said otherwise."""
        values: dict[str, Any] = {
            "course_node_id": self.world.course,
            "course_root_id": self.world.course,
            "source_type": "text",
            "source_url": "https://example.test/a.md",
            "filename": "a.md",
            "language": "ukr",
        }
        async with self.sessions() as session:
            document = AuthoredDocument(**(values | fields))
            session.add(document)
            await session.commit()
            return document.id

    async def publish(self, test: uuid.UUID) -> None:
        """A first version of a written test: a student sees no test without one."""
        options = (
            DraftOption(text="так", correct=True),
            DraftOption(text="ні", correct=False),
        )
        question = DraftQuestion(text="Питання?", options=options)
        body = published_form(
            DraftBody(pass_threshold=None, questions=(question,)), "ukr"
        )
        digests = version_digests(body, "ukr")
        async with self.sessions() as session:
            await TestObjectRepository(session).publish(
                test,
                language="ukr",
                body=body.to_jsonb(),
                content_digest=digests.content_digest,
                answers_digest=digests.answers_digest,
                publication_digest=digests.publication_digest,
            )
            await session.commit()

    async def patch(self, document: uuid.UUID, **body: Any) -> Response:
        return await self.client.patch(f"/api/v1/documents/{document}", json=body)

    async def purpose(self, document: uuid.UUID, code: str | None) -> None:
        answer = await self.patch(document, purpose=code)
        assert answer.status_code == 200, answer.text
        assert answer.json()["purpose"] == code

    async def _get(self, path: str, **kwargs: Any) -> Any:
        answer = await self.client.get(f"/api/v1{path}", **kwargs)
        assert answer.status_code == 200, answer.text
        return answer.json()

    async def shown(self, document: uuid.UUID) -> dict[str, str | None]:
        """The code as every reader of the material is told it."""
        course = self.world.course
        moved = await self.client.post(
            f"/api/v1/documents/{document}/reorder", json={"order": 0}
        )
        assert moved.status_code == 200, moved.text
        token = issue_session_token(
            student_id=self.student, tenant_id=self.world.tenant_a, session_version=0
        )
        detail = await self._get(f"/nodes/{course}/detail")
        listed = await self._get(f"/nodes/{course}/documents")
        tree = await self._get(
            f"/portal/courses/{course}/materials", headers=auth(token)
        )
        found = {
            "tree": detail["authored_documents"],
            "list": listed,
            "one": [await self._get(f"/documents/{document}")],
            "reorder": [moved.json()],
            "portal": tree["documents"],
        }
        return {
            place: next(d["purpose"] for d in documents if d["id"] == str(document))
            for place, documents in found.items()
        }

    async def rows(self, model: type[Base], *where: Any) -> list[dict[str, Any]]:
        """Whole rows, every column, for comparing before and after."""
        async with self.sessions() as session:
            found = await session.execute(
                select(*model.__table__.columns).where(*where).order_by(text("id"))
            )
            return [dict(row) for row in found.mappings()]


@pytest.fixture()
async def course(session_factory: Sessions) -> AsyncIterator[Course]:
    world = await make_world(session_factory)
    async with session_factory() as session:
        # The app always numbers a node; its tree is not read without.
        (await session.get_one(CourseNode, world.child)).order = 0
        await session.commit()
    student = await add_login(session_factory, world.tenant_a, "s", email=None)
    async with session_factory() as session:
        session.add(StudentEnrollment(student_id=student, course_node_id=world.course))
        await session.commit()
    arq = FakeArq()
    async with app_client(world, session_factory, arq) as client:
        # Every material here is a link: nothing is read from the storage.
        app.dependency_overrides[get_s3_client] = lambda: MagicMock()
        yield Course(client, world, session_factory, arq, student)
    for tenant in (world.tenant_a, world.tenant_b):
        await drop_work_of_tenant(session_factory, tenant)
    await drop_world(session_factory, world)


def _all(code: str | None) -> dict[str, str | None]:
    return dict.fromkeys(("tree", "list", "one", "reorder", "portal"), code)


# ── The author's word ───────────────────────────────────────────────────────


@pytest.mark.parametrize("code", CODES)
async def test_a_code_is_written_and_read_everywhere(course: Course, code: str) -> None:
    material, other = await course.add(), await course.add()
    assert await course.shown(material) == _all(None)

    await course.purpose(material, code)

    assert await course.shown(material) == _all(code)
    assert await course.shown(other) == _all(None)


async def test_null_takes_it_off_and_an_absent_field_keeps_it(course: Course) -> None:
    material = await course.add()
    await course.purpose(material, "notes")

    renamed = await course.patch(material, title="Конспект")
    assert (renamed.status_code, renamed.json()["purpose"]) == (200, "notes")
    assert await course.shown(material) == _all("notes")

    await course.purpose(material, "slides")
    await course.purpose(material, None)
    assert await course.shown(material) == _all(None)
    [row] = await course.rows(AuthoredDocument, AuthoredDocument.id == material)
    assert row["title"] == "Конспект"


@pytest.mark.parametrize("wrong", ["lecture", "", "NOTES", " notes", 1, ["notes"]])
async def test_an_unknown_code_is_422_and_changes_nothing(
    course: Course, wrong: Any
) -> None:
    material = await course.add(title="Стара назва")
    await course.purpose(material, "notes")
    of_it = AuthoredDocument.id == material
    before = await course.rows(AuthoredDocument, of_it)

    refused = await course.patch(material, title="Нова назва", purpose=wrong)

    assert refused.status_code == 422, refused.text
    assert await course.rows(AuthoredDocument, of_it) == before


async def test_a_foreign_or_deleted_material_is_404(course: Course) -> None:
    course_b = course.world.course_b
    foreign = await course.add(course_node_id=course_b, course_root_id=course_b)
    deleted = await course.add(deleted_at=_NOW)
    ids = AuthoredDocument.id.in_([foreign, deleted])
    before = await course.rows(AuthoredDocument, ids)

    answers = [
        await course.patch(document, purpose="notes")
        for document in (foreign, deleted, uuid.uuid4())
    ]

    assert [a.status_code for a in answers] == [404] * 3
    assert len({a.text for a in answers}) == 1
    assert await course.rows(AuthoredDocument, ids) == before


async def test_any_kind_of_material_takes_any_code(course: Course) -> None:
    """The kind is not compared, and a test written in the system is no exception."""
    written = await course.add(
        source_type="test_object",
        source_url="test-object:",
        task_type="test",
        title="Т",
    )
    kinds = [
        written,
        await course.add(source_type="presentation"),
        await course.add(task_type="project"),
        await course.add(material_role="methodological"),
        await course.add(error_message="no text"),
    ]
    for material in kinds:
        await course.purpose(material, "notes")
        await course.purpose(material, "lesson_test")


@pytest.mark.parametrize("task_type", ["short_task", "task", "project", "test"])
async def test_the_student_is_told_which_homework_a_task_is(
    course: Course, task_type: str
) -> None:
    """Two tasks of one kind side by side: the code alone tells them apart."""
    fields: dict[str, Any] = {"task_type": task_type, "title": "Завдання"}
    if task_type == "test":
        fields |= {"source_type": "test_object", "source_url": "test-object:"}
    tasks = {
        code: await course.add(**fields) for code in ("homework", "extra_homework")
    }
    for code, task in tasks.items():
        if task_type == "test":
            await course.publish(task)
        await course.purpose(task, code)

    for code, task in tasks.items():
        assert await course.shown(task) == _all(code)


async def test_the_answer_to_a_new_material_and_to_its_retry(course: Course) -> None:
    """A material just added has none; processing it again keeps the one it has."""
    added = await course.client.post(
        f"/api/v1/nodes/{course.world.course}/documents",
        data={"source_type": "web", "source_url": "https://example.com/page"},
    )
    assert added.status_code == 201, added.text
    assert added.json()["purpose"] is None
    material = uuid.UUID(added.json()["id"])
    await course.purpose(material, "extra_homework")

    again = await course.client.post(f"/api/v1/documents/{material}/retry?force=true")

    assert again.status_code == 200, again.text
    assert again.json()["purpose"] == "extra_homework"


# ── What it does not touch ──────────────────────────────────────────────────


async def test_nothing_is_recomputed_queued_or_reviewed_again(course: Course) -> None:
    """The hashes are the ones the works were read against, even computed anew;
    the next attempt meets the same version of the task."""
    task = await course.add(task_type="task")
    tenant = course.world.tenant_a

    async def hashes() -> tuple[str | None, str | None]:
        async with course.sessions() as session:
            document = await session.get_one(AuthoredDocument, task)
            await ContentHashService(session).invalidate_up(document)
            await session.commit()
            node = await session.get_one(CourseNode, course.world.course)
            return document.content_hash, node.content_hash

    async def attempt(status: str) -> uuid.UUID:
        async with course.sessions() as session:
            work = HomeworkSubmission(
                tenant_id=tenant,
                student_id=course.student,
                course_node_id=course.world.course,
                node_id=course.world.course,
                authored_document_id=task,
                file_url="s3://bucket/homework/work.py",
                file_type="text/plain",
                delivery_mode="in_app",
                status=status,
            )
            session.add(work)
            await session.flush()
            record = await record_attempt(
                session,
                work.id,
                DoorReading(text="print(1)\n"),
                served_by=ServedBy.NEW_PATH,
            )
            assert record is not None
            await session.commit()
            return work.id

    computed = await hashes()
    assert all(computed)
    reviewed = await attempt("completed")
    documents = await course.rows(AuthoredDocument, AuthoredDocument.id == task)
    nodes = await course.rows(CourseNode, CourseNode.tenant_id == tenant)
    works = await course.rows(HomeworkSubmission, HomeworkSubmission.id == reviewed)

    await course.purpose(task, "homework")

    [was], [now] = (
        documents,
        await course.rows(AuthoredDocument, AuthoredDocument.id == task),
    )
    assert {k for k in was if was[k] != now[k]} == {"purpose", "updated_at"}
    assert await course.rows(CourseNode, CourseNode.tenant_id == tenant) == nodes
    assert works == await course.rows(
        HomeworkSubmission, HomeworkSubmission.id == reviewed
    )
    assert await hashes() == computed
    assert course.arq.calls == []
    async with course.sessions() as session:
        assert not await session.scalar(
            select(func.count()).where(Job.tenant_id == tenant)
        )
    [second] = await course.rows(
        HomeworkSubmission, HomeworkSubmission.id == await attempt("received")
    )
    assert second["previous_submission_id"] == reviewed
    assert second["attempt_receipt"]["task_version_changed"] is False


# ── The database ────────────────────────────────────────────────────────────


async def test_the_database_refuses_an_unknown_code(course: Course) -> None:
    material = await course.add()
    async with course.sessions() as session:
        write = text("UPDATE authored_documents SET purpose = :code WHERE id = :id")
        for code in (*CODES, None):
            await session.execute(write, {"code": code, "id": material})
        with pytest.raises(IntegrityError, match="ck_authored_documents_purpose"):
            await session.execute(write, {"code": "lecture", "id": material})


def test_the_revision_is_one_step_above_the_text_copy() -> None:
    script = ScriptDirectory.from_config(Config("alembic.ini"))
    revision = script.get_revision(REVISION)
    assert len(script.get_heads()) == 1
    assert revision is not None
    assert revision.down_revision == BELOW


async def test_the_migration_goes_down_and_up_over_live_rows(course: Course) -> None:
    """Up, down and up again: the rows stay, the table is not rewritten, and the
    live comments are the ORM's."""
    material = await course.add(title="Конспект", task_type="task")
    await course.purpose(material, "homework")
    cfg = Config("alembic.ini")
    engine = create_engine(get_settings().database_url)

    async def kept() -> dict[str, Any]:
        """The material without its code, as the code below the revision reads it."""
        async with course.sessions() as session:
            names = [
                column.name
                for column in AuthoredDocument.__table__.columns
                if column.name != "purpose"
            ]
            found = await session.execute(
                select(*(AuthoredDocument.__table__.c[name] for name in names)).where(
                    AuthoredDocument.id == material
                )
            )
            return dict(found.mappings().one())

    def file_of_the_table() -> int:
        with engine.connect() as conn:
            return int(
                conn.execute(
                    text("SELECT pg_relation_filenode('authored_documents')")
                ).scalar_one()
            )

    before, stored_in = await kept(), file_of_the_table()
    try:
        command.downgrade(cfg, BELOW)
        found = inspect(engine)
        assert "material_openings" not in found.get_table_names()
        columns = {c["name"] for c in found.get_columns("authored_documents")}
        assert "purpose" not in columns
        assert await kept() == before

        command.upgrade(cfg, REVISION)
        found = inspect(engine)
        [purpose] = [
            c for c in found.get_columns("authored_documents") if c["name"] == "purpose"
        ]
        assert (purpose["nullable"], purpose["default"]) == (True, None)
        assert purpose["comment"] == AuthoredDocument.__table__.c.purpose.comment
        assert await kept() == before
        assert file_of_the_table() == stored_in
    finally:
        command.upgrade(cfg, "head")
        engine.dispose()
    assert await course.shown(material) == _all(None)
    await course.purpose(material, "homework")


async def test_the_check_names_these_codes_and_no_other(
    session_factory: Sessions,
) -> None:
    async with session_factory() as session:
        definition = await session.scalar(
            text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conname = 'ck_authored_documents_purpose'"
            )
        )
    assert definition is not None
    in_the_database = set(definition.split("'")[1::2])
    assert in_the_database == set(CODES)
    assert in_the_database == {purpose.value for purpose in MaterialPurpose}
