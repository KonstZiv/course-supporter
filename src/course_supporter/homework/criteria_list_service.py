"""The criteria list of a task version: chosen, composed once, shared (task 08).

Purpose:
    A review needs the criteria of the task version it reviews. The list in
    force is the author's edit when there is one for that version, else the
    model's list. The model's list is composed by an expensive call the author
    pays for, so only the author starts it (M-71): a review reads what is in
    force and never composes. This module says which criteria apply, and for
    the author's request composes the list exactly once (``TASK.md`` section 9,
    decision 2).

Interface:
    :func:`choose_in_force` — the rule "the author's edit for this version,
    else the model's ready list for this version", on rows already read. The
    one place the rule lives; :func:`load_in_force` reads the rows and applies
    it. :func:`has_list_in_force` is the same rule without reading a list,
    :func:`author_edit_in_force` its first half alone, for the portal's tree.
    :class:`StoredCriteria` — for a review, the evaluation stage's and today's
    Mentor's: the list in force, or None. No model behind it.
    :meth:`CriteriaListService.get_or_compose` — for the author's request
    (``workers/criteria_compose.py``, the only caller): the list in force,
    composed on a miss, or :class:`CriteriaUnavailable` with a reason.
    :meth:`CriteriaListService.compose_again` — a new model's list in the place
    of the one there is (M-67).
    :func:`build_criteria_list_service` — the production wiring.
    :func:`claim_is_abandoned` — the one rule for a claim whose claimer is gone.
    :func:`composition_is_lost` — the same for the job of a composition.
    :func:`charge_key` — the key a composition reserves and is charged by.
    :func:`recorded_stop` — how a task's last composition gave up, which the
    author's reading of a task without a list states (task 09b).

Replacing it:
    The service needs a session factory and a composer — anything with the
    two methods of :class:`CriteriaComposer`. Another way of composing a list
    is another composer handed to the constructor; the protocol below does not
    change with it.

The claim protocol:
    It was made for submissions that composed the list themselves. Since M-71
    the author's work is the only composer, one job per task, so a second one is
    a job run again or made in the place of a lost one.

    * A miss — no live row, or a stale version — claims the list: a
      ``pending`` row committed in a short transaction of its own, so every
      other composition sees the claim.
    * The claimer calls the model holding no session — the call may take
      minutes and must pin neither a connection nor a lock — and records
      ``ready`` or ``failed`` in another short transaction.
    * While the model answers, a heartbeat renews the claim's ``claimed_at``
      every :data:`HEARTBEAT_INTERVAL`, each time only if the claim is still
      the claimer's. It stops on every way out of the composition — an answer,
      a failure, a defect, a cancelled job — before the final write.
    * A composition that finds a live claim waits, re-reading the row, and
      takes the list when it is ready; it waits while the heartbeat lives, but
      no longer than :data:`CLAIM_WAIT_LIMIT`. A composition that gave up is
      history (``failed``), so the next composition may claim again, and every
      one waiting for it goes on without a list — without a call of its
      own (``TASK.md`` 3.7).
    * A claim silent for :data:`CLAIM_SILENCE_LIMIT` is abandoned — its claimer
      is gone — and a composition that finds it so, arriving or waiting, takes
      it over by a conditional update of ``claimed_at``; of two that judge it
      abandoned exactly one does. A cancelled composition is not recorded as
      failed: its heartbeat stops, the claim falls silent and is taken over.
    * Whoever loses a race — for a claim or a takeover — waits for the winner;
      a claimer whose claim was taken over writes nothing.

The end of a composition (M-71):
    A task without criteria takes no works, so a composition nobody carries out
    must not look like one that is under way. It has until
    :data:`COMPOSITION_TIME_LIMIT` after its job started: the call is cut off
    then, and a job run again later than that composes nothing. A job past the
    limit, or whose claim has fallen silent, is lost (:func:`composition_is_lost`):
    the author's reading says so, and the button makes a new job in its place.

    A lost job may come back: the queue hands it over again, or its worker was
    only stuck. Whoever is first goes on, under one lock — on the job's row. The
    button closes the job only if it is still lost once the lock is taken
    (``CriteriaEditService.close_lost``). The composition takes the same lock in
    the transaction of every step another one would have to respect: to claim,
    take over or renew a claim, to record a failure, to settle the charge and
    store the list — these two under one lock. A job
    closed meanwhile calls no model, stores nothing (``superseded``) and leaves
    the reserve alone: it is the next job's, or released already.

Composing again (M-67):
    A list in force is composed again only when the author asks, whatever has
    changed around the task since. Until the new list is stored the old one is
    in force, and a submission is reviewed by it without waiting: there is no
    ``pending`` row — the live row of a task is one, and it is the old list's —
    and who composes is said by the ``criteria_composition`` job, one per task.
    The model has answered: one transaction releases the old row and stores the
    new one ``ready``, if the old row is still the live list of the task's
    current version and the job was not cancelled; otherwise nothing is stored
    (``criteria_list_write_refused``) and the calls made are still charged. A
    failure, a cancelled job, a worker that is gone — the old list stays. A
    job run again after it has stored its list finds it, by its time, and
    composes nothing.

    The columns' comments (``task_criteria_lists.concepts_in_input``) still
    name the recomposition there was before M-67, by itself and once, when a
    summary of the course appeared; correcting them takes a migration.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final, Protocol

import structlog
from sqlalchemy import func, select

from course_supporter.agents.criteria_decomposer import CriteriaDecomposerAgent
from course_supporter.billing.charging import job_fact_usd
from course_supporter.billing.estimates import criteria_decomposition_task_chars
from course_supporter.billing.funds import (
    PreparationCharge,
    preparation_ended,
    preparation_started,
)
from course_supporter.config import get_settings
from course_supporter.cost_estimate.hooks import shadow_task_preparation
from course_supporter.cost_estimate.shadow import preparation_key
from course_supporter.criteria_kinds import CriteriaLayer, ListAddress
from course_supporter.criteria_list_state import CriteriaListState
from course_supporter.homework.composition_input import (
    CompositionInput,
    input_fingerprint,
    load_composition_input,
    load_finals,
)
from course_supporter.homework.criteria_form import (
    CRITERIA_FORM_VERSION,
    CriteriaComposition,
    Criterion,
    author_criteria_from_document,
    criteria_from_document,
    criteria_to_document,
)
from course_supporter.llm.error_categories import LadderExhaustedError, LadderStop
from course_supporter.models.source import AssignmentType
from course_supporter.service_logging import get_current_job_id
from course_supporter.storage.job_repository import IN_FLIGHT_STATUSES, JobRepository
from course_supporter.storage.orm import (
    AuthoredDocument,
    DocumentSummary,
    Job,
    NodeSummaryFinal,
    TaskCriteriaList,
    TaskCriteriaOverride,
)
from course_supporter.storage.task_criteria_list_repository import (
    TaskCriteriaListRepository,
)
from course_supporter.storage.task_criteria_override_repository import (
    TaskCriteriaOverrideRepository,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from course_supporter.llm.stage_router import StageRouter

logger = structlog.get_logger(__name__)

CLAIM_POLL_INTERVAL: Final = timedelta(seconds=10)
"""How often a waiting composition re-reads the claim it waits for.

