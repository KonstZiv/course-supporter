"""Reviews held for units: whose units they wait for, and how many (BIL-E2).

Purpose:
    A review whose payer could not cover its price when its run started is
    held in ``awaiting_funds`` — its file, its checkpoint and its place stay
    (:mod:`.resume_funded` continues it). Who it waits for is its payer
    today, :func:`.charging.payer_of` — the one answer the run, the
    continuation, the portal and the author's panel share:

    * the student, for their own review — the portal's code
      ``awaiting_funds``;
    * the author, under a payment rule (operator 2026-11-15, 5a, item 2: the
      platform does not work on credit) — the portal's code
      ``awaiting_author_funds``, and a count in the author's outlook
      (:func:`held_for_author`).

    * :func:`payer_of_held` — the payer of one held review.
    * :func:`price_of_held` — the units its start needs: today's price, at
      most the one the doors took the work at (the rule: :mod:`.charging`,
      "Taken").
    * :func:`waiting_for_author` — which of some submissions wait for the
      author's units.
    * :func:`held_for_author` — the held reviews an author pays for: how
      many, since when, how many units are missing.

Read-only: the payer is read with :func:`.charging.find_payer_of` and no
account is created on the way (BIL-E3) — the portal's lists, the author's
outlook and the continuation only read.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import select

from course_supporter.billing import charging, ledger
from course_supporter.billing.estimates import review_e_usd
from course_supporter.billing.kinds import ActionKind
from course_supporter.cost_estimate.platform_tariff import platform_estimate
from course_supporter.cost_estimate.shadow import load_catalog
from course_supporter.homework.author_guide import load_author_guide
from course_supporter.homework.path_config import get_path_config, model_stages
from course_supporter.models.source import AssignmentType
from course_supporter.storage.orm import (
    ActionCostEstimate,
    AuthoredDocument,
    HomeworkStatus,
    HomeworkSubmission,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def payer_of_held(
    session: AsyncSession,
    submission: HomeworkSubmission,
    task: AuthoredDocument | None = None,
) -> charging.PayerView | None:
    """Who pays for the review of ``submission`` now; ``None`` without its task.

    Read without creating an account (:func:`.charging.find_payer_of`).
    """
    if task is None:
        task = await session.get(AuthoredDocument, submission.authored_document_id)
    if task is None:
        return None
    return await charging.find_payer_of(
        session,
        action_kind=ActionKind.REVIEW,
        tenant_id=submission.tenant_id,
        course_node_id=task.course_root_id,
        student_id=submission.student_id,
    )


async def price_of_held(
    session: AsyncSession, submission: HomeworkSubmission, task: AuthoredDocument
) -> int:
    """The units the held review's start needs: today's price, at most C.

    The start of the run bounds its threshold by the same C (:mod:`.charging`,
    "Taken"), so the continuation never queues a review its start would refuse
    again. An author who pays has no C.
    """
    price = await _price_today(session, submission, task)
    if submission.price_cap_units is None:
        return price
    payer = await payer_of_held(session, submission, task)
    if payer is None or payer.for_someone_else:
        return price
    return charging.bounded(price, submission.price_cap_units)


async def _price_today(
    session: AsyncSession, submission: HomeworkSubmission, task: AuthoredDocument
) -> int:
    """The price the held review's next run will count.

    P the run was refused with — its estimate row (``action_cost_estimates``,
    key: the submission) — while the author's guide is the size the row counted
    (M-66). The row is written once and the next run counts the guide of its
    own day, so after a change of the guide P is priced again, on the row's
    work and stages: the old one would start the review only to be refused
    again. What is charged stays capped (:mod:`.charging`).

    Without a row, or when E cannot be made, the threshold of a review priced
    at its ceiling (:func:`.quotes.ceiling_threshold`, whoever pays): the
    task's typical price, else ``available > 0``. A test: 0, it needs no units.

    A row priced by the hour, before the platform's tariff (2026-12-31), is
    priced again at that tariff, as the next run will: more than its ``p_units``.
    """
    from course_supporter.billing.quotes import ceiling_threshold

    if task.task_type == AssignmentType.TEST.value:
        return 0
    row = (
        await session.execute(
            select(
                ActionCostEstimate.p_units,
                ActionCostEstimate.inputs,
                ActionCostEstimate.e_usd,
                ActionCostEstimate.breakdown,
            ).where(
                ActionCostEstimate.action_kind == ActionKind.REVIEW.value,
                ActionCostEstimate.action_key == str(submission.id),
            )
        )
    ).one_or_none()
    if row is not None and row.p_units is not None:
        guide = await load_author_guide(
            session, task.id, tenant_id=submission.tenant_id
        )
        if guide.chars == row.inputs.get("author_guide_chars", 0):
            # A row priced by the hour (before 2026-12-31) is brought to the
            # platform's tariff, the one the next run counts at.
            e_today = platform_estimate(row.e_usd, row.breakdown, load_catalog().models)
            if e_today == row.e_usd:
                return int(row.p_units)
            return charging.price_of(e_today)
        e_usd = review_e_usd(
            stage_names=row.inputs["stages"],
            path_stages=model_stages(get_path_config()),
            submission_chars=row.inputs["submission_chars"],
            author_guide_chars=guide.chars,
            fallback_usd=Decimal(0),  # logged alone: the threshold below stands
        )
        if e_usd is not None:
            return charging.price_of(e_usd)
    return await ceiling_threshold(
        session,
        task=task,
        tenant_id=submission.tenant_id,
        student_id=submission.student_id,
    )


async def waiting_for_author(
    session: AsyncSession, submissions: Iterable[HomeworkSubmission]
) -> frozenset[uuid.UUID]:
    """The held submissions among ``submissions`` that wait for the author's units."""
    found: set[uuid.UUID] = set()
    for submission in submissions:
        if submission.status != HomeworkStatus.AWAITING_FUNDS.value:
            continue
        payer = await payer_of_held(session, submission)
        if payer is not None and payer.for_someone_else:
            found.add(submission.id)
    return frozenset(found)


