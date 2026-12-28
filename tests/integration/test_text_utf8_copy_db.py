"""A text in an old encoding is read in the portal: its UTF-8 copy.

Real PostgreSQL and the S3-compatible storage of the run. The author's file is
put in storage as it is, the real ``arq_ingest_material`` (seam included) runs
the real ``TextProcessor``, and the student fetches the link the portal gives.
Only the paid steps are replaced: the safety check and Pass 2a.

Locks:

* the bytes behind the student's link are the author's text in UTF-8, the
  extension is the original's, and the original is untouched;
* a UTF-8 file has no copy and the portal answers with the original;
* a second run keeps the key; a file that became UTF-8 loses the copy;
* a failed upload fails the material before any paid step;
* deleting the material or its section queues the original and the copy, also
  when the deletion comes during the upload; the orphan scan keeps the copy of a
  live material;
* the migration goes down and up.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, delete, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.api.app import app
from course_supporter.api.deps import (
    get_arq_redis,
    get_current_student,
    get_current_tenant,
    get_s3_client,
)
from course_supporter.api.tasks import arq_ingest_material
from course_supporter.auth.context import StudentContext, TenantContext
from course_supporter.config import get_settings
from course_supporter.ingestion.schemas import (
    DocumentSegmentDraft,
    DocumentSummaryDraft,
)
from course_supporter.jobs import JOB_SUBJECT_TYPE, JobType
from course_supporter.models.source import SourceDocument
from course_supporter.security.schemas import SafetyResult
from course_supporter.storage.authored_document_repository import (
    AuthoredDocumentRepository,
)
from course_supporter.storage.cascade import CascadeDeleteService
from course_supporter.storage.database import get_session
from course_supporter.storage.job_repository import JobRepository
from course_supporter.storage.orm import (
    AuthoredDocument,
    CourseNode,
    Job,
    Student,
    StudentEnrollment,
    Tenant,
)
from course_supporter.storage.orphans import run_orphans
from course_supporter.storage.s3 import S3Client
from tests._helpers.course_node_factory import make_root_course_node

pytestmark = pytest.mark.requires_db

Sessions = async_sessionmaker[AsyncSession]

REVISION = "authored_text_copy_key"
BELOW = "student_session_version"

# Ordinary Ukrainian course prose, well over ``MIN_RECOVERABLE_BYTES`` in a
# single-byte encoding, with the letters that tell cp1251 and KOI8-U readings
# apart, and the line endings such files come with.
_PROSE = (
    "Функція — це іменований блок коду, який виконує одну задачу. Її можна "
    "викликати з будь-якого місця програми, передати їй аргументи й отримати "
    "результат.\r\n\r\nЯкщо функція нічого не повертає, то її результатом є None. "
    "Коли код повторюється у кількох місцях, його варто винести в окрему "
    "функцію: так його легше перевірити, пояснити й змінити, бо зміна "
    "потрібна лише в одному місці, а не в усіх, де цей код було скопійовано.\r\n"
)
# KOI8-U has no em dash.
_TXT = _PROSE.replace("—", "-")
_MD = f"# Функції\r\n\r\n{_PROSE}"
_HTML = (
    '<html><head><meta charset="windows-1251"></head>\r\n'
    f"<body><h1>Функції</h1>\r\n<p>{_PROSE}</p></body></html>\r\n"
)

_STAGE2 = "course_supporter.security.stage2.run_stage2_safety_check"
_PASS_2A = "course_supporter.ingestion.text.TextProcessor.process_macro"


# ── World ──────────────────────────────────────────────────────────────


class _Arq:
    """Keeps what was queued; ``enqueue_job`` answers as ARQ does."""

    def __init__(self) -> None:
        self.cleaned: list[str] = []

    async def enqueue_job(self, function: str, *_: Any, **kwargs: Any) -> MagicMock:
        if function == "s3_cleanup_task":
            self.cleaned.extend(kwargs["file_keys"])
        return MagicMock(job_id="arq-job")


@dataclass
class World:
    """One course with a section, one enrolled student and an outsider."""

    sessions: Sessions
    s3: S3Client
    tenant: uuid.UUID
    root: uuid.UUID
    section: uuid.UUID
    student: uuid.UUID
    outsider: uuid.UUID
    arq: _Arq = field(default_factory=_Arq)

    async def upload(self, name: str, data: bytes) -> tuple[uuid.UUID, str]:
        """A material of the section whose original is ``data``."""
        key = f"tenants/{self.tenant}/nodes/{self.section}/{uuid.uuid4()}/{name}"
        await self.s3.upload_file(key, data, "text/plain")
        async with self.sessions() as session:
            doc = AuthoredDocument(
                course_node_id=self.section,
                course_root_id=self.root,
                source_type="text",
                source_url=self.s3.get_object_url(key),
                filename=name,
            )
            session.add(doc)
            await session.commit()
            return doc.id, key

    async def process(self, document: uuid.UUID, *, s3: Any = None) -> str:
        """Run the ingest job of ``document``; its final status."""
        async with self.sessions() as session:
            job = await JobRepository(session).create(
                tenant_id=self.tenant,
                course_node_id=self.section,
                job_type=JobType.DOCUMENT_PROCESSING,
                subject_type=JOB_SUBJECT_TYPE[JobType.DOCUMENT_PROCESSING],
                subject_id=document,
            )
            await session.commit()
            job_id = job.id
        ctx = {
            "session_factory": self.sessions,
            "stage_router": MagicMock(),
            "redis": self.arq,
            "s3_client": s3 or self.s3,
        }
        with patch("course_supporter.job_priority.check_work_window"):
            await arq_ingest_material(ctx, str(job_id), str(document), "text", "")
        async with self.sessions() as session:
            done = await session.get_one(Job, job_id)
            return str(done.status)

    async def document(self, document: uuid.UUID) -> AuthoredDocument:
        async with self.sessions() as session:
            return await session.get_one(AuthoredDocument, document)

    def copy_key(self, document: uuid.UUID, extension: str) -> str:
        return (
            f"tenants/{self.tenant}/nodes/{self.section}/text/"
            f"{document}/utf-8{extension}"
        )

    async def bytes_of(self, key: str) -> bytes:
        path = await self.s3.download_file(key)
        try:
            return path.read_bytes()
        finally:
            path.unlink()

    async def stored(self) -> set[str]:
        prefix = f"tenants/{self.tenant}/"
        return {obj["key"] for obj in await self.s3.list_objects(prefix)}


@pytest.fixture()
async def world(session_factory: Sessions) -> AsyncGenerator[World]:
    s = get_settings()
    client = S3Client(
        endpoint_url=s.s3_endpoint,
        access_key=s.s3_access_key,
        secret_key=s.s3_secret_key.get_secret_value(),
        bucket=s.s3_bucket,
    )
    async with client as s3:
        await s3.ensure_bucket()
        async with session_factory() as session:
            tenant = Tenant(name=f"text-copy-{uuid.uuid4().hex[:8]}")
            session.add(tenant)
            await session.flush()
            root = make_root_course_node(tenant_id=tenant.id, title="Course", order=0)
            session.add(root)
            await session.flush()
            section = CourseNode(
                tenant_id=tenant.id, parent_id=root.id, title="Section"
            )
            student, outsider = (
                Student(tenant_id=tenant.id, external_id=name)
                for name in ("enrolled", "outsider")
            )
            session.add_all([section, student, outsider])
            await session.flush()
            session.add(
                StudentEnrollment(student_id=student.id, course_node_id=root.id)
            )
            await session.commit()
            w = World(
                sessions=session_factory,
                s3=s3,
                tenant=tenant.id,
                root=root.id,
                section=section.id,
                student=student.id,
                outsider=outsider.id,
            )
        yield w
        for key in await w.stored():
            await s3.delete_object(key)
    async with session_factory() as session:
        await session.execute(
            delete(AuthoredDocument).where(AuthoredDocument.course_root_id == w.root)
        )
        await session.execute(delete(Job).where(Job.tenant_id == w.tenant))
        await session.execute(
            delete(StudentEnrollment).where(StudentEnrollment.course_node_id == w.root)
        )
        await session.execute(delete(Student).where(Student.tenant_id == w.tenant))
        await session.execute(delete(CourseNode).where(CourseNode.id == w.section))
        await session.execute(delete(CourseNode).where(CourseNode.id == w.root))
        await session.execute(delete(Tenant).where(Tenant.id == w.tenant))
        await session.commit()


@dataclass
class PaidSteps:
    """The two model calls of a text's processing, replaced."""

    safety: AsyncMock
    mapping: AsyncMock

    @property
    def calls(self) -> int:
        return self.safety.await_count + self.mapping.await_count


