"""Which materials a student has opened, over the real app and database.

* ``GET /portal/materials/{id}`` records the first opening, once: opened again,
  or ten times at once, the row and its time are the same; a 404 leaves none,
  and neither does an answer that failed on the way.
* A database that refuses the record costs the student nothing but the mark.
* An opening, a reorder and a material's processing do not wait for each other,
  and an account being deleted holds nobody up and is left without a trace; a
  material deleted from the database takes its openings with it.
* The course tree marks the student's own openings for one query, however many
  materials there are; the author is told nothing.

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest
from botocore.exceptions import NoCredentialsError
from httpx import AsyncClient, Response
from sqlalchemy import delete, event, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from course_supporter.api.app import app
from course_supporter.api.deps import get_s3_client
from course_supporter.auth.student_session import issue_session_token
from course_supporter.storage.authored_document_repository import (
    AuthoredDocumentRepository,
)
from course_supporter.storage.content_hash import ContentHashService
from course_supporter.storage.material_opening_repository import (
    MaterialOpeningRepository,
)
from course_supporter.storage.orm import (
    AuthoredDocument,
    CourseNode,
    Job,
    Student,
    StudentEnrollment,
)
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

_NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
_BUCKET = "s3://bucket/"
_AT_ONCE = 10
"""Seconds an action that waits for nobody may take, with a wide margin."""


class _Storage:
    """Signs a link to an object of the bucket; anything else is an outer link."""

    def extract_key(self, url: str) -> str | None:
        return url.removeprefix(_BUCKET) if url.startswith(_BUCKET) else None

    async def generate_presigned_get_url(self, key: str, **_: Any) -> str:
        return f"https://files.test/{key}"


class _StorageThatSignsNothing(_Storage):
    """Fails the way the client does when it has nothing to sign a link with."""

    async def generate_presigned_get_url(self, key: str, **_: Any) -> str:
        raise NoCredentialsError


@dataclass
class Course:
    """Author A's course over the app, with two students enrolled in it."""

    client: AsyncClient
    world: World
    sessions: Sessions
    student: uuid.UUID
    classmate: uuid.UUID

    async def add(self, **fields: Any) -> uuid.UUID:
        """A material straight in the database; an uploaded text by default."""
        values: dict[str, Any] = {
            "course_node_id": self.world.course,
            "course_root_id": self.world.course,
            "source_type": "text",
            "source_url": f"{_BUCKET}lecture-of-petrenko.md",
            "filename": "lecture-of-petrenko.md",
            "title": "Лекція Петренка",
            "language": "ukr",
        }
        async with self.sessions() as session:
            document = AuthoredDocument(**(values | fields))
            session.add(document)
            await session.commit()
            return document.id

    async def _get(self, path: str, student: uuid.UUID | None) -> Response:
        token = issue_session_token(
            student_id=student or self.student,
            tenant_id=self.world.tenant_a,
            session_version=0,
        )
        async with asyncio.timeout(_AT_ONCE):
            return await self.client.get(f"/api/v1/portal{path}", headers=auth(token))

    async def open(
        self, material: uuid.UUID, student: uuid.UUID | None = None
    ) -> Response:
        return await self._get(f"/materials/{material}", student)

    async def tree(
        self, student: uuid.UUID | None = None
    ) -> dict[uuid.UUID, dict[str, Any]]:
        """The items of the student's course tree, the child section's too."""
        answer = await self._get(f"/courses/{self.world.course}/materials", student)
        assert answer.status_code == 200, answer.text
        root = answer.json()
        return {
            uuid.UUID(item["id"]): item
            for node in (root, *root["children"])
            for item in node["documents"]
        }

    async def opened(self, student: uuid.UUID | None = None) -> set[uuid.UUID]:
        """What the tree marks as opened."""
        tree = await self.tree(student)
        return {document for document, item in tree.items() if item["opened"]}

    async def rows(self) -> dict[tuple[uuid.UUID, uuid.UUID], datetime]:
        """The openings of the two students."""
        async with self.sessions() as session:
            found = await session.execute(
                text(
                    "SELECT student_id, authored_document_id, first_opened_at "
                    "FROM material_openings WHERE student_id = ANY(:students)"
                ),
                {"students": [self.student, self.classmate]},
            )
            return {(s, d): at for s, d, at in found}


