"""Student-portal submission contour + read-path (Phase 6 T2, KD17).

Routes
------
- ``POST /portal/tasks/{authored_document_id}/submissions`` — submit a solution
  from the student's own session (mode-2, ``in_app``).
- ``GET /portal/tasks/{authored_document_id}/test`` — a test's questions, never
  its key (task 07).
- ``POST /portal/tasks/{authored_document_id}/test-submissions`` — answer a test
  with its answers (task 07).
- ``POST`` / ``GET /portal/submissions/{submission_id}/comments`` — reply to a
  remark of the review, and read the threads of its remarks (task 12a, K3;
  the core is ``homework/reply_core.py``).

These live on the native session path (bearer token, ``get_current_student``):
no API key, no scope. The session entry-point reuses the SAME submission core as
mode-1 (``POST /homework/submit``); it differs only in how the student and the
node-context are resolved (from the session + the task anchor, not Form fields)
and in the ``in_app`` delivery marker, which keeps the review off the caller
webhook and on the read-path.
"""

from __future__ import annotations

import uuid
from typing import Annotated

import structlog
from arq.connections import ArqRedis
from fastapi import APIRouter, Depends, File, Form, HTTPException, Path, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from course_supporter.api.deps import (
    get_arq_redis,
    get_current_student,
    get_s3_client,
    get_session,
)
from course_supporter.api.routes._feedback_shared import (
    remark_comments,
    to_remark_comment,
    to_remark_threads,
    to_touch,
)
from course_supporter.api.routes._portal_shared import (
    curated_not_opened,
    curated_presentation,
    curated_recovered_encoding,
    curated_rejection,
    curated_structure,
    curated_verdict,
)
from course_supporter.api.routes._test_shared import (
    require_published,
    structure_response,
)
from course_supporter.api.schemas import (
    FeedbackTouch,
    OptionalLanguageForm,
    PortalBaseDownload,
    PortalBillingNote,
    PortalCommentRequest,
    PortalDeltaReceipt,
    PortalSubmissionDetail,
    PortalSubmissionListItem,
    PortalSubmitResponse,
    PortalTestSubmitRequest,
    PortalTouchRequest,
    RemarkComment,
    RemarkThreads,
    TestStructureResponse,
)
from course_supporter.auth.context import StudentContext
from course_supporter.feedback_kinds import FeedbackTargetKind
from course_supporter.homework.criteria_door import refuse_without_criteria
from course_supporter.homework.feedback_core import touch_review
from course_supporter.homework.remark_comments import RemarkCommentRepository
from course_supporter.homework.reply_core import post_reply, read_threads
from course_supporter.homework.submission_core import (
    create_and_dispatch_submission,
    create_and_dispatch_test_submission,
    max_upload_bytes_for,
    project_preflight,
    validate_homework_file,
)
from course_supporter.homework.test_doors import (
    answer_sheet,
    refuse_a_file_for_a_test,
    refuse_a_file_for_a_written_test,
)
from course_supporter.material_visibility import (
    document_shown_once_ready,
    state_visible_to_student,
)
from course_supporter.models.source import AssignmentType
from course_supporter.normalizer import compute_delta, manifest_from_jsonb
from course_supporter.storage.authored_document_repository import (
    AuthoredDocumentRepository,
)
from course_supporter.storage.course_node_repository import CourseNodeRepository
from course_supporter.storage.document_summary_repository import (
    DocumentSummaryRepository,
)
from course_supporter.storage.feedback_repository import FeedbackRepository
from course_supporter.storage.homework_repository import HomeworkRepository
from course_supporter.storage.orm import (
    AuthoredDocument,
    HomeworkSubmission,
    Student,
    TestVersion,
)
from course_supporter.storage.project_base_repository import ProjectBaseRepository
from course_supporter.storage.s3 import S3Client
from course_supporter.storage.student_enrollment_repository import (
    StudentEnrollmentRepository,
)

logger = structlog.get_logger()

router = APIRouter(tags=["portal"])

SessionDep = Annotated[AsyncSession, Depends(get_session)]
StudentDep = Annotated[StudentContext, Depends(get_current_student)]
S3Dep = Annotated[S3Client, Depends(get_s3_client)]
ArqDep = Annotated[ArqRedis, Depends(get_arq_redis)]
CommentsDep = Annotated[RemarkCommentRepository, Depends(remark_comments)]

