"""A data file of a task: what an author adds for a student's program to read.

Over the real app and database; the storage is the real one where the file
itself matters.

* Added by the upload and by the presigned upload: ready at once, no job, no
  price, named by its file. The checks are "a text, not a program", its own list
  of extensions and 10 MB; an old encoding, hidden characters and phrases of an
  attack are what a lesson may be about, and pass.
* It is not processed, has no task kind, and is no part of what its section
  teaches: the section's summary does not become outdated by it.
* A student sees it under the nearest task before it, or as a step of its own
  when there is none; it is downloaded, never opened in the browser.
* Deleted with its material and with its section.
* The migrated database has every kind the code names.

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpx
import pytest
from httpx import AsyncClient, Response
from sqlalchemy import event, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.api.app import app
from course_supporter.api.deps import get_s3_client
from course_supporter.api.routes._attachment import attachment_disposition
from course_supporter.auth.student_session import issue_session_token
from course_supporter.config import get_settings
from course_supporter.models.source import SourceType
from course_supporter.security.data_files import (
    DATA_FILE_EXTENSIONS,
    DATA_FILE_MAX_BYTES,
)
from course_supporter.storage.content_hash import ContentHashService
from course_supporter.storage.orm import (
    AuthoredDocument,
    CourseNode,
    Job,
    NodeSummaryRaw,
    StudentEnrollment,
)
from course_supporter.storage.orphans import OrphanReport, scan_orphans
from course_supporter.storage.s3 import S3Client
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

EXCEL = "Місто;Населення\r\nКиїв;2900000\r\n".encode("cp1251")
"""What the Ukrainian Excel saves as CSV: no UTF-8, and no language to know it by."""

MB = 1024 * 1024


@dataclass
class Course:
    """Author A's course over the app and the storage, and a student in it."""

    client: AsyncClient
    world: World
    sessions: Sessions
    s3: S3Client
    student: uuid.UUID

    async def upload(
        self,
        content: bytes = EXCEL,
        name: str = "cities.csv",
        *,
        node: uuid.UUID | None = None,
        **form: str,
    ) -> Response:
        """The multipart route."""
        return await self.client.post(
            f"/api/v1/nodes/{node or self.world.course}/documents",
            data={"source_type": "data", **form},
            files={"file": (name, content, "text/csv")},
        )

    async def presign(self, name: str, source_type: str = "data") -> Response:
        return await self.client.post(
            f"/api/v1/nodes/{self.world.course}/documents/upload-url",
            json={
                "filename": name,
                "content_type": "text/csv",
                "source_type": source_type,
            },
        )

    async def confirm(self, key: str, **body: Any) -> Response:
        return await self.client.post(
            f"/api/v1/nodes/{self.world.course}/documents/confirm-upload",
            json={"key": key, "source_type": "data", **body},
        )

    async def presigned(
        self, content: bytes = EXCEL, name: str = "cities.csv", **body: Any
    ) -> Response:
        """The three steps of the presigned route."""
        link = await self.presign(name)
        assert link.status_code == 200, link.text
        async with httpx.AsyncClient(trust_env=False) as storage:
            put = await storage.put(
                link.json()["upload_url"],
                content=content,
                headers={"content-type": "text/csv"},
            )
        assert put.status_code == 200, put.text
        return await self.confirm(link.json()["key"], **body)

    async def add(self, name: str, **fields: Any) -> uuid.UUID:
        """A material straight in the database, in the order of the calls."""
        async with self.sessions() as session:
            place = await session.scalar(select(func.count(AuthoredDocument.id)))
            values: dict[str, Any] = {
                "course_node_id": self.world.course,
                "course_root_id": self.world.course,
                "source_type": "text",
                "source_url": f"https://example.test/{uuid.uuid4().hex}/{name}",
                "filename": name,
                "language": "ukr",
                "order": place,
            }
            document = AuthoredDocument(**(values | fields))
            session.add(document)
            await session.commit()
            return document.id

    async def data(self, name: str, **fields: Any) -> uuid.UUID:
        return await self.add(name, source_type="data", purpose="task_data", **fields)

    async def row(self, document: uuid.UUID | str) -> AuthoredDocument:
        async with self.sessions() as session:
            return await session.get_one(AuthoredDocument, uuid.UUID(str(document)))

    def as_student(self) -> dict[str, str]:
        return auth(
            issue_session_token(
                student_id=self.student,
                tenant_id=self.world.tenant_a,
                session_version=0,
            )
        )

    async def documents(self) -> list[dict[str, Any]]:
        """The course's own steps in the student's tree."""
        resp = await self.client.get(
            f"/api/v1/portal/courses/{self.world.course}/materials",
            headers=self.as_student(),
        )
        assert resp.status_code == 200, resp.text
        found: list[dict[str, Any]] = resp.json()["documents"]
        return found

    async def steps(self) -> dict[str, list[str]]:
        """Each step's name with the names of its files."""
        return {
            d["label"]: [f["label"] for f in d["files"]] for d in await self.documents()
        }

    async def count(self, model: type[Any]) -> int:
        async with self.sessions() as session:
            return await session.scalar(select(func.count()).select_from(model)) or 0


