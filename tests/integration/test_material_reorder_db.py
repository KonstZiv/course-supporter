"""Moving a material among the materials of its node, over the real app.

* ``POST /documents/{id}/reorder`` counts every material that is not deleted and
  leaves them numbered 0, 1, 2, …; nothing else of the course changes, nothing
  is processed again and nothing is queued.
* The author's tree, the node's list and the student's tree show one order.
* Two reorders at once run one after the other; a material held by its
  processing gives 409 at once instead of a request that hangs.
* A node with a deleted sibling is reordered too.

Requires ``docker compose up -d`` (PostgreSQL); run with ``--run-db``.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.auth.student_session import issue_session_token
from course_supporter.storage import authored_document_repository
from course_supporter.storage.content_hash import ContentHashService
from course_supporter.storage.document_summary_repository import (
    DocumentSummaryRepository,
)
from course_supporter.storage.orm import (
    AuthoredDocument,
    CourseNode,
    HomeworkSubmission,
    Job,
    NodeSummaryRaw,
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


@dataclass
class Course:
    """The app as author A, whose materials the tests add by a short name."""

    client: AsyncClient
    world: World
    sessions: Sessions
    arq: FakeArq
    ids: dict[str, uuid.UUID] = field(default_factory=dict)

    async def add(
        self,
        name: str,
        order: int,
        *,
        node: uuid.UUID | None = None,
        root: uuid.UUID | None = None,
        **fields: Any,
    ) -> uuid.UUID:
        """A text material straight in the database; its file name is its name."""
        values: dict[str, Any] = {
            "source_type": "text",
            "source_url": f"https://example.test/{name}.md",
            "filename": name,
            "language": "ukr",
        }
        async with self.sessions() as session:
            document = AuthoredDocument(
                course_node_id=node or self.world.course,
                course_root_id=root or self.world.course,
                order=order,
                **(values | fields),
            )
            session.add(document)
            await session.commit()
        self.ids[name] = document.id
        return document.id

    async def add_abc(self) -> None:
        for order, name in enumerate("abc"):
            await self.add(name, order)

    async def move(self, name: str, order: int) -> Response:
        return await self.client.post(
            f"/api/v1/documents/{self.ids[name]}/reorder", json={"order": order}
        )

    async def numbers(self, node: uuid.UUID | None = None) -> dict[str, int]:
        """The stored ``order`` of the node's materials that are not deleted."""
        async with self.sessions() as session:
            rows = await session.execute(
                select(AuthoredDocument.filename, AuthoredDocument.order).where(
                    AuthoredDocument.course_node_id == (node or self.world.course),
                    AuthoredDocument.deleted_at.is_(None),
                )
            )
            return {str(name): order for name, order in rows}

    async def read(self, path: str, **kwargs: Any) -> Any:
        resp = await self.client.get(f"/api/v1{path}", **kwargs)
        assert resp.status_code == 200, resp.text
        return resp.json()

    async def tree(self) -> list[str]:
        """The author's tree, in the order of the answer."""
        node = await self.read(f"/nodes/{self.world.course}/detail")
        return [d["filename"] for d in node["authored_documents"]]

    async def listed(self) -> list[str]:
        """The node's list of materials, in the order of the answer."""
        documents = await self.read(f"/nodes/{self.world.course}/documents")
        return [d["filename"] for d in documents]

    async def enroll(self) -> uuid.UUID:
        student = await add_login(self.sessions, self.world.tenant_a, "s", email=None)
        async with self.sessions() as session:
            session.add(
                StudentEnrollment(student_id=student, course_node_id=self.world.course)
            )
            await session.commit()
        return student

    async def student_tree(self, student: uuid.UUID) -> list[str]:
        token = issue_session_token(
            student_id=student, tenant_id=self.world.tenant_a, session_version=0
        )
        tree = await self.read(
            f"/portal/courses/{self.world.course}/materials", headers=auth(token)
        )
        names = {str(document): name for name, document in self.ids.items()}
        return [names[d["id"]] for d in tree["documents"]]


@pytest.fixture()
async def course(session_factory: Sessions) -> AsyncIterator[Course]:
    world = await make_world(session_factory)
    async with session_factory() as session:
        # The app always numbers a node; its tree is not read without.
        (await session.get_one(CourseNode, world.child)).order = 0
        await session.commit()
    arq = FakeArq()
    async with app_client(world, session_factory, arq) as client:
        yield Course(client, world, session_factory, arq)
    for tenant in (world.tenant_a, world.tenant_b):
        await drop_work_of_tenant(session_factory, tenant)
    await drop_world(session_factory, world)