# A single generic 404 for every "you cannot submit here" case — unknown task,
# non-task document, foreign tenant, or not enrolled — so the portal never leaks
# which tasks exist outside the student's access (rule #12 + P6 two-stage 404).
_TASK_NOT_FOUND = "Task not found."

# Distinct from _TASK_NOT_FOUND: the task IS visible (the student passed the
# access gate) but no READY base exists yet — leaks nothing new, since the
# materials descriptor already exposes the base state (KD18 P5).
_NO_BASE_AVAILABLE = "No base is available for this task yet."

# 409: the student sees the task, but it cannot be answered yet — it is being
# processed, its processing failed, or it has no ready summary.
_TASK_NOT_READY = (
    "Task is not ready for submissions yet (its summary has not been generated)."
)


def _require_ready(task_doc: AuthoredDocument) -> None:
    """Refuse a new answer to a task whose own processing is not over: 409.

    Asked after the access gates, so only a student who may see the task learns
    that it exists and is not ready.
    """
    if not state_visible_to_student(task_doc.state):
        raise HTTPException(status_code=409, detail=_TASK_NOT_READY)


@router.post(
    "/portal/tasks/{authored_document_id}/submissions",
    status_code=202,
    response_model=PortalSubmitResponse,
)
async def submit_portal_homework(
    student: StudentDep,
    session: SessionDep,
    s3: S3Dep,
    arq: ArqDep,
    authored_document_id: Annotated[
        uuid.UUID,
        Path(description="AuthoredDocument (task) the submission answers."),
    ],
    file: Annotated[
        UploadFile,
        File(description="Homework file (code, text, or archive)."),
    ],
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
            "submission (free text). Up to 2000 characters, a line break counted "
            "as one and the edges trimmed; refused with STUDENT_NOTE_TOO_LONG or "
            "STUDENT_NOTE_REJECTED (422) before anything is stored.",
        ),
    ] = None,
    base_snapshot_hash: Annotated[
        str | None,
        Form(
            description="KD18 P3: for a project task with a ready base, the "
            "snapshot_hash of the base version this submission was built from "
            "(the portal sends it automatically from the base descriptor). "
            "Required for a project-with-base submission; ignored otherwise.",
        ),
    ] = None,
    shown_price_units: Annotated[
        int | None,
        Form(
            ge=0,
            description="The price of this review the student was shown, in units "
            "(price_units of the estimate). A higher price now is refused with "
            "409 price_changed before anything is stored. If omitted, the work is "
            "taken at the price now. Either way the review is never charged more "
            "than the price it was taken at.",
        ),
    ] = None,
) -> PortalSubmitResponse:
    """Submit a solution from the student's session (mode-2 in_app).

    The student supplies only the task (``authored_document_id`` in the path) + the
    file; the node-context (root course + specific node) is DERIVED from the task
    anchor (KD15). Gates, in order: file validation → the task is a real task not
    hidden from students (:func:`document_shown_once_ready`) in the student's tenant
    → the student is enrolled in its course (Q1) → readiness (409) → a project's
    archive and base → the price: 402 ``insufficient_units``, then 409
    ``price_changed`` (:func:`_require_units`). Every access
    failure collapses to a generic 404. The submission funnels through the shared
    core with ``delivery_mode='in_app'``, so no webhook fires and it terminates at
    ``completed`` for the read-path.
    """
    # --- Resolve the task anchor early: its task_type sets the upload cap (a
    # project = 100 MB, Edit I-a) and drives the project preflight below. The
    # resolution is silent here; the 404 validation stays after the file gate. ---
    task_doc = await AuthoredDocumentRepository(session).get_by_id(authored_document_id)
    is_project = (
        task_doc is not None and task_doc.task_type == AssignmentType.PROJECT.value
    )
    max_upload = max_upload_bytes_for(task_doc.task_type if task_doc else None)

    # --- Validate file (shared pre-upload gate, run first) ---
    validate_homework_file(file, max_upload_bytes=max_upload)

    # --- Validate the task anchor (resolved above), derive the node-context ---
    # A document hidden from students — by its role, or until its author confirms
    # the file split — takes no submission: same generic 404 as a non-task, no
    # new refusal text. A state that is not ready is the readiness gate's below.
    if (
        task_doc is None
        or task_doc.deleted_at is not None
        or task_doc.task_type is None
        or not document_shown_once_ready(task_doc)
    ):
        raise HTTPException(status_code=404, detail=_TASK_NOT_FOUND)

    course_root_id = task_doc.course_root_id
    node_id = task_doc.course_node_id

    # Tenant isolation (defense-in-depth): the task's course must be in the
    # student's tenant. The enrollment gate below also enforces this, but
    # checking the root keeps the derived tenant_id/course_node_id consistent.
    root_node = await CourseNodeRepository(session).get_by_id(course_root_id)
    if root_node is None or root_node.tenant_id != student.tenant_id:
        raise HTTPException(status_code=404, detail=_TASK_NOT_FOUND)

    # --- Enrollment gate (Q1): submit only into an enrolled course ---
    enrolled = await StudentEnrollmentRepository(session).is_enrolled(
        student.student_id, course_root_id
    )
    if not enrolled:
        raise HTTPException(status_code=404, detail=_TASK_NOT_FOUND)

    # --- A test written in the system is never answered with a file (task
    # 07b): unpublished it is missing, published the file is refused. Before
    # the readiness gate, which would answer about a summary it never has. ---
    await refuse_a_file_for_a_written_test(session, task_doc)

    # --- Readiness gate (KD15 §1319): the task must be ready before submit —
    # the document itself, then its summary (one refusal for both) ---
    _require_ready(task_doc)
    summary = await DocumentSummaryRepository(session).get_by_authored_document_id(
        authored_document_id
    )
    if summary is None or summary.status != "ready":
        raise HTTPException(status_code=409, detail=_TASK_NOT_READY)

    # --- A test is answered with its answers, not a file (task 07, decision
    # 12) — once tests are on the new path. Before the upload, so a refused
    # file stores nothing; on today's Mentor a file stays a test's form. ---
    refuse_a_file_for_a_test(task_doc)

    # --- A task without criteria takes no works (M-71). The last question
    # about the task, and before anything of the work is checked, stored or
    # charged. ---
    await refuse_without_criteria(session, task_doc)

    # --- Resolve the session student (validated by get_current_student) ---
    student_obj = await session.get(Student, student.student_id)
    if student_obj is None:
        raise HTTPException(status_code=401, detail="Session is no longer valid")
    resolved_student: Student = student_obj

    async def _resolve_student() -> tuple[Student, bool]:
        return resolved_student, False

    # --- Project preflight (KD18 P3): archive-only + echo-match → base_id, ALL
    # before any S3 upload so a rejection never orphans a file. Only for a
    # project task; other task types keep the byte-unchanged single-file path. ---
    base_id: uuid.UUID | None = None
    if is_project:
        base_id = await project_preflight(
            session=session,
            task_doc=task_doc,
            file=file,
            base_snapshot_hash=base_snapshot_hash,
        )

    # --- Units (BIL-E, B3): a student who pays for their own review and
    # cannot cover its price is refused before anything is stored (402
    # insufficient_units); then one whose price is above the one they were shown
    # (409 price_changed). Nothing is refused while charging is off. ---
    price_cap_units, copy_of = await _require_units(
        session,
        task_doc,
        student,
        file=file,
        response_language=response_language,
        shown_price_units=shown_price_units,
        base_id=base_id,
    )

    result = await create_and_dispatch_submission(
        session=session,
        s3=s3,
        arq=arq,
        tenant_id=student.tenant_id,
        resolve_student=_resolve_student,
        course_node_id=course_root_id,
        node_id=node_id,
        authored_document_id=authored_document_id,
        task_type=task_doc.task_type,
        file=file,
        delivery_mode="in_app",
        webhook_url=None,
        response_language=response_language,
        student_note=student_note,
        base_id=base_id,
        max_upload_bytes=max_upload,
        price_cap_units=price_cap_units,
        copy_of_submission_id=copy_of,
    )

    if result.duplicate:
        return PortalSubmitResponse(
            submission_id=result.submission.id,
            status=result.submission.status,
            duplicate=True,
        )
    return PortalSubmitResponse(
        submission_id=result.submission.id,
        status="received",
    )