A finished list is picked up within ten seconds — little against a composition
that takes minutes — for one short read per interval.
"""

CLAIM_WAIT_LIMIT: Final = timedelta(minutes=25)
"""How long after a claim a composition still waits for its list.

The heartbeat says whether a claim is alive; this says how long a live one is
worth waiting for. Counted from the claim — the row's ``created_at``, which a
takeover does not reset — not from the waiter's arrival, so a composition that
finds an overdue claim does not wait at all. Twenty-five minutes cover a
healthy composition on the first rung with one retry: DeepSeek with reasoning
on answered in 149 to 707 s in the live runs of task 2.4.17
(``llm/providers/openai_compat.py``), and twice 707 s is under 24 minutes. A
composition still running after that has left the healthy range, and the
waiter reviews without the list rather than hold its worker.
"""

HEARTBEAT_INTERVAL: Final = timedelta(seconds=60)
"""How often a claimer renews its claim while the model is answering.

One short conditional update a minute: cheap against a composition of several
minutes, and often enough that a claimer that is gone falls silent within a
few.
"""

CLAIM_SILENCE_LIMIT: Final = timedelta(minutes=5)
"""How long a claim may stay silent before it counts as abandoned.

Five heartbeat intervals. A live claimer can miss a beat or two — a renewal
delayed by a slow database, or by an event loop busy with other work — but not
five in a row; a claimer that is gone (a deploy that recreated its worker, a
crash, a cancelled job) misses all of them, and its task version waits five
minutes for a new claimer instead of a job's timeout.
"""


COMPOSITION_TIME_LIMIT: Final = timedelta(minutes=45)
"""How long after its job started a composition may still call the model.

A healthy one is over within 24 minutes, a retry included (see
:data:`CLAIM_WAIT_LIMIT`); 45 leave the first rung two full timeouts (900 s
each) and the second rung its turn. Without a limit a stuck walk of the ladder
held the task until the worker's own timeout, six hours.
"""

COMPOSITION_LOST_AFTER: Final = COMPOSITION_TIME_LIMIT + timedelta(minutes=5)
"""How long after its start a job still in flight is certainly nobody's.

The five minutes are for the writes after the last call and for the difference
between the database's clock and the worker's.
"""

DISPATCH_LIMIT: Final = timedelta(minutes=5)
"""How long a queued job may be without the queue's id before it counts as lost.

