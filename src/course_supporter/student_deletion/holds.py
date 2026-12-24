"""What stands in a deletion's way: idle submissions, checkouts under way.

* **Held submissions** — a review that waits (for units, for the task's
  criteria list, for a ceiling to be raised — frozen in ``received``) and has
  no job in flight. Nothing but a continuation would ever end it, and a
  continuation needs a live payer, so the deletion ends it itself
  (:func:`cancel_idle`, the operator's decision of 23.12, option A):
  ``rejected`` with :data:`CANCELLED_REASON`, its reserve released the way a
  failed review's is, nothing charged.
* **Stuck submissions** — in an intermediate status (``safety_ok``,
  ``sanity_ok``, ``reviewing``) with no job in flight and no change for
  :data:`STUCK_AFTER`: the worker died, and nothing will ever end them. They
  are cancelled the same way (the operator's decision of 24.12, option A). One
  that changed later refuses the deletion.
* **Open checkouts** — a payment page the student opened and no purchase
  answered (:func:`open_checkouts`). While one is fresh
  (:data:`CHECKOUT_WAIT`), a payment may still arrive, and it would arrive at a
  closed account.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from course_supporter.billing import charging
from course_supporter.billing.kinds import ActionKind
from course_supporter.cost_estimate.shadow import review_key
from course_supporter.jobs.job_type import JOB_SUBJECT_TYPE, JobType
from course_supporter.storage.homework_repository import HomeworkRepository
from course_supporter.storage.job_repository import IN_FLIGHT_STATUSES
from course_supporter.storage.orm import (
    BillingCheckout,
    HomeworkStatus,
    HomeworkSubmission,
    Job,
)

FINISHED_STATUSES: Final = frozenset(
    {
        HomeworkStatus.COMPLETED.value,
        HomeworkStatus.DELIVERED.value,
        HomeworkStatus.REJECTED.value,
        HomeworkStatus.MISMATCH.value,
        HomeworkStatus.FAILED.value,
    }
)
"""A submission in any other status refuses the deletion, unless it is idle:
those the run ends itself."""

HELD_STATUSES: Final = (
    HomeworkStatus.AWAITING_FUNDS.value,
    HomeworkStatus.AWAITING_CRITERIA.value,
    HomeworkStatus.RECEIVED.value,
)
"""The statuses a submission waits in; it is held when no job goes on with it."""

STUCK_AFTER: Final = timedelta(hours=1)
"""How long a submission in an intermediate status has not changed when nobody
goes on with it."""

CANCELLED_REASON: Final = "cancelled_account_deleted"
"""``error_message`` of an idle submission the deletion ended (``rejected``)."""

CHECKOUT_WAIT: Final = timedelta(hours=24)
"""How long a payment for an opened checkout may be on its way."""


@dataclass(frozen=True, slots=True)
class IdleSubmissions:
    """The unfinished submissions no job goes on with, oldest first."""

    held: list[uuid.UUID] = field(default_factory=list)
    stuck: list[uuid.UUID] = field(default_factory=list)

    @property
    def ids(self) -> list[uuid.UUID]:
        """Both: what the deletion cancels."""
        return [*self.held, *self.stuck]


async def idle_submissions(
    session: AsyncSession, student_id: uuid.UUID, now: datetime, *, lock: bool
) -> IdleSubmissions:
    """The student's held and stuck submissions (module docstring).

    ``lock`` keeps them idle until the transaction ends: a continuation links
    its new job to the submission's row (``create_homework_job``), so it has
    either done so before this read, and the job is seen, or waits — and its
    run then finds the submission ended and leaves it.
    """
    stmt = (
        select(
            HomeworkSubmission.id,
            HomeworkSubmission.job_id,
            HomeworkSubmission.status,
            HomeworkSubmission.updated_at,
        )
        .where(
            HomeworkSubmission.student_id == student_id,
            HomeworkSubmission.status.not_in(FINISHED_STATUSES),
            HomeworkSubmission.deleted_at.is_(None),
        )
        .order_by(HomeworkSubmission.created_at, HomeworkSubmission.id)
    )
    rows = (await session.execute(stmt.with_for_update() if lock else stmt)).all()
    ids = [row.id for row in rows]
    linked = [row.job_id for row in rows if row.job_id is not None]
    in_flight = (
        await session.execute(
            select(Job.id, Job.subject_id).where(
                Job.status.in_(IN_FLIGHT_STATUSES),
                Job.deleted_at.is_(None),
                or_(
                    (Job.subject_type == JOB_SUBJECT_TYPE[JobType.HOMEWORK_PROCESSING])
                    & Job.subject_id.in_(ids),
                    Job.id.in_(linked),
                ),
            )
        )
    ).all()
    jobs = {job.id for job in in_flight}
    subjects = {job.subject_id for job in in_flight}
    free = [r for r in rows if r.id not in subjects and r.job_id not in jobs]
    return IdleSubmissions(
        held=[r.id for r in free if r.status in HELD_STATUSES],
        stuck=[
            r.id
            for r in free
            if r.status not in HELD_STATUSES and now - r.updated_at >= STUCK_AFTER
        ],
    )


async def cancel_idle(
    session: AsyncSession, submission_ids: list[uuid.UUID], now: datetime
) -> None:
    """End the idle submissions: ``rejected``, their reserves released.

    Not ``failed``: that status leads back to ``received``, and a continuation
    that read the held submissions before the deletion would send the work of a
    deleted student to a review. ``rejected`` leads nowhere. The status table
    has one way to it, through ``received``: a hold goes there straight, a
    stuck submission through ``failed``.
    """
    repository = HomeworkRepository(session)
    for submission_id in submission_ids:
        submission = await repository.get_by_id(submission_id)
        status = submission.status if submission is not None else None
        if status not in HELD_STATUSES:
            await repository.update_status(submission_id, HomeworkStatus.FAILED.value)
        if status != HomeworkStatus.RECEIVED:
            await repository.update_status(submission_id, HomeworkStatus.RECEIVED.value)
        await repository.update_status(
            submission_id,
            HomeworkStatus.REJECTED.value,
            error_message=CANCELLED_REASON,
            now=now,
        )
        await charging.fail(
            session,
            action_kind=ActionKind.REVIEW,
            action_key=review_key(submission_id),
            now=now,
        )


async def open_checkouts(
    session: AsyncSession, account_ids: list[uuid.UUID]
) -> list[datetime]:
    """When each checkout of the accounts that no purchase answered was
    opened, oldest first."""
    opened = await session.execute(
        select(BillingCheckout.created_at)
        .where(
            BillingCheckout.account_id.in_(account_ids),
            BillingCheckout.batch_id.is_(None),
        )
        .order_by(BillingCheckout.created_at)
    )
    return list(opened.scalars())


def fresh(opened: list[datetime], now: datetime) -> list[datetime]:
    """The checkouts a payment may still be on its way for."""
    return [at for at in opened if now - at < CHECKOUT_WAIT]
