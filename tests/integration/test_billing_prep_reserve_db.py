"""The free preparation of a code archive asks for no units and reserves none.

A code material is read twice: ``arq_prepare_document`` (free: unpack, propose
file roles) and ``arq_ingest_material`` (paid). Only the second writes the
price estimate and takes the reserve. Both tasks run here as the worker runs
them, on a real archive; only the storage, the queue and the models are doubles.

Requires ``docker compose up -d`` (PostgreSQL); run with ``--run-db``.
"""

from __future__ import annotations

import shutil
import uuid
import zipfile
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.api.tasks import arq_ingest_material, arq_prepare_document
from course_supporter.billing import charging, funds, ledger
from course_supporter.billing.accounts import get_or_create_author_account
from course_supporter.cost_estimate import shadow
from course_supporter.cost_estimate.shadow import processing_key
from course_supporter.enqueue import enqueue_document_preparation, enqueue_ingestion
from course_supporter.ingestion.code import CodeProcessor
from course_supporter.ingestion.schemas import (
    DocumentSegmentDraft,
    DocumentSummaryDraft,
)
from course_supporter.models.source import SourceDocument, SourceType
from course_supporter.security.schemas import SafetyResult
from course_supporter.storage.authored_document_repository import (
    AuthoredDocumentRepository,
)
from course_supporter.storage.job_repository import JobRepository
from course_supporter.storage.orm import (
    ActionCostEstimate,
    AuthoredDocument,
    BillingReservation,
    Job,
    Tenant,
)
from tests._helpers.billing_cleanup import drop_billing_of_tenant
from tests._helpers.course_node_factory import make_root_course_node
from tests._helpers.work_cleanup import drop_work_of_tenant

pytestmark = pytest.mark.requires_db

type Sessions = async_sessionmaker[AsyncSession]

_URL = "http://s3.test/project.zip"


class _Storage:
    """The one archive, handed out as a fresh temporary copy, like S3."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.archive = folder / "project.zip"
        with zipfile.ZipFile(self.archive, "w") as packed:
            packed.writestr("main.py", "def main() -> None:\n    print('hello')\n" * 40)
            packed.writestr("README.md", "# Project\n" * 20)

    def extract_key(self, url: str) -> str:
        return url.removeprefix("http://s3.test/")

    async def download_file(self, key: str) -> Path:
        copy = self.folder / f"{uuid.uuid4().hex}.zip"
        shutil.copyfile(self.archive, copy)
        return copy


class _Queue:
    """Takes every ``enqueue_job``; the test runs the work itself."""

    async def enqueue_job(self, *_: Any, **__: Any) -> None:
        return None


@dataclass(frozen=True)
class World:
    tenant_id: uuid.UUID
    course_id: uuid.UUID
    material_id: uuid.UUID
    author: uuid.UUID


@pytest.fixture()
async def world(session_factory: Sessions) -> AsyncGenerator[World]:
    async with session_factory() as session:
        tenant = Tenant(name=f"prep-{uuid.uuid4().hex[:8]}")
        session.add(tenant)
        await session.flush()
        course = make_root_course_node(tenant_id=tenant.id, title="Курс", order=0)
        session.add(course)
        await session.flush()
        material = AuthoredDocument(
            course_node_id=course.id,
            course_root_id=course.id,
            source_type="code",
            source_url=_URL,
            filename="project.zip",
        )
        session.add(material)
        author = await get_or_create_author_account(session, tenant_id=tenant.id)
        await session.commit()
        made = World(tenant.id, course.id, material.id, author.id)
    yield made
    await drop_work_of_tenant(session_factory, made.tenant_id)
    await drop_billing_of_tenant(session_factory, made.tenant_id)


@pytest.fixture(autouse=True)
def _billing_wired(session_factory: Sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    """Charging on; the estimate and the charge write through the test's engine."""
    monkeypatch.setattr(charging, "charging_enabled", lambda settings=None: True)
    monkeypatch.setattr(shadow, "_session_factory", session_factory)
    monkeypatch.setattr(funds, "_session_factory", session_factory)


async def _buy(sessions: Sessions, account: uuid.UUID, units: int) -> None:
    async with sessions() as session:
        await ledger.credit_purchase(
            session,
            account_id=account,
            units=units,
            amount_paid_minor=500,
            currency="EUR",
            provider="fake",
        )
        await session.commit()


async def _available(sessions: Sessions, account: uuid.UUID) -> int:
    async with sessions() as session:
        return (await ledger.balance(session, account)).available


async def _reservations(sessions: Sessions, account: uuid.UUID) -> list[Any]:
    async with sessions() as session:
        found = await session.scalars(
            select(BillingReservation).where(BillingReservation.account_id == account)
        )
        return list(found)


async def _estimates(sessions: Sessions, job_id: uuid.UUID) -> list[Any]:
    async with sessions() as session:
        found = await session.scalars(
            select(ActionCostEstimate).where(ActionCostEstimate.job_id == job_id)
        )
        return list(found)


async def _job(sessions: Sessions, job_id: uuid.UUID) -> Job:
    async with sessions() as session:
        found = await JobRepository(session).get_by_id(job_id)
        assert found is not None
        return found


def _ctx(sessions: Sessions, storage: _Storage) -> dict[str, Any]:
    return {
        "session_factory": sessions,
        "s3_client": storage,
        "redis": _Queue(),
        "stage_router": MagicMock(),
    }