async def _one_segment(doc: SourceDocument, _router: object) -> DocumentSummaryDraft:
    return DocumentSummaryDraft(
        title="Функції",
        description="Про функції.",
        main_concepts=["функція"],
        secondary_concepts=[],
        segments=[
            DocumentSegmentDraft(
                order=0,
                start_pos=0,
                end_pos=len(doc.assemble_text()),
                title="Функції",
                description="Увесь текст.",
                main_concepts=["функція"],
                secondary_concepts=[],
            )
        ],
    )


@contextmanager
def _paid_steps_replaced() -> Iterator[PaidSteps]:
    safe = SafetyResult(is_safe=True, violations=[], confidence=0.9, reasoning="ok")
    steps = PaidSteps(
        safety=AsyncMock(return_value=safe),
        mapping=AsyncMock(side_effect=_one_segment),
    )
    with patch(_STAGE2, new=steps.safety), patch(_PASS_2A, new=steps.mapping):
        yield steps


@pytest.fixture(autouse=True)
def paid() -> Iterator[PaidSteps]:
    with _paid_steps_replaced() as steps:
        yield steps


@pytest.fixture()
async def client(world: World) -> AsyncIterator[httpx.AsyncClient]:
    """The app over the test's database and storage, author and student signed in."""

    async def _session() -> AsyncGenerator[AsyncSession]:
        async with world.sessions() as session:
            yield session

    app.dependency_overrides[get_session] = _session
    app.dependency_overrides[get_s3_client] = lambda: world.s3
    app.dependency_overrides[get_arq_redis] = lambda: world.arq
    app.dependency_overrides[get_current_tenant] = lambda: TenantContext(
        tenant_id=world.tenant,
        tenant_name="text-copy",
        scopes=["prep", "check"],
        plan_id="basic",
        key_prefix="cs_test",
    )
    _sign_in(world, world.student)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test/api/v1"
    ) as c:
        yield c
    app.dependency_overrides.clear()