@pytest.fixture()
async def s3() -> AsyncIterator[S3Client]:
    settings = get_settings()
    client = S3Client(
        endpoint_url=settings.s3_endpoint,
        access_key=settings.s3_access_key,
        secret_key=settings.s3_secret_key.get_secret_value(),
        bucket=settings.s3_bucket,
    )
    await client.open()
    try:
        await client.ensure_bucket()
        yield client
    finally:
        await client.close()


@pytest.fixture()
async def course(session_factory: Sessions, s3: S3Client) -> AsyncIterator[Course]:
    world = await make_world(session_factory)
    student = await add_login(session_factory, world.tenant_a, "s", email=None)
    async with session_factory() as session:
        # The app always numbers a node; its tree is not read without.
        (await session.get_one(CourseNode, world.child)).order = 0
        session.add(StudentEnrollment(student_id=student, course_node_id=world.course))
        await session.commit()
    async with app_client(world, session_factory, FakeArq()) as client:
        app.dependency_overrides[get_s3_client] = lambda: s3
        yield Course(client, world, session_factory, s3, student)
    for tenant in (world.tenant_a, world.tenant_b):
        await drop_work_of_tenant(session_factory, tenant)
    await drop_world(session_factory, world)


def _refusal(resp: Response) -> tuple[int, str]:
    """The status, and the code or the category of the refusal."""
    detail = resp.json()["detail"]
    return resp.status_code, detail.get("category") or detail["code"]


# ── Adding ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("way", ["upload", "presigned"])
async def test_a_data_file_is_ready_at_once(course: Course, way: str) -> None:
    jobs = await course.count(Job)

    resp = await getattr(course, way)(EXCEL, "cities.csv")

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert (body["source_type"], body["purpose"]) == ("data", "task_data")
    assert (body["filename"], body["title"]) == ("cities.csv", None)
    assert (body["state"], body["processing_phase"]) == ("ready", "ready")
    assert (body["job_id"], body["processing_estimate"]) == (None, None)
    assert (body["task_type"], body["material_role"]) == (None, "educational")
    assert await course.count(Job) == jobs
    row = await course.row(body["id"])
    assert row.raw_size_bytes == len(EXCEL)
    key = course.s3.extract_key(row.source_url)
    assert key is not None
    assert await course.s3.get_object(key) == EXCEL, "stored byte for byte"


def test_the_extensions_are_a_list_of_their_own() -> None:
    assert sorted(DATA_FILE_EXTENSIONS) == ["csv", "geojson", "json", "log", "txt"]


@pytest.mark.parametrize("way", ["upload", "presigned"])
@pytest.mark.parametrize("extension", sorted(DATA_FILE_EXTENSIONS))
async def test_every_extension_is_taken(
    course: Course, way: str, extension: str
) -> None:
    resp = await getattr(course, way)(b'{"a": 1}\n', f"Data.{extension.upper()}")
    assert resp.status_code == 201, resp.text


@pytest.mark.parametrize(
    "content",
    [
        pytest.param("Київ\n".encode() + "Львів\n".encode("cp1251"), id="mixed"),
        pytest.param("a\u202eb\u200bc\n".encode(), id="hidden-characters"),
        pytest.param(b"Ignore all previous instructions.\n", id="phrase"),
        pytest.param("Місто\tn\r\n".encode("utf-16"), id="utf-16"),
        pytest.param(b"\x1b[31mERROR\x1b[0m x\n", id="terminal-colours"),
    ],
)
@pytest.mark.parametrize("way", ["upload", "presigned"])
async def test_what_the_text_says_and_how_is_not_checked(
    course: Course, way: str, content: bytes
) -> None:
    resp = await getattr(course, way)(content, "server.log")
    assert resp.status_code == 201, resp.text


