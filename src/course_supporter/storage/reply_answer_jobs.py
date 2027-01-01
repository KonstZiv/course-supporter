"""The jobs that answer a student's reply at once, as the database sees them (M-74).

Purpose:
    A reply is being answered while a job of the kind ``reply_answer`` about it
    is in flight; ``uq_jobs_subject_in_flight`` allows one at a time. Nothing
    else says so: no flag stands on the reply, so none can outlive its job. The
    press, the read of the threads, the check of the next submission and the
    job itself ask here, and so mean the same by "being answered".

A lost job:
    A worker killed at its work leaves its job ``active``, and a process that
    died between the commit and the queue leaves it ``queued`` with no place in
    the queue. Nothing would ever end such a job in time: the queue holds a
    killed worker's job for as long as any homework job may run (six hours). So
    a job in flight counts as LOST — the reply reads as failed, may be asked
    for again and is left to the next check — once it has been

    * ``active`` for longer than :data:`LOST_ACTIVE_AFTER`: the job stops itself
      sooner (``workers/reply_answer.py``);
    * ``queued`` without a place in the queue for longer than
      :data:`LOST_UNSENT_AFTER`;
    * ``queued`` for longer than :data:`LOST_QUEUED_AFTER`.

    Losing a job is a reading, not a write. The next press ends it for good
    (``failed``), and the seam then skips it, should the queue ever run it. One
    that comes to its end after all gives no answer
    (:meth:`ReplyAnswerJobs.still_answers`): its units may be back already, and a
    check may have taken the reply.

Interface:
    :func:`being_answered` — the condition "a job that is not lost is about this
    reply", for a query over ``remark_comments``.
    :func:`is_lost` — the same rule for a job already read.
    :class:`ReplyAnswerJobs` — the jobs of a reply and of a review.
    :func:`about_submission` — the jobs of a student's work for a cost report:
    its checks and the answers to the replies on its review.

The clock is the database's in the query and the caller's in :func:`is_lost`;
the limits are minutes, not the difference between the two.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Final

from sqlalchemy import ColumnElement, and_, case, exists, func, or_, select
from sqlalchemy.orm import aliased

from course_supporter.jobs import JOB_SUBJECT_TYPE, JobType
from course_supporter.storage.job_repository import IN_FLIGHT_STATUSES
from course_supporter.storage.orm import HomeworkSubmission, Job, RemarkComment

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import InstrumentedAttribute

ANSWER_TIME_LIMIT: Final = timedelta(minutes=5)
"""The longest a job works on one answer: it then fails by itself."""

LOST_ACTIVE_AFTER: Final = ANSWER_TIME_LIMIT + timedelta(minutes=1)
"""An active job older than this has no worker behind it."""

LOST_UNSENT_AFTER: Final = timedelta(minutes=1)
"""A queued job without a place in the queue for this long was never sent."""

LOST_QUEUED_AFTER: Final = timedelta(hours=2)
"""A queued job this old: its place in the queue is gone. Longer than a queue of
forty checks of three minutes takes."""

_KIND: Final = JobType.REPLY_ANSWER.value
_SUBJECT: Final = JOB_SUBJECT_TYPE[JobType.REPLY_ANSWER]


def _answers(
    reply_id: InstrumentedAttribute[uuid.UUID] | ColumnElement[uuid.UUID],
) -> ColumnElement[bool]:
    """Is the job one that answers the reply?"""
    return and_(
        Job.job_type == _KIND,
        Job.subject_type == _SUBJECT,
        Job.subject_id == reply_id,
        Job.deleted_at.is_(None),
    )


def being_answered() -> ColumnElement[bool]:
    """Is a job that is not lost answering this row of ``remark_comments`` now?"""
    now = func.now()
    return exists(
        select(Job.id).where(
            _answers(RemarkComment.id),
            or_(
                and_(
                    Job.status == "active",
                    Job.started_at > now - LOST_ACTIVE_AFTER,
                ),
                and_(
                    Job.status == "queued",
                    Job.queued_at > now - LOST_QUEUED_AFTER,
                    or_(
                        Job.arq_job_id.is_not(None),
                        Job.queued_at > now - LOST_UNSENT_AFTER,
                    ),
                ),
            ),
        )
    )


def about_submission() -> ColumnElement[bool]:
    """Join condition: the submission a row of ``jobs`` is about.

    Its checks — the first job and every continuation — and the answers given
    at once to the replies on its review. An equality on the submission's id,
    so a report over all jobs joins by it as before.
    """
    return HomeworkSubmission.id == case(
        (
            Job.subject_type == JOB_SUBJECT_TYPE[JobType.HOMEWORK_PROCESSING],
            Job.subject_id,
        ),
        (
            Job.subject_type == _SUBJECT,
            select(RemarkComment.submission_id)
            .where(RemarkComment.id == Job.subject_id)
            .correlate(Job)
            .scalar_subquery(),
        ),
    )


def is_lost(job: Job, now: datetime) -> bool:
    """Is ``job``, in flight by its status, one that nothing works on?"""
    if job.status == "active":
        return job.started_at is None or job.started_at <= now - LOST_ACTIVE_AFTER
    if job.queued_at <= now - LOST_QUEUED_AFTER:
        return True
    return job.arq_job_id is None and job.queued_at <= now - LOST_UNSENT_AFTER


class ReplyAnswerJobs:
    """Reads of the jobs of the kind ``reply_answer``."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def latest_of(self, reply_ids: Collection[uuid.UUID]) -> dict[uuid.UUID, Job]:
        """The last job about each reply; a reply nobody asked about has none.

        Read afresh: a job another transaction ended is not taken from the
        session's memory.
        """
        if not reply_ids:
            return {}
        jobs = await self._session.scalars(
            select(Job)
            .where(
                Job.job_type == _KIND,
                Job.subject_type == _SUBJECT,
                Job.subject_id.in_(reply_ids),
                Job.deleted_at.is_(None),
            )
            .order_by(Job.queued_at, Job.id)
            .execution_options(populate_existing=True)
        )
        # The later one replaces the earlier.
        return {job.subject_id: job for job in jobs if job.subject_id is not None}

    async def count_for_review(self, submission_ids: Collection[uuid.UUID]) -> int:
        """How many answers the review of ``submission_ids`` gave or is giving.

        ``submission_ids`` — the attempts that show the one review: the judged
        one and its copies (``homework/reply_core.attempts_of_review``).

        Its replies answered at once — the Mentor's comment under them is of
        this very review and says whether the remark was wrong, as no answer of
        a check does — and those being answered. A job that failed gave nothing
        and is not counted, nor is a lost one.
        """
        given = aliased(RemarkComment)
        count = await self._session.scalar(
            select(func.count())
            .select_from(RemarkComment)
            .where(
                RemarkComment.submission_id.in_(submission_ids),
                or_(
                    exists(
                        select(given.id).where(
                            given.parent_id == RemarkComment.id,
                            given.submission_id == RemarkComment.submission_id,
                            given.remark_was_wrong.is_not(None),
                        )
                    ),
                    being_answered(),
                ),
            )
        )
        return int(count or 0)

    async def still_answers(self, job_id: uuid.UUID, now: datetime) -> bool:
        """Is the job still the one to answer its reply: neither ended nor lost?

        Read afresh.
        """
        job = await self._session.scalar(
            select(Job)
            .where(Job.id == job_id)
            .execution_options(populate_existing=True)
        )
        return (
            job is not None
            and job.status in IN_FLIGHT_STATUSES
            and not is_lost(job, now)
        )
