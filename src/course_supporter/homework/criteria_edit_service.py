"""The author's edit of a task's criteria list (mentor-rebuild task 08).

Purpose:
    The author reads what the criteria of a task version are — the model's
    list, their own edit, the list in force and the contradictions the model
    found — and replaces the edit whole or resets it (``TASK.md`` 3.6). This
    service decides what the routes of ``api/routes/criteria.py`` answer; the
    routes are HTTP around it.

Interface:
    :class:`CriteriaEditService` — :meth:`~CriteriaEditService.read`,
    :meth:`~CriteriaEditService.replace`, :meth:`~CriteriaEditService.reset`
    and :meth:`~CriteriaEditService.keep` (M-67), each answering the
    :class:`CriteriaView` the author reads, or raising
    :class:`CriteriaRefusedError` with one :class:`CriteriaRefusalCode` per
    reason. :meth:`~CriteriaEditService.read_section` — the same reading of
    every task of a section at once (:class:`CriteriaSection`), and what its
    two buttons compose.
    :func:`apply_edit` — the author's criteria against the list they edit:
    identifiers kept or assigned, check methods and concepts checked. Pure:
    the service reads what it needs and stores what it returns.
    :func:`mark_must_by_author` — which "must" criteria of the edit the author
    made mandatory themselves (2026-11-17). Pure, as :func:`apply_edit`.

The rules:
    * Nothing is composed here. A list is composed by the work the author asks
      for (:meth:`CriteriaEditService.compose_asked` reads the state for it) and
      by nothing else (M-71); until it has, the reading says so, an edit is
      refused — there is nothing to edit yet — and the task takes no students'
      works (``criteria_door``).
    * While no list is in force, the reading says truthfully why — not yet
      asked for, being composed (the author's request queued or running, or a
      composition's claim), or not composed and for what reason — how many
      students' works wait for it, and what the author can do
      (:class:`CriteriaReasonCode`; task 09b, ``PRE-FLIGHT.md`` 9.2). A
      composition its worker left is not under way
      (``criteria_list_service.composition_is_lost``): it is one that gave up
      for a reason that may pass, and a new request takes its place.
    * What lost compositions left does not stand in the way of the next one: the
      units in their reserves count as available for the request (:class:`Left`),
      and the request closes its job under the lock the composition itself
      respects (:meth:`CriteriaEditService.close_lost`).
    * What the database says of a task is read once, for all the rules
      together (:class:`_Facts`), and for many tasks at once: the status, what
      a request to compose does and its price are the same rules whoever asks —
      the button of a task or of its section.
    * A list in force stays until the author asks for another
      (``compose_asked(again=True)``, M-67). The reading says when they may
      want to — what they give the Mentor has changed since
      (``input_changed``) — and what it will cost: one price, the one the
      button is held to.
    * A correction of the task's text leaves the new version without criteria.
      The author may keep the earlier version's, as an edit of theirs and
      without a model (:meth:`CriteriaEditService.keep`;
      ``earlier_criteria``).
    * Which list is in force is
      :func:`~course_supporter.homework.criteria_list_service.choose_in_force`
      — the rule a review applies. Each layer is shown as that rule sees it on
      its own, so a list or an edit of an earlier version of the task is
      neither in force nor shown: an edit is not carried to a new version.
    * An edit keeps the identifiers of the list in force when it is made
      (decision 21); what the author adds gets identifiers of its own
      (:func:`apply_edit`).
    * Each criterion of an edit is stored with ``must_by_author``, settled
      once, when the edit is stored (:func:`mark_must_by_author`): only these
      "must" criteria make the pass strict, never the ones the model put.
    * A ``scope`` the author changed, or a ``place`` they leave on a text with
      a sign of the whole work, is stored as sent, with ``scope_by_author``
      (task 13b, step 3; xm6): no net reads it, and the marking's ``--remark``
      does not ask about it (:func:`apply_edit`).
    * A reset soft-deletes the edit, and a replacement does the same to the
      edit it replaces: every earlier edit stays as a snapshot.
    * A test is not served: it is checked by its answer key
      (``reference_service``), not by criteria.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import func, select

from course_supporter.billing import charging
from course_supporter.billing.charging import price_of
from course_supporter.billing.estimates import (
    criteria_decomposition_task_chars,
    preparation_e_usd,
)
from course_supporter.billing.funds import (
    HeldUnits,
    preparations_held,
    preparations_paid,
)
from course_supporter.billing.kinds import ActionKind
from course_supporter.billing.quotes import (
    Quote,
    author_price_quote,
    require_enough,
)
from course_supporter.concept_dedup import normalization_key
from course_supporter.criteria_kinds import CriteriaLayer, WeightCategory
from course_supporter.criteria_list_state import CriteriaListState
from course_supporter.homework.author_guide import AuthorGuide, load_section_guides
from course_supporter.homework.composition_input import (
    CompositionInput,
    composition_input_of,
    input_changed,
    load_finals_among,
)
from course_supporter.homework.criteria_door import is_closed
from course_supporter.homework.criteria_form import (
    CheckMethod,
    Criterion,
    CriterionEdit,
    ItemScope,
    MandatoryPoint,
    check_methods_for,
    criteria_to_document,
    criterion_id,
    has_whole_work_sign,
    keep_input_concepts,
    point_id,
)
from course_supporter.homework.criteria_list_service import (
    CHARGED_KIND,
    CRITERIA_TASK_TYPES,
    CriteriaInForce,
    UnavailableReason,
    charge_key,
    choose_in_force,
    claim_is_abandoned,
    composition_is_lost,
    recorded_stop,
)
from course_supporter.homework.earlier_criteria import (
    EarlierCriteria,
    load_earlier_criteria,
    read_earlier_criteria,
)
from course_supporter.homework.task_context import load_task_contexts
from course_supporter.jobs.job_type import JOB_SUBJECT_TYPE, JobType
from course_supporter.llm.error_categories import LadderStop
from course_supporter.storage.course_node_repository import CourseNodeRepository
from course_supporter.storage.homework_repository import HomeworkRepository
from course_supporter.storage.job_repository import IN_FLIGHT_STATUSES, JobRepository
from course_supporter.storage.orm import (
    AuthoredDocument,
    CourseNode,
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
    from sqlalchemy.ext.asyncio import AsyncSession


class CriteriaRefusalCode(StrEnum):
    """Why a request about a task's criteria is refused — one code per reason.

    The code is what crosses to the surface, which picks its own words for
    the author (``language-rules.md``); ``details`` is for whoever reads the
    response or the logs.
    """

    NOT_A_TEXT_TASK = "NOT_A_TEXT_TASK"
    """Not a short task, a task or a project: a test is checked by its key."""

    TASK_NOT_READY = "TASK_NOT_READY"
    """The task has not finished processing: it has no version yet, or no ready
    summary to compose a list from."""

    AWAITING_FIRST_SUBMISSION = "AWAITING_FIRST_SUBMISSION"
    """No list is in force yet: there is nothing to edit (the reading says why)."""

    UNKNOWN_CRITERION_ID = "UNKNOWN_CRITERION_ID"
    """An identifier the list being edited does not have — a criterion's or
    a mandatory point's."""

    CHECK_METHOD_NOT_ADMITTED = "CHECK_METHOD_NOT_ADMITTED"
    """A check method the task type does not admit (``code_test`` outside a
    project)."""

    UNKNOWN_CONCEPT = "UNKNOWN_CONCEPT"
    """A concept outside those a criterion of the task may name."""

    MUST_BY_AUTHOR_WITHOUT_MUST = "MUST_BY_AUTHOR_WITHOUT_MUST"
    """``must_by_author: true`` on a criterion whose weight is not ``must``:
    only a "must" is made mandatory for the pass (:func:`mark_must_by_author`)."""

    NOTHING_TO_KEEP = "NOTHING_TO_KEEP"
    """No earlier criteria to keep for this version of the task (M-67): it has
    its own, no earlier version had any, or the last one that had was of another
    assignment type."""


class CriteriaRefusedError(Exception):
    """A refusal the author can act on, carrying its code and its details.

    Raised before anything is written, so a refused request stores nothing.
    """

    def __init__(self, code: CriteriaRefusalCode, details: str) -> None:
        super().__init__(f"{code.value}: {details}")
        self.code = code
        self.details = details