async def _prepare(sessions: Sessions, storage: _Storage, world: World) -> uuid.UUID:
    async with sessions() as session:
        job = await enqueue_document_preparation(
            redis=_Queue(),  # type: ignore[arg-type]
            session=session,
            tenant_id=world.tenant_id,
            node_id=world.course_id,
            authored_document_id=world.material_id,
        )
    await arq_prepare_document(
        _ctx(sessions, storage), str(job.id), str(world.material_id)
    )
    return job.id


@dataclass
class Models:
    """The paid steps, none of them real."""

    safety: AsyncMock
    macro: AsyncMock


def _summary_of(processor: CodeProcessor) -> Any:
    """What the model steps of ``process_macro`` would return: a segment a file."""

    async def macro(doc: SourceDocument, router: Any) -> DocumentSummaryDraft:
        chunks = [chunk for chunk in doc.chunks if chunk.text]
        offsets = processor._chunk_offsets(chunks, doc.assemble_text())
        return DocumentSummaryDraft(
            title="Project",
            description="A small program.",
            main_concepts=["print"],
            secondary_concepts=[],
            segments=[
                DocumentSegmentDraft(
                    order=order,
                    start_pos=start,
                    end_pos=end,
                    title=str(chunk.metadata["file_path"]),
                    description="A file.",
                    main_concepts=["print"],
                    secondary_concepts=[],
                )
                for order, (chunk, (start, end)) in enumerate(
                    zip(chunks, offsets, strict=True)
                )
            ],
        )

    return macro


async def _decide_and_process(
    sessions: Sessions, storage: _Storage, world: World
) -> tuple[uuid.UUID, Models]:
    """The author confirms the proposed roles; the paid processing runs."""
    async with sessions() as session:
        documents = AuthoredDocumentRepository(session)
        entry = await documents.get_by_id(world.material_id)
        assert entry is not None and entry.file_roles is not None
        proposal = entry.file_roles["proposal"]
        decision = {
            "files": {path: row["role"] for path, row in proposal["files"].items()},
            "tree_digest": proposal["tree_digest"],
        }
        await documents.store_file_roles_decision(world.material_id, decision=decision)
        job = await enqueue_ingestion(
            redis=_Queue(),  # type: ignore[arg-type]
            session=session,
            tenant_id=world.tenant_id,
            node_id=world.course_id,
            material_id=world.material_id,
            source_type="code",
            source_url=_URL,
        )
    processor = CodeProcessor()
    models = Models(
        safety=AsyncMock(
            return_value=SafetyResult(
                is_safe=True, violations=[], confidence=0.9, reasoning="fine"
            )
        ),
        macro=AsyncMock(side_effect=_summary_of(processor)),
    )
    with (
        patch("course_supporter.api.tasks.create_heavy_steps"),
        patch(
            "course_supporter.api.tasks.create_processors",
            return_value={SourceType.CODE: processor},
        ),
        patch(
            "course_supporter.security.stage2.run_stage2_safety_check",
            new=models.safety,
        ),
        patch.object(processor, "process_macro", new=models.macro),
    ):
        await arq_ingest_material(
            _ctx(sessions, storage),
            str(job.id),
            str(world.material_id),
            "code",
            _URL,
        )
    return job.id, models


async def test_preparation_writes_no_estimate_and_takes_no_reserve(
    session_factory: Sessions, world: World, tmp_path: Path
) -> None:
    await _buy(session_factory, world.author, 500)

    job_id = await _prepare(session_factory, _Storage(tmp_path), world)

    assert (await _job(session_factory, job_id)).status == "complete"
    assert await _estimates(session_factory, job_id) == []
    assert await _reservations(session_factory, world.author) == []
    assert await _available(session_factory, world.author) == 500


async def test_an_author_without_units_prepares_and_is_refused_at_processing(
    session_factory: Sessions, world: World, tmp_path: Path
) -> None:
    storage = _Storage(tmp_path)

    prep_id = await _prepare(session_factory, storage, world)

    assert (await _job(session_factory, prep_id)).status == "complete"
    async with session_factory() as session:
        entry = await session.get(AuthoredDocument, world.material_id)
        assert entry is not None and entry.file_roles is not None
        assert set(entry.file_roles["proposal"]["files"]) == {"main.py", "README.md"}
        assert entry.error_message is None

    job_id, models = await _decide_and_process(session_factory, storage, world)

    job = await _job(session_factory, job_id)
    assert (job.status, job.error_category) == ("failed", "insufficient_units")
    models.safety.assert_not_awaited()
    models.macro.assert_not_awaited()
    assert await _reservations(session_factory, world.author) == []


async def test_preparation_and_processing_take_one_reserve_and_close_it(
    session_factory: Sessions, world: World, tmp_path: Path
) -> None:
    await _buy(session_factory, world.author, 500)
    storage = _Storage(tmp_path)
    prep_id = await _prepare(session_factory, storage, world)

    job_id, models = await _decide_and_process(session_factory, storage, world)

    assert (await _job(session_factory, job_id)).status == "complete"
    models.macro.assert_awaited_once()
    assert await _estimates(session_factory, prep_id) == []
    assert len(await _estimates(session_factory, job_id)) == 1
    [reserve] = await _reservations(session_factory, world.author)
    assert reserve.action_key == processing_key(job_id)
    assert reserve.units > 0
    assert reserve.finished_at is not None
