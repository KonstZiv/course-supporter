"""End-to-end integration tests for arq_ingest_material with real DB.

Calls the task function directly (no real ARQ worker) with a real
session_factory and mocked processor. Verifies the full DB state
transitions for success and failure paths.

Requires ``docker compose up -d`` (PostgreSQL).
Run with: ``uv run pytest tests/integration/test_arq_task_e2e.py --run-db -v``
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from course_supporter.api.routes._portal_shared import material_label
from course_supporter.api.tasks import arq_ingest_material
from course_supporter.models.source import SourceType
from course_supporter.storage.authored_document_repository import (
    AuthoredDocumentRepository,
)
from course_supporter.storage.course_node_repository import CourseNodeRepository
from course_supporter.storage.document_summary_repository import (
    DocumentSummaryRepository,
)
from course_supporter.storage.job_repository import JobRepository
from course_supporter.storage.orm import DocumentSegment, DocumentSummary, Job

pytestmark = pytest.mark.requires_db

_FACTORY = "course_supporter.api.tasks.create_processors"
_HEAVY = "course_supporter.api.tasks.create_heavy_steps"
_ORPHAN_EVENT = "ingestion_orphan_summary_detected"


def _build_ctx(
    session_factory: async_sessionmaker[AsyncSession],
) -> dict[str, Any]:
    """Build a minimal ARQ worker context dict.

    ``redis`` is the ArqRedis pool that arq injects into every job ctx
    (the shared task unpacks it for the audio/video processor factory,
    task 2.4.2); mocked here since this factory is patched out.
    """
    return {
        "session_factory": session_factory,
        "stage_router": MagicMock(),
        "redis": MagicMock(),
    }


def _mock_processors(
    *,
    content: str = '{"sections": []}',
    detected_language: str | None = None,
) -> dict[SourceType, MagicMock]:
    """Create a processors dict with a mock processor instance.

    ``detected_language`` controls ``doc.metadata["detected_language"]``
    so callers can cover both the no-detect path and the STT auto-detect
    cache path. ``metadata`` is set to a real dict to prevent MagicMock
    auto-mocking from producing unserialisable values for downstream SQL.

    Phase 2.1 C7 — Pass 2b is exercised end-to-end: the mocked
    ``process_macro`` returns a ``DocumentSummaryDraft`` carrying segment
    drafts (with offsets that line up to the chunk text), and
    ``process_detail`` is a real ``AsyncMock`` returning the same drafts
    with ``content`` pre-filled. The integration test asserts both
    ``DocumentSummary`` and N ``DocumentSegment`` rows persist with
    cascade hash propagation reaching the root CourseNode.
    """
    from course_supporter.ingestion.schemas import (
        DocumentSegmentDraft,
        DocumentSummaryDraft,
    )
    from course_supporter.models.source import (
        ChunkType,
        ContentChunk,
        SourceDocument,
    )

    # Real SourceDocument so ``doc.assemble_text()`` /
    # ``doc.model_dump_json()`` / ``doc.metadata`` / ``doc.chunks`` all
    # behave under Pass 2b wiring (api/tasks.py calls
    # ``processor.process_detail(doc, summary_draft)`` and then
    # ``DocumentSegmentRepository.create_batch(..., source_doc=doc)``
    # which invokes ``doc.assemble_text()``). The ``content`` argument
    # is retained for backwards-compatible signature; Pydantic's own
    # JSON serialisation supplies the on_success payload.
    real_doc = SourceDocument(
        source_type=SourceType.WEB,
        source_url="https://example.com/e2e",
        chunks=[
            ContentChunk(
                chunk_type=ChunkType.WEB_CONTENT,
                text="Educational test content body one.",
                index=0,
            ),
            ContentChunk(
                chunk_type=ChunkType.WEB_CONTENT,
                text="Educational test content body two.",
                index=1,
            ),
        ],
        metadata=(
            {"detected_language": detected_language}
            if detected_language is not None
            else {}
        ),
    )
    _ = content  # parameter kept for legacy callers; serialisation is real

    # Segment drafts cover the real_doc.assemble_text() output
    # (70 chars: 34 + "\n\n" + 34) per fixup 2.1.7.2 server-side
    # coverage assertion. Content pre-filled so process_detail is a
    # straight passthrough -- this test verifies repository
    # materialisation, not slicing (that lives in unit tests).
    seg_drafts = [
        DocumentSegmentDraft(
            order=0,
            start_pos=0,
            end_pos=36,
            title="Seg A",
            description="First test segment.",
            main_concepts=["alpha"],
            secondary_concepts=[],
            content="seg A body",
        ),
        DocumentSegmentDraft(
            order=1,
            start_pos=36,
            end_pos=70,
            title="Seg B",
            description="Second test segment.",
            main_concepts=["beta"],
            secondary_concepts=["gamma"],
            content="seg B body",
        ),
    ]

    processor = MagicMock()
    processor.process_raw = AsyncMock(return_value=real_doc)
    processor.process_macro = AsyncMock(
        return_value=DocumentSummaryDraft(
            title="t",
            description="d",
            main_concepts=["alpha", "beta"],
            secondary_concepts=["gamma"],
            # Fixup 2.1.7.2: content_char_count derived server-side
            # from doc.assemble_text() — no longer a Pydantic field on
            # the draft.
            segments=seg_drafts,
        )
    )
    processor.process_detail = AsyncMock(return_value=seg_drafts)
    return {SourceType.WEB: processor}


def _failing_processors(
    *,
    error: str = "Processing failed",
) -> dict[SourceType, MagicMock]:
    """Create a processors dict with a processor that raises."""
    processor = MagicMock()
    processor.process_raw = AsyncMock(side_effect=RuntimeError(error))
    return {SourceType.WEB: processor}


class TestArqIngestMaterialE2E:
    """End-to-end arq_ingest_material with real DB, mocked processor."""

    @pytest.mark.parametrize(
        ("detected_language", "expected_language"),
        [
            pytest.param(None, "ukr", id="no_detection"),
            pytest.param("uk", "ukr", id="with_detection_cached"),
        ],
    )
    async def test_inheritance_dominates_over_stt_detection(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        committed_seeds: dict[str, uuid.UUID],
        detected_language: str | None,
        expected_language: str | None,
    ) -> None:
        """In a rooted course STT-detected language does NOT override
        the course language — the root is the authority (task 2.4.13).

        Pre-task-2.4.13 this test exercised the STT auto-detect
        cache-back path: an entry seeded with ``language=NULL`` would
        inherit nothing from the root (root could have NULL language),
        the STT call would surface a detection, and
        ``set_language_if_unset`` would persist it. After task 2.4.13
        landed the CHECK ``course_nodes_root_language_required`` and
        the entry/root inheritance block in ``api/tasks.py``, the
        cache-back path is unreachable on a rooted course:

        * the root **always** has a ``default_language`` (CHECK
          guaranteed), so inheritance fires before STT runs and the
          entry is persisted with the root's language;
        * ``set_language_if_unset`` then sees a non-NULL language and
          is a no-op regardless of whether STT detected anything.

        Both parametrisations therefore converge on the root's
        language (``"ukr"`` per the ``committed_seeds`` fixture
        default, mirroring the production CHECK-required value). The
        test now locks the inheritance-dominates invariant from task
        2.4.13 рішення 1.

        Task 2.4.21 removed the cache-back path entirely (DD-2.4-N
        closure): the 2.4.13 inheritance invariant is now the sole
        guarantee that the entry persists with the root's language.
        """
        mid = committed_seeds["material_id"]
        tid = committed_seeds["tenant_id"]
        nid = committed_seeds["course_node_id"]

        # Create job in DB
        async with session_factory() as session:
            job_repo = JobRepository(session)
            job = await job_repo.create(
                tenant_id=tid,
                course_node_id=nid,
                job_type="document_processing",
            )
            await session.commit()
            job_id = job.id

        content = '{"sections": [{"title": "E2E Test"}]}'
        ctx = _build_ctx(session_factory)

        from course_supporter.security.schemas import SafetyResult

        safe_verdict = SafetyResult(
            is_safe=True,
            violations=[],
            confidence=0.95,
            reasoning="benign",
        )

        with (
            patch(
                "course_supporter.job_priority.check_work_window",
            ),
            patch(_HEAVY),
            patch(
                _FACTORY,
                return_value=_mock_processors(
                    content=content,
                    detected_language=detected_language,
                ),
            ),
            patch(
                "course_supporter.security.stage2.run_stage2_safety_check",
                new=AsyncMock(return_value=safe_verdict),
            ),
        ):
            await arq_ingest_material(
                ctx,
                str(job_id),
                str(mid),
                "web",
                "https://example.com/e2e",
            )

        # Verify final DB state
        async with session_factory() as session:
            job_repo = JobRepository(session)
            mat_repo = AuthoredDocumentRepository(session)

            final_job = await job_repo.get_by_id(job_id)
            final_mat = await mat_repo.get_by_id(mid)

        assert final_job is not None
        assert final_job.status == "complete"
        assert final_job.completed_at is not None
        assert final_mat is not None
        assert final_mat.state == "ready"
        assert final_mat.language == expected_language

        # Regression test for the Pass 2a commit gap (vision-side
        # ratified 2026-05-12): without a commit after
        # ``DocumentSummaryRepository.create(...)`` in
        # ``arq_ingest_material`` (now the one that also covers the
        # segments, at the end of Pass 2b), the summary INSERT was rolled
        # back when the task's ``async with session_factory()`` block exited.
        # Verifying persistence (not a mock-spy on ``session.commit``)
        # because persistence is the actual contract the fix enforces.
        async with session_factory() as verify_session:
            result = await verify_session.execute(
                select(DocumentSummary).where(
                    DocumentSummary.authored_document_id == mid
                )
            )
            summary = result.scalar_one_or_none()
        assert summary is not None, "Pass 2a DocumentSummary did not persist"
        assert summary.title == "t"
        assert summary.description == "d"
        # Aggregated document-level concepts survive end-to-end.
        assert summary.main_concepts == ["alpha", "beta"]
        assert summary.secondary_concepts == ["gamma"]

        # Phase 2.1 C7 — Pass 2b materialised DocumentSegment rows with
        # title/description from drafts + cascade hash propagation up to
        # the root CourseNode.
        async with session_factory() as verify_session:
            seg_result = await verify_session.execute(
                select(DocumentSegment)
                .where(DocumentSegment.document_summary_id == summary.id)
                .order_by(DocumentSegment.order)
            )
            segments = list(seg_result.scalars().all())
        assert len(segments) == 2, "Pass 2b did not persist segment rows"
        assert [s.title for s in segments] == ["Seg A", "Seg B"]
        assert [s.content for s in segments] == ["seg A body", "seg B body"]
        assert all(s.content_hash is not None for s in segments)
        assert all(s.course_root_id == summary.course_root_id for s in segments)

        # KD-2.1-F cascade reaches the root: summary + AuthoredDocument
        # + CourseNode root all carry post-Pass-2b content_hash.
        async with session_factory() as verify_session:
            mat_repo = AuthoredDocumentRepository(verify_session)
            node_repo = CourseNodeRepository(verify_session)
            entry = await mat_repo.get_by_id(mid)
            assert entry is not None
            root = await node_repo.get_root_for(entry.course_node_id)
        assert summary.content_hash is not None
        assert entry.content_hash is not None
        assert root is not None
        assert root.content_hash is not None

    async def test_failure_full_lifecycle(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        committed_seeds: dict[str, uuid.UUID],
    ) -> None:
        """Full failure: queued->failed, pending->error, error_message.

        1. Seed Job (queued) + Material (pending) in DB.
        2. Mock processor to raise an exception.
        3. Call arq_ingest_material with real ctx.
        4. Assert DB: Job=failed, Material=error, error_message set.
        """
        mid = committed_seeds["material_id"]
        tid = committed_seeds["tenant_id"]
        nid = committed_seeds["course_node_id"]

        async with session_factory() as session:
            job_repo = JobRepository(session)
            job = await job_repo.create(
                tenant_id=tid,
                course_node_id=nid,
                job_type="document_processing",
            )
            await session.commit()
            job_id = job.id

        error_msg = "E2E processor crash"
        ctx = _build_ctx(session_factory)

        with (
            patch(
                "course_supporter.job_priority.check_work_window",
            ),
            patch(_HEAVY),
            patch(
                _FACTORY,
                return_value=_failing_processors(error=error_msg),
            ),
        ):
            await arq_ingest_material(
                ctx,
                str(job_id),
                str(mid),
                "web",
                "https://example.com/e2e-fail",
            )

        # Verify final DB state
        async with session_factory() as session:
            job_repo = JobRepository(session)
            mat_repo = AuthoredDocumentRepository(session)

            final_job = await job_repo.get_by_id(job_id)
            final_mat = await mat_repo.get_by_id(mid)

        assert final_job is not None
        assert final_job.status == "failed"
        assert error_msg in (final_job.error_message or "")
        assert final_job.completed_at is not None

        assert final_mat is not None
        assert final_mat.state == "error"
        assert error_msg in (final_mat.error_message or "")

    async def test_unknown_source_type_fails(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        committed_seeds: dict[str, uuid.UUID],
    ) -> None:
        """Invalid source_type causes failure path.

        The SourceType() constructor raises ValueError for unknown types,
        triggering the on_failure callback.
        """
        mid = committed_seeds["material_id"]
        tid = committed_seeds["tenant_id"]
        nid = committed_seeds["course_node_id"]

        async with session_factory() as session:
            job_repo = JobRepository(session)
            job = await job_repo.create(
                tenant_id=tid,
                course_node_id=nid,
                job_type="document_processing",
            )
            await session.commit()
            job_id = job.id

        ctx = _build_ctx(session_factory)

        with patch(
            "course_supporter.job_priority.check_work_window",
        ):
            await arq_ingest_material(
                ctx,
                str(job_id),
                str(mid),
                "nonexistent_type",
                "https://example.com/bad-type",
            )

        async with session_factory() as session:
            job_repo = JobRepository(session)
            final_job = await job_repo.get_by_id(job_id)

        assert final_job is not None
        assert final_job.status == "failed"
        assert final_job.error_message is not None


class TestReprocessKeepsWhatWasThere:
    """The new summary and its segments replace the old ones together."""

    async def test_failed_pass_2b_leaves_previous_summary_and_segments(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        committed_seeds: dict[str, uuid.UUID],
    ) -> None:
        first = await _run_ingest(session_factory, committed_seeds, _mock_processors())
        assert first == "complete"
        before = await _active_ids(session_factory, committed_seeds["material_id"])
        assert len(before.summaries) == 1
        assert len(before.segments) == 2

        # Pass 2b of the second run returns an offset past the end of the text.
        processors = _mock_processors()
        processor = processors[SourceType.WEB]
        drafts = processor.process_detail.return_value
        processor.process_detail = AsyncMock(
            return_value=[drafts[0], drafts[1].model_copy(update={"end_pos": 9999})]
        )
        with capture_logs() as logs:
            second = await _run_ingest(session_factory, committed_seeds, processors)

        assert second == "failed"
        after = await _active_ids(session_factory, committed_seeds["material_id"])
        assert after == before
        # The previous summary is whole, so it is not reported as an orphan.
        assert _ORPHAN_EVENT not in [e["event"] for e in logs]

    async def test_summary_without_active_segments_is_reported(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        committed_seeds: dict[str, uuid.UUID],
    ) -> None:
        await _run_ingest(session_factory, committed_seeds, _mock_processors())
        left = await _active_ids(session_factory, committed_seeds["material_id"])
        async with session_factory() as session:
            await session.execute(
                update(DocumentSegment)
                .where(DocumentSegment.id.in_(left.segments))
                .values(deleted_at=datetime.now(UTC))
            )
            await session.commit()

        with capture_logs() as logs:
            second = await _run_ingest(
                session_factory, committed_seeds, _failing_processors()
            )

        assert second == "failed"
        reported = [e["summary_id"] for e in logs if e["event"] == _ORPHAN_EVENT]
        assert reported == [str(left.summaries[0])]

    @pytest.mark.parametrize(
        ("authors", "label"),
        [("Моя назва", "Моя назва"), (None, "t")],
        ids=["named-by-its-author", "unnamed"],
    )
    async def test_successful_reprocess_replaces_both(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        committed_seeds: dict[str, uuid.UUID],
        authors: str | None,
        label: str,
    ) -> None:
        """And leaves ``title`` to the author: their name, or none at all."""
        material_id = committed_seeds["material_id"]
        async with session_factory() as session:
            repo = AuthoredDocumentRepository(session)
            document = await repo.get_by_id(material_id)
            assert document is not None
            await repo.update_title(document, title=authors)
            await session.commit()
        await _run_ingest(session_factory, committed_seeds, _mock_processors())
        before = await _active_ids(session_factory, material_id)
        assert await _title_and_label(session_factory, material_id) == (authors, label)

        second = await _run_ingest(session_factory, committed_seeds, _mock_processors())

        assert second == "complete"
        assert await _title_and_label(session_factory, material_id) == (authors, label)
        after = await _active_ids(session_factory, material_id)
        assert len(after.summaries) == 1
        assert len(after.segments) == 2
        assert not set(after.summaries) & set(before.summaries)
        assert not set(after.segments) & set(before.segments)

    async def test_failed_first_processing_leaves_nothing(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        committed_seeds: dict[str, uuid.UUID],
    ) -> None:
        processors = _mock_processors()
        processors[SourceType.WEB].process_detail = AsyncMock(return_value=[])

        status = await _run_ingest(session_factory, committed_seeds, processors)

        assert status == "failed"
        after = await _active_ids(session_factory, committed_seeds["material_id"])
        assert after == _ActiveIds(summaries=[], segments=[])

    async def test_stage_is_visible_while_the_stage_runs(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        committed_seeds: dict[str, uuid.UUID],
    ) -> None:
        """Another session sees the marker during the pass, not after it."""
        seen: list[str | None] = []

        async def _read_stage() -> None:
            async with session_factory() as session:
                seen.append(
                    await session.scalar(
                        select(Job.current_stage).where(
                            Job.course_node_id == committed_seeds["course_node_id"]
                        )
                    )
                )

        processors = _mock_processors()
        processor = processors[SourceType.WEB]
        summary_draft = processor.process_macro.return_value
        segment_drafts = processor.process_detail.return_value

        async def _macro(*_args: Any) -> Any:
            await _read_stage()
            return summary_draft

        async def _detail(*_args: Any) -> Any:
            await _read_stage()
            return segment_drafts

        processor.process_macro = _macro
        processor.process_detail = _detail

        await _run_ingest(session_factory, committed_seeds, processors)

        assert seen == ["extracting_structure", "creating_segments"]

    async def test_failed_stage_marker_does_not_fail_the_processing(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        committed_seeds: dict[str, uuid.UUID],
    ) -> None:
        """The marker is best-effort: its failed write is logged, not raised."""
        real = JobRepository.update_stage

        async def _update_stage(
            self: JobRepository, job_id: uuid.UUID, stage_name: str
        ) -> None:
            # The two markers written in their own session; "checking_safety"
            # belongs to the body's transaction and stays real.
            if stage_name in {"extracting_structure", "creating_segments"}:
                raise RuntimeError("connection lost")
            await real(self, job_id, stage_name)

        with (
            patch.object(JobRepository, "update_stage", _update_stage),
            capture_logs() as logs,
        ):
            status = await _run_ingest(
                session_factory, committed_seeds, _mock_processors()
            )

        assert status == "complete"
        stored = await _active_ids(session_factory, committed_seeds["material_id"])
        assert len(stored.segments) == 2
        assert [
            e["stage"] for e in logs if e["event"] == "stage_marker_write_failed"
        ] == ["extracting_structure", "creating_segments"]


@dataclass(frozen=True)
class _ActiveIds:
    """Ids of a document's active summaries and of all its active segments."""

    summaries: list[uuid.UUID]
    segments: list[uuid.UUID]


