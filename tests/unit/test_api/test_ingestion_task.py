"""Tests for ARQ-based background ingestion task."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from course_supporter.api.tasks import arq_ingest_material
from course_supporter.ingestion.file_roles import (
    FileRolesStaleError,
    compute_tree_digest,
)
from course_supporter.ingestion.schemas import DocumentSummaryDraft
from course_supporter.models.source import (
    ChunkType,
    ContentChunk,
    SourceDocument,
    SourceType,
)

# These exercise the ingest BODY (pipeline / s3 / slides / callback delegation)
# via ``__wrapped__``, bypassing the L2 execution seam. The seam's Job.status
# lifecycle (active / complete / failed / obsolete) is DB-backed and covered by
# ``test_execution_seam`` + a DB gesture; here the body no longer writes Job
# status (the seam does), so a failure now RAISES out of the body rather than
# being swallowed into ``on_failure``.
_body = arq_ingest_material.__wrapped__

_FACTORY = "course_supporter.api.tasks.create_processors"
_HEAVY = "course_supporter.api.tasks.create_heavy_steps"
_ENTRY_REPO = (
    "course_supporter.storage.authored_document_repository.AuthoredDocumentRepository"
)
_SUMMARY_REPO = (
    "course_supporter.storage.document_summary_repository.DocumentSummaryRepository"
)
_SEGMENT_REPO = (
    "course_supporter.storage.document_segment_repository.DocumentSegmentRepository"
)


def _default_summary_draft() -> DocumentSummaryDraft:
    """Build a minimal valid DocumentSummaryDraft for mock Pass 2a."""
    return DocumentSummaryDraft(
        title="t",
        description="d",
        main_concepts=[],
        secondary_concepts=[],
    )


@pytest.fixture()
def _bypass_tenant_lookup() -> None:  # type: ignore[misc]
    """Bypass set_tenant_from_job when tests use mock session factories."""
    with patch(
        "course_supporter.api.tasks.set_tenant_from_job",
        new=AsyncMock(),
    ):
        yield


def _make_session_factory(session: AsyncMock | None = None) -> MagicMock:
    """Create a mock async_sessionmaker that returns an async ctx manager."""
    if session is None:
        session = AsyncMock()
        session.add = MagicMock()

    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=session)
    ctx.__aexit__ = AsyncMock(return_value=None)

    factory = MagicMock(return_value=ctx)
    return factory


def _make_arq_ctx(
    factory: MagicMock | None = None,
    stage_router: MagicMock | None = None,
) -> dict[str, object]:
    """Build an ARQ worker context dict for testing."""
    return {
        "session_factory": factory or _make_session_factory(),
        "stage_router": stage_router or MagicMock(),
        "redis": MagicMock(),
    }


def _mock_processors(
    doc: SourceDocument | None = None,
    *,
    source_type: SourceType = SourceType.WEB,
    summary_draft: DocumentSummaryDraft | None = None,
) -> dict[SourceType, MagicMock]:
    """Create a processors dict with a mock processor instance."""
    if doc is None:
        doc = SourceDocument(
            source_type=source_type,
            source_url="https://example.com",
        )
    mock_proc = MagicMock()
    mock_proc.process_raw = AsyncMock(return_value=doc)
    mock_proc.process_macro = AsyncMock(
        return_value=summary_draft or _default_summary_draft(),
    )
    mock_proc.process_detail = AsyncMock(return_value=[])
    return {source_type: mock_proc}


def _failing_processors(
    *,
    error: str = "Processing failed",
    source_type: SourceType = SourceType.WEB,
) -> dict[SourceType, MagicMock]:
    """Create a processors dict with a processor that raises."""
    mock_proc = MagicMock()
    mock_proc.process_raw = AsyncMock(side_effect=RuntimeError(error))
    return {source_type: mock_proc}


def _mock_entry(source_url: str = "https://example.com") -> MagicMock:
    """Create a mock AuthoredDocument."""
    entry = MagicMock()
    entry.source_url = source_url
    entry.slide_keys = None
    return entry


def _code_doc() -> SourceDocument:
    """A CODE SourceDocument shaped like CodeProcessor.process_raw's output, so
    ``compute_tree_digest`` is well-defined (the BE8 precondition guard)."""
    return SourceDocument(
        source_type=SourceType.CODE,
        source_url="archive.zip",
        chunks=[
            ContentChunk(
                chunk_type=ChunkType.CODE_FILE,
                text="print('x')",
                index=0,
                metadata={"file_path": "src/app.py", "size_bytes": 20},
            )
        ],
        metadata={
            "description_only_entries": [
                {"path": "package.json", "size": 40, "reason": "build_config"}
            ],
            "excluded_entries": [],
        },
    )


def _code_entry(*, decision_digest: str | None) -> MagicMock:
    """A code AuthoredDocument mock carrying a proposal and, when
    ``decision_digest`` is given, an author decision at that tree_digest."""
    entry = _mock_entry(source_url="archive.zip")
    entry.language = "ukr"
    file_roles: dict[str, object] = {"proposal": {"files": {}, "tree_digest": "p"}}
    if decision_digest is not None:
        file_roles["decision"] = {"files": {}, "tree_digest": decision_digest}
    entry.file_roles = file_roles
    return entry


@pytest.fixture()
def _patch_summary_repo() -> None:  # type: ignore[misc]
    """Auto-patch DocumentSummaryRepository so Pass 2a inside arq_ingest_material
    materialises against a mock (no DB) yielding a usable summary instance."""
    with patch(_SUMMARY_REPO) as cls:
        cls.return_value.create = AsyncMock(
            return_value=MagicMock(id=uuid.uuid4()),
        )
        yield


@pytest.fixture()
def _patch_segment_repo() -> None:  # type: ignore[misc]
    """Auto-patch DocumentSegmentRepository so Pass 2b runs without DB.

    ``create_batch`` returns an empty list; mocked ``process_detail``
    already returns ``[]`` so Pass 2b is a no-op end-to-end for these
    legacy tests that pre-date Phase 2.1 C7.
    """
    with patch(_SEGMENT_REPO) as cls:
        cls.return_value.create_batch = AsyncMock(return_value=[])
        yield


@pytest.fixture()
def _patch_stage2_check() -> None:  # type: ignore[misc]
    """Auto-patch Stage 2 to return is_safe=True (Phase 2.1 C6).

    Pass-through verdict so existing test scenarios (which were
    designed against the pre-C6 flow without LLM safety checks)
    continue covering Pass 2a + callback delegation without a real
    LLM call. Scenarios that want to exercise the reject branch
    re-patch ``run_stage2_safety_check`` directly.
    """
    from course_supporter.security.schemas import SafetyResult

    safe = SafetyResult(
        is_safe=True,
        violations=[],
        confidence=0.95,
        reasoning="benign",
    )
    with patch(
        "course_supporter.security.stage2.run_stage2_safety_check",
        new=AsyncMock(return_value=safe),
    ):
        yield


@pytest.fixture()
def _patch_node_repo_for_stage2() -> MagicMock:  # type: ignore[misc]
    """Auto-patch CourseNodeRepository so Stage 2's course_context build
    resolves root/target nodes without real DB queries.
    """
    with patch(
        "course_supporter.storage.course_node_repository.CourseNodeRepository"
    ) as cls:
        node = MagicMock()
        node.title = "Course"
        node.description = "Desc"
        cls.return_value.get_root_for = AsyncMock(return_value=node)
        cls.return_value.get_by_id = AsyncMock(return_value=node)
        yield cls


@pytest.mark.usefixtures(
    "_bypass_tenant_lookup",
    "_patch_summary_repo",
    "_patch_segment_repo",
    "_patch_stage2_check",
    "_patch_node_repo_for_stage2",
)
class TestArqIngestMaterial:
    """Tests for the ARQ-based arq_ingest_material function."""

    async def test_calls_check_work_window(self) -> None:
        """arq_ingest_material calls check_work_window with correct priority."""
        job_id = str(uuid.uuid4())
        material_id = str(uuid.uuid4())
        factory = _make_session_factory()
        ctx = _make_arq_ctx(factory=factory)

        with (
            patch("course_supporter.job_priority.check_work_window") as mock_check,
            patch(
                "course_supporter.storage.job_repository.JobRepository"
            ) as mock_job_repo_cls,
            patch(_ENTRY_REPO) as mock_entry_cls,
            patch(
                "course_supporter.ingestion_callback.IngestionCallback"
            ) as mock_cb_cls,
            patch(_HEAVY),
            patch(_FACTORY, return_value=_mock_processors()),
        ):
            mock_job_repo_cls.return_value.update_status = AsyncMock()
            mock_job_repo_cls.return_value.update_stage = AsyncMock()
            mock_entry_cls.return_value.get_by_id = AsyncMock(
                return_value=_mock_entry()
            )
            mock_entry_cls.return_value.set_pending = AsyncMock()
            mock_entry_cls.return_value.store_safety_result = AsyncMock()
            mock_cb_cls.return_value.on_success = AsyncMock()
            mock_cb_cls.return_value.on_failure = AsyncMock()

            await _body(
                ctx,
                job_id,
                material_id,
                "web",
                "https://example.com",
                "immediate",
            )

        from course_supporter.job_priority import JobPriority

        mock_check.assert_called_once_with(JobPriority.IMMEDIATE)

    async def test_code_matching_decision_proceeds(self) -> None:
        """BE8 guard: a code doc whose decision covers the current tree passes the
        precondition guard and runs the expensive pipeline (process_macro reached).
        """
        doc = _code_doc()
        proc = _mock_processors(doc, source_type=SourceType.CODE)
        ctx = _make_arq_ctx()
        with (
            patch("course_supporter.job_priority.check_work_window"),
            patch("course_supporter.storage.job_repository.JobRepository") as mjob,
            patch(_ENTRY_REPO) as mentry,
            patch("course_supporter.ingestion_callback.IngestionCallback") as mcb,
            patch(_HEAVY),
            patch(_FACTORY, return_value=proc),
        ):
            mjob.return_value.update_status = AsyncMock()
            mjob.return_value.update_stage = AsyncMock()
            mentry.return_value.get_by_id = AsyncMock(
                return_value=_code_entry(decision_digest=compute_tree_digest(doc)),
            )
            mentry.return_value.set_pending = AsyncMock()
            mentry.return_value.store_safety_result = AsyncMock()
            mcb.return_value.on_success = AsyncMock()
            mcb.return_value.on_failure = AsyncMock()

            await _body(
                ctx, str(uuid.uuid4()), str(uuid.uuid4()), "code", "archive.zip"
            )

        proc[SourceType.CODE].process_macro.assert_awaited_once()

    async def test_code_no_decision_fails_fast(self) -> None:
        """BE8 guard: no author decision → FileRolesStaleError before Stage 2 /
        process_macro (zero LLM)."""
        await self._assert_guard_fires(decision_digest=None)

    async def test_code_stale_decision_fails_fast(self) -> None:
        """BE8 guard: a decision whose tree_digest != the current extraction →
        FileRolesStaleError before Stage 2 / process_macro (zero LLM)."""
        await self._assert_guard_fires(decision_digest="stale-digest")

    async def _assert_guard_fires(self, *, decision_digest: str | None) -> None:
        """The guard raises ``file_roles_stale`` and spends zero LLM (Stage 2 +
        process_macro both unreached)."""
        doc = _code_doc()
        proc = _mock_processors(doc, source_type=SourceType.CODE)
        ctx = _make_arq_ctx()
        with (
            patch("course_supporter.job_priority.check_work_window"),
            patch("course_supporter.storage.job_repository.JobRepository") as mjob,
            patch(_ENTRY_REPO) as mentry,
            patch("course_supporter.ingestion_callback.IngestionCallback"),
            patch(_HEAVY),
            patch(_FACTORY, return_value=proc),
            patch(
                "course_supporter.security.stage2.run_stage2_safety_check",
                new=AsyncMock(),
            ) as msafety,
        ):
            mjob.return_value.update_stage = AsyncMock()
            mentry.return_value.get_by_id = AsyncMock(
                return_value=_code_entry(decision_digest=decision_digest),
            )
            mentry.return_value.set_pending = AsyncMock()
            with pytest.raises(FileRolesStaleError):
                await _body(
                    ctx, str(uuid.uuid4()), str(uuid.uuid4()), "code", "archive.zip"
                )

        # Zero LLM: the guard fires before Stage 2 (safety) and Pass 2a (macro).
        msafety.assert_not_called()
        proc[SourceType.CODE].process_macro.assert_not_called()

    async def test_success_delegates_to_callback(self) -> None:
        """On success: job activated, set_pending called, callback.on_success called."""
        job_id = str(uuid.uuid4())
        material_id = str(uuid.uuid4())
        jid = uuid.UUID(job_id)
        mid = uuid.UUID(material_id)
        factory = _make_session_factory()
        ctx = _make_arq_ctx(factory=factory)

        doc = SourceDocument(
            source_type=SourceType.WEB, source_url="https://example.com"
        )

        with (
            patch("course_supporter.job_priority.check_work_window"),
            patch(
                "course_supporter.storage.job_repository.JobRepository"
            ) as mock_job_cls,
            patch(_ENTRY_REPO) as mock_entry_cls,
            patch(
                "course_supporter.ingestion_callback.IngestionCallback"
            ) as mock_cb_cls,
            patch(_HEAVY),
            patch(_FACTORY, return_value=_mock_processors(doc)),
        ):
            mock_job = mock_job_cls.return_value
            mock_job.update_status = AsyncMock()
            mock_job.update_stage = AsyncMock()
            mock_entry_cls.return_value.get_by_id = AsyncMock(
                return_value=_mock_entry()
            )
            mock_entry_cls.return_value.set_pending = AsyncMock()
            mock_entry_cls.return_value.store_safety_result = AsyncMock()
            mock_cb_cls.return_value.on_success = AsyncMock()
            mock_cb_cls.return_value.on_failure = AsyncMock()

            await _body(ctx, job_id, material_id, "web", "https://example.com")

        # Job → active is the seam's, not the body's; the body links the
        # material (set_pending) and, on success, delegates the domain
        # completion to the callback.
        mock_entry_cls.return_value.set_pending.assert_awaited_once_with(mid, jid)
        mock_cb_cls.return_value.on_success.assert_awaited_once()
        call_kwargs = mock_cb_cls.return_value.on_success.call_args.kwargs
        assert call_kwargs["job_id"] == jid
        assert call_kwargs["material_id"] == mid

    async def test_error_raises_out_of_body(self) -> None:
        """On error the body RAISES (the seam writes Job `failed` + runs the
        failure-domain cascade via its post-terminal callback). The body itself
        does NOT call on_failure — that moved to the seam's on_terminal."""
        job_id = str(uuid.uuid4())
        material_id = str(uuid.uuid4())

        session = AsyncMock()
        session.add = MagicMock()
        factory = _make_session_factory(session)
        ctx = _make_arq_ctx(factory=factory)

        with (
            patch("course_supporter.job_priority.check_work_window"),
            patch(
                "course_supporter.storage.job_repository.JobRepository"
            ) as mock_job_cls,
            patch(_ENTRY_REPO) as mock_entry_cls,
            patch(
                "course_supporter.ingestion_callback.IngestionCallback"
            ) as mock_cb_cls,
            patch(_HEAVY),
            patch(
                _FACTORY,
                return_value=_failing_processors(error="boom"),
            ),
        ):
            mock_job_cls.return_value.update_status = AsyncMock()
            mock_job_cls.return_value.update_stage = AsyncMock()
            mock_entry_cls.return_value.get_by_id = AsyncMock(
                return_value=_mock_entry()
            )
            mock_entry_cls.return_value.set_pending = AsyncMock()
            mock_cb_cls.return_value.on_success = AsyncMock()
            mock_cb_cls.return_value.on_failure = AsyncMock()

            with pytest.raises(RuntimeError, match="boom"):
                await _body(ctx, job_id, material_id, "web", "https://example.com")

        mock_cb_cls.return_value.on_failure.assert_not_awaited()
        mock_cb_cls.return_value.on_success.assert_not_awaited()

    async def test_entry_not_found_raises(self) -> None:
        """A missing AuthoredDocument raises (a normal return would wrongly land
        the seam on `complete`); the seam terminalises it `failed`. No domain
        callback runs from the body."""
        job_id = str(uuid.uuid4())
        material_id = str(uuid.uuid4())
        factory = _make_session_factory()
        ctx = _make_arq_ctx(factory=factory)

        with (
            patch("course_supporter.job_priority.check_work_window"),
            patch(
                "course_supporter.storage.job_repository.JobRepository"
            ) as mock_job_cls,
            patch(_ENTRY_REPO) as mock_entry_cls,
            patch(
                "course_supporter.ingestion_callback.IngestionCallback"
            ) as mock_cb_cls,
            patch(_HEAVY),
            patch(_FACTORY, return_value=_mock_processors()),
        ):
            mock_job_cls.return_value.update_status = AsyncMock()
            mock_job_cls.return_value.update_stage = AsyncMock()
            mock_entry_cls.return_value.get_by_id = AsyncMock(return_value=None)
            mock_cb_cls.return_value.on_success = AsyncMock()
            mock_cb_cls.return_value.on_failure = AsyncMock()

            with pytest.raises(ValueError, match="vanished"):
                await _body(ctx, job_id, material_id, "web", "https://example.com")

        mock_cb_cls.return_value.on_success.assert_not_awaited()
        mock_cb_cls.return_value.on_failure.assert_not_awaited()

    async def test_retry_on_closed_window(self) -> None:
        """NORMAL priority outside window raises arq.Retry."""
        from arq import Retry

        job_id = str(uuid.uuid4())
        material_id = str(uuid.uuid4())
        ctx = _make_arq_ctx()

        with (
            patch(
                "course_supporter.job_priority.check_work_window",
                side_effect=Retry(defer=3600.0),
            ),
            pytest.raises(Retry),
        ):
            await _body(
                ctx,
                job_id,
                material_id,
                "web",
                "https://example.com",
                "normal",
            )

    async def test_s3_url_resolved_before_processing(self) -> None:
        """S3 URL is downloaded and material.source_url is replaced."""
        from pathlib import Path

        import anyio

        job_id = str(uuid.uuid4())
        material_id = str(uuid.uuid4())
        factory = _make_session_factory()

        original_s3_url = "http://localhost:9000/course-materials/courses/f.md"
        mock_entry_obj = MagicMock()
        mock_entry_obj.source_url = original_s3_url

        mock_s3 = MagicMock()
        mock_s3.extract_key = MagicMock(return_value="courses/f.md")
        tmp = Path("/tmp/test-downloaded.md")
        mock_s3.download_file = AsyncMock(return_value=tmp)

        ctx = _make_arq_ctx(factory=factory)
        ctx["s3_client"] = mock_s3

        captured_url: str | None = None

        async def capture_process(mat: object, **kw: object) -> SourceDocument:
            nonlocal captured_url
            captured_url = mat.source_url  # type: ignore[union-attr]
            return SourceDocument(
                source_type=SourceType.TEXT,
                source_url="http://localhost:9000/course-materials/courses/f.md",
            )

        mock_proc = MagicMock()
        mock_proc.process_raw = capture_process
        mock_proc.process_macro = AsyncMock(return_value=_default_summary_draft())
        # process_detail must be awaitable now that the body no longer swallows
        # a mid-pipeline error (the seam raises it) — this is a success-path test.
        mock_proc.process_detail = AsyncMock(return_value=[])
        procs = {SourceType.TEXT: mock_proc}

        with (
            patch("course_supporter.job_priority.check_work_window"),
            patch(
                "course_supporter.storage.job_repository.JobRepository"
            ) as mock_job_cls,
            patch(_ENTRY_REPO) as mock_entry_cls,
            patch(
                "course_supporter.ingestion_callback.IngestionCallback"
            ) as mock_cb_cls,
            patch(_HEAVY),
            patch(_FACTORY, return_value=procs),
            patch.object(anyio.Path, "exists", AsyncMock(return_value=False)),
        ):
            mock_job_cls.return_value.update_status = AsyncMock()
            mock_job_cls.return_value.update_stage = AsyncMock()
            mock_entry_cls.return_value.get_by_id = AsyncMock(
                return_value=mock_entry_obj
            )
            mock_entry_cls.return_value.set_pending = AsyncMock()
            mock_entry_cls.return_value.store_safety_result = AsyncMock()
            mock_cb_cls.return_value.on_success = AsyncMock()
            mock_cb_cls.return_value.on_failure = AsyncMock()

            await _body(
                ctx,
                job_id,
                material_id,
                "text",
                "http://localhost:9000/course-materials/courses/f.md",
            )

        mock_s3.download_file.assert_awaited_once_with("courses/f.md")
        assert captured_url == str(tmp)
        # ORM object source_url must remain unchanged (proxy, not mutation)
        assert mock_entry_obj.source_url == original_s3_url

    async def test_temp_file_cleaned_up_on_success_and_error(self) -> None:
        """Temp file from S3 download is unlinked in finally block."""
        from pathlib import Path

        import anyio

        job_id = str(uuid.uuid4())
        material_id = str(uuid.uuid4())
        factory = _make_session_factory()

        mock_entry_obj = MagicMock()
        mock_entry_obj.source_url = (
            "http://localhost:9000/course-materials/courses/f.md"
        )

        tmp = Path("/tmp/test-cleanup.md")
        mock_s3 = MagicMock()
        mock_s3.extract_key = MagicMock(return_value="courses/f.md")
        mock_s3.download_file = AsyncMock(return_value=tmp)

        ctx = _make_arq_ctx(factory=factory)
        ctx["s3_client"] = mock_s3

        mock_exists = AsyncMock(return_value=True)
        mock_unlink = AsyncMock()

        with (
            patch("course_supporter.job_priority.check_work_window"),
            patch(
                "course_supporter.storage.job_repository.JobRepository"
            ) as mock_job_cls,
            patch(_ENTRY_REPO) as mock_entry_cls,
            patch(
                "course_supporter.ingestion_callback.IngestionCallback"
            ) as mock_cb_cls,
            patch(_HEAVY),
            patch(
                _FACTORY,
                return_value=_failing_processors(
                    error="boom", source_type=SourceType.TEXT
                ),
            ),
            patch.object(anyio.Path, "exists", mock_exists),
            patch.object(anyio.Path, "unlink", mock_unlink),
        ):
            mock_job_cls.return_value.update_status = AsyncMock()
            mock_job_cls.return_value.update_stage = AsyncMock()
            mock_entry_cls.return_value.get_by_id = AsyncMock(
                return_value=mock_entry_obj
            )
            mock_entry_cls.return_value.set_pending = AsyncMock()
            mock_cb_cls.return_value.on_failure = AsyncMock()

            # Failing processor → the body raises; the temp-file cleanup lives in
            # the ``_resolve_s3_url`` finally, so it still runs before the raise.
            with pytest.raises(RuntimeError):
                await _body(
                    ctx,
                    job_id,
                    material_id,
                    "text",
                    "http://localhost:9000/course-materials/courses/f.md",
                )

        mock_unlink.assert_awaited_once_with(missing_ok=True)

    async def test_presentation_persists_slides_on_seam(self) -> None:
        """Phase 6 T3: presentation ingest persists slides + records keys."""
        from course_supporter.ingestion.presentation import (
            PresentationProcessor,
            SlideRaw,
        )

        job_id = str(uuid.uuid4())
        material_id = str(uuid.uuid4())
        mid = uuid.UUID(material_id)

        doc = SourceDocument(
            source_type=SourceType.PRESENTATION,
            source_url="http://localhost:9000/bucket/deck.pdf",
        )
        slides = [
            SlideRaw(slide_number=1, raw_text="a", image_bytes=b"\x89PNG"),
            SlideRaw(slide_number=2, raw_text="b", image_bytes=b"\x89PNG"),
        ]
        # spec=PresentationProcessor → isinstance(...) is True at the seam.
        pres_proc = MagicMock(spec=PresentationProcessor)
        pres_proc.process_raw = AsyncMock(return_value=doc)
        pres_proc.process_macro = AsyncMock(return_value=_default_summary_draft())
        pres_proc.process_detail = AsyncMock(return_value=[])
        pres_proc.rendered_slides = slides

        ctx = _make_arq_ctx()
        ctx["s3_client"] = AsyncMock()
        persist_keys = ["tenants/t/nodes/n/slides/d/0001.webp", "…/0002.webp"]

        with (
            patch("course_supporter.job_priority.check_work_window"),
            patch(
                "course_supporter.storage.job_repository.JobRepository"
            ) as mock_job_cls,
            patch(_ENTRY_REPO) as mock_entry_cls,
            patch(
                "course_supporter.ingestion_callback.IngestionCallback"
            ) as mock_cb_cls,
            patch(_HEAVY),
            patch(_FACTORY, return_value={SourceType.PRESENTATION: pres_proc}),
            patch(
                "course_supporter.ingestion.slide_persist.persist_slide_webps",
                new=AsyncMock(return_value=persist_keys),
            ) as mock_persist,
        ):
            mock_job_cls.return_value.update_status = AsyncMock()
            mock_job_cls.return_value.update_stage = AsyncMock()
            mock_entry_cls.return_value.get_by_id = AsyncMock(
                return_value=_mock_entry()
            )
            mock_entry_cls.return_value.set_pending = AsyncMock()
            mock_entry_cls.return_value.store_safety_result = AsyncMock()
            mock_entry_cls.return_value.set_slide_keys = AsyncMock()
            mock_cb_cls.return_value.on_success = AsyncMock()
            mock_cb_cls.return_value.on_failure = AsyncMock()

            await _body(
                ctx,
                job_id,
                material_id,
                "presentation",
                "http://localhost:9000/bucket/deck.pdf",
            )

        mock_persist.assert_awaited_once()
        assert mock_persist.call_args.kwargs["slides"] is slides
        mock_entry_cls.return_value.set_slide_keys.assert_awaited_once_with(
            mid, slide_keys=persist_keys
        )
        mock_cb_cls.return_value.on_success.assert_awaited_once()

    async def test_presentation_reingest_with_fewer_slides_enqueues_s3_cleanup(
        self,
    ) -> None:
        """DD-6-E: Re-ingesting a presentation with fewer slides enqueues orphaned
        tail slides for S3 cleanup after commit.
        """
        from course_supporter.ingestion.presentation import (
            PresentationProcessor,
            SlideRaw,
        )

        job_id = str(uuid.uuid4())
        material_id = str(uuid.uuid4())
        mid = uuid.UUID(material_id)

        doc = SourceDocument(
            source_type=SourceType.PRESENTATION,
            source_url="http://localhost:9000/bucket/deck.pdf",
        )
        slides = [
            SlideRaw(slide_number=1, raw_text="a", image_bytes=b"\x89PNG"),
        ]
        pres_proc = MagicMock(spec=PresentationProcessor)
        pres_proc.process_raw = AsyncMock(return_value=doc)
        pres_proc.process_macro = AsyncMock(return_value=_default_summary_draft())
        pres_proc.process_detail = AsyncMock(return_value=[])
        pres_proc.rendered_slides = slides

        ctx = _make_arq_ctx()
        ctx["s3_client"] = AsyncMock()
        old_keys = [
            "tenants/t/nodes/n/slides/d/0001.webp",
            "tenants/t/nodes/n/slides/d/0002.webp",
            "tenants/t/nodes/n/slides/d/0003.webp",
        ]
        new_keys = ["tenants/t/nodes/n/slides/d/0001.webp"]

        mock_entry = _mock_entry()
        mock_entry.slide_keys = old_keys
        mock_entry.course_node_id = uuid.uuid4()

        with (
            patch("course_supporter.job_priority.check_work_window"),
            patch(
                "course_supporter.storage.job_repository.JobRepository"
            ) as mock_job_cls,
            patch(_ENTRY_REPO) as mock_entry_cls,
            patch(
                "course_supporter.ingestion_callback.IngestionCallback"
            ) as mock_cb_cls,
            patch(_HEAVY),
            patch(_FACTORY, return_value={SourceType.PRESENTATION: pres_proc}),
            patch(
                "course_supporter.ingestion.slide_persist.persist_slide_webps",
                new=AsyncMock(return_value=new_keys),
            ),
            patch(
                "course_supporter.api.tasks.enqueue_s3_cleanup",
                new=AsyncMock(),
            ) as mock_cleanup,
        ):
            mock_job_cls.return_value.update_status = AsyncMock()
            mock_job_cls.return_value.update_stage = AsyncMock()
            mock_entry_cls.return_value.get_by_id = AsyncMock(return_value=mock_entry)
            mock_entry_cls.return_value.set_pending = AsyncMock()
            mock_entry_cls.return_value.store_safety_result = AsyncMock()
            mock_entry_cls.return_value.set_slide_keys = AsyncMock()
            mock_cb_cls.return_value.on_success = AsyncMock()
            mock_cb_cls.return_value.on_failure = AsyncMock()

            await _body(
                ctx,
                job_id,
                material_id,
                "presentation",
                "http://localhost:9000/bucket/deck.pdf",
            )

        mock_entry_cls.return_value.set_slide_keys.assert_awaited_once_with(
            mid, slide_keys=new_keys
        )
        mock_cleanup.assert_awaited_once()
        assert mock_cleanup.call_args.kwargs["file_keys"] == [
            "tenants/t/nodes/n/slides/d/0002.webp",
            "tenants/t/nodes/n/slides/d/0003.webp",
        ]

    async def test_non_presentation_skips_slide_persist(self) -> None:
        """Non-presentation ingest never touches the slide-persist seam."""
        job_id = str(uuid.uuid4())
        material_id = str(uuid.uuid4())

        doc = SourceDocument(
            source_type=SourceType.WEB, source_url="https://example.com"
        )
        ctx = _make_arq_ctx()
        ctx["s3_client"] = AsyncMock()  # s3 present — yet still skipped

        with (
            patch("course_supporter.job_priority.check_work_window"),
            patch(
                "course_supporter.storage.job_repository.JobRepository"
            ) as mock_job_cls,
            patch(_ENTRY_REPO) as mock_entry_cls,
            patch(
                "course_supporter.ingestion_callback.IngestionCallback"
            ) as mock_cb_cls,
            patch(_HEAVY),
            patch(_FACTORY, return_value=_mock_processors(doc)),
            patch(
                "course_supporter.ingestion.slide_persist.persist_slide_webps",
                new=AsyncMock(),
            ) as mock_persist,
        ):
            mock_job_cls.return_value.update_status = AsyncMock()
            mock_job_cls.return_value.update_stage = AsyncMock()
            mock_entry_cls.return_value.get_by_id = AsyncMock(
                return_value=_mock_entry()
            )
            mock_entry_cls.return_value.set_pending = AsyncMock()
            mock_entry_cls.return_value.store_safety_result = AsyncMock()
            mock_entry_cls.return_value.set_slide_keys = AsyncMock()
            mock_cb_cls.return_value.on_success = AsyncMock()
            mock_cb_cls.return_value.on_failure = AsyncMock()

            await _body(ctx, job_id, material_id, "web", "https://example.com")

        mock_persist.assert_not_awaited()
        mock_entry_cls.return_value.set_slide_keys.assert_not_awaited()


