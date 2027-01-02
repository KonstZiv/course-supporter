"""Charging wired into the actions (BIL-E): the journal's funds port and the gates.

Purpose:
    Where each paid action meets :mod:`.charging`:

    * :class:`LedgerFundsPort` — the funds port (``course_supporter.funds_port``)
      on the journal: a student's review on the new path and a task's key
      explanations. Chosen by :func:`course_supporter.funds_port.build_funds_port`
      while charging is possible (:func:`.charging.charging_possible`).
    * :func:`processing_started` / :func:`job_ended` — a material's processing:
      the threshold and the reserve at its shadow estimate, before its first
      paid step (operator 2026-11-15, S1); its fact or its release when the job
      ends.
    * :func:`node_summary_regeneration_started` /
      :func:`node_summary_regeneration_ended` — a regeneration of node
      summaries (the Methodist): the same action of the author, by the same
      rule and key (operator 2026-11-23, the author's guide).
    * :func:`preparation_started` / :func:`preparation_ended` — the criteria
      decomposition the author asked for; never waits for units.
    * :func:`billing_note` — what a student is told about a review that cost
      more than was charged: more than its reserve, or than the price shown
      before the submission (notification 6.3).

    Every function here is a no-op while charging is off, and for a payer it
    does not apply to (:func:`.charging.charging_applies`): nothing is written
    to the journal or the audit, no account is created, nothing is refused (A6).

Who pays:
    Always :func:`.payer.resolve_payer`, through :func:`.charging.charged_payer_of`
    — the student for their own review, the author for processing and task
    preparation, the author under a payment rule for a student's review. It
    reads the payer first and resolves it only when charging applies to it.

Transactions:
    Each entry opens its own session from the factory and commits: a reserve
    and a charge are durable whatever the action's own transaction does.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final

import structlog
from sqlalchemy import select

from course_supporter.billing import charging, ledger
from course_supporter.billing.estimates import (
    node_summary_e_usd,
    preparation_e_usd,
    processing_e_usd,
)
from course_supporter.billing.journal import allocation_parts, positions
from course_supporter.billing.kinds import (
    AccountKind,
    ActionKind,
    MovementKind,
    ReservationState,
)
from course_supporter.billing.quotes import NOTHING_PRICED_THRESHOLD, ceiling_threshold
from course_supporter.cost_estimate.shadow import (
    preparation_key,
    preparation_of,
    processing_key,
    review_key,
)
from course_supporter.funds_port import (
    FundsAnswer,
    FundsRefusalReason,
    SubmissionContext,
    SubmissionOutcome,
    VersionWorkContext,
)
from course_supporter.homework.path_config import in_test_mode
from course_supporter.models.source import AssignmentType
from course_supporter.security.exceptions import ErrorCategory
from course_supporter.storage.course_node_repository import CourseNodeRepository
from course_supporter.storage.orm import (
    AuthoredDocument,
    BillingMovement,
    BillingReservation,
    CourseNode,
    HomeworkSubmission,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from course_supporter.cost_estimate.actions import (
        MaterialFactors,
        NodeSummaryFactors,
    )

logger = structlog.get_logger(__name__)

_session_factory: async_sessionmaker[AsyncSession] | None = None


def configure(session_factory: async_sessionmaker[AsyncSession] | None) -> None:
    """Give the worker's session factory to the gates that hold none."""
    global _session_factory
    _session_factory = session_factory


async def _tenant_of_document(
    session: AsyncSession, document: AuthoredDocument
) -> uuid.UUID | None:
    """The tenant that owns the task, through its course node."""
    node = await session.get(CourseNode, document.course_node_id)
    return node.tenant_id if node is not None else None


async def _task_of_submission(
    session: AsyncSession, submission_id: uuid.UUID
) -> AuthoredDocument | None:
    return (
        await session.execute(
            select(AuthoredDocument)
            .join(
                HomeworkSubmission,
                HomeworkSubmission.authored_document_id == AuthoredDocument.id,
            )
            .where(HomeworkSubmission.id == submission_id)
        )
    ).scalar_one_or_none()