@dataclass(frozen=True, slots=True)
class HeldReviews:
    """Students' reviews that wait for one author's units."""

    count: int
    oldest_at: datetime | None
    missing_units: int
    """The prices of the held reviews together, less what is available; >= 0."""

    @classmethod
    def none(cls) -> HeldReviews:
        """No review waits."""
        return cls(count=0, oldest_at=None, missing_units=0)


async def held_for_author(
    session: AsyncSession, *, tenant_id: uuid.UUID, account_id: uuid.UUID
) -> HeldReviews:
    """The held reviews of the tenant's students the author's account pays for.

    Only the tenant's own submissions are read; a review held for its
    student's own units is not the author's.
    """
    held = list(
        (
            await session.execute(
                select(HomeworkSubmission, AuthoredDocument)
                .join(
                    AuthoredDocument,
                    AuthoredDocument.id == HomeworkSubmission.authored_document_id,
                )
                .where(
                    HomeworkSubmission.tenant_id == tenant_id,
                    HomeworkSubmission.status == HomeworkStatus.AWAITING_FUNDS.value,
                    HomeworkSubmission.deleted_at.is_(None),
                )
                .order_by(HomeworkSubmission.created_at, HomeworkSubmission.id)
            )
        ).tuples()
    )
    mine: list[tuple[HomeworkSubmission, AuthoredDocument]] = []
    credit = False
    for submission, task in held:
        payer = await payer_of_held(session, submission, task)
        if (
            payer is not None
            and payer.for_someone_else
            and payer.account_id == account_id
        ):
            mine.append((submission, task))
            credit = payer.credit_allowed
    if not mine:
        return HeldReviews.none()
    missing = 0
    if not credit:  # with credit they go at the next continuation, nothing missing
        needed = 0
        for submission, task in mine:
            needed += await price_of_held(session, submission, task)
        available = (await ledger.balance(session, account_id)).available
        missing = max(0, needed - available)
    return HeldReviews(
        count=len(mine), oldest_at=mine[0][0].created_at, missing_units=missing
    )