def _sign_in(world: World, student: uuid.UUID) -> None:
    app.dependency_overrides[get_current_student] = lambda: StudentContext(
        student_id=student, tenant_id=world.tenant, login="s", display_name=None
    )


async def _shown(client: httpx.AsyncClient, document: uuid.UUID) -> httpx.URL:
    """The link the portal gives the student for a material."""
    answer = await client.get(f"/portal/materials/{document}")
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["kind"] == "file"
    return httpx.URL(body["url"])


async def _fetch(url: httpx.URL) -> httpx.Response:
    """Take the file as the student's browser does: straight from storage."""
    async with httpx.AsyncClient(trust_env=False) as browser:
        answer = await browser.get(url)
    assert answer.status_code == 200
    return answer


# ── What the student reads ─────────────────────────────────────────────


@pytest.mark.parametrize(
    ("name", "text", "encoding"),
    [
        pytest.param("lecture.txt", _TXT, "cp1251", id="txt-cp1251"),
        pytest.param("lecture.md", _MD, "cp1251", id="md-cp1251"),
        pytest.param("lecture.markdown", _MD, "cp1251", id="markdown-cp1251"),
        pytest.param("lecture.html", _HTML, "cp1251", id="html-cp1251"),
        pytest.param("lecture.htm", _HTML, "cp1251", id="htm-cp1251"),
        pytest.param("lecture.txt", _TXT, "koi8-u", id="txt-koi8-u"),
        pytest.param("ЛЕКЦІЯ.TXT", _TXT, "cp1251", id="upper-case-extension"),
    ],
)
async def test_the_student_reads_the_authors_text(
    world: World, client: httpx.AsyncClient, name: str, text: str, encoding: str
) -> None:
    raw = text.encode(encoding)
    document, original = await world.upload(name, raw)
    assert await world.process(document) == "complete"

    url = await _shown(client, document)
    answer = await _fetch(url)

    assert answer.content.decode("utf-8") == text
    assert answer.headers["content-type"].endswith("charset=utf-8")
    extension = PurePosixPath(name).suffix
    assert PurePosixPath(url.path).suffix == extension
    assert await world.bytes_of(original) == raw
    row = await world.document(document)
    assert row.text_copy_key == world.copy_key(document, extension)
    assert row.source_url == world.s3.get_object_url(original)


