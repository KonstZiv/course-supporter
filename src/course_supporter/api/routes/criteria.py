"""The author's doors to a task's criteria list (mentor-rebuild task 08, DD-SP-DR).

Read the list — the model's, the author's edit, the one in force and the
contradictions the model found — replace the edit whole, reset it, ask for the
list to be composed, or composed again (M-67), and keep the criteria of the
task's earlier text; and the same reading and the same composition for a whole
section at once. The author panel's
criteria screen (course-supporter-ui, ``CriteriaEditorPage``) calls these same
routes; an author may also use an HTTP client.

What the routes answer is decided in
:class:`~course_supporter.homework.criteria_edit_service.CriteriaEditService`;
what lives here is HTTP: who may knock (``PrepDep`` — the author's scope, and
only it), whose task it is, and how a refusal becomes a status code.

The compose route composes nothing itself: it queues one ``criteria_composition``
job, whose worker is ``workers/criteria_compose.py``. Nothing else composes a
list, and until there is one the task takes no students' works (M-71,
``homework/criteria_door.py``).

A write that leaves a list in force puts back in the queue the students' works
of the task that wait for one (task 09b, ``PRE-FLIGHT.md`` 9.2, entry 2) —
after the write is committed, so a continuation reads the list it was queued
for. A composition does the same, in its worker, when it has stored the list.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Final

import structlog
from arq.connections import ArqRedis
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from course_supporter.api.deps import get_arq_redis, get_session
from course_supporter.api.routes._portal_shared import material_label
from course_supporter.api.schemas import (
    CriteriaInForceResponse,
    CriteriaOverrideRequest,
    CriteriaViewResponse,
    SectionComposeResponse,
    SectionCompositions,
    SectionCriteriaResponse,
    SectionTaskCriteria,
    SkippedComposition,
    criteria_views,
)
from course_supporter.auth.context import TenantContext
from course_supporter.auth.registry import AuthScope
from course_supporter.auth.scopes import require_scope
from course_supporter.billing.quotes import UnitsRefusedError
from course_supporter.enqueue import enqueue_criteria_composition
from course_supporter.homework.criteria_edit_service import (
    ComposeAction,
    ComposeScope,
    CriteriaEditService,
    CriteriaRefusedError,
    CriteriaSection,
    CriteriaView,
    PriceChangedError,
    SectionTask,
    SkipReason,
    price_of_all,
)
from course_supporter.homework.path_continuation import resume_awaiting_criteria
from course_supporter.homework.reference_service import GenerationInProgressError
from course_supporter.jobs.job_type import JOB_SUBJECT_TYPE, JobType
from course_supporter.storage.authored_document_repository import (
    AuthoredDocumentRepository,
)
from course_supporter.storage.course_node_repository import CourseNodeRepository
from course_supporter.storage.document_summary_repository import (
    NO_SUMMARY_NAMES,
    DocumentSummaryRepository,
)
from course_supporter.storage.job_repository import JobRepository
from course_supporter.storage.orm import CourseNode

logger = structlog.get_logger()

router = APIRouter(tags=["criteria"])

SessionDep = Annotated[AsyncSession, Depends(get_session)]
PrepDep = Annotated[TenantContext, Depends(require_scope(AuthScope.PREP))]
ArqDep = Annotated[ArqRedis, Depends(get_arq_redis)]

ShownPrice = Annotated[
    int | None,
    Query(
        ge=0,
        description=(
            "The price the author saw on the button, in units — a section's is "
            "the sum. When the present one is higher or cannot be told, nothing "
            "is started: 409 price_changed. Not compared while the account is "
            "not charged."
        ),
    ),
]

_DOCUMENT_NOT_FOUND: Final[str] = "Document not found"
"""The one answer for a task that is not there and for a task that is not yours.