@router.get(
    "/portal/tasks/{authored_document_id}/test",
    response_model=TestStructureResponse,
)
async def get_portal_test(
    authored_document_id: uuid.UUID,
    student: StudentDep,
    session: SessionDep,
) -> TestStructureResponse:
    """A test as the student answers it — questions, never the key (task 07).

    The same access gates as a file submission: the task visible to students,
    in the student's tenant, in a course they are enrolled in — one 404 for
    every way of failing them. The same 404 for a task that is not a published
    test written in the system (task 07b): the form is its version in force.
    Only then readiness: a published test being processed or failed is 409.
    """
    _, published = await _published_test(session, student, authored_document_id)
    return structure_response(answer_sheet(published))


@router.post(
    "/portal/tasks/{authored_document_id}/test-submissions",
    status_code=202,
    response_model=PortalSubmitResponse,
)
async def submit_portal_test(
    authored_document_id: uuid.UUID,
    body: PortalTestSubmitRequest,
    student: StudentDep,
    session: SessionDep,
    s3: S3Dep,
    arq: ArqDep,
) -> PortalSubmitResponse:
    """Answer a test with its answers, from the student's session (task 07).

    The access gates of a file submission and the test routes' gate — a
    published test written in the system, or a missing task (404) — then
    readiness (409 while it is being processed or failed), then the test's
    own doors, each with its code (``{"code", "details"}``). A refused submission
    stores nothing; the review is read in the portal, as for a file; the same
    answers sent twice are two attempts.
    """
    task_doc, published = await _published_test(session, student, authored_document_id)
    student_obj = await session.get(Student, student.student_id)
    if student_obj is None:
        raise HTTPException(status_code=401, detail="Session is no longer valid")
    resolved_student: Student = student_obj

    async def _resolve_student() -> tuple[Student, bool]:
        return resolved_student, False

    result = await create_and_dispatch_test_submission(
        session=session,
        s3=s3,
        arq=arq,
        tenant_id=student.tenant_id,
        resolve_student=_resolve_student,
        course_node_id=task_doc.course_root_id,
        node_id=task_doc.course_node_id,
        task_doc=task_doc,
        published=published,
        answers=body.answers,
        test_version=body.test_version,
        delivery_mode="in_app",
        webhook_url=None,
        response_language=body.response_language,
        student_note=body.student_note,
    )
    return PortalSubmitResponse(submission_id=result.submission.id, status="received")