The id is written right after the job is handed over; a job without one for
minutes never reached the queue. A job that did may wait its turn for hours.
"""


def claim_is_abandoned(
    claimed_at: datetime,
    now: datetime,
    *,
    abandoned_after: timedelta = CLAIM_SILENCE_LIMIT,
) -> bool:
    """Has a claim's claimer been silent so long that it counts as gone?

    The one rule: a composition that finds or waits for a claim takes it over
    when this says so (:meth:`CriteriaListService._wait`), and the author's
    reading and request do not take a claim for a live one when it says so
    (``criteria_edit_service``). ``now`` is the database's clock, the one
    ``claimed_at`` is written by.
    """
    return now - claimed_at >= abandoned_after


def composition_is_lost(
    job: Job, *, claim: TaskCriteriaList | None, now: datetime
) -> bool:
    """Is a composition's job, still in flight by its row, carried out by nobody?

    A worker that is killed, or a job cut off by the worker's timeout, leaves
    the row in flight until a worker starts again — or longer: the queue holds
    the job for the dead worker for hours. The row's own times tell sooner.

    * Queued: it never reached the queue (:data:`DISPATCH_LIMIT`), or waits
      longer than the queue keeps a job.
    * Running: the claim it made has fallen silent (:func:`claim_is_abandoned`);
      or, where there is no claim to listen to — a new list beside the old one —
      it is past :data:`COMPOSITION_LOST_AFTER`.

    Args:
        job: A ``criteria_composition`` job in flight.
        claim: The latest list row of the task's version, if any.
        now: The database's clock.
    """
    if job.started_at is None:
        waited = now - job.queued_at
        kept = timedelta(hours=get_settings().intake_job_expires_hours)
        return waited >= (DISPATCH_LIMIT if job.arq_job_id is None else kept)
    if now - job.started_at >= COMPOSITION_LOST_AFTER:
        return True
    return (
        claim is not None
        and claim.deleted_at is None
        and claim.state == CriteriaListState.PENDING
        and claim.claimed_at >= job.started_at
        and claim_is_abandoned(claim.claimed_at, now)
    )


@dataclass(frozen=True, slots=True)
class CriteriaInForce:
    """The criteria a review of a task version uses.

    Attributes:
        criteria: The criteria, in the task-08 form; the author's each with
            ``must_by_author`` (``criteria_form.author_criteria_from_document``).
        layer: The author's edit or the model's list.
        source_id: The row they were read from — ``task_criteria_overrides``
            for the author's layer, ``task_criteria_lists`` for the model's. A
            verdict names a criterion by this pair (``TASK.md`` section 9,
            decision 21): identifiers are stable within one list, not across
            the lists of one version.
        same_as: The addresses of the task's other lists that are the same as
            this one (``same_list.same_lists``), for a review that looks back
            at earlier attempts; empty where nobody asked.
    """

    criteria: tuple[Criterion, ...]
    layer: CriteriaLayer
    source_id: uuid.UUID
    same_as: frozenset[ListAddress] = frozenset()

    @property
    def addresses(self) -> frozenset[ListAddress]:
        """Every address a verdict on this list may carry, its own among them."""
        return self.same_as | {(self.layer, self.source_id)}


class UnavailableReason(StrEnum):
    """Why a request to compose brought no list."""

    TASK_NOT_READY = "task_not_ready"
    """Not a live, ingested task version: there is nothing to compose from."""

    COMPOSITION_FAILED = "composition_failed"
    """The composition this job ran, or waited for, gave up."""

    WAIT_EXHAUSTED = "wait_exhausted"
    """Another job's composition did not finish within the wait."""

    SUPERSEDED = "superseded"
    """The request does not hold any more: its job was closed, or — for a list
    asked for again — the task or its list changed while the model answered."""


@dataclass(frozen=True, slots=True)
class CriteriaUnavailable:
    """The request brought no list; the author may ask again.

    ``stop`` — how the model's ladder gave up, of a ``COMPOSITION_FAILED``
    alone; None when the composition broke on a defect.
    """

    reason: UnavailableReason
    stop: LadderStop | None = None


class CriteriaComposer(Protocol):
    """What the service needs from whoever composes a list."""

    async def compose(
        self,
        *,
        task_title: str,
        task_description: str,
        task_text: str,
        task_type: str,
        language: str | None,
        node_description: str,
        node_concepts: Sequence[str],
        root_concepts: Sequence[str],
        author_guide: str,
        learning_objectives: Sequence[str],
        success_criteria: Sequence[str],
        common_mistakes: Sequence[str],
    ) -> CriteriaComposition: ...

    def prompt_hash(self) -> str: ...


CRITERIA_TASK_TYPES: Final = frozenset(
    {
        AssignmentType.SHORT_TASK.value,
        AssignmentType.TASK.value,
        AssignmentType.PROJECT.value,
    }
)
"""The assignment types a criteria list belongs to — every one but the test."""


def author_edit_in_force(
    document: AuthoredDocument, override: TaskCriteriaOverride | None
) -> CriteriaInForce | None:
    """The author's edit, when it was written for the document's current version.

    An edit of an earlier version is not carried over (``TASK.md`` 3.6). For
    a reader that needs only what the author's own marks decide — the pass
    threshold — and not the model's list.

    Raises:
        pydantic.ValidationError: The stored edit does not read.
    """
    if override is None or not _edit_applies(document, override):
        return None
    return CriteriaInForce(
        criteria=author_criteria_from_document(override.criteria),
        layer=CriteriaLayer.AUTHOR,
        source_id=override.id,
    )


def choose_in_force(
    document: AuthoredDocument,
    *,
    machine: TaskCriteriaList | None,
    override: TaskCriteriaOverride | None,
) -> CriteriaInForce | None:
    """The list in force for the document's current version, or None.

    The author's edit wins when it is in force (:func:`author_edit_in_force`).
    Otherwise the model's list, if it is ready and composed for this version.

    Args:
        document: The task, with its current ``content_hash`` and ``task_type``.
        machine: The task's live ``task_criteria_lists`` row, if any.
        override: The task's live ``task_criteria_overrides`` row, if any.
    """
    edited = author_edit_in_force(document, override)
    if edited is not None:
        return edited
    if (
        machine is not None
        and _list_applies(document, machine)
        and machine.criteria is not None  # a ready row always has them
    ):
        return CriteriaInForce(
            criteria=criteria_from_document(machine.criteria),
            layer=CriteriaLayer.MODEL,
            source_id=machine.id,
        )
    return None


def has_list_in_force(
    document: AuthoredDocument,
    *,
    machine: TaskCriteriaList | None,
    override: TaskCriteriaOverride | None,
) -> bool:
    """Is there a list in force — :func:`choose_in_force` without reading one.

    Of the rows only the version, the state and the life are read, so a caller
    that asks about a whole course need not load the criteria.
    """
    return (override is not None and _edit_applies(document, override)) or (
        machine is not None and _list_applies(document, machine)
    )


async def load_in_force(
    session: AsyncSession, authored_document_id: uuid.UUID
) -> CriteriaInForce | None:
    """Read a task's rows and apply :func:`choose_in_force`; no model call."""
    document = await session.get(AuthoredDocument, authored_document_id)
    if document is None or document.deleted_at is not None:
        return None
    return choose_in_force(
        document,
        machine=await TaskCriteriaListRepository(session).get_live(
            authored_document_id
        ),
        override=await TaskCriteriaOverrideRepository(session).get_live(
            authored_document_id
        ),
    )


