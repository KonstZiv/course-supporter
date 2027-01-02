"""Enqueue helpers for submitting jobs to ARQ with DB tracking.

The email helper (``enqueue_email``) is the fire-and-forget exception — no
``Job`` row, no DB tracking (Phase 6 R1's 4th enqueue form).

Every enqueue names its queue. A pool's default queue is set by whoever built
the pool — the API's pool and the default worker's point at arq's default queue,
the homework worker's at ``homework`` — so a call that names none lands wherever
its caller's pool points. That is how the explanations of task 07 were lost
(hot fix 5); ``tests/unit/test_queue_completeness.py`` holds the rule.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import TypedDict

import structlog
from arq.connections import ArqRedis
from arq.constants import default_queue_name
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from course_supporter.config import get_settings
from course_supporter.job_priority import JobPriority, get_work_window
from course_supporter.jobs import JOB_SUBJECT_TYPE, JobType
from course_supporter.models.source import AssignmentType
from course_supporter.queue_names import MAIL_QUEUE
from course_supporter.storage.authored_document_repository import (
    AuthoredDocumentRepository,
)
from course_supporter.storage.homework_repository import HomeworkRepository
from course_supporter.storage.job_repository import JobRepository
from course_supporter.storage.orm import AuthoredDocument, Job, ProjectBase
from course_supporter.storage.project_base_repository import ProjectBaseRepository

_TEST_AHEAD = timedelta(days=1)
"""How far before the reviews a test stands in the homework queue."""


class _AheadKwargs(TypedDict, total=False):
    """The two ARQ keywords that put a test ahead; absent for a review."""

    _defer_until: datetime
    _expires: timedelta


class _DeferKwargs(TypedDict, total=False):
    """The one optional ARQ keyword the L3 defer path may add.

    Kept a ``total=False`` TypedDict (not ``dict[str, ...]``) so the
    ``**defer_kwargs`` splat is type-checked against ``enqueue_job``'s
    ``_defer_until`` parameter AND stays genuinely absent when empty — an
    IMMEDIATE / disabled-window dispatch is byte-identical to before.
    """

    _defer_until: datetime


async def enqueue_ingestion(
    *,
    redis: ArqRedis,
    session: AsyncSession,
    tenant_id: uuid.UUID,
    node_id: uuid.UUID,
    material_id: uuid.UUID,
    source_type: str,
    source_url: str,
    priority: JobPriority = JobPriority.NORMAL,
    duration_sec: float | None = None,
) -> Job:
    """Create a Job record, enqueue ingestion to ARQ, flip entry to PENDING.

    Transaction-completing call (QQ5 ordering, mirrors
    :func:`enqueue_s3_cleanup`): the helper takes ownership of the commit.
    The caller STAGES its work in ``session`` (e.g. the document INSERT on
    create/confirm, the ``error_message`` reset on retry) but does NOT
    commit — this helper folds that staged work + the Job + the PENDING
    flip into one atomic commit, THEN enqueues the ARQ task post-commit,
    THEN a second commit records ``arq_job_id``. The caller must not commit
    again.

    Single source of truth for the RAW/READY/ERROR → PENDING transition:
    this helper is the one place where a material entry acquires a
    ``job_id`` and ``pending_since`` prior to processing. That way the
    UI sees state=pending immediately after the create/retry call returns,
    without having to wait for the worker to pick up the ARQ task. The
    worker still calls ``set_pending`` defensively on task entry — it is
    idempotent and protects against manual/out-of-band enqueues that
    bypass this helper.

    Args:
        redis: ARQ Redis connection pool.
        session: Active DB session (caller controls transaction).
        tenant_id: Owning tenant UUID.
        node_id: CourseNode that owns the material entry.
        material_id: AuthoredDocument to ingest.
        source_type: One of 'video', 'presentation', 'text', 'web'.
        source_url: URL or S3 path to the source file.
        priority: Job priority (NORMAL respects work window).
        duration_sec: Intake-probed source video duration (DD-3.3c-I-B);
            ``None`` for non-video ingests. Stored on the Job and summed by
            the admission gate; does not affect this call's own gate
            decision (the gate checks the EXISTING queue).

    Returns:
        The created Job with ``arq_job_id`` set.

    Raises:
        HTTPException: 503 ``INTAKE_OVERLOADED`` when the queue already holds
            at least ``intake_admission_max_pending_video_hours`` of pending
            video — the admission gate (DD-3.3c-I-B). Raised before any Job
            is created, so the caller's staged work rolls back uncommitted.
    """
    log = structlog.get_logger().bind(
        node_id=str(node_id), material_id=str(material_id)
    )
    job_repo = JobRepository(session)
    entry_repo = AuthoredDocumentRepository(session)

    # DD-3.3c-I-B admission gate (root-cause cap for intake > drain). The
    # single serial worker drains ~1.4x real-time, so an unbounded queue
    # grows forever under sustained itvdn intake; I-A's expires-bump only
    # deferred the symptom. Refuse intake when the EXISTING queue is at/over
    # the video-hours ceiling (the incoming item's own duration is NOT added
    # — we gate on what is already queued). First check, before any Job row.
    settings = get_settings()
    pending_hours = (await job_repo.sum_active_ingest_duration_sec()) / 3600
    if pending_hours >= settings.intake_admission_max_pending_video_hours:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "INTAKE_OVERLOADED",
                "category": "queue_capacity",
                "details": (
                    f"Ingestion queue holds {pending_hours:.1f}h of pending "
                    f"video, at or above the "
                    f"{settings.intake_admission_max_pending_video_hours:.0f}h "
                    f"capacity ceiling. Retry in a few hours."
                ),
            },
            headers={
                "Retry-After": str(int(settings.intake_hint_check_after_hours * 3600))
            },
        )

    job = await job_repo.create(
        tenant_id=tenant_id,
        course_node_id=node_id,
        job_type=JobType.DOCUMENT_PROCESSING,
        priority=priority.value,
        input_params={
            "material_id": str(material_id),
            "source_type": source_type,
            "source_url": source_url,
        },
        duration_sec=duration_sec,
        # L1b typed subject — the AuthoredDocument. ``course_node_id`` above
        # stays the owning node (context/attribution + node-deletion cascade
        # reach); the cancellation TARGET is now subject_id (R7 — do NOT drop
        # the course_node_id write).
        subject_type=JOB_SUBJECT_TYPE[JobType.DOCUMENT_PROCESSING],
        subject_id=material_id,
    )

    # Stage the PENDING transition into the same transaction as the Job so
    # the UI reflects it atomically with the durable Job row.
    await entry_repo.set_pending(material_id, job.id)

    # QQ5 boundary (mirrors enqueue_s3_cleanup): commit the caller's staged
    # work + Job + PENDING BEFORE issuing the ARQ side-effect, so a hot
    # worker can never read a Job row that does not yet exist (the
    # "Job not found" race). The helper takes ownership of the commit.
    await session.commit()

    # L3 (d1) enqueue-time work-window defer (Рат.1). A NORMAL ingest raised
    # outside an ENABLED heavy-work window is handed ``_defer_until`` so ARQ
    # holds it in the queue (future zset score) and never dequeues it — the
    # seam therefore never flips it to ``active``. The Job stays honestly
    # ``queued`` for the whole wait, restoring the §3 «Значення» axis at the
    # DB (active == a worker actually took it) without touching the seam, the
    # status machine, or a new status token. IMMEDIATE priority and a disabled
    # window add NO kwarg, so the call stays byte-identical to before.
    #
    # Body-level ``check_work_window`` (api/tasks.py) stays as a belt-and-
    # suspenders guard. Accepted residual (Рат.1): if the operator toggles the
    # window ON mid-queue, an already-dispatched task is not re-scheduled; a
    # late pickup can still hit the body check and Retry into a rare, brief
    # ``active``-hang until the window opens. Known and accepted.
    defer_kwargs: _DeferKwargs = {}
    if priority == JobPriority.NORMAL:
        window = get_work_window()
        if window.enabled and not window.is_active_now():
            defer_kwargs["_defer_until"] = window.next_start()

    arq_job = await redis.enqueue_job(
        "arq_ingest_material",
        str(job.id),
        str(material_id),
        source_type,
        source_url,
        priority.value,
        _queue_name=default_queue_name,
        **defer_kwargs,
    )

    if arq_job is not None:
        await job_repo.set_arq_job_id(job.id, arq_job.job_id)
        await session.commit()

    log.info(
        "job_enqueued",
        job_id=str(job.id),
        material_id=str(material_id),
        arq_job_id=arq_job.job_id if arq_job else None,
    )
    return job


async def create_homework_job(
    *,
    session: AsyncSession,
    tenant_id: uuid.UUID,
    submission_id: uuid.UUID,
) -> Job:
    """Create the durable Job row for a homework submission and link it.

    DB-only — no ARQ dispatch. Creates the Job and stages the submission↔job
    link in the caller's session. The caller commits this together with its
    other staged work (student + submission) and THEN calls
    :func:`dispatch_homework`, so a hot worker can never read a Job/submission
    that is not yet committed (the DD-3.2.6-A "Job not found" race).

    Two helpers rather than the helper-owns-commit shape of
    :func:`enqueue_ingestion` because the homework file is the student's
    submission: dispatching after the caller's commit, OUTSIDE its S3-cleanup
    guard, means a dispatch failure leaves a durable, re-dispatchable
    submission with its file intact instead of deleting it.

    Args:
        session: Active DB session (caller controls + commits the transaction).
        tenant_id: Owning tenant UUID.
        submission_id: HomeworkSubmission to process.

    Returns:
        The created Job (not yet committed; no ``arq_job_id`` until dispatch).
    """
    job = await JobRepository(session).create(
        tenant_id=tenant_id,
        job_type=JobType.HOMEWORK_PROCESSING,
        input_params={
            "submission_id": str(submission_id),
        },
        # L1b typed subject — the HomeworkSubmission.
        subject_type=JOB_SUBJECT_TYPE[JobType.HOMEWORK_PROCESSING],
        subject_id=submission_id,
    )
    # Stage the submission↔job link into the same transaction as the Job, so
    # the caller's single commit makes both durable before dispatch.
    await HomeworkRepository(session).set_job_id(submission_id, job.id)
    return job


async def dispatch_homework(
    *,
    redis: ArqRedis,
    session: AsyncSession,
    job_id: uuid.UUID,
    submission_id: uuid.UUID,
) -> None:
    """Dispatch homework processing to ARQ AFTER the caller's commit (DD-3.2.6-A).

    Must be called only once the Job + submission are committed, so the worker
    always reads durable rows. Records ``arq_job_id`` in a second commit. A
    failure here leaves the committed submission intact for re-dispatch — it
    does not roll back the durable rows or delete the uploaded file.

    A test goes ahead of the reviews that wait in the same queue: no model
    scores it, so its result must not wait for theirs. ARQ takes jobs by the
    time they are due, and a test is due a day ago — before any review, and
    after the tests sent before it. ``_expires`` is named because ARQ would
    count it from that time and come to nothing or less, which Redis refuses.
    Only the first wait is jumped: ``arq.Retry(defer=...)`` makes a job due
    from now, so a test run again stands in the common order.

    Args:
        redis: ARQ Redis connection pool.
        session: DB session (the task's type, and the ``arq_job_id`` second
            commit).
        job_id: The committed Job's id.
        submission_id: HomeworkSubmission being processed.
    """
    log = structlog.get_logger().bind(submission_id=str(submission_id))
    found = await HomeworkRepository(session).turn_of(submission_id)
    ahead: _AheadKwargs = {}
    if found is not None and found[2] == AssignmentType.TEST.value:
        ahead = {
            "_defer_until": datetime.now(UTC) - _TEST_AHEAD,
            "_expires": timedelta(milliseconds=get_settings().intake_job_expires_ms),
        }
    arq_job = await redis.enqueue_job(
        "arq_process_homework",
        str(job_id),
        str(submission_id),
        _queue_name="homework",
        **ahead,
    )
    if arq_job is not None:
        await JobRepository(session).set_arq_job_id(job_id, arq_job.job_id)
        await session.commit()
    log.info(
        "homework_job_dispatched",
        job_id=str(job_id),
        arq_job_id=arq_job.job_id if arq_job else None,
    )


async def enqueue_node_summary_regeneration(
    *,
    redis: ArqRedis,
    session: AsyncSession,
    tenant_id: uuid.UUID,
    vertex_node_id: uuid.UUID,
    force: bool = False,
    priority: JobPriority = JobPriority.NORMAL,
) -> Job:
    """Create a Job + enqueue the methodist two-pass regeneration task.

    Single source of truth for the
    ``node_summary_regeneration`` enqueue path (KD13 + Phase 3.2.4).
    Mirrors :func:`enqueue_ingestion` shape (QQ5, helper-owns-commit):
    durable-commit the Job row, THEN enqueue the ARQ task, THEN a second
    commit records ``arq_job_id``. The caller stages its work but must not
    commit again.

    Args:
        redis: ARQ Redis pool.
        session: Active DB session; the caller stages work but the helper
            takes ownership of the commit (does NOT leave it to the caller).
        tenant_id: Owning tenant.
        vertex_node_id: Vertex CourseNode for the run.
        force: Persisted into ``input_params`` so reactivate replays
            the same shape. The 422 decision on
            ``uncovered_stale_node_ids`` lives in the calling route
            (``POST /nodes/{node_id}/summary/generate``) per K1
            ratify; the orchestrator + this helper are
            force-agnostic, and memo-skip on both axes is
            unconditional inside the run.
        priority: Job priority (NORMAL respects the work window).
    """
    log = structlog.get_logger().bind(vertex_node_id=str(vertex_node_id), force=force)
    repo = JobRepository(session)
    job = await repo.create(
        tenant_id=tenant_id,
        course_node_id=vertex_node_id,
        job_type=JobType.NODE_SUMMARY_REGENERATION,
        priority=priority.value,
        input_params={
            "vertex_node_id": str(vertex_node_id),
            "force": force,
        },
        # L1b typed subject — the vertex CourseNode (also the course_node_id
        # column; the two agree for this type).
        subject_type=JOB_SUBJECT_TYPE[JobType.NODE_SUMMARY_REGENERATION],
        subject_id=vertex_node_id,
    )

    # QQ5 boundary (mirrors enqueue_s3_cleanup): durable-commit the Job
    # BEFORE the ARQ dispatch so the hot worker never reads a Job row that
    # does not yet exist. The helper takes ownership of the commit.
    await session.commit()

    arq_job = await redis.enqueue_job(
        "arq_regenerate_node_summary",
        str(job.id),
        str(vertex_node_id),
        force,
        _queue_name=default_queue_name,
    )

    if arq_job is not None:
        await repo.set_arq_job_id(job.id, arq_job.job_id)
        await session.commit()

    log.info(
        "node_summary_job_enqueued",
        job_id=str(job.id),
        arq_job_id=arq_job.job_id if arq_job else None,
    )
    return job


async def enqueue_base_normalize(
    *,
    redis: ArqRedis,
    session: AsyncSession,
    tenant_id: uuid.UUID,
    authored_document_id: uuid.UUID,
    archive_key: str,
) -> ProjectBase:
    """Create the next pending base version + its Job, enqueue normalization.

    KD18 P2. Helper-owns-commit (QQ5, mirrors :func:`enqueue_ingestion`): a
    Job-row-backed job WITHOUT any ``ExternalServiceCall`` (base normalization
    is deterministic, zero LLM). Ordering matters twice:

    1. ``create_version`` flushes FIRST — the concurrency collision point. Two
       racing re-uploads of the same document read the same
       ``MAX(version) + 1`` and the second flush raises ``IntegrityError`` on
       ``UNIQUE(authored_document_id, version)``. This helper does NOT wrap or
       swallow it (mirrors the repository): it propagates to the route for a
       clean 409, and because the flush fails BEFORE the Job insert, no Job row
       is created for the losing upload.
    2. The durable commit of the pending base + Job precedes the ARQ dispatch
       (DD-3.2.6-A): a hot worker can never read a Job whose ``ProjectBase`` is
       not yet committed. A second commit records ``arq_job_id``.

    Enqueue payload = ``(job_id, project_base_id)`` on the default queue; the
    worker re-reads ``archive_key`` from the ``ProjectBase`` by id.

    Returns:
        The created pending :class:`ProjectBase` — the route builds its
        response (version / id) from it.
    """
    log = structlog.get_logger().bind(authored_document_id=str(authored_document_id))
    job_repo = JobRepository(session)

    # (1) Allocate the pending base version first — the flush here is the
    # concurrency arbiter (UNIQUE); a collision raises before any Job exists.
    base = await ProjectBaseRepository(session).create_version(
        authored_document_id=authored_document_id,
        archive_key=archive_key,
    )
    # Durable Job row (BASE_NORMALIZE — deterministic, no ESC).
    job = await job_repo.create(
        tenant_id=tenant_id,
        job_type=JobType.BASE_NORMALIZE,
        input_params={"project_base_id": str(base.id)},
        # L1b typed subject — the freshly-allocated ProjectBase version (a new
        # id per re-upload, so this never collides on uq_jobs_subject_in_flight;
        # re-upload arbitration is the separate UNIQUE(doc, version) above).
        subject_type=JOB_SUBJECT_TYPE[JobType.BASE_NORMALIZE],
        subject_id=base.id,
    )
    # (2) QQ5 boundary (mirrors enqueue_ingestion): durable-commit the pending
    # base + Job BEFORE the ARQ side-effect, so the worker never reads a Job
    # without its ProjectBase. The helper takes ownership of the commit.
    await session.commit()

    arq_job = await redis.enqueue_job(
        "base_normalize_task",
        str(job.id),
        str(base.id),
        _queue_name=default_queue_name,
    )

    if arq_job is not None:
        await job_repo.set_arq_job_id(job.id, arq_job.job_id)
        await session.commit()

    log.info(
        "base_normalize_enqueued",
        project_base_id=str(base.id),
        version=base.version,
        job_id=str(job.id),
        arq_job_id=arq_job.job_id if arq_job else None,
    )
    return base


async def enqueue_key_explanation(
    *,
    redis: ArqRedis,
    session: AsyncSession,
    tenant_id: uuid.UUID,
    authored_document_id: uuid.UUID,
    reference_id: uuid.UUID,
    requested_by_submission: bool = False,
) -> Job:
    """Create the Job for one reference version and enqueue its generation.

    ``requested_by_submission`` — a student's submission asked (after its
    review was delivered); carried to the work, whose charge then never waits
    for the author's units (BIL-E).

    mentor-rebuild task 06. Helper-owns-commit (QQ5, as the siblings above):
    the durable Job row is committed BEFORE the ARQ dispatch, so a hot worker
    can never read a Job whose version is not yet visible.

    The subject is the TASK, not the version. That is deliberate and it is what
    ``uq_jobs_subject_in_flight`` then buys: while one generation for a task is
    in flight, a second is refused by the database. The version the job works on
    travels in the payload instead.

    The job carries the task's node as ``course_node_id``, as the task's own
    processing job does (:func:`enqueue_ingestion`): the cost reports attribute
    the generation's spend to its course instead of filing it as unattributed
    (BIL-C, decision 5).

    Returns:
        The created Job — the caller logs or ignores it; the author's request
        does not wait for the work.
    """
    log = structlog.get_logger().bind(
        authored_document_id=str(authored_document_id),
        reference_id=str(reference_id),
    )
    job_repo = JobRepository(session)
    task_node_id = await session.scalar(
        select(AuthoredDocument.course_node_id).where(
            AuthoredDocument.id == authored_document_id
        )
    )
    job = await job_repo.create(
        tenant_id=tenant_id,
        course_node_id=task_node_id,
        job_type=JobType.KEY_EXPLANATION,
        input_params={
            "reference_id": str(reference_id),
            "requested_by_submission": requested_by_submission,
        },
        subject_type=JOB_SUBJECT_TYPE[JobType.KEY_EXPLANATION],
        subject_id=authored_document_id,
    )
    await session.commit()

    # Named, not inherited: a review's after-delivery request runs this from the
    # homework worker, whose pool defaults to ``homework`` — where nothing runs
    # ``arq_explain_key`` (hot fix 5).
    arq_job = await redis.enqueue_job(
        "arq_explain_key",
        str(job.id),
        str(reference_id),
        requested_by_submission=requested_by_submission,
        _queue_name=default_queue_name,
    )
    if arq_job is not None:
        await job_repo.set_arq_job_id(job.id, arq_job.job_id)
        await session.commit()

    log.info(
        "key_explanation_enqueued",
        job_id=str(job.id),
        arq_job_id=arq_job.job_id if arq_job else None,
    )
    return job


async def enqueue_criteria_composition(
    *,
    redis: ArqRedis,
    session: AsyncSession,
    tenant_id: uuid.UUID,
    authored_document_id: uuid.UUID,
    again: bool = False,
    price_units: int | None = None,
) -> Job:
    """Create the Job that composes a task's criteria list and enqueue it.

    DD-SP-DR, M-71: only the author asks for the list.
    Helper-owns-commit (QQ5, as the siblings above): the durable Job row is
    committed BEFORE the ARQ dispatch, so a hot worker never reads a Job the
    database has not seen.

    The subject is the task (``authored_document``). That is what
    ``uq_jobs_subject_in_flight`` then buys: while any job of the task is in
    flight — a composition, its processing, a key's explanations — a second is
    refused by the database. The caller reads the in-flight job first, to say
    which; the index is the judge when two requests race.

    The job carries the task's node as ``course_node_id``, as the task's own
    processing job does, so the cost reports attribute the spend to its course.

    The job's ``input_params`` keep what the author asked for (M-67):

    * ``again`` — a new list in the place of the one in force: the worker acts
      on it, and while the job is in flight the author's reading says a new
      list is being composed.
    * ``price_units`` — the price at the moment of the request, the most the
      author is charged for the work whenever it starts; None when the task
      could not be priced.
    * ``content_hash`` and ``task_type`` — the version of the task the request
      was made for, so that the reading tells the failure of this version's
      request from that of an earlier text's.

    What the caller has written in ``session`` is committed with the new job: so a
    composition nobody carries out any more gives its place to this one
    (``CriteriaEditService.close_lost``).

    Raises:
        sqlalchemy.exc.IntegrityError: another job of this task is in flight.
            The transaction is void by then; the caller rolls its session back
            before using it again.

    Returns:
        The created Job — the author's request does not wait for the work.
    """
    log = structlog.get_logger().bind(authored_document_id=str(authored_document_id))
    job_repo = JobRepository(session)
    task = await session.get(AuthoredDocument, authored_document_id)
    job = await job_repo.create(
        tenant_id=tenant_id,
        course_node_id=task.course_node_id if task is not None else None,
        job_type=JobType.CRITERIA_COMPOSITION,
        input_params={
            "authored_document_id": str(authored_document_id),
            "again": again,
            "price_units": price_units,
            "content_hash": task.content_hash if task is not None else None,
            "task_type": task.task_type if task is not None else None,
        },
        subject_type=JOB_SUBJECT_TYPE[JobType.CRITERIA_COMPOSITION],
        subject_id=authored_document_id,
    )
    await session.commit()

    # Named, not inherited (hot fix 5): the API's pool defaults to arq's own
    # queue, but a lock reads the source rather than trust who built the pool.
    arq_job = await redis.enqueue_job(
        "arq_compose_criteria",
        str(job.id),
        str(authored_document_id),
        _queue_name=default_queue_name,
    )
    if arq_job is not None:
        await job_repo.set_arq_job_id(job.id, arq_job.job_id)
        await session.commit()

    log.info(
        "criteria_composition_enqueued",
        job_id=str(job.id),
        arq_job_id=arq_job.job_id if arq_job else None,
    )
    return job


async def enqueue_document_preparation(
    *,
    redis: ArqRedis,
    session: AsyncSession,
    tenant_id: uuid.UUID,
    node_id: uuid.UUID,
    authored_document_id: uuid.UUID,
) -> Job:
    """Create a DOCUMENT_PREPARATION Job + enqueue the deterministic prep task.

    №21. Helper-owns-commit (QQ5, mirrors :func:`enqueue_base_normalize` /
    :func:`enqueue_ingestion`): a Job-row-backed job with zero ``ExternalService
    Call`` (prep is deterministic, no LLM). The subject is the AuthoredDocument
    itself — the SAME subject as ``document_processing`` — so
    ``uq_jobs_subject_in_flight`` serialises prep and processing on one document
    (decision 18); a stale prep must be cancelled before processing starts, and
    the existing cancel-before-retry machinery already does that.

    The prep Job is stamped with its owning ``node_id`` (mirror of
    :func:`enqueue_ingestion`): ``course_node_id`` powers context/attribution and
    gives the node-deletion cascade its reach over the prep Job — without it a
    live prep would be orphaned from the node it belongs to.

    QQ5 ordering: durable-commit the Job BEFORE the ARQ side-effect (a hot worker
    never reads a Job the DB has not committed); a second commit records
    ``arq_job_id``. Payload = ``(job_id, authored_document_id)`` on the default
    queue — the worker re-reads the document by id.

    Like :func:`enqueue_ingestion`, this binds the fresh Job to the document
    (``set_pending``): a live prep is then visible as ``queued``/``processing`` on
    the real document (BE4 precedence, decision 11 — the UI polls prep state), and
    a *failed* prep surfaces as ``error`` rather than a silent, forever-``ready``
    document. A prep Job left at rest (terminal) is treated as "no job" by
    ``derive_processing_phase``, so once prep completes the phase falls through to
    ``awaiting_author`` via the ``file_roles`` proposal.

    Returns:
        The created DOCUMENT_PREPARATION :class:`Job` (``arq_job_id`` set).
    """
    log = structlog.get_logger().bind(authored_document_id=str(authored_document_id))
    job_repo = JobRepository(session)
    entry_repo = AuthoredDocumentRepository(session)

    job = await job_repo.create(
        tenant_id=tenant_id,
        course_node_id=node_id,
        job_type=JobType.DOCUMENT_PREPARATION,
        input_params={"material_id": str(authored_document_id)},
        # ``course_node_id`` is the owning node — context/attribution + node-
        # deletion cascade reach (mirror of enqueue_ingestion); the cancellation
        # TARGET stays subject_id (the AuthoredDocument), which
        # ``uq_jobs_subject_in_flight`` serialises against document_processing.
        subject_type=JOB_SUBJECT_TYPE[JobType.DOCUMENT_PREPARATION],
        subject_id=authored_document_id,
    )
    # Bind the prep Job to the document in the SAME commit as the Job row, so the
    # in-flight phase is visible from the create/retry response onward (mirror of
    # enqueue_ingestion; decision 11 / BE4 precedence).
    await entry_repo.set_pending(authored_document_id, job.id)
    await session.commit()

    arq_job = await redis.enqueue_job(
        "arq_prepare_document",
        str(job.id),
        str(authored_document_id),
        _queue_name=default_queue_name,
    )
    if arq_job is not None:
        await job_repo.set_arq_job_id(job.id, arq_job.job_id)
        await session.commit()

    log.info(
        "document_preparation_enqueued",
        authored_document_id=str(authored_document_id),
        job_id=str(job.id),
        arq_job_id=arq_job.job_id if arq_job else None,
    )
    return job


async def enqueue_email(
    *,
    arq: ArqRedis,
    message_id: str,
    to: str,
    context: dict[str, str],
    language: str | None = None,
    recipient_masked: str | None = None,
) -> None:
    """Enqueue a transactional email on the ``mail`` queue (Phase 6 R1/R2).

    A process of its own serves that queue (``mail_worker``), so a letter does
    not wait for the default worker's current job.

    The fire-and-forget 4th enqueue form: unlike the Job-backed helpers above,
    email creates NO ``Job`` row and stages no DB work — a direct
    ``arq.enqueue_job``; the task itself asks ARQ for another attempt after a
    temporary failure (``workers.email_send``). Routes call this typed helper
    rather than ``arq.enqueue_job`` directly; ``message_id``
    and ``context`` are the ``email_text`` template id + its ``{placeholder}``
    values (e.g. ``password_reset`` + ``{reset_url, ttl}``). Log-only and
    PII-lean — the recipient domain, never the mailbox; a caller that logs
    nothing of the address but its mask (O-1) passes ``recipient_masked``,
    which is logged instead of the domain.
    """
    if recipient_masked is not None:
        log = structlog.get_logger().bind(
            message_id=message_id, recipient_masked=recipient_masked
        )
    else:
        _, _, domain = to.rpartition("@")
        log = structlog.get_logger().bind(
            message_id=message_id,
            recipient_domain=domain or "?",
        )
    await arq.enqueue_job(
        "arq_send_email",
        message_id=message_id,
        to=to,
        context=context,
        language=language,
        _queue_name=MAIL_QUEUE,
    )
    log.info("email_enqueued")