@pytest.fixture()
async def course(session_factory: Sessions) -> AsyncIterator[Course]:
    world = await make_world(session_factory)
    student, classmate = [
        await add_login(session_factory, world.tenant_a, login, email=None)
        for login in ("s", "classmate")
    ]
    async with session_factory() as session:
        # The app always numbers a node; its tree is not read without.
        (await session.get_one(CourseNode, world.child)).order = 0
        session.add_all(
            StudentEnrollment(student_id=one, course_node_id=world.course)
            for one in (student, classmate)
        )
        await session.commit()
    async with app_client(world, session_factory, FakeArq()) as client:
        app.dependency_overrides[get_s3_client] = _Storage
        yield Course(client, world, session_factory, student, classmate)
    for tenant in (world.tenant_a, world.tenant_b):
        await drop_work_of_tenant(session_factory, tenant)
    await drop_world(session_factory, world)


# ── The first opening ───────────────────────────────────────────────────────

_KINDS: dict[str, dict[str, Any]] = {
    "file": {},
    "video": {"source_type": "video", "source_url": f"{_BUCKET}v.mp4"},
    "youtube": {"source_type": "video", "source_url": "https://youtu.be/abc"},
    "code": {
        "source_type": "code",
        "source_url": f"{_BUCKET}a.py",
        "filename": "a.py",
        "file_roles": {"decision": {}},
    },
    "slides": {"source_type": "presentation", "slide_keys": ["1.webp", "2.webp"]},
    "task": {"task_type": "task"},
}


@pytest.mark.parametrize("fields", _KINDS.values(), ids=_KINDS)
async def test_the_first_opening_is_recorded(
    course: Course, fields: dict[str, Any]
) -> None:
    material, other = await course.add(**fields), await course.add(**fields)
    async with course.sessions() as session:
        before = await session.scalar(select(func.clock_timestamp()))

    assert (await course.open(material)).status_code == 200

    async with course.sessions() as session:
        after = await session.scalar(select(func.clock_timestamp()))
    [(pair, at)] = (await course.rows()).items()
    assert pair == (course.student, material)
    assert before is not None and after is not None
    assert before <= at <= after
    assert await course.opened() == {material}
    assert other in await course.tree()


async def test_ten_openings_leave_the_first_ones_row(course: Course) -> None:
    material = await course.add()
    answers = await asyncio.gather(*(course.open(material) for _ in range(5)))
    first = await course.rows()
    assert set(first) == {(course.student, material)}

    answers += await asyncio.gather(*(course.open(material) for _ in range(4)))
    answers.append(await course.open(material))

    assert [a.status_code for a in answers] == [200] * 10
    assert len({a.text for a in answers}) == 1
    assert await course.rows() == first


async def test_a_404_leaves_no_row(course: Course) -> None:
    world = course.world
    async with course.sessions() as session:
        job = Job(
            tenant_id=world.tenant_a,
            course_node_id=world.course,
            job_type="document_processing",
            status="active",
        )
        session.add(job)
        await session.commit()
    test: dict[str, Any] = {"source_type": "test_object", "source_url": "test-object:"}
    refused: dict[str, dict[str, Any]] = {
        "another author's": {
            "course_node_id": world.course_b,
            "course_root_id": world.course_b,
        },
        "not enrolled": {
            "course_node_id": world.other_course,
            "course_root_id": world.other_course,
        },
        "methodological": {"material_role": "methodological"},
        "failed": {"error_message": "no text"},
        "in processing": {"job_id": job.id, "pending_since": _NOW},
        "deleted": {"deleted_at": _NOW},
        "a written test": {**test, "task_type": "test"},
    }
    materials = {name: await course.add(**fields) for name, fields in refused.items()}
    materials["unknown"] = uuid.uuid4()

    answers = {name: await course.open(one) for name, one in materials.items()}

    assert {n: a.status_code for n, a in answers.items()} == dict.fromkeys(
        materials, 404
    )
    assert await course.rows() == {}
    assert await course.opened() == set()