PRICE_CHANGED: Final = "price_changed"
"""The code of a refusal to start a work whose price is no longer the one shown."""


class PriceChangedError(Exception):
    """The present price is not the one the author saw on the button (409).

    It is higher, or it cannot be told now (``price_units`` is null): the work
    would then have no price to stop the charge at.
    """

    def __init__(self, quote: Quote, shown_price_units: int) -> None:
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


class CriteriaStatus(StrEnum):
    """Whether a list is in force for the task's current version, and if not, why."""

    AWAITING_FIRST_SUBMISSION = "awaiting_first_submission"
    """None yet, and nobody has asked for one: no student's work waits. The code
    is from the time the first submission composed the list."""

    COMPOSING = "composing"
    """One is being composed for this version right now (task 09b)."""

    NOT_COMPOSED = "not_composed"
    """None, though students' works wait for one, or the last attempt failed;
    the reason code says why (task 09b)."""

    READY = "ready"


class CriteriaReasonCode(StrEnum):
    """Why no list is composed for the task's version — the key of the advice.

    A code, not a sentence: the surface picks its own words by it
    (language-rules); the reading carries the Ukrainian sentence of
    :data:`NOT_COMPOSED_MESSAGES` beside it, for the author who reads the
    response as it is. Every advice leads somewhere in this system — none
    suggests editing the task's text, which makes a new version and leaves the
    works already waiting where they are.
    """

    TASK_NOT_PROCESSED = "task_not_processed"
    """The task's text has no ready summary: there is nothing to compose from."""

    MODELS_UNAVAILABLE = "models_unavailable"
    """The last attempt's ladder gave up for reasons that may pass, or its worker
    was gone before the end."""

    LIMIT_REACHED = "limit_reached"
    """The last attempt met a ceiling — of output or of money; the same input
    meets it again until the configuration changes."""

    COMPOSITION_ERROR = "composition_error"
    """The last attempt broke on a defect, not on a model's answer."""

    NOT_ATTEMPTED = "not_attempted"
    """Works wait, and no attempt was made for this version yet."""


# The texts are the operator's, verbatim (M-71, 2026-12-31). Since only the
# author starts a composition, each says what the author can do about it.
AWAITING_FIRST_SUBMISSION_MESSAGE: Final = (
    "Критеріїв цього завдання ще немає, тож студенти поки не можуть здавати роботи. "
    "Коли завдання готове, складіть, будь ласка, критерії — потім їх можна поправити."
)
"""What the author reads while the task has no list and nobody composes one."""

TEXT_CHANGED_MESSAGE: Final = (
    "Ви змінили текст завдання, тож критерії треба оновити. Доти студенти не можуть "
    "здавати роботи. Якщо зміна дрібна, можна лишити ті самі критерії."
)
"""The same, when an earlier version's criteria can be kept
(:meth:`CriteriaEditService.keep`)."""

COMPOSING_MESSAGE: Final = (
    "Складаємо критерії. Зазвичай це 2–3 хвилини; сторінку можна закрити."
)
"""What the author reads while a list is being composed."""

_WRITE_TO_US: Final = (
    "Скласти критерії не вдалося, і повтор тут не допоможе. Напишіть нам, будь "
    "ласка, — розберемося."
)

NOT_COMPOSED_MESSAGES: Final[dict[CriteriaReasonCode, str]] = {
    CriteriaReasonCode.TASK_NOT_PROCESSED: (
        "Завдання ще не оброблено, тож скласти критерії поки не можна. Зазирніть, "
        "будь ласка, трохи згодом. Якщо обробка завершилася з помилкою, запустіть її "
        "ще раз."
    ),
    CriteriaReasonCode.MODELS_UNAVAILABLE: (
        "Скласти критерії не вдалося: сервіс тимчасово недоступний. Спробуйте, будь "
        "ласка, ще раз трохи згодом."
    ),
    CriteriaReasonCode.LIMIT_REACHED: _WRITE_TO_US,
    CriteriaReasonCode.COMPOSITION_ERROR: _WRITE_TO_US,
    CriteriaReasonCode.NOT_ATTEMPTED: AWAITING_FIRST_SUBMISSION_MESSAGE,
}
"""What the author reads when no list is composed — the state and what to do.

Total over :class:`CriteriaReasonCode`, and guarded below: a reason without
an advice would reach the author as a state with nothing to do about it.
"""

_NO_USE_TO_REPEAT: Final = frozenset(
    {CriteriaReasonCode.LIMIT_REACHED, CriteriaReasonCode.COMPOSITION_ERROR}
)
"""The endings the same input meets again: a section's button passes such a task
over, only the task's own button tries it once more."""

_unadvised = set(CriteriaReasonCode) - set(NOT_COMPOSED_MESSAGES)
if _unadvised:  # pragma: no cover — test-locked
    msg = f"Reason codes without an advice: {sorted(c.value for c in _unadvised)}"
    raise RuntimeError(msg)

_REASON_FOR_STOP: Final[dict[LadderStop, CriteriaReasonCode]] = {
    LadderStop.EXHAUSTED: CriteriaReasonCode.MODELS_UNAVAILABLE,
    LadderStop.OUTPUT_CEILING: CriteriaReasonCode.LIMIT_REACHED,
    LadderStop.MONEY_CEILING: CriteriaReasonCode.LIMIT_REACHED,
}
"""How a composition's ending becomes the author's reason; a defect has none."""

_unread_stops = set(LadderStop) - set(_REASON_FOR_STOP)
if _unread_stops:  # pragma: no cover — test-locked
    msg = f"Ladder endings without a reason: {sorted(s.value for s in _unread_stops)}"
    raise RuntimeError(msg)


@dataclass(frozen=True, slots=True)
class CriteriaView:
    """What the author reads about the criteria of a task's current version.

    Attributes:
        status: Whether a list is in force, and if not, why.
        reason_code: Why none is composed (``not_composed`` only).
        waiting_submissions: How many students' works wait for a list — live
            revisions of the task held in ``awaiting_criteria``.
        message: While none is in force, the state and what to do; None
            otherwise.
        model: The model's list for this version, if it is composed.
        author: The author's edit for this version, if there is one.
        in_force: The list a review uses — the edit if there is one, else the
            model's list.
        contradictions: Where the task contradicts its node's description, as
            the composition of the model's list found — for the author only.
        concepts: The concepts a criterion of the task may name: the main
            concepts of its node and course root, then those the list in force
            or the model's list names beyond them.
        input_changed: Has what the author gives the Mentor — the guide, the
            section's description and its three fields — changed since the
            model's list was composed; None without a model's list, False when
            the guide could not be read.
        previous_criteria: No list is in force, and an earlier version's can be
            kept (:meth:`CriteriaEditService.keep`).
        reviewed_submissions: How many live revisions the list in force has
            reviewed.
        compose_price_units: P of a composition, in units (:func:`_price_units`):
            the price shown, the threshold of the button (none for a
            composition already paid for, ``Left.paid``) and the most that is
            charged for a composition asked for now — an author with credit is
            charged the fact. None when it cannot be priced — a task not
            processed yet or a guide that could not be read included.
        charging_enabled: Will that be charged to the author's account.
        submissions_closed: Is the task closed to students for want of criteria
            (``criteria_door.is_closed``).
        composing_again: A new list is being composed while this one is in force.
        again_reason_code: Why the last request for a new list brought none
            (:func:`_why_not_again`); None when there is nothing to explain.
        author_guide_cut: The guide is longer than the Mentor reads
            (``author_guide.MAX_GUIDE_CHARS``).
    """

    status: CriteriaStatus
    reason_code: CriteriaReasonCode | None
    waiting_submissions: int
    message: str | None
    model: tuple[Criterion, ...] | None
    author: tuple[Criterion, ...] | None
    in_force: CriteriaInForce | None
    contradictions: tuple[str, ...]
    concepts: tuple[str, ...]
    input_changed: bool | None = None
    previous_criteria: bool = False
    reviewed_submissions: int = 0
    compose_price_units: int | None = None
    charging_enabled: bool = False
    submissions_closed: bool = False
    composing_again: bool = False
    again_reason_code: CriteriaReasonCode | None = None
    author_guide_cut: bool = False


