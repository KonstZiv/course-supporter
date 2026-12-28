"""The author's edit of a task's criteria list (mentor-rebuild task 08).

Purpose:
    The author reads what the criteria of a task version are — the model's
    list, their own edit, the list in force and the contradictions the model
    found — and replaces the edit whole or resets it (``TASK.md`` 3.6). This
    service decides what the three routes of ``api/routes/criteria.py``
    answer; the routes are HTTP around it.

Interface:
    :class:`CriteriaEditService` — :meth:`~CriteriaEditService.read`,
    :meth:`~CriteriaEditService.replace` and
    :meth:`~CriteriaEditService.reset`, each answering the
    :class:`CriteriaView` the author reads, or raising
    :class:`CriteriaRefusedError` with one :class:`CriteriaRefusalCode` per
    reason.
    :func:`apply_edit` — the author's criteria against the list they edit:
    identifiers kept or assigned, check methods and concepts checked. Pure:
    the service reads what it needs and stores what it returns.
    :func:`mark_must_by_author` — which "must" criteria of the edit the author
    made mandatory themselves (2026-11-17). Pure, as :func:`apply_edit`.

The rules:
    * Nothing is composed here. A list is composed by the first submission of
      a student's work (``TASK.md`` section 9, decision 1) or — since DD-SP-DR,
      when the author asks — by the work :meth:`CriteriaEditService.compose_asked`
      reads the state for; until one of them has, the reading says so and an
      edit is refused — there is nothing to edit yet.
    * While no list is in force, the reading says truthfully why — not yet
      asked for, being composed (a composition's claim, or the author's request
      queued and not yet claimed), or not composed and for what reason — how
      many students' works wait for it, and what the author can do
      (:class:`CriteriaReasonCode`; task 09b, ``PRE-FLIGHT.md`` 9.2).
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
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Final

from sqlalchemy import func, select

from course_supporter.billing.charging import charging_possible
from course_supporter.billing.estimates import (
    criteria_decomposition_task_chars,
    preparation_e_usd,
)
from course_supporter.billing.kinds import ActionKind
from course_supporter.billing.quotes import author_quote, require_enough
from course_supporter.concept_dedup import normalization_key
from course_supporter.criteria_kinds import WeightCategory
from course_supporter.criteria_list_state import CriteriaListState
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
    CriteriaInForce,
    choose_in_force,
    claim_is_abandoned,
    has_ready_summary,
    node_description_of,
    recorded_stop,
)
from course_supporter.homework.task_context import load_task_context
from course_supporter.jobs.job_type import JOB_SUBJECT_TYPE, JobType
from course_supporter.llm.error_categories import LadderStop
from course_supporter.models.source import AssignmentType
from course_supporter.storage.homework_repository import HomeworkRepository
from course_supporter.storage.job_repository import JobRepository
from course_supporter.storage.node_summary_final_repository import (
    NodeSummaryFinalRepository,
)
from course_supporter.storage.orm import (
    AuthoredDocument,
    CourseNode,
    Job,
    NodeSummaryFinal,
)
from course_supporter.storage.task_criteria_list_repository import (
    TaskCriteriaListRepository,
)
from course_supporter.storage.task_criteria_override_repository import (
    TaskCriteriaOverrideRepository,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


CRITERIA_TASK_TYPES: Final = frozenset(
    {
        AssignmentType.SHORT_TASK.value,
        AssignmentType.TASK.value,
        AssignmentType.PROJECT.value,
    }
)
"""The assignment types a criteria list belongs to — every one but the test."""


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


class CriteriaRefusedError(Exception):
    """A refusal the author can act on, carrying its code and its details.

    Raised before anything is written, so a refused request stores nothing.
    """

    def __init__(self, code: CriteriaRefusalCode, details: str) -> None:
        super().__init__(f"{code.value}: {details}")
        self.code = code
        self.details = details


class CriteriaStatus(StrEnum):
    """Whether a list is in force for the task's current version, and if not, why."""

    AWAITING_FIRST_SUBMISSION = "awaiting_first_submission"
    """None yet, and nothing has asked for one: no student's work waits."""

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
    """The last attempt's ladder gave up for reasons that may pass."""

    LIMIT_REACHED = "limit_reached"
    """The last attempt met a ceiling — of output or of money; the same input
    meets it again until the configuration changes."""

    COMPOSITION_ERROR = "composition_error"
    """The last attempt broke on a defect, not on a model's answer."""

    NOT_ATTEMPTED = "not_attempted"
    """Works wait, and no attempt was made for this version yet."""