The string the document routes and the key's routes answer with too, so a
caller learns nothing from which door refused it — a test holds it, not this
sentence.
"""


_TASK_BUSY_DETAILS: Final[str] = (
    "Завдання ще обробляється — спробуйте скласти перелік, коли обробку буде завершено"
)
"""What the author reads when another job of the task holds its one slot.

Ukrainian, as the operator set it (2026-11-27); the code beside it, the one the
key's routes use for the same collision, is what a surface picks its own words
by.
"""


async def _require_tenant_task(
    session: AsyncSession, document_id: uuid.UUID, tenant_id: uuid.UUID
) -> None:
    """Refuse, identically, a task that does not exist or is not this tenant's."""
    document = await AuthoredDocumentRepository(session).get_by_id(document_id)
    if document is None:
        raise HTTPException(status_code=404, detail=_DOCUMENT_NOT_FOUND)
    node = await CourseNodeRepository(session).get_by_id(document.course_node_id)
    if node is None or node.tenant_id != tenant_id:
        raise HTTPException(status_code=404, detail=_DOCUMENT_NOT_FOUND)


async def _continue_the_waiting(
    session: AsyncSession,
    arq: ArqRedis,
    *,
    tenant_id: uuid.UUID,
    document_id: uuid.UUID,
    view: CriteriaView,
) -> None:
    """Put back the works that wait for the list this write left in force.

    Best-effort: the author's write is committed and stays so whatever the
    queue says — the worker's start finds whatever this misses.
    """
    if view.in_force is None or view.waiting_submissions == 0:
        return
    try:
        await resume_awaiting_criteria(
            session, arq, tenant_id=tenant_id, authored_document_id=document_id
        )
    except Exception:
        logger.warning(
            "criteria_waiting_continuation_failed",
            document_id=str(document_id),
            exc_info=True,
        )


def _task_busy(document_id: uuid.UUID) -> HTTPException:
    """The 409 for a task whose one job slot is taken; the author reads why."""
    return HTTPException(
        status_code=409,
        detail={
            "code": GenerationInProgressError(document_id).code,
            "details": _TASK_BUSY_DETAILS,
        },
    )


def _refusal(exc: CriteriaRefusedError) -> HTTPException:
    """Turn a service refusal into the 422 the author reads; the code says which."""
    return HTTPException(
        status_code=422,
        detail={"code": exc.code.value, "details": exc.details},
    )


@router.get("/documents/{document_id}/criteria")
async def get_criteria(
    document_id: uuid.UUID,
    tenant: PrepDep,
    session: SessionDep,
) -> CriteriaViewResponse:
    """The criteria of the task's current version: each layer apart.

    A task whose list is not composed yet answers **200**, not 404: this route
    composes nothing; the author's ``POST …/criteria/compose`` does, and until
    then the task takes no works (``submissions_closed``). The status says why
    there is none — ``awaiting_first_submission``, ``composing`` or
    ``not_composed`` with its ``reason_code`` — beside how many works wait and
    a message saying what the author can do (task 09b). Reading writes nothing.
    """
    await _require_tenant_task(session, document_id, tenant.tenant_id)
    try:
        view = await CriteriaEditService(session).read(document_id)
    except CriteriaRefusedError as exc:
        raise _refusal(exc) from exc
    return _response(view)


