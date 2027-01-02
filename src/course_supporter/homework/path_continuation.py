"""Putting a held revision back in the queue (mentor-rebuild task 03).

Purpose:
    A submission on the rebuilt Mentor's path can stop between stages and be
    picked up later. Stopping ENDS the job that was running it — the body
    returns, the execution seam writes its terminal — because the database
    allows a subject only one job in flight at a time
    (``uq_jobs_subject_in_flight``, the idempotency key). So every continuation
    is a NEW job for the same revision, and this module is where one is made.

Interface:
    Several events, one mechanism underneath:

    * :func:`resume_after_top_up` — the account was funded. The entry a billing
      adapter will call; nothing calls it yet, by design.
    * :func:`sweep_frozen_revisions` — the worker started, and a revision is
      held by a limit that an edit of the configuration may have raised, or
      waits for its task's criteria list.
    * :func:`resume_awaiting_criteria` — a criteria list is in force for a
      task: the author had it composed, kept the earlier one or edited it (task
      09b, M-71).
    * :func:`resume_if_criteria_came` — a run has just ended in that hold, and
      the list came while it was ending.
    * the retry of a provider's bad minute is NOT here: the body re-queues
      itself while its job is still running (``arq.Retry``), so no new job is
      needed and no one has to find it.

    All of them go through :func:`start_continuation_job`, which refuses to make
    a second job while one is in flight.

Extending:
    A new event is a function that finds its revisions and calls
    :func:`start_continuation_job` on each. What "found" means is the event's
    own business; what happens next is not.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

import structlog
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from course_supporter.enqueue import create_homework_job, dispatch_homework
from course_supporter.homework.criteria_door import task_is_closed
from course_supporter.homework.criteria_list_service import load_in_force
from course_supporter.homework.path_checkpoint import (
    FreezeReason,
    PathCheckpoint,
)
from course_supporter.homework.path_config import (
    PathConfig,
    ServedBy,
    get_path_config,
)
from course_supporter.jobs.job_type import JOB_SUBJECT_TYPE, JobType
from course_supporter.models.source import AssignmentType
from course_supporter.storage.homework_repository import HomeworkRepository
from course_supporter.storage.job_repository import (
    IN_FLIGHT_STATUSES,
)
from course_supporter.storage.orm import (
    AuthoredDocument,
    HomeworkStatus,
    HomeworkSubmission,
    Job,
)

if TYPE_CHECKING:
    from arq.connections import ArqRedis
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

logger = structlog.get_logger(__name__)

_SUBJECT_TYPE = JOB_SUBJECT_TYPE[JobType.HOMEWORK_PROCESSING]

CONFIGURATION_FREEZES: frozenset[FreezeReason] = frozenset(
    {FreezeReason.STAGE_MONEY_CEILING, FreezeReason.OUTPUT_CEILING}
)
"""The two holds an edit of ``config/submission_paths.yaml`` can lift.