@dataclass(frozen=True, slots=True)
class _Task:
    """A live text task that has a version; its version key, known to be set."""

    document: AuthoredDocument
    tenant_id: uuid.UUID
    content_hash: str
    task_type: str


@dataclass(frozen=True, slots=True)
class _Facts:
    """What the database says of one task — all that the rules here go by.

    ``context`` is None while the task has no ready summary: there is nothing
    to compose from. ``earlier`` is read only when nothing is in force.
    ``job`` is the one in flight; ``again`` — the last request for a new list,
    in flight or long over. ``held`` — what the active reserves of the task's
    compositions hold, whichever version they were of, by the key of the charge;
    ``paid`` — the first list of the present version is already paid for.
    """

    live: TaskCriteriaList | None
    edit: TaskCriteriaOverride | None
    attempt: TaskCriteriaList | None
    job: Job | None
    again: Job | None
    waiting: int
    context: tuple[str, str, str] | None
    guide: AuthorGuide
    node_final: NodeSummaryFinal | None
    root_final: NodeSummaryFinal | None
    earlier: EarlierCriteria | None
    held: Mapping[str, HeldUnits]
    paid: bool
    charging_enabled: bool
    now: datetime

    @property
    def asked(self) -> Job | None:
        """The author's request for a list, queued or running, if there is one."""
        return None if self.lost else self._composition

    @property
    def lost(self) -> Job | None:
        """The same, when nobody carries it out any more."""
        job = self._composition
        if job is None or not composition_is_lost(
            job, claim=self.attempt, now=self.now
        ):
            return None
        return job

    @property
    def _composition(self) -> Job | None:
        job = self.job
        if job is None or job.job_type != JobType.CRITERIA_COMPOSITION.value:
            return None
        return job

    @property
    def claimed(self) -> bool:
        """Is a composition's claim of the task's version live?"""
        attempt = self.attempt
        return (
            attempt is not None
            and attempt.deleted_at is None
            and attempt.state == CriteriaListState.PENDING
        )

    def under_way(self, *, beside_a_list: bool) -> bool:
        """Is a list for the task's version really being composed now?

        A claim whose claimer has been silent so long that the next one takes it
        over (:func:`claim_is_abandoned`) is not under way, nor is a request
        nobody carries out (:attr:`lost`). Neither,
        beside a list in force, is a request made before there was one: its
        work finds that list and composes nothing.
        """
        if self.asked is not None and (
            not beside_a_list or (self.asked.input_params or {}).get("again")
        ):
            return True
        return (
            self.claimed
            and self.attempt is not None
            and not claim_is_abandoned(self.attempt.claimed_at, self.now)
        )


class ComposeAction(StrEnum):
    """What a request to compose the list does, given the task's state now."""

    ALREADY_IN_FORCE = "already_in_force"
    """A list is in force and no other was asked for: answer with it, queue
    nothing."""

    UNDER_WAY = "under_way"
    """One is being composed — a claim's or the request's own job: queue nothing."""

    TASK_BUSY = "task_busy"
    """Another job of the task is in flight (its processing, a key's
    explanations): the database allows one, so this request is early."""

    NOT_READY = "not_ready"
    """The task has no ready summary: there is nothing to compose from."""

    QUEUE = "queue"
    """Queue one composition for the task's current version."""


@dataclass(frozen=True, slots=True)
class Left:
    """What the task's compositions that nobody carried to their end left behind.

    Read for a task that can be composed now, so no work stands behind any of it.

    Attributes:
        job_id: The job of the last one, still in flight by its row: closed when
            the new one is queued (:meth:`CriteriaEditService.close_lost`).
        reserves: The keys of the reserves the new composition will not take
            over — it has another key; released together with the closing.
        units: What their reserves give the new composition — the one it takes
            over, all of it; the others, what their release returns. The author
            does not see these units among the available ones.
        paid: The new composition is already paid for: one before it was charged
            by the same key, and no list of it is in force. Nothing is charged
            by that key again, so nothing is asked of the author.
    """

    job_id: uuid.UUID | None = None
    reserves: tuple[str, ...] = ()
    units: int = 0
    paid: bool = False


_NOTHING_LEFT: Final = Left()


@dataclass(frozen=True, slots=True)
class ComposeAsk:
    """What :meth:`CriteriaEditService.compose_asked` decided, and the reading."""

    action: ComposeAction
    view: CriteriaView
    left: Left = _NOTHING_LEFT


class ComposeScope(StrEnum):
    """Which lists of a section the author asks to compose (M-67)."""

    MISSING = "missing"
    """The tasks without criteria."""

    CHANGED = "changed"
    """The tasks whose model's list was composed from what has changed since."""


class SkipReason(StrEnum):
    """Why a task of the scope is not composed with the others."""

    AUTHOR_EDIT = "author_edit"
    """The author's edit is in force: only the task's own button composes a new
    list behind it."""

    COMPOSING = "composing"
    TASK_BUSY = "task_busy"
    TASK_NOT_READY = "task_not_ready"


_SKIPPED_FOR: Final[dict[ComposeAction, SkipReason]] = {
    ComposeAction.UNDER_WAY: SkipReason.COMPOSING,
    ComposeAction.TASK_BUSY: SkipReason.TASK_BUSY,
    ComposeAction.NOT_READY: SkipReason.TASK_NOT_READY,
}


@dataclass(frozen=True, slots=True)
class SectionTask:
    """One text task of a section: its reading, and what its own button would do.

    Attributes:
        document: The task.
        view: Its reading, without the count of its reviews.
        action: What ``compose_asked(again=True)`` answers for it now.
        left: What earlier compositions of it, carried to their end by nobody,
            left behind.
    """

    document: AuthoredDocument
    view: CriteriaView
    action: ComposeAction
    left: Left = _NOTHING_LEFT

    def in_scope(self, scope: ComposeScope) -> bool:
        """Is the task one ``scope`` is about — whether or not it can be composed?"""
        if scope is ComposeScope.MISSING:
            return (
                self.view.in_force is None
                and self.view.reason_code not in _NO_USE_TO_REPEAT
            )
        return self.view.input_changed is True

    @property
    def skipped(self) -> SkipReason | None:
        """Why the section's button passes the task over; None — it does not."""
        if self.view.author is not None:
            return SkipReason.AUTHOR_EDIT
        return _SKIPPED_FOR.get(self.action)


@dataclass(frozen=True, slots=True)
class CriteriaSection:
    """The criteria of every text task of a section and of all nested in it.

    Attributes:
        tasks: In the order the course's tree shows them.
        charging_enabled: Will the compositions be charged to the author.
        available_units: What the author has for either button: the units its
            tasks' lost compositions left in their reserves count for that
            button alone, so where the two numbers differ this is the smaller.
            A button with nothing to compose has no number; without both it is
            what the author has. None while nothing is charged.
    """

    tasks: tuple[SectionTask, ...]
    charging_enabled: bool
    available_units: int | None

    def to_compose(self, scope: ComposeScope) -> tuple[SectionTask, ...]:
        """The tasks the button of ``scope`` composes now."""
        return tuple(
            task for task in self.tasks if task.in_scope(scope) and task.skipped is None
        )

    def passed_over(self, scope: ComposeScope) -> dict[uuid.UUID, SkipReason]:
        """The tasks of ``scope`` its button leaves out, each with the reason."""
        return {
            task.document.id: task.skipped
            for task in self.tasks
            if task.in_scope(scope) and task.skipped is not None
        }

    @property
    def composing(self) -> int:
        """How many lists are being composed now, first ones and new ones."""
        return sum(task.action is ComposeAction.UNDER_WAY for task in self.tasks)


def price_of_all(tasks: Iterable[SectionTask]) -> int | None:
    """What composing ``tasks`` costs: the sum of their prices, None if one has none."""
    prices = [task.view.compose_price_units for task in tasks]
    known = [price for price in prices if price is not None]
    return sum(known) if len(known) == len(prices) else None


