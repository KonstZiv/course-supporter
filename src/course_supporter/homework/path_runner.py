"""The body of the rebuilt Mentor's path: doors, funds, stages, finish (task 03).

Purpose:
    One linear body. It opens the same free doors today's Mentor opens, asks the
    funds port once before anything is paid for, walks the stage list its path
    resolved to, and finishes the revision. The student's replies to the
    remarks of their last review are judged in the doors, never deciding the
    submission (:mod:`~course_supporter.homework.reply_screen`, task 12a).
    Work the student already sent is answered before any of that is paid for:
    its earlier review is given again and the revision finishes without a
    stage or a funds question
    (:mod:`~course_supporter.homework.attempt_dedup`, task 13). The same work is
    charged once whichever road it came by: a continuation with no stage behind
    it is asked about the same way, and one with stages finishes its review and
    gives its reserve back when the work was reviewed for pay meanwhile. It
    knows the NAMES of its stages and not their meanings: a stage is a
    description plus an executor, and what a stage decided comes back as a value
    the body acts on (:class:`~course_supporter.homework.path_stages.StageOutcome`).

Interface:
    :func:`run_new_path_if_switched` is what the ARQ task calls as its first
    step. It answers ``False`` — having touched nothing — when the submission's
    type is served by today's Mentor, which is every type in production after
    this task; the caller then runs today's body unchanged. It answers ``True``
    when it has handled the submission itself.

    The funds port is a parameter, so a billing adapter replaces it without a
    line changing here (:class:`~course_supporter.funds_port.FundsPort`).

Extending:
    A new stage is a definition in ``config/submission_paths.yaml`` plus an
    executor in :mod:`course_supporter.homework.path_stages`; this module does
    not change. Freezing and continuation are task 03's next unit and live
    beside this one. What a finished revision's result IS belongs to its task
    type's result builder (:mod:`course_supporter.homework.result_builders`):
    the body builds it before delivery and lets the builder follow up after.

Failure:
    An exception anywhere in the body fails the submission the way today's body
    does (task 07, decision 15): ``failed`` with a short code, a ``failed`` event
    for a webhook caller, and the exception on to the seam, which fails the job.
    ``arq.Retry`` is not a failure but a re-queue, and passes through untouched.
    A review already complete or delivered is not failed, and its reserve is
    not released (M-47, P5). A settlement that raised re-queues the run
    (``arq.Retry``, at least :data:`_SETTLE_RETRY_DEFER_S` later, at most
    :data:`_SETTLE_RETRIES` times and never on the queue's last attempt): the
    re-entry finds the review ``completed`` or ``delivered``, calls no model,
    delivers what is stored and settles (P6). A finish (the delivery) that
    raised re-queues the run the same way (M-49, a) — unless the caller's
    webhook already took the ``reviewed`` event, which a re-queue would send
    twice: then the review is settled once, there and then, and not asked
    again (M-51, 2). A finish that raised before ``completed`` was committed
    leaves the review ``reviewing``: its re-entry builds the result again,
    whose commit sets the count back to zero, so only ``worker_max_tries``
    bounds those re-queues; on the queue's last attempt the review was never
    given, and it fails as any other exception does (M-51, 1). The finish of
    a copy of an earlier review (the same work again) is re-queued the same
    way, with at most a reserve to give back (ultrareview of #779, 2). A finish
    whose re-queues are spent after ``completed`` is settled once before the run
    gives up (ultrareview of #779, 5). Once the retries of a review given are
    spent, or its settlement after the event or before giving up failed, the
    review stays as it is, the reserve active, and an ERROR names the
    submission and its action key; the stale-reserve release then ends the
    reserve, and the review is charged nothing, as under S3. The
    settlement of a submission a stage ended (``rejected``, ``mismatch``) is
    not asked again (Billing, 19.12): the same ERROR names the status it ended
    in (``ended_as``), and the stale-reserve release ends the reserve.

    A run that outlives its term (``deadline``) is such an exception: the
    submission fails and its reserve goes back, before ARQ would cancel the
    job — a cancellation passes every ``except Exception`` and would leave the
    job, the submission and the reserve as they stood. A cancellation from
    outside (the worker is stopping) stays one: ARQ runs the job again, and it
    continues from its checkpoint. A term that ends after the review is
    complete takes nothing back: the job fails, the student keeps the review,
    and a reserve not settled yet is ended by the stale-reserve release with
    nothing charged.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, replace
from decimal import Decimal
from functools import partial
from typing import TYPE_CHECKING, Any

import structlog
from pydantic import ValidationError

from course_supporter.billing.estimates import review_e_usd
from course_supporter.cost_estimate.hooks import shadow_review
from course_supporter.cost_estimate.shadow import review_key
from course_supporter.funds_port import (
    SubmissionContext,
    SubmissionOutcome,
    build_funds_port,
)
from course_supporter.homework.attempt_dedup import (
    note_paid_elsewhere,
    owes_nothing,
    repeat_unchanged_review,
)
from course_supporter.homework.attempt_ledger import record_attempt
from course_supporter.homework.author_guide import AuthorGuide, load_author_guide
from course_supporter.homework.doors import DoorReading
from course_supporter.homework.earlier_review import DoorsEarlierWork
from course_supporter.homework.evaluator_version import evaluator_version
from course_supporter.homework.path_checkpoint import (
    FREEZE_REASON_FOR_LADDER_STOP,
    FreezeReason,
    PathCheckpoint,
    load_checkpoint,
    save_checkpoint,
)
from course_supporter.homework.path_config import (
    ServedBy,
    get_path_config,
    model_stages,
    path_ceiling_estimate,
)
from course_supporter.homework.path_selection import choose_path
from course_supporter.homework.path_stages import (
    StageContext,
    StageOutcome,
    get_stage_executor,
)
from course_supporter.homework.reply_screen import screen_replies
from course_supporter.homework.result_builders import (
    PATH_FAILED,
    BuildContext,
    ResultBuilder,
    ResultNotBuiltError,
    get_result_builder,
)
from course_supporter.llm.error_categories import LadderExhaustedError, LadderStop
from course_supporter.models.source import AssignmentType
from course_supporter.models.stored_read import problems_without_values
from course_supporter.storage.homework_repository import (
    ATTEMPT_STATUSES,
    HomeworkRepository,
)
from course_supporter.storage.orm import HomeworkStatus
from course_supporter.storage.remark_comment_repository import (
    SqlRemarkCommentRepository,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence
    from pathlib import Path

    from arq import Retry
    from arq.connections import ArqRedis
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from course_supporter.funds_port import FundsPort
    from course_supporter.homework.earlier_review import EarlierWorkSource
    from course_supporter.homework.path_config import PathConfig
    from course_supporter.homework.path_selection import PathChoice
    from course_supporter.llm.stage_router import StageRouter
    from course_supporter.security.schemas import ScreenFlag
    from course_supporter.storage.orm import (
        AuthoredDocument,
        HomeworkSubmission,
        Student,
        Tenant,
    )
    from course_supporter.storage.s3 import S3Client

logger = structlog.get_logger(__name__)

_HOLD_STATUS: dict[FreezeReason, HomeworkStatus] = {
    FreezeReason.CRITERIA_UNAVAILABLE: HomeworkStatus.AWAITING_CRITERIA,
}
"""The holds between stages the submission's own status names (task 09b).

Only the wait for a criteria list: it is the one a continuation has to FIND —
by the status, one indexed read — when a list comes into force. The two
ceilings stay ``received``: they are lifted by an edit of the configuration and
found by the startup pass through the checkpoint.
"""

_LIFTED_BY_THE_RUN: frozenset[str] = frozenset(
    {HomeworkStatus.AWAITING_CRITERIA.value, HomeworkStatus.AWAITING_FUNDS.value}
)
"""The holds a run takes the revision out of before anything else.

Both lead only to ``received`` or ``failed``, so every other status a run
writes — the hold again included — is reachable only once the hold is gone.
"""

_RESULT_UNDER_WAY: frozenset[str] = frozenset({HomeworkStatus.REVIEWING.value})
"""Statuses a run can only be re-entered in after its last stage.