async def _let_through_before(
    session: AsyncSession,
    context: SubmissionContext,
    task: AuthoredDocument | None,
) -> bool:
    """Did an earlier run of this review start on a reserve that settles it?

    Every run of one submission has one key (:func:`review_key`), so a re-entry
    of the path — ``arq.Retry``, a continuation after a hold, a restarted
    worker — finds the reserve of its first run. Yes, and the re-entry starts
    with no threshold and no new reserve, on the account that reserved:

    * an ACTIVE reserve, on any account (M-47, P2, P3a): the threshold read
      ``available``, from which this very reserve is already taken, and held
      the run for its own units; a payer that changed since (a payment rule
      began or ended) would meet the key on another account in the journal.
      The end settles it on that account (:func:`.charging.finish`).
    * a RELEASED reserve on an account that is not today's payer (P3b): the
      review is charged nothing (operator 2026-11-15, S3), and today's payer
      is not asked for a reserve the key cannot take.

    A RELEASED reserve on today's payer goes on as before (P8): the threshold
    is read, and the journal hands back the released reserve. Reads only: no
    account is created, nothing is locked.
    """
    held = await charging.reservation_of(
        session, ActionKind.REVIEW, review_key(context.submission_id)
    )
    if held is None or held.state == ReservationState.SETTLED.value:
        return False
    if held.state == ReservationState.RELEASED.value:
        today = await charging.find_payer_of(
            session,
            action_kind=ActionKind.REVIEW,
            tenant_id=context.tenant_id,
            course_node_id=task.course_root_id if task is not None else None,
            student_id=context.student_id,
        )
        if today.account_id == held.account_id:
            return False
    logger.info(
        "billing_review_reentry_on_its_reserve",
        submission_id=str(context.submission_id),
        state=held.state,
        units=held.units,
    )
    return True


# ── The funds port on the journal ─────────────────────────────────────