@router.post(
    "/documents/{document_id}/criteria/compose",
    responses={202: {"model": CriteriaViewResponse}},
)
async def compose_criteria(
    document_id: uuid.UUID,
    response: Response,
    tenant: PrepDep,
    session: SessionDep,
    arq: ArqDep,
    again: Annotated[
        bool, Query(description="Compose a new list though one is in force.")
    ] = False,
    shown_price_units: ShownPrice = None,
) -> CriteriaViewResponse:
    """Compose the task's criteria list: the only way one is composed (M-71).

    One composition per task version, charged to the tenant as
    ``task_preparation``.

    * A list is in force: **200** with the body the reading returns; nothing is
      queued.
    * A list is in force and ``again=true`` (M-67): a new one is composed and
      charged as an action of its own — **202** with ``composing_again: true``
      and ``status`` still ``ready``. The old list is in force until the new
      one is stored, and stays if none is. The author's edit is not touched:
      it stays in force, and the new list is behind it until the edit is
      reset. Without a list in force ``again`` changes nothing.
    * One is being composed already, by an earlier request: **202** with the
      current reading (``status = "composing"``); nothing is queued. A
      composition nobody carries out any more — its claim is silent, its job is
      past its time (``claim_is_abandoned``, ``composition_is_lost``) — is not
      "being composed": the request closes it and queues a new one in its place,
      unless it has come back meanwhile. The units in the reserves such
      compositions left — of this text of the task or of an earlier one — are
      the author's to spend on this request: they count as available.
    * Otherwise, if the author can pay for it, one composition is queued and
      the answer is **202** with
      ``status = "composing"``. It is truthful at once, not after the worker
      starts: the queued job is a row, and the reading counts it.
    * The author's own action has a threshold (``charging.threshold_applies``,
      ``own_action=True``): an author without credit whose available units are
      below the price P gets **402** ``{"code": "insufficient_units",
      "details": {"price_units", "available_units", "missing_units"}}`` — the
      body of a submission's refusal — and nothing is queued. An author with
      credit, or charging off, is not checked; nor is a list already paid for
      that was never stored, its worker killed in between: nothing more is
      charged for it.
    * P is also the most an author without credit is charged: the job keeps the
      price of this request and both the reserve and the charge stop at it,
      though the work may start later, at a higher one. It changes with what
      the composition reads and with the models' prices, not with the hour, so
      a surface may send the price it showed (``shown_price_units``): when P is
      higher now — **409** ``{"code": "price_changed", "details":
      {"price_units", "shown_price_units", "available_units"}}``, and nothing
      is queued. The same when P cannot be told now, with ``price_units:
      null``: the charge would have nothing to stop at. Checked after the 402,
      and only when the work is charged.
    * Another job of the task is in flight — its processing, a key's
      explanations: **409** ``GENERATION_IN_PROGRESS``, nothing queued; the
      request is not wrong, only early.
    * Not a ``short_task``, ``task`` or ``project``, or the task has no ready
      summary yet: the **422** the other routes answer (``NOT_A_TEXT_TASK``,
      ``TASK_NOT_READY``). A foreign or missing task: the same **404**.

    The end of the work is read from ``GET``: ``ready`` with a list in force, or
    ``not_composed`` with its ``reason_code`` when the model's ladder gave up —
    a refusal of funds among them, read as a submission's is.
    """
    await _require_tenant_task(session, document_id, tenant.tenant_id)
    service = CriteriaEditService(session)
    try:
        ask = await service.compose_asked(document_id, again=again)
    except CriteriaRefusedError as exc:
        raise _refusal(exc) from exc
    if ask.action is ComposeAction.ALREADY_IN_FORCE:
        return _response(ask.view)
    response.status_code = 202
    if ask.action is ComposeAction.UNDER_WAY:
        return _response(ask.view)
    if ask.action is ComposeAction.TASK_BUSY:
        raise _task_busy(document_id)
    try:
        await service.require_units_to_compose(
            document_id, ask, shown_price_units=shown_price_units
        )
    except UnitsRefusedError as exc:
        raise HTTPException(status_code=402, detail=exc.detail_body()) from exc
    except PriceChangedError as exc:
        raise HTTPException(status_code=409, detail=exc.detail_body()) from exc
    if not await service.close_lost(document_id, ask.left):
        # The composition taken for lost has come back: it is the one under way.
        await session.rollback()
        return _response(await service.read(document_id))
    try:
        await enqueue_criteria_composition(
            redis=arq,
            session=session,
            tenant_id=tenant.tenant_id,
            authored_document_id=document_id,
            # Only in the place of a list there is: the first one of a version
            # stays one composition, whoever asks for it first.
            again=ask.view.in_force is not None,
            price_units=ask.view.compose_price_units,
        )
    except IntegrityError as exc:
        # Another job took the task's one slot between the read and the insert.
        # The refused insert voided the transaction; read again to say which.
        await session.rollback()
        ask = await service.compose_asked(document_id, again=again)
        if ask.action is ComposeAction.UNDER_WAY:
            return _response(ask.view)
        if ask.action is ComposeAction.ALREADY_IN_FORCE:
            response.status_code = 200
            return _response(ask.view)
        raise _task_busy(document_id) from exc
    logger.info(
        "criteria_composition_requested",
        document_id=str(document_id),
        again=ask.view.in_force is not None,
    )
    return _response(await service.read(document_id))