AWAITING_FIRST_SUBMISSION_MESSAGE: Final = (
    "Перелік критеріїв буде складено після першої подачі роботи студентом на "
    "перевірку, після цього його можна поправити. Ви можете скласти його й "
    "зараз, не чекаючи першої подачі."
)
"""What the author reads while no list is in force (``TASK.md`` section 9,
decision 1) — Ukrainian, as the decision sets it; the status beside it is the
code a surface picks its own words by. The last sentence is DD-SP-DR's (the
operator, 2026-11-27): the author may compose the list before the first
submission, and edit it after."""

COMPOSING_MESSAGE: Final = (
    "Перелік критеріїв складається зараз. Роботи студентів, що чекають на "
    "нього, буде перевірено, щойно він буде готовий; після цього перелік можна "
    "поправити."
)
"""What the author reads while a list is being composed (task 09b)."""

# The texts the operator and vision-side approved, verbatim (2026-10-02).
# A retry comes without anyone's hand only with a new work's evaluation
# (PRE-FLIGHT.md 9.2, entry 1); otherwise the advice names the one who can
# start it — an administrator, whose restart of the worker runs the startup
# pass (entry 3).
NOT_COMPOSED_MESSAGES: Final[dict[CriteriaReasonCode, str]] = {
    CriteriaReasonCode.TASK_NOT_PROCESSED: (
        "Перелік критеріїв ще не складено: обробку тексту завдання не завершено. Якщо "
        "обробка ще триває — дочекайтеся її завершення; якщо вона завершилася з "
        "помилкою — запустіть її знову. Після цього перелік складеться автоматично, "
        "щойно хтось зі студентів подасть роботу на це завдання, і тоді ж буде "
        "перевірено роботи, що чекають. Якщо нових робіт найближчим часом не буде — "
        "зверніться до адміністратора системи, і він запустить повторну спробу."
    ),
    CriteriaReasonCode.MODELS_UNAVAILABLE: (
        "Перелік критеріїв не вдалося скласти: сервіс, що його складає, був тимчасово "
        "недоступний. Від вас нічого не потрібно: повторна спроба відбудеться "
        "автоматично, щойно хтось зі студентів подасть роботу на це завдання, і тоді ж "
        "буде перевірено роботи, що чекають. Якщо нових робіт найближчим часом не буде "
        "або стан не зміниться — зверніться до адміністратора системи."
    ),
    CriteriaReasonCode.LIMIT_REACHED: (
        "Перелік критеріїв не вдалося скласти: завдання завелике для обмежень, що "
        "зараз діють у системі. Зверніться до адміністратора системи: після зміни "
        "обмежень він запустить повторну спробу, і тоді ж буде перевірено роботи, що "
        "чекають. Не правте заради цього текст завдання: правка створить нову версію "
        "завдання й не допоможе роботам, що вже чекають."
    ),
    CriteriaReasonCode.COMPOSITION_ERROR: (
        "Перелік критеріїв не вдалося скласти через внутрішню помилку системи. "
        "Зверніться до адміністратора системи: після виправлення він запустить "
        "повторну спробу, і тоді ж буде перевірено роботи, що чекають."
    ),
    CriteriaReasonCode.NOT_ATTEMPTED: (
        "Перелік критеріїв для поточної версії завдання ще не складався, а роботи "
        "студентів уже чекають на нього. Він складеться автоматично, щойно хтось зі "
        "студентів подасть роботу на це завдання, і тоді ж буде перевірено роботи, що "
        "чекають. Якщо нових робіт найближчим часом не буде — зверніться до "
        "адміністратора системи, і він запустить повторну спробу."
    ),
}
"""What the author reads when no list is composed — the state and what to do.

Total over :class:`CriteriaReasonCode`, and guarded below: a reason without
an advice would reach the author as a state with nothing to do about it.
"""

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


@dataclass(frozen=True, slots=True)
class _Task:
    """A live text task that has a version; its version key, known to be set."""

    document: AuthoredDocument
    content_hash: str
    task_type: str


class ComposeAction(StrEnum):
    """What a request to compose the list does, given the task's state now."""

    ALREADY_IN_FORCE = "already_in_force"
    """A list is in force: answer with it, queue nothing."""

    UNDER_WAY = "under_way"
    """One is being composed — a claim's or the request's own job: queue nothing."""

    TASK_BUSY = "task_busy"
    """Another job of the task is in flight (its processing, a key's
    explanations): the database allows one, so this request is early."""

    QUEUE = "queue"
    """Queue one composition for the task's current version."""