class LedgerFundsPort:
    """The funds port of BIL-E: reserve at the start, the fact at the end.

    A review: on the path's test mode (``path_config.in_test_mode``) nothing is
    reserved or charged (operator 2026-11-03, item 4), and so for a test
    (kind ``test``, no model: free for everyone, its payer is not even read);
    any other review is gated by :func:`.charging.threshold_applies` — a review
    an author without credit pays for under a rule too: short, it is held in
    ``awaiting_funds`` like a student's (BIL-E2, 5a, item 2) — reserves
    ``min(2E, the path's ceiling, available)`` and is settled, at its end, with
    the cost of its calls (:func:`.charging.review_fact_usd`). For a student
    the threshold and the reserve are at most C, the price the doors took the
    work at (the rule: :mod:`.charging`, "Taken"). A review whose
    estimate fell to the ceiling (``expected_usd`` is ``None``) needs the
    task's typical price to start, else ``available > 0``
    (:func:`.quotes.ceiling_threshold`), and reserves ``min(N, available)``,
    N the ceiling in units. A failure releases everything. A re-entry of a
    review that started on a reserve is let through on it, with no threshold
    and no new reserve (:func:`_let_through_before`).
    The numbers of every answer are also kept on the funds-port row of the
    call register, as by the first implementation. A payer charging does not
    apply to (:func:`.charging.charged_payer_of`) is answered as by
    :class:`~course_supporter.funds_port.AlwaysEnoughFundsPort`: allowed,
    nothing held, nothing created; its end then finds no reserve and writes
    nothing.
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def _record(
        self, path_key: Any, ceiling_estimate_usd: float, answer: FundsAnswer
    ) -> None:
        from course_supporter.service_logging import record_funds_decision

        await record_funds_decision(
            self._session_factory,
            path_key=path_key,
            ceiling_estimate_usd=ceiling_estimate_usd,
            answer=answer,
        )

    async def check_and_reserve(
        self, context: SubmissionContext, ceiling_estimate_usd: float
    ) -> FundsAnswer:
        """The threshold and the reserve of a review, at its start."""
        answer = await self._start_review(context, ceiling_estimate_usd)
        await self._record(context.path_key, ceiling_estimate_usd, answer)
        return answer

    async def _start_review(
        self, context: SubmissionContext, ceiling_estimate_usd: float
    ) -> FundsAnswer:
        task_type = context.path_key.task_type
        if task_type is AssignmentType.TEST or in_test_mode(task_type):
            return FundsAnswer.allowed()
        ceiling = Decimal(str(ceiling_estimate_usd))
        at_ceiling = context.expected_usd is None
        e_usd = ceiling if context.expected_usd is None else context.expected_usd
        async with self._session_factory() as session:
            task = await _task_of_submission(session, context.submission_id)
            if await _let_through_before(session, context, task):
                return FundsAnswer.allowed()
            payer = await charging.charged_payer_of(
                session,
                action_kind=ActionKind.REVIEW,
                tenant_id=context.tenant_id,
                course_node_id=task.course_root_id if task is not None else None,
                student_id=context.student_id,
            )
            if payer is None:  # as AlwaysEnoughFundsPort: nothing held
                return FundsAnswer.allowed()
            threshold = charging.price_of(e_usd)
            if at_ceiling and charging.threshold_applies(
                ActionKind.REVIEW, payer, own_action=False
            ):
                # The estimate fell to the ceiling: the start needs the task's
                # typical price (else available > 0); the reserve below is
                # min(N, available), the excess over it the platform's.
                threshold = (
                    await ceiling_threshold(
                        session,
                        task=task,
                        tenant_id=context.tenant_id,
                        student_id=context.student_id,
                    )
                    if task is not None
                    else NOTHING_PRICED_THRESHOLD
                )
            cap = (
                None
                if payer.for_someone_else
                else await charging.price_cap_units(session, context.submission_id)
            )
            if cap == 0:
                # 0 is the price of a copy, which never asks the port: this
                # work would be reviewed for nothing. It goes on at its price.
                logger.error(
                    "billing_free_review_reached_funds",
                    submission_id=str(context.submission_id),
                )
            threshold = charging.bounded(threshold, cap)
            found = await charging.quote(
                session,
                action_kind=ActionKind.REVIEW,
                payer=payer,
                price_units=threshold,
                lock=True,
            )
            if not found.enough:
                await session.commit()
                logger.info(
                    "billing_review_refused",
                    submission_id=str(context.submission_id),
                    price_units=found.price_units,
                    available_units=found.available_units,
                    paid_by="author" if payer.for_someone_else else "self",
                )
                return FundsAnswer.refused(FundsRefusalReason.INSUFFICIENT_FUNDS)
            await charging.reserve_for(
                session,
                action_kind=ActionKind.REVIEW,
                action_key=review_key(context.submission_id),
                payer=payer,
                e_usd=e_usd,
                ceiling_usd=ceiling,
                cap_units=cap,
            )
            await session.commit()
        return FundsAnswer.allowed()

    async def account_stage_cost(
        self, context: SubmissionContext, stage_cost_usd: float
    ) -> None:
        """Nothing per stage: the fact is read from the register at the end."""

    async def release_remainder(
        self, context: SubmissionContext, outcome: SubmissionOutcome
    ) -> None:
        """Completed: settle the review's fact. Failed: release its reserve."""
        if in_test_mode(context.path_key.task_type):
            return
        key = review_key(context.submission_id)
        async with self._session_factory() as session:
            if outcome is SubmissionOutcome.FAILED:
                await charging.fail(
                    session, action_kind=ActionKind.REVIEW, action_key=key
                )
            else:
                task = await _task_of_submission(session, context.submission_id)
                await charging.finish(
                    session,
                    action_kind=ActionKind.REVIEW,
                    action_key=key,
                    fact_usd=await charging.review_fact_usd(
                        session, context.submission_id
                    ),
                    tenant_id=context.tenant_id,
                    course_node_id=task.course_root_id if task is not None else None,
                    student_id=context.student_id,
                )
            await session.commit()

    async def check_and_reserve_for_version(
        self, context: VersionWorkContext, ceiling_estimate_usd: float
    ) -> FundsAnswer:
        """The threshold and the reserve of a task's key explanations.

        The threshold is the author's own action's: only when the author asked
        (not a student's submission) and has no credit.
        """
        answer = await self._start_version(context, ceiling_estimate_usd)
        await self._record(None, ceiling_estimate_usd, answer)
        return answer

    def _version_key(self, context: VersionWorkContext) -> str:
        version = context.reference_id or context.source_content_hash
        return preparation_key(
            context.authored_document_id, str(version), context.work_kind.value
        )

    async def _start_version(
        self, context: VersionWorkContext, ceiling_estimate_usd: float
    ) -> FundsAnswer:
        ceiling = Decimal(str(ceiling_estimate_usd))
        e_usd = context.expected_usd if context.expected_usd is not None else ceiling
        async with self._session_factory() as session:
            task = await session.get(AuthoredDocument, context.authored_document_id)
            payer = await charging.charged_payer_of(
                session,
                action_kind=ActionKind.TASK_PREPARATION,
                tenant_id=context.tenant_id,
                course_node_id=task.course_root_id if task is not None else None,
                student_id=None,
            )
            if payer is None:  # as AlwaysEnoughFundsPort: nothing held
                return FundsAnswer.allowed()
            found = await charging.quote(
                session,
                action_kind=ActionKind.TASK_PREPARATION,
                payer=payer,
                price_units=charging.key_explanation_price(context.expected_usd),
                own_action=not context.requested_by_submission,
                lock=True,
            )
            if not found.enough:
                await session.commit()
                return FundsAnswer.refused(FundsRefusalReason.INSUFFICIENT_FUNDS)
            await charging.reserve_for(
                session,
                action_kind=ActionKind.TASK_PREPARATION,
                action_key=self._version_key(context),
                payer=payer,
                e_usd=e_usd,
                ceiling_usd=ceiling,
            )
            await session.commit()
        return FundsAnswer.allowed()

    async def account_version_work_cost(
        self,
        context: VersionWorkContext,
        actual_usd: float,
        outcome: SubmissionOutcome = SubmissionOutcome.COMPLETED,
    ) -> None:
        """Settle the work's fact, at most its price, or release it when it failed."""
        key = self._version_key(context)
        async with self._session_factory() as session:
            if outcome is SubmissionOutcome.FAILED:
                await charging.fail(
                    session, action_kind=ActionKind.TASK_PREPARATION, action_key=key
                )
            else:
                task = await session.get(AuthoredDocument, context.authored_document_id)
                await charging.finish(
                    session,
                    action_kind=ActionKind.TASK_PREPARATION,
                    action_key=key,
                    fact_usd=Decimal(str(actual_usd)),
                    tenant_id=context.tenant_id,
                    course_node_id=task.course_root_id if task is not None else None,
                    student_id=None,
                    agreed_price_units=charging.key_explanation_price(
                        context.expected_usd
                    ),
                )
            await session.commit()