async def _rows(sessions: Sessions, model: Any, *where: Any) -> list[dict[str, Any]]:
    """Whole rows, every column, for comparing before and after."""
    async with sessions() as session:
        found = await session.execute(
            select(*model.__table__.columns).where(*where).order_by(model.id)
        )
        return [dict(row) for row in found.mappings()]


# ── The new place ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("name", "place", "after"),
    [
        ("c", 0, "cab"),
        ("a", 1, "bac"),
        ("a", 2, "bca"),
        ("b", 1, "abc"),
        ("a", 99, "bca"),
        ("a", 10**30, "bca"),
    ],
    ids=["up", "down-one", "down-to-the-end", "same-place", "past-the-end", "huge"],
)
async def test_a_material_takes_its_new_place(
    course: Course, name: str, place: int, after: str
) -> None:
    await course.add_abc()

    resp = await course.move(name, place)

    assert resp.status_code == 200, resp.text
    assert resp.json()["id"] == str(course.ids[name])
    assert resp.json()["order"] == after.index(name)
    assert await course.numbers() == {n: i for i, n in enumerate(after)}
    assert await course.tree() == list(after)
    assert await course.listed() == list(after)


async def test_a_negative_place_is_422(course: Course) -> None:
    await course.add_abc()
    assert (await course.move("c", -1)).status_code == 422
    assert await course.numbers() == {"a": 0, "b": 1, "c": 2}


async def test_the_answer_is_that_of_a_patch(course: Course) -> None:
    """The material with its summary's title, as ``PATCH`` gives it."""
    await course.add_abc()
    async with course.sessions() as session:
        await DocumentSummaryRepository(session).create(
            authored_document_id=course.ids["c"],
            title="Вступ до функцій",
            description="Що таке функція.",
            main_concepts=[],
            secondary_concepts=[],
            content_char_count=10,
        )
        await session.commit()

    moved = (await course.move("c", 0)).json()
    patched = await course.client.patch(
        f"/api/v1/documents/{course.ids['c']}", json={"material_role": "educational"}
    )

    assert patched.status_code == 200, patched.text
    assert moved == patched.json()
    assert "Вступ до функцій" in moved.values()


async def test_a_deleted_material_takes_no_place(course: Course) -> None:
    await course.add("a", 0)
    await course.add("b", 1, deleted_at=_NOW)
    await course.add("c", 2)
    deleted = AuthoredDocument.id == course.ids["b"]
    before = await _rows(course.sessions, AuthoredDocument, deleted)

    assert (await course.move("c", 0)).status_code == 200
    assert await course.numbers() == {"c": 0, "a": 1}
    assert (await course.move("c", 1)).status_code == 200
    assert await course.numbers() == {"a": 0, "c": 1}

    assert await _rows(course.sessions, AuthoredDocument, deleted) == before


async def test_gaps_and_equal_numbers_are_mended(course: Course) -> None:
    """Equal numbers stand as they are shown: the older one first."""
    await course.add("late", 5, created_at=_NOW.replace(hour=13))
    await course.add("early", 5, created_at=_NOW)
    await course.add("first", 2)
    await course.add("last", 40)
    assert await course.tree() == ["first", "early", "late", "last"]

    assert (await course.move("last", 1)).status_code == 200

    assert await course.numbers() == {"first": 0, "last": 1, "early": 2, "late": 3}


# ── One order for every reader ──────────────────────────────────────────────


async def test_every_kind_of_material_has_a_place_and_one_order(
    course: Course,
) -> None:
    """The author's places count what the student does not see; what the student
    does see stands in the same order."""
    async with course.sessions() as session:
        job = Job(
            tenant_id=course.world.tenant_a,
            course_node_id=course.world.course,
            job_type="document_processing",
            status="active",
        )
        session.add(job)
        await session.commit()
    await course.add("video", 0)
    await course.add("method", 1, material_role="methodological")
    await course.add("failed", 2, error_message="no text")
    await course.add("processing", 3, job_id=job.id, pending_since=_NOW)
    await course.add(
        "draft", 4, source_type="test_object", task_type="test", title="Тест"
    )
    await course.add("task", 5, task_type="task")
    await course.add("new", 6)
    student = await course.enroll()

    order = ["video", "method", "failed", "processing", "draft", "task", "new"]
    for name in ("new", "method", "failed", "processing", "draft"):
        assert (await course.move(name, 1)).status_code == 200, name
        order.remove(name)
        order.insert(1, name)
        assert await course.numbers() == {n: i for i, n in enumerate(order)}

    assert order == ["video", "draft", "processing", "failed", "method", "new", "task"]
    assert await course.tree() == order
    assert await course.listed() == order
    assert await course.student_tree(student) == ["video", "new", "task"]