@dataclass(frozen=True, slots=True)
class ComposeAsk:
    """What :meth:`CriteriaEditService.compose_asked` decided, and the reading."""

    action: ComposeAction
    view: CriteriaView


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

    async def compose_asked(self, authored_document_id: uuid.UUID) -> ComposeAsk:
        """What a request to compose the task's list must do now (DD-SP-DR).

        Reads, in this order, and writes nothing: a list in force — nothing to
        do; a composition under way — a live claim's or the request's own job —
        nothing to add (a claim whose claimer has been silent so long that a
        submission would take it over, :func:`claim_is_abandoned`, is not under
        way: the work this request queues takes it over by the same road, and
        that is how the author's request gets past a dead claim); another job
        of the task in flight — it cannot be
        queued, the database allows one job per task; the task not processed —
        there is nothing to compose from; otherwise queue it.

        Raises:
            CriteriaRefusedError: ``NOT_A_TEXT_TASK``; ``TASK_NOT_READY`` — the
                task has no version, or no ready summary and nothing in flight
                that would make one.
        """
        task = await self._require_text_task(authored_document_id)
        view = await self._view(task)
        if view.in_force is not None:
            return ComposeAsk(ComposeAction.ALREADY_IN_FORCE, view)
        if view.status is CriteriaStatus.COMPOSING and not await self._abandoned(task):
            return ComposeAsk(ComposeAction.UNDER_WAY, view)
        if await self._in_flight_job(task.document.id) is not None:
            return ComposeAsk(ComposeAction.TASK_BUSY, view)
        if not await has_ready_summary(self._session, task.document.id):
            raise CriteriaRefusedError(
                CriteriaRefusalCode.TASK_NOT_READY,
                "the task has no ready summary yet — its text is not processed, "
                "so there is nothing to compose a list from",
            )
        return ComposeAsk(ComposeAction.QUEUE, view)

    async def _abandoned(self, task: _Task) -> bool:
        """Is the task version's pending claim one a submission would take over?

        False while the request's own job is in flight — it is the one that
        will take the claim over — and when the version has no pending claim.
        """
        document = task.document
        if await self._composition_in_flight(document.id):
            return False
        attempt = await TaskCriteriaListRepository(
            self._session
        ).get_latest_for_version(
            document.id,
            source_content_hash=task.content_hash,
            source_task_type=task.task_type,
        )
        if (
            attempt is None
            or attempt.deleted_at is not None
            or attempt.state != CriteriaListState.PENDING
        ):
            return False
        # The database's clock, the one ``claimed_at`` is written by.
        now = (await self._session.execute(select(func.now()))).scalar_one()
        return claim_is_abandoned(attempt.claimed_at, now)

    async def require_units_to_compose(self, authored_document_id: uuid.UUID) -> None:
        """The threshold of the author's own action, before the work is queued.

        Composing from the author's button is the author's own action
        (``charging.threshold_applies``, ``own_action=True``): an author
        without credit starts it only when ``available >= P``, P the price of
        the composition as the work will reserve it (same E, same characters:
        :func:`criteria_decomposition_task_chars`). An author with credit is
        never stopped; with charging off, nothing is checked. The work itself
        is unchanged — a composition a submission starts has no threshold.

        Raises:
            UnitsRefusedError: the author cannot cover P (the route answers
                **402** ``insufficient_units``, as a submission's refusal).
        """
        if not charging_possible():
            return
        document = await self._session.get(AuthoredDocument, authored_document_id)
        if document is None:  # pragma: no cover — read just before
            return
        node = await self._session.get(CourseNode, document.course_node_id)
        if node is None:  # pragma: no cover — a document always has its node
            return
        title, description, text = await load_task_context(
            self._session, authored_document_id
        )
        final = await NodeSummaryFinalRepository(self._session).get_by_course_node_id(
            document.course_node_id
        )
        quote = await author_quote(
            self._session,
            action_kind=ActionKind.TASK_PREPARATION,
            tenant_id=node.tenant_id,
            course_node_id=document.course_root_id,
            e_usd=preparation_e_usd(
                kind="criteria_decomposition",
                task_chars=criteria_decomposition_task_chars(
                    title, description, text, node_description_of(final)
                ),
            ),
        )
        require_enough(quote, "the criteria list cannot be composed")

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
        return _Task(document, document.content_hash, task_type)

    async def _view(self, task: _Task) -> CriteriaView:
        document = task.document
        live = await TaskCriteriaListRepository(self._session).get_live(document.id)
        edit = await TaskCriteriaOverrideRepository(self._session).get_live(document.id)
        # Each layer as the review's rule sees it on its own: a list or an edit
        # of an earlier version is out of force, and so out of view.
        model = choose_in_force(document, machine=live, override=None)
        author = choose_in_force(document, machine=None, override=edit)
        in_force = choose_in_force(document, machine=live, override=edit)
        contradictions = (
            tuple(live.contradictions or ())
            if model is not None and live is not None
            else ()
        )
        waiting = await self._waiting(document)
        status, reason = (
            (CriteriaStatus.READY, None)
            if in_force is not None
            else await self._why_none(task, waiting=waiting)
        )
        return CriteriaView(
            status=status,
            reason_code=reason,
            waiting_submissions=waiting,
            message=_message(status, reason),
            model=model.criteria if model is not None else None,
            author=author.criteria if author is not None else None,
            in_force=in_force,
            contradictions=contradictions,
            concepts=_concepts_to_name(
                await self._course_concepts(document),
                (layer.criteria for layer in (in_force, model) if layer is not None),
            ),
        )

    async def _why_none(
        self, task: _Task, *, waiting: int
    ) -> tuple[CriteriaStatus, CriteriaReasonCode | None]:
        """Why no list is in force for the task's version, read from its rows.

        In this order: the author's request queued or running (a ``Job`` of its
        own, so the state is truthful before the work has claimed the list); an
        attempt under way; the last attempt failed — by how it ended; works
        wait with no attempt — by whether the task is processed; otherwise
        nothing has asked for a list yet.
        """
        if await self._composition_in_flight(task.document.id):
            return CriteriaStatus.COMPOSING, None
        attempt = await TaskCriteriaListRepository(
            self._session
        ).get_latest_for_version(
            task.document.id,
            source_content_hash=task.content_hash,
            source_task_type=task.task_type,
        )
        if (
            attempt is not None
            and attempt.deleted_at is None
            and attempt.state == CriteriaListState.PENDING
        ):
            return CriteriaStatus.COMPOSING, None
        if attempt is not None and attempt.state == CriteriaListState.FAILED:
            stop = recorded_stop(attempt.failure_reason)
            return CriteriaStatus.NOT_COMPOSED, (
                _REASON_FOR_STOP[stop]
                if stop is not None
                else CriteriaReasonCode.COMPOSITION_ERROR
            )
        if waiting:
            processed = await has_ready_summary(self._session, task.document.id)
            return CriteriaStatus.NOT_COMPOSED, (
                CriteriaReasonCode.NOT_ATTEMPTED
                if processed
                else CriteriaReasonCode.TASK_NOT_PROCESSED
            )
        return CriteriaStatus.AWAITING_FIRST_SUBMISSION, None

    async def _composition_in_flight(self, authored_document_id: uuid.UUID) -> bool:
        """Is the author's request for a list queued or running for this task?"""
        job = await self._in_flight_job(authored_document_id)
        return job is not None and job.job_type == JobType.CRITERIA_COMPOSITION.value

    async def _in_flight_job(self, authored_document_id: uuid.UUID) -> Job | None:
        """The task's in-flight job, whichever it is — the one
        ``uq_jobs_subject_in_flight`` allows."""
        return await JobRepository(self._session).get_inflight_job_for_subject(
            JOB_SUBJECT_TYPE[JobType.CRITERIA_COMPOSITION], authored_document_id
        )

    async def _waiting(self, document: AuthoredDocument) -> int:
        """How many live revisions of the task wait for its criteria list."""
        node = await self._session.get(CourseNode, document.course_node_id)
        if node is None:  # pragma: no cover — a document always has its node
            return 0
        waiting = await HomeworkRepository(self._session).held_for_criteria(
            tenant_id=node.tenant_id, authored_document_id=document.id
        )
        return len(waiting)

    async def _course_concepts(self, document: AuthoredDocument) -> list[str]:
        """The main concepts of the task's node and its course root.

        The two summaries a composition takes its concepts from
        (``criteria_list_service``); a task attached to the root has one.
        """
        finals = NodeSummaryFinalRepository(self._session)
        node = await finals.get_by_course_node_id(document.course_node_id)
        root = (
            None
            if document.course_root_id == document.course_node_id
            else await finals.get_by_course_node_id(document.course_root_id)
        )
        return [*_main_concepts(node), *_main_concepts(root)]


def _message(status: CriteriaStatus, reason: CriteriaReasonCode | None) -> str | None:
    """The sentence the author reads for a state; None when a list is in force."""
    if status is CriteriaStatus.READY:
        return None
    if status is CriteriaStatus.COMPOSING:
        return COMPOSING_MESSAGE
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
