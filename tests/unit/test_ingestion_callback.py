"""Tests for IngestionCallback service."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from structlog.testing import capture_logs

from course_supporter.ingestion_callback import IngestionCallback

# Patch targets — imports inside ingestion_callback functions
_ENTRY_REPO = (
    "course_supporter.storage.authored_document_repository.AuthoredDocumentRepository"
)
_SUMMARY_REPO = (
    "course_supporter.storage.document_summary_repository.DocumentSummaryRepository"
)
_SEGMENT_REPO = (
    "course_supporter.storage.document_segment_repository.DocumentSegmentRepository"
)


def _mock_session_factory() -> MagicMock:
    """Create a mock async_sessionmaker that yields an AsyncMock session."""
    session = AsyncMock()
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    # Orphan-Summary observer (task 2.4.6) runs the real
    # DocumentSummaryRepository over this session: default to "no orphan
    # summary" so failure-path tests that do not patch it stay clean.
    _no_orphan_result = MagicMock()
    _no_orphan_result.scalar_one_or_none.return_value = None
    session.execute = AsyncMock(return_value=_no_orphan_result)

    ctx_manager = AsyncMock()
    ctx_manager.__aenter__ = AsyncMock(return_value=session)
    ctx_manager.__aexit__ = AsyncMock(return_value=False)

    factory = MagicMock(return_value=ctx_manager)
    factory._mock_session = session  # expose for assertions
    return factory


def _make_callback(
    factory: MagicMock | None = None,
) -> tuple[IngestionCallback, MagicMock]:
    """Create an IngestionCallback with a mock session factory."""
    factory = factory or _mock_session_factory()
    callback = IngestionCallback(factory)
    return callback, factory


class TestOnSuccess:
    """IngestionCallback.on_success — domain-only (complete_processing); the
    seam owns the Job.status → complete transition."""

    async def test_material_processing_completed(self) -> None:
        """AuthoredDocument complete_processing called with the entry id only."""
        callback, _ = _make_callback()
        jid = uuid.uuid4()
        mid = uuid.uuid4()

        with patch(_ENTRY_REPO) as entry_cls:
            entry_cls.return_value.complete_processing = AsyncMock()

            await callback.on_success(job_id=jid, material_id=mid)

        entry_cls.return_value.complete_processing.assert_awaited_once()
        call_args = entry_cls.return_value.complete_processing.call_args
        assert call_args.args[0] == mid
        assert call_args.kwargs == {}

    async def test_session_committed(self) -> None:
        """Session is committed after complete_processing."""
        callback, factory = _make_callback()
        session = factory._mock_session

        with patch(_ENTRY_REPO) as entry_cls:
            entry_cls.return_value.complete_processing = AsyncMock()
            await callback.on_success(job_id=uuid.uuid4(), material_id=uuid.uuid4())

        session.commit.assert_awaited_once()

    async def test_does_not_write_job_status(self) -> None:
        """L2 invariant: on_success carries only the domain half — it only
        touches the AuthoredDocument repo; the seam owns the Job (L4 removed the
        callback's JobRepository dependency entirely)."""
        callback, factory = _make_callback()
        session = factory._mock_session

        with patch(_ENTRY_REPO) as entry_cls:
            entry_cls.return_value.complete_processing = AsyncMock()
            await callback.on_success(job_id=uuid.uuid4(), material_id=uuid.uuid4())

        entry_cls.assert_called_once_with(session)


class TestOnFailure:
    """IngestionCallback.on_failure — error path."""

    async def test_does_not_write_job_status(self) -> None:
        """L2 invariant: on_failure carries only the domain half — it never
        writes the Job (the seam wrote `failed` durably before this runs)."""
        callback, _ = _make_callback()

        with patch(_ENTRY_REPO) as entry_cls:
            entry_cls.return_value.fail_processing = AsyncMock()

            await callback.on_failure(
                job_id=uuid.uuid4(), material_id=uuid.uuid4(), error_message="e"
            )

        # L4 removed the callback's JobRepository entirely — the domain half
        # (fail_processing) runs; the seam owns the Job terminal.
        entry_cls.return_value.fail_processing.assert_awaited_once()

    async def test_material_updated_to_error(self) -> None:
        """AuthoredDocument fail_processing called with error message."""
        callback, _ = _make_callback()
        jid = uuid.uuid4()
        mid = uuid.uuid4()
        error = "Whisper timeout"

        with (
            patch(_ENTRY_REPO) as entry_cls,
        ):
            entry_cls.return_value.fail_processing = AsyncMock()

            await callback.on_failure(job_id=jid, material_id=mid, error_message=error)

        entry_cls.return_value.fail_processing.assert_awaited_once_with(
            mid, error_message=error, error_category=None
        )

    async def test_commits_in_two_durable_tiers(self) -> None:
        """Happy path commits twice: material visibility, then cleanup.

        L2: the Job → failed terminal moved to the seam (a third commit is no
        longer here). What remains is the independent material-visibility commit
        (fail_processing) + the best-effort cleanup commit (orphan /
        soft-delete).
        """
        callback, factory = _make_callback()
        session = factory._mock_session

        with (
            patch(_ENTRY_REPO) as entry_cls,
        ):
            entry_cls.return_value.fail_processing = AsyncMock()

            await callback.on_failure(
                job_id=uuid.uuid4(),
                material_id=uuid.uuid4(),
                error_message="some error",
            )

        assert session.commit.await_count == 2

    async def test_repo_receives_session(self) -> None:
        """The AuthoredDocument repository is instantiated with the session."""
        callback, factory = _make_callback()
        session = factory._mock_session

        with patch(_ENTRY_REPO) as entry_cls:
            entry_cls.return_value.fail_processing = AsyncMock()

            await callback.on_failure(
                job_id=uuid.uuid4(),
                material_id=uuid.uuid4(),
                error_message="error",
            )

        entry_cls.assert_called_once_with(session)


class TestOnFailureStage2Discrimination:
    """Phase 2.1 C6 — ``error_category`` discriminator branches.

    Confirms KD-2.1-P contract: only ``STAGE2_REJECTED`` triggers an
    additional cascade soft-delete; infrastructure failures (ratify
    item E) and any other category leave the entity intact.
    """

    async def test_stage2_rejected_triggers_soft_delete(self) -> None:
        """STAGE2_REJECTED branch calls _soft_delete_rejected_document."""
        from course_supporter.security.exceptions import ErrorCategory

        callback, _ = _make_callback()
        jid = uuid.uuid4()
        mid = uuid.uuid4()

        with (
            patch(_ENTRY_REPO) as entry_cls,
            patch.object(
                callback, "_soft_delete_rejected_document", new_callable=AsyncMock
            ) as mock_soft_delete,
        ):
            entry_cls.return_value.fail_processing = AsyncMock()

            await callback.on_failure(
                job_id=jid,
                material_id=mid,
                error_message="off-topic content rejected",
                error_category=ErrorCategory.STAGE2_REJECTED,
            )

        mock_soft_delete.assert_awaited_once()
        call_kwargs = mock_soft_delete.call_args.kwargs
        assert call_kwargs["material_id"] == mid

    async def test_no_category_preserves_legacy_flow(self) -> None:
        """error_category=None does NOT trigger soft-delete."""
        callback, _ = _make_callback()

        with (
            patch(_ENTRY_REPO) as entry_cls,
            patch.object(
                callback, "_soft_delete_rejected_document", new_callable=AsyncMock
            ) as mock_soft_delete,
        ):
            entry_cls.return_value.fail_processing = AsyncMock()

            await callback.on_failure(
                job_id=uuid.uuid4(),
                material_id=uuid.uuid4(),
                error_message="infrastructure timeout",
                error_category=None,
            )

        mock_soft_delete.assert_not_awaited()
        entry_cls.return_value.fail_processing.assert_awaited_once()

    async def test_other_category_does_not_trigger_soft_delete(self) -> None:
        """Non-STAGE2_REJECTED categories preserve legacy flow.

        Stage 1 synchronous rejections (PROMPT_INJECTION etc) carry
        a category but should NOT cascade soft-delete — the document
        was rejected before any LLM call, no Stage 2 row to anchor.
        Future C6+ extensions of this branch must opt-in explicitly.
        """
        from course_supporter.security.exceptions import ErrorCategory

        callback, _ = _make_callback()

        with (
            patch(_ENTRY_REPO) as entry_cls,
            patch.object(
                callback, "_soft_delete_rejected_document", new_callable=AsyncMock
            ) as mock_soft_delete,
        ):
            entry_cls.return_value.fail_processing = AsyncMock()

            await callback.on_failure(
                job_id=uuid.uuid4(),
                material_id=uuid.uuid4(),
                error_message="regex prompt-injection match",
                error_category=ErrorCategory.PROMPT_INJECTION,
            )

        mock_soft_delete.assert_not_awaited()
        entry_cls.return_value.fail_processing.assert_awaited_once()


class TestOnFailureOrphanSummaryObserver:
    """on_failure orphan-Summary observer (task 2.4.6, Q4 / DD-2.4-G).

    Read-only: warns when the document's active DocumentSummary has no active
    segment. The rule against a real database is in
    ``tests/integration/test_arq_task_e2e.py``.
    """

    async def test_warns_when_the_active_summary_has_no_segments(self) -> None:
        callback, _ = _make_callback()
        jid, mid, sid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        summary = MagicMock()
        summary.id = sid

        with (
            patch(_ENTRY_REPO) as entry_cls,
            patch(_SUMMARY_REPO) as summary_cls,
            patch(_SEGMENT_REPO) as segment_cls,
            capture_logs() as logs,
        ):
            entry_cls.return_value.fail_processing = AsyncMock()
            summary_cls.return_value.get_by_authored_document_id = AsyncMock(
                return_value=summary
            )
            segment_cls.return_value.has_active = AsyncMock(return_value=False)
            await callback.on_failure(
                job_id=jid, material_id=mid, error_message="pass 2b blew up"
            )

        segment_cls.return_value.has_active.assert_awaited_once_with(sid)
        summary_cls.return_value.get_by_authored_document_id.assert_awaited_once_with(
            mid
        )
        orphan_events = [
            e for e in logs if e["event"] == "ingestion_orphan_summary_detected"
        ]
        assert len(orphan_events) == 1
        assert orphan_events[0]["summary_id"] == str(sid)
        assert orphan_events[0]["material_id"] == str(mid)
        assert orphan_events[0]["error"] == "pass 2b blew up"

    async def test_silent_when_the_active_summary_has_segments(self) -> None:
        """A failed reprocess keeps the previous summary whole -> no warning."""
        callback, _ = _make_callback()

        with (
            patch(_ENTRY_REPO) as entry_cls,
            patch(_SUMMARY_REPO) as summary_cls,
            patch(_SEGMENT_REPO) as segment_cls,
            capture_logs() as logs,
        ):
            entry_cls.return_value.fail_processing = AsyncMock()
            summary_cls.return_value.get_by_authored_document_id = AsyncMock(
                return_value=MagicMock(id=uuid.uuid4())
            )
            segment_cls.return_value.has_active = AsyncMock(return_value=True)
            await callback.on_failure(
                job_id=uuid.uuid4(),
                material_id=uuid.uuid4(),
                error_message="pass 2b blew up",
            )

        assert not [
            e for e in logs if e["event"] == "ingestion_orphan_summary_detected"
        ]

    async def test_silent_when_no_summary(self) -> None:
        """First processing failed: no summary at all -> no warning."""
        callback, _ = _make_callback()

        with (
            patch(_ENTRY_REPO) as entry_cls,
            patch(_SUMMARY_REPO) as summary_cls,
            capture_logs() as logs,
        ):
            entry_cls.return_value.fail_processing = AsyncMock()
            summary_cls.return_value.get_by_authored_document_id = AsyncMock(
                return_value=None
            )
            await callback.on_failure(
                job_id=uuid.uuid4(),
                material_id=uuid.uuid4(),
                error_message="stage 1 rejected",
            )

        assert not [
            e for e in logs if e["event"] == "ingestion_orphan_summary_detected"
        ]


class TestOnSuccessErrors:
    """IngestionCallback.on_success — error propagation."""

    async def test_material_not_found_propagates(self) -> None:
        """ValueError from entry repo propagates to caller."""
        callback, _ = _make_callback()

        with patch(_ENTRY_REPO) as entry_cls:
            entry_cls.return_value.complete_processing = AsyncMock(
                side_effect=ValueError("AuthoredDocument not found: xxx")
            )

            with pytest.raises(ValueError, match="AuthoredDocument not found"):
                await callback.on_success(
                    job_id=uuid.uuid4(),
                    material_id=uuid.uuid4(),
                )


class TestOnFailureResilience:
    """on_failure tiered-durability guard (task 3.3c-B, Vector 2; L2-updated).

    The Job → failed terminal is the seam's (durable, terminal-first). What
    remains here are two guarded domain tiers: material visibility
    (``fail_processing``, its own commit) BEFORE the best-effort cleanup
    (orphan observer / Stage 2 reject soft-delete). Neither tier's failure
    propagates out of the callback, and a material-visibility commit is never
    undone by a cleanup blow-up.
    """

    async def test_material_visibility_failure_is_swallowed(self) -> None:
        """A fail_processing blow-up is logged, not raised — the Job terminal is
        already the seam's (durable), so nothing is stranded; the cleanup tier
        still commits."""
        callback, factory = _make_callback()
        session = factory._mock_session
        error = "fail_processing db hiccup"

        with (
            patch(_ENTRY_REPO) as entry_cls,
            capture_logs() as logs,
        ):
            entry_cls.return_value.fail_processing = AsyncMock(
                side_effect=RuntimeError("db hiccup")
            )

            # Must NOT raise despite the material-visibility RuntimeError.
            await callback.on_failure(
                job_id=uuid.uuid4(), material_id=uuid.uuid4(), error_message=error
            )

        # Visibility tier rolled back; the best-effort cleanup tier still commits.
        assert session.commit.await_count == 1
        session.rollback.assert_awaited()
        # log.exception keeps the traceback for the unexpected failure (💡-A).
        events = [
            e
            for e in logs
            if e["event"] == "ingestion_failure_material_visibility_skipped"
        ]
        assert events
        assert events[0]["log_level"] == "error"
        assert events[0].get("exc_info")

    async def test_secondary_cleanup_failure_keeps_material_visible(self) -> None:
        """A best-effort cleanup blow-up does not hide the material.

        Core invariant: material visibility (fail_processing) commits BEFORE the
        best-effort cleanup (orphan-Summary observer / Stage 2 reject
        soft-delete), so a cleanup exception cannot leave the AuthoredDocument in
        an invisible ``pending`` state. Here the orphan-Summary observer raises
        (the dependent-job cascade this test formerly used was removed in L4).
        """
        callback, factory = _make_callback()
        session = factory._mock_session
        jid = uuid.uuid4()
        mid = uuid.uuid4()
        error = "cleanup exploded"

        with (
            patch(_ENTRY_REPO) as entry_cls,
            patch(_SUMMARY_REPO) as summary_cls,
            capture_logs() as logs,
        ):
            entry_cls.return_value.fail_processing = AsyncMock()
            summary_cls.return_value.get_by_authored_document_id = AsyncMock(
                side_effect=RuntimeError("observer boom")
            )

            # Must NOT raise despite the cleanup RuntimeError.
            await callback.on_failure(job_id=jid, material_id=mid, error_message=error)

        # Material visibility persisted (its own commit) before the cleanup blew up.
        entry_cls.return_value.fail_processing.assert_awaited_once_with(
            mid, error_message=error, error_category=None
        )
        assert session.commit.await_count == 1
        # log.exception keeps the traceback for the unexpected failure (💡-A).
        events = [
            e for e in logs if e["event"] == "ingestion_failure_secondary_skipped"
        ]
        assert events
        assert events[0]["log_level"] == "error"
        assert events[0].get("exc_info")


class TestCallbackIntegrationWithArqTask:
    """Verify arq_ingest_material delegates to IngestionCallback."""

    async def test_success_delegates_to_callback(self) -> None:
        """On successful processing, callback.on_success is called."""
        from course_supporter.api.tasks import arq_ingest_material

        jid = uuid.uuid4()
        mid = uuid.uuid4()
        mock_doc = MagicMock()
        mock_doc.model_dump_json.return_value = '{"content": "ok"}'
        # metadata must be a real dict so .get() returns None (no
        # detected_language to cache).
        mock_doc.metadata = {}
        chunk = MagicMock()
        chunk.text = "Source content"
        mock_doc.chunks = [chunk]

        from course_supporter.ingestion.schemas import DocumentSummaryDraft
        from course_supporter.security.schemas import SafetyResult

        mock_processor = MagicMock()
        mock_processor.process_raw = AsyncMock(return_value=mock_doc)
        mock_processor.process_macro = AsyncMock(
            return_value=DocumentSummaryDraft(
                title="t",
                description="d",
                main_concepts=[],
                secondary_concepts=[],
            )
        )
        mock_processor.process_detail = AsyncMock(return_value=[])

        session = AsyncMock()
        session.commit = AsyncMock()
        session.rollback = AsyncMock()

        ctx_manager = AsyncMock()
        ctx_manager.__aenter__ = AsyncMock(return_value=session)
        ctx_manager.__aexit__ = AsyncMock(return_value=False)

        factory = MagicMock(return_value=ctx_manager)

        mock_entry = MagicMock()
        mock_entry.source_url = "https://example.com"
        mock_entry.course_node_id = uuid.uuid4()

        ctx = {
            "session_factory": factory,
            "stage_router": MagicMock(),
            "redis": MagicMock(),
        }

        _arq_job_repo = "course_supporter.storage.job_repository.JobRepository"
        _arq_entry_repo = (
            "course_supporter.storage.authored_document_repository"
            ".AuthoredDocumentRepository"
        )
        _arq_node_repo = (
            "course_supporter.storage.course_node_repository.CourseNodeRepository"
        )
        _arq_summary_repo = (
            "course_supporter.storage.document_summary_repository"
            ".DocumentSummaryRepository"
        )
        _arq_segment_repo = (
            "course_supporter.storage.document_segment_repository"
            ".DocumentSegmentRepository"
        )
        _factory = "course_supporter.api.tasks.create_processors"
        _heavy = "course_supporter.api.tasks.create_heavy_steps"
        _stage2 = "course_supporter.security.stage2.run_stage2_safety_check"

        safe_verdict = SafetyResult(
            is_safe=True,
            violations=[],
            confidence=0.9,
            reasoning="benign",
        )

        with (
            patch("course_supporter.ingestion_callback.IngestionCallback") as cb_cls,
            patch("course_supporter.job_priority.check_work_window"),
            patch(_arq_job_repo) as job_cls,
            patch(_arq_entry_repo) as entry_cls,
            patch(_arq_node_repo) as node_cls,
            patch(_arq_summary_repo) as summary_cls,
            patch(_arq_segment_repo) as segment_cls,
            patch(_heavy),
            patch(_factory, return_value={"web": mock_processor}),
            patch(
                "course_supporter.api.tasks.set_tenant_from_job",
                new=AsyncMock(),
            ),
            patch(_stage2, new=AsyncMock(return_value=safe_verdict)),
        ):
            job_cls.return_value.update_status = AsyncMock()
            job_cls.return_value.update_stage = AsyncMock()
            entry_cls.return_value.get_by_id = AsyncMock(return_value=mock_entry)
            entry_cls.return_value.set_pending = AsyncMock()
            entry_cls.return_value.store_safety_result = AsyncMock()
            node_cls.return_value.get_root_for = AsyncMock(
                return_value=MagicMock(title="t", description="d")
            )
            node_cls.return_value.get_by_id = AsyncMock(
                return_value=MagicMock(title="t", description="d")
            )
            summary_cls.return_value.create = AsyncMock(
                return_value=MagicMock(id=uuid.uuid4()),
            )
            segment_cls.return_value.create_batch = AsyncMock(return_value=[])
            cb_cls.return_value.on_success = AsyncMock()
            cb_cls.return_value.on_failure = AsyncMock()

            # Body via __wrapped__ (bypass the DB-backed seam); on success it
            # delegates the domain completion to callback.on_success.
            await arq_ingest_material.__wrapped__(
                ctx, str(jid), str(mid), "web", "https://example.com"
            )

        cb_cls.return_value.on_success.assert_awaited_once()
        call_kwargs = cb_cls.return_value.on_success.call_args.kwargs
        assert call_kwargs["job_id"] == jid
        assert call_kwargs["material_id"] == mid
