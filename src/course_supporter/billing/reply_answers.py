"""The money of an answer given at once to a student's reply (M-74).

Purpose:
    The Mentor answers one reply on the work already reviewed, for units
    (action ``reply_answer``; ``homework/answer_now.py`` starts it,
    ``homework/reply_answering.py`` does it). This module says what one answer
    costs and moves its units; the rules are the ones of :mod:`.charging`, and
    nothing here has a formula of its own.

The rules:
    * **Who pays** — whoever pays for this student's reviews
      (:func:`.payer.paid_as`), and charging applies where it applies to them.
    * **The price** — one for a review, whatever the reply: E is computed for a
      reply of the greatest length, with the work, the task and the guide of
      this review, by the shared estimate (``cost_estimate.actions.llm_step``)
      of the three stages one answer may run: the reply's safety check and its
      topic, then the answer. P is :func:`.charging.price_of` of it.
    * **Before** — the payer has at least P (else ``insufficient_units``), and P
      is not above what the student was shown (else ``price_changed``); a price
      that cannot be told, or was shown to nobody, is refused so too. Under the
      payer's lock, so what was checked is what is reserved.
    * **Start** — a reserve of ``min(2E, P, available)``, keyed by the JOB: the
      same reply asked about again after a failure is another action.
    * **End** — the cost of the job's calls (:func:`.charging.job_fact_usd`),
      in the transaction that keeps the answer; without credit never more than P.
    * **Failure** — the reserve is released, nothing is charged.

    The first ``reply_answers_free_per_review`` answers of a review are free:
    they take none of these steps, so the journal has nothing of them and the
    platform bears the cost. So it is with charging off.

Interface:
    :func:`answer_price` — the price and the payer's units, a read.
    :func:`agree` — the checks before a start; :func:`hold`, :func:`settle`,
    :func:`release` — the reserve's life; :func:`release_ended_answers` — the
    scheduler's (:mod:`.periodic`): a worker killed at its work releases
    nothing itself.

Every function flushes and never commits; the caller owns the session.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final

import structlog
from sqlalchemy import Integer, select

from course_supporter.billing import charging, ledger, quotes
from course_supporter.billing.kinds import ActionKind, ReservationState
from course_supporter.billing.quotes import Quote, UnitsRefusedError
from course_supporter.billing.stale_reserves import StaleRelease
from course_supporter.cost_estimate.actions import llm_step
from course_supporter.cost_estimate.settings import get_estimate_settings
from course_supporter.cost_estimate.shadow import load_catalog
from course_supporter.llm.token_budget import tokens_for_chars
from course_supporter.storage.job_repository import IN_FLIGHT_STATUSES
from course_supporter.storage.orm import (
    ActionCostEstimate,
    AuthoredDocument,
    BillingReservation,
    HomeworkSubmission,
    Job,
)
from course_supporter.storage.reply_answer_jobs import is_lost

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from course_supporter.homework.path_config import PathConfig

logger = structlog.get_logger(__name__)

PRICE_CHANGED: Final = "price_changed"
"""The code of a refusal: the price is not the one the student was shown."""

_KIND: Final = ActionKind.REPLY_ANSWER


class AnswerPriceChangedError(Exception):
    """The present price is above the one shown, unknown, or was not shown (409)."""

    def __init__(self, quote: Quote, shown_price_units: int | None) -> None:
        super().__init__(
            f"the price is {quote.price_units} units now, {shown_price_units} was shown"
        )
        self.quote = quote
        self.shown_price_units = shown_price_units

    def detail_body(self) -> dict[str, Any]:
        """The ``detail`` of the 409, in the form of ``UnitsRefusedError``'s."""
        return {
            "code": PRICE_CHANGED,
            "details": {
                "price_units": self.quote.price_units,
                "shown_price_units": self.shown_price_units,
                "available_units": self.quote.available_units,
            },
        }


@dataclass(frozen=True, slots=True)
class Agreed:
    """An answer its payer can pay for, at the price the student agreed to."""

    payer: charging.Payer
    e_usd: Decimal
    price_units: int