class TestBoundSafetyText:
    """F6 last-resort byte cap on the Stage 2 safety surface."""

    def test_under_cap_passes_through_byte_identical(self) -> None:
        from course_supporter.api.tasks import _bound_safety_text

        log = MagicMock()
        text = "print('hello')\n" * 100
        assert _bound_safety_text(text, log=log) is text
        log.warning.assert_not_called()

    def test_over_cap_truncates_and_warns_covered_total(self) -> None:
        from course_supporter.api.tasks import (
            _SAFETY_TEXT_MAX_BYTES,
            _bound_safety_text,
        )

        log = MagicMock()
        text = "x" * (_SAFETY_TEXT_MAX_BYTES + 1000)
        bounded = _bound_safety_text(text, log=log)
        assert len(bounded.encode()) == _SAFETY_TEXT_MAX_BYTES
        log.warning.assert_called_once()
        kwargs = log.warning.call_args.kwargs
        assert kwargs["covered_bytes"] == _SAFETY_TEXT_MAX_BYTES
        assert kwargs["total_bytes"] == _SAFETY_TEXT_MAX_BYTES + 1000

    def test_multibyte_char_boundary_survives(self) -> None:
        from course_supporter.api.tasks import (
            _SAFETY_TEXT_MAX_BYTES,
            _bound_safety_text,
        )

        log = MagicMock()
        text = "я" * _SAFETY_TEXT_MAX_BYTES  # 2 bytes per char → over cap
        bounded = _bound_safety_text(text, log=log)
        assert len(bounded.encode()) <= _SAFETY_TEXT_MAX_BYTES
        # No replacement chars from a split multi-byte sequence.
        assert "�" not in bounded


