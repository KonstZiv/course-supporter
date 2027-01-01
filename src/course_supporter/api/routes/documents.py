"""Authored document management API endpoints.

Provides CRUD operations for authored documents attached to course
tree nodes. Each document goes through a lifecycle (RAW → PENDING →
READY/ERROR) tracked via the derived ``state`` property. Ingestion
is auto-enqueued on creation and can be retried on failure.

Tenant isolation is enforced by verifying node ownership via tenant_id.

Routes
------
- ``POST   /nodes/{nid}/documents``                — Add document to node
- ``POST   /nodes/{nid}/documents/upload-url``     — Get presigned upload URL
- ``POST   /nodes/{nid}/documents/confirm-upload`` — Confirm presigned upload
- ``GET    /nodes/{nid}/documents``                — List documents for node
- ``GET    /documents/{did}``                      — Get single document
- ``PATCH  /documents/{did}``                      — Update document
- ``DELETE /documents/{did}``                      — Delete document (KD3 cascade)
- ``POST   /documents/{did}/reorder``              — Move among its node's documents
- ``POST   /documents/{did}/retry``                — Retry failed ingestion
- ``POST   /documents/{did}/file-roles``           — Confirm file-role decision (№21)
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import uuid
from collections.abc import Sequence
from typing import Annotated, Any, Final

import structlog
from arq.connections import ArqRedis
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from course_supporter.api.deps import get_arq_redis, get_s3_client, get_session
from course_supporter.api.routes._author_shared import (
    collect_documents_s3_keys,
    draft_refused,
    security_rejected,
    too_large_a_test,
)
from course_supporter.api.schemas import (
    AuthoredDocumentCreateResponse,
    AuthoredDocumentResponse,
    AuthoredDocumentUpdateRequest,
    ConfirmUploadRequest,
    DocumentReorderRequest,
    DocumentStructureEntry,
    DocumentStructureResponse,
    FileRolesDecisionRequest,
    PresignedUrlRequest,
    PresignedUrlResponse,
    ProcessingEstimate,
    ProjectBaseAttachResponse,
    ProjectBaseManifestResponse,
    ProjectBaseStateResponse,
)
from course_supporter.api.upload_validation import (
    PROJECT_ARCHIVE_MAX_UPLOAD_BYTES,
    check_platform,
)
from course_supporter.auth.context import TenantContext
from course_supporter.auth.registry import AuthScope
from course_supporter.auth.scopes import require_scope
from course_supporter.config import get_settings
from course_supporter.enqueue import (
    enqueue_base_normalize,
    enqueue_document_preparation,
    enqueue_ingestion,
)
from course_supporter.homework.reference_service import ReadOnlyQueue
from course_supporter.homework.test_object_service import TestObjectService
from course_supporter.homework.test_yaml import (
    MAX_BODY_BYTES,
    MAX_TITLE_CHARS,
    DraftRefusalCode,
    DraftRefusedError,
    LoadedDraft,
    RefusalPlace,
    load_test_yaml,
    screen_texts,
)
from course_supporter.ingestion.base import ProcessingError, UnsupportedFormatError
from course_supporter.ingestion.code_structure import split_structure_reason
from course_supporter.ingestion.video_pipeline import media
from course_supporter.jobs.cancellation_service import JobCancellationService
from course_supporter.language import (
    InvalidLanguageError,
    LanguageNotAllowedError,
    normalize_and_validate,
)
from course_supporter.models.source import (
    AssignmentType,
    MaterialPurpose,
    MaterialRole,
    SourceType,
)
from course_supporter.normalizer import manifest_from_jsonb
from course_supporter.security import AUTHORED_POLICY, run_stage1
from course_supporter.security.data_files import (
    DATA_FILE_MAX_BYTES,
    check_data_file_content,
    check_data_file_name,
    check_data_file_size,
)
from course_supporter.security.exceptions import (
    ErrorCategory,
    SecurityRejectedError,
)
from course_supporter.security.file_type import extension_of
from course_supporter.security.policies import (
    CODE_EXTENSIONS,
    get_max_size_for_extension,
)
from course_supporter.security.stage1 import archive_kind_for_filename
from course_supporter.security.text_screen import screen_text
from course_supporter.services.s3_cleanup_orchestration import enqueue_s3_cleanup
from course_supporter.storage.authored_document_repository import (
    AuthoredDocumentRepository,
    MaterialsBusyError,
)
from course_supporter.storage.cascade import CascadeDeleteService, build_cascade_map
from course_supporter.storage.content_hash import ContentHashService
from course_supporter.storage.course_node_repository import CourseNodeRepository
from course_supporter.storage.document_summary_repository import (
    NO_SUMMARY_NAMES,
    DocumentSummaryRepository,
)
from course_supporter.storage.job_repository import JobRepository
from course_supporter.storage.orm import AuthoredDocument, Job
from course_supporter.storage.project_base_repository import ProjectBaseRepository
from course_supporter.storage.s3 import S3Client, sanitize_s3_key, upload_file_chunks

logger = structlog.get_logger()

router = APIRouter(tags=["documents"])

# One string for every "you cannot see this document" answer — unknown id,
# foreign tenant, or a surface the document does not have. Named rather than
# repeated so a future edit cannot make one of them distinguishable, which is
# how an enumeration oracle starts.
_DOCUMENT_NOT_FOUND: Final[str] = "Document not found"

# KD18 P2 (Decision 1, 1A): raw-upload size cap for an author base archive
# (compressed bytes). Shared with the student project-submission route from one
# home (DD-6-Y) — the two must not drift. Distinct from the shared
# _PROJECT_NORMALIZE_LIMITS, which bound the UNPACK. Enforced by streaming
# cutoff (never buffer-then-check).
_BASE_ARCHIVE_MAX_UPLOAD_BYTES: Final[int] = PROJECT_ARCHIVE_MAX_UPLOAD_BYTES
_BASE_UPLOAD_CHUNK_BYTES: Final[int] = 1024 * 1024


async def _read_upload_capped(file: UploadFile, cap: int) -> bytes:
    """Read an upload fully into memory, enforcing ``cap`` DURING the read.

    A fast pre-check on the declared ``Content-Length`` rejects an oversize
    upload before reading a byte; the chunked loop then re-enforces the cap
    against the ACTUAL bytes (Content-Length can lie), stopping the moment the
    running total exceeds ``cap`` — the upload is never fully buffered when
    oversize, and no S3 write happens on rejection. Raises ``413``.
    """
    if file.size is not None and file.size > cap:
        raise HTTPException(
            status_code=413,
            detail={
                "code": "UPLOAD_TOO_LARGE",
                "details": f"upload {file.size} bytes exceeds base archive cap {cap}",
            },
        )
    chunks: list[bytes] = []
    total = 0
    while chunk := await file.read(_BASE_UPLOAD_CHUNK_BYTES):
        total += len(chunk)
        if total > cap:
            raise HTTPException(
                status_code=413,
                detail={
                    "code": "UPLOAD_TOO_LARGE",
                    "details": f"upload exceeds base archive cap {cap} bytes",
                },
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _enforce_code_routing(source_type: SourceType, upload_ext: str) -> None:
    """Enforce the code↔extension routing invariant on both upload paths.

    Two directions (task-code-materials commit 3):

    * ``source_type=code`` accepts only a source-file extension
      (:data:`CODE_EXTENSIONS`) or a ``.zip`` project archive (R1).
    * ``.zip`` exists in the authored whitelist ONLY for code — a zip
      declared as any other source_type has no processor and would die
      async; fail it fast and deterministically here instead.

    Raises:
        HTTPException: 400 SECURITY_REJECTED / FORBIDDEN_TYPE when a
            code upload carries a non-code extension; 422 structured
            when an archive is declared as a non-code source_type.
    """
    if source_type == SourceType.CODE:
        if upload_ext != "zip" and upload_ext not in CODE_EXTENSIONS:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "SECURITY_REJECTED",
                    "category": ErrorCategory.FORBIDDEN_TYPE.value,
                    "details": (
                        f"extension {upload_ext!r} is not a recognised source-code "
                        f"extension or .zip archive for source_type 'code'"
                    ),
                },
            )
    elif upload_ext == "zip":
        raise HTTPException(
            status_code=422,
            detail={
                "code": "ARCHIVE_REQUIRES_CODE",
                "details": (
                    "archive uploads are accepted only as source_type='code' "
                    "project archives"
                ),
            },
        )


def _processing_estimate() -> ProcessingEstimate:
    """Build the DD-3.3c-I-B queue-wait hint from operator-tuned settings."""
    s = get_settings()
    return ProcessingEstimate(
        max_hours=s.intake_hint_max_hours,
        check_after_hours=s.intake_hint_check_after_hours,
    )


async def _cleanup_s3_best_effort(s3: S3Client, key: str) -> None:
    """Best-effort cleanup of newly uploaded S3 object on rejection/failure path
    (DD-3.3c-L, DD-6-U).
    """
    try:
        await s3.delete_object(key)
    except Exception:
        logger.warning(
            "rejection_s3_cleanup_failed",
            key=key,
            exc_info=True,
        )


def _should_cleanup_confirm_reject(exc: HTTPException) -> bool:
    """Decide whether confirm_upload rejection should delete client's S3 object
    (DD-3.3c-L).

    Permanent rejections before commit (400 Stage 1 / slide cap, 422 duration
    probe failure) clean up the orphaned S3 object.
    Temporary rejections (503 INTAKE_OVERLOADED / INTAKE_PROBE_UNAVAILABLE)
    preserve the object so client can retry confirm_upload later with the same key.
    """
    if exc.status_code == 503:
        return False
    return exc.status_code in (400, 422)


async def _intake_video_duration_sec(
    source_type: SourceType,
    *,
    content: bytes | None = None,
    url: str | None = None,
    filename: str = "upload",
) -> float | None:
    """Probe a video's duration at intake and enforce the 150-min cap.

    Returns the measured duration (seconds) for a video, or ``None`` for
    non-video source types (they carry no video-hours and so never gate).
    For video, ffprobes the already-local upload ``content`` or resolves the
    remote ``url`` via yt-dlp metadata. Beyond measuring, this is the single
    intake choke-point that also APPLIES the shared duration cap
    (``max_media_duration_sec``): an over-long video is rejected here, before
    it is stored and enqueued, covering all three callers (multipart file,
    multipart URL, presigned confirm). The worker guards (audio post-STT,
    video post-ffprobe) stay as the last line of defence.

    Failures and rejections map to clean statuses, never a bare 500:

    * :class:`UnsupportedFormatError` — the input itself is bad
      (private/unavailable/corrupt/non-video/no derivable duration). 422
      ``INTAKE_DURATION_UNAVAILABLE``; retrying the same input won't help.
    * :class:`ProcessingError` — the probe operation failed transiently
      (yt-dlp / ffprobe timeout, or missing binary; both raised by
      ``media._run``). 503 ``INTAKE_PROBE_UNAVAILABLE`` + ``Retry-After``;
      retrying makes sense. Mirrors the gate's 503. Ordered AFTER the
      ``UnsupportedFormatError`` clause — it is a subclass, so the specific
      input-error case must match first.
    * Duration over the cap — 400 ``INTAKE_DURATION_EXCEEDED`` with the same
      ``{code, category, details}`` envelope the size reject uses, so the UI
      surfaces the reason through its existing error-body reader.
    """
    if source_type != SourceType.VIDEO:
        return None
    try:
        if content is not None:
            duration_sec = await media.probe_intake_duration_from_bytes(
                content, filename=filename
            )
        elif url is not None:
            duration_sec = await media.probe_intake_duration_sec(url)
        else:
            # Programmer error — every callsite supplies content or url. An
            # explicit raise (not assert, which -O strips) turns a missing
            # invariant into a loud failure instead of a silent None probe.
            msg = "video intake probe requires either content or url"
            raise ValueError(msg)
    except UnsupportedFormatError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "INTAKE_DURATION_UNAVAILABLE",
                "category": "duration_probe",
                "details": str(exc),
            },
        ) from exc
    except ProcessingError as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "INTAKE_PROBE_UNAVAILABLE",
                "category": "duration_probe",
                "details": (
                    f"Could not reach the video source to determine its "
                    f"duration ({exc}). This is usually transient — please "
                    f"try again."
                ),
            },
            headers={
                "Retry-After": str(
                    int(get_settings().intake_hint_check_after_hours * 3600)
                )
            },
        ) from exc

    # Enforce the shared 150-min capability cap (ARC.md §9) over the duration
    # just measured, so an over-long video is refused at intake, before it is
    # stored and enqueued, instead of after the worker downloads and probes it.
    # Same ``{code, category, details}`` envelope as the size reject (the UI
    # reads ``details``); product-language text, no internal tokens.
    max_sec = get_settings().max_media_duration_sec
    if duration_sec > max_sec:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "INTAKE_DURATION_EXCEEDED",
                "category": "duration_limit",
                "details": (
                    f"Система обробляє відео тривалістю до {max_sec // 60} "
                    f"хвилин; це відео — {round(duration_sec / 60)} хв."
                ),
            },
        )
    return duration_sec


SessionDep = Annotated[AsyncSession, Depends(get_session)]
S3Dep = Annotated[S3Client, Depends(get_s3_client)]
PrepDep = Annotated[TenantContext, Depends(require_scope(AuthScope.PREP))]
SharedDep = Annotated[
    TenantContext, Depends(require_scope(AuthScope.PREP, AuthScope.CHECK))
]
ArqDep = Annotated[ArqRedis, Depends(get_arq_redis)]

# KD-2.3-I / KD-2.3-M — HTTP-side slide-count cap for presentation uploads.
# Fast pre-validation (<200 ms) keeps the heavy LibreOffice convert in the
# ARQ worker (sub-area #4 / #7), not the request handler.
_MAX_PRESENTATION_SLIDES: Final[int] = 100


def _presentation_slide_count(ext: str, content: bytes) -> int | None:
    """Count slides/pages of a presentation upload for the slide-count gate.

    Returns the count for the formats inspectable in-process well under the
    KD-2.3-I 200 ms budget:

    * ``pdf`` -- PyMuPDF page count (mirrors the worker
      ``_extract_pdf_pages`` open pattern).
    * ``pptx`` -- python-pptx slide count.

    Returns ``None`` (skip the gate, defer to the worker) for:

    * ``ppt`` -- legacy binary PowerPoint; python-pptx reads only OOXML
      ``.pptx`` and PyMuPDF cannot open ``.ppt``.
    * a magic-valid but structurally corrupt ``pdf`` / ``pptx`` payload --
      it cannot be counted HTTP-side, so the gate is skipped and the worker
      enforces authoritatively after the LibreOffice convert (CA-3) -- the
      same defer-to-worker semantic as the ``.ppt`` skip.
    """
    ext_lower = ext.lower()
    if ext_lower not in ("pdf", "pptx"):
        # ``ppt`` (legacy binary) and any non-presentation extension: skip.
        return None

    import io
    import zipfile

    import fitz
    from pptx import Presentation
    from pptx.exc import PackageNotFoundError

    try:
        if ext_lower == "pdf":
            with fitz.open(stream=content, filetype="pdf") as doc:
                return int(doc.page_count)
        return len(Presentation(io.BytesIO(content)).slides)
    except (fitz.FileDataError, PackageNotFoundError, zipfile.BadZipFile) as exc:
        # Magic-valid but structurally corrupt payload: skip the gate and let
        # the worker enforce post-LibreOffice (CA-3). Narrow catch only --
        # broad ``except`` would mask real bugs (Rule #14 spirit). ``KeyError``
        # (a valid ZIP that is not a PPTX package) is deliberately NOT caught:
        # run_stage1's libmagic MIME check rejects a non-PPTX ZIP as a type
        # mismatch before this runs in production, and KeyError is too generic
        # to swallow safely.
        logger.warning(
            "slide_count_inspect_failed",
            extension=ext_lower,
            byte_size=len(content),
            exception_type=type(exc).__name__,
        )
        return None


def _enforce_presentation_slide_cap(
    source_type: SourceType, ext: str, content: bytes
) -> None:
    """Raise on a presentation upload that exceeds the slide cap.

    No-op unless ``source_type`` is ``PRESENTATION`` and the format is
    HTTP-inspectable and over :data:`_MAX_PRESENTATION_SLIDES`. Reuses
    :class:`SecurityRejectedError` (KD-2.3-M — no new exception class); the
    caller's existing ``except SecurityRejectedError`` block maps it to the
    uniform HTTP 400 ``SECURITY_REJECTED`` shape.

    DD-SP-D (variant B): unlike the checks inside :func:`run_stage1`,
    this rejection is raised here — outside ``run_stage1`` — so the shared
    ``stage1.rejected`` journal would never record it. It logs the full
    technical text itself before raising, so a later human-facing UI phrase
    does not become its only copy.
    """
    if source_type != SourceType.PRESENTATION:
        return
    count = _presentation_slide_count(ext, content)
    if count is not None and count > _MAX_PRESENTATION_SLIDES:
        exc = SecurityRejectedError(
            ErrorCategory.SLIDE_COUNT_LIMIT,
            f"slide count {count} exceeds presentation limit "
            f"{_MAX_PRESENTATION_SLIDES}",
        )
        logger.warning("stage1.rejected", **exc.as_log_dict())
        raise exc


async def _verification_languages(
    session: AsyncSession,
    *,
    node_id: uuid.UUID,
    tenant_id: uuid.UUID,
    explicit: str | None,
) -> list[str]:
    """Languages an authored upload's text is expected to be written in.

    Stage 1 verifies a recovered encoding by asking whether the recovered
    text is written in a language the course uses, so it has to be told
    which. Order: the language the author declared for this material, then
    the course's own -- which lives on the ROOT node (Phase 2.4.13 makes it
    mandatory there via a CHECK constraint) and is reached by walking the
    parent chain, since the node being uploaded into usually carries NULL.

    An empty answer is a real answer, not a failure: with no language to
    verify against, a non-UTF-8 file is refused with ``charset_violation``
    rather than decoded on a guess. That is the same refusal the student
    side has always given; what changes is that the author now gets it too,
    instead of silently getting noise.
    """
    if explicit:
        with contextlib.suppress(InvalidLanguageError, LanguageNotAllowedError):
            # Normalized here rather than trusted: the multipart route
            # validates its form value, the confirm route's body field is a
            # plain string, and both end up in this one place.
            return [normalize_and_validate(explicit)]
    root = await CourseNodeRepository(session).get_root_for(
        node_id, tenant_id=tenant_id
    )
    language = getattr(root, "default_language", None)
    return [language] if language else []


async def _require_node_for_tenant(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    node_id: uuid.UUID,
) -> object:
    """Verify the node exists and belongs to the tenant."""
    repo = CourseNodeRepository(session)
    node = await repo.get_by_id(node_id)
    if node is None or node.tenant_id != tenant_id:
        raise HTTPException(status_code=404, detail="Node not found")
    return node


async def _require_document_for_tenant(
    document_repo: AuthoredDocumentRepository,
    node_repo: CourseNodeRepository,
    document_id: uuid.UUID,
    tenant_id: uuid.UUID,
) -> AuthoredDocument:
    """Verify the document exists and belongs to the tenant.

    Checks AuthoredDocument → CourseNode → tenant_id chain.
    """
    document = await document_repo.get_by_id(document_id)
    if document is None:
        raise HTTPException(status_code=404, detail=_DOCUMENT_NOT_FOUND)

    node = await node_repo.get_by_id(document.course_node_id)
    if node is None or node.tenant_id != tenant_id:
        raise HTTPException(status_code=404, detail=_DOCUMENT_NOT_FOUND)
    return document


async def _enqueue_document_flow(
    *,
    redis: ArqRedis,
    session: AsyncSession,
    tenant_id: uuid.UUID,
    document: AuthoredDocument,
    duration_sec: float | None = None,
) -> Job:
    """№21 BE8 flow-switch: route a document to the right ingestion entry point.

    A ``code`` document enters DOCUMENT_PREPARATION first — the author confirms
    file roles (full source vs auxiliary vs structure-only) before the expensive
    two-pass pipeline runs; the prep job's rule of three (decision 19) or the
    confirm endpoint then enqueues DOCUMENT_PROCESSING. Every other source_type
    enqueues ingestion directly, unchanged (I6). Both helpers bind the fresh job
    to the document, so the create/retry response and later polls show the
    in-flight phase uniformly (queued/processing).
    """
    if document.source_type == SourceType.CODE:
        return await enqueue_document_preparation(
            redis=redis,
            session=session,
            tenant_id=tenant_id,
            node_id=document.course_node_id,
            authored_document_id=document.id,
        )
    return await enqueue_ingestion(
        redis=redis,
        session=session,
        tenant_id=tenant_id,
        node_id=document.course_node_id,
        material_id=document.id,
        source_type=document.source_type,
        source_url=document.source_url,
        duration_sec=duration_sec,
    )


# ── A test written in the system (mentor-rebuild task 07b, commit E2) ──

_YAML_EXTENSIONS: Final = frozenset({"yaml", "yml"})
"""The extensions a test is uploaded under (task 07b, decision 18)."""


def _test_object_source_reserved() -> HTTPException:
    """``test_object`` named by a client: refused before anything is read.

    Only the system gives a document that kind — the author's test routes, and
    a YAML file uploaded here with the task kind ``test``. A request naming it
    would otherwise have a document created and sent to a processing no worker
    does.
    """
    return HTTPException(
        status_code=422,
        detail={
            "code": "TEST_OBJECT_SOURCE_RESERVED",
            "details": (
                "source_type 'test_object' is not for a client to name: a test "
                "is written by its own route, or uploaded as a YAML file with "
                "task_type 'test'"
            ),
        },
    )


def _test_file_not_yaml() -> HTTPException:
    """A test sent as anything but a YAML file through the multipart upload."""
    return HTTPException(
        status_code=422,
        detail={
            "code": "TEST_FILE_NOT_YAML",
            "details": (
                "a test is uploaded as a YAML file (.yaml or .yml) through the "
                "multipart document route; another file, a link or a presigned "
                "upload is not a test"
            ),
        },
    )


def _kind_refusal(code: str, details: str) -> HTTPException:
    """A request this kind of material does not take: a test written in the
    system (PRE-FLIGHT 7.3) or a data file."""
    return HTTPException(status_code=422, detail={"code": code, "details": details})


def _title_from_file(name: str) -> str:
    """A file's name without its YAML extension: a test's name when it has none.

    >>> _title_from_file("lecture 3.yaml")
    'lecture 3'
    >>> _title_from_file("notes.YML")
    'notes'
    """
    base = name.rsplit("/", 1)[-1].strip()
    stem, dot, extension = base.rpartition(".")
    if dot and stem.strip() and extension.lower() in _YAML_EXTENSIONS:
        base = stem.strip()
    return base[:MAX_TITLE_CHARS]


def _read_test_file(
    content: bytes, *, language: str | None, filename: str, name_source: str
) -> LoadedDraft:
    """A test's YAML file read as a draft, and named.

    The synchronous, CPU-bound part of :func:`_create_written_test_from_file`
    -- Stage 1 over the file and the YAML parse (``load_test_yaml``), the
    screens of a name taken from the file (``screen_texts``) -- in one
    function, so the route awaits it in a worker thread
    (``await asyncio.to_thread(_read_test_file, ...)``) instead of running it
    on the event loop.

    Args:
        content: The file's bytes.
        language: The course's language, for Stage 1 and the screens.
        filename: The file's name, as Stage 1 reads its extension.
        name_source: The name the test takes when the file gives no
            ``title`` -- the request's ``filename`` or the file's name, its
            YAML extension dropped (:func:`_title_from_file`).

    Returns:
        The draft, with the file's ``title`` or else ``name_source``'s.

    Raises:
        DraftRefusedError: The file breaks a rule of the format.
        SecurityRejectedError: A Stage 1 screen refused the file or a text.
    """
    loaded = load_test_yaml(content, language=language, filename=filename)
    if loaded.title is None:
        loaded = screen_texts(
            LoadedDraft(title=_title_from_file(name_source), body=loaded.body),
            language=language,
        )
    return loaded


async def _create_written_test_from_file(
    *,
    session: AsyncSession,
    tenant: TenantContext,
    node_id: uuid.UUID,
    file: UploadFile | None,
    filename: str | None,
) -> AuthoredDocumentCreateResponse:
    """A YAML file with the task kind ``test``: a test written in the system.

    Decision 18 (PRE-FLIGHT section 7.2): the file is read into the test's draft
    and kept nowhere else — no storage write, no processing job — since the raw
    YAML is not stored (decision 1) and a written test is never processed. The
    checks are the author's routes' own: the format's rules with their place,
    and the Stage 1 screens over the file and over its texts. The test takes
    the course's language, whatever the request names, and is named by the
    file's ``title``, or else by the file's name without its extension
    (decision 7); it is an educational task whatever role the request names
    (section 4.3). The response carries no job.
    """
    if file is None or extension_of(file.filename or "") not in _YAML_EXTENSIONS:
        raise _test_file_not_yaml()
    await _require_node_for_tenant(session, tenant.tenant_id, node_id)
    root = await CourseNodeRepository(session).get_root_for(
        node_id, tenant_id=tenant.tenant_id
    )
    if root is None:
        msg = f"node {node_id} reaches no root of its own tenant"
        raise RuntimeError(msg)
    if file.size is not None and file.size > MAX_BODY_BYTES:
        raise draft_refused(too_large_a_test())
    content = await file.read(MAX_BODY_BYTES + 1)
    if len(content) > MAX_BODY_BYTES:
        raise draft_refused(too_large_a_test())
    service = TestObjectService(session, ReadOnlyQueue())
    language = await service.course_language(root.id)
    try:
        # Off the event loop: Stage 1 and the YAML parse are CPU-bound.
        loaded = await asyncio.to_thread(
            _read_test_file,
            content,
            language=language,
            filename=file.filename or "test.yaml",
            name_source=filename or file.filename or "",
        )
    except DraftRefusedError as exc:
        raise draft_refused(exc) from exc
    except SecurityRejectedError as exc:
        raise security_rejected(exc) from exc
    if loaded.title is None:
        msg = "a test read from a file was left without a name"
        raise RuntimeError(msg)
    document = await service.create(
        node_id, loaded.body, title=loaded.title, language=language
    )
    await session.commit()
    logger.info(
        "written_test_uploaded", document_id=str(document.id), node_id=str(node_id)
    )
    return AuthoredDocumentCreateResponse.model_validate(document)


# ── A data file of a task ──


def _data_is_not_a_task() -> HTTPException:
    return _kind_refusal(
        "DATA_IS_NOT_A_TASK",
        "a data file is no task and takes no task_type; add it after its task",
    )


def _data_not_processed() -> HTTPException:
    return _kind_refusal(
        "DATA_NOT_PROCESSED",
        "a data file is never processed: it is ready as soon as it is added",
    )


async def _create_data_file(
    *,
    session: AsyncSession,
    s3: S3Client,
    tenant: TenantContext,
    node_id: uuid.UUID,
    file: UploadFile | None,
    source_url: str | None,
    filename: str | None,
    material_role: MaterialRole,
    task_type: AssignmentType | None,
) -> AuthoredDocumentCreateResponse:
    """``source_type=data`` of the multipart route: a file and nothing else."""
    if task_type is not None:
        raise _data_is_not_a_task()
    if file is None or source_url is not None:
        raise _kind_refusal(
            "DATA_IS_A_FILE", "a data file is uploaded as a file, not given by a link"
        )
    await _require_node_for_tenant(session, tenant.tenant_id, node_id)
    # The name the student saves the file under is the one checked.
    name = filename or file.filename or ""
    try:
        check_data_file_name(name)
        content = await file.read(DATA_FILE_MAX_BYTES + 1)
        await asyncio.to_thread(check_data_file_content, content)
    except SecurityRejectedError as exc:
        raise security_rejected(exc) from exc
    await file.seek(0)
    url, _ = await s3.upload_smart(
        stream=upload_file_chunks(file),
        key=f"{node_id}/{uuid.uuid4()}/{sanitize_s3_key(name)}",
        content_type=file.content_type or "application/octet-stream",
        file_size=file.size,
    )
    return await _save_data_file(
        session,
        node_id,
        url=url,
        name=name,
        content=content,
        material_role=material_role,
    )


async def _save_data_file(
    session: AsyncSession,
    node_id: uuid.UUID,
    *,
    url: str,
    name: str,
    content: bytes,
    material_role: MaterialRole,
) -> AuthoredDocumentCreateResponse:
    """The material of a stored data file: ready at once, with no job.

    Named by its file (no ``title``), ``purpose`` ``task_data``. It has no
    language: nobody reads it as a text.
    """
    document = await AuthoredDocumentRepository(session).create(
        node_id=node_id,
        source_type=SourceType.DATA,
        source_url=url,
        filename=name,
        material_role=material_role,
        purpose=MaterialPurpose.TASK_DATA,
        raw_hash=hashlib.sha256(content).hexdigest(),
        raw_size_bytes=len(content),
    )
    await session.commit()
    logger.info("data_file_added", document_id=str(document.id), node_id=str(node_id))
    return AuthoredDocumentCreateResponse.model_validate(document)


@router.post("/nodes/{node_id}/documents", status_code=201)
async def create_document(
    node_id: uuid.UUID,
    tenant: PrepDep,
    session: SessionDep,
    s3: S3Dep,
    arq: ArqDep,
    source_type: Annotated[
        SourceType,
        Form(
            description="Document type: video, presentation, text, web, "
            "audio, code, or data (a file the student's program reads).",
        ),
    ],
    material_role: Annotated[
        MaterialRole,
        Form(
            description="Role: educational (delivers content) "
            "or methodological (declares course intent).",
        ),
    ] = MaterialRole.EDUCATIONAL,
    task_type: Annotated[
        AssignmentType | None,
        Form(
            description=(
                "Mark the document as a concrete task of the given taxonomy "
                "tier (test, short_task, task, project). Omit for regular "
                "documents."
            ),
        ),
    ] = None,
    source_url: Annotated[
        str | None,
        Form(description="URL to the source document. Required if no file."),
    ] = None,
    file: Annotated[
        UploadFile | None,
        File(
            description=(
                "File upload (multipart). Accepted formats: "
                "presentation (pdf, pptx), text (md, txt, docx, html), "
                "video (mp4, webm, mkv, avi), audio (mp3, wav, m4a, ogg, "
                "flac), code (source files or a .zip project archive), "
                "data (csv, json, geojson, log, txt; up to 10 MB). "
                "Required if source_url is not provided."
            ),
        ),
    ] = None,
    filename: Annotated[
        str | None,
        Form(description="Override filename (optional, defaults to uploaded name)."),
    ] = None,
    language: Annotated[
        str | None,
        Form(
            description=(
                "Optional language override. Accepts ISO 639-1 / 639-3 / "
                "English name; stored as canonical ISO 639-3. When empty, "
                "the course default is used and STT falls back to "
                "auto-detection."
            ),
        ),
    ] = None,
) -> AuthoredDocumentCreateResponse:
    """Add a new authored document to a tree node.

    Accepts either a URL or a file upload. If a file is provided,
    it is uploaded to S3/MinIO and the resulting URL is stored.

    Creates an ``AuthoredDocument`` and auto-enqueues an ingestion job
    via ARQ. The ``job_id`` in the response can be used to track
    processing status via ``GET /api/v1/jobs/{job_id}``.

    A YAML file with ``task_type=test`` is a test written in the system (task
    07b): its draft, no storage write, no job, ``job_id: null``; any other file
    or a link with that task type is 422 ``TEST_FILE_NOT_YAML``. A request
    naming ``source_type=test_object`` is 422 ``TEST_OBJECT_SOURCE_RESERVED``.

    ``source_type=data`` is a file the student's program reads: ready at once,
    ``job_id: null``, ``purpose: task_data``, named by its file. Its own list of
    extensions, up to 10 MB, a text; nothing else of it is checked. A link is
    422 ``DATA_IS_A_FILE``, a ``task_type`` 422 ``DATA_IS_NOT_A_TASK``;
    ``language`` is not read.
    """
    if source_type == SourceType.TEST_OBJECT:
        raise _test_object_source_reserved()
    if source_type == SourceType.DATA:
        return await _create_data_file(
            session=session,
            s3=s3,
            tenant=tenant,
            node_id=node_id,
            file=file,
            source_url=source_url,
            filename=filename,
            material_role=material_role,
            task_type=task_type,
        )
    if source_url is None and file is None:
        raise HTTPException(
            status_code=422,
            detail="Either source_url or file must be provided",
        )

    # FastAPI ``Form()`` does not run Pydantic field validators, so the
    # language helper is invoked explicitly here. Without the explicit
    # ``HTTPException``, the helper's ``ValueError`` subclasses would
    # bubble as a 500 instead of a 422 (Task 2.4.13 fix-1 ratify).
    if language is not None:
        try:
            language = normalize_and_validate(language)
        except (InvalidLanguageError, LanguageNotAllowedError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    # A test is written in the system: a YAML file becomes one, and nothing
    # else is a test — before the kind's own checks, since the interface sends
    # a test's YAML as ``code`` (task 07b, decision 18).
    if task_type == AssignmentType.TEST:
        return await _create_written_test_from_file(
            session=session,
            tenant=tenant,
            node_id=node_id,
            file=file,
            filename=filename,
        )

    if source_type == SourceType.CODE and file is None:
        raise HTTPException(
            status_code=422,
            detail="source_type 'code' requires a file upload "
            "(single source file or a .zip project archive).",
        )

    if file is not None:
        if source_type == SourceType.WEB:
            raise HTTPException(
                status_code=422,
                detail="source_type 'web' does not accept file uploads,"
                " provide source_url instead.",
            )
        # KD14 Stage 1 — full validation (extension whitelist + libmagic
        # MIME + size cap + charset/regex/unicode for text + archive
        # structure for archives) per Phase 1.2 §2.3 ratify. AUTHORED_POLICY
        # drives the whitelist; legacy source_type-segmented hand-rolled
        # ALLOWED_EXTENSIONS was removed (8-extension behavioral drift —
        # see POST-MERGE-NOTES "Ratified whitelist drift").
        upload_filename = file.filename or "upload"
        upload_ext = extension_of(upload_filename)
        _enforce_code_routing(source_type, upload_ext)
        # Pre-read size check — fast-fails clearly oversize files BEFORE
        # ``await file.read()`` loads bytes into memory (per pre-flight §6.2
        # large-file memory observation; 5 GB video cap is operational
        # concern, не security).
        max_size = get_max_size_for_extension(upload_ext, AUTHORED_POLICY)
        if file.size is not None and file.size > max_size:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "SECURITY_REJECTED",
                    "category": ErrorCategory.SIZE_LIMIT.value,
                    "details": (
                        f"file size {file.size} bytes exceeds authored "
                        f"limit {max_size} bytes for {upload_ext!r}"
                    ),
                },
            )
        upload_content = await file.read()
        await file.seek(0)
        if source_type == SourceType.CODE:
            # Light gate (task-code-materials R8, base-attach precedent
            # documents.py attach_project_base): extension routing + size
            # cap only. The fail-closed ``run_stage1`` is deliberately NOT
            # on this path — its strict archive branch would reject a real
            # project's non-allowlisted members (lockfiles, dotfiles); the
            # structural sandbox is ``extract_archive_safely(classify=...)``
            # inside the CodeProcessor worker, and content safety is the
            # async Stage-2 check over the raw assembled text (F6).
            pass
        else:
            try:
                languages = await _verification_languages(
                    session,
                    node_id=node_id,
                    tenant_id=tenant.tenant_id,
                    explicit=language,
                )
                # Off the event loop: seconds of CPU on a large file. The
                # thread still shares the GIL, so one long regex scan of a
                # very large text can hold the loop for part of a second.
                await asyncio.to_thread(
                    run_stage1,
                    filename=upload_filename,
                    content=upload_content,
                    context="authored",
                    languages=languages,
                )
                # On the loop: PyMuPDF must not run in two threads at once,
                # and the API's other PyMuPDF reads (a homework document's
                # text, for a quote) run on the loop thread.
                _enforce_presentation_slide_cap(source_type, upload_ext, upload_content)
            except SecurityRejectedError as exc:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "code": "SECURITY_REJECTED",
                        "category": exc.category.value,
                        "details": exc.detail,
                    },
                ) from exc

    await _require_node_for_tenant(session, tenant.tenant_id, node_id)

    actual_filename: str | None = filename
    actual_url: str

    raw_hash: str | None = None
    raw_size_bytes: int | None = None
    duration_sec: float | None = None
    uploaded_s3_key: str | None = None
    if file is not None:
        # KD-2.1-E — Strategy A: SHA-256 from the bytes already loaded
        # for Stage 1 (``run_stage1`` above). No streaming wrapper needed --
        # Stage 1 forces full-bytes-in-memory anyway, hash compute is
        # zero marginal cost on those same bytes. Closes DD-1.1-1
        # (AuthoredDocument.raw_hash never populated production-wide).
        # Pair-populate raw_size_bytes per INVESTIGATION.md §6.5 Strategy A
        # original design (sealed PHASE.md §"Коміт 8" silent on the size
        # half of the pair — D17 acknowledged deviation).
        raw_hash = hashlib.sha256(upload_content).hexdigest()
        raw_size_bytes = len(upload_content)
        if actual_filename is None:
            actual_filename = file.filename
        safe_name = sanitize_s3_key(actual_filename or "upload")
        key = f"{node_id}/{uuid.uuid4()}/{safe_name}"
        content_type = file.content_type or "application/octet-stream"
        actual_url, uploaded_bytes = await s3.upload_smart(
            stream=upload_file_chunks(file),
            key=key,
            content_type=content_type,
            file_size=file.size,
        )
        uploaded_s3_key = key
        logger.info("file_uploaded", key=key, size=uploaded_bytes)
    elif source_url is not None:
        actual_url = source_url

    try:
        if file is not None:
            # DD-3.3c-I-B: probe video duration at intake (ffprobe on the
            # already-in-memory upload bytes) for the admission gate.
            duration_sec = await _intake_video_duration_sec(
                source_type, content=upload_content, filename=upload_filename
            )
        elif source_url is not None:
            # DD-3.3c-I-B: resolve video duration via yt-dlp metadata (no
            # download) for the admission gate.
            duration_sec = await _intake_video_duration_sec(source_type, url=actual_url)

        document_repo = AuthoredDocumentRepository(session)
        document = await document_repo.create(
            node_id=node_id,
            source_type=source_type,
            source_url=actual_url,
            filename=actual_filename,
            material_role=material_role,
            task_type=task_type,
            language=language,
            raw_hash=raw_hash,
            raw_size_bytes=raw_size_bytes,
        )

        job = await _enqueue_document_flow(
            redis=arq,
            session=session,
            tenant_id=tenant.tenant_id,
            document=document,
            duration_sec=duration_sec,
        )
    except HTTPException:
        # DD-3.3c-L: All admission, validation, and probe rejections before
        # commit are HTTPExceptions (400, 422, 503). Clean up the newly uploaded
        # S3 object on pre-commit rejection. Errors after commit (e.g. Redis
        # enqueue failures) are NOT HTTPExceptions, preserving the S3 object
        # for the committed AuthoredDocument.
        if uploaded_s3_key is not None:
            await _cleanup_s3_best_effort(s3, uploaded_s3_key)
        raise
    # The flow helper owns the commit (QQ5 helper-owns-commit) — it has already
    # durably committed the document INSERT + Job before dispatch. A code doc
    # enters DOCUMENT_PREPARATION here (BE8); every other type is unchanged (I6).

    logger.info(
        "document_created",
        document_id=str(document.id),
        node_id=str(node_id),
        job_id=str(job.id),
        task_type=task_type,
    )
    # L3: the freshly-enqueued Job is 'queued'; bind it as the committed
    # ``pending_job`` value so ``processing_phase`` derives 'queued' at once
    # with no lazy load (Рат.3 / Рат.6).
    set_committed_value(document, "pending_job", job)
    response = AuthoredDocumentCreateResponse.model_validate(document)
    response.job_id = job.id
    response.processing_estimate = _processing_estimate()

    warning = check_platform(source_type, actual_url)
    if warning:
        response.warnings.append(warning)

    return response


PRESIGNED_URL_EXPIRY = 900  # 15 minutes


@router.post("/nodes/{node_id}/documents/upload-url")
async def get_upload_url(
    node_id: uuid.UUID,
    body: PresignedUrlRequest,
    tenant: PrepDep,
    session: SessionDep,
    s3: S3Dep,
) -> PresignedUrlResponse:
    """Generate a presigned URL for direct S3 upload.

    The client should PUT the file content to the returned URL,
    then call ``POST /nodes/{nid}/documents/confirm-upload`` with
    the returned key. ``source_type=test_object`` is 422
    ``TEST_OBJECT_SOURCE_RESERVED`` (task 07b).
    """
    if body.source_type == SourceType.TEST_OBJECT:
        raise _test_object_source_reserved()
    if body.source_type == SourceType.WEB:
        raise HTTPException(
            status_code=422,
            detail="source_type 'web' does not support file upload.",
        )

    # KD14 ext-only direct check pre-presigned-upload per Phase 1.2 §6.1 (a)
    # ratify: file content unavailable until S3 PUT completes, so full
    # Stage 1 (libmagic / size / charset / archive structure) cannot run
    # here. The full Stage 1 is invoked in ``create_document`` (multipart
    # path); ``confirm_upload`` Stage 1 wiring deferred to Phase 2.1 (see
    # POST-MERGE-NOTES "Known limitations"). Ext-allowlist fast-fails
    # clear-cut bad extensions before client uploads MB+ of rejected
    # content — UX parity with legacy hand-rolled ext check.
    upload_ext = extension_of(body.filename)
    if body.source_type == SourceType.DATA:
        try:
            check_data_file_name(body.filename)
        except SecurityRejectedError as exc:
            raise security_rejected(exc) from exc
    elif upload_ext not in AUTHORED_POLICY.allowed_extensions:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "SECURITY_REJECTED",
                "category": ErrorCategory.FORBIDDEN_TYPE.value,
                "details": (
                    f"extension {upload_ext!r} not allowed for authored uploads"
                ),
            },
        )
    # Code routing invariant — fast-fail BEFORE the client PUTs MB+ of
    # content that confirm_upload would reject anyway (UX parity with the
    # ext-allowlist check above).
    _enforce_code_routing(body.source_type, upload_ext)

    await _require_node_for_tenant(session, tenant.tenant_id, node_id)

    safe_name = sanitize_s3_key(body.filename)
    key = f"tenants/{tenant.tenant_id}/nodes/{node_id}/{uuid.uuid4()}/{safe_name}"

    upload_url = await s3.generate_presigned_url(
        key, body.content_type, expires_in=PRESIGNED_URL_EXPIRY
    )

    logger.info("presigned_url_generated", key=key, node_id=str(node_id))
    return PresignedUrlResponse(
        upload_url=upload_url,
        key=key,
        expires_in=PRESIGNED_URL_EXPIRY,
    )


@router.post("/nodes/{node_id}/documents/confirm-upload", status_code=201)
async def confirm_upload(
    node_id: uuid.UUID,
    body: ConfirmUploadRequest,
    tenant: PrepDep,
    session: SessionDep,
    s3: S3Dep,
    arq: ArqDep,
) -> AuthoredDocumentCreateResponse:
    """Confirm a presigned upload and create the AuthoredDocument.

    Verifies the file exists in S3, creates the database entry,
    and enqueues ingestion. A test is not confirmed here (task 07b): the
    upload is already stored, and a test's YAML is not — 422
    ``TEST_FILE_NOT_YAML``, and ``TEST_OBJECT_SOURCE_RESERVED`` for a request
    naming ``source_type=test_object``, both before storage is read. A data
    file is checked and answered as in ``create_document``: no job.
    """
    await _require_node_for_tenant(session, tenant.tenant_id, node_id)
    if body.source_type == SourceType.TEST_OBJECT:
        raise _test_object_source_reserved()
    if body.source_type == SourceType.DATA and body.task_type is not None:
        raise _data_is_not_a_task()
    if body.task_type == AssignmentType.TEST:
        raise _test_file_not_yaml()

    # Verify key belongs to this tenant and node
    expected_prefix = f"tenants/{tenant.tenant_id}/nodes/{node_id}/"
    if not body.key.startswith(expected_prefix):
        raise HTTPException(
            status_code=403,
            detail="S3 key does not match tenant/node.",
        )

    # Verify file exists in S3
    try:
        head_response = await s3.head_object(body.key)
    except Exception:
        raise HTTPException(  # noqa: B904
            status_code=404,
            detail=("File not found in S3. Upload may have failed or expired."),
        )

    try:
        actual_filename = body.filename or body.key.rsplit("/", 1)[-1]

        if body.source_type == SourceType.DATA:
            try:
                check_data_file_name(actual_filename)
                check_data_file_size(head_response["ContentLength"])
                data = await s3.get_object(body.key)
                await asyncio.to_thread(check_data_file_content, data)
            except SecurityRejectedError as exc:
                raise security_rejected(exc) from exc
            return await _save_data_file(
                session,
                node_id,
                url=s3.get_object_url(body.key),
                name=actual_filename,
                content=data,
                material_role=body.material_role,
            )

        # KD-2.1-D — full Stage 1 on the confirm_upload path. Mirrors the
        # multipart create_document Stage 1 block (``run_stage1`` in a worker
        # thread, then the slide cap). Size
        # pre-check via head_response.ContentLength fast-fails before the
        # bytes fetch; full Stage 1 (libmagic MIME + extension match +
        # archive structure + unicode + regex) gates AuthoredDocument
        # creation. Closes DD-1.2-4 — confirm_upload was Stage-1-less
        # since Phase 1.2 (KD14 explicit gap noted in §6.1(a) ratify).
        upload_ext = extension_of(actual_filename)
        _enforce_code_routing(body.source_type, upload_ext)
        max_size = get_max_size_for_extension(upload_ext, AUTHORED_POLICY)
        content_length = head_response["ContentLength"]
        if content_length > max_size:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "SECURITY_REJECTED",
                    "category": ErrorCategory.SIZE_LIMIT.value,
                    "details": (
                        f"file size {content_length} bytes exceeds authored "
                        f"limit {max_size} bytes for {upload_ext!r}"
                    ),
                },
            )

        body_bytes = await s3.get_object(body.key)
        if body.source_type == SourceType.CODE:
            # Light gate (task-code-materials R8): mirror of the multipart
            # create_document code branch — extension routing + size cap only;
            # ``run_stage1`` deliberately skipped (see create_document).
            pass
        else:
            try:
                languages = await _verification_languages(
                    session,
                    node_id=node_id,
                    tenant_id=tenant.tenant_id,
                    explicit=body.language,
                )
                # Off the event loop: seconds of CPU on a large file. The
                # thread still shares the GIL, so one long regex scan of a
                # very large text can hold the loop for part of a second.
                await asyncio.to_thread(
                    run_stage1,
                    filename=actual_filename,
                    content=body_bytes,
                    context="authored",
                    languages=languages,
                )
                # On the loop: PyMuPDF must not run in two threads at once,
                # and the API's other PyMuPDF reads (a homework document's
                # text, for a quote) run on the loop thread.
                _enforce_presentation_slide_cap(
                    body.source_type, upload_ext, body_bytes
                )
            except SecurityRejectedError as exc:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "code": "SECURITY_REJECTED",
                        "category": exc.category.value,
                        "details": exc.detail,
                    },
                ) from exc

        s3_url = s3.get_object_url(body.key)

        # DD-3.3c-I-B: probe video duration at intake (ffprobe on the fetched
        # S3 bytes) for the admission gate.
        duration_sec = await _intake_video_duration_sec(
            body.source_type, content=body_bytes, filename=actual_filename
        )

        document_repo = AuthoredDocumentRepository(session)
        document = await document_repo.create(
            node_id=node_id,
            source_type=body.source_type,
            source_url=s3_url,
            filename=actual_filename,
            material_role=body.material_role,
            task_type=body.task_type,
            language=body.language,
            raw_hash=hashlib.sha256(body_bytes).hexdigest(),
            raw_size_bytes=len(body_bytes),
        )

        job = await _enqueue_document_flow(
            redis=arq,
            session=session,
            tenant_id=tenant.tenant_id,
            document=document,
            duration_sec=duration_sec,
        )
    except HTTPException as exc:
        # DD-3.3c-L: On confirm_upload (direct client upload), clean up S3 object
        # only on permanent pre-commit rejections (400 Stage 1, 422 duration probe).
        # Temporary 503 rejections (INTAKE_OVERLOADED, INTAKE_PROBE_UNAVAILABLE)
        # preserve the file so client can retry confirm_upload with the same key.
        # Errors after commit are not HTTPExceptions and preserve the file.
        if _should_cleanup_confirm_reject(exc):
            await _cleanup_s3_best_effort(s3, body.key)
        raise
    # The flow helper owns the commit (QQ5 helper-owns-commit); a code doc enters
    # DOCUMENT_PREPARATION here (BE8), every other type is unchanged (I6).

    logger.info(
        "presigned_upload_confirmed",
        document_id=str(document.id),
        node_id=str(node_id),
        key=body.key,
        job_id=str(job.id),
    )
    # L3: bind the freshly-enqueued 'queued' Job so ``processing_phase``
    # derives 'queued' with no lazy load (Рат.3 / Рат.6).
    set_committed_value(document, "pending_job", job)
    response = AuthoredDocumentCreateResponse.model_validate(document)
    response.job_id = job.id
    response.processing_estimate = _processing_estimate()
    return response


async def _document_responses(
    session: AsyncSession, documents: Sequence[AuthoredDocument]
) -> list[AuthoredDocumentResponse]:
    """The author's view of documents, with their active summaries' words.

    One query for the whole list. ``pending_job`` must be loaded on each
    document, as for any read of ``processing_phase``.
    """
    names = await DocumentSummaryRepository(session).active_names(
        [document.id for document in documents]
    )
    responses = []
    for document in documents:
        response = AuthoredDocumentResponse.model_validate(document)
        found = names.get(document.id, NO_SUMMARY_NAMES)
        response.summary_title = found.title
        response.summary_description = found.description
        responses.append(response)
    return responses


@router.get("/nodes/{node_id}/documents")
async def list_documents(
    node_id: uuid.UUID,
    tenant: SharedDep,
    session: SessionDep,
) -> list[AuthoredDocumentResponse]:
    """List the authored documents attached to a tree node.

    Returns documents ordered by their position (``order`` field); a deleted
    document is not listed.
    """
    await _require_node_for_tenant(session, tenant.tenant_id, node_id)

    repo = AuthoredDocumentRepository(session)
    documents = await repo.get_for_node(node_id)
    return await _document_responses(session, documents)


@router.post("/documents/{document_id}/base", status_code=202)
async def attach_project_base(
    document_id: uuid.UUID,
    tenant: PrepDep,
    session: SessionDep,
    s3: S3Dep,
    arq: ArqDep,
    file: Annotated[
        UploadFile,
        File(description="Base project archive (.zip / .tar.gz / .tgz / .gz)."),
    ],
) -> ProjectBaseAttachResponse:
    """Attach a base archive to a project task (KD18 P2).

    The document must be ``task_type='project'`` (else 422). The archive is
    stored raw to S3 and a new append-only ``ProjectBase`` version is created
    (``pending``) + a deterministic normalization job enqueued — 202, the
    normalization runs asynchronously.

    Security context (Decision 1, 1A): the mandatory structural sandbox is
    ``extract_archive_safely`` (classify) inside ``normalize_archive``, run by
    the ARQ job — the fail-closed ``run_stage1`` archive branch is deliberately
    NOT on this path (it would reject a real project's non-allowlisted files).
    The HTTP gate here is light: an archive-kind extension + a streamed size cap.
    """
    document_repo = AuthoredDocumentRepository(session)
    node_repo = CourseNodeRepository(session)
    document = await _require_document_for_tenant(
        document_repo, node_repo, document_id, tenant.tenant_id
    )
    if document.task_type != AssignmentType.PROJECT.value:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "NOT_A_PROJECT_TASK",
                "details": (
                    "base archives attach only to task_type='project' documents"
                ),
            },
        )

    archive_kind = archive_kind_for_filename(file.filename or "")
    if archive_kind is None:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "NOT_AN_ARCHIVE",
                "details": "base must be a .zip / .tar.gz / .tgz / .gz archive",
            },
        )

    raw = await _read_upload_capped(file, _BASE_ARCHIVE_MAX_UPLOAD_BYTES)

    # UUID-scoped key (matches the existing presigned convention; the version
    # lives in the DB, not the key — avoids a version-in-key S3-overwrite race).
    # The extension is canonicalized to the resolved kind so the worker
    # re-derives the SAME archive_kind via archive_kind_for_filename.
    ext = "tar.gz" if archive_kind == "tar.gz" else "zip"
    archive_key = (
        f"tenants/{tenant.tenant_id}/nodes/{document.course_node_id}/"
        f"bases/{document_id}/{uuid.uuid4()}/original.{ext}"
    )
    await s3.upload_file(archive_key, raw, "application/octet-stream")

    try:
        base = await enqueue_base_normalize(
            redis=arq,
            session=session,
            tenant_id=tenant.tenant_id,
            authored_document_id=document_id,
            archive_key=archive_key,
        )
    except IntegrityError as exc:
        # A concurrent re-upload won the UNIQUE(doc, version) race. Clean up the
        # newly-uploaded archive_key best-effort (DD-6-U).
        await session.rollback()
        await _cleanup_s3_best_effort(s3, archive_key)
        raise HTTPException(
            status_code=409,
            detail={
                "code": "BASE_VERSION_CONFLICT",
                "details": "a concurrent base upload won the version race; retry",
            },
        ) from exc

    logger.info(
        "base_attached",
        document_id=str(document_id),
        base_version_id=str(base.id),
        version=base.version,
    )
    return ProjectBaseAttachResponse(
        base_version_id=base.id,
        version=base.version,
        state=base.state,
    )


@router.get("/documents/{document_id}/base")
async def get_project_base_state(
    document_id: uuid.UUID,
    tenant: PrepDep,
    session: SessionDep,
) -> ProjectBaseStateResponse:
    """The latest base version's state for author monitoring (KD18 P6).

    Returns the LATEST version REGARDLESS of state (``get_latest`` — NOT
    ``get_latest_ready``) so a freshly re-uploaded ``pending`` / ``failed`` v2
    is not masked by an older READY v1: the author is monitoring THIS upload's
    normalization, the opposite goal of the mode-1 student descriptor
    (``GET /homework/tasks/{id}/base``, which needs a usable READY base). This
    is the only author-facing surface carrying ``failure_reason`` — the manifest
    route is READY-only, so ``pending`` / ``failed`` states render from here.
    404 if the document has no base at all.
    """
    document_repo = AuthoredDocumentRepository(session)
    node_repo = CourseNodeRepository(session)
    document = await _require_document_for_tenant(
        document_repo, node_repo, document_id, tenant.tenant_id
    )
    base = await ProjectBaseRepository(session).get_latest(document.id)
    if base is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "NO_BASE_ATTACHED",
                "details": "no base archive is attached to this task",
            },
        )
    return ProjectBaseStateResponse.model_validate(base)


@router.get("/documents/{document_id}/base/manifest")
async def get_project_base_manifest(
    document_id: uuid.UUID,
    tenant: PrepDep,
    session: SessionDep,
) -> ProjectBaseManifestResponse:
    """The latest READY base version's manifest (KD18 P2, author-only).

    Returns the algorithmic manifest exactly as the base-normalize worker stored
    it (``schema`` / ``aggregate_hash`` / ``included`` / ``excluded`` /
    ``total_files`` / ``total_bytes``). ``PrepDep`` (author) — NOT the mode-1
    API-key ``GET /base``, because the manifest is the full file listing. 404 if
    the document has no READY base (a pending / failed version carries no
    manifest).

    DD-6-V: typed as the P1 ``Manifest`` dataclass (reconstructed from JSONB via
    the reviver) instead of an opaque ``dict[str, Any]`` — a single source of
    truth for the FE consumer (P6). The wire-shape is unchanged: FastAPI
    serializes the frozen dataclass byte-identically to the stored JSONB.
    """
    document_repo = AuthoredDocumentRepository(session)
    node_repo = CourseNodeRepository(session)
    document = await _require_document_for_tenant(
        document_repo, node_repo, document_id, tenant.tenant_id
    )
    base = await ProjectBaseRepository(session).get_latest_ready(document.id)
    if base is None or base.manifest is None:
        raise HTTPException(
            status_code=404, detail="No ready base manifest for this document."
        )
    return manifest_from_jsonb(base.manifest)


def _structure_rows(
    structure: dict[str, Any], cls: str
) -> list[DocumentStructureEntry]:
    """Project one class of ``DocumentSummary.structure`` rows for the author.

    Defensive the same way the portal's ``curated_not_opened`` is, and for
    the same reason: this is free-form JSONB with older writers behind it,
    and a malformed row must cost the author that one line, never the whole
    listing.
    """
    rows: list[DocumentStructureEntry] = []
    for raw in structure.get("entries", []):
        if not isinstance(raw, dict) or raw.get("cls") != cls:
            continue
        path, size, reason = raw.get("path"), raw.get("size"), raw.get("reason")
        if not (
            isinstance(path, str) and isinstance(size, int) and isinstance(reason, str)
        ):
            continue
        token, detail = split_structure_reason(reason)
        entries = raw.get("entries")
        rows.append(
            DocumentStructureEntry(
                path=path,
                size=size,
                reason=token,
                detail=detail,
                entries=entries if isinstance(entries, int) else None,
            )
        )
    return rows


@router.get("/documents/{document_id}/structure")
async def get_document_structure(
    document_id: uuid.UUID,
    tenant: PrepDep,
    session: SessionDep,
) -> DocumentStructureResponse:
    """What a code material's processing left out, and why (author-only).

    Closes the post-hoc half of R5 visibility: the upload dialog warns before
    processing, but processing finishes hours later, and until now nothing
    told the author afterwards which of their files never reached the model.

    ``PrepDep`` rather than the shared author/check dependency, matching
    ``GET /base/manifest`` above for the same reason it gave: a full file
    listing of the author's material is not the checking key's business.

    A separate route rather than a field on the document: ``structure`` lives
    on ``DocumentSummary``, and the two listing paths above are hot and would
    carry a column that is NULL for every non-code document.

    404 — the same generic one an unknown document gets — when there is no
    structure to show: a non-code material (the column is NULL for all of
    them), or a code material still being processed. An empty 200 would say
    "read in full", which is a different and wrong answer. A code material
    that really was read in full answers 200 with two empty lists.
    """
    document_repo = AuthoredDocumentRepository(session)
    node_repo = CourseNodeRepository(session)
    document = await _require_document_for_tenant(
        document_repo, node_repo, document_id, tenant.tenant_id
    )
    summary = await DocumentSummaryRepository(session).get_by_authored_document_id(
        document.id
    )
    if summary is None or summary.structure is None:
        raise HTTPException(status_code=404, detail=_DOCUMENT_NOT_FOUND)
    return DocumentStructureResponse(
        excluded=_structure_rows(summary.structure, "excluded"),
        description_only=_structure_rows(summary.structure, "description_only"),
    )


@router.get("/documents/{document_id}")
async def get_document(
    document_id: uuid.UUID,
    tenant: SharedDep,
    session: SessionDep,
) -> AuthoredDocumentResponse:
    """Get a single authored document by ID.

    Verified through the node → tenant chain.
    """
    document_repo = AuthoredDocumentRepository(session)
    node_repo = CourseNodeRepository(session)
    document = await _require_document_for_tenant(
        document_repo, node_repo, document_id, tenant.tenant_id
    )
    # L3: load the in-flight Job so ``processing_phase`` derives without a
    # lazy load (Рат.6). Single-doc read path → one extra select, not N+1.
    await session.refresh(document, ["pending_job"])
    # A-BE-2 (№21): ``course_root_id`` projects from the stored, already-loaded
    # AuthoredDocument column (denormalised at creation by
    # ``_resolve_course_root_id``) via ``from_attributes`` — no read-time
    # resolution, no migration. Root-level docs read it == course_node_id.
    [response] = await _document_responses(session, [document])
    return response


def _screened_title(title: str) -> str:
    """The name as the text screen returns it, in NFC, or its refusal.

    The screen a test's own routes read its name through, for every material:
    a student reads the name in the course tree whatever it names, and a test's
    YAML file carries it back to that very screen.
    """
    try:
        return screen_text(title, name="title", mode="strict", context="authored").text
    except SecurityRejectedError as exc:
        raise security_rejected(exc) from exc


@router.patch("/documents/{document_id}")
async def update_document(
    document_id: uuid.UUID,
    body: AuthoredDocumentUpdateRequest,
    tenant: PrepDep,
    session: SessionDep,
) -> AuthoredDocumentResponse:
    """Update document metadata (title, purpose, material_role and/or task_type).

    Only fields explicitly sent in the request body are updated; a deleted
    material takes none, 404. Pass ``task_type: null`` to clear the task flag;
    omit the field to keep the current value. A ``title`` is the author's own
    name for the material, which no reprocessing changes; ``title: null`` drops
    it, and the material is called by its active summary again. The name passes
    the strict text screen, 400 ``SECURITY_REJECTED`` if it refuses it, and is
    stored as the screen returns it. A ``purpose`` is what the material is for,
    the author's word again: any material takes any code, a test written in the
    system too, and ``purpose: null`` takes it off.

    A test written in the system keeps its kind, its role and a name, and a
    refused request changes nothing: a ``task_type`` other than ``test`` is 422
    ``TEST_OBJECT_TYPE_FIXED``, a ``material_role`` other than
    ``educational`` is 422 ``TEST_OBJECT_ROLE_FIXED`` (task 07c), a ``title``
    of ``null`` is 422 ``TEST_FIELD_INVALID``, as a test's file without a name
    is: it has no summary to be called by. No other material becomes a test by
    ``task_type: test`` — 422 ``TEST_IS_AN_OBJECT``. A data file takes no
    ``task_type`` but ``null``: 422 ``DATA_IS_NOT_A_TASK``.
    """
    document_repo = AuthoredDocumentRepository(session)
    node_repo = CourseNodeRepository(session)
    document = await _require_document_for_tenant(
        document_repo, node_repo, document_id, tenant.tenant_id
    )
    # A deleted material takes no edit, least of all a name: the database refuses
    # the UPDATE of its row, which would otherwise surface as a server error.
    if document.deleted_at is not None:
        raise HTTPException(status_code=404, detail=_DOCUMENT_NOT_FOUND)

    fields_set = body.model_fields_set
    if not fields_set:
        raise HTTPException(
            status_code=422,
            detail="At least one field must be provided.",
        )

    if "material_role" in fields_set and body.material_role is not None:
        # A written test is always taught: a student does not see a
        # methodological material, so the test would quietly leave the
        # students' course (task 07c, decision 19).
        if (
            document.source_type == SourceType.TEST_OBJECT.value
            and body.material_role != MaterialRole.EDUCATIONAL
        ):
            raise _kind_refusal(
                "TEST_OBJECT_ROLE_FIXED",
                "a test written in the system is always educational; hide it instead",
            )
        document = await document_repo.update_material_role(
            document, material_role=body.material_role
        )

    if "task_type" in fields_set:
        # A written test stays a test, and nothing else becomes one by a flag:
        # a test is written in the system (task 07b, PRE-FLIGHT 7.3).
        if document.source_type == SourceType.TEST_OBJECT.value:
            if body.task_type != AssignmentType.TEST:
                raise _kind_refusal(
                    "TEST_OBJECT_TYPE_FIXED",
                    "a test written in the system stays a test; hide it instead",
                )
        elif document.source_type == SourceType.DATA.value:
            if body.task_type is not None:
                raise _data_is_not_a_task()
        elif (
            body.task_type == AssignmentType.TEST
            and document.task_type != AssignmentType.TEST.value
        ):
            raise _kind_refusal(
                "TEST_IS_AN_OBJECT",
                "a test is written in the system — by its route or a YAML file "
                "— not made one by a flag on another material",
            )
        document = await document_repo.update_task_type(
            document, task_type=body.task_type
        )

    if "title" in fields_set:
        if body.title is None and document.source_type == SourceType.TEST_OBJECT.value:
            raise draft_refused(
                DraftRefusedError(
                    DraftRefusalCode.TEST_FIELD_INVALID,
                    "title is empty; a test written in the system has no summary "
                    "to be named by",
                    RefusalPlace(),
                )
            )
        title = None if body.title is None else _screened_title(body.title)
        document = await document_repo.update_title(document, title=title)

    if "purpose" in fields_set:
        document = await document_repo.update_purpose(document, purpose=body.purpose)

    await session.commit()

    logger.info(
        "document_updated",
        document_id=str(document_id),
        material_role=body.material_role,
        task_type=body.task_type,
        fields=list(fields_set),
    )
    # L3: load the in-flight Job so ``processing_phase`` derives without a
    # lazy load (Рат.6). Single-doc read path → one extra select, not N+1.
    await session.refresh(document, ["pending_job"])
    [response] = await _document_responses(session, [document])
    return response


@router.post(
    "/documents/{document_id}/reorder",
    responses={409: {"description": "MATERIALS_BUSY: send it again shortly."}},
)
async def reorder_document(
    document_id: uuid.UUID,
    body: DocumentReorderRequest,
    tenant: PrepDep,
    session: SessionDep,
) -> AuthoredDocumentResponse:
    """Move a document to another place among the documents of its node.

    The place is counted from zero over every document of the node that is not
    deleted — methodological, failed, in processing and unpublished ones too;
    a place past the end is the last one. Afterwards they are numbered 0, 1, 2,
    … without gaps. Nothing else changes: no document is processed again and
    the node's materials do not become changed.

    409 ``MATERIALS_BUSY``: a document of the node is being written right now
    (the end of its processing); nothing was changed.
    """
    document_repo = AuthoredDocumentRepository(session)
    node_repo = CourseNodeRepository(session)
    document = await _require_document_for_tenant(
        document_repo, node_repo, document_id, tenant.tenant_id
    )
    try:
        moved = await document_repo.reorder(document, new_order=body.order)
    except MaterialsBusyError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=409,
            detail={
                "code": "MATERIALS_BUSY",
                "details": (
                    "a material of this section is being saved after its "
                    "processing; the order was not changed, so send the request "
                    "again in a moment"
                ),
            },
        ) from exc
    if moved is None:
        raise HTTPException(status_code=404, detail=_DOCUMENT_NOT_FOUND)
    await session.commit()

    logger.info(
        "document_reordered",
        document_id=str(document_id),
        course_node_id=str(moved.course_node_id),
        order=moved.order,
    )
    await session.refresh(moved, ["pending_job"])
    [response] = await _document_responses(session, [moved])
    return response


@router.delete("/documents/{document_id}", status_code=204)
async def delete_document(
    document_id: uuid.UUID,
    tenant: PrepDep,
    session: SessionDep,
    s3: S3Dep,
    arq: ArqDep,
) -> None:
    """KD3 soft-delete the document and any descendants (vision §3 KD3).

    Cascade flow per Phase 1 KD3 adoption — mirrors commit (k)
    ``delete_node`` shape with the cascade rooted at AuthoredDocument
    instead of CourseNode:

    1. Verify the document exists and belongs to the caller's tenant
       (404 otherwise — same shape as the rest of the route).
    2. Extract the S3 key from ``document.source_url`` BEFORE cascade
       fires. Order matters: the cascade engine dispatches
       ``scrub_authored_document`` which sets ``source_url = ''`` —
       collecting the key after cascade would miss it.
    3. Issue ``CascadeDeleteService.soft_delete_with_cascade`` rooted
       at the document. The engine drives the four-phase hook chain
       (cancel → invalidate → scrub → write deleted_at → flush) plus
       per-victim scrub dispatch:

       * ``on_cancel_jobs`` — direct binding to
         :class:`JobCancellationService.cancel_jobs_for_entities`
         (L1b). The cascade victim list carries the document's own id,
         which IS the job subject, and JCS now keys on
         ``Job.subject_id IN victim_ids`` — so the document's ingestion
         job is cancelled precisely, with no over-cancel of sibling
         jobs and no course_node_id augmentation. KD13 cancel semantics:
         ``status='cancelled'`` + ``completed_at = now()``;
         ``deleted_at`` REMAINS NULL — Job is subject-cancelled, not
         cascade soft-deleted (per PHASE.md §1.2 audit: Job ∉ any
         ``__cascades_soft_delete_to__`` chain).
       * ``on_invalidate_hashes`` — Gap 3 hook bridging
         :class:`ContentHashService.invalidate_subtree` so parent-
         CourseNode ``content_hash`` recompute treats the document as
         already gone. Closes a tangential gap in commit (l) where
         this hook was omitted entirely (cf. ``nodes.py`` +
         ``storage.py`` mirror sites — hotfix-5 ratified per rule #13
         atomicity).
       * Class-level ``__scrub_callable__`` (AuthoredDocument →
         ``scrub_authored_document`` emitting KD3 marker per
         hotfix-4) clears ``filename`` + ``title`` + ``source_url``.
         DocumentSummary + DocumentSegment descendants are no-op in
         Phase 1 — Amendment 16 defers their scrub callables to
         Phase 2.x and pipeline does not write to these tables yet,
         so cascade traversal through them yields zero victims.
    4. Hand off to ``enqueue_s3_cleanup`` — helper persists a
       ``s3_cleanup`` Job row, commits cascade + Job atomically
       (QQ5 boundary), then dispatches the ARQ task post-commit and
       records the resolved ``arq_job_id``. Empty key list (external
       URL or already-scrubbed source_url) short-circuits — no Job
       row, no ARQ enqueue.
    """
    document_repo = AuthoredDocumentRepository(session)
    node_repo = CourseNodeRepository(session)
    document = await _require_document_for_tenant(
        document_repo, node_repo, document_id, tenant.tenant_id
    )

    # (2) Capture all S3 keys (source_url, slide_keys, and project_bases
    # archive_key/snapshot_key) before cascade scrub blanks ``source_url``
    # and removes ``project_bases`` rows (DD-6-U).
    course_node_id = document.course_node_id
    file_keys = await collect_documents_s3_keys(
        [document],
        session=session,
        s3=s3,
    )

    # (3) Cascade soft-delete. Class-level ``__scrub_callable__``
    # dispatch (models-fix-3) clears KD3 fields on the AuthoredDocument
    # in the same flush as the ``deleted_at`` write. Phase 1 cascade
    # map for AuthoredDocument resolves to [DocumentSummary,
    # DocumentSegment] — both empty in Phase 1 per Amendment 16.
    # Hook chain per cascade engine ordering invariant: cancel →
    # invalidate → scrub → write deleted_at → flush. L1b: cancel binds
    # ``cancel_jobs_for_entities`` directly — the cascade victim set already
    # carries the document's own id, which IS the job subject, so no
    # course_node_id augmentation is needed (nor wanted: injecting it caused
    # the F3 over-cancel that hit every sibling job of the node).
    cascade_service = CascadeDeleteService(session)
    cascade_map = build_cascade_map(AuthoredDocument)
    content_hash_service = ContentHashService(session)
    job_cancellation_service = JobCancellationService(session)

    async def invalidate_hook(
        ids: list[uuid.UUID], exclude_ids: set[uuid.UUID]
    ) -> None:
        await content_hash_service.invalidate_subtree(ids, exclude_ids=exclude_ids)

    await cascade_service.soft_delete_with_cascade(
        document,
        cascade_map,
        on_cancel_jobs=job_cancellation_service.cancel_jobs_for_entities,
        on_invalidate_hashes=invalidate_hook,
    )

    # The UTF-8 copy only now: the write above has waited for a run that was
    # recording one (``text_copy_keys``).
    file_keys += await document_repo.text_copy_keys([document.id])

    # (4) Persist the s3_cleanup Job + dispatch ARQ task. Helper owns
    # the QQ5 commit boundary; we pass ``course_node_id`` so tenant
    # scope on the Job row is recoverable via the
    # ``Job.course_node_id → CourseNode.tenant_id`` join even after
    # the cascade scrub clears the document's content fields.
    s3_files_cleaned = len(file_keys)
    if file_keys:
        await enqueue_s3_cleanup(
            session=session,
            arq=arq,
            file_keys=file_keys,
            tenant_id=tenant.tenant_id,
            course_node_id=course_node_id,
        )
    else:
        # No S3 key (external URL or already scrubbed) — still need to
        # commit the cascade soft-delete since the helper would have
        # done it for us otherwise.
        await session.commit()

    logger.info(
        "document_deleted",
        document_id=str(document_id),
        course_node_id=str(course_node_id),
        s3_files_cleaned=s3_files_cleaned,
    )


@router.post("/documents/{document_id}/retry")
async def retry_document(
    document_id: uuid.UUID,
    tenant: PrepDep,
    session: SessionDep,
    arq: ArqDep,
    force: bool = False,
) -> AuthoredDocumentCreateResponse:
    """Retry ingestion for a document.

    By default only documents in ``error`` state can be retried.
    Pass ``?force=true`` to re-ingest from any state (e.g. to
    reprocess a ``ready`` document after pipeline improvements).
    Returns 409 if the document is not retryable without ``force``.
    Returns 410 Gone (vision §6 QQ6) if the document is soft-deleted —
    retry on a soft-deleted target is permanently unavailable, never
    transient.
    """
    document_repo = AuthoredDocumentRepository(session)
    node_repo = CourseNodeRepository(session)
    document = await _require_document_for_tenant(
        document_repo, node_repo, document_id, tenant.tenant_id
    )

    # QQ6: HTTP 410 Gone on retry of soft-deleted target. Fires BEFORE
    # the state check so a soft-deleted ``error``-state row also yields
    # 410, not 200 (the row's been logically removed; re-ingestion is
    # not a recovery path).
    if document.deleted_at is not None:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="Document has been deleted; retry is no longer available.",
        )
    if document.source_type == SourceType.TEST_OBJECT.value:
        raise _kind_refusal(
            "TEST_OBJECT_NOT_PROCESSED",
            "a test written in the system is never processed: there is nothing "
            "to retry",
        )
    if document.source_type == SourceType.DATA.value:
        raise _data_not_processed()

    if not force and document.state != "error":
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot retry: document is in '{document.state}' state, "
                f"expected 'error'. Use ?force=true to re-ingest."
            ),
        )

    # Clear error and re-enqueue
    document.error_message = None
    await session.flush()

    # L1b R1 ("do instead of what's there"): supersede any in-flight job of
    # THIS subject (the document) before queuing the new one — otherwise the
    # new Job collides on uq_jobs_subject_in_flight. Cancellation keys on
    # subject_id, so only this document's live job is terminated, never a
    # sibling's. A no-op on the common error-retry (the prior job already
    # failed) and on ``force`` over a ``ready`` doc with no live job.
    jcs = JobCancellationService(session)
    await jcs.cancel_jobs_for_entities([document.id])

    # DD-3.3c-I-B: reuse the duration the original create/confirm probed,
    # rather than re-running the (network-heavy for URL) intake probe. None
    # for legacy documents with no prior probed job — a mild under-count.
    job_repo = JobRepository(session)
    duration_sec = await job_repo.get_latest_ingest_duration_for_material(document.id)

    try:
        job = await _enqueue_document_flow(
            redis=arq,
            session=session,
            tenant_id=tenant.tenant_id,
            document=document,
            duration_sec=duration_sec,
        )
    except IntegrityError as exc:
        # A concurrent retry won the subject slot between the cancel above and
        # this insert — the index is the final judge (invariant 4). Surface a
        # human 409, never a 500 from the index (invariant 5).
        await session.rollback()
        raise HTTPException(
            status_code=409,
            detail={
                "code": "SUBJECT_ALREADY_PROCESSING",
                "details": (
                    "a concurrent retry is already re-processing this "
                    "document; try again shortly."
                ),
            },
        ) from exc
    # enqueue_ingestion flipped the document to PENDING and owns the commit
    # (QQ5 helper-owns-commit) — the error_message reset + Job are already
    # durable before the ARQ dispatch.

    logger.info(
        "document_retry",
        document_id=str(document_id),
        job_id=str(job.id),
    )
    # L3: bind the freshly-enqueued 'queued' Job so ``processing_phase``
    # derives 'queued' with no lazy load (Рат.3 / Рат.6).
    set_committed_value(document, "pending_job", job)
    response = AuthoredDocumentCreateResponse.model_validate(document)
    response.job_id = job.id
    response.processing_estimate = _processing_estimate()
    return response


@router.post("/documents/{document_id}/file-roles")
async def confirm_file_roles(
    document_id: uuid.UUID,
    body: FileRolesDecisionRequest,
    tenant: PrepDep,
    session: SessionDep,
    arq: ArqDep,
) -> AuthoredDocumentCreateResponse:
    """Confirm the author's file-role decision, then enqueue processing (№21).

    Flow point 4: validate against the current proposal → persist the decision
    (proposal byte-untouched, invariant I1) → enqueue DOCUMENT_PROCESSING. The
    enqueue mirrors :func:`retry_document` — supersede any in-flight job of this
    subject (a no-op in the normal ``awaiting_author`` state), then enqueue; a
    concurrent collision surfaces as 409, never a 500 from the idempotency index.

    Validation:

    * ``tree_digest`` must equal the current ``proposal.tree_digest`` — else 409
      ``file_roles_stale`` (the tree changed, or there is no proposal; the client
      re-reads the document and re-renders the screen).
    * ``files`` keys must EXACTLY cover ``proposal.files`` — a missing or extra
      path is a 422 (the UI expands folder gestures to per-file states, so a full
      cover is expected; decision 3 / decision 4).
    * role tokens are validated by the request schema (``Literal`` — a 422 on an
      unknown token; ``auxiliary`` is legal, decision 2).
    """
    from datetime import UTC, datetime

    document_repo = AuthoredDocumentRepository(session)
    node_repo = CourseNodeRepository(session)
    document = await _require_document_for_tenant(
        document_repo, node_repo, document_id, tenant.tenant_id
    )
    if document.deleted_at is not None:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="Document has been deleted; confirmation is no longer available.",
        )
    if document.source_type == SourceType.TEST_OBJECT.value:
        raise _kind_refusal(
            "TEST_OBJECT_NOT_PROCESSED",
            "a test written in the system is never processed: it has no file "
            "roles to confirm",
        )
    if document.source_type == SourceType.DATA.value:
        raise _data_not_processed()

    proposal = (document.file_roles or {}).get("proposal") or {}
    # (1) digest gate — an absent proposal has a null digest, so a stale or
    # missing proposal both land here (stable token the client keys on).
    if body.tree_digest != proposal.get("tree_digest"):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "file_roles_stale",
                "details": (
                    "the file-role proposal changed or is absent; re-read the "
                    "document and confirm against the current proposal."
                ),
            },
        )
    # (2) full-cover gate — the decision must role EVERY proposal file and no
    # others (decision 3 / decision 4).
    if set(body.files) != set(proposal.get("files", {})):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "file_roles_incomplete",
                "details": (
                    "the decision must assign a role to every proposal file and "
                    "no others (missing or extra paths are not allowed)."
                ),
            },
        )

    # Persist the decision — proposal byte-untouched (invariant I1). decided_at
    # is injected here (mirror of the prep job's computed_at).
    decision: dict[str, object] = {
        "files": dict(body.files),
        "tree_digest": body.tree_digest,
        "decided_at": datetime.now(UTC).isoformat(),
    }
    await document_repo.store_file_roles_decision(document_id, decision=decision)

    # Enqueue processing — mirror retry_document: supersede any in-flight job of
    # this subject, then enqueue; a collision on the index → 409, not a 500.
    jcs = JobCancellationService(session)
    await jcs.cancel_jobs_for_entities([document.id])
    job_repo = JobRepository(session)
    duration_sec = await job_repo.get_latest_ingest_duration_for_material(document.id)
    try:
        job = await enqueue_ingestion(
            redis=arq,
            session=session,
            tenant_id=tenant.tenant_id,
            node_id=document.course_node_id,
            material_id=document.id,
            source_type=document.source_type,
            source_url=document.source_url,
            duration_sec=duration_sec,
        )
    except IntegrityError as exc:
        # A concurrent job won the subject slot between the cancel above and
        # this insert — surface a human 409, never a 500 from the index.
        await session.rollback()
        raise HTTPException(
            status_code=409,
            detail={
                "code": "SUBJECT_ALREADY_PROCESSING",
                "details": (
                    "a concurrent job is already processing this document; "
                    "try again shortly."
                ),
            },
        ) from exc

    logger.info(
        "document_file_roles_confirmed",
        document_id=str(document_id),
        job_id=str(job.id),
    )
    # L3: bind the freshly-enqueued 'queued' Job so ``processing_phase``
    # derives 'queued' with no lazy load (Рат.3 / Рат.6).
    set_committed_value(document, "pending_job", job)
    response = AuthoredDocumentCreateResponse.model_validate(document)
    response.job_id = job.id
    response.processing_estimate = _processing_estimate()
    return response