async def answer_price(
    session: AsyncSession,
    submission: HomeworkSubmission,
    *,
    config: PathConfig | None = None,
    at: datetime | None = None,
) -> Quote:
    """What one answer on the review of ``submission`` costs its student.

    Where the author pays, neither the price nor their units are the student's
    to see, as in the price of a review (:func:`.quotes.review_quote`).
    """
    task = await _task_of(session, submission)
    payer = await charging.find_payer_of(session, **_action_of(submission, task))
    enabled = await charging.charging_applies(session, payer.account_id)
    if payer.for_someone_else:
        return Quote(None, None, True, None, enabled, "typical", "author")
    e_usd = await _e_usd(session, submission, task, config=config, at=at)
    price = charging.price_of(e_usd) if e_usd is not None else None
    available = await charging.available_units(session, payer.account_id)
    missing = max(0, price - available) if enabled and price is not None else 0
    return Quote(price, available, missing == 0, missing, enabled, "typical", "self")


async def agree(
    session: AsyncSession,
    submission: HomeworkSubmission,
    *,
    shown_price_units: int | None,
    config: PathConfig | None = None,
    at: datetime | None = None,
) -> Agreed | None:
    """Check that one answer may start now; the payer's account stays locked.

    ``None`` — charging does not apply to the payer: the answer goes on, and
    nothing is reserved or charged.

    Raises:
        UnitsRefusedError: The payer has less than the price.
        AnswerPriceChangedError: See the class. Where the author pays, the
            student is shown no price and none is compared.
    """
    task = await _task_of(session, submission)
    payer = await charging.charged_payer_of(session, **_action_of(submission, task))
    if payer is None:
        return None
    e_usd = await _e_usd(session, submission, task, config=config, at=at)
    theirs = payer.for_someone_else
    if e_usd is None:
        available = await charging.available_units(session, payer.account_id)
        unknown = Quote(None, None if theirs else available, True, None, True)
        raise AnswerPriceChangedError(unknown, shown_price_units)
    price = charging.price_of(e_usd)
    found = await charging.quote(
        session, action_kind=_KIND, payer=payer, price_units=price, lock=True
    )
    quote = (
        Quote(None, None, found.enough, None, True, "typical", "author")
        if theirs
        else Quote(
            price,
            found.available_units,
            found.enough,
            found.missing_units,
            True,
            "typical",
            "self",
        )
    )
    if not found.enough:
        raise UnitsRefusedError(quote, "an answer to the reply: not enough units")
    if not theirs and (shown_price_units is None or price > shown_price_units):
        raise AnswerPriceChangedError(quote, shown_price_units)
    return Agreed(payer=payer, e_usd=e_usd, price_units=price)


async def hold(session: AsyncSession, agreed: Agreed, *, job_id: uuid.UUID) -> None:
    """Reserve ``min(2E, P, available)`` units for the answer of ``job_id``."""
    await ledger.reserve(
        session,
        action_kind=_KIND,
        action_key=str(job_id),
        account_id=agreed.payer.account_id,
        units=min(charging.reserve_request(agreed.e_usd, None), agreed.price_units),
    )


async def settle(
    session: AsyncSession,
    submission: HomeworkSubmission,
    *,
    job_id: uuid.UUID,
    price_units: int,
) -> None:
    """Charge what the job's calls cost, at most the price agreed to."""
    task = await _task_of(session, submission)
    await charging.finish(
        session,
        action_key=str(job_id),
        fact_usd=await charging.job_fact_usd(session, job_id),
        agreed_price_units=price_units,
        **_action_of(submission, task),
    )


async def release(session: AsyncSession, job_id: uuid.UUID) -> None:
    """The answer of ``job_id`` was not given: its units return, if it held any."""
    await charging.fail(session, action_kind=_KIND, action_key=str(job_id))