# ── Processing of a material ──────────────────────────────────────────


class InsufficientUnitsError(Exception):
    """An author's own action cannot start: the payer is short and has no credit.

    Carries :attr:`category` (``insufficient_units``) for the execution seam,
    which writes it to ``jobs.error_category``; the ingestion callback writes
    the same to ``authored_documents.error_category``, where the panel reads it.
    """

    category: Final = ErrorCategory.INSUFFICIENT_UNITS

    def __init__(self, *, price_units: int, available_units: int) -> None:
        super().__init__(
            f"insufficient_units: the price is {price_units} units, "
            f"{available_units} are available"
        )
        self.price_units = price_units
        self.available_units = available_units


@dataclass(frozen=True, slots=True)
class _Course:
    """Where an author's processing is paid: the tenant and the course root."""

    tenant_id: uuid.UUID
    root_id: uuid.UUID | None


async def _course_of_document(
    session: AsyncSession, authored_document_id: uuid.UUID
) -> _Course | None:
    """The material's tenant (through its node) and course root."""
    task = await session.get(AuthoredDocument, authored_document_id)
    if task is None:
        return None
    tenant_id = await _tenant_of_document(session, task)
    if tenant_id is None:
        return None
    return _Course(tenant_id, task.course_root_id)


async def _course_of_node(session: AsyncSession, node_id: uuid.UUID) -> _Course | None:
    """The node's tenant and the root of its course (the node itself at the top)."""
    node = await session.get(CourseNode, node_id)
    if node is None:
        return None
    root = await CourseNodeRepository(session).get_root_for(
        node_id, tenant_id=node.tenant_id
    )
    return _Course(node.tenant_id, root.id if root is not None else node_id)