@router.post("/documents/{document_id}/criteria/keep")
async def keep_criteria(
    document_id: uuid.UUID,
    tenant: PrepDep,
    session: SessionDep,
    arq: ArqDep,
) -> CriteriaViewResponse:
    """Keep the criteria of the task's earlier text for the present one (M-67).

    The author corrected the text — a misprint — and the criteria are still
    right. The ones in force for the last earlier text become the author's edit
    of this one, identifiers and the author's own marks with them; no model is
    called and nothing is charged. The works that waited go on.

    **422** ``NOTHING_TO_KEEP`` when no earlier text had criteria, when the
    present one has its own, or when the task has become another assignment
    type; the other refusals are the reading's.
    """
    await _require_tenant_task(session, document_id, tenant.tenant_id)
    try:
        view = await CriteriaEditService(session).keep(document_id)
    except CriteriaRefusedError as exc:
        raise _refusal(exc) from exc
    await session.commit()
    logger.info("criteria_kept", document_id=str(document_id))
    await _continue_the_waiting(
        session,
        arq,
        tenant_id=tenant.tenant_id,
        document_id=document_id,
        view=view,
    )
    return _response(view)


@router.put("/documents/{document_id}/criteria/override")
async def put_criteria_override(
    document_id: uuid.UUID,
    body: CriteriaOverrideRequest,
    tenant: PrepDep,
    session: SessionDep,
    arq: ArqDep,
) -> CriteriaViewResponse:
    """Replace the author's edit whole; it is in force for this task version.

    The last replacement wins, and the edit it replaced stays as a snapshot. A
    criterion or a point sent with its id keeps it; one sent without gets a
    new id, and the response carries what is stored, so the author sees it.
    The edit belongs to the version of the task it is made on: once the task
    changes, reviews no longer use it.
    """
    await _require_tenant_task(session, document_id, tenant.tenant_id)
    try:
        view = await CriteriaEditService(session).replace(document_id, body.criteria)
    except CriteriaRefusedError as exc:
        raise _refusal(exc) from exc
    await session.commit()
    logger.info(
        "criteria_override_replaced",
        document_id=str(document_id),
        criteria=len(body.criteria),
    )
    await _continue_the_waiting(
        session,
        arq,
        tenant_id=tenant.tenant_id,
        document_id=document_id,
        view=view,
    )
    return _response(view)


@router.delete("/documents/{document_id}/criteria/override")
async def delete_criteria_override(
    document_id: uuid.UUID,
    tenant: PrepDep,
    session: SessionDep,
    arq: ArqDep,
) -> CriteriaViewResponse:
    """Reset the author's edit; the model's list, if any, is in force again.

    **200** with the body the other two routes return, as the key's routes do.
    The reset is soft: the edit stays as a snapshot. Resetting a task that has
    no edit is not an error.
    """
    await _require_tenant_task(session, document_id, tenant.tenant_id)
    try:
        view = await CriteriaEditService(session).reset(document_id)
    except CriteriaRefusedError as exc:
        raise _refusal(exc) from exc
    await session.commit()
    logger.info("criteria_override_reset", document_id=str(document_id))
    await _continue_the_waiting(
        session,
        arq,
        tenant_id=tenant.tenant_id,
        document_id=document_id,
        view=view,
    )
    return _response(view)