class CriteriaEditService:
    """What the author's routes answer about a task's criteria list."""

    def __init__(self, session: AsyncSession) -> None:
        """Bind the service to the request's session; the caller commits."""
        self._session = session

    async def read(self, authored_document_id: uuid.UUID) -> CriteriaView:
        """The criteria of the task's current version; writes nothing.

        Raises:
            CriteriaRefusedError: ``NOT_A_TEXT_TASK`` or ``TASK_NOT_READY``.
        """
        task = await self._require_text_task(authored_document_id)
        return await self._view(task)

    async def replace(
        self, authored_document_id: uuid.UUID, edits: Sequence[CriterionEdit]
    ) -> CriteriaView:
        """Make ``edits`` the author's edit of the task's current version.

        The edit is made on the list in force and keeps its identifiers
        (:func:`apply_edit`); the edit it replaces, of whichever version,
        stays as a snapshot.

        Raises:
            CriteriaRefusedError: ``NOT_A_TEXT_TASK`` or ``TASK_NOT_READY``;
                ``AWAITING_FIRST_SUBMISSION`` when no list is in force; or a
                refusal of :func:`apply_edit`. Nothing is stored.
        """
        task = await self._require_text_task(authored_document_id)
        before = await self._view(task)
        if before.in_force is None:
            raise CriteriaRefusedError(
                CriteriaRefusalCode.AWAITING_FIRST_SUBMISSION,
                "no criteria list is in force for this version of the task — the "
                "reading says why — and an edit edits one",
            )
        criteria = apply_edit(
            edits,
            base=before.in_force.criteria,
            also_taken=before.model or (),
            task_type=task.task_type,
            concepts=before.concepts,
        )
        # Once, here, and stored with each criterion: the edit it replaces is
        # this version's author layer as the reading shows it.
        criteria = mark_must_by_author(
            list(zip(criteria, (edit.must_by_author for edit in edits), strict=True)),
            model=before.model or (),
            previous=before.author or (),
        )
        await TaskCriteriaOverrideRepository(self._session).replace(
            authored_document_id=task.document.id,
            source_content_hash=task.content_hash,
            source_task_type=task.task_type,
            criteria=criteria_to_document(criteria),
        )
        return await self._view(task)

    async def reset(self, authored_document_id: uuid.UUID) -> CriteriaView:
        """Soft-delete the author's edit; the model's list, if any, is in force.

        Resetting a task with no edit is not an error: the state asked for is
        the state that results.

        Raises:
            CriteriaRefusedError: ``NOT_A_TEXT_TASK`` or ``TASK_NOT_READY``.
        """
        task = await self._require_text_task(authored_document_id)
        await TaskCriteriaOverrideRepository(self._session).reset(task.document.id)
        return await self._view(task)

    async def keep(self, authored_document_id: uuid.UUID) -> CriteriaView:
        """Keep the earlier version's criteria for the present text (M-67).

        The criteria the last earlier version was reviewed by
        (``earlier_criteria``) become the author's edit of this one: no model,
        no charge. Identifiers, scopes and the author's own marks are kept as
        they are; a "must" the model put stays one the author did not make
        mandatory, as in an edit that changes nothing.

        Raises:
            CriteriaRefusedError: ``NOT_A_TEXT_TASK`` or ``TASK_NOT_READY``;
                ``NOTHING_TO_KEEP``. Nothing is stored.
        """
        task = await self._require_text_task(authored_document_id)
        earlier = (await self._facts([task]))[task.document.id].earlier
        if earlier is None:
            raise CriteriaRefusedError(
                CriteriaRefusalCode.NOTHING_TO_KEEP,
                "this version of the task has criteria of its own, or no earlier "
                "version of the same assignment type had any",
            )
        criteria = await read_earlier_criteria(self._session, earlier)
        if earlier.layer is CriteriaLayer.MODEL:
            criteria = mark_must_by_author(
                [(criterion, None) for criterion in criteria],
                model=criteria,
                previous=(),
            )
        await TaskCriteriaOverrideRepository(self._session).replace(
            authored_document_id=task.document.id,
            source_content_hash=task.content_hash,
            source_task_type=task.task_type,
            criteria=criteria_to_document(criteria),
        )
        return await self._view(task)

    async def compose_asked(
        self, authored_document_id: uuid.UUID, *, again: bool = False
    ) -> ComposeAsk:
        """What a request to compose the task's list must do now (DD-SP-DR).

        Reads, in this order, and writes nothing: a list in force — nothing to
        do, unless the author asks for a new one in its place (``again``,
        M-67); a composition under way (:meth:`_Facts.under_way`) — nothing to
        add; another job of the task in flight — it cannot be queued, the
        database allows one job per task; the task not processed — there is
        nothing to compose from; otherwise queue it. An abandoned claim is
        taken over by the work this request queues, and a lost request gives
        its place to it.

        Raises:
            CriteriaRefusedError: ``NOT_A_TEXT_TASK``; ``TASK_NOT_READY`` — the
                task has no version, or no ready summary and nothing in flight
                that would make one.
        """
        task = await self._require_text_task(authored_document_id)
        facts = (await self._facts([task]))[task.document.id]
        view = await self._with_reviewed(task, _view_of(task, facts))
        action = _compose_action(view, facts, again=again)
        if action is ComposeAction.NOT_READY:
            raise CriteriaRefusedError(
                CriteriaRefusalCode.TASK_NOT_READY,
                "the task has no ready summary yet — its text is not processed, "
                "so there is nothing to compose a list from",
            )
        return ComposeAsk(action, view, _left_behind(task, facts, view, action))

    async def close_lost(self, authored_document_id: uuid.UUID, left: Left) -> bool:
        """Make way for a new composition; False when the lost one came back or
        has stored its list after all.

        Under the lock the composition itself takes at each of its steps
        (``criteria_list_service``, "The end of a composition"): the job is
        judged once more and, still lost, closed — as the worker's start closes
        a stranded one, without an ``error_category``. The reserves the new
        composition will not take over are released with it, so a lost one,
        should it come back, has nothing to be paid from.

        Writes in the caller's transaction: the caller commits it with the new
        job, or rolls back — on False too, to let the row go.
        """
        if left.job_id is not None:
            jobs = JobRepository(self._session)
            job = await jobs.lock(left.job_id)
            if job is None or job.status not in IN_FLIGHT_STATUSES:
                return False
            attempts = await TaskCriteriaListRepository(self._session).latest_attempts(
                [authored_document_id]
            )
            claim = attempts.get(authored_document_id)
            if not composition_is_lost(job, claim=claim, now=await self._now()):
                return False
            if (
                claim is not None
                and claim.state == CriteriaListState.READY
                and claim.created_at > job.queued_at
            ):
                # Late, but done: its list is stored and paid for, and only its
                # own row does not say so yet.
                return False
            await jobs.update_status(
                job.id,
                "failed",
                error_message="Closed by a new request: nobody carried it out.",
            )
        for action_key in left.reserves:
            await charging.fail(
                self._session,
                action_kind=ActionKind.TASK_PREPARATION,
                action_key=action_key,
            )
        return True

    async def require_units_to_compose(
        self,
        authored_document_id: uuid.UUID,
        ask: ComposeAsk,
        *,
        shown_price_units: int | None = None,
    ) -> None:
        """The threshold of the author's own action, before the work is queued.

        Composing from the author's button is the author's own action
        (``charging.threshold_applies``, ``own_action=True``): an author
        without credit starts it only when ``available >= P``, P the price the
        reading shows (``view.compose_price_units``). The units lost
        compositions left in their reserves count as available, and one already
        paid for (``Left.paid``) has no threshold. An author with credit is never
        stopped; with charging off, nothing is checked.

        ``shown_price_units`` is the price the author saw on the button, if the
        surface sends it. The price changes with what the composition reads and
        with the models' prices, and a dearer work is not started without the
        author's word.

        Raises:
            UnitsRefusedError: the author cannot cover P (the route answers
                **402** ``insufficient_units``, as a submission's refusal).
            PriceChangedError: P is above the price shown, or unknown (**409**).
        """
        if not ask.view.charging_enabled:
            return
        task = await self._require_text_task(authored_document_id)
        quote = _with_units_left(
            await self._author_quote(
                task.tenant_id,
                task.document.course_root_id,
                ask.view.compose_price_units,
            ),
            ask.left.units,
        )
        if not ask.left.paid:
            require_enough(quote, "the criteria list cannot be composed")
        _require_price_shown(quote, shown_price_units)

    async def read_section(self, node: CourseNode) -> CriteriaSection:
        """The criteria of ``node``'s text tasks and of all nested in it (M-67).

        One set of queries however many tasks there are (:meth:`_facts`); each
        section's guide is read once. A test has no criteria and is not here. A
        task without a version — its processing never ended — is, as
        ``not_composed`` with ``task_not_processed``.
        """
        documents = await self._section_documents(node)
        tasks = {
            document.id: _Task(
                document,
                node.tenant_id,
                document.content_hash,
                document.task_type,
            )
            for document in documents
            if document.content_hash and document.task_type
        }
        facts = await self._facts(list(tasks.values()))
        quote = await self._section_quote(node, None)
        rows: list[SectionTask] = []
        for document in documents:
            if document.id not in tasks:
                unread = replace(
                    _NOT_PROCESSED,
                    submissions_closed=is_closed(document, machine=None, override=None),
                )
                rows.append(SectionTask(document, unread, ComposeAction.NOT_READY))
                continue
            known = facts[document.id]
            view = _view_of(tasks[document.id], known)
            action = _compose_action(view, known, again=True)
            left = _left_behind(tasks[document.id], known, view, action)
            rows.append(SectionTask(document, view, action, left))
        section = CriteriaSection(tuple(rows), quote.charging_enabled, None)
        if not section.charging_enabled:
            return section
        left_units = min(
            (
                sum(task.left.units for task in chosen)
                for scope in ComposeScope
                if (chosen := section.to_compose(scope))
            ),
            default=0,
        )
        return replace(
            section,
            available_units=_with_units_left(quote, left_units).available_units,
        )

    async def require_units_for_section(
        self,
        node: CourseNode,
        tasks: Sequence[SectionTask],
        *,
        shown_price_units: int | None = None,
    ) -> None:
        """The threshold of :meth:`require_units_to_compose`, on the whole sum.

        A task without a price is not refused for it, as by its own button, and
        does not lift the threshold from the others: theirs is still checked.
        What the lost compositions of ``tasks`` left in their reserves counts as
        available, and a task already paid for (``Left.paid``) is not in the sum
        the author has to cover — nor in the price the refusal names.
        ``shown_price_units`` is the sum the author saw; while one of the prices
        is unknown there is no present sum, and that refuses it.

        Raises:
            UnitsRefusedError: the author cannot cover the known prices.
            PriceChangedError: the sum is above the one shown, or unknown.
        """
        known = sum(
            task.view.compose_price_units or 0 for task in tasks if not task.left.paid
        )
        quote = _with_units_left(
            await self._section_quote(node, known),
            sum(task.left.units for task in tasks),
        )
        require_enough(quote, "the criteria lists of the section cannot be composed")
        _require_price_shown(
            replace(quote, price_units=price_of_all(tasks)), shown_price_units
        )

    async def _section_quote(self, node: CourseNode, price_units: int | None) -> Quote:
        root = await CourseNodeRepository(self._session).get_root_for(
            node.id, tenant_id=node.tenant_id
        )
        course = root if root is not None else node
        return await self._author_quote(node.tenant_id, course.id, price_units)

    async def _section_documents(self, node: CourseNode) -> list[AuthoredDocument]:
        """The live text tasks of ``node``'s live subtree, as the course's tree
        shows them: a node's own by order, then those of its children."""
        section: list[uuid.UUID] = []

        def walk(here: CourseNode) -> None:
            section.append(here.id)
            for child in here.children:
                if child.deleted_at is None:
                    walk(child)

        for top in await CourseNodeRepository(self._session).get_subtree(
            node.id, tenant_id=node.tenant_id
        ):
            walk(top)
        place = {node_id: number for number, node_id in enumerate(section)}
        documents = await self._session.scalars(
            select(AuthoredDocument).where(
                AuthoredDocument.course_node_id.in_(section),
                AuthoredDocument.task_type.in_(CRITERIA_TASK_TYPES),
                AuthoredDocument.deleted_at.is_(None),
            )
        )
        return sorted(
            documents,
            key=lambda task: (
                place[task.course_node_id],
                task.order,
                task.created_at,
                task.id,
            ),
        )

    async def _author_quote(
        self, tenant_id: uuid.UUID, course_root_id: uuid.UUID, price_units: int | None
    ) -> Quote:
        """``price_units`` against what the author of the course has."""
        return await author_price_quote(
            self._session,
            action_kind=ActionKind.TASK_PREPARATION,
            tenant_id=tenant_id,
            course_node_id=course_root_id,
            price_units=price_units,
        )

    async def _require_text_task(self, authored_document_id: uuid.UUID) -> _Task:
        """The task, if it is a live text task that has a version."""
        document = await self._session.get(AuthoredDocument, authored_document_id)
        if document is None or document.deleted_at is not None:
            raise CriteriaRefusedError(
                CriteriaRefusalCode.TASK_NOT_READY, "the task does not exist any more"
            )
        task_type = document.task_type
        if task_type is None or task_type not in CRITERIA_TASK_TYPES:
            raise CriteriaRefusedError(
                CriteriaRefusalCode.NOT_A_TEXT_TASK,
                "criteria lists belong to task_type 'short_task', 'task' and "
                "'project' documents; a test is checked by its answer key",
            )
        if not document.content_hash:
            raise CriteriaRefusedError(
                CriteriaRefusalCode.TASK_NOT_READY,
                "the task has not finished processing — it has no version yet",
            )
        node = await self._session.get_one(CourseNode, document.course_node_id)
        return _Task(document, node.tenant_id, document.content_hash, task_type)

    async def _view(self, task: _Task) -> CriteriaView:
        """The reading of one task, the count of its reviews included."""
        facts = (await self._facts([task]))[task.document.id]
        return await self._with_reviewed(task, _view_of(task, facts))

    async def _with_reviewed(self, task: _Task, view: CriteriaView) -> CriteriaView:
        in_force = view.in_force
        if in_force is None:
            return view
        return replace(
            view,
            reviewed_submissions=await HomeworkRepository(
                self._session
            ).count_reviewed_by(
                tenant_id=task.tenant_id,
                authored_document_id=task.document.id,
                criteria_layer=in_force.layer.value,
                criteria_source_id=in_force.source_id,
            ),
        )

    async def _facts(self, tasks: Sequence[_Task]) -> dict[uuid.UUID, _Facts]:
        """The facts of ``tasks``, by task: one set of queries for all of them.

        The tasks are of one course, so of one author.
        """
        if not tasks:
            return {}
        session, tenant_id = self._session, tasks[0].tenant_id
        documents = [task.document for task in tasks]
        ids = [document.id for document in documents]
        lists = TaskCriteriaListRepository(session)
        live = await lists.live_among(ids)
        edits = await TaskCriteriaOverrideRepository(session).live_among(ids)
        attempts = await lists.latest_attempts(ids)
        jobs = await JobRepository(session).inflight_among(
            JOB_SUBJECT_TYPE[JobType.CRITERIA_COMPOSITION], ids
        )
        again = await JobRepository(session).latest_compositions_again(
            tenant_id=tenant_id, authored_document_ids=ids
        )
        waiting = await HomeworkRepository(session).count_held_for_criteria(
            tenant_id=tenant_id, authored_document_ids=ids
        )
        contexts = await load_task_contexts(session, ids)
        guides = await load_section_guides(
            session,
            {document.course_node_id for document in documents},
            tenant_id=tenant_id,
        )
        finals = await load_finals_among(session, documents)
        earlier = await load_earlier_criteria(
            session,
            [
                document
                for document in documents
                if choose_in_force(
                    document,
                    machine=live.get(document.id),
                    override=edits.get(document.id),
                )
                is None
            ],
        )
        quote = await self._author_quote(tenant_id, documents[0].course_root_id, None)
        held = await preparations_held(
            session,
            kind=CHARGED_KIND,
            tenant_id=tenant_id,
            course_node_id=documents[0].course_root_id,
            authored_document_ids=ids,
        )
        first_keys = {
            task.document.id: charge_key(task.document.id, task.content_hash)
            for task in tasks
        }
        paid = await preparations_paid(session, set(first_keys.values()))
        now = await self._now()
        return {
            document.id: _Facts(
                live=live.get(document.id),
                edit=edits.get(document.id),
                attempt=attempts.get(document.id),
                job=jobs.get(document.id),
                again=again.get(document.id),
                waiting=waiting.get(document.id, 0),
                context=contexts.get(document.id),
                guide=guides.get(document.course_node_id, AuthorGuide()),
                node_final=finals[document.id][0],
                root_final=finals[document.id][1],
                earlier=earlier.get(document.id),
                held=held.get(document.id, {}),
                paid=first_keys[document.id] in paid,
                charging_enabled=quote.charging_enabled,
                now=now,
            )
            for document in documents
        }

    async def _now(self) -> datetime:
        """The database's clock, the one ``claimed_at`` is written by."""
        now: datetime = (await self._session.execute(select(func.now()))).scalar_one()
        return now