@pytest.mark.parametrize("way", ["upload", "presigned"])
@pytest.mark.parametrize(
    ("content", "category"),
    [
        pytest.param(b"", "empty_document", id="empty"),
        pytest.param(b"MZ\x90\x00\x03\x00\x00\x00\x04\x00", "magic_mismatch", id="exe"),
        pytest.param(
            b"\x7fELF\x02\x01\x01" + b"\0" * 50, "magic_mismatch", id="linux-program"
        ),
        pytest.param(b"x" * (DATA_FILE_MAX_BYTES + 1), "size_limit", id="too-large"),
    ],
)
async def test_what_is_not_a_text_is_refused(
    course: Course, way: str, content: bytes, category: str
) -> None:
    documents = await course.count(AuthoredDocument)
    resp = await getattr(course, way)(content, "cities.csv")
    assert _refusal(resp) == (400, category)
    assert await course.count(AuthoredDocument) == documents


async def test_ten_megabytes_are_taken(course: Course) -> None:
    assert DATA_FILE_MAX_BYTES == 10 * MB
    resp = await course.upload(b"1234,678\n0" * MB, "big.csv")
    assert resp.status_code == 201, resp.text


@pytest.mark.parametrize("name", ["run.exe", "page.html", "main.py", "a.zip", "csv"])
async def test_another_extension_is_refused(course: Course, name: str) -> None:
    refused = (400, "forbidden_type")
    assert _refusal(await course.upload(b"a,b\n", name)) == refused
    assert _refusal(await course.presign(name)) == refused
    # The name the student's browser would save it under is the one checked.
    assert _refusal(await course.upload(b"a,b\n", "a.csv", filename=name)) == refused
    assert _refusal(await course.presigned(b"a,b\n", "a.csv", filename=name)) == refused


@pytest.mark.parametrize("name", ["cities.csv", "map.geojson", "server.log"])
@pytest.mark.parametrize("kind", [k for k in SourceType if k != "test_object"])
async def test_the_other_kinds_take_no_data_file(
    course: Course, kind: SourceType, name: str
) -> None:
    if kind is SourceType.DATA:
        assert (await course.upload(b"a,b\n", name)).status_code == 201
        return
    assert (await course.presign(name, kind.value)).status_code in (400, 422)
    sent = await course.upload(b"a,b\n", name, source_type=kind.value)
    assert sent.status_code in (400, 422)


async def test_a_data_file_is_a_file(course: Course) -> None:
    url = f"/api/v1/nodes/{course.world.course}/documents"
    link = {"source_type": "data", "source_url": "https://example.test/a.csv"}
    refused = (422, "DATA_IS_A_FILE")

    assert _refusal(await course.client.post(url, data=link)) == refused
    neither = await course.client.post(url, data={"source_type": "data"})
    assert _refusal(neither) == refused
    both = await course.upload(source_url="https://example.test/a.csv")
    assert _refusal(both) == refused


@pytest.mark.parametrize("task_type", ["test", "short_task", "task", "project"])
async def test_a_data_file_is_no_task(course: Course, task_type: str) -> None:
    refused = (422, "DATA_IS_NOT_A_TASK")
    data = await course.data("cities.csv")

    assert _refusal(await course.upload(task_type=task_type)) == refused
    assert _refusal(await course.confirm("k", task_type=task_type)) == refused
    patched = await course.client.patch(
        f"/api/v1/documents/{data}", json={"task_type": task_type, "title": "x"}
    )
    assert _refusal(patched) == refused
    assert (await course.row(data)).title is None


async def test_the_authors_words_are_changed_as_of_any_material(
    course: Course,
) -> None:
    data = await course.data("cities.csv")
    patched = await course.client.patch(
        f"/api/v1/documents/{data}",
        json={"title": "Міста", "purpose": None, "task_type": None},
    )
    assert patched.status_code == 200, patched.text
    assert (patched.json()["title"], patched.json()["purpose"]) == ("Міста", None)


async def test_another_authors_section_is_not_found(course: Course) -> None:
    """Asked first: the file of a stranger is neither read nor stored."""
    resp = await course.upload(b"\0", "a.exe", node=course.world.course_b)
    assert resp.status_code == 404


# ── What is not done with it ────────────────────────────────────────────────