async def _require_units(
    session: AsyncSession,
    task_doc: AuthoredDocument,
    student: StudentContext,
    *,
    file: UploadFile | None,
    response_language: str | None,
    shown_price_units: int | None = None,
    base_id: uuid.UUID | None = None,
) -> tuple[int | None, uuid.UUID | None]:
    """The price this work is taken at (``billing.quotes.accepted_price``) and,
    for the same work at 0, the attempt whose review it is given; or a refusal:
    402 ``{"detail": {"code": "insufficient_units", "details": {...}}}``
    of a review its student cannot pay for, then 409 ``price_changed`` of one
    whose price is above ``shown_price_units``. One count serves the refusals
    and what is kept with the submission.

    The price of the file as the doors read it — the same function as the
    estimate route (``billing.quotes.review_quote``), with the language the
    form names (``response_language``, ``None``: none): the same work asked for
    in another language than its earlier review's is a new, paid review and is
    priced as one (a project is the same work on the same ``base_id``); a file
    the doors refuse is left to them (it is refused for free); a price that
    could not be estimated is the ceiling N (BIL-E2, 4a). The test route does
    not ask: a test is free for everyone. A review the author pays for is never refused
    here: it is taken, and waits for the author's units if it must (5a, item 2).
    """
    from course_supporter.billing.charging import charging_possible
    from course_supporter.billing.quotes import (
        PriceChangedError,
        UnitsRefusedError,
        accepted_price,
        require_enough,
        review_quote,
    )
    from course_supporter.security.exceptions import SecurityRejectedError

    if not charging_possible() or task_doc.task_type == AssignmentType.TEST.value:
        return None, None
    from course_supporter.api.routes.billing_estimates import (
        FileForQuote,
        file_for_quote,
    )

    sent = FileForQuote(None)
    if file is not None:
        data = await file.read()
        await file.seek(0)
        try:
            sent = await file_for_quote(
                session,
                task_doc,
                student.student_id,
                filename=file.filename or "work",
                data=data,
                base_id=base_id,
                response_language=response_language,
            )
        except SecurityRejectedError:
            return None, None
    quote = await review_quote(
        session,
        task=task_doc,
        tenant_id=student.tenant_id,
        student_id=student.student_id,
        reading=sent.reading,
        archive=sent.archive,
        read_error=sent.error,
        response_language=response_language,
    )
    try:
        require_enough(quote, "the review cannot be paid for")
    except UnitsRefusedError as exc:
        raise HTTPException(status_code=402, detail=exc.detail_body()) from exc
    try:
        return accepted_price(quote, shown_price_units), quote.copy_of
    except PriceChangedError as exc:
        raise HTTPException(status_code=409, detail=exc.detail_body()) from exc