async def test_equal_numbers_of_one_moment_stand_by_id(course: Course) -> None:
    ids = sorted(uuid.uuid4() for _ in range(6))
    for n in (3, 0, 5, 1, 4, 2):
        await course.add(f"m{n}", 0, id=ids[n], created_at=_NOW)
    student = await course.enroll()

    expected = [f"m{n}" for n in range(6)]
    assert await course.tree() == expected
    assert await course.listed() == expected
    assert await course.student_tree(student) == expected


async def test_the_list_of_a_node_leaves_out_deleted_materials(course: Course) -> None:
    await course.add("a", 0)
    await course.add("b", 1, deleted_at=_NOW)
    assert await course.listed() == ["a"]


# ── What a reorder does not touch ───────────────────────────────────────────


async def test_nothing_is_recomputed_or_queued(course: Course) -> None:
    """The node's hash is the one its summary was made from, before and after,
    even computed anew: the order is no part of it."""
    await course.add_abc()

    async def compute_hash() -> str:
        async with course.sessions() as session:
            document = await session.get_one(AuthoredDocument, course.ids["a"])
            await ContentHashService(session).invalidate_up(document)
            await session.commit()
            node = await session.get_one(CourseNode, course.world.course)
            assert node.content_hash
            return node.content_hash

    made_from = await compute_hash()
    async with course.sessions() as session:
        session.add(
            NodeSummaryRaw(
                course_node_id=course.world.course, source_content_hash=made_from
            )
        )
        await session.commit()
    of_course = AuthoredDocument.course_node_id == course.world.course
    before = await _rows(course.sessions, AuthoredDocument, of_course)
    nodes = await _rows(
        course.sessions, CourseNode, CourseNode.tenant_id == course.world.tenant_a
    )

    assert (await course.move("c", 0)).status_code == 200

    node = await course.read(f"/nodes/{course.world.course}/detail")
    assert (node["summary_status"], node["materials_changed"]) == ("draft", False)
    assert nodes == await _rows(
        course.sessions, CourseNode, CourseNode.tenant_id == course.world.tenant_a
    )
    after = await _rows(course.sessions, AuthoredDocument, of_course)
    changed = {
        key
        for old, new in zip(before, after, strict=True)
        for key in old
        if old[key] != new[key]
    }
    assert changed == {"order", "updated_at"}
    assert course.arq.calls == []
    async with course.sessions() as session:
        jobs = await session.scalar(
            select(func.count()).where(Job.tenant_id == course.world.tenant_a)
        )
    assert jobs == 0
    assert await compute_hash() == made_from


async def test_a_submission_and_its_grade_stay(course: Course) -> None:
    await course.add_abc()
    task = await course.add("task", 3, task_type="task")
    student = await course.enroll()
    async with course.sessions() as session:
        session.add(
            HomeworkSubmission(
                tenant_id=course.world.tenant_a,
                student_id=student,
                course_node_id=course.world.course,
                node_id=course.world.course,
                authored_document_id=task,
                file_url="s3://bucket/homework/work.py",
                file_type="text/plain",
                delivery_mode="in_app",
                status="completed",
                review_markdown="# Review",
                score=87,
            )
        )
        await session.commit()
    of_tenant = HomeworkSubmission.tenant_id == course.world.tenant_a
    before = await _rows(course.sessions, HomeworkSubmission, of_tenant)
    assert [row["score"] for row in before] == [87]

    assert (await course.move("task", 0)).status_code == 200

    assert await _rows(course.sessions, HomeworkSubmission, of_tenant) == before


async def test_other_nodes_and_authors_stay(course: Course) -> None:
    await course.add_abc()
    world = course.world
    for name, order in (("x", 3), ("y", 7)):
        await course.add(name, order, node=world.child)
        await course.add(f"{name}-b", order, node=world.course_b, root=world.course_b)
    others = AuthoredDocument.course_node_id.in_([world.child, world.course_b])
    before = await _rows(course.sessions, AuthoredDocument, others)
    assert len(before) == 4

    assert (await course.move("c", 0)).status_code == 200

    assert await _rows(course.sessions, AuthoredDocument, others) == before