@router.get("/nodes/{node_id}/criteria")
async def get_section_criteria(
    node_id: uuid.UUID,
    tenant: PrepDep,
    session: SessionDep,
) -> SectionCriteriaResponse:
    """The criteria of a section's tasks, those of nested sections included (M-67).

    The root of a course is the whole course. A test is checked by its key and
    is not listed. ``missing`` and ``changed`` are what the two buttons of
    ``POST …/criteria/compose`` would compose now, and their price: a task is
    in one of them at most. The state of the work is read here too: the page
    may be closed meanwhile. Reading writes nothing.

    **404** ``Node not found`` for a section that is not there or not this
    tenant's.
    """
    node = await _require_tenant_node(session, node_id, tenant.tenant_id)
    section = await CriteriaEditService(session).read_section(node)
    names = await DocumentSummaryRepository(session).active_names(
        [task.document.id for task in section.tasks]
    )
    return SectionCriteriaResponse(
        tasks=[
            _section_task(task, names.get(task.document.id, NO_SUMMARY_NAMES).title)
            for task in section.tasks
        ],
        missing=_compositions(section, ComposeScope.MISSING),
        changed=_compositions(section, ComposeScope.CHANGED),
        composing=section.composing,
        charging_enabled=section.charging_enabled,
        available_units=section.available_units,
    )


@router.post("/nodes/{node_id}/criteria/compose", status_code=202)
async def compose_section_criteria(
    node_id: uuid.UUID,
    scope: ComposeScope,
    tenant: PrepDep,
    session: SessionDep,
    arq: ArqDep,
    shown_price_units: ShownPrice = None,
) -> SectionComposeResponse:
    """Compose the lists of a section's tasks: those missing, or those outdated.

    Exactly the tasks and the price ``GET`` shows under the same name. Each is
    queued, charged and composed as its own button would do it — the first list
    of a task, or a new one while the old is in force — one after another; one
    that fails does not stop the rest.

    * **202** with what is queued, what is not and why (``composing``,
      ``task_busy``, ``task_not_ready``, ``author_edit``), and the price of the
      queued. Pressed again, it queues nothing twice; with nothing to compose,
      ``queued`` is empty.
    * **402** ``insufficient_units`` when the author cannot cover the whole
      sum: nothing is queued. Where a price is unknown, or already paid, the
      sum of the others is checked. An author with credit, or charging off, is
      not checked.
    * **409** ``price_changed`` when ``shown_price_units`` — the sum the author
      saw — is below the present one, or the present one is unknown because one
      of the chosen tasks has no price (``price_units: null``): nothing is
      queued, as by the task's own button.
    * **404** ``Node not found``, as for the reading.

    Each task's price at this moment is the most an author without credit is
    charged for its composition, however long it waits for its turn.
    """
    node = await _require_tenant_node(session, node_id, tenant.tenant_id)
    service = CriteriaEditService(session)
    section = await service.read_section(node)
    chosen = section.to_compose(scope)
    skipped = section.passed_over(scope)
    if chosen:
        try:
            await service.require_units_for_section(
                node, chosen, shown_price_units=shown_price_units
            )
        except UnitsRefusedError as exc:
            raise HTTPException(status_code=402, detail=exc.detail_body()) from exc
        except PriceChangedError as exc:
            raise HTTPException(status_code=409, detail=exc.detail_body()) from exc
    # The ids before the first write: a refused insert rolls the session back,
    # and a document cannot be read from after that. A reading is plain values.
    wanted = [(task.document.id, task) for task in chosen]
    queued: dict[uuid.UUID, SectionTask] = {}
    for document_id, task in wanted:
        if not await service.close_lost(document_id, task.left):
            # The composition taken for lost has come back.
            await session.rollback()
            skipped[document_id] = SkipReason.COMPOSING
            continue
        try:
            await enqueue_criteria_composition(
                redis=arq,
                session=session,
                tenant_id=tenant.tenant_id,
                authored_document_id=document_id,
                again=task.view.in_force is not None,
                price_units=task.view.compose_price_units,
            )
        except IntegrityError:
            # Another job took the task's one slot since the reading.
            await session.rollback()
            skipped[document_id] = await _taken_by(session, document_id)
        else:
            queued[document_id] = task
    logger.info(
        "criteria_section_composition_requested",
        node_id=str(node_id),
        scope=scope.value,
        queued=len(queued),
        skipped=len(skipped),
    )
    return SectionComposeResponse(
        queued=list(queued),
        skipped=[
            SkippedComposition(document_id=document_id, reason=reason)
            for document_id, reason in skipped.items()
        ],
        price_units=price_of_all(queued.values()),
    )