async def _answerable_task(
    session: AsyncSession, student: StudentContext, authored_document_id: uuid.UUID
) -> AuthoredDocument:
    """The gates of a review's price: access (one 404), then readiness (409).

    The estimate route asks through here, for a test as for any other task. A
    submission does not: a file has the gates of its own route, which also ask
    for a ready summary, and the test routes have :func:`_published_test`.
    """
    task_doc = await _accessible_task(session, student, authored_document_id)
    _require_ready(task_doc)
    return task_doc


async def _published_test(
    session: AsyncSession, student: StudentContext, authored_document_id: uuid.UUID
) -> tuple[AuthoredDocument, TestVersion]:
    """The gates of the test routes: access, a published test, readiness.

    "Published" stands before readiness, so a task that is no published test
    written in the system stays a missing one while it is being processed too:
    none of the test routes' refusals says that it exists (task 07b).
    """
    task_doc = await _accessible_task(session, student, authored_document_id)
    published = await require_published(session, task_doc)
    _require_ready(task_doc)
    return task_doc, published


async def _accessible_task(
    session: AsyncSession, student: StudentContext, authored_document_id: uuid.UUID
) -> AuthoredDocument:
    """The access gates of a file submission, in its order, with its one 404.

    A task not hidden from students (:func:`document_shown_once_ready`), in the
    student's tenant, in a course they are enrolled in; anything else is ``Task not
    found.``, so the portal never tells which tasks exist outside the student's
    access.
    """
    task_doc = await AuthoredDocumentRepository(session).get_by_id(authored_document_id)
    if (
        task_doc is None
        or task_doc.deleted_at is not None
        or task_doc.task_type is None
        or not document_shown_once_ready(task_doc)
    ):
        raise HTTPException(status_code=404, detail=_TASK_NOT_FOUND)
    root_node = await CourseNodeRepository(session).get_by_id(task_doc.course_root_id)
    if root_node is None or root_node.tenant_id != student.tenant_id:
        raise HTTPException(status_code=404, detail=_TASK_NOT_FOUND)
    enrolled = await StudentEnrollmentRepository(session).is_enrolled(
        student.student_id, task_doc.course_root_id
    )
    if not enrolled:
        raise HTTPException(status_code=404, detail=_TASK_NOT_FOUND)
    return task_doc


@router.get(
    "/portal/tasks/{authored_document_id}/base",
    response_model=PortalBaseDownload,
)
async def get_portal_task_base(
    student: StudentDep,
    session: SessionDep,
    s3: S3Dep,
    authored_document_id: Annotated[
        uuid.UUID,
        Path(description="The project task whose active base to download."),
    ],
) -> PortalBaseDownload:
    """Presigned GET of a project task's active base ORIGINAL (KD18 P5, KD17).

    The student downloads the AUTHOR's original base archive (never the normalized
    snapshot, KD17) to build their submission. This is the portal (bearer-session)
    counterpart of the mode-1 API-key base route: the same active-base =
    latest-READY resolution and original-archive presign, re-scoped to the student's
    enrollment. Access failures — unknown task, a non-project/non-task document, a
    document hidden from students, a foreign tenant, or not enrolled — collapse to
    one generic 404 (rule #12). A task being processed or failed is answered 409, as
    a submission to it is. A visible task with no READY base yet returns a DISTINCT
    404 (the descriptor already exposes the base state, so it leaks nothing new).
    """
    task_doc = await AuthoredDocumentRepository(session).get_by_id(authored_document_id)
    if (
        task_doc is None
        or task_doc.deleted_at is not None
        or task_doc.task_type != AssignmentType.PROJECT.value
        # Hidden from students, so no base to serve.
        or not document_shown_once_ready(task_doc)
    ):
        raise HTTPException(status_code=404, detail=_TASK_NOT_FOUND)

    # Tenant isolation (defense-in-depth) + enrollment gate (Q1), mirroring the
    # submit route: the base is reachable only inside an enrolled course.
    root_node = await CourseNodeRepository(session).get_by_id(task_doc.course_root_id)
    if root_node is None or root_node.tenant_id != student.tenant_id:
        raise HTTPException(status_code=404, detail=_TASK_NOT_FOUND)
    enrolled = await StudentEnrollmentRepository(session).is_enrolled(
        student.student_id, task_doc.course_root_id
    )
    if not enrolled:
        raise HTTPException(status_code=404, detail=_TASK_NOT_FOUND)

    _require_ready(task_doc)

    # Active base = latest READY (KD18); no READY version → nothing to download.
    base = await ProjectBaseRepository(session).get_latest_ready(authored_document_id)
    if base is None:
        raise HTTPException(status_code=404, detail=_NO_BASE_AVAILABLE)

    original_url = await s3.generate_presigned_get_url(base.archive_key)
    return PortalBaseDownload(original_url=original_url)