The worker died while the result was being built (``reviewing``), and an
orphaned job is run again from its checkpoint. It may not be entered a second
time, so the finish starts from where the first run stopped (task 09b,
``PRE-FLIGHT.md`` 9.11 (2), decided 2026-10-02). A review already complete
(``completed``, ``delivered``) never reaches the doors: the entry of
:func:`_run_path` delivers and settles it (M-47, P5, P6).

The funds port is not asked again on such a re-entry: the run was let through
and paid for its stages before, and a refusal now could only hold a finished
review (M-47, finding 8).
"""

_REVIEW_GIVEN: frozenset[str] = ATTEMPT_STATUSES
"""Statuses in which the student has the review: a failure never replaces it.

The one set the store, the attempt ledger and the threads read
(``homework_repository.ATTEMPT_STATUSES``), under the name this module
reads it by.
"""

_ENDED_WITHOUT_A_REVIEW: frozenset[str] = frozenset(
    {
        HomeworkStatus.REJECTED.value,
        HomeworkStatus.MISMATCH.value,
        HomeworkStatus.FAILED.value,
    }
)
"""Statuses a run leaves as they are, before it opens a door.

The road of such a submission has ended, and nothing re-opens it
(``/jobs/{id}/reactivate`` re-queues the JOB only): a run that went on would
pay for stages and then fail on a status edge that does not exist (M-47,
finding 4). ``delivered`` has a re-entry of its own (:func:`_run_path`).
"""

#: What the log and the job say of a run its term ended.
_TERM_ENDED = "the run did not end within its term"

#: How many times a review's failed finish or settlement re-queues its run
#: (M-47, P5, Billing's answer of 18.12; M-49, a), counted apart from the
#: stages' own retries. The names say "settle" for both: the log events
#: (``path_settle_retrying``, ``path_settle_given_up``) carry ``step``.
_SETTLE_RETRIES = 3

#: The least pause before a finish or a settlement is asked again, in seconds.
_SETTLE_RETRY_DEFER_S = 60


def _nothing_is_switched(config: PathConfig) -> bool:
    """Is every task type still served by today's Mentor?

    The cheapest possible question, asked first: one scan of a dict already in
    memory, no database, no file. The answer is yes only while no type is on the
    new path. Since ``test`` was switched (task 07) it is no, and every
    submission goes on to read its row, its checkpoint and its task
    (:func:`run_new_path_if_switched`).
    """
    return all(
        declared.served_by is not ServedBy.NEW_PATH
        for declared in config.task_types.values()
    )


async def run_new_path_if_switched(
    ctx: dict[str, Any],
    job_id: uuid.UUID,
    submission_id: uuid.UUID,
    *,
    funds_port: FundsPort | None = None,
    deadline: float | None = None,
) -> bool:
    """Run the new path for this submission, or answer ``False`` for today's body.

    ``False`` means the submission's type is not on the new path — or the
    submission, or its task, is no longer there — and the caller runs today's
    body unchanged; nothing is written on the way to that answer but the one
    write named below.

    What the answer costs depends on the switches. With no type switched it is
    one look at the configuration already in memory. Once a type is switched
    (``test``, since task 07), every submission — today's Mentor's included —
    opens a session and reads its row, its checkpoint and its task before the
    answer.

    One write may come before the answer: a held revision — for its criteria
    list or for funds — is taken out of the hold first (``awaiting_criteria``
    / ``awaiting_funds`` → ``received``), whichever Mentor goes on with it —
    the new path, or today's if its type has been switched back (decided
    2026-10-02), which can start only from ``received``.

    ``deadline`` is when the run's term ends, on the event loop's clock;
    ``None`` — no term of its own. A run still going then fails as any other
    exception does (the module's "Failure").
    """
    session_factory: async_sessionmaker[AsyncSession] = ctx["session_factory"]
    config = get_path_config()
    if _nothing_is_switched(config):
        return False

    async with session_factory() as session:
        hw_repo = HomeworkRepository(session)
        submission = await hw_repo.get_by_id(submission_id)
        if submission is None:
            return False
        tenant_id, student_id = submission.tenant_id, submission.student_id
        if submission.status in _LIFTED_BY_THE_RUN:
            # The run is what ends the wait, not the entry that queued it: a
            # dispatch that never reached the queue leaves the revision held,
            # where the next entry or the startup pass finds it again. Funds
            # too (DD-SP-CS): lifted here, before the port is asked again, a
            # second refusal holds the revision from `received`, an edge the
            # table has. Lifted only once the port allowed, it was written
            # over itself — `awaiting_funds → awaiting_funds` is no edge — and
            # the revision failed where it should have waited.
            await hw_repo.update_status(submission_id, "received")
            await session.commit()
        # A revision that has already walked part of a path continues on the
        # one it was given, never on one chosen again: the state it was chosen
        # from may have changed since (its own first review, for one), and a
        # continuation that re-chose could hand the student a different path
        # halfway through their submission.
        resumed = await load_checkpoint(session, submission_id)
        if resumed is not None:
            choice = _choice_from(resumed, config)
        else:
            task_doc = await _task_document(session, submission)
            if task_doc is None:
                return False
            choice = await choose_path(
                session,
                task_type=AssignmentType(task_doc.task_type),
                student_id=submission.student_id,
                authored_document_id=submission.authored_document_id,
                config=config,
                submission_id=submission.id,
                tenant_id=submission.tenant_id,
            )
        if choice is None:
            return False

    port = funds_port if funds_port is not None else build_funds_port(session_factory)
    from arq import Retry

    async with session_factory() as session:
        try:
            term = asyncio.timeout_at(deadline)
            try:
                async with term:
                    await _run_path(
                        ctx,
                        session,
                        job_id=job_id,
                        submission_id=submission_id,
                        choice=choice,
                        config=config,
                        port=port,
                        resumed=resumed,
                    )
            except TimeoutError as ended:
                if not term.expired():
                    raise
                # The bare TimeoutError says nothing in the log and the job.
                raise TimeoutError(_TERM_ENDED) from ended
        except Retry:
            # A re-queue, asked for on purpose (``_stage_produced_nothing``):
            # the revision is not over, and failing it here would end it.
            raise
        except Exception as exc:
            await session.rollback()
            holder = SubmissionContext(
                tenant_id=tenant_id,
                student_id=student_id,
                submission_id=submission_id,
                path_key=choice.key,
            )
            await _fail_the_submission(
                session_factory,
                submission_id,
                exc,
                release=partial(_release_after_failure, port, holder),
            )
            raise
    return True


async def fail_before_the_run(
    session_factory: async_sessionmaker[AsyncSession],
    submission_id: uuid.UUID,
    exc: Exception,
    *,
    funds_port: FundsPort | None = None,
) -> None:
    """Fail a submission whose run could not start, as a failed run is failed.

    For the caller that gave up before :func:`run_new_path_if_switched`. A
    revision continued from a checkpoint may hold the reserve of its earlier
    run, which goes back; one with no checkpoint was never let through to the
    funds port.
    """
    async with session_factory() as session:
        submission = await HomeworkRepository(session).get_by_id(submission_id)
        resumed = await load_checkpoint(session, submission_id)
    release: Callable[[], Awaitable[None]] | None = None
    if submission is not None and resumed is not None:
        port = funds_port or build_funds_port(session_factory)
        holder = SubmissionContext(
            tenant_id=submission.tenant_id,
            student_id=submission.student_id,
            submission_id=submission_id,
            path_key=resumed.path_key,
        )
        release = partial(_release_after_failure, port, holder)

    await _fail_the_submission(session_factory, submission_id, exc, release=release)


async def _release_after_failure(port: FundsPort, context: SubmissionContext) -> None:
    """Tell the port the submission failed; whatever it raises is logged only.

    The failure being reported is the one that matters: a port that cannot
    release now leaves the reserve to ``billing_stale_reserves``.
    """
    try:
        await port.release_remainder(context, SubmissionOutcome.FAILED)
    except Exception:
        logger.warning(
            "path_failed_release_skipped",
            submission_id=str(context.submission_id),
            exc_info=True,
        )


async def _settle_completed(
    session: AsyncSession, port: FundsPort, context: SubmissionContext
) -> bool:
    """Tell the port the review is complete; ``False`` when it raised.

    A copy of an earlier review, and a review of work paid for under another
    submission (:func:`~course_supporter.homework.attempt_dedup.owes_nothing`),
    end their reserve without a charge. The port has one word for that —
    ``FAILED``: the whole reserve goes back, nothing is charged, and nothing is
    done when there is none. The submission itself stays what it is.

    The review stands either way (M-47, P5): a settlement that fails leaves
    the reserve active — it is not released, which would charge nothing for
    a review the student has. What raised is logged here; whether the run is
    re-queued to settle again is :func:`_settle_or_retry`'s.
    """
    try:
        free = await owes_nothing(session, context.submission_id)
        # The connection goes back before the port takes one of its own.
        await session.commit()
        await port.release_remainder(
            context,
            SubmissionOutcome.FAILED if free else SubmissionOutcome.COMPLETED,
        )
    except Exception:
        logger.warning(
            "path_settle_failed",
            submission_id=str(context.submission_id),
            exc_info=True,
        )
        return False
    return True


@dataclass(slots=True)
class _FinishProgress:
    """How far the finish of this run got.

    ``completed`` — the status ``completed`` is committed (or was, before the
    run re-entered); ``reviewed`` — the caller's webhook took the
    ``reviewed`` event.
    """

    completed: bool = False
    reviewed: bool = False


async def _deliver_and_settle(
    session: AsyncSession,
    hw_repo: HomeworkRepository,
    port: FundsPort,
    context: SubmissionContext,
    *,
    submission: HomeworkSubmission,
    student: Student | None,
    tenant: Tenant | None,
    deliver: bool,
    completed: bool,
    job_id: uuid.UUID,
    checkpoint: PathCheckpoint | None,
    retried: int,
    job_try: int,
    log: Any,
    settle: bool = True,
) -> tuple[Retry | None, bool]:
    """Finish the review (when ``deliver``) and settle it (when ``settle``).

    Returns the re-queue to raise, or ``None``, and whether the review is
    given — complete, its delivery done or its event sent — so the caller
    knows if the builder's follow-up may run.

    A finish that raised is asked again like a settlement that raised (M-49,
    a; Billing's choice B of 19.12): the same re-queue, count and limits
    (:func:`_requeue_or_give_up`). One raised before ``completed`` was
    committed re-enters from ``reviewing``, and the commit of the result
    rebuilt there sets the count back to zero: ``worker_max_tries`` alone
    bounds it. On the queue's last attempt such a review was never given:
    what raised goes on to the failure handler, which fails the submission
    and releases its reserve, as before the re-queue (M-51, 1) — the one
    exception this function lets out. A finish that raised after
    ``completed`` with its re-queues spent is settled once before the run
    gives up (ultrareview of #779, 5): the student has the review.

    Once the caller's webhook has taken the ``reviewed`` event, a re-queue
    would send it again, so the review is settled once, there and then, and
    never re-queued (M-51, 2). A settlement that raised there leaves the
    review ``completed``, the reserve active and an ERROR saying the event
    went out; the stale-reserve release ends the reserve with nothing
    charged (S3).

    A review given is touched by neither the failure handler nor its
    release: nothing but the re-queue is raised for it.

    ``settle`` is ``False`` for a copy of an earlier review given on a first
    run (:func:`_repeat_unchanged`): it reserved nothing, and has nothing to
    settle; its finish is asked again all the same.
    """
    if deliver:
        progress = _FinishProgress(completed=completed)
        try:
            await _finish(
                session,
                hw_repo,
                submission=submission,
                student=student,
                tenant=tenant,
                completed=completed,
                progress=progress,
                log=log,
            )
        except Exception:
            await session.rollback()
            log.warning(
                "path_finish_failed", event_sent=progress.reviewed, exc_info=True
            )
            if progress.reviewed:
                if settle and not await _settle_completed(session, port, context):
                    _given_up(
                        context,
                        step="finish",
                        retries=retried,
                        job_try=job_try,
                        event_sent=True,
                    )
                return None, True
            if _may_requeue(retried, job_try):
                requeue = await _requeue(
                    session,
                    context,
                    step="finish",
                    job_id=job_id,
                    checkpoint=checkpoint,
                    retried=retried,
                )
                return requeue, False
            if not progress.completed:
                raise
            if not settle or not await _settle_completed(session, port, context):
                _given_up(context, step="finish", retries=retried, job_try=job_try)
            return None, False
    if not settle:
        return None, True
    again = await _settle_or_retry(
        session,
        port,
        context,
        job_id=job_id,
        checkpoint=checkpoint,
        retried=retried,
        job_try=job_try,
    )
    return again, True


async def _settle_or_retry(
    session: AsyncSession,
    port: FundsPort,
    context: SubmissionContext,
    *,
    job_id: uuid.UUID,
    checkpoint: PathCheckpoint | None,
    retried: int,
    job_try: int,
) -> Retry | None:
    """Settle a review given; the re-queue to raise when that failed, or ``None``.

    M-47, P5 (Billing's answer of 18.12). A settlement that raised is asked
    again by the run itself (:func:`_requeue_or_give_up`): the re-queue goes
    back to the caller, which raises it once the rest of its finish is done.
    """
    if await _settle_completed(session, port, context):
        return None
    return await _requeue_or_give_up(
        session,
        context,
        step="settle",
        job_id=job_id,
        checkpoint=checkpoint,
        retried=retried,
        job_try=job_try,
    )


async def _requeue_or_give_up(
    session: AsyncSession,
    context: SubmissionContext,
    *,
    step: str,
    job_id: uuid.UUID,
    checkpoint: PathCheckpoint | None,
    retried: int,
    job_try: int,
) -> Retry | None:
    """The re-queue for a step of a review given that raised, or ``None``.

    The settlement's (``step="settle"``); a finish that raised asks
    :func:`_may_requeue` and :func:`_requeue` itself, as what it does when
    they are spent depends on how far it got (:func:`_deliver_and_settle`).
    ``retried`` is how many times either has re-queued the run so far; it is
    kept in the checkpoint's ``retries`` — after the review is complete no
    stage runs again, and the stages' count has no further use. No more than
    :data:`_SETTLE_RETRIES` of them, none on the queue's last attempt
    (``worker_max_tries``: the seam fails the job on a re-queue there), each
    at least :data:`_SETTLE_RETRY_DEFER_S` seconds later.

    Once they are spent, the review stays as it is, the reserve active, and
    an ERROR names the submission and its action key; nothing is raised. The
    stale-reserve release (``billing_stale_reserves``) ends the reserve, and
    the review is charged nothing, as under S3.
    """
    if _may_requeue(retried, job_try):
        return await _requeue(
            session,
            context,
            step=step,
            job_id=job_id,
            checkpoint=checkpoint,
            retried=retried,
        )
    _given_up(context, step=step, retries=retried, job_try=job_try)
    return None


async def _requeue(
    session: AsyncSession,
    context: SubmissionContext,
    *,
    step: str,
    job_id: uuid.UUID,
    checkpoint: PathCheckpoint | None,
    retried: int,
) -> Retry:
    """The re-queue of a finish or settlement that raised; its count saved.

    The caller has asked :func:`_may_requeue`. The count goes to the
    checkpoint's ``retries`` when there is one; a count that cannot be saved
    does not hold the re-queue back.
    """
    from arq import Retry

    from course_supporter.config import get_settings

    settings = get_settings()
    if checkpoint is not None:
        try:
            await save_checkpoint(
                session,
                job_id,
                checkpoint.model_copy(update={"retries": retried + 1}),
                current_stage=None,
            )
        except Exception:
            # Often the same outage that failed the step. The re-queue
            # stands: it, not the count, is what ends the review's road;
            # ``job_try`` still bounds it.
            await session.rollback()
            logger.warning(
                "path_settle_count_not_saved",
                submission_id=str(context.submission_id),
                exc_info=True,
            )
    logger.warning(
        "path_settle_retrying",
        submission_id=str(context.submission_id),
        step=step,
        retries=retried + 1,
        limit=_SETTLE_RETRIES,
    )
    return Retry(
        defer=max(_SETTLE_RETRY_DEFER_S, settings.submission_path_retry_defer_s)
    )


def _may_requeue(retried: int, job_try: int) -> bool:
    """May a finish or settlement that raised re-queue the run once more?

    Fewer than :data:`_SETTLE_RETRIES` re-queues so far, and not the queue's
    last attempt (``worker_max_tries``: the seam fails the job on a re-queue
    there).
    """
    from course_supporter.config import get_settings

    return retried < _SETTLE_RETRIES and job_try < get_settings().worker_max_tries


def _given_up(
    context: SubmissionContext,
    *,
    step: str,
    retries: int,
    job_try: int,
    event_sent: bool = False,
    ended_as: str | None = None,
) -> None:
    """The ERROR of a review left unsettled: its reserve waits for the stale release.

    The one writer of ``path_settle_given_up``, so every one carries the
    same fields; ``ended_as`` — the status a stage ended the submission in
    (``rejected``, ``mismatch``), for the settlement of such a one.
    """
    fields: dict[str, Any] = {}
    if ended_as is not None:
        fields["ended_as"] = ended_as
    logger.error(
        "path_settle_given_up",
        submission_id=str(context.submission_id),
        action_key=review_key(context.submission_id),
        step=step,
        retries=retries,
        job_try=job_try,
        event_sent=event_sent,
        **fields,
    )


def _settle_retries(
    entered_as: str, checkpoint: PathCheckpoint | None, job_try: int
) -> int:
    """How many times the finish or settlement of this review re-queued its run.

    Zero in the run that completes the review. A re-entry of a review given
    reads the count from the checkpoint: the commit of the review sets it
    to zero, and each re-queue (:func:`_requeue`, of the finish or of the
    settlement) adds one. A review with no checkpoint, or none of its result
    (a type without a builder), counts every earlier attempt of the job as
    one, or keeps its stages' count — fewer re-queues, never more than
    :data:`_SETTLE_RETRIES`.
    """
    if entered_as not in _REVIEW_GIVEN:
        return 0
    if checkpoint is None:
        return job_try - 1
    return checkpoint.retries


def _choice_from(checkpoint: PathCheckpoint, config: PathConfig) -> PathChoice | None:
    """The path a checkpoint says this revision is on, as it is described today.

    The KEY comes from the record; the STAGE LIST comes from the configuration
    as it stands now, because lifting a freeze is exactly an edit of that file.
    :meth:`PathCheckpoint.first_unfinished` reconciles the two.

    ``None`` when the type has since been switched back to today's Mentor, or
    its paths were removed: a revision cannot be continued down a path that no
    longer exists, and the caller then leaves it to today's body.
    """
    from course_supporter.homework.path_selection import PathChoice

    declared = config.task_types.get(checkpoint.task_type)
    if (
        declared is None
        or declared.served_by is not ServedBy.NEW_PATH
        or checkpoint.submission_state not in declared.paths
    ):
        return None
    return PathChoice(
        key=checkpoint.path_key,
        stages=tuple(declared.paths[checkpoint.submission_state]),
    )


async def _task_document(session: AsyncSession, submission: HomeworkSubmission) -> Any:
    from course_supporter.storage.authored_document_repository import (
        AuthoredDocumentRepository,
    )

    return await AuthoredDocumentRepository(session).get_by_id(
        submission.authored_document_id
    )


async def _run_path(
    ctx: dict[str, Any],
    session: AsyncSession,
    *,
    job_id: uuid.UUID,
    submission_id: uuid.UUID,
    choice: PathChoice,
    config: PathConfig,
    port: FundsPort,
    resumed: PathCheckpoint | None = None,
) -> None:
    """The linear body, in the order of the skeleton (03-BINDING decision 1)."""
    router: StageRouter = ctx["stage_router"]
    s3: S3Client = ctx["s3_client"]
    hw_repo = HomeworkRepository(session)
    log = logger.bind(
        job_id=str(job_id),
        submission_id=str(submission_id),
        path_key=str(choice.key),
    )

    submission = await hw_repo.get_by_id(submission_id)
    if submission is None:
        msg = f"HomeworkSubmission {submission_id} not found"
        raise ValueError(msg)
    student, tenant = await _student_and_tenant(session, submission)
    job_try = int(ctx.get("job_try", 1))
    # What the port hears at the end; ``expected_usd`` is for its start alone.
    ending = SubmissionContext(
        tenant_id=submission.tenant_id,
        student_id=submission.student_id,
        submission_id=submission.id,
        path_key=choice.key,
    )
    if submission.status in _REVIEW_GIVEN:
        # Re-entered after the review was complete: the worker died before
        # the seam's end of the job, or the finish or the settlement
        # re-queued the run (M-47, P5; M-49, a). Nothing is left to run — no
        # door, no model, no file: a ``completed`` review is delivered from
        # what is stored, a ``delivered`` one not again, and either is
        # settled (P6) — a repeated settlement writes nothing. The builder's
        # follow-up is not run here: a test's asks for the work the doors
        # read (``BuildContext.submission_text``, the file in storage) and
        # their language, and this re-entry opens no door. So a follow-up
        # whose run died or raised before it is lost (ultrareview of #779, 4).
        completed = submission.status == HomeworkStatus.COMPLETED.value
        log.info("path_already_completed" if completed else "path_already_delivered")
        again, _given = await _deliver_and_settle(
            session,
            hw_repo,
            port,
            ending,
            submission=submission,
            student=student,
            tenant=tenant,
            deliver=completed,
            completed=True,
            job_id=job_id,
            checkpoint=resumed,
            retried=_settle_retries(submission.status, resumed, job_try),
            job_try=job_try,
            log=log,
        )
        if again is not None:
            raise again
        return
    if submission.status in _ENDED_WITHOUT_A_REVIEW:
        log.info("path_already_ended", status=submission.status)
        return
    entered_as = submission.status
    stages_behind = resumed is not None and resumed.has_a_stage_done

    # ── Doors: free, synchronous, and the same functions today's Mentor uses ──
    file_path, reading, language = await _open_the_doors(
        session, s3, hw_repo, submission, job_id=job_id, log=log
    )
    if reading is None:
        # The doors refused and persisted their own refusal, as they do today.
        # A continuation may hold a reserve from its first run: the refusal
        # ends the submission, so the reserve goes back (M-47, finding 15).
        if resumed is not None:
            await _release_after_failure(port, ending)
        return
    try:
        # ── Attempt ledger (task 13, K2): once, from what the doors read ──
        await record_attempt(
            session,
            submission_id,
            reading,
            served_by=ServedBy.NEW_PATH,
            config=config,
        )
        await session.commit()
        # ── The student's replies to the last review (task 12a, K3) ──
        # Judged before the rule of the same work reads them and before
        # anything is paid for; never a refusal of the work. On every run up
        # to the result (a review already complete never comes here): only a
        # reply not judged yet is judged, and a type that takes no replies
        # reads nothing at all. Not for the same work the doors took at 0: it is
        # given its copy whatever the student wrote, and the replies wait for
        # the next submission.
        if submission.copy_of_submission_id is None:
            screened = await screen_replies(
                session,
                submission=submission,
                task_type=choice.key.task_type,
                router=router,
                config=config,
            )
            if screened.judged:
                await session.commit()
        # ── The same work again (task 13, K3): its review, nothing paid ──
        # Before the estimate, the funds port and every stage: a repeated
        # review calls no model and costs nothing. Asked of a continuation too
        # while no stage is behind it: the same work may have been reviewed for
        # pay while this one waited. One with stages is asked at its end.
        if not stages_behind and await _repeat_unchanged(
            session,
            hw_repo,
            port,
            ending,
            submission=submission,
            student=student,
            tenant=tenant,
            entered_as=entered_as,
            config=config,
            job_id=job_id,
            resumed=resumed,
            job_try=job_try,
            log=log,
        ):
            return
        submission_text = reading.text
        # ── Shadow price estimate (BIL-D): beside the run, never in its way ──
        # A code stage calls no model and costs nothing: the estimate prices
        # the model stages of the path alone.
        priced = model_stages(config)
        stage_names = [name for name in choice.stages if name in priced]
        # The author's guide the explanation will be shown (M-66), by the
        # function the price shown before the submission read it by. A path
        # that calls no model has nothing to price it on.
        guide = (
            await load_author_guide(
                session, submission.authored_document_id, tenant_id=submission.tenant_id
            )
            if stage_names
            else AuthorGuide()
        )
        await shadow_review(
            session_factory=ctx["session_factory"],
            submission_id=submission.id,
            tenant_id=submission.tenant_id,
            job_id=job_id,
            path_key=str(choice.key),
            stage_names=stage_names,
            path_stages=priced,
            submission_chars=len(submission_text),
            author_guide_chars=guide.chars,
        )
        # ── The first funds question, before anything is paid for ──
        # E itself, computed in memory by the estimate's own function: a lost
        # estimate row does not change the price or the reserve (BIL-E, S6); the
        # charge is then capped without it (billing/charging.py).
        ceiling = path_ceiling_estimate(config, choice.key)
        context = SubmissionContext(
            tenant_id=submission.tenant_id,
            student_id=submission.student_id,
            submission_id=submission.id,
            path_key=choice.key,
            expected_usd=review_e_usd(
                stage_names=stage_names,
                path_stages=priced,
                submission_chars=len(submission_text),
                author_guide_chars=guide.chars,
                fallback_usd=Decimal(str(ceiling)),
            ),
        )
        checkpoint = (
            resumed
            if resumed is not None
            else PathCheckpoint.started(choice.key, choice.stages)
        )
        if entered_as not in _RESULT_UNDER_WAY:
            answer = await port.check_and_reserve(context, ceiling)
            if answer.decision.value == "refused":
                await _hold_for_funds(
                    session,
                    hw_repo,
                    submission_id,
                    job_id,
                    checkpoint,
                    answer,
                    stages=choice.stages,
                    log=log,
                )
                return
        await save_checkpoint(session, job_id, checkpoint, current_stage=None)

        # ── The stages of the path, one after another ──
        # From the first one not done — and none at all when every stage is
        # behind the run, as it is for a run re-entered after its last stage:
        # a stage marked done is never run, or paid for, twice.
        start_from = checkpoint.first_unfinished(list(choice.stages))
        remaining = (
            choice.stages[choice.stages.index(start_from) :]
            if start_from is not None
            else ()
        )
        for stage_name in remaining:
            try:
                outcome = await _run_stage(
                    session,
                    router,
                    session_factory=ctx["session_factory"],
                    arq=ctx.get("redis"),
                    earlier_work=DoorsEarlierWork(s3),
                    submission=submission,
                    reading=reading,
                    language=language,
                    choice=choice,
                    config=config,
                    stage_name=stage_name,
                )
            except LadderExhaustedError as exhausted:
                await _stage_produced_nothing(
                    session,
                    hw_repo,
                    port,
                    context,
                    submission_id=submission_id,
                    job_id=job_id,
                    checkpoint=checkpoint,
                    stage_name=stage_name,
                    stop=exhausted.stop,
                    job_try=int(ctx.get("job_try", 1)),
                    log=log,
                )
                return
            if outcome.freeze_reason is not None:
                # Before the stage is marked done: it has not run, and the
                # continuation must start from it.
                await _hold_at_stage(
                    session,
                    hw_repo,
                    submission_id,
                    job_id,
                    checkpoint,
                    stage_name,
                    outcome.freeze_reason,
                    log=log,
                )
                return
            checkpoint = checkpoint.with_stage_done(stage_name)
            if not outcome.carry_on:
                # Before the checkpoint, which commits both: a stage done with
                # its end not recorded would send a re-entry to the next
                # stage — refused work on to paid ones and a review (xm7).
                await _write_the_end(hw_repo, submission_id, outcome)
                if stages_behind:
                    # A refusal is charged for its stages too, and this work was
                    # paid for already: one charge, whatever the end.
                    await note_paid_elsewhere(session, submission_id, config=config)
            await save_checkpoint(session, job_id, checkpoint, current_stage=stage_name)
            try:
                await port.account_stage_cost(
                    context, await _stage_cost(session, job_id, stage_name)
                )
            except Exception:
                if outcome.carry_on:
                    raise
                # The submission has ended, so the failure handler would
                # neither fail it nor release its reserve: go on to the
                # settlement, which ends the reserve.
                log.warning(
                    "path_stage_cost_not_accounted", stage=stage_name, exc_info=True
                )
            if not outcome.carry_on:
                log.info(
                    "path_ended_by_stage",
                    status=outcome.terminal_status,
                    reason_code=outcome.reason_code,
                )
                # No re-queue here (Billing, 19.12, option B): a re-entry of a
                # refused or mismatched submission ends at its door and
                # settles nothing (finding 4). The reserve stays active until
                # the stale-reserve release, and nothing is charged (S3).
                if not await _settle_completed(session, port, context):
                    _given_up(
                        context,
                        step="settle",
                        retries=0,
                        job_try=job_try,
                        ended_as=outcome.terminal_status,
                    )
                return

        # ── The result, then the finish ──
        # A run re-entered after its last stage starts the finish where the
        # first run stopped: from ``reviewing`` it builds the result again (no
        # model is asked — the stages are behind it).
        if entered_as not in _RESULT_UNDER_WAY:
            await hw_repo.update_status(submission_id, "reviewing")
        if stages_behind:
            # Also on a re-entry with every stage behind it: ``reviewing`` is not
            # an attempt yet, so the same work could be reviewed for pay since.
            await note_paid_elsewhere(session, submission_id, config=config)
        await session.commit()
        builder = get_result_builder(choice.key.task_type)
        build_context = BuildContext(
            session=session,
            session_factory=ctx["session_factory"],
            submission=submission,
            submission_text=submission_text,
            review_language=language,
            redis=ctx.get("redis"),
        )
        if builder is not None:
            built = await builder.build(build_context)
            await hw_repo.store_review_result(
                submission_id,
                result=built.structure.model_dump(mode="json"),
                review_markdown=built.markdown,
                score=built.score,
            )
            # ── Who wrote it (task 13): the evaluator's version, with the review ──
            await _record_evaluator_version(
                hw_repo, submission_id, choice, config, log=log
            )
            await _mark_replies_answered(session, submission)
            # Committed with the review: from here on the checkpoint's count
            # is the settlement's (P5) — no stage runs after the result.
            checkpoint = checkpoint.model_copy(update={"retries": 0})
            await save_checkpoint(session, job_id, checkpoint, current_stage=None)
        again, given = await _deliver_and_settle(
            session,
            hw_repo,
            port,
            context,
            submission=submission,
            student=student,
            tenant=tenant,
            deliver=True,
            completed=False,
            job_id=job_id,
            checkpoint=checkpoint,
            retried=_settle_retries(entered_as, checkpoint, job_try),
            job_try=job_try,
            log=log,
        )
        if builder is not None and given:
            await _after_delivery(builder, build_context, log=log)
        if again is not None:
            raise again
    finally:
        if file_path is not None and file_path.exists():
            file_path.unlink()


async def _repeat_unchanged(
    session: AsyncSession,
    hw_repo: HomeworkRepository,
    port: FundsPort,
    context: SubmissionContext,
    *,
    submission: HomeworkSubmission,
    student: Student | None,
    tenant: Tenant | None,
    entered_as: str,
    config: PathConfig,
    job_id: uuid.UUID,
    resumed: PathCheckpoint | None,
    job_try: int,
    log: Any,
) -> bool:
    """Give unchanged work its earlier review, and finish; ``False`` otherwise.

    :func:`~course_supporter.homework.attempt_dedup.repeat_unchanged_review`
    flushes the copy, its answers to the replies and the receipt;
    ``reviewing`` and the replies' marks (:func:`_mark_replies_answered`) are
    committed with them, then the revision finishes as a reviewed one does,
    with the same re-queue of a finish that raised (:func:`_deliver_and_settle`,
    ultrareview of #779, 2). On a first run there is nothing to settle: the
    funds port was not asked yet. A continuation, or a job ARQ runs again, may
    hold the reserve of an earlier run, which goes back whole
    (:func:`_settle_completed`).
    A run re-entered after that commit starts the finish where the first run
    stopped, as the body's own finish does (:data:`_RESULT_UNDER_WAY`); one
    re-entered after ``completed`` is the entry's of :func:`_run_path`. No
    stage runs, the funds port is not asked, and the builder's follow-up does
    not run: it follows up a review it built, and this one it did not.

    Raises:
        arq.Retry: the finish raised and is asked again.
    """
    repeated = await repeat_unchanged_review(
        session,
        submission.id,
        config=config,
        promised=submission.copy_of_submission_id,
    )
    if repeated is None:
        return False
    if entered_as not in _RESULT_UNDER_WAY:
        await hw_repo.update_status(submission.id, "reviewing")
    await _mark_replies_answered(session, submission)
    await session.commit()
    log.info("path_repeated_unchanged_review", dedup_of=repeated)
    again, _given = await _deliver_and_settle(
        session,
        hw_repo,
        port,
        context,
        submission=submission,
        student=student,
        tenant=tenant,
        deliver=True,
        completed=False,
        settle=resumed is not None or job_try > 1,
        job_id=job_id,
        checkpoint=resumed,
        retried=_settle_retries(entered_as, resumed, job_try),
        job_try=job_try,
        log=log,
    )
    if again is not None:
        raise again
    return True


async def _mark_replies_answered(
    session: AsyncSession, submission: HomeworkSubmission
) -> None:
    """Mark the replies this review answered, in the commit of its result.

    The stages keep their answers to the student's replies with the
    checkpoint, and so before the result; the mark that a reply is answered
    waits for the result, flushed here and committed with it (M-47,
    finding 13). A run that fails between the two leaves the replies pending,
    and the next review answers them; a review run again keeps its marks.
    """
    await SqlRemarkCommentRepository(session).mark_answered_by(
        tenant_id=submission.tenant_id, submission_id=submission.id
    )


async def _record_evaluator_version(
    hw_repo: HomeworkRepository,
    submission_id: uuid.UUID,
    choice: PathChoice,
    config: PathConfig,
    *,
    log: Any,
) -> None:
    """Name in the receipt the evaluator that wrote the review; never fail it.

    The version of the evaluator of the revision's type
    (:func:`~course_supporter.homework.evaluator_version.evaluator_version`;
    ``None`` for a type no model reviews), flushed with the review for the
    caller to commit. A version that cannot be read (logged) is not written:
    the review stands, and a receipt that names no evaluator is the source of
    no copy.
    """
    try:
        version = evaluator_version(choice.key.task_type, config)
    except Exception:
        log.warning("path_evaluator_version_failed", exc_info=True)
        return
    await hw_repo.store_evaluator_version(submission_id, evaluator_version=version)


async def _student_and_tenant(
    session: AsyncSession, submission: HomeworkSubmission
) -> tuple[Student | None, Tenant | None]:
    from course_supporter.storage.orm import Tenant
    from course_supporter.storage.student_repository import StudentRepository

    student = await StudentRepository(session).get_by_id(submission.student_id)
    tenant = await session.get(Tenant, submission.tenant_id)
    return student, tenant


@dataclass(frozen=True, slots=True)
class DoorLanguages:
    """The languages the doors read one submission in.

    Attributes:
        task: The submission's task, or ``None`` when it is gone.
        review: The code of the language the review is written in, if any.
        verify: The languages Stage 1 verifies the work's text against: the
            course's, then the review's, each once.
    """

    task: AuthoredDocument | None
    review: str | None
    verify: list[str]


async def door_languages(
    session: AsyncSession, submission: HomeworkSubmission
) -> DoorLanguages:
    """The languages of the doors (:func:`_open_the_doors`): reads, never writes.

    Public so a reader of production — ``scripts/record_evaluation_input.py`` —
    opens the doors with the code the body opens them with.
    """
    from course_supporter.language import resolve_review_language
    from course_supporter.storage.authored_document_repository import (
        AuthoredDocumentRepository,
    )
    from course_supporter.storage.student_repository import StudentRepository

    student = await StudentRepository(session).get_by_id(submission.student_id)
    task_doc = await AuthoredDocumentRepository(session).get_by_id(
        submission.authored_document_id
    )
    review_language = resolve_review_language(
        explicit=submission.response_language,
        preferred=student.preferred_language if student else None,
        course=task_doc.language if task_doc is not None else None,
    )
    course_language = task_doc.language if task_doc is not None else None
    verify = [
        code for code in dict.fromkeys([course_language, review_language.code]) if code
    ]
    return DoorLanguages(task=task_doc, review=review_language.code, verify=verify)


def read_text_work(
    *,
    filename: str,
    file_bytes: bytes,
    languages: list[str],
    note_flags: tuple[ScreenFlag, ...],
) -> DoorReading:
    """The doors of a file or an archive — every type but a test and a project.

    Stage 1 and the assembly of the work, file by file (:func:`_open_the_doors`).
    Pure: reads the bytes it is given and writes nothing. Public so a reader of
    production — ``scripts/record_evaluation_input.py`` — reads a submission
    with the code the body reads it with.

    Raises:
        SecurityRejectedError: The doors refuse the work; the body records the
            refusal, a reader only reports it.
    """
    from course_supporter.homework.doors import (
        assemble_submission_work,
        extract_document_text,
    )
    from course_supporter.normalizer.classify import denylist_prefix
    from course_supporter.security.stage1 import run_stage1

    stage1_result = run_stage1(
        filename=filename,
        content=file_bytes,
        context="homework",
        languages=languages,
        archive_skip_matcher=denylist_prefix,
        document_extractor=extract_document_text,
    )
    text, not_opened, files = assemble_submission_work(
        stage1_result, file_bytes=file_bytes, filename=filename
    )
    return DoorReading(
        text=text,
        not_opened=not_opened,
        recovered_encoding=stage1_result.recovered_encoding,
        flags=(*stage1_result.flags, *note_flags),
        files=files,
    )


async def _open_the_doors(
    session: AsyncSession,
    s3: S3Client,
    hw_repo: HomeworkRepository,
    submission: HomeworkSubmission,
    *,
    job_id: uuid.UUID,
    log: Any,
) -> tuple[Path | None, DoorReading | None, str | None]:
    """Read what can be read, for free, and refuse what cannot be.

    The same three functions today's Mentor calls — the archive/single-file
    Stage 1, the text budget, the project normalizer — and the same two shapes
    of refusal. Deliberately NOT shared with today's body: sharing would mean
    editing it, and it is not to be touched while it serves production
    (``DD-SP-AM`` records the same choice for the ladders). The read-only
    parts — :func:`door_languages` and :func:`read_text_work` — are public, so
    a reader of production opens the doors with the same code.

    What was read is kept whole (task 11, decision 9): the text, what was
    not opened, how a single file was read, and what the signal screen noticed
    in the files, their names and the student's comment -- the same reading
    today's Mentor carries to Stage 2 and the trace.

    Two refusals are the new path's own (project chain K6): a project with no
    new or changed text file against its base -- nothing of the student's to
    review -- is refused here, before the first paid step, with the code
    ``no_changes``; when the student did add or change files but the doors
    could read none of them (binary files, an encoding not established, a
    document that would not open), with the code ``no_readable_changes`` and
    the list of those files. Today's Mentor refuses neither.

    Returns ``(temp file, reading, language)``; a ``None`` reading means the
    doors refused and already wrote why.
    """
    from course_supporter.homework.doors import (
        persist_door_refusal,
        screen_student_note,
    )
    from course_supporter.homework.project_submission import (
        NO_CHANGES,
        NO_READABLE_CHANGES,
        persist_no_changes,
        persist_no_readable_changes,
        process_project_submission,
    )
    from course_supporter.security.exceptions import SecurityRejectedError

    s3_key = s3.extract_key(submission.file_url)
    if s3_key is None:
        msg = f"Cannot extract S3 key from {submission.file_url}"
        raise ValueError(msg)
    file_path = await s3.download_file(s3_key)

    languages = await door_languages(session, submission)
    task_doc = languages.task

    try:
        note_flags = screen_student_note(submission.student_note)
    except SecurityRejectedError as exc:
        await persist_door_refusal(session, hw_repo, submission.id, exc)
        log.warning("path_door_refused", category=exc.category.value)
        return file_path, None, languages.review

    file_bytes = file_path.read_bytes()
    if task_doc is not None and task_doc.task_type == AssignmentType.TEST.value:
        # A test is answered with a structure, not a file to read (task 07,
        # decisions 6 and 7): the core stored its canonical answers as JSON,
        # checked against the test at the door, and the result builder reads
        # them. Stage 1 has nothing to open in them.
        return (
            file_path,
            DoorReading(text=file_bytes.decode("utf-8"), flags=note_flags),
            languages.review,
        )

    if task_doc is not None and task_doc.task_type == AssignmentType.PROJECT.value:
        project = await process_project_submission(
            session=session,
            s3=s3,
            hw_repo=hw_repo,
            submission=submission,
            sid=submission.id,
            jid=job_id,
            file_bytes=file_bytes,
            raw_key=s3_key,
            languages=languages.verify,
            base_corpus=True,
        )
        if project is None:
            return file_path, None, languages.review
        if not project.files:
            # Project chain K6: no new or changed text file against the base —
            # nothing of the student's to review. Refused HERE, the first place
            # the student's files are known on this path and the last before
            # anything is paid for: before the attempt ledger, the funds port's
            # reserve and the first model stage (safety). Stored as the door's
            # oversize refusal is, so it is no attempt either. Here and not in
            # the project door itself: that door is today's Mentor's too.
            # Changes there were, but none the doors could read: a refusal of
            # its own, naming those files, not "no changes".
            if project.unread_changes:
                await persist_no_readable_changes(
                    session, hw_repo, submission.id, project.unread_changes
                )
                log.warning("path_door_refused", category=NO_READABLE_CHANGES)
            else:
                await persist_no_changes(session, hw_repo, submission.id)
                log.warning("path_door_refused", category=NO_CHANGES)
            return file_path, None, languages.review
        return (
            file_path,
            replace(project, flags=(*project.flags, *note_flags)),
            languages.review,
        )

    try:
        reading = read_text_work(
            filename=submission.original_filename or file_path.name,
            file_bytes=file_bytes,
            languages=languages.verify,
            note_flags=note_flags,
        )
    except SecurityRejectedError as exc:
        await persist_door_refusal(session, hw_repo, submission.id, exc)
        log.warning("path_door_refused", category=exc.category.value)
        return file_path, None, languages.review
    return file_path, reading, languages.review


async def _run_stage(
    session: AsyncSession,
    router: StageRouter,
    *,
    session_factory: async_sessionmaker[AsyncSession],
    arq: ArqRedis | None,
    earlier_work: EarlierWorkSource | None,
    submission: HomeworkSubmission,
    reading: DoorReading,
    language: str | None,
    choice: PathChoice,
    config: PathConfig,
    stage_name: str,
) -> StageOutcome:
    """Resolve the name to an executor and hand it the stage's description.

    ``earlier_work`` reads the student's earlier work for the evaluation of a
    repeated attempt (task 13, K4): the S3 client the doors downloaded this
    work with, behind the doors' own reading.
    """
    executor = get_stage_executor(stage_name)
    return await executor(
        StageContext(
            session=session,
            router=router,
            submission=submission,
            submission_text=reading.text,
            language=language,
            path_key=choice.key,
            stage_name=stage_name,
            stage=config.stages[stage_name],
            session_factory=session_factory,
            door=reading,
            work=reading.files,
            arq=arq,
            config=config,
            earlier_work=earlier_work,
        )
    )


async def _stage_cost(
    session: AsyncSession, job_id: uuid.UUID, stage_name: str
) -> float:
    """What this job actually paid for this stage, from the call register.

    Rows without a call carry a NULL cost and are skipped by the sum, so what
    comes back is the price of the calls that were made (KD5): exact sums and
    the estimates of failed attempts the provider may have billed; a call of
    unknown cost has no sum to add (BIL-C, agreed with the funds port left
    unchanged). The sum can be short without saying so when a register write
    was skipped — ``DD-SP-AN``. The register keeps NUMERIC; the port speaks in
    float.
    """
    from sqlalchemy import func, select

    from course_supporter.storage.orm import ExternalServiceCall

    stmt = select(func.coalesce(func.sum(ExternalServiceCall.cost_usd), 0)).where(
        ExternalServiceCall.job_id == job_id,
        ExternalServiceCall.action == stage_name,
    )
    result = await session.execute(stmt)
    total = result.scalar_one()
    # coalesce guarantees a number, but the column is nullable and the
    # type checker reads the column, not the SQL around it.
    return float(total or 0)


async def _stage_produced_nothing(
    session: AsyncSession,
    hw_repo: HomeworkRepository,
    port: FundsPort,
    context: SubmissionContext,
    *,
    submission_id: uuid.UUID,
    job_id: uuid.UUID,
    checkpoint: PathCheckpoint,
    stage_name: str,
    stop: LadderStop,
    job_try: int,
    log: Any,
) -> None:
    """A stage ended without a result. What that means depends on WHY.

    Three endings, three reactions, and the difference is read from the
    ladder's own answer rather than from its message (:class:`LadderStop`):

    * the two ceilings — output and money — are held, not retried: the next
      attempt would meet the same limit with the same input, and what has to
      change is the configuration. The revision stays in ``received``, which the
      student reads as "being checked", and the run's checkpoint says where and
      why. The funds port is NOT told: the submission has not ended.
    * an ordinary exhaustion may pass, so the body re-queues itself — up to its
      own limit, counted in the checkpoint — by raising ``arq.Retry``, which the
      execution seam deliberately lets through as control flow rather than as a
      failure.
    * a retry budget spent is the end: ``failed`` with the reason code, which
      the surface reads as "not opened — send it again", and the port hears that
      the submission ended in failure.

    TWO budgets have to be spent for that last one, and the body watches both.
    Its own, counted in the checkpoint, is the one it chose. The queue's
    (``worker_max_tries``) is the one it lives in, and the body must never be
    the reason it runs out: on the FINAL queue attempt the seam turns a re-queue
    into a terminal ``failed`` on the JOB and re-raises — and a revision left
    ``received`` behind a failed job is reachable by no continuation (the
    orphan sweep sees only jobs in flight; the frozen-revision pass sees only
    the two ceilings and the revisions in ``awaiting_criteria``, and so do the
    entries a criteria list brings). So the body ends the submission ITSELF
    while it still can.

    Checking ``job_try`` rather than only comparing the two settings at startup
    is deliberate: the queue's attempts are also spent by things the path does
    not control — the seam's own missing-job policy, for one — so a limit that
    looks safe in the configuration can still be the last attempt in practice.
    """
    from arq import Retry

    from course_supporter.config import get_settings

    reason = FREEZE_REASON_FOR_LADDER_STOP[stop]
    held = checkpoint.frozen(stage_name, reason)

    if stop is not LadderStop.EXHAUSTED:
        await _hold_at_stage(
            session,
            hw_repo,
            submission_id,
            job_id,
            checkpoint,
            stage_name,
            reason,
            log=log,
        )
        return

    settings = get_settings()
    last_queue_attempt = job_try >= settings.worker_max_tries
    if checkpoint.retries < settings.submission_path_max_retries and not (
        last_queue_attempt
    ):
        await save_checkpoint(session, job_id, held.retried(), current_stage=stage_name)
        log.info(
            "path_retrying",
            stage=stage_name,
            retries=held.retries + 1,
            limit=settings.submission_path_max_retries,
        )
        raise Retry(defer=settings.submission_path_retry_defer_s)

    await save_checkpoint(session, job_id, held, current_stage=stage_name)
    await hw_repo.update_status(submission_id, "failed", error_message=reason.value)
    await session.commit()
    await port.release_remainder(context, SubmissionOutcome.FAILED)
    log.info(
        "path_gave_up",
        stage=stage_name,
        retries=checkpoint.retries,
        # Which budget ran out — the path's own, or the queue it lives in.
        last_queue_attempt=last_queue_attempt,
    )


async def _hold_at_stage(
    session: AsyncSession,
    hw_repo: HomeworkRepository,
    submission_id: uuid.UUID,
    job_id: uuid.UUID,
    checkpoint: PathCheckpoint,
    stage_name: str,
    reason: FreezeReason,
    *,
    log: Any,
) -> None:
    """Hold the revision at an unfinished stage, for ``reason``.

    One reaction for every hold between stages, whoever decided it — a ceiling
    the ladder met, or a stage that cannot run yet (``StageOutcome.freezes``).
    The funds port is not told: the submission has not ended. The checkpoint
    says where and why, which is what a continuation reads; the revision stays
    in ``received``, unless its hold has a status of its own
    (:data:`_HOLD_STATUS`) — written in the same transaction as the checkpoint,
    so neither is ever seen without the other.
    """
    held_status = _HOLD_STATUS.get(reason)
    if held_status is not None:
        await hw_repo.update_status(submission_id, held_status.value)
    held = checkpoint.frozen(stage_name, reason)
    await save_checkpoint(session, job_id, held, current_stage=stage_name)
    log.info("path_frozen", stage=stage_name, reason=reason.value)


async def _hold_for_funds(
    session: AsyncSession,
    hw_repo: HomeworkRepository,
    submission_id: uuid.UUID,
    job_id: uuid.UUID,
    checkpoint: PathCheckpoint,
    answer: Any,
    *,
    stages: Sequence[str],
    log: Any,
) -> None:
    """The port refused: hold the revision, having spent nothing.

    The hold is lifted by the continuation, not from here: the run of a new
    job writes ``received`` before it reads anything else
    (:func:`run_new_path_if_switched`), so the revision is always held from
    ``received`` — on the first refusal and on every one after a top-up that
    was not enough.

    The stage held at is the first unfinished one of ``stages``, the path's
    own list: the checkpoint's keys come back from JSONB in its order, not in
    the path's (M-47, finding 24).
    """
    held = checkpoint.frozen(
        checkpoint.first_unfinished(list(stages)) or "",
        FreezeReason.AWAITING_FUNDS,
    )
    await save_checkpoint(session, job_id, held, current_stage=None)
    await hw_repo.update_status(submission_id, "awaiting_funds")
    await session.commit()
    log.info(
        "path_held_for_funds",
        reason=answer.refusal_reason.value if answer.refusal_reason else None,
    )


async def _write_the_end(
    hw_repo: HomeworkRepository, submission_id: uuid.UUID, outcome: StageOutcome
) -> None:
    """Write the status a stage ended the submission in; the caller commits.

    Flushed only: the commit is the one of the checkpoint that marks the stage
    done, so neither is ever seen without the other.
    """
    if outcome.terminal_status is None:  # pragma: no cover — guarded by the type
        msg = "A stage that ends the path must name the status it ends it in"
        raise ValueError(msg)
    await hw_repo.update_status(
        submission_id, outcome.terminal_status, error_message=outcome.reason_code
    )


async def _finish(
    session: AsyncSession,
    hw_repo: HomeworkRepository,
    *,
    submission: HomeworkSubmission,
    student: Student | None,
    tenant: Tenant | None,
    completed: bool = False,
    progress: _FinishProgress | None = None,
    log: Any,
) -> None:
    """Complete the revision and deliver its result, with today's own code.

    The result is already stored when this runs: the body writes what the
    type's builder built, and a type without one has none, so the webhook
    builds from its own defaults. The delivery half is deliberately the same
    calls today's body makes: the external contract is not this task's to move.

    ``completed`` — the revision is already complete (a run re-entered after
    it was), so only the delivery is left.

    ``progress`` hears that ``completed`` is committed — a failure before it
    leaves no review given (M-51, 1) — and, before the status that records
    it, that the caller's webhook took the ``reviewed`` event: a failure after
    that point must not re-queue the delivery and send the event twice
    (M-49, a).
    """
    from course_supporter.homework.webhook import (
        build_reviewed_payload,
        deliver_webhook,
        resolve_webhook_url,
    )

    if not completed:
        await hw_repo.update_status(submission.id, "completed")
        await session.commit()
        if progress is not None:
            progress.completed = True

    webhook_url = resolve_webhook_url(submission, tenant)
    if webhook_url and student:
        await session.refresh(submission)
        delivered = await deliver_webhook(
            url=webhook_url,
            payload=build_reviewed_payload(submission, student),
            session=session,
        )
        if delivered:
            if progress is not None:
                progress.reviewed = True
            await hw_repo.update_status(submission.id, "delivered")
    await session.commit()
    log.info("path_finished")


async def _after_delivery(
    builder: ResultBuilder, context: BuildContext, *, log: Any
) -> None:
    """Let the builder follow up; whatever it raises is logged, not raised.

    The revision is delivered by now. A follow-up that fails — a request for
    work that could not be made, say — must not turn a delivered review into a
    failed submission (pre-flight 7.4).
    """
    try:
        await builder.after_delivery(context)
    except ValidationError as exc:
        log.warning(
            "path_after_delivery_failed",
            error=type(exc).__name__,
            problems=problems_without_values(exc),
        )
    except Exception:
        log.warning("path_after_delivery_failed", exc_info=True)


async def _fail_the_submission(
    session_factory: async_sessionmaker[AsyncSession],
    submission_id: uuid.UUID,
    exc: Exception,
    *,
    release: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """Fail the submission the way today's body does (task 07, decision 15).

    In a fresh session, the body's own having been rolled back: ``failed`` with
    a short code — the builder's when it refused, :data:`PATH_FAILED` otherwise
    — and, when the submission reached ``failed`` here, the ``failed`` event
    for a webhook caller. A submission already at the end of its road is left
    as it is: a review that is complete or delivered (the student has it; a
    later step that raised does not take it back — M-47, finding 3), or one
    whose status has no edge to ``failed``. A webhook error never hides the
    failure. The caller re-raises, so the seam fails the job
    (``api/tasks.py``, the contract of today's body).

    ``release`` gives back the reserve, at once and not at the nightly release
    of hanging reserves (BIL-E): a failure is charged nothing. Only of a
    submission that did fail here: a review that was already complete keeps its
    reserve for its settlement (M-47, P5). It goes before the webhook, whose
    receiver may answer so slowly that ARQ's own term ends meanwhile.
    """
    code = exc.code if isinstance(exc, ResultNotBuiltError) else PATH_FAILED
    log = logger.bind(submission_id=str(submission_id), code=code)
    if isinstance(exc, ValidationError):
        # Never ``str(exc)``: pydantic puts the value of every field that
        # failed into it, and for a stored review that is the Mentor's words
        # about the student's work.
        log.error(
            "path_failed",
            error=type(exc).__name__,
            problems=problems_without_values(exc),
        )
    else:
        log.error("path_failed", error=f"{type(exc).__name__}: {exc}")
    async with session_factory() as session:
        hw_repo = HomeworkRepository(session)
        current = await hw_repo.get_by_id(submission_id)
        if current is not None and current.status in _REVIEW_GIVEN:
            log.warning("path_failed_status_skipped", status=current.status)
            return
        try:
            await hw_repo.update_status(submission_id, "failed", error_message=code)
        except ValueError as status_exc:
            log.warning("path_failed_status_skipped", reason=str(status_exc))
            return
        await session.commit()
        if release is not None:
            await release()
        try:
            await _notify_failed(session, submission_id, reason=code)
        except Exception:
            log.warning("path_failed_webhook_skipped", exc_info=True)


async def _notify_failed(
    session: AsyncSession, submission_id: uuid.UUID, *, reason: str
) -> None:
    """The ``failed`` event, when the submission has a webhook to hear it."""
    from course_supporter.homework.webhook import (
        build_failed_payload,
        deliver_webhook,
        resolve_webhook_url,
    )

    submission = await HomeworkRepository(session).get_by_id(submission_id)
    if submission is None:
        return
    student, tenant = await _student_and_tenant(session, submission)
    webhook_url = resolve_webhook_url(submission, tenant)
    if not webhook_url or student is None:
        return
    await deliver_webhook(
        url=webhook_url,
        payload=build_failed_payload(submission, student, reason=reason),
        session=session,
    )
    await session.commit()