async def _active_ids(
    session_factory: async_sessionmaker[AsyncSession], material_id: uuid.UUID
) -> _ActiveIds:
    async with session_factory() as session:
        summaries = await session.execute(
            select(DocumentSummary.id).where(
                DocumentSummary.authored_document_id == material_id,
                DocumentSummary.deleted_at.is_(None),
            )
        )
        segments = await session.execute(
            select(DocumentSegment.id)
            .join(
                DocumentSummary,
                DocumentSegment.document_summary_id == DocumentSummary.id,
            )
            .where(
                DocumentSummary.authored_document_id == material_id,
                DocumentSegment.deleted_at.is_(None),
            )
            .order_by(DocumentSegment.order)
        )
        return _ActiveIds(
            summaries=list(summaries.scalars()), segments=list(segments.scalars())
        )


async def _title_and_label(
    session_factory: async_sessionmaker[AsyncSession], material_id: uuid.UUID
) -> tuple[str | None, str]:
    """The author's name as stored, and what every surface calls the material."""
    async with session_factory() as session:
        document = await AuthoredDocumentRepository(session).get_by_id(material_id)
        names = await DocumentSummaryRepository(session).active_names([material_id])
    assert document is not None
    return document.title, material_label(
        title=document.title,
        summary_title=names[material_id].title,
        filename=document.filename,
        source_type=document.source_type,
        order=document.order,
    )


async def _run_ingest(
    session_factory: async_sessionmaker[AsyncSession],
    seeds: dict[str, uuid.UUID],
    processors: dict[SourceType, MagicMock],
) -> str:
    """Process the seeded material once; return the Job's terminal status."""
    from course_supporter.security.schemas import SafetyResult

    async with session_factory() as session:
        job = await JobRepository(session).create(
            tenant_id=seeds["tenant_id"],
            course_node_id=seeds["course_node_id"],
            job_type="document_processing",
        )
        await session.commit()
        job_id = job.id

    verdict = SafetyResult(
        is_safe=True, violations=[], confidence=0.95, reasoning="benign"
    )
    with (
        patch("course_supporter.job_priority.check_work_window"),
        patch(_HEAVY),
        patch(_FACTORY, return_value=processors),
        patch(
            "course_supporter.security.stage2.run_stage2_safety_check",
            new=AsyncMock(return_value=verdict),
        ),
    ):
        await arq_ingest_material(
            _build_ctx(session_factory),
            str(job_id),
            str(seeds["material_id"]),
            "web",
            "https://example.com/e2e",
        )

    async with session_factory() as session:
        final = await JobRepository(session).get_by_id(job_id)
    assert final is not None
    return final.status