async def test_a_utf8_text_is_shown_from_its_original(
    world: World, client: httpx.AsyncClient
) -> None:
    raw = _MD.encode()
    document, original = await world.upload("lecture.md", raw)
    assert await world.process(document) == "complete"

    url = await _shown(client, document)

    assert urlparse(str(url)).path.endswith(f"/{original}")
    query = parse_qs(url.query.decode())
    assert query["response-content-type"] == ["text/plain; charset=utf-8"]
    assert (await _fetch(url)).content == raw
    assert (await world.document(document)).text_copy_key is None
    assert await world.stored() == {original}
    assert world.arq.cleaned == []


async def test_the_copy_does_not_change_the_content_hash(world: World) -> None:
    """The copy is made of the original; the text the pipeline reads is one."""
    text = _MD.replace("\r\n", "\n")
    old, _ = await world.upload("lecture.md", text.encode("cp1251"))
    await world.process(old)
    before = (await world.document(old)).content_hash
    async with world.sessions() as session:
        row = await session.get_one(AuthoredDocument, old)
        row.text_copy_key = None
        await session.commit()
    await world.process(old)
    after = await world.document(old)
    assert after.text_copy_key is not None
    assert after.content_hash == before


async def test_a_student_of_another_course_gets_no_link(
    world: World, client: httpx.AsyncClient
) -> None:
    document, _ = await world.upload("lecture.txt", _TXT.encode("cp1251"))
    await world.process(document)
    _sign_in(world, world.outsider)

    answer = await client.get(f"/portal/materials/{document}")

    assert answer.status_code == 404


# ── A second run ───────────────────────────────────────────────────────


async def test_a_second_run_overwrites_the_same_copy(world: World) -> None:
    document, original = await world.upload("lecture.txt", _TXT.encode("cp1251"))
    await world.process(document)
    key = world.copy_key(document, ".txt")
    changed = f"Нова редакція.\r\n{_TXT}"
    await world.s3.upload_file(original, changed.encode("cp1251"), "text/plain")

    assert await world.process(document) == "complete"

    assert (await world.document(document)).text_copy_key == key
    assert (await world.bytes_of(key)).decode() == changed
    assert await world.stored() == {original, key}
    assert world.arq.cleaned == []


async def test_a_file_that_became_utf8_loses_its_copy(
    world: World, client: httpx.AsyncClient
) -> None:
    document, original = await world.upload("lecture.txt", _TXT.encode("cp1251"))
    await world.process(document)
    await world.s3.upload_file(original, _TXT.encode(), "text/plain")

    assert await world.process(document) == "complete"

    assert (await world.document(document)).text_copy_key is None
    assert world.arq.cleaned == [world.copy_key(document, ".txt")]
    assert (await _shown(client, document)).path.endswith(f"/{original}")


async def test_after_a_move_the_copy_under_the_old_section_is_cleaned(
    world: World,
) -> None:
    document, _ = await world.upload("lecture.txt", _TXT.encode("cp1251"))
    await world.process(document)
    old = world.copy_key(document, ".txt")
    async with world.sessions() as session:
        row = await session.get_one(AuthoredDocument, document)
        row.course_node_id = world.root
        await session.commit()

    assert await world.process(document) == "complete"

    new = old.replace(f"/{world.section}/", f"/{world.root}/")
    assert (await world.document(document)).text_copy_key == new
    assert world.arq.cleaned == [old]


# ── A storage failure ──────────────────────────────────────────────────


async def test_a_failed_upload_fails_the_material_before_any_paid_step(
    world: World, paid: PaidSteps
) -> None:
    document, _ = await world.upload("lecture.txt", _TXT.encode("cp1251"))
    broken = MagicMock(wraps=world.s3)
    broken.upload_file = AsyncMock(side_effect=ConnectionError("storage is down"))

    assert await world.process(document, s3=broken) == "failed"

    broken.upload_file.assert_awaited_once()
    assert paid.calls == 0
    row = await world.document(document)
    assert row.state == "error"
    assert row.text_copy_key is None

    # The author's "retry" goes through once the storage is back.
    async with world.sessions() as session:
        (await session.get_one(AuthoredDocument, document)).error_message = None
        await session.commit()
    assert await world.process(document) == "complete"
    assert (await world.document(document)).text_copy_key is not None