async def _start_processing(
    session: AsyncSession,
    *,
    job_id: uuid.UUID,
    tenant_id: uuid.UUID,
    course_root_id: uuid.UUID | None,
    e_usd: Decimal,
) -> None:
    """The threshold and the reserve of an author's processing job (one rule).

    A material's processing and a regeneration of node summaries are the same
    action of the author (``ActionKind.PROCESSING``, key: the job). Commits.

    Raises:
        InsufficientUnitsError: an author without credit cannot cover P.
    """
    payer = await charging.charged_payer_of(
        session,
        action_kind=ActionKind.PROCESSING,
        tenant_id=tenant_id,
        course_node_id=course_root_id,
        student_id=None,
    )
    if payer is None:
        return
    found = await charging.quote(
        session,
        action_kind=ActionKind.PROCESSING,
        payer=payer,
        price_units=charging.price_of(e_usd),
        own_action=True,
        lock=True,
    )
    if not found.enough:
        await session.commit()
        logger.info(
            "billing_processing_refused",
            job_id=str(job_id),
            price_units=found.price_units,
            available_units=found.available_units,
        )
        raise InsufficientUnitsError(
            price_units=found.price_units, available_units=found.available_units
        )
    await charging.reserve_for(
        session,
        action_kind=ActionKind.PROCESSING,
        action_key=processing_key(job_id),
        payer=payer,
        e_usd=e_usd,
        ceiling_usd=None,
    )
    await session.commit()


