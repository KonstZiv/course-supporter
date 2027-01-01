"""The student asks for the Mentor's answer to a reply now (M-74).

Purpose:
    A reply is answered by the check of the student's next submission (task
    12a). While ``reply_answers_enabled`` is on, the student may have it
    answered at once instead, on the same work, for units: this module is the
    press of that button and what the portal is shown about it. The answer
    itself is a job (``homework/reply_answering.py``), its money is
    ``billing/reply_answers.py``.

The press, in order:
    1. No review of this student that takes replies, or no reply of theirs on
       it — the read path's one 404.
    2. The reply is answered already — nothing is started
       (:attr:`AnswerState.ANSWERED`); it is being answered — nothing more is
       started or charged (:attr:`AnswerState.ANSWERING`).
    3. The review is not the one replies go to: ``not_latest_review``, the
       reply's own rule (``homework/reply_core.py``); the review has given all
       the answers it gives at once: ``answer_limit_reached``.
    4. The units (:func:`~course_supporter.billing.reply_answers.agree`).
       What a lost job about the reply still held is returned first.
    5. The job and its reserve, committed together, then the queue.

    The submission's replies are locked from the first read to that commit. Two
    presses go one after the other, and the second finds the first's job. A new
    submission sent meanwhile is either seen here (3), or its check waits at
    that lock and then finds the job (``reply_screen.screen_replies``): one of
    the two answers the reply, never both.

    In every refusal the reply stays where it was, for the next check.

Interface:
    :func:`press` — the button; :func:`read_answer_now` — the price, the units
    and the state of every reply.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Final

import structlog
from fastapi import HTTPException

from course_supporter.billing import reply_answers
from course_supporter.billing.quotes import UnitsRefusedError
from course_supporter.config import get_settings
from course_supporter.enqueue import dispatch_reply_answer
from course_supporter.homework.feedback_core import SUBMISSION_NOT_FOUND
from course_supporter.homework.reply_core import (
    ReplyRefusal,
    ReviewOfStudent,
    attempts_of_review,
    review_of,
)
from course_supporter.jobs import JOB_SUBJECT_TYPE, JobType
from course_supporter.remark_kinds import WORK_ITEM_ID, CommentAuthor
from course_supporter.storage.job_repository import IN_FLIGHT_STATUSES, JobRepository
from course_supporter.storage.reply_answer_jobs import ReplyAnswerJobs, is_lost

if TYPE_CHECKING:
    from arq.connections import ArqRedis
    from sqlalchemy.ext.asyncio import AsyncSession

    from course_supporter.homework.path_config import PathConfig
    from course_supporter.homework.remark_comments import (
        CommentRecord,
        RemarkCommentRepository,
    )
    from course_supporter.storage.orm import HomeworkSubmission, Job

logger = structlog.get_logger(__name__)

ANSWER_LIMIT_REACHED: Final = "answer_limit_reached"
"""The code of a refusal: the review gives no more answers at once."""

ANSWER_NOT_STARTED: Final = "answer_not_started"
"""The code of a 503: the queue took no job; nothing is charged."""


class AnswerState(StrEnum):
    """Where the answer to one reply stands."""

    NONE = "none"
    """Not asked for: the check of the next submission answers it."""

    ANSWERING = "answering"
    FAILED = "failed"
    """Asked for and not given; nothing was charged, and it may be asked again."""

    ANSWERED = "answered"
    """By an answer given at once or by a check."""


@dataclass(frozen=True, slots=True)
class AnswerNow:
    """What the button of one review shows.

    Attributes:
        available: Would a press be taken now, the units aside?
        price_units: The price of one answer; ``None`` — the author pays, or it
            cannot be told now.
        available_units: What the student can spend; ``None`` — the author pays.
        charging_enabled: Is the payer charged at all?
        free_left: How many answers of this review are still free.
    """

    available: bool = False
    price_units: int | None = None
    available_units: int | None = None
    charging_enabled: bool = False
    free_left: int = 0


@dataclass(frozen=True, slots=True)
class AnswersRead:
    """The button of a review and the state of each reply shown with it."""

    answer_now: AnswerNow = field(default_factory=AnswerNow)
    states: dict[uuid.UUID, AnswerState] = field(default_factory=dict)


def answers_enabled() -> bool:
    """Is the answer at once switched on?"""
    return get_settings().reply_answers_enabled


async def press(
    session: AsyncSession,
    arq: ArqRedis,
    *,
    submission: HomeworkSubmission | None,
    student_id: uuid.UUID,
    comment_id: uuid.UUID,
    shown_price_units: int | None,
    comments: RemarkCommentRepository,
    config: PathConfig | None = None,
) -> AnswerState:
    """Start the answer to the reply ``comment_id``, once (module docstring).

    Commits the job, then hands it to the queue.

    Args:
        submission: As the door resolved it under its own access filter.
        shown_price_units: The price the student saw on the button.

    Returns:
        ``ANSWERING`` or ``ANSWERED``.

    Raises:
        HTTPException: 404, 422 (see the module), 503 — the queue took no job.
        UnitsRefusedError: Not enough units.
        AnswerPriceChangedError: The price is not the one shown.
    """
    if submission is not None:
        await comments.lock_replies(submission.id)
    review = await review_of(
        session, submission=submission, student_id=student_id, config=config
    )
    reply = await _reply_of(review, comment_id, comments)
    if reply.answered_in_submission_id is not None:
        return AnswerState.ANSWERED
    jobs = ReplyAnswerJobs(session)
    last = (await jobs.latest_of([reply.id])).get(reply.id)
    if _state(last) is AnswerState.ANSWERING:
        return AnswerState.ANSWERING
    if not review.accepting:
        raise _refusal(ReplyRefusal.NOT_LATEST_REVIEW.value)
    settings = get_settings()
    given = await jobs.count_for_review(
        await attempts_of_review(session, review.submission)
    )
    if given >= settings.reply_answers_max_per_review:
        raise _refusal(ANSWER_LIMIT_REACHED, max=settings.reply_answers_max_per_review)

    repository = JobRepository(session)
    if last is not None:
        # Before the units are counted: a lost job may still hold them.
        await _end(repository, last)
        await reply_answers.release(session, last.id)
    free = given < settings.reply_answers_free_per_review
    try:
        agreed = (
            None
            if free
            else await reply_answers.agree(
                session,
                review.submission,
                shown_price_units=shown_price_units,
                config=config,
            )
        )
    except (UnitsRefusedError, reply_answers.AnswerPriceChangedError):
        if last is not None:  # it is over whatever becomes of this press
            await session.commit()
        raise
    job = await repository.create(
        tenant_id=review.submission.tenant_id,
        job_type=JobType.REPLY_ANSWER,
        subject_type=JOB_SUBJECT_TYPE[JobType.REPLY_ANSWER],
        subject_id=reply.id,
        input_params={
            "submission_id": str(review.submission.id),
            "free": free,
            "price_units": agreed.price_units if agreed is not None else None,
            "e_usd": str(agreed.e_usd) if agreed is not None else None,
        },
    )
    if agreed is not None:
        await reply_answers.hold(session, agreed, job_id=job.id)
    await session.commit()
    await _send(session, arq, job_id=job.id, reply_id=reply.id)
    return AnswerState.ANSWERING


async def read_answer_now(
    session: AsyncSession,
    *,
    submission: HomeworkSubmission | None,
    student_id: uuid.UUID,
    replies: Iterable[CommentRecord],
    config: PathConfig | None = None,
) -> AnswersRead:
    """The button of the review and the state of ``replies``; reads only.

    While the answers are off there is no button, and a reply is answered or
    not: neither the jobs nor the money are read.
    """
    written = [r for r in replies if r.author is CommentAuthor.STUDENT]
    if not answers_enabled():
        return AnswersRead(states={r.id: _state_of(r, None) for r in written})
    jobs = ReplyAnswerJobs(session)
    latest = await jobs.latest_of([r.id for r in written])
    states = {r.id: _state_of(r, latest.get(r.id)) for r in written}
    try:
        review = await review_of(
            session, submission=submission, student_id=student_id, config=config
        )
    except HTTPException:  # a type that takes no replies
        return AnswersRead(states=states)
    settings = get_settings()
    given = await jobs.count_for_review(
        await attempts_of_review(session, review.submission)
    )
    free_left = max(0, settings.reply_answers_free_per_review - given)
    quote = await reply_answers.answer_price(session, review.submission, config=config)
    # A price that cannot be told stops only the student who would pay it.
    priced = (
        free_left > 0
        or not quote.charging_enabled
        or quote.paid_by == "author"
        or quote.price_units is not None
    )
    return AnswersRead(
        answer_now=AnswerNow(
            available=review.accepting
            and bool(review.facts.items)
            and given < settings.reply_answers_max_per_review
            and priced,
            price_units=quote.price_units,
            available_units=quote.available_units,
            charging_enabled=quote.charging_enabled,
            free_left=free_left,
        ),
        states=states,
    )


async def _reply_of(
    review: ReviewOfStudent, comment_id: uuid.UUID, comments: RemarkCommentRepository
) -> CommentRecord:
    """The student's reply to this very review, or the read path's 404."""
    if review.scope is not None:
        thread = await comments.thread(
            review.scope, (*review.facts.items, WORK_ITEM_ID)
        )
        for comment in thread:
            if (
                comment.id == comment_id
                and comment.author is CommentAuthor.STUDENT
                and comment.submission_id == review.submission.id
            ):
                return comment
    raise HTTPException(status_code=404, detail=SUBMISSION_NOT_FOUND)


def _state_of(reply: CommentRecord, last: Job | None) -> AnswerState:
    if reply.answered_in_submission_id is not None:
        return AnswerState.ANSWERED
    return _state(last)


def _state(last: Job | None) -> AnswerState:
    """The state of a reply without an answer, by the last job about it.

    A job that ended ``complete`` answered it; the reply without an answer then
    lost it with the review that gave it, and is as one never asked about.
    """
    if last is None or last.status == "complete":
        return AnswerState.NONE
    if last.status in IN_FLIGHT_STATUSES and not is_lost(last, datetime.now(UTC)):
        return AnswerState.ANSWERING
    return AnswerState.FAILED


async def _end(repository: JobRepository, last: Job) -> None:
    """End a lost job for good, so that the queue can never run it."""
    if last.status in IN_FLIGHT_STATUSES:
        await repository.update_status(
            last.id, "failed", error_message="lost: nothing worked on it any more"
        )


async def _send(
    session: AsyncSession, arq: ArqRedis, *, job_id: uuid.UUID, reply_id: uuid.UUID
) -> None:
    """Hand the job to the queue; one it refused is ended, and its units return."""
    try:
        await dispatch_reply_answer(
            redis=arq, session=session, job_id=job_id, reply_id=reply_id
        )
    except Exception as exc:
        logger.error(
            "reply_answer_not_sent",
            job_id=str(job_id),
            comment_id=str(reply_id),
            exc_info=True,
        )
        await session.rollback()
        await JobRepository(session).update_status(
            job_id, "failed", error_message="the queue took no job"
        )
        await reply_answers.release(session, job_id)
        await session.commit()
        raise HTTPException(
            status_code=503, detail={"code": ANSWER_NOT_STARTED, "details": {}}
        ) from exc


def _refusal(code: str, **details: int) -> HTTPException:
    """A 422 in the form of the reply's own refusals: ``{code, details}``."""
    return HTTPException(status_code=422, detail={"code": code, "details": details})