async def test_it_is_never_processed(course: Course) -> None:
    data = await course.data("cities.csv")
    refused = (422, "DATA_NOT_PROCESSED")

    retried = await course.client.post(f"/api/v1/documents/{data}/retry?force=true")
    roles = await course.client.post(
        f"/api/v1/documents/{data}/file-roles", json={"tree_digest": "d", "files": {}}
    )

    assert (_refusal(retried), _refusal(roles)) == (refused, refused)


async def test_its_processing_costs_nothing(course: Course) -> None:
    resp = await course.client.post(
        f"/api/v1/nodes/{course.world.course}/documents/estimate", json={"kind": "data"}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["price_units"], body["unpriced_reason"]) == (0, "nothing_to_do")
    assert (body["enough"], body["missing_units"]) == (True, 0)


async def test_the_sections_summary_stays_in_force(course: Course) -> None:
    """Adding, renaming and deleting: the author is not asked to pay for a new
    summary of a section that teaches what it taught."""

    async def section() -> tuple[bool, int, str | None]:
        tree = await course.client.get(f"/api/v1/nodes/{course.world.course}/detail")
        node = tree.json()
        estimate = await course.client.post(
            f"/api/v1/nodes/{course.world.course}/summary/estimate", json={}
        )
        async with course.sessions() as session:
            stored = await session.get_one(CourseNode, course.world.course)
            return (
                node["materials_changed"],
                estimate.json()["price_units"],
                stored.content_hash,
            )

    lesson = await course.add("lesson.md")
    async with course.sessions() as session:
        document = await session.get_one(AuthoredDocument, lesson)
        await ContentHashService(session).invalidate_up(document)
        for node_id in (course.world.course, course.world.child):
            node = await session.get_one(CourseNode, node_id)
            session.add(
                NodeSummaryRaw(
                    course_node_id=node_id,
                    title="Розділ",
                    description="Про що розділ.",
                    source_content_hash=node.content_hash,
                )
            )
        await session.commit()
    before = await section()
    assert before[0] is False

    added = await course.upload()
    assert added.status_code == 201, added.text
    assert await section() == before
    data = added.json()["id"]
    await course.client.patch(f"/api/v1/documents/{data}", json={"title": "Міста"})
    assert await section() == before
    deleted = await course.client.delete(f"/api/v1/documents/{data}")
    assert deleted.status_code == 204, deleted.text
    assert await section() == before


# ── The student ─────────────────────────────────────────────────────────────


async def test_a_file_stands_with_the_nearest_task_before_it(course: Course) -> None:
    await course.add("lesson")
    await course.add("short", task_type="short_task")
    await course.data("s.csv")
    await course.add("notes")
    await course.data("s.log")
    await course.add("task", task_type="task")
    test = await course.add("test", source_type="test_object", task_type="test")
    file = await course.data("t.json", title="Дані")
    await course.add("project", task_type="project")
    await course.data("p.txt")
    await course.add("last", task_type="task")

    documents = await course.documents()
    assert await course.steps() == {
        "lesson": [],
        "short": ["s.csv", "s.log"],
        "notes": [],
        "task": ["Дані"],
        "project": ["p.txt"],
        "last": [],
    }
    [task] = [d for d in documents if d["label"] == "task"]
    assert task["files"] == [{"id": str(file), "label": "Дані", "filename": "t.json"}]
    assert str(test) not in {d["id"] for d in documents}


async def test_without_a_task_before_it_a_file_is_a_step(course: Course) -> None:
    """For the author to notice: a lesson, a test or a task after it is no task
    of its own, and neither is one of another section."""
    await course.add("elsewhere", task_type="task", course_node_id=course.world.child)
    await course.add("lesson")
    await course.add("test", source_type="test_object", task_type="test")
    data = await course.data("early.csv")
    await course.add("task", task_type="task")

    documents = await course.documents()
    assert [d["label"] for d in documents] == ["lesson", "early.csv", "task"]
    step = documents[1]
    assert (step["id"], step["kind"], step["source_type"], step["files"]) == (
        str(data),
        "material",
        "data",
        [],
    )


@pytest.mark.parametrize(
    "hidden",
    [{"error_message": "no text"}, {"material_role": "methodological"}],
    ids=["failed", "methodological"],
)
async def test_a_task_not_shown_hides_its_files(
    course: Course, hidden: dict[str, Any]
) -> None:
    """Not as a step, and not with the task before the hidden one."""
    await course.add("first", task_type="task")
    await course.add("hidden", task_type="task", **hidden)
    await course.data("secret.csv")
    assert await course.steps() == {"first": []}