def _to_list_item(
    submission: HomeworkSubmission, *, held_for_author: bool = False
) -> PortalSubmissionListItem:
    """Curated list item — no review_markdown, no internal trace.

    ``held_for_author`` — it waits for its author's units
    (:func:`~course_supporter.billing.held.waiting_for_author`).
    """
    return PortalSubmissionListItem(
        id=submission.id,
        status=submission.status,
        presentation=curated_presentation(submission, held_for_author=held_for_author),
        score=submission.score,
        verdict=curated_verdict(
            submission.review_result,
            score=submission.score,
            submission_id=submission.id,
        ),
        created_at=submission.created_at,
        original_filename=submission.original_filename,
        rejection=curated_rejection(submission),
        not_opened=curated_not_opened(submission),
        recovered_encoding=curated_recovered_encoding(submission),
        attempt_no=submission.attempt_no,
    )


async def _delta_receipt(
    session: AsyncSession, submission: HomeworkSubmission
) -> PortalDeltaReceipt | None:
    """The I2 delta receipt — counters + staleness, derived on read (KD18 P5).

    Null in the two cases where there is nothing to compare against: a
    non-project submission (no snapshot manifest, so no delta concept) and a
    project task with no base attached. The second used to return all-new
    counters, and the portal drew "Порівняння з базовим проєктом · Змінено 0,
    нових 12, видалено 0" over a comparison that never happened — the heading
    is the interface's, but the object that switched it on was ours.

    For a project submission built on a base the delta is derived (KD-P3-B)
    from the persisted manifests — the DB stores manifests, not counts, and
    ``compute_delta`` is BE-only. Counters are the sizes of the delta path
    tuples; the hygiene level is intentionally not surfaced.
    """
    raw_sub = submission.snapshot_manifest
    if raw_sub is None:
        # Non-project submission: no delta concept.
        return None
    sub_manifest = manifest_from_jsonb(raw_sub)

    if submission.base_id is None:
        # No base was ever attached: there is no comparison to report, and a
        # receipt of all-new counters is not a smaller version of one — it is a
        # different claim. Null says the honest thing, and the portal already
        # hides the block on null (PortalReviewDetail.tsx).
        return None

    # The base row or its manifest is gone, but this submission WAS built on a
    # base: the comparison existed, its other side does not any more. All-new
    # counters are the closest true statement left.
    all_new = PortalDeltaReceipt(
        changed=0,
        new=len(sub_manifest.included),
        deleted=0,
        base_version=None,
        latest_version=None,
        is_stale=False,
    )

    pb_repo = ProjectBaseRepository(session)
    base = await pb_repo.get_by_id(submission.base_id)
    if base is None or base.manifest is None:
        return all_new

    delta = compute_delta(manifest_from_jsonb(base.manifest), sub_manifest)
    latest_ready = await pb_repo.get_latest_ready(submission.authored_document_id)
    latest_version = latest_ready.version if latest_ready is not None else None
    is_stale = latest_version is not None and base.version < latest_version
    return PortalDeltaReceipt(
        changed=len(delta.changed),
        new=len(delta.new),
        deleted=len(delta.deleted),
        base_version=base.version,
        latest_version=latest_version,
        is_stale=is_stale,
    )