class StoredCriteria:
    """The criteria a review uses, as stored; nothing is composed here (M-71)."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        """``session_factory`` — each reading is a short session of its own: the
        caller's may hold the task as it was before the author changed it."""
        self._session_factory = session_factory

    async def in_force(self, authored_document_id: uuid.UUID) -> CriteriaInForce | None:
        """The list in force for the task's present version, or None."""
        async with self._session_factory() as session:
            return await load_in_force(session, authored_document_id)


async def has_ready_summary(
    session: AsyncSession, authored_document_id: uuid.UUID
) -> bool:
    """Is the task processed — does it have a ready summary to compose from?

    The content guard of today's cache, and the one reason a list cannot even
    be tried: a task that is not ingested has nothing to compose from.
    """
    ready_summary = await session.scalar(
        select(DocumentSummary.id).where(
            DocumentSummary.authored_document_id == authored_document_id,
            DocumentSummary.deleted_at.is_(None),
            DocumentSummary.status == "ready",
        )
    )
    return ready_summary is not None


def recorded_stop(failure_reason: str | None) -> LadderStop | None:
    """How a failed composition ended, as its row recorded it; None for a defect.

    The reading half of what :meth:`CriteriaListService._compose` writes —
    ``"<ending>: <message>"`` when the model's ladder gave up, ``"error:
    <type>"`` when the code broke — kept beside the writer, and locked against
    it by a test that fails a composition each way and reads the row back.

    >>> recorded_stop("output_ceiling: the answer was cut at its ceiling")
    <LadderStop.OUTPUT_CEILING: 'output_ceiling'>
    >>> recorded_stop("error: KeyError") is None
    True
    """
    head = (failure_reason or "").partition(":")[0]
    try:
        return LadderStop(head)
    except ValueError:
        return None


_CHARGED_KIND: Final = "criteria_decomposition"


def charge_key(
    authored_document_id: uuid.UUID,
    content_hash: str,
    *,
    again: uuid.UUID | None = None,
) -> str:
    """The key a composition reserves and is charged by.

    The first list of a version has one key, whoever composes it: a job made in
    the place of a lost one takes over its reserve. A list composed again is an
    action of its own, by the job that was asked for it (``again``).
    """
    return preparation_key(
        authored_document_id, _charged_as(content_hash, again), _CHARGED_KIND
    )


def _charged_as(content_hash: str, again: uuid.UUID | None) -> str:
    return content_hash if again is None else f"{content_hash}:{again}"


def _edit_applies(document: AuthoredDocument, override: TaskCriteriaOverride) -> bool:
    return override.deleted_at is None and _is_current(override, document)


def _list_applies(document: AuthoredDocument, machine: TaskCriteriaList) -> bool:
    return (
        machine.deleted_at is None
        and machine.state == CriteriaListState.READY
        and _is_current(machine, document)
    )


def _is_current(
    row: TaskCriteriaList | TaskCriteriaOverride, document: AuthoredDocument
) -> bool:
    return (
        row.source_content_hash == document.content_hash
        and row.source_task_type == document.task_type
    )


@dataclass(frozen=True, slots=True)
class _Snapshot:
    """What one read of a task says, before anything is decided.

    ``content_hash`` and ``task_type`` are the document's, taken once they are
    known to be set: they are the version key a claim is made for.
    ``charged_as`` is the version part of the composition's charge
    (:func:`charge_key`). ``job_id`` — the author's request that is being carried
    out, the row every step locks; None without one.
    ``price_cap_units`` is the price the author agreed to; None for a job queued
    before prices were kept or while the price could not be told
    (``billing.funds.preparation_started``). ``deadline`` — when the call is
    cut off; None, never.
    """

    document: AuthoredDocument
    content_hash: str
    charged_as: str
    task_type: str
    live: TaskCriteriaList | None
    override: TaskCriteriaOverride | None
    node_final: NodeSummaryFinal | None
    root_final: NodeSummaryFinal | None
    now: datetime
    job_id: uuid.UUID | None = None
    price_cap_units: int | None = None
    deadline: datetime | None = None

    @property
    def concepts_available(self) -> bool:
        """Whether a node or root summary — the source of concepts — exists."""
        return self.node_final is not None or self.root_final is not None


@dataclass(frozen=True, slots=True)
class _Composed:
    """What the model answered, what it was asked, and what is to be paid for it.

    ``charge`` and ``fact_usd`` are settled together with the storing of the list
    (:meth:`CriteriaListService._end`).
    """

    given: CompositionInput
    composition: CriteriaComposition
    prompt_hash: str
    concepts_available: bool
    charge: PreparationCharge | None
    fact_usd: Decimal | None

    def as_stored(self) -> dict[str, Any]:
        """The columns of a ``ready`` row."""
        return {
            "criteria": criteria_to_document(self.composition.criteria),
            "contradictions": list(self.composition.contradictions),
            "concepts_in_input": self.concepts_available,
            "dropped_concept_count": self.composition.dropped_concept_count,
            "input_fingerprint": input_fingerprint(self.given),
        }


@dataclass(slots=True)
class _Claim:
    """The claim this composition holds; its heartbeat moves ``claimed_at``."""

    list_id: uuid.UUID
    claimed_at: datetime


class _JobClosedError(Exception):
    """The job being carried out is not in flight any more: nothing to go on for."""