def _view_of(task: _Task, facts: _Facts) -> CriteriaView:
    """The reading of a task from its facts; without the count of its reviews."""
    document, live = task.document, facts.live
    # Each layer as the review's rule sees it on its own: a list or an edit
    # of an earlier version is out of force, and so out of view.
    model = choose_in_force(document, machine=live, override=None)
    author = choose_in_force(document, machine=None, override=facts.edit)
    in_force = choose_in_force(document, machine=live, override=facts.edit)
    status, reason = (
        (CriteriaStatus.READY, None) if in_force is not None else _why_none(facts)
    )
    given = composition_input_of(
        document,
        context=facts.context or ("", "", ""),
        guide=facts.guide,
        node_final=facts.node_final,
        root_final=facts.root_final,
    )
    of_model = live if model is not None else None
    previous_criteria = in_force is None and facts.earlier is not None
    # Of a guide that could not be read neither a change nor a price is told:
    # both lead to a composition the author pays for.
    guide_known = not facts.guide.unread
    return CriteriaView(
        status=status,
        reason_code=reason,
        waiting_submissions=facts.waiting,
        message=_message(status, reason, text_changed=previous_criteria),
        model=model.criteria if model is not None else None,
        author=author.criteria if author is not None else None,
        in_force=in_force,
        contradictions=(
            tuple(of_model.contradictions or ()) if of_model is not None else ()
        ),
        concepts=_concepts_to_name(
            [*_main_concepts(facts.node_final), *_main_concepts(facts.root_final)],
            (layer.criteria for layer in (in_force, model) if layer is not None),
        ),
        input_changed=(
            guide_known and input_changed(of_model.input_fingerprint, given)
            if of_model is not None
            else None
        ),
        previous_criteria=previous_criteria,
        compose_price_units=(
            _price_units(given) if facts.context is not None and guide_known else None
        ),
        charging_enabled=facts.charging_enabled,
        submissions_closed=is_closed(document, machine=live, override=facts.edit),
        composing_again=in_force is not None and facts.under_way(beside_a_list=True),
        again_reason_code=_why_not_again(task, facts),
        author_guide_cut=facts.guide.cut,
    )