def _to_detail(
    submission: HomeworkSubmission,
    *,
    delta: PortalDeltaReceipt | None = None,
    own_feedback: FeedbackTouch | None = None,
    billing_note: PortalBillingNote | None = None,
    held_for_author: bool = False,
) -> PortalSubmissionDetail:
    """Curated detail — adds review_markdown and the structure; no trace.

    ``delta`` (KD18 P5) is the pre-computed I2 receipt for a project submission,
    None for a non-project one. ``own_feedback`` (task 05) is this student's own
    answer about this review, read the same way. Both are defaulted params so
    the single caller stays explicit and no other serialization path is
    affected.
    """
    return PortalSubmissionDetail(
        id=submission.id,
        status=submission.status,
        presentation=curated_presentation(submission, held_for_author=held_for_author),
        score=submission.score,
        verdict=curated_verdict(
            submission.review_result,
            score=submission.score,
            submission_id=submission.id,
        ),
        structure=curated_structure(
            submission.review_result, submission_id=submission.id
        ),
        review_markdown=submission.review_markdown,
        created_at=submission.created_at,
        original_filename=submission.original_filename,
        delta=delta,
        own_feedback=own_feedback,
        billing_note=billing_note,
        rejection=curated_rejection(submission),
        not_opened=curated_not_opened(submission),
        recovered_encoding=curated_recovered_encoding(submission),
        attempt_no=submission.attempt_no,
    )


@router.get(
    "/portal/tasks/{authored_document_id}/submissions",
    response_model=list[PortalSubmissionListItem],
)
async def list_portal_submissions(
    student: StudentDep,
    session: SessionDep,
    authored_document_id: Annotated[
        uuid.UUID,
        Path(description="AuthoredDocument (task) to list the student's attempts for."),
    ],
) -> list[PortalSubmissionListItem]:
    """List the student's own attempts on a task, newest first (read-path).

    Visibility (Q1): the task is visible if the student OWNS at least one attempt
    on it (own history survives un-enrollment) OR is currently enrolled in its
    course. Otherwise a generic 404 — never leaking which tasks exist outside the
    student's access. An enrolled student with no attempts gets an empty list,
    of a task being processed or failed too.
    Soft-deleted attempts are excluded (Q7). A methodological task is hidden
    (step A) via the enrolled-visibility gate — a document methodological from
    the start accepts no submissions, so it has no attempts and collapses to the
    generic 404. Exception, by design: attempts submitted BEFORE the document was
    switched to methodological stay listable — the own-attempts early-return
    stands ahead of the role gate, same nature as the untouched submission-detail
    route keyed on ``submission_id`` (own history is not retracted).

    Own attempts are history, so they do not disappear while the author
    reprocesses the task or has yet to confirm its file split either: only for a
    student who has none is a task hidden from students
    (:func:`document_shown_once_ready` — by its role, or waiting for its author)
    a missing one.
    """
    rows = await HomeworkRepository(session).list_for_student_and_task(
        student.student_id, authored_document_id
    )
    if rows:
        from course_supporter.billing.held import waiting_for_author

        held = await waiting_for_author(session, rows)
        return [_to_list_item(s, held_for_author=s.id in held) for s in rows]

    # No own attempts → visibility requires enrollment in the task's course.
    task_doc = await AuthoredDocumentRepository(session).get_by_id(authored_document_id)
    if (
        task_doc is None
        or task_doc.deleted_at is not None
        or task_doc.task_type is None
        # Hidden from students: the enrolled-visibility branch must not reveal
        # it either.
        or not document_shown_once_ready(task_doc)
    ):
        raise HTTPException(status_code=404, detail=_TASK_NOT_FOUND)

    enrolled = await StudentEnrollmentRepository(session).is_enrolled(
        student.student_id, task_doc.course_root_id
    )
    if not enrolled:
        raise HTTPException(status_code=404, detail=_TASK_NOT_FOUND)
    return []