async def test_the_copy_is_committed_before_the_safety_check(
    world: World, paid: PaidSteps
) -> None:
    """And the material's row is free: another session takes it without waiting."""
    document, _ = await world.upload("lecture.txt", _TXT.encode("cp1251"))
    seen: list[str | None] = []

    async def check(*_: Any, **__: Any) -> SafetyResult:
        async with world.sessions() as session:
            seen.append(
                await session.scalar(
                    select(AuthoredDocument.text_copy_key)
                    .where(AuthoredDocument.id == document)
                    .with_for_update(nowait=True)
                )
            )
        return SafetyResult(is_safe=True, violations=[], confidence=0.9, reasoning="")

    paid.safety.side_effect = check

    assert await world.process(document) == "complete"
    assert seen == [world.copy_key(document, ".txt")]


# ── Deletion ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("what", ["document", "section", "course", "file"])
async def test_a_deletion_queues_the_original_and_the_copy(
    world: World, client: httpx.AsyncClient, what: str
) -> None:
    document, original = await world.upload("lecture.txt", _TXT.encode("cp1251"))
    await world.process(document)
    path = {
        "document": f"/documents/{document}",
        "section": f"/nodes/{world.section}",
        "course": f"/nodes/{world.root}",
        "file": f"/storage/files/{original}",
    }[what]

    answer = await client.delete(path)

    assert answer.status_code == 204, answer.text
    assert sorted(world.arq.cleaned) == sorted(
        [original, world.copy_key(document, ".txt")]
    )


@pytest.mark.parametrize("processed_before", [False, True])
@pytest.mark.parametrize("what", ["document", "section"])
async def test_a_material_deleted_during_the_upload_leaves_no_copy(
    world: World,
    client: httpx.AsyncClient,
    paid: PaidSteps,
    what: str,
    processed_before: bool,
) -> None:
    """The deletion queues what it sees; the copy is stored after it."""
    document, _ = await world.upload("lecture.txt", _TXT.encode("cp1251"))
    if processed_before:
        assert await world.process(document) == "complete"
        paid.safety.reset_mock()
        paid.mapping.reset_mock()
    path = {
        "document": f"/documents/{document}",
        "section": f"/nodes/{world.section}",
    }[what]

    async def upload(key: str, data: bytes, content_type: str) -> Any:
        assert (await client.delete(path)).status_code == 204
        world.arq.cleaned.clear()
        return await world.s3.upload_file(key, data, content_type)

    s3 = MagicMock(wraps=world.s3)
    s3.upload_file = AsyncMock(side_effect=upload)

    status = await world.process(document, s3=s3)

    s3.upload_file.assert_awaited_once()
    assert world.arq.cleaned == [world.copy_key(document, ".txt")]
    assert paid.calls == 0
    assert status != "complete"


@pytest.mark.parametrize("what", ["document", "section", "file"])
async def test_a_copy_recorded_while_the_deletion_runs_is_cleaned_with_it(
    world: World,
    client: httpx.AsyncClient,
    paid: PaidSteps,
    monkeypatch: pytest.MonkeyPatch,
    what: str,
) -> None:
    """The deletion has loaded the material; the copy is recorded before it ends."""
    document, original = await world.upload("lecture.txt", _TXT.encode("cp1251"))
    path = {
        "document": f"/documents/{document}",
        "section": f"/nodes/{world.section}",
        "file": f"/storage/files/{original}",
    }[what]
    cascade = CascadeDeleteService.soft_delete_with_cascade
    runs: list[str] = []

    async def after_the_run(*args: Any, **kwargs: Any) -> None:
        if not runs:
            runs.append("started")
            runs.append(await world.process(document))
        await cascade(*args, **kwargs)

    monkeypatch.setattr(CascadeDeleteService, "soft_delete_with_cascade", after_the_run)

    assert (await client.delete(path)).status_code == 204

    assert runs == ["started", "complete"]
    assert set(world.arq.cleaned) == {original, world.copy_key(document, ".txt")}