async def processing_started(
    *,
    kind: str,
    factors: MaterialFactors,
    job_id: uuid.UUID | None,
    tenant_id: uuid.UUID | None,
    authored_document_id: uuid.UUID | None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    """The threshold and the reserve of a processing job, before its first paid step.

    Called at the shadow estimate of the job (S1). An author without credit
    who cannot cover P: :class:`InsufficientUnitsError` — the job fails before
    any paid call. With credit, or covered: a reserve of
    ``min(2E, available)``. No estimate: nothing is reserved (S2).

    Raises:
        InsufficientUnitsError: see above.
    """
    factory = session_factory or _session_factory
    if not charging.charging_possible() or factory is None:
        return
    if job_id is None or tenant_id is None:
        logger.warning("billing_processing_without_job", kind=kind)
        return
    e_usd = processing_e_usd(kind=kind, factors=factors)
    if e_usd is None:
        return
    async with factory() as session:
        task = (
            await session.get(AuthoredDocument, authored_document_id)
            if authored_document_id is not None
            else None
        )
        await _start_processing(
            session,
            job_id=job_id,
            tenant_id=tenant_id,
            course_root_id=task.course_root_id if task is not None else None,
            e_usd=e_usd,
        )


async def node_summary_regeneration_started(
    *,
    factors: NodeSummaryFactors,
    job_id: uuid.UUID,
    vertex_node_id: uuid.UUID,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    """The threshold and the reserve of a regeneration of node summaries.

    The author's processing (:func:`processing_started`, the same rule and the
    same key — the job): called at the job's shadow estimate, before its first
    model call. E is :func:`~.estimates.node_summary_e_usd` on the factors the
    estimate read; the payer is found by the course of the vertex. No estimate,
    or E = 0 (every summary is fresh — no model is called): nothing is
    reserved.

    Raises:
        InsufficientUnitsError: an author without credit cannot cover P.
    """
    factory = session_factory or _session_factory
    if not charging.charging_possible() or factory is None:
        return
    e_usd = node_summary_e_usd(factors)
    if not e_usd:
        return
    async with factory() as session:
        course = await _course_of_node(session, vertex_node_id)
        if course is None:
            logger.warning(
                "billing_processing_without_course",
                job_id=str(job_id),
                vertex_node_id=str(vertex_node_id),
            )
            return
        await _start_processing(
            session,
            job_id=job_id,
            tenant_id=course.tenant_id,
            course_root_id=course.root_id,
            e_usd=e_usd,
        )


async def _processing_ended(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    job_id: uuid.UUID,
    completed: bool,
    course_of: Callable[[AsyncSession], Awaitable[_Course | None]],
) -> None:
    """An author's processing job ended: settle its fact, or release its reserve.

    The fact is :func:`.charging.job_fact_usd` — the job's calls the payer pays
    (``PAID_BY_PAYER``). ``course_of`` finds where it is paid, read only on
    completion. Never raises.
    """
    if not charging.charging_possible():
        return
    key = processing_key(job_id)
    try:
        async with session_factory() as session:
            if not completed:
                await charging.fail(
                    session, action_kind=ActionKind.PROCESSING, action_key=key
                )
            else:
                course = await course_of(session)
                if course is not None:
                    await charging.finish(
                        session,
                        action_kind=ActionKind.PROCESSING,
                        action_key=key,
                        fact_usd=await charging.job_fact_usd(session, job_id),
                        tenant_id=course.tenant_id,
                        course_node_id=course.root_id,
                        student_id=None,
                    )
            await session.commit()
    except Exception:
        logger.exception("billing_processing_end_failed", job_id=str(job_id))


async def job_ended(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    job_id: uuid.UUID,
    authored_document_id: uuid.UUID,
    completed: bool,
) -> None:
    """A processing job ended: settle its calls' cost, or release its reserve.

    A job that reserved nothing (charging off at its start, no estimate) is
    left alone. Never raises: the job's end is already written.
    """
    await _processing_ended(
        session_factory,
        job_id=job_id,
        completed=completed,
        course_of=lambda session: _course_of_document(session, authored_document_id),
    )


async def node_summary_regeneration_ended(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    job_id: uuid.UUID,
    vertex_node_id: uuid.UUID,
    completed: bool,
) -> None:
    """A regeneration of node summaries ended — as :func:`job_ended`.

    ``complete`` settles the cost of the job's calls the author pays; failed or
    obsolete releases the reserve. A job that reserved nothing is left alone.
    Never raises.
    """
    await _processing_ended(
        session_factory,
        job_id=job_id,
        completed=completed,
        course_of=lambda session: _course_of_node(session, vertex_node_id),
    )


# ── The preparation of a task (criteria decomposition) ────────────────


@dataclass(frozen=True, slots=True)
class PreparationCharge:
    """A started preparation: what its end needs."""

    action_key: str
    tenant_id: uuid.UUID
    course_node_id: uuid.UUID | None
    price_cap_units: int | None = None
    """The price the author agreed to (:func:`preparation_started`)."""


async def preparation_started(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    document: AuthoredDocument,
    kind: str,
    version: str,
    task_chars: int,
    price_cap_units: int | None = None,
) -> PreparationCharge | None:
    """Reserve for a preparation of a task as it starts.

    No threshold, no refusal (operator 2026-11-15): the reserve is
    ``min(2E, available)`` and may be 0. ``None`` while charging is off, does
    not apply to the payer, or no estimate can be made. Never raises: a review
    is never stopped by it.

    ``price_cap_units`` — the price the author agreed to when they asked for
    the work (M-67): the reserve is then ``min(2E, that price, available)``,
    and the end charges an author without credit no more than it, even if the
    models' prices rose before the work started. The end needs it apart
    from the reserve: a start that finds the reserve of an earlier one, lost
    before its end, keeps that reserve, however high. None — a work queued
    before the price was kept with it, or one that could not be priced: it is
    charged at most the price of its estimate row (``charging._charge_cap``).
    """
    if not charging.charging_possible():
        return None
    e_usd = preparation_e_usd(kind=kind, task_chars=task_chars)
    if e_usd is None:
        return None
    action_key = preparation_key(document.id, version, kind)
    try:
        async with session_factory() as session:
            tenant_id = await _tenant_of_document(session, document)
            if tenant_id is None:
                return None
            charge = PreparationCharge(
                action_key=action_key,
                tenant_id=tenant_id,
                course_node_id=document.course_root_id,
                price_cap_units=price_cap_units,
            )
            payer = await charging.charged_payer_of(
                session,
                action_kind=ActionKind.TASK_PREPARATION,
                tenant_id=charge.tenant_id,
                course_node_id=charge.course_node_id,
                student_id=None,
            )
            if payer is None:
                return None
            units = charging.reserve_request(e_usd, None)
            if price_cap_units is not None:
                units = min(units, price_cap_units)
            await ledger.reserve(
                session,
                action_kind=ActionKind.TASK_PREPARATION,
                action_key=charge.action_key,
                account_id=payer.account_id,
                units=units,
            )
            await session.commit()
    except Exception:
        logger.exception("billing_preparation_start_failed", key=action_key)
        return None
    return charge


async def preparation_ended(
    session_factory: async_sessionmaker[AsyncSession],
    charge: PreparationCharge | None,
    *,
    fact_usd: Decimal | None,
) -> None:
    """Settle the preparation's fact; ``fact_usd=None`` — it failed: release.

    Never raises.
    """
    if charge is None:
        return
    try:
        async with session_factory() as session:
            if fact_usd is None:
                await charging.fail(
                    session,
                    action_kind=ActionKind.TASK_PREPARATION,
                    action_key=charge.action_key,
                )
            else:
                await charging.finish(
                    session,
                    action_kind=ActionKind.TASK_PREPARATION,
                    action_key=charge.action_key,
                    fact_usd=fact_usd,
                    tenant_id=charge.tenant_id,
                    course_node_id=charge.course_node_id,
                    student_id=None,
                    agreed_price_units=charge.price_cap_units,
                )
            await session.commit()
    except Exception:
        logger.exception("billing_preparation_end_failed", key=charge.action_key)


@dataclass(frozen=True, slots=True)
class HeldUnits:
    """What an active reserve holds.

    Attributes:
        units: All of it: whoever takes the reserve over may spend it.
        returned: What its release gives back to spend. Less than ``units`` once
            a batch they came from has expired: those expire with the release.
    """

    units: int
    returned: int


async def preparations_held(
    session: AsyncSession,
    *,
    kind: str,
    tenant_id: uuid.UUID,
    course_node_id: uuid.UUID | None,
    authored_document_ids: Collection[uuid.UUID],
) -> dict[uuid.UUID, dict[str, HeldUnits]]:
    """The units in the active reserves of these tasks' preparations of ``kind``.

    By task, then by action key: every version of the task, every time it was
    prepared. The tasks are of one course; only the reserves on the account of
    its payer are read. A task without an active reserve is absent.
    """
    payer = await charging.find_payer_of(
        session,
        action_kind=ActionKind.TASK_PREPARATION,
        tenant_id=tenant_id,
        course_node_id=course_node_id,
        student_id=None,
    )
    if payer.account_id is None:
        return {}
    reservations = await session.scalars(
        select(BillingReservation).where(
            BillingReservation.account_id == payer.account_id,
            BillingReservation.action_kind == ActionKind.TASK_PREPARATION.value,
            BillingReservation.state == ReservationState.ACTIVE.value,
        )
    )
    now = datetime.now(UTC)
    valid = {
        position.batch.id
        for position in await positions(session, payer.account_id)
        if position.valid(now)
    }
    tasks = {(str(task_id), kind): task_id for task_id in authored_document_ids}
    held: dict[uuid.UUID, dict[str, HeldUnits]] = {}
    for reservation in reservations:
        task_id = tasks.get(preparation_of(reservation.action_key))
        if task_id is None:
            continue
        returned = sum(
            units
            for batch_id, units in allocation_parts(reservation)
            if batch_id in valid
        )
        held.setdefault(task_id, {})[reservation.action_key] = HeldUnits(
            reservation.units, returned
        )
    return held


async def preparations_paid(
    session: AsyncSession, action_keys: Collection[str]
) -> frozenset[str]:
    """Those of ``action_keys`` that are settled: nothing more is charged by them."""
    if not action_keys:
        return frozenset()
    return frozenset(
        await session.scalars(
            select(BillingReservation.action_key).where(
                BillingReservation.action_kind == ActionKind.TASK_PREPARATION.value,
                BillingReservation.action_key.in_(action_keys),
                BillingReservation.state == ReservationState.SETTLED.value,
            )
        )
    )


# ── What the student is told (notification 6.3) ───────────────────────

COST_OVER_RESERVE: Final = "cost_over_reserve"


async def billing_note(
    session: AsyncSession, submission_id: uuid.UUID
) -> dict[str, Any] | None:
    """``{kind, cost_units: F, charged_units: B}`` when the student's review
    cost more than was charged to them and the platform took the rest; else
    ``None``.

    B is what :func:`.charging.finish` charged: the review cost more than its
    price, or than the reserve R. The kind
    keeps its name, ``cost_over_reserve``, for the clients that read it.

    Only for a review the student paid for: what an author pays under a rule
    is not the student's to read.
    """
    reservation = await charging.reservation_of(
        session, ActionKind.REVIEW, review_key(submission_id)
    )
    if reservation is None or reservation.fact_units is None:
        return None
    rows = (
        await session.execute(
            select(BillingMovement.kind, BillingMovement.units).where(
                BillingMovement.account_id == reservation.account_id,
                BillingMovement.action_kind == ActionKind.REVIEW.value,
                BillingMovement.action_key == reservation.action_key,
            )
        )
    ).tuples()
    sums: dict[str, int] = {}
    for kind, units in rows:
        sums[kind] = sums.get(kind, 0) + units
    if not sums.get(MovementKind.PLATFORM_COVERED.value):
        return None
    from course_supporter.storage.orm import BillingAccount

    account = await session.get(BillingAccount, reservation.account_id)
    if account is None or account.kind != AccountKind.STUDENT.value:
        return None
    return {
        "kind": COST_OVER_RESERVE,
        "cost_units": reservation.fact_units,
        "charged_units": sums.get(MovementKind.DEBIT.value, 0),
    }


__all__ = [
    "COST_OVER_RESERVE",
    "InsufficientUnitsError",
    "LedgerFundsPort",
    "PreparationCharge",
    "billing_note",
    "configure",
    "job_ended",
    "node_summary_regeneration_ended",
    "node_summary_regeneration_started",
    "preparation_ended",
    "preparation_started",
    "processing_started",
]