@router.get(
    "/portal/submissions/{submission_id}",
    response_model=PortalSubmissionDetail,
)
async def get_portal_submission(
    student: StudentDep,
    session: SessionDep,
    submission_id: Annotated[
        uuid.UUID,
        Path(description="The submission to read (must be the student's own)."),
    ],
) -> PortalSubmissionDetail:
    """Read one of the student's own submissions — the full curated slice.

    Ownership-only authorization (Q1): a non-owned, unknown, or soft-deleted
    submission collapses to the same generic 404. The internal trace is never
    serialized: not safety_result, not sanity_result, and not the layered
    review_result of a pre-rebuild review. A version-1 review stores a review
    structure in that column instead, and that is not a trace — it is the
    review, written for the student, and it goes out whole in ``structure``
    (task 04).
    """
    submission = await HomeworkRepository(session).get_owned(
        submission_id, student.student_id
    )
    if submission is None:
        raise HTTPException(status_code=404, detail="Submission not found.")
    delta = await _delta_receipt(session, submission)
    # The student's own answer, read with the session's tenant AND student —
    # never with the submission's. The row is served back to the person the
    # session names, so the session is what the lookup is keyed on.
    own = await FeedbackRepository(session).get_for_target(
        tenant_id=student.tenant_id,
        student_id=student.student_id,
        target_kind=FeedbackTargetKind.REVIEW,
        target_id=submission.id,
    )
    from course_supporter.billing.funds import billing_note
    from course_supporter.billing.held import waiting_for_author

    note = await billing_note(session, submission.id)
    held = await waiting_for_author(session, [submission])
    return _to_detail(
        submission,
        delta=delta,
        own_feedback=to_touch(own) if own is not None else None,
        billing_note=PortalBillingNote(**note) if note is not None else None,
        held_for_author=submission.id in held,
    )


@router.post(
    "/portal/submissions/{submission_id}/feedback",
    response_model=FeedbackTouch,
)
async def touch_portal_submission(
    student: StudentDep,
    session: SessionDep,
    body: PortalTouchRequest,
    submission_id: Annotated[
        uuid.UUID,
        Path(description="The submission whose review is being answered."),
    ],
) -> FeedbackTouch:
    """Answer whether this review helped — the student's own session (task 05).

    One of two doors into the same core; this one authenticates with the portal
    session and names the student from it. The submission is resolved by the
    SAME helper the detail route uses, so a foreign, unknown or soft-deleted one
    reaches the core as ``None`` and comes back as the one generic 404 the read
    path already gives.

    The core decides everything after that — it re-checks owner and liveness,
    refuses with 409 when there is no review to answer about, and writes the row
    replacing this student's previous answer if there was one. The route does
    not repeat any of it: a check that lives in two places is a check that will
    one day differ between them.
    """
    submission = await HomeworkRepository(session).get_owned(
        submission_id, student.student_id
    )
    row = await touch_review(
        session,
        submission=submission,
        student_id=student.student_id,
        value=body.value,
    )
    await session.commit()
    return to_touch(row)


@router.post(
    "/portal/submissions/{submission_id}/comments",
    response_model=RemarkComment,
    status_code=201,
)
async def reply_to_portal_remark(
    student: StudentDep,
    session: SessionDep,
    comments: CommentsDep,
    body: PortalCommentRequest,
    submission_id: Annotated[
        uuid.UUID,
        Path(description="The submission whose review's remark is answered."),
    ],
) -> RemarkComment:
    """Reply to a remark of the review — the student's own session (task 12a).

    One of two doors into the same core, as for a touch: the student is the
    session's, and the submission is resolved by the helper the detail route
    uses, so a foreign, unknown or soft-deleted one reaches the core as
    ``None`` and comes back as the read path's one 404. A type that takes no
    replies answers the same 404. Everything else — which review replies go
    to, the remark, the thread, the limit, the words — is the core's
    (``homework/reply_core.py``), and its refusals are 422 with
    ``{code, details}``.
    """
    submission = await HomeworkRepository(session).get_owned(
        submission_id, student.student_id
    )
    reply = await post_reply(
        session,
        submission=submission,
        student_id=student.student_id,
        item_id=body.item_id,
        kind=body.kind,
        body=body.body,
        parent_id=body.parent_id,
        comments=comments,
    )
    await session.commit()
    return to_remark_comment(reply)


@router.get(
    "/portal/submissions/{submission_id}/comments",
    response_model=RemarkThreads,
)
async def read_portal_remark_threads(
    student: StudentDep,
    session: SessionDep,
    comments: CommentsDep,
    submission_id: Annotated[
        uuid.UUID,
        Path(description="The submission whose review's threads are read."),
    ],
) -> RemarkThreads:
    """The threads on the remarks of the review — the student's own (task 12a).

    Each thread runs through every attempt of the student at the same version
    of the task, oldest comment first. A type that takes no replies has none;
    a submission the student cannot read is the read path's one 404.
    """
    submission = await HomeworkRepository(session).get_owned(
        submission_id, student.student_id
    )
    threads = await read_threads(
        session,
        submission=submission,
        student_id=student.student_id,
        comments=comments,
    )
    return to_remark_threads(threads)
