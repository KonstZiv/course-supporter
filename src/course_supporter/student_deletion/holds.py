"""What stands in a deletion's way: held submissions, checkouts under way.

* **Held submissions** — a review that waits (for units, for the task's
  criteria list, for a ceiling to be raised — frozen in ``received``) and has
  no job in flight. Nothing but a continuation would ever end it, and a
  continuation needs a live payer, so the deletion ends it itself
  (:func:`cancel_held`, the operator's decision of 23.12, option A):
  ``rejected`` with :data:`CANCELLED_REASON`, its reserve released the way a
  failed review's is, nothing charged.
* **Open checkouts** — a payment page the student opened and no purchase
  answered (:func:`open_checkouts`). While one is fresh
  (:data:`CHECKOUT_WAIT`), a payment may still arrive, and it would arrive at a
  closed account.
"""

from __future__ import annotations

import uuid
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

HELD_STATUSES: Final = (
    HomeworkStatus.AWAITING_FUNDS.value,
    HomeworkStatus.AWAITING_CRITERIA.value,
    HomeworkStatus.RECEIVED.value,
)
"""The statuses a submission waits in; it is held when no job goes on with it."""

CANCELLED_REASON: Final = "cancelled_account_deleted"
"""``error_message`` of a held submission the deletion ended (``rejected``)."""

CHECKOUT_WAIT: Final = timedelta(hours=24)
"""How long a payment for an opened checkout may be on its way."""


async def held_submissions(
    session: AsyncSession, student_id: uuid.UUID, *, lock: bool
) -> list[uuid.UUID]:
    """The student's held submissions, oldest first.

    ``lock`` keeps them held until the transaction ends: a continuation links
    its new job to the submission's row (``create_homework_job``), so it has
    either done so before this read, and the job is seen, or waits — and its
    run then finds the submission ended and leaves it.
    """
    stmt = (
        select(HomeworkSubmission.id, HomeworkSubmission.job_id)
        .where(
            HomeworkSubmission.student_id == student_id,
            HomeworkSubmission.status.in_(HELD_STATUSES),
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
    return [r.id for r in rows if r.id not in subjects and r.job_id not in jobs]


async def cancel_held(
    session: AsyncSession, submission_ids: list[uuid.UUID], now: datetime
) -> None:
    """End the held submissions: ``rejected``, their reserves released.

    Not ``failed``: that status leads back to ``received``, and a continuation
    that read the held submissions before the deletion would send the work of a
    deleted student to a review. ``rejected`` leads nowhere. A hold reaches it
    through ``received``, the one way on the status table has for it.
    """
    repository = HomeworkRepository(session)
    for submission_id in submission_ids:
        submission = await repository.get_by_id(submission_id)
        if submission is not None and submission.status != HomeworkStatus.RECEIVED:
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