@pytest.mark.parametrize("what", ["document", "section", "file"])
async def test_a_deletion_waits_for_the_copy_being_recorded(
    world: World, client: httpx.AsyncClient, what: str
) -> None:
    document, original = await world.upload("lecture.txt", _TXT.encode("cp1251"))
    copy = world.copy_key(document, ".txt")
    path = {
        "document": f"/documents/{document}",
        "section": f"/nodes/{world.section}",
        "file": f"/storage/files/{original}",
    }[what]
    async with world.sessions() as run:
        recording = AuthoredDocumentRepository(run)
        assert await recording.lock_live(document)
        await recording.set_text_copy_key(document, text_copy_key=copy)

        deletion = asyncio.create_task(client.delete(path))
        done, _ = await asyncio.wait({deletion}, timeout=0.5)
        assert not done
        await run.commit()

    assert (await deletion).status_code == 204
    assert set(world.arq.cleaned) == {original, copy}


@pytest.mark.parametrize("what", ["document", "section"])
@pytest.mark.parametrize(
    "check_ends_after",
    [pytest.param(0.3, id="before"), pytest.param(2.0, id="after")],
)
async def test_a_deletion_during_the_safety_check_cancels_the_run(
    world: World,
    client: httpx.AsyncClient,
    paid: PaidSteps,
    what: str,
    check_ends_after: float,
) -> None:
    """The run holds its job's row through the check, then writes the material's.

    A deletion that took the two rows the other way round would deadlock. The
    database breaks off the side whose wait reaches ``deadlock_timeout`` (1 s)
    while the deadlock stands: the deletion when the check ends before that, the
    run when it ends after.
    """
    document, original = await world.upload("lecture.txt", _TXT.encode("cp1251"))
    path = {
        "document": f"/documents/{document}",
        "section": f"/nodes/{world.section}",
    }[what]
    deletions: list[asyncio.Task[httpx.Response]] = []

    async def check(*_: Any, **__: Any) -> SafetyResult:
        deletions.append(asyncio.create_task(client.delete(path)))
        await asyncio.sleep(check_ends_after)
        return SafetyResult(is_safe=True, violations=[], confidence=0.9, reasoning="")

    paid.safety.side_effect = check

    status = await world.process(document)
    async with asyncio.timeout(2):
        answer = await deletions[0]

    assert answer.status_code == 204, answer.text
    assert status == "cancelled"
    assert (await world.document(document)).deleted_at is not None
    assert set(world.arq.cleaned) == {original, world.copy_key(document, ".txt")}


async def test_the_orphan_scan_keeps_the_copy_of_a_live_material(
    world: World,
) -> None:
    """Both keys name a section already deleted; the material moved out of it."""
    document, original = await world.upload("lecture.txt", _TXT.encode("cp1251"))
    await world.process(document)
    later = datetime.now(UTC) + timedelta(hours=49)
    async with world.sessions() as session:
        row = await session.get_one(AuthoredDocument, document)
        row.course_node_id = world.root
        (await session.get_one(CourseNode, world.section)).deleted_at = later
        await session.commit()
    keys = {original, world.copy_key(document, ".txt")}
    assert await world.stored() == keys
    arq = _Arq()

    await run_orphans(world.sessions, world.s3, arq, actor="test", now=later)  # type: ignore[arg-type]
    assert keys.isdisjoint(arq.cleaned)

    # Once the material is deleted, nothing refers to either.
    async with world.sessions() as session:
        (await session.get_one(AuthoredDocument, document)).deleted_at = later
        await session.commit()
    await run_orphans(world.sessions, world.s3, arq, actor="test", now=later)  # type: ignore[arg-type]
    assert keys <= set(arq.cleaned)


# ── The migration ──────────────────────────────────────────────────────


def test_one_head_and_the_revision_follows_the_session_version() -> None:
    script = ScriptDirectory.from_config(Config("alembic.ini"))
    revision = script.get_revision(REVISION)
    assert len(script.get_heads()) == 1
    assert revision is not None
    assert revision.down_revision == BELOW


def test_the_migration_goes_down_and_up() -> None:
    cfg = Config("alembic.ini")
    engine = create_engine(get_settings().database_url)

    def columns() -> dict[str, Any]:
        with engine.connect() as conn:
            found = inspect(conn).get_columns("authored_documents")
        return {c["name"]: c for c in found}

    try:
        command.downgrade(cfg, BELOW)
        assert "text_copy_key" not in columns()
        command.upgrade(cfg, REVISION)
        column = columns()["text_copy_key"]
        assert column["nullable"] is True
        assert column["default"] is None
        assert column["comment"] == (AuthoredDocument.__table__.c.text_copy_key.comment)
    finally:
        command.upgrade(cfg, "head")
        engine.dispose()
