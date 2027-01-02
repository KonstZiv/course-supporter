"""Background tasks for async processing."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Protocol

import anyio
import structlog
from arq import Retry
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.api.routes._portal_shared import FAILED_REASON_CODE
from course_supporter.cost_estimate.hooks import shadow_node_summary_regeneration
from course_supporter.homework.doors import (
    DoorReading,
    assemble_submission_text,
    carry_door_reading,
    extract_document_text,
    persist_door_refusal,
    screen_student_note,
)
from course_supporter.ingestion.factory import (
    create_heavy_steps,
    create_processors,
)
from course_supporter.jobs.execution_seam import SeamTerminal, through_seam
from course_supporter.models.source import SourceType
from course_supporter.models.stored_read import (
    error_text_without_values,
    problems_without_values,
)
from course_supporter.service_logging import (
    reset_progress_writer,
    set_job_from_arq,
    set_progress_writer,
    set_tenant_from_job,
)
from course_supporter.services.s3_cleanup_orchestration import enqueue_s3_cleanup

if TYPE_CHECKING:
    from arq.connections import ArqRedis

    from course_supporter.security.schemas import NotOpenedEntry
    from course_supporter.storage.course_node_repository import CourseNodeRepository
    from course_supporter.storage.orm import AuthoredDocument
    from course_supporter.storage.s3 import S3Client


class _HasSourceUrl(Protocol):
    source_url: str


class _MaterialProxy:
    """Lightweight proxy that overrides source_url without touching the ORM."""

    __slots__ = ("_source_url", "_wrapped")

    def __init__(self, wrapped: _HasSourceUrl, source_url: str) -> None:
        object.__setattr__(self, "_wrapped", wrapped)
        object.__setattr__(self, "_source_url", source_url)

    @property
    def source_url(self) -> str:
        url: str = object.__getattribute__(self, "_source_url")
        return url

    def __getattr__(self, name: str) -> object:
        result: object = getattr(object.__getattribute__(self, "_wrapped"), name)
        return result


@asynccontextmanager
async def _resolve_s3_url(
    material: _HasSourceUrl,
    s3: S3Client | None,
) -> AsyncIterator[Any]:  # Any: processor.process_raw() expects AuthoredDocument
    """Download S3 object to temp file, yield a proxy with local path.

    The original ORM object is **never mutated**, preventing accidental
    auto-flush of a temp path to the database.

    Yields the original *material* unchanged when the URL is not an S3
    URL, or a lightweight proxy with ``source_url`` pointing to the
    downloaded temp file otherwise.
    """
    s3_key = s3.extract_key(material.source_url) if s3 else None
    temp_path: Path | None = None

    try:
        if s3 and s3_key:
            temp_path = await s3.download_file(s3_key)
            proxy = _MaterialProxy(material, str(temp_path))
            yield proxy
        else:
            yield material
    finally:
        if temp_path is not None:
            try:
                ap = anyio.Path(temp_path)
                if await ap.exists():
                    await ap.unlink(missing_ok=True)
            except Exception:
                log = structlog.get_logger()
                log.warning("s3_temp_cleanup_failed", path=str(temp_path))


# F6 backstop byte-cap on the Stage 2 safety surface (task-code-materials,
# operator-ratified 2026-07-12): 1.5 MiB keeps ~11% headroom under the
# 0.5-ratio 1M-rung estimator ceiling (0.5 * 1,048,576 tokens ~= 1.67 MiB
# ASCII at chars/3.5), absorbing the estimator's token-count variance.
# Normal oversize handling is the ladder's input_budget_ratio (skip to the
# 1M rung); this cap is last resort only and warns loudly with
# covered/total so the truncation is never silent.
_SAFETY_TEXT_MAX_BYTES: Final[int] = int(1.5 * 1024 * 1024)


def _bound_safety_text(text: str, *, log: Any) -> str:
    """Apply the F6 last-resort byte cap to the Stage 2 safety surface.

    Under the cap the text passes through byte-identical. Over the cap,
    Stage 2 sees the first 1.5 MiB (cut at a char boundary) and a loud
    warning records covered vs total bytes — the vetted-prefix /
    unvetted-tail divergence is a conscious, visible trade-off.
    """
    raw = text.encode("utf-8")
    if len(raw) <= _SAFETY_TEXT_MAX_BYTES:
        return text
    bounded = raw[:_SAFETY_TEXT_MAX_BYTES].decode("utf-8", errors="ignore")
    log.warning(
        "stage2_safety_text_truncated",
        covered_bytes=len(bounded.encode("utf-8")),
        total_bytes=len(raw),
        cap_bytes=_SAFETY_TEXT_MAX_BYTES,
    )
    return bounded


async def _inherit_course_language(
    entry: AuthoredDocument,
    node_repo: CourseNodeRepository,
    *,
    log: Any,
) -> None:
    """Fill a material's language from its course root when it has none.

    Under the 2.4.13 invariant (CHECK ``course_nodes_root_language_required``)
    the root always carries ``default_language``, so this fires before any
    processing and the entry is persisted with the root's language; STT
    auto-detect is observational only (no cache-back since 2.4.21).

    Shared by both phases that process a material, because both now need
    the answer: role proposal and final assembly each read a code file's
    bytes, and reading them means recovering their encoding, which is
    verified against this language. Were only one phase to inherit it, the
    same file could be dropped as unreadable while proposing roles and
    recovered while assembling -- two phases describing one project
    differently.
    """
    if entry.language is not None:
        return
    root = await node_repo.get_root_for(entry.course_node_id)
    if root is not None and root.default_language:
        entry.language = root.default_language
        log.debug(
            "language_inherited_from_course",
            language=entry.language,
            root_id=str(root.id),
        )


async def _settle_text_copy(
    session: AsyncSession,
    s3: S3Client,
    redis: ArqRedis,
    *,
    entry: AuthoredDocument,
    tenant_id: uuid.UUID | None,
    recovered_text: str | None,
) -> None:
    """Make the material's UTF-8 copy match the file just read; commits.

    ``recovered_text`` is what a file in an old encoding was read as: it is
    uploaded for the portal and its key recorded. ``None`` -- the original is
    shown as it is, so a copy of an earlier file goes to the cleanup. The key
    is the same on every run, so usually only the object is overwritten; it
    differs after the material moved to another node, and the copy under the
    old key goes to the cleanup too.

    A material deleted while its file was being read or uploaded refers to no
    copy, and its deletion queued only what was there before: the copy just
    uploaded goes to the cleanup, and the run stops.

    Raises:
        ValueError: The material has no root node, so the copy has no key; or
            it was deleted meanwhile.
    """
    from course_supporter.ingestion.text_copy import persist_text_copy
    from course_supporter.storage.authored_document_repository import (
        AuthoredDocumentRepository,
    )

    entry_repo = AuthoredDocumentRepository(session)
    original_key = s3.extract_key(entry.source_url)
    new_key: str | None = None
    if recovered_text is not None and original_key is not None:
        if tenant_id is None:
            msg = f"Text {entry.id} has no root CourseNode; cannot key its copy"
            raise ValueError(msg)
        new_key = await persist_text_copy(
            s3,
            tenant_id=tenant_id,
            node_id=entry.course_node_id,
            document_id=entry.id,
            original_key=original_key,
            text=recovered_text,
        )
        if not await entry_repo.lock_live(entry.id):
            await enqueue_s3_cleanup(
                session=session,
                arq=redis,
                file_keys=[new_key],
                tenant_id=tenant_id,
                course_node_id=entry.course_node_id,
            )
            msg = f"Text {entry.id} was deleted while it was being processed"
            raise ValueError(msg)

    old_key = entry.text_copy_key
    if new_key != old_key:
        await entry_repo.set_text_copy_key(entry.id, text_copy_key=new_key)
    if old_key is None or new_key == old_key:
        await session.commit()
    else:
        await enqueue_s3_cleanup(
            session=session,
            arq=redis,
            file_keys=[old_key],
            tenant_id=tenant_id,
            course_node_id=entry.course_node_id,
        )


async def _ingest_on_terminal(
    ctx: dict[str, Any],
    job_id: str,
    material_id: str,
    *_rest: Any,
    outcome: SeamTerminal,
) -> None:
    """Ingest's opaque post-terminal domain reaction (L2, GO condition 3).

    The seam has already written the terminal Job status (durably, terminal-
    first) before this runs. Only the FAILURE path needs a reaction here:
    material visibility + the dependent-job cascade + the Stage 2 reject
    soft-delete, which MUST run after the failed-Job commit so a stranded
    ``active`` never blocks the serial worker. On success ``complete_processing``
    already ran in the body (before the seam's ``complete``); on ``obsolete`` the
    subject is already gone — neither needs a reaction here.

    The processing's charge ends here on every outcome (BIL-E): ``complete``
    settles the cost of the job's calls, anything else releases its reserve
    (``billing.funds.job_ended``; nothing while charging is off).
    """
    from course_supporter.billing.funds import job_ended

    session_factory: async_sessionmaker[AsyncSession] = ctx["session_factory"]
    await job_ended(
        session_factory,
        job_id=uuid.UUID(job_id),
        authored_document_id=uuid.UUID(material_id),
        completed=outcome.status == "complete",
    )
    if outcome.status != "failed":
        return
    from course_supporter.ingestion_callback import IngestionCallback

    await IngestionCallback(session_factory).on_failure(
        job_id=uuid.UUID(job_id),
        material_id=uuid.UUID(material_id),
        error_message=outcome.error_message or "",
        error_category=outcome.error_category,
    )


@through_seam(on_terminal=_ingest_on_terminal)
async def arq_ingest_material(
    ctx: dict[str, Any],
    job_id: str,  # UUID as string (ARQ JSON serialization)
    material_id: str,  # UUID as string (ARQ JSON serialization)
    source_type: str,
    source_url: str,
    priority: str = "normal",
) -> None:
    """ARQ task body: process an AuthoredDocument through the two-pass pipeline.

    Wrapped by the L2 execution seam (:func:`through_seam`), which owns the
    ``Job.status`` lifecycle (active → complete on return / failed on raise) +
    the AuthoredDocument liveness check (soft-deleted material → ``obsolete``,
    body skipped). The body runs the pipeline and, on success, the domain
    ``complete_processing`` (before the seam's ``complete``); on failure it raises
    and the seam's post-terminal callback (:func:`_ingest_on_terminal`) runs the
    failure-domain cascade AFTER the durable ``failed`` write (terminal-first).

    Args:
        ctx: ARQ worker context (session_factory, stage_router,
            s3_client, engine, plus framework-injected ``redis`` ArqRedis
            pool used by AudioProcessor word-cache).
        job_id: Job UUID as string (ARQ serializes via JSON).
        material_id: AuthoredDocument UUID as string.
        source_type: One of 'video', 'presentation', 'text', 'web', 'audio'.
        source_url: URL or S3 path to the source file.
        priority: Job priority ('normal' or 'immediate').
    """
    # PresentationProcessor + persist_slide_webps drive the Phase 6 T3 (KD17)
    # slide-WebP persistence on the seam (presentation source_type only).
    from course_supporter.ingestion.file_roles import (
        FileRolesStaleError,
        compute_tree_digest,
    )
    from course_supporter.ingestion.presentation import PresentationProcessor
    from course_supporter.ingestion.slide_persist import persist_slide_webps
    from course_supporter.ingestion.text import TextProcessor
    from course_supporter.ingestion_callback import IngestionCallback
    from course_supporter.job_priority import JobPriority, check_work_window
    from course_supporter.llm.stage_router import StageRouter
    from course_supporter.security.exceptions import (
        ErrorCategory,
        SecurityRejectedError,
    )
    from course_supporter.security.schemas import CourseContext
    from course_supporter.security.stage2 import run_stage2_safety_check
    from course_supporter.storage.authored_document_repository import (
        AuthoredDocumentRepository,
    )
    from course_supporter.storage.course_node_repository import (
        CourseNodeRepository,
    )
    from course_supporter.storage.document_segment_repository import (
        DocumentSegmentRepository,
    )
    from course_supporter.storage.document_summary_repository import (
        DocumentSummaryRepository,
    )
    from course_supporter.storage.job_repository import JobRepository

    check_work_window(JobPriority(priority))

    jid = uuid.UUID(job_id)
    mid = uuid.UUID(material_id)
    session_factory: async_sessionmaker[AsyncSession] = ctx["session_factory"]
    stage_router: StageRouter = ctx["stage_router"]
    redis: ArqRedis = ctx["redis"]
    callback = IngestionCallback(session_factory)

    log = structlog.get_logger().bind(
        job_id=job_id, material_id=material_id, source_type=source_type
    )

    await set_tenant_from_job(session_factory, jid)
    set_job_from_arq(jid)
    log.info("ingestion_started")

    heavy = create_heavy_steps()

    from course_supporter.config import get_settings
    from course_supporter.stt.setup import create_stt_router

    stt_router = create_stt_router(get_settings(), session_factory)
    processors = create_processors(
        heavy,
        stt_router=stt_router,
        redis=redis,
        stage_router=stage_router,
    )
    s3: S3Client | None = ctx.get("s3_client")

    async with session_factory() as session:
        job_repo = JobRepository(session)
        entry_repo = AuthoredDocumentRepository(session)
        node_repo = CourseNodeRepository(session)

        entry = await entry_repo.get_by_id(mid)
        if entry is None:
            # The seam's liveness check turns a soft-deleted subject into
            # ``obsolete`` before this body runs; a None here is the extreme race
            # of the row vanishing in between. Raise → the seam writes ``failed``
            # (a normal return would wrongly land on ``complete``).
            log.error("material_entry_not_found", material_id=material_id)
            msg = f"AuthoredDocument {material_id} vanished after liveness check"
            raise ValueError(msg)

        await _inherit_course_language(entry, node_repo, log=log)

        try:
            # Job → active is owned by the seam (already written on entry). The
            # body only marks the material pending + links the job (domain).
            await entry_repo.set_pending(mid, jid)
            await session.commit()

            try:
                st = SourceType(source_type)
                processor = processors[st]
            except (ValueError, KeyError):
                msg = f"Unsupported source_type: {source_type}"
                raise ValueError(msg) from None

            # Stage-progress writer for the CPU-bound video detection stage
            # (Krok 3): its own short-lived session, scoped tightly around
            # ``process_raw`` (only ``detection.detect`` reads it, via the
            # progress ContextVar). Best-effort — a write failure is swallowed
            # so progress never fails the ingest.
            async def _detection_progress(current: int, total: int) -> None:
                try:
                    async with session_factory() as progress_session:
                        progress_repo = JobRepository(progress_session)
                        await progress_repo.update_stage(jid, "detecting")
                        await progress_repo.update_stage_progress(
                            jid,
                            {
                                "stage": "detecting",
                                "current": current,
                                "total": total,
                                "unit": "frames",
                            },
                        )
                        await progress_session.commit()
                except Exception:  # best-effort progress; never fail the ingest
                    log.warning(
                        "detection_progress_write_failed",
                        current=current,
                        total=total,
                        exc_info=True,
                    )

            # Stage marker of the two mapping passes, in its own short-lived
            # session like the detection progress above: the body's transaction
            # is not committed until the segments are written, so a marker
            # written there would be seen only once the stage is over.
            # Best-effort for the same reason.
            async def _mark_stage(stage: str) -> None:
                try:
                    async with session_factory() as stage_session:
                        await JobRepository(stage_session).update_stage(jid, stage)
                        await stage_session.commit()
                except Exception:  # best-effort marker; never fail the ingest
                    log.warning("stage_marker_write_failed", stage=stage, exc_info=True)

            progress_token = set_progress_writer(_detection_progress)
            try:
                async with _resolve_s3_url(entry, s3) as resolved:
                    doc = await processor.process_raw(resolved)
                    # Task 2.4.14 — propagate the resolved course language into
                    # the SourceDocument so Pass 2a can pin its output language
                    # to the course (NOT to the input). ``entry.language`` is
                    # the canonical 639-3 code already resolved above (entry
                    # override → root.default_language). Post task-2.4.13
                    # rooted courses always have it; ``None`` remains a
                    # defensive sentinel handled by the prompt fallback gate.
                    doc.language = entry.language
            finally:
                reset_progress_writer(progress_token)

            root_node = await node_repo.get_root_for(entry.course_node_id)

            # ── UTF-8 copy of a text in an old encoding — text only ──
            # Before Stage 2, the first paid step: a storage failure must not
            # waste calls already paid for. In a commit of its own: the
            # material's row lock is taken only once the upload is over and is
            # not held through a model call.
            if isinstance(processor, TextProcessor) and s3 is not None:
                await _settle_text_copy(
                    session,
                    s3,
                    redis,
                    entry=entry,
                    tenant_id=root_node.tenant_id if root_node else None,
                    recovered_text=processor.recovered_text,
                )

            # ── №21 BE8 — file-role precondition guard (code docs only) ──
            # The expensive pipeline must never run without the author's decision
            # matching THIS extraction: ``compute_tree_digest`` over the
            # re-extracted set is the SAME hash prep wrote into the proposal the
            # author confirmed (I2). A missing or stale decision fails fast HERE —
            # before Stage 2, the first StageRouter/network call — with the
            # ``file_roles_stale`` token the confirm endpoint's 409 also uses.
            # Reached only defensively: prep's rule of three (decision 19) and the
            # confirm endpoint both guarantee a covering decision before they
            # enqueue processing.
            if st == SourceType.CODE:
                decision = (entry.file_roles or {}).get("decision")
                if not decision or decision.get("tree_digest") != compute_tree_digest(
                    doc
                ):
                    raise FileRolesStaleError

            # ── Stage 2 — LLM safety check (Phase 2.1 C6, KD-2.1-P) ──
            # Defense-in-depth: authored raw text may carry prompt
            # injection, harmful content, or off-topic material. Stage 2
            # gates Pass 2a so the downstream mapping LLM never sees
            # un-vetted content. Both pass and reject outcomes persist
            # the verdict via ``store_safety_result`` (KD-2.1-P contract
            # — operators can audit even ratified rejects). Rejection
            # commits the row before raising so the row survives
            # rollback; ``IngestionCallback.on_failure`` then soft-
            # deletes the document in its fresh session.
            await job_repo.update_stage(jid, "checking_safety")

            target_node = await node_repo.get_by_id(entry.course_node_id)
            course_context = CourseContext(
                course_title=(root_node.title if root_node else ""),
                course_description=(
                    root_node.description if root_node and root_node.description else ""
                ),
                node_title=(target_node.title if target_node else ""),
                node_description=(
                    target_node.description
                    if target_node and target_node.description
                    else ""
                ),
                outline_summary="",
            )

            # Stage 2 safety sees the full authored surface via safety_text().
            # For single-stream source types this equals assemble_text() (the
            # Pass 2a mapping reference that Pass 2b slices); for video it also
            # includes the visual-scene descriptions, which the narrowed
            # transcript-only assemble_text() reference excludes (task 2.4.5) —
            # so on-screen slide text/code is never un-vetted by Stage 2.
            #
            # F6 (task-code-materials, ratified): the normal oversize path is
            # ``input_budget_ratio: 0.5`` on the safety_check_authored ladder
            # — oversize input skips the 131k rungs and lands on the 1M rung.
            # The byte backstop below is LAST RESORT only: input beyond even
            # the 1M-rung budget is truncated to the first 1.5 MiB (~11%
            # headroom under the 0.5-ratio 1M-rung estimator ceiling) with a
            # loud covered/total warning — never a silent degradation.
            submission_text = _bound_safety_text(doc.safety_text(), log=log)
            safety_result = await run_stage2_safety_check(
                submission_text,
                router=stage_router,
                course_context=course_context,
                content_kind="authored",
            )
            await entry_repo.store_safety_result(
                mid, safety_result=safety_result.model_dump(mode="json")
            )
            await session.commit()

            if not safety_result.is_safe:
                log.warning(
                    "stage2_authored_rejected",
                    violations=[v.value for v in safety_result.violations],
                    confidence=safety_result.confidence,
                    reasoning=safety_result.reasoning,
                )
                raise SecurityRejectedError(
                    ErrorCategory.STAGE2_REJECTED,
                    safety_result.reasoning or "Stage 2 LLM safety rejection",
                )

            # ── Pass 2a — premium LLM mapping (Phase 2.1 C5, KD-2.1-A) ──
            # Writes Job.current_stage="extracting_structure"; routes the
            # parsed SourceDocument through pass_2a_mapping ladder. Nothing is
            # written to the database here: the summary goes in together with
            # its segments, in the one unit of work at the end of Pass 2b.
            await _mark_stage("extracting_structure")
            summary_draft = await processor.process_macro(doc, stage_router)
            log.info(
                "pass_2a_complete",
                segment_draft_count=len(summary_draft.segments),
            )
            # ── /Pass 2a ──

            # ── Pass 2b — segments (Phase 2.1 C7, KD-2.1-O), then the write ──
            # For text/web the processor fills ``content`` via slice over the
            # canonical reference text (offsets line up exactly with what the
            # mapping LLM saw); audio/video may call the model once more here
            # (Pass 2c denoise).
            await _mark_stage("creating_segments")
            segment_drafts = await processor.process_detail(doc, summary_draft)

            # The summary and its segments are ONE unit of work. Creating the
            # summary soft-deletes the document's previous one with all its
            # segments, so a commit between the two would leave a document
            # whose Pass 2b failed with a new summary, no segments and the old
            # ones gone. No commit until the segments are in: a failure rolls
            # all of it back and the previous summary and segments stay active.
            # The write starts only after ``process_detail``: the repositories
            # update content_hash up to the root CourseNode, and those row
            # locks must not be held through a model call.
            #
            # Fixup 2.1.7.2 — content_char_count derived server-side from
            # the canonical reference text (``doc.assemble_text()``). The
            # LLM no longer emits this value (anchor-bias mitigation per
            # Etap 0 forensic 2026-05-13). Full cover is settled inside
            # process_macro: each processor's StageRouter
            # ``response_validator`` checks the model's own units (line
            # ranges for text / web, slides for presentation, word indices
            # for audio / video) and turns a failure into
            # ``StructuralRetryError`` so the ladder retry runs before
            # terminal failure; the char offsets are then derived by the
            # server (text / web and code also re-check
            # ``segments[-1].end_pos == reference_text_length`` on the
            # draft). By the time control reaches this point, the draft is
            # guaranteed coverage-correct.
            derived_char_count = len(doc.assemble_text())
            summary_repo = DocumentSummaryRepository(session)
            summary = await summary_repo.create(
                authored_document_id=entry.id,
                title=summary_draft.title,
                description=summary_draft.description,
                main_concepts=summary_draft.main_concepts,
                secondary_concepts=summary_draft.secondary_concepts,
                content_char_count=derived_char_count,
                # task-code-materials: value-generic — None for every
                # non-code processor; CodeProcessor sets the project tree.
                structure=summary_draft.structure,
            )
            # Both repositories own the content_hash cascade up through the
            # parent chain to the root CourseNode (KD-2.1-F).
            segment_repo = DocumentSegmentRepository(session)
            segments = await segment_repo.create_batch(
                summary.id,
                segment_drafts,
                source_doc=doc,
            )
            log.info(
                "pass_2b_complete",
                summary_id=str(summary.id),
                segment_count=len(segments),
            )

            # ── Slide persistence (Phase 6 T3, KD17) — presentation only ──
            # Persist the transiently-rendered slides as WebP to S3 and record
            # the ordered keys on the AuthoredDocument, INSIDE this Pass 2b
            # business unit so the commit below makes summary + segments +
            # slide_keys durable together (Q3 strict). A failure here
            # propagates to the outer ``except`` → rollback → ``on_failure``
            # (material-complete iff ingest-success). The processor is
            # untouched bar a read-only accessor (``rendered_slides``); the
            # LLM contour (KD-2.3-F) is byte-identical.
            orphaned_slide_keys: list[str] = []
            if isinstance(processor, PresentationProcessor) and s3 is not None:
                if root_node is None:
                    msg = (
                        f"Presentation {material_id} has no root CourseNode; "
                        "cannot key slide objects"
                    )
                    raise ValueError(msg)
                old_slide_keys = list(entry.slide_keys) if entry.slide_keys else []
                slide_keys = await persist_slide_webps(
                    s3,
                    tenant_id=root_node.tenant_id,
                    node_id=entry.course_node_id,
                    document_id=entry.id,
                    slides=processor.rendered_slides,
                )
                await entry_repo.set_slide_keys(mid, slide_keys=slide_keys)
                log.info(
                    "slides_persisted",
                    material_id=material_id,
                    slide_count=len(slide_keys),
                )
                new_keys_set = set(slide_keys)
                orphaned_slide_keys = [
                    k for k in old_slide_keys if k not in new_keys_set
                ]

            if orphaned_slide_keys and root_node is not None:
                await enqueue_s3_cleanup(
                    session=session,
                    arq=redis,
                    file_keys=orphaned_slide_keys,
                    tenant_id=root_node.tenant_id,
                    course_node_id=entry.course_node_id,
                )
            else:
                await session.commit()
            # ── /Pass 2b ──

            # ── /Pass 2b — the body's domain work is committed. ──

        except SecurityRejectedError as exc:
            # Stage 2 reject (KD-2.1-P): the ``safety_result`` row is already
            # committed (pre-raise), so the body-session rollback on exit is a
            # no-op for it. The seam writes Job ``failed`` with ``exc.category``
            # (STAGE2_REJECTED); its post-terminal callback runs the cascade
            # soft-delete AFTER that durable write (terminal-first).
            log.warning(
                "ingestion_security_rejected",
                category=exc.category.value,
                detail=exc.detail,
            )
            raise
        except Exception as exc:
            # The seam writes Job ``failed``; a CategorisedProcessingError carries
            # its structural code (``exc.category``), which the seam persists as
            # ``error_category`` (F4). The post-terminal callback marks the
            # material failed + runs the best-effort cascade.
            log.error("ingestion_failed", error=str(exc))
            raise

    # Domain success: mark the material complete BEFORE the seam writes Job
    # ``complete`` (material durably completed first — no stuck-``pending``
    # window). Job ``complete`` is the seam's, on this body's normal return.
    await callback.on_success(job_id=jid, material_id=mid)
    log.info("ingestion_done")


async def _prepare_on_terminal(
    ctx: dict[str, Any],
    job_id: str,
    material_id: str,
    *_rest: Any,
    outcome: SeamTerminal,
) -> None:
    """Prep's post-terminal rule of three (№21, decision 19), terminal-first.

    Runs AFTER the seam's durable terminal write, so the prep Job is at-rest (not
    in-flight): the follow-on DOCUMENT_PROCESSING enqueue cannot collide with it
    on ``uq_jobs_subject_in_flight``. A ``failed`` prep surfaces as a document
    ERROR (decision 11 — a visible signal, not a silent forever-``ready``, now
    that ``enqueue_document_preparation`` binds the pending receipt); an
    ``obsolete`` prep (subject soft-deleted) needs no reaction; only ``complete``
    runs the rule of three below.

    Chains ONLY when the author's saved ``decision`` covers the current tree
    (``decision.tree_digest == proposal.tree_digest``) → silently enqueue
    processing (criterion 4, the silent second retry). No decision, or a stale one
    → the document sits in ``awaiting_author`` (BE4 derives that phase via the
    at-rest prep receipt) and the author confirms via the confirm endpoint (BE5).
    """
    jid = uuid.UUID(job_id)
    mid = uuid.UUID(material_id)
    session_factory: async_sessionmaker[AsyncSession] = ctx["session_factory"]
    log = structlog.get_logger().bind(job_id=job_id, material_id=material_id)

    if outcome.status == "failed":
        # A failed prep must be a VISIBLE error on the document, not a silent
        # forever-``ready`` (decision 11 — the UI polls prep state). Mirror
        # ``_ingest_on_terminal``: the domain failure reaction (``fail_processing``
        # → ERROR + clear the pending receipt ``enqueue_document_preparation``
        # set). No STAGE2 category → no soft-delete; the row stays for a retry.
        from course_supporter.ingestion_callback import IngestionCallback

        await IngestionCallback(session_factory).on_failure(
            job_id=jid,
            material_id=mid,
            error_message=outcome.error_message or "",
            error_category=outcome.error_category,
        )
        return
    if outcome.status != "complete":
        return  # obsolete — the subject is soft-deleted; no document reaction

    from fastapi import HTTPException

    from course_supporter.enqueue import enqueue_ingestion
    from course_supporter.storage.authored_document_repository import (
        AuthoredDocumentRepository,
    )
    from course_supporter.storage.job_repository import JobRepository

    redis: ArqRedis = ctx["redis"]

    async with session_factory() as session:
        entry_repo = AuthoredDocumentRepository(session)
        job = await JobRepository(session).get_by_id(jid)
        entry = await entry_repo.get_by_id(mid)
        if job is None or job.tenant_id is None or entry is None:
            return
        roles = entry.file_roles or {}
        proposal = roles.get("proposal") or {}
        decision = roles.get("decision")
        if not decision or decision.get("tree_digest") != proposal.get("tree_digest"):
            # Release the prep receipt → the document rests at the designed
            # awaiting_author pair (job_id=None → state=ready, phase=awaiting_author
            # via the file_roles proposal; decision 10 — no content-processing job
            # is enqueued). Compare-and-clear on THIS prep job so a racing
            # confirm/retry receipt is never clobbered.
            if await entry_repo.release_pending(mid, expected_job_id=jid) is not None:
                await session.commit()
            log.info("document_preparation_awaiting_author")
            return
        try:
            await enqueue_ingestion(
                redis=redis,
                session=session,
                tenant_id=job.tenant_id,
                node_id=entry.course_node_id,
                material_id=entry.id,
                source_type=entry.source_type,
                source_url=entry.source_url,
            )
        except HTTPException as exc:
            # enqueue_ingestion's video admission gate is API-shaped; in a worker
            # chain a 503 is not actionable — leave the document idle
            # (awaiting_author) for a manual retry rather than crash the callback.
            log.warning("document_preparation_chain_deferred", status=exc.status_code)
            return
        log.info("document_preparation_chained_processing")


@through_seam(on_terminal=_prepare_on_terminal)
async def arq_prepare_document(
    ctx: dict[str, Any],
    job_id: str,  # UUID as string (ARQ JSON serialization)
    material_id: str,  # UUID as string (ARQ JSON serialization)
) -> dict[str, Any]:
    """Deterministic CODE-archive preparation (№21): extract + typicality + tree
    → file-role proposal. Zero LLM (I3).

    Wrapped by the L2 seam (owns Job.status; a soft-deleted document →
    ``obsolete``, body skipped). The body writes ONLY the ``file_roles``
    proposal — an existing author ``decision`` is preserved (invariant I1
    mirror). The rule of three (decision 19) lives in the post-terminal callback
    (:func:`_prepare_on_terminal`), not here: enqueuing DOCUMENT_PROCESSING while
    this prep Job is still in-flight would collide on
    ``uq_jobs_subject_in_flight``.

    Reuses ``CodeProcessor.extract`` (deterministic, no model call) so prep and
    the expensive processing see the IDENTICAL extraction — the invariant the
    shared ``tree_digest`` (I2) rests on.
    """
    from datetime import UTC, datetime

    from course_supporter.ingestion.code import CodeProcessor
    from course_supporter.ingestion.file_roles import build_role_proposal
    from course_supporter.storage.authored_document_repository import (
        AuthoredDocumentRepository,
    )
    from course_supporter.storage.course_node_repository import (
        CourseNodeRepository,
    )

    jid = uuid.UUID(job_id)
    mid = uuid.UUID(material_id)
    session_factory: async_sessionmaker[AsyncSession] = ctx["session_factory"]
    s3: S3Client | None = ctx.get("s3_client")
    log = structlog.get_logger().bind(job_id=job_id, material_id=material_id)

    await set_tenant_from_job(session_factory, jid)
    set_job_from_arq(jid)
    log.info("document_preparation_started")

    async with session_factory() as session:
        entry_repo = AuthoredDocumentRepository(session)
        entry = await entry_repo.get_by_id(mid)
        if entry is None:
            # The seam's liveness check turns a soft-deleted subject into
            # ``obsolete`` before this body runs; a None here is the extreme race
            # of the row vanishing in between. Raise → the seam writes ``failed``.
            msg = f"AuthoredDocument {material_id} vanished after liveness check"
            raise ValueError(msg)

        # Both phases inherit the course language before reading bytes: the
        # encoding recovery inside ``extract`` verifies against it, and a
        # phase that skipped the inheritance would judge the same file by a
        # different standard than the other.
        await _inherit_course_language(entry, CourseNodeRepository(session), log=log)

        # CodeProcessor.extract needs a local path; _resolve_s3_url downloads
        # the archive to a temp file and yields a proxy over the entry. The
        # security-structural sandbox runs INSIDE the extraction; the LLM safety
        # check stays in the expensive processing phase (not here), and so do
        # the estimate and the charge: preparation is free.
        async with _resolve_s3_url(entry, s3) as resolved:
            doc = await CodeProcessor().extract(resolved)

        proposal = build_role_proposal(doc, computed_at=datetime.now(UTC))
        await entry_repo.store_file_roles_proposal(mid, proposal=proposal)
        await session.commit()

    files = proposal["files"]
    log.info(
        "document_preparation_ready",
        files=len(files),
        tree_digest=proposal["tree_digest"],
    )
    return {
        "state": "ready",
        "files": len(files),
        "tree_digest": proposal["tree_digest"],
    }


async def _notify_homework_failed(
    session: AsyncSession,
    submission_id: uuid.UUID,
    *,
    reason: str,
) -> None:
    """Best-effort 'failed' webhook (sprint-mentor T7).

    Reloads the submission/student/tenant in the given (error-handling) session
    and delivers a failed-event webhook. The caller wraps this so a webhook
    error never masks the processing failure.
    """
    from course_supporter.homework.webhook import (
        build_failed_payload,
        deliver_webhook,
        resolve_webhook_url,
    )
    from course_supporter.storage.homework_repository import HomeworkRepository
    from course_supporter.storage.orm import Tenant
    from course_supporter.storage.student_repository import StudentRepository

    submission = await HomeworkRepository(session).get_by_id(submission_id)
    if submission is None:
        return
    student = await StudentRepository(session).get_by_id(submission.student_id)
    tenant = await session.get(Tenant, submission.tenant_id)
    webhook_url = resolve_webhook_url(submission, tenant)
    if not webhook_url or student is None:
        return
    payload = build_failed_payload(submission, student, reason=reason)
    await deliver_webhook(url=webhook_url, payload=payload, session=session)
    await session.commit()


async def _homework_on_terminal(
    ctx: dict[str, Any],
    job_id: str,
    submission_id: str,
    *_rest: Any,
    outcome: SeamTerminal,
    **_kwargs: Any,
) -> None:
    """A run that ended waiting for criteria looks for them once more (M-71).

    After the seam's terminal write: until then the job is in flight, and
    nothing may continue the revision
    (:func:`~course_supporter.homework.path_continuation.resume_if_criteria_came`).
    """
    from course_supporter.homework.path_continuation import resume_if_criteria_came

    arq = ctx.get("redis")
    if arq is None or outcome.status != "complete":
        return
    await resume_if_criteria_came(ctx["session_factory"], arq, uuid.UUID(submission_id))


@through_seam(on_terminal=_homework_on_terminal)
async def arq_process_homework(
    ctx: dict[str, Any],
    job_id: str,
    submission_id: str,
) -> None:
    """ARQ task body: process a homework submission in its student's turn.

    The worker runs several submissions at once; those of one student go one
    after another (:mod:`~course_supporter.homework.student_turn`), and the
    processing itself is :func:`_process_homework`, run with the turn held.

    The run's term (``settings.homework_review_term_s``) starts here, so the
    wait for the turn is a part of it, and the wait takes at most half. A turn
    that did not come sends the job back to the queue (``arq.Retry``): the
    student is not to blame for how long an earlier submission takes. The queue
    gives a job ``worker_max_tries`` attempts, and a re-queue on the last of
    them ends the job for good, so there the submission is failed with what it
    holds given back — ``failed``, which the student can send again — and not
    left ``received`` with nobody to run it.
    """
    from course_supporter.config import get_settings
    from course_supporter.homework.path_runner import fail_before_the_run
    from course_supporter.homework.student_turn import TurnNotTakenError, student_turn

    settings = get_settings()
    term_s = settings.homework_review_term_s
    deadline = asyncio.get_running_loop().time() + term_s
    session_factory: async_sessionmaker[AsyncSession] = ctx["session_factory"]
    sid = uuid.UUID(submission_id)
    try:
        async with student_turn(session_factory, sid, wait_s=term_s / 2):
            await _process_homework(ctx, job_id, submission_id, deadline=deadline)
    except TurnNotTakenError as exc:
        if int(ctx.get("job_try", 1)) < settings.worker_max_tries:
            raise Retry(defer=settings.submission_path_retry_defer_s) from exc
        await fail_before_the_run(session_factory, sid, exc)
        raise


async def _process_homework(
    ctx: dict[str, Any],
    job_id: str,
    submission_id: str,
    *,
    deadline: float,
) -> None:
    """Process a homework submission through the pipeline.

    The body of :func:`arq_process_homework`, which holds the student's turn
    around it and is wrapped by the L2 execution seam (:func:`through_seam`):
    the seam owns the
    ``Job.status`` lifecycle (active → complete on normal return / failed on
    raise) + the HomeworkSubmission liveness check (a soft-deleted submission →
    ``obsolete``, body skipped). The body owns ALL domain — the
    ``HomeworkSubmission`` status machine, webhooks, and the fresh error-session
    reaction (Рат.2 strict boundary). On a processing failure the body performs
    its domain reaction (submission → rejected/failed + failed webhook) and then
    RE-RAISES so the seam writes ``failed``. The webhook therefore fires just
    before the seam's terminal write (a conscious, accepted "webhook-before-
    terminal" inversion — see the module tests).

    Orchestrates the full homework pipeline (KD13 / KD15):
    Stage 1 → safety → sanity → review → delivery. Stage 1 is synchronous and
    free: it decides what can be read at all (format, structure, encoding) and
    what will fit the reading models, so a submission that cannot be reviewed
    never costs a token. Its refusal, the Stage 2 safety verdict and the sanity
    gate all short-circuit to a terminal (``rejected`` / ``mismatch``) +
    webhook; only submissions that clear all three reach the Mentor review
    graph (T6). What Stage 1 could not read is carried forward rather than
    dropped — appended to ``submission_text`` so the review cannot rest on a
    partial reading unknowingly, and persisted for the student to see.

    Args:
        ctx: ARQ worker context (session_factory, stage_router, s3_client).
        job_id: Job UUID as string.
        submission_id: HomeworkSubmission UUID as string.
        deadline: When the run's term ends, on the event loop's clock. Kept by
            the new path, which serves every type; today's Mentor below has
            only ARQ's own term.
    """
    from course_supporter.homework.attempt_ledger import record_attempt
    from course_supporter.homework.path_config import ServedBy
    from course_supporter.homework.project_submission import (
        process_project_submission,
    )
    from course_supporter.homework.review_graph import (
        build_mentor_review_service,
    )
    from course_supporter.homework.sanity_gate import build_sanity_gate_service
    from course_supporter.homework.webhook import (
        build_mismatch_payload,
        build_reviewed_payload,
        deliver_webhook,
        resolve_webhook_url,
    )
    from course_supporter.language import resolve_review_language
    from course_supporter.models.source import AssignmentType
    from course_supporter.normalizer.classify import denylist_prefix
    from course_supporter.security.exceptions import SecurityRejectedError
    from course_supporter.security.schemas import (
        CourseContext,
        SecurityContext,
    )
    from course_supporter.security.stage1 import run_stage1
    from course_supporter.security.stage2 import run_stage2_safety_check
    from course_supporter.storage.authored_document_repository import (
        AuthoredDocumentRepository,
    )
    from course_supporter.storage.course_node_repository import (
        CourseNodeRepository,
    )
    from course_supporter.storage.homework_repository import HomeworkRepository
    from course_supporter.storage.student_repository import StudentRepository

    jid = uuid.UUID(job_id)
    sid = uuid.UUID(submission_id)

    from course_supporter.llm.stage_router import StageRouter

    session_factory: async_sessionmaker[AsyncSession] = ctx["session_factory"]
    stage_router: StageRouter = ctx["stage_router"]
    s3 = ctx["s3_client"]

    log = structlog.get_logger().bind(
        job_id=job_id,
        submission_id=submission_id,
    )
    await set_tenant_from_job(session_factory, jid)
    set_job_from_arq(jid)
    log.info("homework_processing_started")

    # --- mentor-rebuild task 03: the branch, and nothing above it ------------
    # Answers False without reading anything when the submission's type is
    # served by today's Mentor — which is every type in production after this
    # task — and today's body below runs exactly as it did before. When it
    # answers True it has handled the submission itself, end to end.
    from course_supporter.homework.path_runner import run_new_path_if_switched

    if await run_new_path_if_switched(ctx, jid, sid, deadline=deadline):
        log.info("homework_processing_done_on_new_path")
        return
    # --- today's Mentor, unchanged from here ---------------------------------

    async with session_factory() as session:
        hw_repo = HomeworkRepository(session)
        node_repo = CourseNodeRepository(session)
        try:
            # Load submission. The seam already turned a soft-deleted submission
            # into `obsolete` (skip); a None here is the extreme race of the row
            # vanishing after the liveness check → raise → the seam writes failed.
            submission = await hw_repo.get_by_id(sid)
            if submission is None:
                msg = f"HomeworkSubmission {sid} not found"
                raise ValueError(msg)

            # Load related entities for webhook delivery
            from course_supporter.storage.orm import Tenant

            student_repo = StudentRepository(session)
            student = await student_repo.get_by_id(submission.student_id)
            tenant = await session.get(Tenant, submission.tenant_id)

            # Enrich logger with tenant/student context
            log = log.bind(
                tenant_id=str(submission.tenant_id),
                student_id=str(submission.student_id),
                file_url=submission.file_url,
            )
            sec_ctx = SecurityContext(
                tenant_id=submission.tenant_id,
                student_id=submission.student_id,
                submission_id=sid,
                file_url=submission.file_url,
            )

            # Job → active is the seam's (already written on entry).
            # --- HW-004: Safety check (runs while status is still 'received';
            # sets the 'safety_ok' milestone only on pass, KD15 §1298) ---
            s3_key = s3.extract_key(submission.file_url)
            if s3_key is None:
                msg = f"Cannot extract S3 key from {submission.file_url}"
                raise ValueError(msg)

            file_path = await s3.download_file(s3_key)
            log.info("homework_file_downloaded", path=str(file_path))
            try:
                # Build course context for the safety check
                course_node = await node_repo.get_by_id(submission.course_node_id)
                target_node = await node_repo.get_by_id(submission.node_id)

                if not course_node:
                    log.warning(
                        "course_node_not_found",
                        course_node_id=str(submission.course_node_id),
                    )
                if not target_node:
                    log.warning(
                        "target_node_not_found",
                        node_id=str(submission.node_id),
                    )

                course_ctx = CourseContext(
                    course_title=course_node.title if course_node else "",
                    course_description=(
                        course_node.description or "" if course_node else ""
                    ),
                    node_title=target_node.title if target_node else "",
                    node_description=(
                        target_node.description or "" if target_node else ""
                    ),
                )

                # One resolution per submission, before Stage 1 -- because
                # Stage 1 needs it too. Recovery of a non-UTF-8 file is
                # verified against the language the text is expected to be
                # in, so the language question has to be answered before the
                # file is read, not after. The same answer then travels to
                # the sanity gate and the review graph, which used to work it
                # out separately and disagree.
                student = await StudentRepository(session).get_by_id(
                    submission.student_id
                )
                task_doc = await AuthoredDocumentRepository(session).get_by_id(
                    submission.authored_document_id
                )
                review_language = resolve_review_language(
                    explicit=submission.response_language,
                    preferred=student.preferred_language if student else None,
                    course=task_doc.language if task_doc is not None else None,
                )
                log.info(
                    "review_language_resolved",
                    source=review_language.source,
                    value=review_language.code,
                )
                # Verification languages: the course's, plus the reader's when
                # it differs. A student reviewing in Russian on a Ukrainian
                # course may legitimately submit in either, and judging their
                # letters against only one alphabet would refuse the other.
                course_language = task_doc.language if task_doc is not None else None
                verify_languages = [
                    code
                    for code in dict.fromkeys([course_language, review_language.code])
                    if code
                ]

                # --- KD18 P3: branch on task_type ---
                # A project submission bypasses the single-file path's
                # extract_submission_content + run_stage1 (fail-closed on a real
                # project's non-allowlisted files — the same wall P2's base hit,
                # 1A) and is normalized via the classify normalizer instead,
                # BEFORE safety. Non-project submissions are byte-unchanged.
                file_bytes = file_path.read_bytes()
                is_project = (
                    task_doc is not None
                    and task_doc.task_type == AssignmentType.PROJECT.value
                )

                # Set aside by Stage 1's archive pass or by the project's
                # screen; empty for any non-archive single file.
                not_opened: tuple[NotOpenedEntry, ...] = ()
                # What the signal screen noticed in the files, their names and
                # the comment -- for Stage 2 and the trace, never the review
                # (task 11). The comment is screened first: its hard refusal
                # is a refusal at the doors like any other.
                try:
                    door_flags = screen_student_note(submission.student_note)
                except SecurityRejectedError as note_exc:
                    await persist_door_refusal(session, hw_repo, sid, note_exc)
                    log.warning(
                        "homework_rejected_stage1",
                        category=note_exc.category.value,
                        detail=note_exc.detail,
                    )
                    return
                # How the file was read. ``None`` for a project submission,
                # which never goes through Stage 1, and for anything that
                # decoded as UTF-8 without recovery.
                stage1_recovered_encoding: str | None = None

                if is_project:
                    project = await process_project_submission(
                        session=session,
                        s3=s3,
                        hw_repo=hw_repo,
                        submission=submission,
                        sid=sid,
                        jid=jid,
                        file_bytes=file_bytes,
                        raw_key=s3_key,
                        languages=verify_languages,
                    )
                    if project is None:
                        # Fail-closed rejection persisted inside; the finally
                        # cleans the temp file. P4 will assemble the real Mentor
                        # delta context; here the interim text feeds safety.
                        return
                    submission_text = project.text
                    not_opened = project.not_opened
                    door_flags = (*project.flags, *door_flags)
                else:
                    # --- KD14 Stage 1 — synchronous validation ---
                    # HOMEWORK_POLICY caps at 1 MB so the in-memory read above is
                    # safe (per Phase 1.2 §6.2 option a ratify).
                    try:
                        # №14: denylist junk inside a student zip
                        # (__MACOSX/, node_modules/ …) is skipped before
                        # accounting instead of fail-closing the whole
                        # submission on a mac-packed archive.
                        stage1_result = run_stage1(
                            filename=submission.original_filename or file_path.name,
                            content=file_bytes,
                            context="homework",
                            languages=verify_languages,
                            archive_skip_matcher=denylist_prefix,
                            document_extractor=extract_document_text,
                        )
                        # Assembled inside the same ``try`` deliberately: a
                        # submission whose text will not fit the reading models
                        # is refused the same way any other pre-LLM refusal is,
                        # through the one handler below, rather than growing a
                        # second persistence path for the same kind of answer.
                        submission_text, not_opened = assemble_submission_text(
                            stage1_result,
                            file_bytes=file_bytes,
                            filename=(submission.original_filename or file_path.name),
                        )
                        stage1_recovered_encoding = stage1_result.recovered_encoding
                        door_flags = (*stage1_result.flags, *door_flags)
                    except SecurityRejectedError as stage1_exc:
                        await persist_door_refusal(session, hw_repo, sid, stage1_exc)
                        log.warning(
                            "homework_rejected_stage1",
                            category=stage1_exc.category.value,
                            detail=stage1_exc.detail,
                        )
                        return

                    # --- KD14 Stage 2 — LLM safety classifier (canonical) ---
                    # Replaces the removed ``homework_content_extracted`` /
                    # ``security_warning`` pair (DD-6-S): same question --
                    # what did we actually read out of this upload -- now
                    # answered from the single extractor's result.
                    #
                    # One unit for both shapes: bytes of the text that was
                    # read, summed over the archive's members or taken from
                    # the single file. The archive arm was the only one wired
                    # when this line replaced its predecessor, so a
                    # single-file submission has been logging "0 files, 0
                    # bytes" ever since -- true of the archive count, and
                    # simply wrong about what was read. ``files`` stays the
                    # member count and is 1 for a single file, not 0: one
                    # file was read.
                    entries = stage1_result.archive_entries
                    read_bytes = (
                        sum(len(e.content) for e in entries)
                        if entries is not None
                        else len((stage1_result.nfc_text or "").encode("utf-8"))
                    )
                    log.info(
                        "homework_content_read",
                        files=len(entries) if entries is not None else 1,
                        read_text_bytes=read_bytes,
                        not_opened=len(not_opened),
                    )

                reading = DoorReading(
                    text=submission_text,
                    not_opened=not_opened,
                    recovered_encoding=stage1_recovered_encoding,
                    flags=door_flags,
                )
                # Attempt ledger (task 13, K2): once, from what the doors read.
                # Bookkeeping only — nothing below reads it.
                await record_attempt(
                    session, sid, reading, served_by=ServedBy.TODAYS_MENTOR
                )
                await session.commit()
                # Caller-side observability log (KD-1.2-H Variant A; pairs
                # with StageRouter's ``stage_router_executing`` line).
                log.info(
                    "homework_safety_check_executing",
                    policy_context="homework",
                )
                # Stage 2 reads the student's files only: the block naming
                # what was not opened is for the review below, not for it.
                safety_result = await run_stage2_safety_check(
                    submission_text=reading.safety_text,
                    router=stage_router,
                    course_context=course_ctx,
                    screen_flags=door_flags,
                    student_note=submission.student_note,
                )
                # Carried onto the persisted verdict because this column is
                # what the read path reads: a submission that PASSES must
                # still be able to tell the student which files were skipped
                # and how the file was read -- and the trace keeps what the
                # screen noticed, for the author and support.
                carry_door_reading(safety_result, reading)
                await hw_repo.store_safety_result(
                    sid, safety_result.model_dump(mode="json")
                )
                await session.commit()

                if not safety_result.is_safe:
                    await hw_repo.update_status(
                        sid,
                        "rejected",
                        error_message=safety_result.reasoning,
                    )
                    await session.commit()
                    log.warning(
                        "homework_rejected_safety",
                        reasoning=safety_result.reasoning,
                        violations=[v.value for v in safety_result.violations],
                    )
                    return

                # Safety gate passed.
                await hw_repo.update_status(sid, "safety_ok")
                await session.commit()

                # --- sanity stage — lightweight validity gate (T7, KD15
                # §1336-1339) ---
                # Cheap binary classifier: does the submission look like an
                # attempt at the declared task? An economy gate before the
                # expensive review graph — NOT task matching (the submission is
                # anchored to its task, KD15). A high-confidence mismatch is
                # terminal (ratified A3-conservative); match or a low-confidence
                # mismatch passes through to review unchanged (no signal injected
                # into the graph context).
                sanity_service = build_sanity_gate_service(session, stage_router)
                sanity_outcome = await sanity_service.evaluate(
                    submission=submission,
                    submission_text=submission_text,
                    language=review_language.code,
                )
                await hw_repo.store_sanity_result(
                    sid, sanity_outcome.classification.model_dump(mode="json")
                )
                await session.commit()

                if sanity_outcome.gated:
                    reason = sanity_outcome.classification.reason
                    await hw_repo.update_status(sid, "mismatch", error_message=reason)
                    await session.commit()
                    log.info(
                        "homework_sanity_mismatch",
                        confidence=sanity_outcome.classification.confidence,
                        reason=reason,
                    )
                    webhook_url = resolve_webhook_url(submission, tenant)
                    if webhook_url and student:
                        mismatch_payload = build_mismatch_payload(
                            submission, student, reason=reason
                        )
                        await deliver_webhook(
                            url=webhook_url,
                            payload=mismatch_payload,
                            session=session,
                        )
                        await session.commit()
                    return

                # Sanity gate passed.
                await hw_repo.update_status(sid, "sanity_ok")
                await session.commit()

                # --- review stage — Mentor review graph (sprint-mentor T6) ---
                # The three-layer graph (vision §"Mentor review як граф",
                # D8-D12) judges the submission on the node/course/industry
                # layers, aggregates + denoises against the student's history,
                # and synthesises one human review. Only submissions that
                # cleared both safety and the sanity gate reach here.
                await hw_repo.update_status(sid, "reviewing")
                await session.commit()

                # Refresh so the graph reads fresh attributes after the safety
                # commits expired the in-memory submission.
                await session.refresh(submission)
                review_service = build_mentor_review_service(
                    session, stage_router, session_factory
                )
                review_output = await review_service.review(
                    submission=submission,
                    submission_text=submission_text,
                    language=review_language.code,
                )
                await hw_repo.store_review_result(
                    sid,
                    result=review_output.review_result.model_dump(mode="json"),
                    review_markdown=review_output.review_markdown,
                    score=review_output.score,
                )
                await session.commit()

                log.info(
                    "homework_review_complete",
                    score=review_output.score,
                    passed=review_output.review_result.verdict.passed,
                    correctness=review_output.review_result.verdict.correctness,
                )

                # --- HW-007b: Webhook — reviewed notification ---
                await hw_repo.update_status(sid, "completed")
                await session.commit()

                webhook_url = resolve_webhook_url(submission, tenant)
                if webhook_url and student:
                    # Refresh submission to pick up stored review data
                    await session.refresh(submission)
                    reviewed_payload = build_reviewed_payload(
                        submission,
                        student,
                    )
                    delivered = await deliver_webhook(
                        url=webhook_url,
                        payload=reviewed_payload,
                        session=session,
                    )
                    if delivered:
                        await hw_repo.update_status(sid, "delivered")

                # Commit the 'delivered' status write (if any); Job → complete is
                # the seam's, on this body's normal return.
                await session.commit()
                log.info("homework_processing_done")
            finally:
                if file_path.exists():
                    file_path.unlink()
                    log.debug("homework_temp_file_cleaned", path=str(file_path))

        except SecurityRejectedError as exc:
            exc.enrich(sec_ctx)
            await session.rollback()
            # Domain reaction in a fresh session (the main one rolled back): mark
            # the submission rejected. Job → failed is the seam's, on the re-raise
            # below — for homework this inverts terminal-first (the submission
            # write lands just before the Job terminal), a conscious accepted
            # degradation (Рат.2).
            async with session_factory() as err_session:
                err_hw_repo = HomeworkRepository(err_session)
                try:
                    await err_hw_repo.update_status(
                        sid,
                        "rejected",
                        error_message=str(exc),
                    )
                except ValueError as status_exc:
                    log.warning(
                        "homework_status_update_skipped",
                        reason=str(status_exc),
                    )
                await err_session.commit()
            log.warning(
                "security_violation",
                **exc.as_log_dict(),
            )
            raise

        except Exception as exc:
            await session.rollback()
            # Domain reaction in a fresh session: mark the submission failed +
            # best-effort failed webhook. Job → failed is the seam's, on the
            # re-raise below (webhook-before-terminal inversion, Рат.2).
            async with session_factory() as err_session:
                err_hw_repo = HomeworkRepository(err_session)
                failed_set = False
                try:
                    await err_hw_repo.update_status(
                        sid, "failed", error_message=error_text_without_values(exc)
                    )
                    failed_set = True
                except ValueError as status_exc:
                    log.warning(
                        "homework_status_update_skipped",
                        reason=str(status_exc),
                    )
                await err_session.commit()
                # Best-effort 'failed' webhook (T7) — only when we actually moved
                # the submission to 'failed' (skip if it was already terminal,
                # which carries its own webhook). A webhook error must never mask
                # the processing failure.
                if failed_set:
                    try:
                        await _notify_homework_failed(
                            err_session, sid, reason=FAILED_REASON_CODE
                        )
                    except Exception:
                        log.warning("homework_failed_webhook_skipped", exc_info=True)
            if isinstance(exc, ValidationError):
                log.error(
                    "homework_processing_failed",
                    error=type(exc).__name__,
                    problems=problems_without_values(exc),
                )
            else:
                log.error("homework_processing_failed", error=str(exc))
            raise


async def _regenerate_on_terminal(
    ctx: dict[str, Any],
    job_id: str,
    vertex_node_id: str,
    *_rest: Any,
    outcome: SeamTerminal,
    **_kwargs: Any,
) -> None:
    """The regeneration's charge ends here on every outcome (BIL-E).

    The author's processing, as :func:`_ingest_on_terminal`: ``complete``
    settles the cost of the job's calls the author pays, ``failed`` and
    ``obsolete`` release its reserve
    (``billing.funds.node_summary_regeneration_ended``; never raises, nothing
    while charging is off). Runs after the seam's durable terminal write.
    """
    from course_supporter.billing.funds import node_summary_regeneration_ended

    await node_summary_regeneration_ended(
        ctx["session_factory"],
        job_id=uuid.UUID(job_id),
        vertex_node_id=uuid.UUID(vertex_node_id),
        completed=outcome.status == "complete",
    )


@through_seam(on_terminal=_regenerate_on_terminal)
async def arq_regenerate_node_summary(
    ctx: dict[str, Any],
    job_id: str,
    vertex_node_id: str,
    force: bool = False,
) -> None:
    """ARQ task body: drive the two-pass methodist generation orchestrator.

    Wrapped by the L2 execution seam (:func:`through_seam`), which owns the
    ``Job.status`` lifecycle (active → complete on return / failed on raise) and
    the vertex-node liveness check (a soft-deleted vertex → ``obsolete``, this
    body skipped). The body is therefore pure domain: ContextVar plumbing so
    every ESC row resolves the caller's tenant/job, the shadow estimate and the
    author's threshold and reserve, then ``orch.run`` to completion. Per-node
    errors are recorded into ``Job.stage_progress.errors[]`` by the orchestrator
    regardless; a raised exception becomes the seam's ``failed`` terminal (the
    body's session rolls back on exit, the seam writes the terminal in its own
    fresh session). The charge ends in :func:`_regenerate_on_terminal`.

    The single production-shaped entry point for ``orch.run()`` (Phase 3.2.4
    invariant 4 — routes never invoke the orchestrator synchronously).

    Args:
        ctx: ARQ worker context (session_factory, stage_router).
        job_id: Job UUID as string (ARQ serialises via JSON).
        vertex_node_id: Vertex CourseNode UUID as string — the root of
            the subtree the run will visit.
        force: The K1-ratified meaning here is informational only —
            the 422 decision on ``uncovered_stale_node_ids`` lives
            in the calling route. By the time this task runs the
            decision has already been made (route either raised
            422 or accepted), so the task carries ``force`` through
            to ``orch.run()`` purely for diagnostic / resume-replay
            symmetry. Memo-skip on both axes is unconditional.
    """
    from course_supporter.agents.methodist_factory import (
        build_node_summary_orchestrator,
    )
    from course_supporter.llm.stage_router import StageRouter

    jid = uuid.UUID(job_id)
    vid = uuid.UUID(vertex_node_id)
    session_factory: async_sessionmaker[AsyncSession] = ctx["session_factory"]
    stage_router: StageRouter = ctx["stage_router"]

    log = structlog.get_logger().bind(
        job_id=job_id, vertex_node_id=vertex_node_id, force=force
    )
    await set_tenant_from_job(session_factory, jid)
    set_job_from_arq(jid)
    log.info("node_summary_regeneration_started")

    # Shadow price estimate (BIL-D), then the author's threshold and reserve
    # (BIL-E): the scope and the stale nodes are known, the first model call is
    # below. An author without credit short of the price fails the job here
    # (InsufficientUnitsError → error_category insufficient_units), before any
    # model call; the estimate itself never raises.
    await shadow_node_summary_regeneration(
        session_factory=session_factory, vertex_node_id=vid, job_id=jid
    )

    async with session_factory() as session:
        orch = build_node_summary_orchestrator(session, stage_router)
        await orch.run(job_id=jid, vertex_node_id=vid, force=force)
        await session.commit()
    log.info("node_summary_regeneration_done")