@pytest.mark.parametrize("kind", ["file", "code", "slides"])
async def test_an_answer_that_failed_leaves_no_row(course: Course, kind: str) -> None:
    """The student was given no link, so they have not opened the material."""
    material = await course.add(**_KINDS[kind])
    app.dependency_overrides[get_s3_client] = _StorageThatSignsNothing

    with pytest.raises(NoCredentialsError):
        await course.open(material)

    assert await course.rows() == {}
    app.dependency_overrides[get_s3_client] = _Storage
    assert (await course.open(material)).status_code == 200
    assert set(await course.rows()) == {(course.student, material)}


# ── The mark never costs the material ───────────────────────────────────────


@contextmanager
def _statements(
    sessions: Sessions, *, broken: str | None = None
) -> Iterator[list[str]]:
    """The statements sent meanwhile; one that starts with ``broken`` reaches the
    database with a table it does not have."""
    seen: list[str] = []

    def listen(
        _conn: Any, _cursor: Any, statement: str, params: Any, *_: Any
    ) -> tuple[str, Any]:
        seen.append(statement)
        if broken is not None and statement.startswith(broken):
            statement = statement.replace("material_openings", "no_such_table")
        return statement, params

    engine = sessions.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", listen, retval=True)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", listen)


async def test_a_refused_record_does_not_take_the_material_away(
    course: Course,
) -> None:
    material = await course.add()
    given = await course.open(material, course.classmate)
    before = await course.rows()

    with (
        _statements(course.sessions, broken="INSERT INTO material_openings") as sent,
        capture_logs() as logs,
    ):
        answer = await course.open(material)

    assert [s for s in sent if "material_openings" in s], "the record was tried"
    assert (answer.status_code, answer.json()) == (200, given.json())
    [warning] = [entry for entry in logs if entry["log_level"] == "warning"]
    assert warning == {
        "event": "material_opening_not_recorded",
        "log_level": "warning",
        "authored_document_id": str(material),
        "error": "ProgrammingError",
    }
    assert await course.rows() == before

    assert (await course.open(material)).status_code == 200
    assert (course.student, material) in await course.rows()


# ── Beside the others that write these rows ─────────────────────────────────


async def _process(session: AsyncSession, material: uuid.UUID) -> None:
    """What a processing writes to the material at its end, up to the commit:
    the locks of the row, its hash and its course's, its new state."""
    documents = AuthoredDocumentRepository(session)
    assert await documents.lock_live(material)
    document = await session.get_one(AuthoredDocument, material)
    document.raw_hash = uuid.uuid4().hex * 2
    await ContentHashService(session).invalidate_up(document)
    await documents.set_text_copy_key(material, text_copy_key="copy.md")
    await documents.complete_processing(material)


async def _reorder(session: AsyncSession, material: uuid.UUID) -> None:
    """A reorder of the material's node, up to the commit."""
    document = await session.get_one(AuthoredDocument, material)
    assert await AuthoredDocumentRepository(session).reorder(document, new_order=0)


@pytest.mark.parametrize("write", [_reorder, _process])
async def test_an_opening_does_not_wait_for_a_write_to_the_material(
    course: Course, write: Any
) -> None:
    await course.add(order=0)
    material = await course.add(order=1)
    async with course.sessions() as writer:
        await write(writer, material)

        assert (await course.open(material)).status_code == 200
        assert set(await course.rows()) == {(course.student, material)}

        await writer.commit()
    assert await course.opened() == {material}