_NOT_PROCESSED: Final = CriteriaView(
    status=CriteriaStatus.NOT_COMPOSED,
    reason_code=CriteriaReasonCode.TASK_NOT_PROCESSED,
    waiting_submissions=0,
    message=NOT_COMPOSED_MESSAGES[CriteriaReasonCode.TASK_NOT_PROCESSED],
    model=None,
    author=None,
    in_force=None,
    contradictions=(),
    concepts=(),
)
"""The reading, in a section, of a task that has no version yet: its own
reading is refused (``TASK_NOT_READY``)."""


def _compose_action(view: CriteriaView, facts: _Facts, *, again: bool) -> ComposeAction:
    """What a request to compose does — :meth:`CriteriaEditService.compose_asked`."""
    in_force = view.in_force is not None
    if in_force and not again:
        return ComposeAction.ALREADY_IN_FORCE
    if facts.under_way(beside_a_list=in_force):
        return ComposeAction.UNDER_WAY
    if facts.job is not None and facts.lost is None:
        return ComposeAction.TASK_BUSY
    if facts.context is None:
        return ComposeAction.NOT_READY
    return ComposeAction.QUEUE


def _left_behind(
    task: _Task, facts: _Facts, view: CriteriaView, action: ComposeAction
) -> Left:
    """What the task's compositions nobody carries out any more left.

    Every active reserve of a composition of the task, of whichever version: a
    task that can be composed has no work in flight, so nobody stands behind any
    of them. While another work is, its reserve is its own, and nothing is told.

    The first list of a version has one key whoever composes it, so a reserve
    found under it is the one the new composition will take over: it is not
    released — reserved again by the same key, it would stay released, and the
    composition would cost nothing. Any other key is nobody's to come back to.
    """
    if action is not ComposeAction.QUEUE:
        return _NOTHING_LEFT
    first = view.in_force is None
    taken_over = charge_key(task.document.id, task.content_hash) if first else None
    return Left(
        job_id=facts.lost.id if facts.lost is not None else None,
        reserves=tuple(key for key in facts.held if key != taken_over),
        units=sum(
            held.units if key == taken_over else held.returned
            for key, held in facts.held.items()
        ),
        paid=first and facts.paid,
    )


def _with_units_left(quote: Quote, units: int) -> Quote:
    """``quote`` for an author who has ``units`` more, left by lost compositions."""
    if not units:
        return quote
    missing = quote.missing_units
    if missing is not None:
        missing = max(0, missing - units)
    return replace(
        quote,
        available_units=(quote.available_units or 0) + units,
        missing_units=missing,
        enough=quote.enough or missing == 0,
    )


def _closed_as_lost(job: Job) -> bool:
    """Was the job closed because nobody carried it out?

    By the worker's start or by a new request: they alone fail a job without a
    category, the seam gives every failure of a body one.
    """
    return job.status == "failed" and job.error_category is None


def _price_units(given: CompositionInput) -> int | None:
    """P of composing from ``given``: the price shown, the threshold, the cap.

    One number for the three: what the author reads beside the button, what
    they need to press it — unless it is already paid for, :class:`Left` — and
    the most they are charged. The route puts the P
    of the moment of the press into the job, and the composition neither
    reserves nor charges more than that (``funds.preparation_started``,
    ``charging.finish``), though the work may wait in the queue while the
    models' prices in the catalog rise. The hour changes nothing: P is made of
    their highest prices (``cost_estimate/platform_tariff.py``). An author with
    credit has neither threshold nor cap: they are charged the fact.
    """
    e_usd = preparation_e_usd(
        kind="criteria_decomposition",
        task_chars=criteria_decomposition_task_chars(given),
    )
    return price_of(e_usd) if e_usd is not None else None


def _require_price_shown(quote: Quote, shown_price_units: int | None) -> None:
    """Raise :class:`PriceChangedError` when the price is not the one shown.

    A present price that is unknown is refused too: the author agreed to a
    number, and without one the charge would have no bound. Nothing is refused
    when no price was sent or the account is not charged.
    """
    if shown_price_units is None or not quote.charging_enabled:
        return
    if quote.price_units is None or quote.price_units > shown_price_units:
        raise PriceChangedError(quote, shown_price_units)


def _reason_of(stop: LadderStop | None) -> CriteriaReasonCode:
    """The author's reason for a composition's ending; None is a defect's."""
    if stop is None:
        return CriteriaReasonCode.COMPOSITION_ERROR
    return _REASON_FOR_STOP[stop]


def _why_not_again(task: _Task, facts: _Facts) -> CriteriaReasonCode | None:
    """Why the author's last request for a new list left the old one in force.

    From the last job with ``again`` (``workers/criteria_compose.py``): a
    failed job broke on a defect — unless nobody carried it to its end: a job
    still in flight and lost, or one closed as such (:func:`_closed_as_lost`); a
    finished one says in its result how the
    model gave up. None — nothing to explain: no such request, one under way,
    cancelled or made for another version of the task; or a model's list stored
    since the request, by it or after it. The author's edit is not that list:
    it does not say that the request succeeded.
    """
    job, live = facts.again, facts.live
    if job is None:
        return None
    lost = facts.lost is not None and facts.lost.id == job.id
    if job.status in IN_FLIGHT_STATUSES and not lost:
        return None
    asked = job.input_params or {}
    if (asked.get("content_hash"), asked.get("task_type")) != (
        task.content_hash,
        task.task_type,
    ):
        return None
    if (
        live is not None
        and live.state == CriteriaListState.READY
        and live.created_at > job.queued_at
    ):
        return None
    if lost or _closed_as_lost(job):
        return CriteriaReasonCode.MODELS_UNAVAILABLE
    if job.status == "failed":
        return CriteriaReasonCode.COMPOSITION_ERROR
    result = job.result_data or {}
    if result.get("reason") == UnavailableReason.WAIT_EXHAUSTED:
        return CriteriaReasonCode.MODELS_UNAVAILABLE
    if result.get("reason") == UnavailableReason.COMPOSITION_FAILED:
        return _reason_of(recorded_stop(result.get("stop")))
    return None


