"""Homework submission API endpoint.

Accepts homework files from external systems, uploads to S3,
creates Student and HomeworkSubmission records, and enqueues
processing into the separate ``homework`` ARQ queue.

Routes
------
- ``POST /homework/submit`` — Submit homework for review (202 Accepted)
- ``GET /homework/tasks/{id}/test`` — A test's questions, never its key (task 07)
- ``POST /homework/submit-test`` — Answer a test with its answers (202, task 07)
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Annotated

import structlog
from arq.connections import ArqRedis
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from course_supporter.api.deps import get_arq_redis, get_s3_client, get_session
from course_supporter.api.routes._test_shared import (
    require_published,
    structure_response,
)
from course_supporter.api.schemas import (
    HomeworkSubmitResponse,
    HomeworkTestSubmitRequest,
    OptionalLanguageForm,
    ProjectBaseDescriptorResponse,
    TenantWebhookResponse,
    TestStructureResponse,
)
from course_supporter.api.url_validation import validate_webhook_url
from course_supporter.auth.context import TenantContext
from course_supporter.auth.registry import AuthScope
from course_supporter.auth.scopes import require_scope
from course_supporter.homework.criteria_door import refuse_without_criteria
from course_supporter.homework.submission_core import (
    MAX_HOMEWORK_SIZE,
    PROJECT_SUBMISSION_MAX_UPLOAD_BYTES,
    create_and_dispatch_submission,
    create_and_dispatch_test_submission,
    project_preflight,
    validate_homework_file,
)
from course_supporter.homework.test_doors import (
    answer_sheet,
    refuse_a_file_for_a_test,
    refuse_a_file_for_a_written_test,
)
from course_supporter.models.source import AssignmentType
from course_supporter.storage.authored_document_repository import (
    AuthoredDocumentRepository,
)
from course_supporter.storage.course_node_repository import CourseNodeRepository
from course_supporter.storage.document_summary_repository import (
    DocumentSummaryRepository,
)
from course_supporter.storage.project_base_repository import ProjectBaseRepository
from course_supporter.storage.s3 import S3Client
from course_supporter.storage.student_repository import StudentRepository

if TYPE_CHECKING:
    from course_supporter.storage.orm import AuthoredDocument, Student

logger = structlog.get_logger()

router = APIRouter(tags=["homework"])

SessionDep = Annotated[AsyncSession, Depends(get_session)]
S3Dep = Annotated[S3Client, Depends(get_s3_client)]
CheckDep = Annotated[TenantContext, Depends(require_scope(AuthScope.CHECK))]
PrepDep = Annotated[TenantContext, Depends(require_scope(AuthScope.PREP))]
ArqDep = Annotated[ArqRedis, Depends(get_arq_redis)]


@router.post("/homework/submit", status_code=202)
async def submit_homework(
    tenant: CheckDep,
    session: SessionDep,
    s3: S3Dep,
    arq: ArqDep,
    student_external_id: Annotated[
        str,
        Form(description="Student identifier from the caller's system."),
    ],
    course_node_id: Annotated[
        uuid.UUID,
        Form(description="Root CourseNode UUID representing the course."),
    ],
    node_id: Annotated[
        uuid.UUID,
        Form(description="Specific course node the submission targets."),
    ],
    file: Annotated[
        UploadFile,
        File(description="Homework file (code, text, or archive)."),
    ],
    authored_document_id: Annotated[
        uuid.UUID,
        Form(
            description="AuthoredDocument (task) the submission answers — the "
            "single submission↔task anchor (KD15). Must be a task "
            "(task_type set), belong to this course, and not be deleted.",
        ),
    ],
    webhook_url: Annotated[
        str | None,
        Form(
            description="Per-submission webhook URL override "
            "(falls back to tenant default).",
        ),
    ] = None,
    response_language: Annotated[
        OptionalLanguageForm,
        Form(
            description="Language of the review; ISO 639-1 or 639-3 accepted, "
            "stored as 639-3. If omitted: the student's stored "
            "preference, then the course language.",
        ),
    ] = None,
    student_note: Annotated[
        str | None,
        Form(
            description="D7-local: the student's comment or question for this "
            "submission (free text). Steers the Mentor review of this one "
            "attempt; distinct from the student's standing mentor_preferences "
            "(D7-global), which is not a submission field. Up to 2000 "
            "characters, a line break counted as one and the edges trimmed; "
            "refused with STUDENT_NOTE_TOO_LONG or STUDENT_NOTE_REJECTED (422) "
            "before anything is stored.",
        ),
    ] = None,
    base_snapshot_hash: Annotated[
        str | None,
        Form(
            description="KD18 P3: for a project task with a ready base, the "
            "snapshot_hash of the base version this submission was built from "
            "(echoed from GET /homework/tasks/{id}/base). Required for a "
            "project-with-base submission; ignored for other task types.",
        ),
    ] = None,
) -> HomeworkSubmitResponse:
    """Submit homework for review.

    Accepts a file upload with metadata, stores it in S3,
    creates a Student (if new) and HomeworkSubmission record,
    and enqueues processing into the homework queue.

    Returns 202 Accepted with submission and job IDs for tracking.
    """
    # --- Resolve the task anchor early: its task_type sets the upload cap (a
    # project = 100 MB, Edit I-a) and drives the project preflight below. The
    # resolution is silent here; its 404/422 validation stays in anchor order
    # so the extension gate below still fails first. ---
    doc_repo = AuthoredDocumentRepository(session)
    task_doc = await doc_repo.get_by_id(authored_document_id)
    is_project = (
        task_doc is not None and task_doc.task_type == AssignmentType.PROJECT.value
    )
    max_upload = (
        PROJECT_SUBMISSION_MAX_UPLOAD_BYTES if is_project else MAX_HOMEWORK_SIZE
    )

    # --- Validate file (shared pre-upload gate, run first) ---
    validate_homework_file(file, max_upload_bytes=max_upload)

    # --- Validate webhook URL (SSRF protection) ---
    if webhook_url is not None:
        webhook_url = await validate_webhook_url(webhook_url)

    # --- Verify nodes belong to tenant ---
    node_repo = CourseNodeRepository(session)

    course_node = await node_repo.get_by_id(course_node_id)
    if course_node is None or course_node.tenant_id != tenant.tenant_id:
        raise HTTPException(status_code=404, detail="Course node not found.")

    if course_node.parent_id is not None:
        raise HTTPException(
            status_code=422,
            detail="course_node_id must be a root node (course level).",
        )

    target_node = await node_repo.get_by_id(node_id)
    if target_node is None or target_node.tenant_id != tenant.tenant_id:
        raise HTTPException(status_code=404, detail="Node not found.")

    # --- Verify the anchor: authored_document_id is a real task in this course
    # (KD15 referential validation — structural, not the T7 sanity classifier).
    # task_doc was resolved above for the cap; validate it here in anchor order. ---
    if (
        task_doc is None
        or task_doc.deleted_at is not None
        or task_doc.course_root_id != course_node_id
    ):
        # Unknown, soft-deleted, or belongs to another course/tenant —
        # do not leak existence across the tenant boundary.
        raise HTTPException(status_code=404, detail="Task not found.")
    if task_doc.task_type is None:
        raise HTTPException(
            status_code=422,
            detail="authored_document_id must reference a task "
            "(an AuthoredDocument with task_type set).",
        )

    # --- A test written in the system is never answered with a file (task
    # 07b): unpublished it is missing, published the file is refused. Before
    # the readiness gate, which would answer about a summary it never has. ---
    await refuse_a_file_for_a_written_test(session, task_doc)

    # --- Readiness gate (KD15 §1319): the task must be ready (its
    # DocumentSummary formed) before it accepts submissions. ---
    # A submission against an un-ingested task would reach the review graph with
    # empty grounding (degraded criteria + context), producing a low-quality
    # review; reject early and cleanly instead. 409 Conflict, not 404 — the task
    # exists, it is just not ready yet. The graph's degrade-tolerance stays as
    # defense-in-depth, not the primary gate.
    summary_repo = DocumentSummaryRepository(session)
    summary = await summary_repo.get_by_authored_document_id(authored_document_id)
    if summary is None or summary.status != "ready":
        raise HTTPException(
            status_code=409,
            detail="Task is not ready for submissions yet "
            "(its summary has not been generated).",
        )

    # --- A test is answered with its answers, not a file (task 07, decision
    # 12) — once tests are on the new path. Before the upload, so a refused
    # file stores nothing; on today's Mentor a file stays a test's form. ---
    refuse_a_file_for_a_test(task_doc)

    # --- A task without criteria takes no works (M-71). The last question
    # about the task, and before anything of the work is checked, stored or
    # charged. ---
    await refuse_without_criteria(session, task_doc)

    # --- Project preflight (KD18 P3): archive-only + echo-match → base_id, ALL
    # before any S3 upload so a rejection never orphans a file. Only runs for a
    # project task; other task types keep the byte-unchanged single-file path. ---
    base_id: uuid.UUID | None = None
    if is_project:
        base_id = await project_preflight(
            session=session,
            task_doc=task_doc,
            file=file,
            base_snapshot_hash=base_snapshot_hash,
        )

    # --- Upload + create + dispatch via the shared core (mode-1: webhook) ---
    # The student is resolved by get-or-create on external_id, INSIDE the core's
    # S3-cleanup guard (so a resolution failure cleans up the upload, unchanged).
    student_repo = StudentRepository(session)

    async def _resolve_student() -> tuple[Student, bool]:
        return await student_repo.get_or_create(
            tenant_id=tenant.tenant_id,
            external_id=student_external_id,
        )

    result = await create_and_dispatch_submission(
        session=session,
        s3=s3,
        arq=arq,
        tenant_id=tenant.tenant_id,
        resolve_student=_resolve_student,
        course_node_id=course_node_id,
        node_id=node_id,
        authored_document_id=authored_document_id,
        task_type=task_doc.task_type,
        file=file,
        delivery_mode="webhook",
        webhook_url=webhook_url,
        response_language=response_language,
        student_note=student_note,
        base_id=base_id,
        max_upload_bytes=max_upload,
    )

    if result.duplicate:
        return HomeworkSubmitResponse(
            submission_id=result.submission.id,
            student_id=result.student.id,
            status=result.submission.status,
            job_id=result.job_id,
            duplicate=True,
        )

    return HomeworkSubmitResponse(
        submission_id=result.submission.id,
        student_id=result.student.id,
        status="received",
        job_id=result.job_id,
    )


@router.get("/homework/tasks/{authored_document_id}/test")
async def get_test_structure(
    authored_document_id: uuid.UUID,
    tenant: CheckDep,
    session: SessionDep,
) -> TestStructureResponse:
    """A test as the channel shows it to its student — questions, never the key.

    Task 07: the questions and options as the author wrote them, the version to
    send back with the answers, and whether answers are taken now. Nothing of
    the key is returned.

    **404** ``Task not found.`` for a task that is not there, is deleted, or is
    another tenant's — one body for all three — and in the same body for a task
    that is not a published test written in the system (task 07b).
    """
    task_doc = await _tenant_task(session, authored_document_id, tenant.tenant_id)
    published = await require_published(session, task_doc)
    return structure_response(answer_sheet(published))


@router.post("/homework/submit-test", status_code=202)
async def submit_test_answers(
    body: HomeworkTestSubmitRequest,
    tenant: CheckDep,
    session: SessionDep,
    s3: S3Dep,
    arq: ArqDep,
) -> HomeworkSubmitResponse:
    """Answer a test with its answers, from a channel (task 07).

    The anchor gates of ``POST /homework/submit`` — the course and the node in
    this tenant, the task in this course — and the test routes' gate: a
    published test written in the system, or a missing task (task 07b). Then
    the test's own doors, each with its code (``{"code", "details"}``):
    answers while tests are still answered with a file, to another version of
    the test, or naming what the test does not have. A refused submission
    stores nothing. The review is delivered by webhook, as for a file; the
    same answers sent twice are two attempts.
    """
    webhook_url = (
        await validate_webhook_url(body.webhook_url)
        if body.webhook_url is not None
        else None
    )
    task_doc = await _course_task(
        session,
        tenant_id=tenant.tenant_id,
        course_node_id=body.course_node_id,
        node_id=body.node_id,
        authored_document_id=body.authored_document_id,
    )
    published = await require_published(session, task_doc)

    student_repo = StudentRepository(session)

    async def _resolve_student() -> tuple[Student, bool]:
        return await student_repo.get_or_create(
            tenant_id=tenant.tenant_id,
            external_id=body.student_external_id,
        )

    result = await create_and_dispatch_test_submission(
        session=session,
        s3=s3,
        arq=arq,
        tenant_id=tenant.tenant_id,
        resolve_student=_resolve_student,
        course_node_id=body.course_node_id,
        node_id=body.node_id,
        task_doc=task_doc,
        published=published,
        answers=body.answers,
        test_version=body.test_version,
        delivery_mode="webhook",
        webhook_url=webhook_url,
        response_language=body.response_language,
        student_note=body.student_note,
    )
    return HomeworkSubmitResponse(
        submission_id=result.submission.id,
        student_id=result.student.id,
        status="received",
        job_id=result.job_id,
    )


async def _tenant_task(
    session: AsyncSession, authored_document_id: uuid.UUID, tenant_id: uuid.UUID
) -> AuthoredDocument:
    """The task, if it is there, not deleted and this tenant's; one 404 otherwise.

    Ownership is read through the task's node, as ``GET /homework/tasks/{id}/base``
    reads it.
    """
    doc = await AuthoredDocumentRepository(session).get_by_id(authored_document_id)
    if doc is None or doc.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Task not found.")
    node = await CourseNodeRepository(session).get_by_id(doc.course_node_id)
    if node is None or node.tenant_id != tenant_id:
        raise HTTPException(status_code=404, detail="Task not found.")
    return doc


async def _course_task(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    course_node_id: uuid.UUID,
    node_id: uuid.UUID,
    authored_document_id: uuid.UUID,
) -> AuthoredDocument:
    """The anchor gates of ``POST /homework/submit``, in its order and words."""
    node_repo = CourseNodeRepository(session)
    course_node = await node_repo.get_by_id(course_node_id)
    if course_node is None or course_node.tenant_id != tenant_id:
        raise HTTPException(status_code=404, detail="Course node not found.")
    if course_node.parent_id is not None:
        raise HTTPException(
            status_code=422,
            detail="course_node_id must be a root node (course level).",
        )
    target_node = await node_repo.get_by_id(node_id)
    if target_node is None or target_node.tenant_id != tenant_id:
        raise HTTPException(status_code=404, detail="Node not found.")
    task_doc = await AuthoredDocumentRepository(session).get_by_id(authored_document_id)
    if (
        task_doc is None
        or task_doc.deleted_at is not None
        or task_doc.course_root_id != course_node_id
    ):
        raise HTTPException(status_code=404, detail="Task not found.")
    if task_doc.task_type is None:
        raise HTTPException(
            status_code=422,
            detail="authored_document_id must reference a task "
            "(an AuthoredDocument with task_type set).",
        )
    return task_doc


@router.patch(
    "/tenant/webhook",
    response_model=TenantWebhookResponse,
    summary="Set or clear the tenant default webhook URL",
)
async def update_tenant_webhook(
    tenant: PrepDep,
    session: SessionDep,
    webhook_url: Annotated[
        str | None,
        Form(description="Default webhook URL, or empty/null to clear."),
    ] = None,
) -> TenantWebhookResponse:
    """Update the default webhook URL for the authenticated tenant.

    This URL is used as fallback when a homework submission does not
    specify its own ``webhook_url``.  Send empty string or omit the
    field to clear the default.
    """
    from course_supporter.storage.orm import Tenant as TenantModel

    # Validate non-empty URL against SSRF
    if webhook_url:
        webhook_url = await validate_webhook_url(webhook_url)
    else:
        webhook_url = None

    from sqlalchemy import update as sa_update

    await session.execute(
        sa_update(TenantModel)
        .where(TenantModel.id == tenant.tenant_id)
        .values(webhook_url=webhook_url)
    )
    await session.commit()

    logger.info(
        "tenant_webhook_updated",
        tenant_id=str(tenant.tenant_id),
        webhook_url=webhook_url,
    )

    return TenantWebhookResponse(webhook_url=webhook_url)


@router.get("/homework/tasks/{authored_document_id}/base")
async def get_task_base(
    authored_document_id: uuid.UUID,
    tenant: CheckDep,
    session: SessionDep,
    s3: S3Dep,
) -> ProjectBaseDescriptorResponse:
    """Base descriptor for a project task (KD18 P2, mode-1 API-key).

    Returns the active base — the latest READY version — with its echo-match
    ``snapshot_hash`` and a presigned GET of the original archive. If a base
    exists but none is READY yet, returns the latest version with its state
    (``pending`` / ``failed``, ``snapshot_hash`` null). 404 if the task carries
    no base at all (not an empty object).
    """
    # Tenant ownership via document → node.
    doc = await AuthoredDocumentRepository(session).get_by_id(authored_document_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="Task not found.")
    node = await CourseNodeRepository(session).get_by_id(doc.course_node_id)
    if node is None or node.tenant_id != tenant.tenant_id:
        raise HTTPException(status_code=404, detail="Task not found.")

    pb_repo = ProjectBaseRepository(session)
    base = await pb_repo.get_latest_ready(authored_document_id)
    if base is None:
        base = await pb_repo.get_latest(authored_document_id)
    if base is None:
        raise HTTPException(status_code=404, detail="No base attached to this task.")

    original_url = await s3.generate_presigned_get_url(base.archive_key)
    return ProjectBaseDescriptorResponse(
        base_version_id=base.id,
        version=base.version,
        snapshot_hash=base.snapshot_hash,
        state=base.state,
        original_url=original_url,
    )