async def release_ended_answers(
    session: AsyncSession, now: datetime
) -> list[StaleRelease]:
    """Release the reserves of the answers whose job is over or lost.

    A job that ends releases or settles its own reserve; one whose worker was
    killed cannot, and the next press on the same reply may never come. The
    units would then wait for the threshold of every other action, a day.
    """
    held = {
        row.action_key: row
        for row in await session.scalars(
            select(BillingReservation).where(
                BillingReservation.action_kind == _KIND.value,
                BillingReservation.state == ReservationState.ACTIVE.value,
            )
        )
    }
    if not held:
        return []
    jobs = await session.scalars(
        select(Job).where(Job.id.in_([uuid.UUID(key) for key in held]))
    )
    released: list[StaleRelease] = []
    for job in sorted(jobs, key=lambda j: (held[str(j.id)].account_id, j.id)):
        if job.status in IN_FLIGHT_STATUSES and not is_lost(job, now):
            continue
        reservation = held[str(job.id)]
        done = await charging.fail(
            session, action_kind=_KIND, action_key=str(job.id), now=now
        )
        if done is None or not done.released_units:
            continue
        released.append(
            StaleRelease(
                reservation_id=reservation.id,
                account_id=reservation.account_id,
                action_kind=_KIND,
                action_key=str(job.id),
                released_units=done.released_units,
                created_at=reservation.created_at,
            )
        )
    return released


# ── The expected cost ──


async def _e_usd(
    session: AsyncSession,
    submission: HomeworkSubmission,
    task: AuthoredDocument,
    *,
    config: PathConfig | None,
    at: datetime | None,
) -> Decimal | None:
    """E of one answer; ``None`` — it cannot be told now (a WARNING says why)."""
    from course_supporter.homework.author_guide import load_author_guide
    from course_supporter.homework.path_config import (
        REPLY_ANSWER_STAGE,
        REPLY_SCREEN_STAGE,
        REPLY_TOPIC_STAGE,
        get_path_config,
        model_stages,
    )
    from course_supporter.homework.reply_core import REPLY_MAX_CHARS
    from course_supporter.homework.task_context import load_task_context

    work = await _work_chars(session, submission)
    guide = await load_author_guide(session, task.id, tenant_id=submission.tenant_id)
    texts = await load_task_context(session, task.id)
    shown = REPLY_MAX_CHARS + work + guide.chars + sum(map(len, texts))
    # Beside the prompt: the reply for its safety check, all of it for the
    # answer; the topic's line counts the reply and the task itself.
    chars = {
        REPLY_SCREEN_STAGE: REPLY_MAX_CHARS,
        REPLY_TOPIC_STAGE: 0,
        REPLY_ANSWER_STAGE: shown,
    }
    try:
        stages = model_stages(config if config is not None else get_path_config())
        settings = get_estimate_settings()
        catalog = load_catalog()
        moment = at or datetime.now(UTC)
        return sum(
            (
                llm_step(
                    name,
                    stages[name],
                    settings.review[name],
                    catalog=catalog,
                    material_tokens=tokens_for_chars(size),
                    at=moment,
                    guard_minutes=settings.guard_minutes,
                ).cost_usd
                for name, size in chars.items()
            ),
            Decimal(0),
        )
    except Exception as exc:
        logger.warning(
            "billing_estimate_failed",
            action_kind=_KIND.value,
            submission_id=str(submission.id),
            error=type(exc).__name__,
        )
        return None


async def _work_chars(session: AsyncSession, submission: HomeworkSubmission) -> int:
    """The size of the work as the review's estimate recorded it.

    Of the attempt whose review a repeated one shows; without a record, the
    task's typical size, as the price of a review takes it.
    """
    from course_supporter.homework.reply_core import repeated_attempt

    source = await repeated_attempt(session, submission) or submission.id
    size = await session.scalar(
        select(
            ActionCostEstimate.inputs["submission_chars"].astext.cast(Integer)
        ).where(
            ActionCostEstimate.action_kind == ActionKind.REVIEW.value,
            ActionCostEstimate.action_key == str(source),
        )
    )
    if size is not None:
        return int(size)
    return await quotes.typical_chars(session, submission.authored_document_id)


async def _task_of(
    session: AsyncSession, submission: HomeworkSubmission
) -> AuthoredDocument:
    task = await session.get(AuthoredDocument, submission.authored_document_id)
    if task is None:  # the submission's foreign key forbids it
        msg = f"no task of the submission {submission.id}"
        raise LookupError(msg)
    return task


def _action_of(
    submission: HomeworkSubmission, task: AuthoredDocument
) -> dict[str, Any]:
    """Whose action it is, as :mod:`.charging` asks it: the review's own."""
    return {
        "action_kind": _KIND,
        "tenant_id": submission.tenant_id,
        "course_node_id": task.course_root_id,
        "student_id": submission.student_id,
    }