def _why_none(facts: _Facts) -> tuple[CriteriaStatus, CriteriaReasonCode | None]:
    """Why no list is in force for the task's version.

    In this order: a composition under way — the author's request queued or
    running (a ``Job`` of its own, so the state is truthful before the work has
    claimed the list), or a live claim; one nobody carried to its end; the last
    attempt failed — by how it ended; works wait with no attempt — by whether
    the task is processed; otherwise nobody has asked for a list yet.
    """
    if facts.under_way(beside_a_list=False):
        return CriteriaStatus.COMPOSING, None
    if facts.lost is not None or facts.claimed:
        return CriteriaStatus.NOT_COMPOSED, CriteriaReasonCode.MODELS_UNAVAILABLE
    attempt = facts.attempt
    if attempt is not None and attempt.state == CriteriaListState.FAILED:
        return CriteriaStatus.NOT_COMPOSED, _reason_of(
            recorded_stop(attempt.failure_reason)
        )
    if facts.waiting:
        return CriteriaStatus.NOT_COMPOSED, (
            CriteriaReasonCode.NOT_ATTEMPTED
            if facts.context is not None
            else CriteriaReasonCode.TASK_NOT_PROCESSED
        )
    return CriteriaStatus.AWAITING_FIRST_SUBMISSION, None


def _message(
    status: CriteriaStatus, reason: CriteriaReasonCode | None, *, text_changed: bool
) -> str | None:
    """The sentence the author reads for a state; None when a list is in force.

    ``text_changed`` — an earlier version's criteria can be kept: said while
    nobody has tried to compose this version's.
    """
    if status is CriteriaStatus.READY:
        return None
    if status is CriteriaStatus.COMPOSING:
        return COMPOSING_MESSAGE
    if reason in (None, CriteriaReasonCode.NOT_ATTEMPTED) and text_changed:
        return TEXT_CHANGED_MESSAGE
    if reason is not None:
        return NOT_COMPOSED_MESSAGES[reason]
    return AWAITING_FIRST_SUBMISSION_MESSAGE


def apply_edit(
    edits: Sequence[CriterionEdit],
    *,
    base: Sequence[Criterion],
    also_taken: Sequence[Criterion] = (),
    task_type: str,
    concepts: Sequence[str],
) -> tuple[Criterion, ...]:
    """The author's edit as criteria of the stored form.

    * An identifier names a criterion of ``base`` — the list in force when the
      edit is made — or a mandatory point of that criterion, and is kept
      (``TASK.md`` section 9, decision 21). One that ``base`` does not have is
      refused rather than reissued: it would claim to be a criterion it is not.
    * What comes without an identifier is new. A new criterion gets the number
      after the highest that ``base`` and ``also_taken`` use, so it takes no
      identifier either of them gives another criterion — a criterion of the
      model's list that the author removed included; a new point, the number
      after the highest its criterion's points use there.
    * ``code_test`` only where the task type admits it, marked
      ``soft_descent`` by the code as a composition marks it.
    * A concept only from ``concepts``: compared by its grouping key and kept
      in that list's spelling, as a composition keeps it. One from anywhere
      else is refused, not dropped — the author wrote it and should learn
      that it is not kept.
    * ``scope`` (task 13b, step 1) as the author sends it; not sent, a kept
      item — a criterion without points, or a point — keeps the mark
      ``base`` gives it, and a new item has none. A criterion with points has
      none of its own: its points carry theirs.
    * ``scope_by_author`` (step 3, ratified 2026-12-09): the author changed
      the mark — sent one that differs from the mark ``base`` gives the item,
      or sent one for an item ``base`` gives none (a new item included) — and
      it is stored as sent, ``True``, never through the net. So is a ``place``
      sent on an item whose text, as the edit has it, has a sign of the whole
      work, though it equals the stored one: the editor warns on exactly these
      items, so leaving it is a choice, and what is shown is what the safeguard
      applies. Any other mark sent equal to the stored one, or none sent, keeps
      both the mark and the flag as ``base`` has them: the editor sends every
      item's mark on every save, and that alone sets no flag (:func:`_scope`).

    Args:
        edits: The author's criteria, in the author's order.
        base: The list the edit is made on.
        also_taken: Another list of the version whose identifiers a new
            criterion must not take — the model's, when ``base`` is an edit.
        task_type: The task's assignment type.
        concepts: The concepts a criterion may name.

    Returns:
        The criteria, in the author's order.

    Raises:
        CriteriaRefusedError: ``UNKNOWN_CRITERION_ID``,
            ``CHECK_METHOD_NOT_ADMITTED`` or ``UNKNOWN_CONCEPT``.
    """
    unknown = _unknown_ids(edits, {criterion.id: criterion for criterion in base})
    if unknown:
        raise CriteriaRefusedError(
            CriteriaRefusalCode.UNKNOWN_CRITERION_ID,
            f"the list being edited has no {unknown}; a new criterion or point "
            "is sent without an id",
        )
    admitted = check_methods_for(task_type)
    not_admitted = [
        f"criteria.{index}"
        for index, edit in enumerate(edits)
        if edit.check_method not in admitted
    ]
    if not_admitted:
        raise CriteriaRefusedError(
            CriteriaRefusalCode.CHECK_METHOD_NOT_ADMITTED,
            f"{not_admitted} use a check method a {task_type!r} task does not "
            f"admit; use one of {sorted(method.value for method in admitted)}",
        )
    course = {normalization_key(concept) for concept in concepts}
    outside = sorted(
        {
            concept
            for edit in edits
            for concept in edit.concepts
            if normalization_key(concept) not in course
        }
    )
    if outside:
        raise CriteriaRefusedError(
            CriteriaRefusalCode.UNKNOWN_CONCEPT,
            f"{outside} are not among the concepts a criterion of this task may "
            "name; the reading lists them under 'concepts'",
        )

    taken = (*base, *also_taken)
    marks = _scopes(base)
    next_number = 1 + max((_criterion_number(c.id) for c in taken), default=0)
    criteria: list[Criterion] = []
    for edit in edits:
        if edit.id is None:
            identifier = criterion_id(next_number)
            next_number += 1
        else:
            identifier = edit.id
        # A kept criterion numbers new points after its own; a new one has
        # none, so it numbers them from 1.
        used = [
            point.id
            for criterion in taken
            if criterion.id == edit.id
            for point in criterion.mandatory_points
        ]
        next_point = 1 + max((_point_number(p) for p in used), default=0)
        points: list[MandatoryPoint] = []
        for point in edit.mandatory_points:
            if point.id is None:
                scope, by_author = _scope(point.scope, None, point.text)
                points.append(
                    MandatoryPoint(
                        id=point_id(identifier, next_point),
                        text=point.text,
                        scope=scope,
                        scope_by_author=by_author,
                    )
                )
                next_point += 1
            else:
                scope, by_author = _scope(point.scope, marks.get(point.id), point.text)
                points.append(
                    MandatoryPoint(
                        id=point.id,
                        text=point.text,
                        scope=scope,
                        scope_by_author=by_author,
                    )
                )
        kept, _ = keep_input_concepts(edit.concepts, concepts)
        # A criterion with points carries no mark: its points do.
        scope, by_author = (
            _NO_MARK
            if points
            else _scope(edit.scope, marks.get(edit.id) if edit.id else None, edit.text)
        )
        criteria.append(
            Criterion(
                id=identifier,
                text=edit.text,
                evidence=edit.evidence,
                weight=edit.weight,
                check_method=edit.check_method,
                soft_descent=edit.check_method is CheckMethod.CODE_TEST,
                concepts=kept,
                mandatory_points=tuple(points),
                scope=scope,
                scope_by_author=by_author,
            )
        )
    return tuple(criteria)


_Mark = tuple[ItemScope | None, bool | None]
"""An item's ``scope`` and ``scope_by_author``, as stored."""

_NO_MARK: Final[_Mark] = (None, None)