async def _require_tenant_node(
    session: AsyncSession, node_id: uuid.UUID, tenant_id: uuid.UUID
) -> CourseNode:
    """The tenant's live section, or the one 404 for a missing or a foreign one."""
    node = await CourseNodeRepository(session).get_by_id_for_tenant(node_id, tenant_id)
    if node is None or node.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Node not found")
    return node


async def _taken_by(session: AsyncSession, document_id: uuid.UUID) -> SkipReason:
    """Which job holds the task's slot: a composition, or some other work."""
    job = await JobRepository(session).get_inflight_job_for_subject(
        JOB_SUBJECT_TYPE[JobType.CRITERIA_COMPOSITION], document_id
    )
    if job is not None and job.job_type == JobType.CRITERIA_COMPOSITION.value:
        return SkipReason.COMPOSING
    return SkipReason.TASK_BUSY


def _compositions(section: CriteriaSection, scope: ComposeScope) -> SectionCompositions:
    tasks = section.to_compose(scope)
    return SectionCompositions(count=len(tasks), price_units=price_of_all(tasks))


def _section_task(task: SectionTask, summary_title: str | None) -> SectionTaskCriteria:
    """One row of the section; the task is named as the course's tree names it."""
    document, view = task.document, task.view
    return SectionTaskCriteria(
        document_id=document.id,
        node_id=document.course_node_id,
        title=material_label(
            title=document.title,
            summary_title=summary_title,
            filename=document.filename,
            source_type=document.source_type,
            order=document.order,
        ),
        task_type=document.task_type or "",
        status=view.status,
        reason_code=view.reason_code,
        input_changed=view.input_changed,
        previous_criteria=view.previous_criteria,
        author_edit=view.author is not None,
        composing_again=view.composing_again,
        again_reason_code=view.again_reason_code,
        submissions_closed=view.submissions_closed,
        compose_price_units=view.compose_price_units,
    )


def _response(view: CriteriaView) -> CriteriaViewResponse:
    """Project the service's view onto the wire shape."""
    in_force = view.in_force
    return CriteriaViewResponse(
        status=view.status,
        reason_code=view.reason_code,
        waiting_submissions=view.waiting_submissions,
        message=view.message,
        model=criteria_views(view.model) if view.model is not None else None,
        author=criteria_views(view.author) if view.author is not None else None,
        in_force=None
        if in_force is None
        else CriteriaInForceResponse(
            layer=in_force.layer, criteria=criteria_views(in_force.criteria)
        ),
        contradictions=list(view.contradictions),
        concepts=list(view.concepts),
        input_changed=view.input_changed,
        previous_criteria=view.previous_criteria,
        reviewed_submissions=view.reviewed_submissions,
        compose_price_units=view.compose_price_units,
        charging_enabled=view.charging_enabled,
        submissions_closed=view.submissions_closed,
        composing_again=view.composing_again,
        again_reason_code=view.again_reason_code,
        author_guide_cut=view.author_guide_cut,
    )