async def test_a_foreign_unknown_or_deleted_material_is_one_404(
    course: Course,
) -> None:
    await course.add("a", 0)
    await course.add("deleted", 1, deleted_at=_NOW)
    course_b = course.world.course_b
    await course.add("foreign", 4, node=course_b, root=course_b)
    course.ids["unknown"] = uuid.uuid4()

    answers = [await course.move(n, 0) for n in ("foreign", "unknown", "deleted")]

    assert [a.status_code for a in answers] == [404] * 3
    assert len({a.text for a in answers}) == 1
    assert await course.numbers(course_b) == {"foreign": 4}


# ── At the same time ────────────────────────────────────────────────────────


async def test_reorders_at_once_leave_whole_numbers(course: Course) -> None:
    names = "abcdefgh"
    for order, name in enumerate(names):
        await course.add(name, order)

    answers = await asyncio.gather(
        *(course.move(name, place) for place, name in enumerate(reversed(names)))
    )

    assert [a.status_code for a in answers] == [200] * len(names)
    assert sorted((await course.numbers()).values()) == list(range(len(names)))


async def test_a_second_reorder_waits_for_the_first(course: Course) -> None:
    """It numbers what the first left, not what it read before the wait: ``c``
    was last then, and is last again only if its row is read anew."""
    await course.add_abc()
    async with course.sessions() as first:
        await first.execute(
            select(CourseNode.id)
            .where(CourseNode.id == course.world.course)
            .with_for_update()
        )
        second = asyncio.create_task(course.move("c", 2))
        done, _ = await asyncio.wait([second], timeout=0.3)
        assert not done
        for order, name in enumerate("cab"):
            (await first.get_one(AuthoredDocument, course.ids[name])).order = order
        await first.commit()
    assert (await second).status_code == 200
    assert await course.numbers() == {"a": 0, "b": 1, "c": 2}


@pytest.mark.parametrize("held", ["material", "node"])
async def test_a_long_write_is_409_and_nothing_changes(
    course: Course, held: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The end of a processing may hold these rows while slides are uploaded."""
    monkeypatch.setattr(
        authored_document_repository, "REORDER_LOCK_TIMEOUT", "100ms", raising=False
    )
    await course.add_abc()
    lock = (
        select(AuthoredDocument.id).where(AuthoredDocument.id == course.ids["b"])
        if held == "material"
        else select(CourseNode.id).where(CourseNode.id == course.world.course)
    )
    async with course.sessions() as processing:
        await processing.execute(lock.with_for_update())
        async with asyncio.timeout(10):
            busy = await course.move("c", 0)
        assert busy.status_code == 409, busy.text
        assert busy.json()["detail"]["code"] == "MATERIALS_BUSY"
        await processing.rollback()
    assert await course.numbers() == {"a": 0, "b": 1, "c": 2}
    assert (await course.move("c", 0)).status_code == 200


# ── Reordering nodes ────────────────────────────────────────────────────────


async def test_nodes_with_a_deleted_sibling_are_reordered(course: Course) -> None:
    root, tenant = course.world.course, course.world.tenant_a
    async with course.sessions() as session:
        gone = CourseNode(
            tenant_id=tenant, parent_id=root, title="b", order=1, deleted_at=_NOW
        )
        last = CourseNode(tenant_id=tenant, parent_id=root, title="c", order=2)
        session.add_all([gone, last])
        await session.commit()

    resp = await course.client.post(
        f"/api/v1/nodes/{last.id}/reorder", json={"order": 0}
    )

    assert resp.status_code == 200, resp.text
    rows = await _rows(course.sessions, CourseNode, CourseNode.parent_id == root)
    assert {row["id"]: row["order"] for row in rows} == {
        last.id: 0,
        course.world.child: 1,
        gone.id: 1,
    }


async def test_a_deleted_node_is_not_reordered(course: Course) -> None:
    async with course.sessions() as session:
        gone = CourseNode(
            tenant_id=course.world.tenant_a,
            parent_id=course.world.course,
            title="b",
            order=1,
            deleted_at=_NOW,
        )
        session.add(gone)
        await session.commit()
    resp = await course.client.post(
        f"/api/v1/nodes/{gone.id}/reorder", json={"order": 0}
    )
    assert resp.status_code == 422, resp.text