class CriteriaListService:
    """The list the author asked for, composed on a miss exactly once."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        composer: CriteriaComposer,
        *,
        abandoned_after: timedelta = CLAIM_SILENCE_LIMIT,
        heartbeat_interval: timedelta = HEARTBEAT_INTERVAL,
        wait_limit: timedelta = CLAIM_WAIT_LIMIT,
        poll_interval: timedelta = CLAIM_POLL_INTERVAL,
        shadow_estimate: bool = False,
    ) -> None:
        """Wire the service.

        Args:
            session_factory: Every step opens and closes its own short session;
                none is held across the model call.
            composer: Composes a list on a miss.
            abandoned_after: How long a claim may stay silent before it counts
                as abandoned.
            heartbeat_interval: How often a claimer renews its claim.
            wait_limit: How long after a claim a composition waits for it.
            poll_interval: How often a waiting composition re-reads the claim.
            shadow_estimate: Write the shadow price estimate of a composition
                before its model call (BIL-D), and charge the author for it.
        """
        self._session_factory = session_factory
        self._composer = composer
        self._abandoned_after = abandoned_after
        self._heartbeat_interval = heartbeat_interval
        self._wait_limit = wait_limit
        self._poll_interval = poll_interval
        self._shadow_estimate = shadow_estimate

    async def get_or_compose(
        self,
        authored_document_id: uuid.UUID,
        *,
        job_id: uuid.UUID | None = None,
        price_cap_units: int | None = None,
        deadline: datetime | None = None,
    ) -> CriteriaInForce | CriteriaUnavailable:
        """The criteria of the task's current version, composed if there are none.

        Returns the list in force; on a miss composes the model's list first —
        at most once per version, however many ask together.

        Args:
            authored_document_id: The task.
            job_id: The author's request; once its job is closed, nothing is
                composed for it.
            price_cap_units: The price the author agreed to; a composition made
                here is charged no more.
            deadline: When a composition made here is cut off.

        Returns:
            The list in force, or why there is none.

        Raises:
            Exception: A defect in composing (not a model's failure — that is
                :class:`CriteriaUnavailable`) propagates after the claim is
                recorded as failed, so the version is not left blocked.
        """
        async with self._session_factory() as session:
            snapshot = await self._read(session, authored_document_id)
        if snapshot is None:
            return self._unavailable(
                authored_document_id, UnavailableReason.TASK_NOT_READY
            )
        in_force = choose_in_force(
            snapshot.document, machine=snapshot.live, override=snapshot.override
        )
        if in_force is not None:
            return in_force
        return await self._unless_closed(
            self._compose_missing,
            replace(
                snapshot,
                job_id=job_id,
                price_cap_units=price_cap_units,
                deadline=deadline,
            ),
        )

    async def compose_again(
        self,
        authored_document_id: uuid.UUID,
        *,
        job_id: uuid.UUID,
        price_cap_units: int | None = None,
        deadline: datetime | None = None,
    ) -> CriteriaInForce | CriteriaUnavailable:
        """A new model's list for the task's current version, as its author asked.

        The model's list there is stays the live one until the new one takes
        its place (see the module); the author's edit is not touched and stays
        in force over both. A version without a model's list — the author's
        edit alone, or nothing any more — has one composed by the ordinary
        claim.

        Args:
            authored_document_id: The task.
            job_id: The author's request. A composition asked for again is
                charged as an action of its own: by the key of the version's
                first list, already settled, it would be free.
            price_cap_units: The price the author agreed to; the composition
                is charged no more.
            deadline: When the composition is cut off; the old list then stays.

        Returns:
            The new list — in force unless the author has an edit; or why there
            is none.

        Raises:
            Exception: A defect in composing or in storing; the old list stays.
        """
        async with self._session_factory() as session:
            snapshot = await self._read(session, authored_document_id)
            job = await JobRepository(session).get_by_id(job_id)
        if snapshot is None:
            return self._unavailable(
                authored_document_id, UnavailableReason.TASK_NOT_READY
            )
        old = snapshot.live
        if old is not None and job is not None and old.created_at > job.queued_at:
            # The worker was stopped after the swap and runs the job again: the
            # list asked for is this one.
            stored = choose_in_force(snapshot.document, machine=old, override=None)
            if stored is not None:
                return stored
        snapshot = replace(
            snapshot,
            charged_as=_charged_as(snapshot.content_hash, job_id),
            job_id=job_id,
            price_cap_units=price_cap_units,
            deadline=deadline,
        )
        if (
            old is not None
            and old.state == CriteriaListState.READY
            and _is_current(old, snapshot.document)
        ):
            return await self._unless_closed(self._compose_in_place_of, snapshot)
        return await self._unless_closed(self._compose_missing, snapshot)

    async def _unless_closed(
        self,
        compose: Callable[
            [_Snapshot], Awaitable[CriteriaInForce | CriteriaUnavailable]
        ],
        snapshot: _Snapshot,
    ) -> CriteriaInForce | CriteriaUnavailable:
        try:
            return await compose(snapshot)
        except _JobClosedError:
            return self._unavailable(snapshot.document.id, UnavailableReason.SUPERSEDED)

    async def _compose_missing(
        self, snapshot: _Snapshot
    ) -> CriteriaInForce | CriteriaUnavailable:
        """The model's list of a version that has none: one claim, one call."""
        document, live = snapshot.document, snapshot.live
        if (
            live is not None
            and live.state == CriteriaListState.PENDING
            and _is_current(live, document)
        ):
            # Another composition's claim: wait for it — or take it over, if it
            # has gone silent.
            return await self._wait(live.id, snapshot)

        # A miss: no live row, or a stale version (a claim of one included — its
        # claimer's write is refused once the row is released).
        claimed = await self._claim(snapshot)
        if claimed is None:
            return self._unavailable(document.id, UnavailableReason.TASK_NOT_READY)
        if isinstance(claimed, uuid.UUID):
            return await self._wait(claimed, snapshot)
        return await self._compose(snapshot, *claimed)

    # ── Reading ─────────────────────────────────────────────────────

    async def _read(
        self, session: AsyncSession, authored_document_id: uuid.UUID
    ) -> _Snapshot | None:
        document = await session.get(AuthoredDocument, authored_document_id)
        if document is None or document.deleted_at is not None:
            return None
        task_type, content_hash = document.task_type, document.content_hash
        if task_type is None or content_hash is None:
            return None
        if not await has_ready_summary(session, authored_document_id):
            return None
        node_final, root_final = await load_finals(session, document)
        return _Snapshot(
            document=document,
            content_hash=content_hash,
            charged_as=content_hash,
            task_type=task_type,
            live=await TaskCriteriaListRepository(session).get_live(
                authored_document_id
            ),
            override=await TaskCriteriaOverrideRepository(session).get_live(
                authored_document_id
            ),
            node_final=node_final,
            root_final=root_final,
            # The database's clock, the one claimed_at is written by — an age
            # read against the application's clock would carry its skew.
            now=await _database_now(session),
        )

    # ── The job being carried out ───────────────────────────────────

    async def _locked_status(
        self, session: AsyncSession, snapshot: _Snapshot
    ) -> str | None:
        """The status of the job, its row locked until ``session`` commits.

        None without a job: a composition nobody asked for by one.
        """
        if snapshot.job_id is None:
            return None
        job = await JobRepository(session).lock(snapshot.job_id)
        return job.status if job is not None else "failed"

    async def _require_in_flight(
        self, session: AsyncSession, snapshot: _Snapshot
    ) -> None:
        """Lock the job's row and go on only while the job is in flight."""
        status = await self._locked_status(session, snapshot)
        if status is not None and status not in IN_FLIGHT_STATUSES:
            raise _JobClosedError

    # ── Claiming ────────────────────────────────────────────────────

    async def _claim(
        self, snapshot: _Snapshot
    ) -> tuple[uuid.UUID, datetime] | uuid.UUID | None:
        """Claim the version, releasing the live row the snapshot found stale.

        Returns:
            The claim — row id and ``claimed_at``; or, when another composition
            claimed first, that one's row id; or None when the task's
            rows are gone (the task was deleted meanwhile).
        """
        document, release = snapshot.document, snapshot.live
        async with self._session_factory() as session:
            await self._require_in_flight(session, snapshot)
            repo = TaskCriteriaListRepository(session)
            if release is not None:
                await repo.release(release.id)
            row = await repo.claim(
                authored_document_id=document.id,
                source_content_hash=snapshot.content_hash,
                source_task_type=snapshot.task_type,
                form_version=CRITERIA_FORM_VERSION,
            )
            if row is None:
                # Lost the race. The winner's row is read in the same breath,
                # so even a winner that has already given up is found.
                winner = await _latest_row_id(session, document.id)
                await session.rollback()
                return winner
            claim = (row.id, row.claimed_at)
            await session.commit()
        logger.info(
            "criteria_list_claimed",
            authored_document_id=str(document.id),
            list_id=str(claim[0]),
            released=str(release.id) if release is not None else None,
        )
        return claim

    async def _take_over(
        self, live: TaskCriteriaList, snapshot: _Snapshot
    ) -> datetime | None:
        async with self._session_factory() as session:
            await self._require_in_flight(session, snapshot)
            claimed_at = await TaskCriteriaListRepository(session).take_over(
                live.id, seen_claimed_at=live.claimed_at
            )
            await session.commit()
        if claimed_at is not None:
            logger.warning(
                "criteria_list_claim_taken_over",
                authored_document_id=str(snapshot.document.id),
                list_id=str(live.id),
                abandoned_claim_at=live.claimed_at.isoformat(),
            )
        return claimed_at

    # ── Composing ───────────────────────────────────────────────────

    async def _compose(
        self, snapshot: _Snapshot, list_id: uuid.UUID, claimed_at: datetime
    ) -> CriteriaInForce | CriteriaUnavailable:
        document = snapshot.document
        claim = _Claim(list_id, claimed_at)
        stop = asyncio.Event()
        heartbeat = asyncio.create_task(self._heartbeat(claim, stop, snapshot))
        try:
            try:
                composed = await self._ask_the_model(snapshot)
            finally:
                # Every way out stops the heartbeat, a cancelled job included,
                # and before the final write: the write must hold the claim time
                # the heartbeat wrote last.
                stop.set()
                await heartbeat
        except LadderExhaustedError as exc:
            await self._fail(claim, f"{exc.stop.value}: {exc}", snapshot)
            return self._unavailable(
                document.id, UnavailableReason.COMPOSITION_FAILED, stop=exc.stop
            )
        except Exception as exc:
            # A defect rather than a model's failure. Recording it keeps the
            # version from waiting for the claim to fall silent; raising keeps
            # the defect visible. A cancelled job is neither: its claim is left
            # to fall silent and be taken over.
            await self._fail(claim, f"error: {type(exc).__name__}", snapshot)
            raise

        async with self._session_factory() as session:
            closed = (
                await self._end(
                    session, snapshot, composed.charge, fact_usd=composed.fact_usd
                )
                == "failed"
            )
            stored = not closed and await TaskCriteriaListRepository(
                session
            ).mark_ready(list_id, claimed_at=claim.claimed_at, **composed.as_stored())
            await session.commit()
        if closed:
            self._write_refused(document.id, list_id)
            raise _JobClosedError
        if not stored:
            # The claim was taken over while the model was answering; the list
            # belongs to the new claimer, and this answer is not written.
            self._write_refused(document.id, list_id)
            return await self._wait(list_id, snapshot)
        return self._stored(document.id, list_id, composed)

    async def _compose_in_place_of(
        self, snapshot: _Snapshot
    ) -> CriteriaInForce | CriteriaUnavailable:
        """Compose a new list while the live one is in force, then swap the two."""
        document_id, old = snapshot.document.id, snapshot.live
        assert old is not None  # the caller's condition
        async with self._session_factory() as session:
            await self._require_in_flight(session, snapshot)
        try:
            composed = await self._ask_the_model(snapshot)
        except LadderExhaustedError as exc:
            logger.warning(
                "criteria_list_replacement_failed",
                authored_document_id=str(document_id),
                list_id=str(old.id),
                reason=exc.stop.value,
            )
            return self._unavailable(
                document_id, UnavailableReason.COMPOSITION_FAILED, stop=exc.stop
            )
        async with self._session_factory() as session:
            status = await self._end(
                session, snapshot, composed.charge, fact_usd=composed.fact_usd
            )
            new_id = (
                None
                if status not in IN_FLIGHT_STATUSES
                else await TaskCriteriaListRepository(session).replace_ready(
                    old.id, form_version=CRITERIA_FORM_VERSION, **composed.as_stored()
                )
            )
            await session.commit()
        if new_id is None:
            self._write_refused(document_id, old.id)
            return self._unavailable(document_id, UnavailableReason.SUPERSEDED)
        return self._stored(document_id, new_id, composed, replaced=old.id)

    async def _ask_the_model(self, snapshot: _Snapshot) -> _Composed:
        """Read the input, reserve, call the model and read what the call cost.

        A failure releases the reserve and is raised; a call cut off by the
        deadline is one, of the kind that may pass. A cancelled call keeps the
        reserve: the job that runs the composition again settles it. An answer
        is paid for by the caller, as it stores the list (:meth:`_end`).
        """
        document = snapshot.document
        async with self._session_factory() as session:
            given = await load_composition_input(
                session,
                document,
                node_final=snapshot.node_final,
                root_final=snapshot.root_final,
            )
        prompt_hash = self._composer.prompt_hash()
        charge: PreparationCharge | None = None
        if self._shadow_estimate:
            task_chars = criteria_decomposition_task_chars(given)
            # Never raises; its own transaction (cost_estimate/shadow.py).
            await shadow_task_preparation(
                kind=_CHARGED_KIND,
                authored_document_id=document.id,
                version=snapshot.charged_as,
                task_chars=task_chars,
                session_factory=self._session_factory,
            )
            # The author's charge (BIL-E). No threshold here: the button checks
            # it in its route, and the price it showed is the most the end
            # charges. Never raises.
            charge = await preparation_started(
                self._session_factory,
                document=document,
                kind=_CHARGED_KIND,
                version=snapshot.charged_as,
                task_chars=task_chars,
                price_cap_units=snapshot.price_cap_units,
            )
        try:
            left = _seconds_until(snapshot.deadline)
            if left is not None and left <= 0:  # a job run again, too late
                raise TimeoutError
            async with asyncio.timeout(left):
                composition = await self._composer.compose(**asdict(given))
        except TimeoutError as exc:
            await self._release(snapshot, charge)
            raise _out_of_time() from exc
        except Exception:
            await self._release(snapshot, charge)
            raise
        return _Composed(
            given,
            composition,
            prompt_hash,
            snapshot.concepts_available,
            charge,
            await self._fact_usd(charge),
        )

    @staticmethod
    def _stored(
        authored_document_id: uuid.UUID,
        list_id: uuid.UUID,
        composed: _Composed,
        *,
        replaced: uuid.UUID | None = None,
    ) -> CriteriaInForce:
        composition = composed.composition
        logger.info(
            "criteria_list_composed",
            authored_document_id=str(authored_document_id),
            list_id=str(list_id),
            replaced=str(replaced) if replaced is not None else None,
            criteria_count=len(composition.criteria),
            dropped_concept_count=composition.dropped_concept_count,
            concepts_in_input=composed.concepts_available,
            author_guide_chars=len(composed.given.author_guide),
            prompt_hash=composed.prompt_hash,
        )
        return CriteriaInForce(
            criteria=composition.criteria,
            layer=CriteriaLayer.MODEL,
            source_id=list_id,
        )

    @staticmethod
    def _write_refused(authored_document_id: uuid.UUID, list_id: uuid.UUID) -> None:
        logger.warning(
            "criteria_list_write_refused",
            authored_document_id=str(authored_document_id),
            list_id=str(list_id),
        )

    async def _fact_usd(self, charge: PreparationCharge | None) -> Decimal | None:
        """What the composition cost: this job's calls of the stage (BIL-E)."""
        job_id = get_current_job_id()
        if charge is None or job_id is None:
            return None
        async with self._session_factory() as session:
            return await job_fact_usd(session, job_id, action=_CHARGED_KIND)

    async def _end(
        self,
        session: AsyncSession,
        snapshot: _Snapshot,
        charge: PreparationCharge | None,
        *,
        fact_usd: Decimal | None,
    ) -> str | None:
        """Settle or release the reserve, unless the job was closed meanwhile.

        Returns the job's status. Its row stays locked until ``session`` commits,
        so what the caller stores there and the charge are one step to a request
        that would close the job: it finds both done, or neither. Otherwise it
        could close a job already paid for whose list is not stored yet, and the
        author would pay for the next one too.
        """
        status = await self._locked_status(session, snapshot)
        if charge is not None and status == "failed":
            logger.warning("criteria_charge_left_to_next", key=charge.action_key)
        elif charge is not None:
            await preparation_ended(self._session_factory, charge, fact_usd=fact_usd)
        return status

    async def _release(
        self, snapshot: _Snapshot, charge: PreparationCharge | None
    ) -> None:
        async with self._session_factory() as session:
            await self._end(session, snapshot, charge, fact_usd=None)

    async def _fail(self, claim: _Claim, reason: str, snapshot: _Snapshot) -> None:
        """Record that the composition gave up; the claim of a closed job is the
        next one's, which may be waiting for it already: it is left alone."""
        async with self._session_factory() as session:
            closed = await self._locked_status(session, snapshot) == "failed"
            recorded = not closed and await TaskCriteriaListRepository(
                session
            ).mark_failed(
                claim.list_id, claimed_at=claim.claimed_at, failure_reason=reason
            )
            await session.commit()
        logger.warning(
            "criteria_list_failed",
            list_id=str(claim.list_id),
            reason=reason,
            recorded=recorded,
        )

    async def _heartbeat(
        self, claim: _Claim, stop: asyncio.Event, snapshot: _Snapshot
    ) -> None:
        """Renew the claim every interval until stopped, or until it is lost.

        A job closed meanwhile has lost it too: its claim falls silent, and the
        next job takes it over.
        """
        interval = self._heartbeat_interval.total_seconds()
        while not await _stopped_within(stop, interval):
            try:
                async with self._session_factory() as session:
                    await self._require_in_flight(session, snapshot)
                    renewed = await TaskCriteriaListRepository(session).renew(
                        claim.list_id, claimed_at=claim.claimed_at
                    )
                    await session.commit()
            except _JobClosedError:
                renewed = None
            except Exception as exc:
                # A missed beat, not a lost claim: the next one tries again,
                # and only a claim silent for the whole limit is abandoned.
                logger.warning(
                    "criteria_list_heartbeat_failed",
                    list_id=str(claim.list_id),
                    error=type(exc).__name__,
                )
                continue
            if renewed is None:
                # Taken over, or the job is closed: the claim is somebody else's,
                # and this claimer's final write will be refused.
                logger.warning(
                    "criteria_list_heartbeat_lost", list_id=str(claim.list_id)
                )
                return
            claim.claimed_at = renewed

    # ── Waiting ─────────────────────────────────────────────────────

    async def _wait(
        self, list_id: uuid.UUID, snapshot: _Snapshot
    ) -> CriteriaInForce | CriteriaUnavailable:
        """Wait for another composition's claim: its list, its failure, its silence.

        Ends with the list once it is ready; without one when the composition
        failed, when the row was released for a newer version, or when the claim
        is older than the wait limit. A claim that has gone silent is taken over
        here — by a waiting composition as by an arriving one.
        """
        document_id = snapshot.document.id
        while True:
            async with self._session_factory() as session:
                row = await TaskCriteriaListRepository(session).get_by_id(list_id)
                now = await _database_now(session)
            if row is None:
                return self._unavailable(document_id, UnavailableReason.TASK_NOT_READY)
            if (
                row.state == CriteriaListState.READY
                and row.deleted_at is None
                and row.criteria is not None
            ):
                return CriteriaInForce(
                    criteria=criteria_from_document(row.criteria),
                    layer=CriteriaLayer.MODEL,
                    source_id=row.id,
                )
            if row.state == CriteriaListState.FAILED:
                return self._unavailable(
                    document_id,
                    UnavailableReason.COMPOSITION_FAILED,
                    stop=recorded_stop(row.failure_reason),
                )
            if row.deleted_at is not None:
                # Released for a newer version: this list is not coming.
                return self._unavailable(document_id, UnavailableReason.WAIT_EXHAUSTED)
            if claim_is_abandoned(
                row.claimed_at, now, abandoned_after=self._abandoned_after
            ):
                claimed_at = await self._take_over(row, snapshot)
                if claimed_at is not None:
                    return await self._compose(snapshot, row.id, claimed_at)
                continue  # taken over by another composition: wait
            if now - row.created_at >= self._wait_limit:
                return self._unavailable(document_id, UnavailableReason.WAIT_EXHAUSTED)
            await asyncio.sleep(self._poll_interval.total_seconds())

    @staticmethod
    def _unavailable(
        authored_document_id: uuid.UUID,
        reason: UnavailableReason,
        *,
        stop: LadderStop | None = None,
    ) -> CriteriaUnavailable:
        logger.info(
            "criteria_list_unavailable",
            authored_document_id=str(authored_document_id),
            reason=reason.value,
        )
        return CriteriaUnavailable(reason, stop)