``AWAITING_FUNDS`` is deliberately NOT one of them: money arrives through the
account, not through a file, and sweeping it at every worker start would put a
revision back in the queue to be refused again. ``PROVIDER_UNAVAILABLE`` is not
one either — that one is retried by the body itself, while its job still runs.
"""


async def start_continuation_job(
    session: AsyncSession,
    arq: ArqRedis,
    *,
    tenant_id: uuid.UUID,
    submission_id: uuid.UUID,
    leave_hold: bool = False,
) -> bool:
    """Make and dispatch a new job for a held revision, if it may have one.

    ``False`` when the revision already has a job in flight: the database would
    refuse the insert (``uq_jobs_subject_in_flight``), and asking first is how
    an expected state stays out of the error log. That is also why a hold ends
    its job rather than keeping it — see the module docstring.

    ``leave_hold`` writes ``received`` in the same transaction as the job, and
    only when the job is made: for a revision that today's Mentor will go on
    with, which starts from ``received`` and knows nothing of holds. A revision
    the new path goes on with keeps its hold until its run starts — a dispatch
    that never reaches the queue then leaves it where the next pass finds it.

    Commits before dispatching, so the worker can only ever read durable rows
    (``DD-3.2.6-A``, the order the first dispatch uses too).
    """
    in_flight = await session.execute(
        select(Job.id)
        .where(
            Job.subject_type == _SUBJECT_TYPE,
            Job.subject_id == submission_id,
            Job.status.in_(IN_FLIGHT_STATUSES),
            Job.deleted_at.is_(None),
        )
        .limit(1)
    )
    job: Job | None = None
    if in_flight.scalar_one_or_none() is None:
        try:
            async with session.begin_nested():
                if leave_hold:
                    await HomeworkRepository(session).update_status(
                        submission_id, "received"
                    )
                job = await create_homework_job(
                    session=session, tenant_id=tenant_id, submission_id=submission_id
                )
        except IntegrityError:
            # Another entry made the job since the question above.
            job = None
    if job is None:
        logger.info(
            "path_continuation_skipped_job_in_flight",
            submission_id=str(submission_id),
        )
        return False
    await session.commit()
    await dispatch_homework(
        redis=arq, session=session, job_id=job.id, submission_id=submission_id
    )
    logger.info(
        "path_continuation_dispatched",
        submission_id=str(submission_id),
        job_id=str(job.id),
    )
    return True


async def resume_after_top_up(
    session: AsyncSession, arq: ArqRedis, submission_id: uuid.UUID
) -> bool:
    """Continue a revision that was held for funds.

    The entry a billing adapter calls when an account is funded. Nothing in the
    codebase calls it yet, and that is the point: the path is ready for the
    event before the thing that raises it exists, and the seam between them is
    one function rather than a change to the body.

    What lifts the hold is NOT this function: it makes the job, and the run of
    that job takes the revision out of ``awaiting_funds`` before it asks the
    port again — every other status a run writes, the hold itself included, is
    unreachable from a hold. A top-up that was not enough therefore holds the
    revision again, from ``received``, and the next top-up continues it.

    ``False`` when the revision is not held for funds at all, or already has a
    job in flight.
    """
    submission = await HomeworkRepository(session).get_by_id(submission_id)
    if submission is None or submission.status != "awaiting_funds":
        return False
    return await start_continuation_job(
        session,
        arq,
        tenant_id=submission.tenant_id,
        submission_id=submission_id,
    )


async def resume_awaiting_criteria(
    session: AsyncSession,
    arq: ArqRedis,
    *,
    tenant_id: uuid.UUID,
    authored_document_id: uuid.UUID,
    config: PathConfig | None = None,
) -> int:
    """Continue the revisions of a task that wait for its criteria list.

    Called where a list has just come into force — by the work the author asked
    for, by their edit and by a list kept — where a review found one, and at
    worker start (task 09b, ``PRE-FLIGHT.md`` 9.2). While none is in force it
    continues nothing: a review composes no list (M-71), so the run would only
    end in the same hold. Each revision gets a new job through
    :func:`start_continuation_job`, so two entries in a row make one job, not
    two: the second finds the first one's job in flight. Once that run starts,
    it takes the revision out of ``awaiting_criteria`` before anything else,
    and no entry finds it again.

    A task whose type is no longer on the new path is left to today's Mentor,
    which reviews without a list (decided 2026-10-02): the hold is lifted with
    the job, because today's Mentor starts only from ``received``.

    ``config`` is the path configuration; ``None`` reads the one the process
    serves.

    Returns how many were dispatched.
    """
    document = await session.get(AuthoredDocument, authored_document_id)
    waiting = await HomeworkRepository(session).held_for_criteria(
        tenant_id=tenant_id, authored_document_id=authored_document_id
    )
    if document is None or not waiting:
        return 0
    config = config if config is not None else get_path_config()
    if await task_is_closed(session, document, config=config):
        return 0
    leave_hold = not _on_the_new_path(config, document.task_type)
    dispatched = 0
    for submission_id in [submission.id for submission in waiting]:
        if await start_continuation_job(
            session,
            arq,
            tenant_id=tenant_id,
            submission_id=submission_id,
            leave_hold=leave_hold,
        ):
            dispatched += 1
    if dispatched:
        logger.info(
            "awaiting_criteria_continued",
            authored_document_id=str(authored_document_id),
            count=dispatched,
            to_todays_mentor=leave_hold,
        )
    return dispatched


async def resume_if_criteria_came(
    session_factory: async_sessionmaker[AsyncSession],
    arq: ArqRedis,
    submission_id: uuid.UUID,
) -> int:
    """Continue a revision whose run has just ended waiting for criteria.

    A list may come into force between the moment the run looked for one and the
    end of its job: then the entry that brings the list finds the job still in
    flight, or the hold not written yet, and passes the revision over. So the
    end of the job looks once more. Whichever of the two comes second continues
    it; the database allows one job, so never both.

    A list must really be in force: that the task is not closed is not enough.
    A task whose type the author took off is never closed, yet its revisions
    walk the path of their checkpoint, find no list there and end in this same
    hold — continued from here, they would run for ever.

    Returns how many revisions of the task were dispatched.
    """
    async with session_factory() as session:
        submission = await HomeworkRepository(session).get_by_id(submission_id)
        if (
            submission is None
            or submission.status != HomeworkStatus.AWAITING_CRITERIA.value
            or await load_in_force(session, submission.authored_document_id) is None
        ):
            return 0
        return await resume_awaiting_criteria(
            session,
            arq,
            tenant_id=submission.tenant_id,
            authored_document_id=submission.authored_document_id,
        )


def _on_the_new_path(config: PathConfig, task_type: str | None) -> bool:
    """Is a task of this type served by the new path today?"""
    if task_type not in set(AssignmentType):
        return False
    declared = config.task_types.get(AssignmentType(task_type))
    return declared is not None and declared.served_by is ServedBy.NEW_PATH


async def sweep_frozen_revisions(
    session_factory: async_sessionmaker[AsyncSession],
    arq: ArqRedis,
    *,
    config: PathConfig | None = None,
) -> int:
    """Put back the revisions a configuration edit may have unblocked.

    Runs once at worker startup, beside the orphan sweep and separate from it:
    an orphan is a job nobody is running, this is a revision nobody is running.

    What it looks for: the jobs of homework submissions that recorded a
    checkpoint, newest first per revision, held by one of
    :data:`CONFIGURATION_FREEZES` while the submission is still ``received``,
    the status such a hold leaves. Revisions held for funds are left alone, and
    so is every job of today's Mentor — those write no checkpoint at all, which
    is what makes them invisible here without a single special case.

    Then the revisions that wait for their task's criteria list (task 09b), where
    it is in force by now (:func:`resume_awaiting_criteria`); the others go on
    waiting for the author. ``config`` is the path configuration; ``None`` reads
    the one the worker serves.

    Returns how many were dispatched. Best-effort by construction: a revision
    that cannot be continued now is simply not, and the next start tries again.
    """
    config = config if config is not None else get_path_config()
    dispatched = 0
    async with session_factory() as session:
        rows = await session.execute(
            select(Job, HomeworkSubmission.status)
            .join(HomeworkSubmission, HomeworkSubmission.id == Job.subject_id)
            .where(
                Job.subject_type == _SUBJECT_TYPE,
                Job.stage_progress.isnot(None),
                Job.deleted_at.is_(None),
            )
            .order_by(Job.queued_at.desc(), Job.id.desc())
        )
        seen: set[uuid.UUID] = set()
        held: list[Job] = []
        for job, status in rows.tuples():
            if job.subject_id is None or job.subject_id in seen:
                continue
            seen.add(job.subject_id)  # newest first, so this is the latest one
            if status != HomeworkStatus.RECEIVED.value:
                # A ceiling holds a revision in ``received``. In any other
                # status its road went on or ended — failed, refused, reviewed
                # — whatever the last checkpoint still says: a continuation
                # that failed keeps the hold it was continued from (M-47,
                # finding 7).
                continue
            checkpoint = _checkpoint_of(job)
            if checkpoint is not None and checkpoint.frozen_reason in (
                CONFIGURATION_FREEZES
            ):
                held.append(job)

        for job in held:
            if job.tenant_id is None or job.subject_id is None:  # pragma: no cover
                continue
            if await start_continuation_job(
                session,
                arq,
                tenant_id=job.tenant_id,
                submission_id=job.subject_id,
            ):
                dispatched += 1

        tasks = await session.execute(
            select(
                HomeworkSubmission.tenant_id, HomeworkSubmission.authored_document_id
            )
            .where(
                HomeworkSubmission.status == HomeworkStatus.AWAITING_CRITERIA.value,
                HomeworkSubmission.deleted_at.is_(None),
            )
            .distinct()
        )
        for tenant_id, authored_document_id in tasks.all():
            dispatched += await resume_awaiting_criteria(
                session,
                arq,
                tenant_id=tenant_id,
                authored_document_id=authored_document_id,
                config=config,
            )

    if dispatched:
        logger.info("frozen_revisions_swept", count=dispatched)
    return dispatched


def _checkpoint_of(job: Job) -> PathCheckpoint | None:
    """Parse a job's checkpoint, or ``None`` when it does not carry one."""
    if not isinstance(job.stage_progress, dict):
        return None
    try:
        return PathCheckpoint.from_jsonb(
            job.stage_progress, submission_id=job.subject_id
        )
    except ValueError:
        return None


async def resume_orphaned_path_job(
    job: Job, arq: ArqRedis, session: AsyncSession
) -> bool:
    """Re-dispatch an orphaned job that carries a checkpoint, instead of failing it.

    The worker died with this job in flight. Its revision has work behind it and
    a record of where it stopped, so the honest reaction is to run it again from
    there — the job stays in flight, ARQ simply gets a fresh handle for it, and
    the seam treats the re-entry as a replay (``active → active`` is an
    idempotent no-op).

    ``False`` when the job carries no checkpoint, which is every job of today's
    Mentor and every job of another pipeline: those keep the sweep's own
    behaviour, unchanged.
    """
    if job.job_type != JobType.HOMEWORK_PROCESSING.value:
        return False
    if _checkpoint_of(job) is None or job.subject_id is None:
        return False
    await dispatch_homework(
        redis=arq, session=session, job_id=job.id, submission_id=job.subject_id
    )
    logger.info(
        "orphaned_path_job_requeued",
        job_id=str(job.id),
        submission_id=str(job.subject_id),
    )
    return True