def _scopes(base: Sequence[Criterion]) -> dict[str, _Mark]:
    """The marks the list being edited gives its items, by item id."""
    marks: dict[str, _Mark] = {}
    for criterion in base:
        if criterion.scope is not None:
            marks[criterion.id] = (criterion.scope, criterion.scope_by_author)
        for point in criterion.mandatory_points:
            if point.scope is not None:
                marks[point.id] = (point.scope, point.scope_by_author)
    return marks


def _scope(sent: ItemScope | None, kept: _Mark | None, text: str) -> _Mark:
    """The mark of an item of the edit and whether the author set it.

    ``kept`` is the mark the list being edited gives the item, ``None`` for a
    new item or one stored without a mark; ``text`` is the item's text in the
    edit. A sent mark that differs from the kept one is the author's: stored as
    sent, ``scope_by_author`` ``True``. So is a ``place`` sent on a ``text``
    with a sign of the whole work, whatever is kept: a model's ``place`` would
    be read as ``work`` there. Any other mark equal to the kept one, or none
    sent, keeps the mark and the flag as they are — so a new item the author
    does not mark has none.

    >>> _scope(ItemScope.PLACE, (ItemScope.WORK, None), "Returns the area")
    (<ItemScope.PLACE: 'place'>, True)
    >>> _scope(ItemScope.PLACE, (ItemScope.PLACE, None), "Returns the area")
    (<ItemScope.PLACE: 'place'>, None)
    >>> _scope(ItemScope.PLACE, (ItemScope.PLACE, None), "Each task has a Goal")
    (<ItemScope.PLACE: 'place'>, True)
    >>> _scope(None, (ItemScope.PLACE, True), "Returns the area")
    (<ItemScope.PLACE: 'place'>, True)
    >>> _scope(ItemScope.PLACE, None, "Returns the area")
    (<ItemScope.PLACE: 'place'>, True)
    """
    changed = kept is None or sent is not kept[0]
    if sent is not None and (
        changed or (sent is ItemScope.PLACE and has_whole_work_sign(text))
    ):
        return sent, True
    return kept if kept is not None else _NO_MARK


def mark_must_by_author(
    edited: Sequence[tuple[Criterion, bool | None]],
    *,
    model: Sequence[Criterion],
    previous: Sequence[Criterion],
) -> tuple[Criterion, ...]:
    """Each criterion of the edit with its ``must_by_author`` (2026-11-17).

    The product owner's rule: the pass is strict only by the "must" criteria
    the author chose (``criteria_verdicts.pass_decision``), never by the marks
    the model put, which an author who corrected one word keeps with the
    whole list. The mark is settled once, when the edit is stored, from what
    the author sent, the edit this one replaces and the model's list; an
    explicit choice of the author's is never changed by a later edit that
    does not send the field (the clarification of 2026-11-18). The rows, in
    this order — the first that fits decides:

    ======  ========  =====================================  ===================
    weight  sent      the criterion's ``id``                 ``must_by_author``
    ======  ========  =====================================  ===================
    other   ``true``  —                                      refused
    other   other     —                                      ``False``
    must    a value   —                                      the value sent
    must    omitted   a "must" in the replaced edit (a)      its mark there
    must    omitted   in the replaced edit, not a "must" (b) ``True`` (raised)
    must    omitted   not in the model's list (c)            ``True`` (new)
    must    omitted   in the model's list, not a "must" (c)  ``True`` (raised)
    must    omitted   a "must" in the model's list (c)       ``False`` (kept)
    ======  ========  =====================================  ===================

    Rows (c) are read when there is no replaced edit or it has no such
    ``id``.

    Args:
        edited: Each criterion of the edit as it is stored (:func:`apply_edit`
            — identifiers given), with the ``must_by_author`` the author sent
            for it, ``None`` when none was sent; in the author's order.
        model: The model's list for this version of the task; empty when
            there is none.
        previous: The author's edit this one replaces, for this version of
            the task, each criterion with its mark; empty when there is none.

    Returns:
        The criteria, in the author's order, each with its mark.

    Raises:
        CriteriaRefusedError: ``MUST_BY_AUTHOR_WITHOUT_MUST``.

    >>> def criterion(cid, weight, mark=None):
    ...     return Criterion(
    ...         id=cid, text="t", evidence="e", weight=weight,
    ...         check_method="model_verdict", soft_descent=False,
    ...         concepts=(), mandatory_points=(), must_by_author=mark,
    ...     )
    >>> model = [criterion("c1", "must"), criterion("c2", "should")]
    >>> first = mark_must_by_author(
    ...     [(criterion("c1", "must"), None), (criterion("c2", "must"), None),
    ...      (criterion("c3", "must"), False), (criterion("c4", "may"), None)],
    ...     model=model, previous=(),
    ... )
    >>> [criterion.must_by_author for criterion in first]
    [False, True, False, False]
    >>> second = mark_must_by_author(
    ...     [(criterion("c1", "must"), None), (criterion("c3", "must"), None),
    ...      (criterion("c4", "must"), None)],
    ...     model=model, previous=first,
    ... )
    >>> [criterion.must_by_author for criterion in second]
    [False, False, True]
    """
    refused = [
        f"criteria.{index}"
        for index, (criterion, sent) in enumerate(edited)
        if sent is True and criterion.weight is not WeightCategory.MUST
    ]
    if refused:
        raise CriteriaRefusedError(
            CriteriaRefusalCode.MUST_BY_AUTHOR_WITHOUT_MUST,
            f"{refused} send must_by_author true on a criterion whose weight is "
            "not 'must'; make it a 'must' or leave must_by_author out",
        )
    replaced = {criterion.id: criterion for criterion in previous}
    proposed = {criterion.id: criterion for criterion in model}

    def mark(criterion: Criterion, sent: bool | None) -> bool:
        if criterion.weight is not WeightCategory.MUST:
            return False
        if sent is not None:
            return sent
        before = replaced.get(criterion.id)
        if before is not None and before.weight is WeightCategory.MUST:
            return before.must_by_author is True  # (a) the author's choice stands
        if before is not None:
            return True  # (b) raised by this edit
        # (c) nothing of the author's to go by: the model's list.
        model_said = proposed.get(criterion.id)
        return model_said is None or model_said.weight is not WeightCategory.MUST

    return tuple(
        criterion.model_copy(update={"must_by_author": mark(criterion, sent)})
        for criterion, sent in edited
    )


def _unknown_ids(
    edits: Sequence[CriterionEdit], known: Mapping[str, Criterion]
) -> list[str]:
    """The identifiers an edit sends that the list being edited does not have."""
    unknown: list[str] = []
    for edit in edits:
        criterion = known.get(edit.id) if edit.id is not None else None
        if edit.id is not None and criterion is None:
            unknown.append(edit.id)
        points = (
            {point.id for point in criterion.mandatory_points}
            if criterion is not None
            else set()
        )
        unknown.extend(
            point.id
            for point in edit.mandatory_points
            if point.id is not None and point.id not in points
        )
    return unknown


def _criterion_number(identifier: str) -> int:
    """The number of a criterion's identifier; the form's pattern fixes its shape.

    >>> _criterion_number("c12")
    12
    """
    return int(identifier.removeprefix("c"))


def _point_number(identifier: str) -> int:
    """The number of a point within its criterion.

    >>> _point_number("c3.p2")
    2
    """
    return int(identifier.rpartition(".p")[2])


def _main_concepts(final: NodeSummaryFinal | None) -> list[str]:
    return list(final.main_concepts or []) if final is not None else []


def _concepts_to_name(
    course: Sequence[str], lists: Iterable[Sequence[Criterion]]
) -> tuple[str, ...]:
    """The course's concepts, then those the given lists name beyond them.

    A list names only concepts its input had, but the course's summaries may
    have changed since it was composed or edited; keeping the lists' own lets
    the author send back what they were shown. One entry per grouping key, in
    the first spelling met — the course's, when it has the concept.
    """
    named = [
        *course,
        *(
            concept
            for criteria in lists
            for criterion in criteria
            for concept in criterion.concepts
        ),
    ]
    # Grouped by the very function an edit's concepts are kept by, so the
    # list the author is shown and the check their edit meets cannot differ.
    kept, _ = keep_input_concepts(named, named)
    return kept