def _out_of_time() -> LadderExhaustedError:
    """The end of a composition its deadline cut off: one that may pass."""
    return LadderExhaustedError(
        "criteria_decomposition", [("-", "-", "the composition is out of time")]
    )


def _seconds_until(deadline: datetime | None) -> float | None:
    return None if deadline is None else (deadline - datetime.now(UTC)).total_seconds()


async def _database_now(session: AsyncSession) -> datetime:
    now: datetime = (await session.execute(select(func.now()))).scalar_one()
    return now


async def _stopped_within(stop: asyncio.Event, seconds: float) -> bool:
    """Wait up to ``seconds`` for ``stop``; whether it was set."""
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except TimeoutError:
        return False
    return True


async def _latest_row_id(
    session: AsyncSession, authored_document_id: uuid.UUID
) -> uuid.UUID | None:
    """The task's most recent list row — the live one, or the one just given up."""
    row_id: uuid.UUID | None = await session.scalar(
        select(TaskCriteriaList.id)
        .where(TaskCriteriaList.authored_document_id == authored_document_id)
        .order_by(TaskCriteriaList.created_at.desc(), TaskCriteriaList.id.desc())
        .limit(1)
    )
    return row_id


def build_criteria_list_service(
    session_factory: async_sessionmaker[AsyncSession],
    stage_router: StageRouter,
    *,
    shadow_estimate: bool = False,
) -> CriteriaListService:
    """Wire the service with the production composer and the default timings.

    ``shadow_estimate``: see :class:`CriteriaListService` (BIL-D).
    """
    return CriteriaListService(
        session_factory,
        CriteriaDecomposerAgent(stage_router),
        shadow_estimate=shadow_estimate,
    )