@pytest.mark.parametrize("write", [_reorder, _process])
async def test_a_write_to_the_material_does_not_wait_for_an_opening(
    course: Course, write: Any
) -> None:
    await course.add(order=0)
    material = await course.add(order=1)
    async with course.sessions() as opening, course.sessions() as writer:
        await MaterialOpeningRepository(opening).record(
            student_id=course.student, authored_document_id=material
        )
        async with asyncio.timeout(_AT_ONCE):
            await write(writer, material)
            await writer.commit()
        await opening.commit()
    assert set(await course.rows()) == {(course.student, material)}


async def test_openings_and_reorders_at_once(course: Course) -> None:
    """No reorder is refused as busy: 409 is for a material being written."""
    materials = [await course.add(order=n) for n in range(6)]

    async def move(material: uuid.UUID) -> Response:
        return await course.client.post(
            f"/api/v1/documents/{material}/reorder", json={"order": 0}
        )

    answers = await asyncio.gather(
        *(move(material) for material in materials),
        *(course.open(material) for material in materials),
        *(course.open(material, course.classmate) for material in materials),
    )

    assert [a.status_code for a in answers] == [200] * 18
    assert await course.opened() == await course.opened(course.classmate)
    assert await course.opened() == set(materials)


async def test_an_account_being_deleted_holds_nobody_up_and_keeps_no_trace(
    course: Course,
) -> None:
    """The deletion holds the student's row while it copies their files."""
    material = await course.add()
    async with course.sessions() as deletion:
        await deletion.get_one(Student, course.student, with_for_update=True)
        assert (await course.open(material)).status_code == 200
        await deletion.execute(
            update(Student).where(Student.id == course.student).values(deleted_at=_NOW)
        )
        await deletion.commit()
    # A request let in before that commit reaches its record after it.
    async with course.sessions() as late:
        await MaterialOpeningRepository(late).record(
            student_id=course.student, authored_document_id=material
        )
        await late.commit()
    assert await course.rows() == {}


async def test_a_material_gone_from_the_database_takes_its_openings(
    course: Course,
) -> None:
    gone, kept = await course.add(), await course.add()
    students = (course.student, course.classmate)
    for material in (gone, kept):
        for student in students:
            assert (await course.open(material, student)).status_code == 200

    async with course.sessions() as session:
        await session.execute(
            delete(AuthoredDocument).where(AuthoredDocument.id == gone)
        )
        await session.commit()

    assert set(await course.rows()) == {(student, kept) for student in students}


# ── The course tree ─────────────────────────────────────────────────────────


async def test_the_tree_marks_ones_own_openings_only(course: Course) -> None:
    read, task, unread = [
        await course.add(),
        await course.add(task_type="task"),
        await course.add(),
    ]
    deep = await course.add(course_node_id=course.world.child)
    assert await course.opened() == set()

    for material in (read, task, deep):
        await course.open(material)
    await course.open(unread, course.classmate)

    assert await course.opened() == {read, task, deep}
    assert await course.opened(course.classmate) == {unread}


async def test_the_author_is_told_nothing(course: Course) -> None:
    material = await course.add()

    async def read() -> list[str]:
        paths = (
            f"/nodes/{course.world.course}/detail",
            f"/nodes/{course.world.course}/documents",
            f"/documents/{material}",
        )
        answers = [await course.client.get(f"/api/v1{path}") for path in paths]
        assert [a.status_code for a in answers] == [200] * len(paths)
        return [a.text for a in answers]

    before = await read()
    await course.open(material)
    assert await read() == before
    assert "opened" not in "".join(before)


async def test_the_mark_costs_the_tree_one_query(course: Course) -> None:
    async def add(count: int) -> None:
        for _ in range(count):
            await course.open(await course.add())
            await course.add(task_type="task")

    await add(3)
    with _statements(course.sessions) as small:
        assert len(await course.tree()) == 6
    await add(27)
    with _statements(course.sessions) as large:
        assert len(await course.tree()) == 60

    assert len(small) == len(large)
    assert len([s for s in large if "material_openings" in s]) == 1