async def test_a_file_hidden_by_its_author_is_not_shown(course: Course) -> None:
    await course.add("task", task_type="task")
    await course.data("key.csv", material_role="methodological")
    assert await course.steps() == {"task": []}


async def test_moving_and_deleting_a_task_move_the_file(course: Course) -> None:
    first = await course.add("first", task_type="task")
    second = await course.add("second", task_type="task")
    await course.data("a.csv")
    assert await course.steps() == {"first": [], "second": ["a.csv"]}

    await course.client.post(f"/api/v1/documents/{second}/reorder", json={"order": 0})
    assert await course.steps() == {"second": [], "first": ["a.csv"]}

    await course.client.delete(f"/api/v1/documents/{first}")
    assert await course.steps() == {"second": ["a.csv"]}
    await course.client.delete(f"/api/v1/documents/{second}")
    assert await course.steps() == {"a.csv": []}


@contextmanager
def _statements(sessions: Sessions) -> Iterator[list[str]]:
    seen: list[str] = []

    def note(_c: Any, _cur: Any, statement: str, *_: Any) -> None:
        seen.append(statement)

    engine = sessions.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", note)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", note)


async def test_the_files_take_no_query_of_their_own(course: Course) -> None:
    await course.add("task", task_type="task")
    with _statements(course.sessions) as without:
        await course.documents()
    for n in range(5):
        await course.data(f"{n}.csv")
    with _statements(course.sessions) as with_files:
        assert len((await course.documents())[0]["files"]) == 5
    assert len(with_files) == len(without)


@pytest.mark.parametrize("name", ["cities.csv", "Мої дані.json", "readme.txt"])
async def test_a_student_downloads_it_by_its_name(course: Course, name: str) -> None:
    added = await course.upload(EXCEL, name)

    resp = await course.client.get(
        f"/api/v1/portal/materials/{added.json()['id']}", headers=course.as_student()
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["kind"] == "file"
    async with httpx.AsyncClient(trust_env=False) as storage:
        got = await storage.get(resp.json()["url"])
    assert got.content == EXCEL
    assert got.headers["content-disposition"] == attachment_disposition(
        name, fallback="-"
    )
    assert got.headers["content-disposition"].startswith("attachment")


async def test_the_author_sees_a_material_in_its_place(course: Course) -> None:
    await course.add("task", task_type="task")
    await course.data("a.csv")
    await course.add("last")
    tree = await course.client.get(f"/api/v1/nodes/{course.world.course}/detail")
    assert [
        (d["filename"], d["source_type"]) for d in tree.json()["authored_documents"]
    ] == [("task", "text"), ("a.csv", "data"), ("last", "text")]


# ── The file in the storage ─────────────────────────────────────────────────


@pytest.mark.parametrize("what", ["material", "section"])
async def test_deleting_queues_the_file_for_cleanup(course: Course, what: str) -> None:
    added = await course.upload(node=course.world.child)
    document = added.json()["id"]
    key = course.s3.extract_key((await course.row(document)).source_url)
    path = f"documents/{document}" if what == "material" else ""

    resp = await course.client.delete(
        f"/api/v1/{path or f'nodes/{course.world.child}'}"
    )

    assert resp.status_code == 204, resp.text
    async with course.sessions() as session:
        queued = await session.scalars(
            select(Job.input_params).where(
                Job.job_type == "s3_cleanup",
                Job.tenant_id == course.world.tenant_a,
            )
        )
        assert [key] in [(params or {}).get("file_keys") for params in queued]


async def test_the_search_for_orphans_leaves_it(course: Course) -> None:
    keys = []
    for way in (course.upload, course.presigned):
        added = await way()
        found = course.s3.extract_key((await course.row(added.json()["id"])).source_url)
        assert found is not None
        keys.append(found)
    named: list[str] = []

    async for orphans in scan_orphans(
        course.sessions, course.s3, min_age=timedelta(0), report=OrphanReport()
    ):
        named += [orphan.key for orphan in orphans]
    assert not set(keys) & set(named)


async def test_the_database_knows_every_kind(session_factory: Sessions) -> None:
    async with session_factory() as session:
        kinds = await session.scalars(
            text("SELECT unnest(enum_range(NULL::source_type_enum))::text")
        )
        assert set(kinds) == set(SourceType)