class TestNotOpenedBlock:
    """The tail block that tells the Mentor what it is NOT looking at.

    A review that silently rests on a partial reading is worse than a
    rejection: it grades work it never saw. The block exists so the omission
    travels with the text.
    """

    def test_empty_when_nothing_was_set_aside(self) -> None:
        from course_supporter.homework.doors import not_opened_block

        assert not_opened_block(()) == ""

    def test_names_each_entry_with_reason_and_size(self) -> None:
        from course_supporter.homework.doors import not_opened_block
        from course_supporter.security.exceptions import ErrorCategory
        from course_supporter.security.schemas import NotOpenedEntry

        block = not_opened_block(
            (
                NotOpenedEntry(
                    arcname="assets/logo.png",
                    reason=ErrorCategory.FORBIDDEN_TYPE,
                    size=2048,
                ),
                NotOpenedEntry(
                    arcname="notes.txt",
                    reason=ErrorCategory.CHARSET_VIOLATION,
                    size=17,
                ),
            )
        )
        assert "=== NOT OPENED (2) ===" in block
        assert "'assets/logo.png' · forbidden_type · 2048" in block
        assert "'notes.txt' · charset_violation · 17" in block

    def test_frame_differs_from_the_file_separator(self) -> None:
        # The body uses ``--- name ---`` per file. If the block reused that
        # frame the model could read the skipped names as more work to grade,
        # which is the opposite of the point.
        from course_supporter.homework.doors import not_opened_block
        from course_supporter.security.exceptions import ErrorCategory
        from course_supporter.security.schemas import NotOpenedEntry

        block = not_opened_block(
            (
                NotOpenedEntry(
                    arcname="a.bin", reason=ErrorCategory.MAGIC_MISMATCH, size=1
                ),
            )
        )
        assert "--- a.bin ---" not in block
        assert block.lstrip().startswith("=== NOT OPENED")
