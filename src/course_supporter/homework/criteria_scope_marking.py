"""The scope marks of the criteria lists stored before form 3 (task 13b, step 1).

Purpose:
    Form 3 (:mod:`~course_supporter.homework.criteria_form`) puts ``scope`` —
    ``place`` or ``work`` — on every item that gets a verdict, and the
    composer writes it into every new list. The lists stored before keep their
    rows: this module marks them, once, by one model call per list. It is the
    engine of the administrator's command ``scripts/criteria_admin.py
    mark-scope``; the command is a shell around :func:`mark_scope`.

Interface:
    :func:`find_unmarked` — the live ready lists of the model
    (``task_criteria_lists``) and the live edits of the authors
    (``task_criteria_overrides``) in which an item that gets a verdict has no
    mark, with the items to ask about; with ``remark``, every live list, with
    all its judged items, marked or not.
    :func:`items_to_mark` — those items of one list, as the model is shown
    them: a criterion judged on its own with ``text`` and ``evidence``, a
    mandatory point with its ``text``.
    :func:`read_answer` — the model's answer, or :class:`AnswerRefusedError` with
    the reason: every item asked about marked, each value ``place`` or
    ``work``, no other key.
    :func:`scopes_to_write` — the model's marks as they are written: through
    the net (:func:`~course_supporter.homework.criteria_form.model_scope`).
    :func:`with_scopes` — the stored document with the marks set (added, or
    replaced with ``remark``) and nothing else changed.
    :func:`estimate_usd` — what a run would cost on the stage's first rung,
    its output at the rung's ceiling.
    :func:`mark_scope` — the run: a report of every list, the dry run included.
    :func:`scopes_to_normalize`, :func:`normalize_scope` — the command
    ``normalize-scope`` (step 3): the stored model's ``place`` the net reads
    as ``work`` written as ``work``, without a model call.

The rules:
    * Only the items without a mark are asked about and written: a mark the
      author set, or the composer wrote, is never replaced. A list whose every
      item is marked is not found again, so a second run calls nothing.
    * Except with ``remark`` (the command's ``--remark``, addendum 3 of
      2026-12-07): every item that gets a verdict is asked about again,
      marked or not, and its mark is replaced by the answer — the way to
      write over the marks of an earlier run. A mark the author set
      (``scope_by_author``, step 3) is neither asked about nor replaced;
      one stored before the flag existed carries no record of who wrote it
      and is. Everything else is the same: the whole answer is checked, the
      write is conditional, the dry run counts and prices what would be
      asked.
    * The model's marks are written through the net (step 3, ratified
      2026-12-09; :func:`scopes_to_write`): a ``place`` on a text with a sign
      of the whole work is written as ``work`` — what is stored is what the
      safeguard applies. The report counts the marks as written.
    * The answer is checked whole. One item missing, one key the list does
      not have, one value that is neither ``place`` nor ``work`` — the list is
      skipped whole, a log line says why, and nothing is written. There is no
      retry inside the run: the next run asks again.
    * The marks are written into the SAME row, by a conditional update on the
      document read (``write_scopes`` of the two repositories): ids, texts,
      the list's address, ``form_version`` and the version keys stay as they
      are, so every verdict that points at the list still finds it. A list
      changed while its marks were being asked for is left alone.
    * Each call runs under a :class:`~course_supporter.jobs.job_type.JobType`
      ``criteria_scope_marking`` job of its own, the task its subject, so the
      router writes the register row of every attempt (KD5). Nothing is
      charged: the spend is the platform's, and no movement of the billing
      journal is written. A task with another job in flight is skipped.
    * The dry run calls no model and writes nothing — not a job either.
    * Nothing printed or logged carries a criterion's text.

The rule for ``place`` and ``work`` is the composer's
(``prompts/criteria_decomposition/v4.md``), repeated in the stage's prompt
``prompts/criteria_scope_marking/v2.md`` with the same block of examples. The
safeguard reads every mark but the author's through a net
(``criteria_form.WHOLE_WORK_SIGNS``): a ``place`` on a text with a sign of
the whole work is read as ``work``.

The alignment of the stored lists (``normalize-scope``, step 3):
    The lists marked before the net was applied on writing hold a ``place``
    the safeguard reads as ``work``. :func:`normalize_scope` writes ``work``
    there — in the live lists of the model and the live edits of the
    authors, only on items without ``scope_by_author`` — by the same
    conditional write into the same row as the marking (``write_scopes``),
    and calls no model. A dry run counts the lists and items it would change
    and writes nothing. Running it again changes nothing.
"""

from __future__ import annotations

import copy
import json
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final

import structlog
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from course_supporter.criteria_kinds import CriteriaLayer
from course_supporter.criteria_list_state import CriteriaListState
from course_supporter.homework.criteria_form import (
    Criterion,
    ItemScope,
    criteria_from_document,
    model_scope,
)
from course_supporter.jobs.job_type import JOB_SUBJECT_TYPE, JobType
from course_supporter.llm.error_categories import LadderExhaustedError
from course_supporter.llm.prompt_loader_md import load_prompt
from course_supporter.llm.token_budget import estimate_tokens
from course_supporter.service_logging import job_scope, tenant_scope
from course_supporter.storage.job_repository import JobRepository
from course_supporter.storage.orm import (
    AuthoredDocument,
    CourseNode,
    ExternalServiceCall,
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

    from course_supporter.llm.ladder_config import StageConfig
    from course_supporter.llm.registry import ModelRegistryConfig
    from course_supporter.llm.stage_router import StageRouter

logger = structlog.get_logger(__name__)

STAGE_NAME: Final = "criteria_scope_marking"
"""The stage of ``config/ladders_mentor.yaml``, and the ``action`` of every
register row of the run — the name the cost reports know the spend by."""

OUTPUT_TOKENS_PER_ITEM: Final = 8
"""What one item costs in the answer, for the estimate: ``"c12.p3": "place",``
is about eight tokens at 3.5 characters a token. The braces are in
:data:`OUTPUT_TOKENS_PER_CALL`."""

OUTPUT_TOKENS_PER_CALL: Final = 4


@dataclass(frozen=True, slots=True)
class UnmarkedList:
    """A stored list with items that get a verdict and have no mark.

    Attributes:
        layer: The model's list or the author's edit.
        list_id: Its row — the list's address the verdicts point at.
        authored_document_id: The task.
        tenant_id: The task's tenant.
        course_node_id: The task's node, which the job carries.
        document: The criteria exactly as the row holds them.
        items: The items to mark, as the model is shown them
            (:func:`items_to_mark`).
    """

    layer: CriteriaLayer
    list_id: uuid.UUID
    authored_document_id: uuid.UUID
    tenant_id: uuid.UUID
    course_node_id: uuid.UUID
    document: list[dict[str, Any]]
    items: tuple[dict[str, str], ...]


class Outcome(StrEnum):
    """How one list of a run ended."""

    MARKED = "marked"
    """The marks are written."""

    TASK_BUSY = "task_busy"
    """Another job of the task is in flight; no call was made."""

    LADDER_EXHAUSTED = "ladder_exhausted"
    """No rung of the stage answered."""

    ANSWER_REFUSED = "answer_refused"
    """The answer did not mark every item, or marked what is not there."""

    CHANGED_MEANWHILE = "changed_meanwhile"
    """The list changed while its marks were being asked for."""


@dataclass(frozen=True, slots=True)
class ListReport:
    """One list of a run, as the administrator reads it — no texts.

    ``place`` and ``work`` count the marks written; ``call_id`` is the
    register row of the answer; ``cost_usd`` is the sum of the job's rows,
    retries included (``None`` when no row carries a price).
    """

    layer: CriteriaLayer
    list_id: uuid.UUID
    outcome: Outcome
    items: int
    place: int = 0
    work: int = 0
    call_id: uuid.UUID | None = None
    cost_usd: Decimal | None = None
    reason: str | None = None


@dataclass(slots=True)
class RunReport:
    """What a run found and did.

    In a dry run ``lists`` is empty and ``estimate_usd`` is set; in a real
    run ``lists`` holds one report per list asked about.
    """

    dry_run: bool
    found_lists: int
    found_items: int
    estimate_usd: float | None = None
    lists: list[ListReport] = field(default_factory=list)


class AnswerRefusedError(Exception):
    """The model's answer cannot be written; the reason, without any text."""


# ── Pure parts ──────────────────────────────────────────────────────


def items_to_mark(
    criteria: Sequence[Criterion], *, remark: bool = False
) -> tuple[dict[str, str], ...]:
    """The items of a list that get a verdict and have no mark, in list order.

    A criterion without mandatory points is judged on its own and is shown
    with ``text`` and ``evidence``; a criterion with points is not an item —
    each of its points is, shown with its ``text``. With ``remark``, the
    items that have a mark too — but for those whose mark the author set
    (``scope_by_author``), which are never asked about.
    """
    items: list[dict[str, str]] = []
    for criterion in criteria:
        if not criterion.mandatory_points:
            if _to_ask(criterion.scope, criterion.scope_by_author, remark=remark):
                items.append(
                    {
                        "id": criterion.id,
                        "text": criterion.text,
                        "evidence": criterion.evidence,
                    }
                )
            continue
        items.extend(
            {"id": point.id, "text": point.text}
            for point in criterion.mandatory_points
            if _to_ask(point.scope, point.scope_by_author, remark=remark)
        )
    return tuple(items)


def _to_ask(scope: ItemScope | None, by_author: bool | None, *, remark: bool) -> bool:
    """Whether an item is asked about: unmarked, or any mark but the author's."""
    if scope is None:
        return True
    return remark and by_author is not True


def scopes_to_write(
    answer: Mapping[str, ItemScope], items: Sequence[Mapping[str, str]]
) -> dict[str, ItemScope]:
    """The model's marks as they are written: each through the net.

    ``answer`` is :func:`read_answer`'s, one mark for each of ``items``; a
    ``place`` on an item whose text has a sign of the whole work is written
    as ``work`` (:func:`~course_supporter.homework.criteria_form.model_scope`).
    """
    texts = {item["id"]: item["text"] for item in items}
    written: dict[str, ItemScope] = {}
    for item_id, scope in answer.items():
        netted = model_scope(scope, texts[item_id])
        if netted is not None:
            written[item_id] = netted
    return written


def scopes_to_normalize(criteria: Sequence[Criterion]) -> dict[str, ItemScope]:
    """The stored marks the net reads otherwise, with the mark to write.

    Each item that gets a verdict, marked ``place`` and not by the author
    (``scope_by_author``), whose text has a sign of the whole work — with
    ``work``, the mark the net reads there; ``normalize-scope`` writes these.
    """
    found: dict[str, ItemScope] = {}
    for criterion in criteria:
        judged = criterion.mandatory_points or (criterion,)
        for item in judged:
            if item.scope_by_author is True:
                continue
            netted = model_scope(item.scope, item.text)
            if netted is not item.scope and netted is not None:
                found[item.id] = netted
    return found


def read_answer(content: str, expected: Sequence[str]) -> dict[str, ItemScope]:
    """The marks the model gave, every one of ``expected`` and nothing else.

    Raises:
        AnswerRefusedError: Not a JSON object, an item without its mark, a key
            that is not an item asked about, or a value that is neither
            ``place`` nor ``work``. The reason names ids, never texts.
    """
    try:
        answer = json.loads(content)
    except json.JSONDecodeError as exc:
        raise AnswerRefusedError(f"the answer is not JSON ({exc.msg})") from exc
    if not isinstance(answer, dict):
        raise AnswerRefusedError(
            f"the answer is a {type(answer).__name__}, not an object"
        )
    missing = [item for item in expected if item not in answer]
    extra = sorted(set(answer) - set(expected))
    if missing or extra:
        raise AnswerRefusedError(
            f"unmarked: {missing or 'none'}; not asked about: {extra or 'none'}"
        )
    admitted = {scope.value for scope in ItemScope}
    wrong = sorted(key for key, value in answer.items() if value not in admitted)
    if wrong:
        raise AnswerRefusedError(f"neither 'place' nor 'work' for {wrong}")
    return {item: ItemScope(answer[item]) for item in expected}


def with_scopes(
    document: Sequence[Mapping[str, Any]], scopes: Mapping[str, ItemScope]
) -> list[dict[str, Any]]:
    """The stored document with ``scopes`` set — and nothing else changed.

    Each mark goes on the criterion or the point whose ``id`` it names, as a
    ``scope`` key after the item's own keys, or in place of the mark it had
    (``remark``); every other key, value and order stays. The result is read
    back by the form, so a mark on a criterion with points, or an unknown id,
    is refused here and never stored.

    Raises:
        ValueError: A mark names an item the document does not have.
        pydantic.ValidationError: The marked document breaks the form.
    """
    marked = copy.deepcopy([dict(criterion) for criterion in document])
    placed: set[str] = set()
    for criterion in marked:
        if criterion["id"] in scopes:
            criterion["scope"] = scopes[criterion["id"]].value
            placed.add(criterion["id"])
        for point in criterion.get("mandatory_points", []):
            if point["id"] in scopes:
                point["scope"] = scopes[point["id"]].value
                placed.add(point["id"])
    unknown = sorted(set(scopes) - placed)
    if unknown:
        msg = f"the list has no items {unknown}"
        raise ValueError(msg)
    criteria_from_document(marked)
    return marked


def estimate_usd(
    lists: Sequence[UnmarkedList],
    *,
    stage: StageConfig,
    registry: ModelRegistryConfig,
) -> float | None:
    """What the run would cost if the stage's first rung answered every list.

    Input: each list's request rendered by the stage's own prompt and counted
    by the router's estimator. Output: the rung's output ceiling when it pins
    one — the first rung reasons, and its reasoning is billed as output inside
    that ceiling (``config/ladders_mentor.yaml``), so the labels alone would
    price a fraction of the answer; otherwise :data:`OUTPUT_TOKENS_PER_ITEM`
    an item and :data:`OUTPUT_TOKENS_PER_CALL` a call. ``None`` when the rung
    has no price in the registry.
    """
    rung = stage.ladder[0]
    model = registry.models.get(rung.model)
    if model is None:
        return None
    prompt = load_prompt(stage.prompt_ref)
    total = 0.0
    for unmarked in lists:
        rendered = prompt.render(items=list(unmarked.items))
        tokens_in = estimate_tokens(rendered.user or "", rendered.system)
        tokens_out = (
            rung.max_output_tokens
            if rung.max_output_tokens is not None
            else OUTPUT_TOKENS_PER_CALL + OUTPUT_TOKENS_PER_ITEM * len(unmarked.items)
        )
        cost = model.estimate_cost(tokens_in, tokens_out)
        if cost is None:
            return None
        total += cost
    return total


# ── Reading ─────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _LiveList:
    """A live stored list, as read: its row, its task and its criteria."""

    layer: CriteriaLayer
    list_id: uuid.UUID
    authored_document_id: uuid.UUID
    tenant_id: uuid.UUID
    course_node_id: uuid.UUID
    document: list[dict[str, Any]]
    criteria: tuple[Criterion, ...]


async def _live_lists(
    session: AsyncSession, *, tenant_id: uuid.UUID | None
) -> AsyncIterator[_LiveList]:
    """The live lists, the model's first, oldest first.

    The model's lists: live and ready. The authors' edits: live. Both of a
    live task — a deleted task's lists are soft-deleted with it. A stored
    document the form cannot read is left out with a warning: there is
    nothing a run can safely write into it.
    """
    for layer, model, ready in (
        (
            CriteriaLayer.MODEL,
            TaskCriteriaList,
            TaskCriteriaList.state == CriteriaListState.READY.value,
        ),
        (CriteriaLayer.AUTHOR, TaskCriteriaOverride, None),
    ):
        stmt = (
            select(
                model.id,
                model.criteria,
                AuthoredDocument.id,
                CourseNode.tenant_id,
                AuthoredDocument.course_node_id,
            )
            .join(AuthoredDocument, AuthoredDocument.id == model.authored_document_id)
            .join(CourseNode, CourseNode.id == AuthoredDocument.course_node_id)
            .where(
                model.deleted_at.is_(None),
                model.criteria.is_not(None),
                AuthoredDocument.deleted_at.is_(None),
            )
            .order_by(model.created_at, model.id)
        )
        if ready is not None:
            stmt = stmt.where(ready)
        if tenant_id is not None:
            stmt = stmt.where(CourseNode.tenant_id == tenant_id)
        for list_id, document, task_id, tenant, node_id in (
            await session.execute(stmt)
        ).tuples():
            try:
                criteria = criteria_from_document(document)
            except ValidationError:
                logger.warning(
                    "criteria_scope_marking_unreadable",
                    layer=layer.value,
                    list_id=str(list_id),
                )
                continue
            yield _LiveList(
                layer=layer,
                list_id=list_id,
                authored_document_id=task_id,
                tenant_id=tenant,
                course_node_id=node_id,
                document=document,
                criteria=criteria,
            )


async def find_unmarked(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID | None = None,
    limit: int | None = None,
    remark: bool = False,
) -> list[UnmarkedList]:
    """The live lists with an item to mark, the model's first, oldest first.

    Which lists are live, and which are left out, is :func:`_live_lists`'s.

    Args:
        session: Reads only.
        tenant_id: Only the lists of this tenant's tasks.
        limit: At most this many lists.
        remark: Every judged item is to mark, marked or not, but for the
            author's own marks (:func:`items_to_mark`).
    """
    found: list[UnmarkedList] = []
    async for live in _live_lists(session, tenant_id=tenant_id):
        items = items_to_mark(live.criteria, remark=remark)
        if not items:
            continue
        found.append(
            UnmarkedList(
                layer=live.layer,
                list_id=live.list_id,
                authored_document_id=live.authored_document_id,
                tenant_id=live.tenant_id,
                course_node_id=live.course_node_id,
                document=live.document,
                items=items,
            )
        )
        if limit is not None and len(found) >= limit:
            return found
    return found


# ── Running ─────────────────────────────────────────────────────────


async def mark_scope(
    session_factory: async_sessionmaker[AsyncSession],
    router: StageRouter | None,
    *,
    tenant_id: uuid.UUID | None = None,
    limit: int | None = None,
    dry_run: bool,
    remark: bool = False,
    stage: StageConfig | None = None,
    registry: ModelRegistryConfig | None = None,
) -> RunReport:
    """Mark the lists :func:`find_unmarked` finds; or, dry, count and price them.

    Args:
        session_factory: Every step opens a short session of its own; none is
            held across a model call.
        router: The router the calls go through; never touched in a dry run,
            where it may be ``None``.
        tenant_id: Only this tenant's lists.
        limit: At most this many lists.
        dry_run: Count the lists and items and estimate the price; call
            nothing, write nothing.
        remark: Ask about the marked items too and replace their marks
            (the module's rules).
        stage: The stage, for the estimate (a dry run only).
        registry: The model registry, for the estimate (a dry run only).
    """
    async with session_factory() as session:
        found = await find_unmarked(
            session, tenant_id=tenant_id, limit=limit, remark=remark
        )
    report = RunReport(
        dry_run=dry_run,
        found_lists=len(found),
        found_items=sum(len(unmarked.items) for unmarked in found),
    )
    if dry_run:
        if stage is not None and registry is not None:
            report.estimate_usd = estimate_usd(found, stage=stage, registry=registry)
        return report
    if router is None:
        msg = "a run that is not dry needs a router"
        raise ValueError(msg)
    for unmarked in found:
        report.lists.append(await _mark_one(session_factory, router, unmarked))
    return report


async def _mark_one(
    session_factory: async_sessionmaker[AsyncSession],
    router: StageRouter,
    unmarked: UnmarkedList,
) -> ListReport:
    """One list: its job, and the job ended however the list ends."""
    head: dict[str, Any] = {
        "layer": unmarked.layer,
        "list_id": unmarked.list_id,
        "items": len(unmarked.items),
    }
    job_id = await _open_job(session_factory, unmarked)
    if job_id is None:
        return _skipped(head, Outcome.TASK_BUSY, "another job of the task is in flight")
    try:
        return await _ask_and_write(session_factory, router, unmarked, job_id, head)
    except BaseException as exc:
        # A defect, not an answer: the job must not stay in flight, or it would
        # hold the task's one slot (``uq_jobs_subject_in_flight``) and refuse
        # its processing and its compositions until a worker's startup sweep.
        await _close_job(session_factory, job_id, failed=type(exc).__name__)
        raise


async def _ask_and_write(
    session_factory: async_sessionmaker[AsyncSession],
    router: StageRouter,
    unmarked: UnmarkedList,
    job_id: uuid.UUID,
    head: dict[str, Any],
) -> ListReport:
    """The call under the list's job, the check of the answer, the write."""
    expected = [item["id"] for item in unmarked.items]
    try:
        with job_scope(job_id), tenant_scope(unmarked.tenant_id):
            result = await router.execute_for_stage(
                STAGE_NAME, expects_json=True, items=list(unmarked.items)
            )
    except LadderExhaustedError as exc:
        reason = f"{exc.stop.value}: no rung answered"
        await _close_job(session_factory, job_id, failed=reason)
        cost = await _job_cost(session_factory, job_id)
        return _skipped(head, Outcome.LADDER_EXHAUSTED, reason, cost=cost)

    cost = await _job_cost(session_factory, job_id)
    try:
        scopes = scopes_to_write(read_answer(result.content, expected), unmarked.items)
        marked = with_scopes(unmarked.document, scopes)
    except (AnswerRefusedError, ValueError, ValidationError) as exc:
        reason = str(exc) if isinstance(exc, AnswerRefusedError) else type(exc).__name__
        await _close_job(session_factory, job_id, failed=reason)
        return _skipped(
            head, Outcome.ANSWER_REFUSED, reason, call_id=result.call_id, cost=cost
        )

    async with session_factory() as session:
        repository: TaskCriteriaListRepository | TaskCriteriaOverrideRepository = (
            TaskCriteriaListRepository(session)
            if unmarked.layer is CriteriaLayer.MODEL
            else TaskCriteriaOverrideRepository(session)
        )
        written = await repository.write_scopes(
            unmarked.list_id, seen=unmarked.document, marked=marked
        )
        await session.commit()
    if not written:
        reason = "the list changed while its marks were asked for"
        await _close_job(session_factory, job_id, failed=reason)
        return _skipped(
            head, Outcome.CHANGED_MEANWHILE, reason, call_id=result.call_id, cost=cost
        )

    await _close_job(session_factory, job_id, failed=None)
    counts = Counter(scopes.values())
    logger.info(
        "criteria_scope_marking_written",
        layer=unmarked.layer.value,
        list_id=str(unmarked.list_id),
        place=counts[ItemScope.PLACE],
        work=counts[ItemScope.WORK],
        call_id=str(result.call_id) if result.call_id else None,
    )
    return ListReport(
        **head,
        outcome=Outcome.MARKED,
        place=counts[ItemScope.PLACE],
        work=counts[ItemScope.WORK],
        call_id=result.call_id,
        cost_usd=cost,
    )


def _skipped(
    head: dict[str, Any],
    outcome: Outcome,
    reason: str,
    *,
    call_id: uuid.UUID | None = None,
    cost: Decimal | None = None,
) -> ListReport:
    """A list left as it was, and the log line that says why."""
    logger.warning(
        "criteria_scope_marking_skipped",
        layer=head["layer"].value,
        list_id=str(head["list_id"]),
        outcome=outcome.value,
        reason=reason,
    )
    return ListReport(
        **head, outcome=outcome, reason=reason, call_id=call_id, cost_usd=cost
    )


async def _open_job(
    session_factory: async_sessionmaker[AsyncSession], unmarked: UnmarkedList
) -> uuid.UUID | None:
    """The list's job, already ``active``; None when the task has one in flight."""
    async with session_factory() as session:
        jobs = JobRepository(session)
        try:
            job = await jobs.create(
                tenant_id=unmarked.tenant_id,
                course_node_id=unmarked.course_node_id,
                job_type=JobType.CRITERIA_SCOPE_MARKING,
                input_params={
                    "layer": unmarked.layer.value,
                    "list_id": str(unmarked.list_id),
                },
                subject_type=JOB_SUBJECT_TYPE[JobType.CRITERIA_SCOPE_MARKING],
                subject_id=unmarked.authored_document_id,
            )
            await jobs.update_status(job.id, "active")
            await session.commit()
        except IntegrityError:
            await session.rollback()
            return None
    return job.id


async def _close_job(
    session_factory: async_sessionmaker[AsyncSession],
    job_id: uuid.UUID,
    *,
    failed: str | None,
) -> None:
    """End the job: ``complete`` when the marks are written, else ``failed``.

    A job a worker's startup sweep already ended is left as it is: the marks,
    if written, stand either way.
    """
    async with session_factory() as session:
        try:
            await JobRepository(session).update_status(
                job_id,
                "failed" if failed is not None else "complete",
                error_message=failed,
            )
            await session.commit()
        except ValueError as exc:
            logger.warning(
                "criteria_scope_marking_job_not_closed",
                job_id=str(job_id),
                reason=str(exc),
            )


async def _job_cost(
    session_factory: async_sessionmaker[AsyncSession], job_id: uuid.UUID
) -> Decimal | None:
    """The priced rows of the job, summed: the list's cost, retries included."""
    async with session_factory() as session:
        cost: Decimal | None = await session.scalar(
            select(func.sum(ExternalServiceCall.cost_usd)).where(
                ExternalServiceCall.job_id == job_id
            )
        )
    return cost


# ── Aligning the stored marks (step 3) ──────────────────────────────


@dataclass(slots=True)
class NormalizeReport:
    """What ``normalize-scope`` found and did — ids and counts, no texts.

    Attributes:
        dry_run: Nothing was written.
        lists: The lists with a mark to change; in a real run, the ones written.
        items: Their items whose mark changes (written, in a real run).
        changed_meanwhile: The lists left alone because they changed between
            the read and the write (a real run only).
    """

    dry_run: bool
    lists: int = 0
    items: int = 0
    changed_meanwhile: list[uuid.UUID] = field(default_factory=list)


async def normalize_scope(
    session_factory: async_sessionmaker[AsyncSession], *, dry_run: bool
) -> NormalizeReport:
    """Write ``work`` where a stored model's ``place`` is read as ``work``.

    Over every live list (:func:`_live_lists`): the items
    :func:`scopes_to_normalize` finds are written by :func:`with_scopes` into
    the SAME row, conditional on the document read (``write_scopes``), so the
    list's address and every other key stay. No model is called, no job is
    opened. A dry run only counts.
    """
    report = NormalizeReport(dry_run=dry_run)
    async with session_factory() as session:
        found = [
            (live, fixes)
            async for live in _live_lists(session, tenant_id=None)
            if (fixes := scopes_to_normalize(live.criteria))
        ]
    for live, fixes in found:
        if not dry_run:
            async with session_factory() as session:
                repository: (
                    TaskCriteriaListRepository | TaskCriteriaOverrideRepository
                ) = (
                    TaskCriteriaListRepository(session)
                    if live.layer is CriteriaLayer.MODEL
                    else TaskCriteriaOverrideRepository(session)
                )
                written = await repository.write_scopes(
                    live.list_id,
                    seen=live.document,
                    marked=with_scopes(live.document, fixes),
                )
                await session.commit()
            if not written:
                report.changed_meanwhile.append(live.list_id)
                logger.warning(
                    "criteria_scope_normalize_skipped",
                    layer=live.layer.value,
                    list_id=str(live.list_id),
                    reason="the list changed while it was being aligned",
                )
                continue
            logger.info(
                "criteria_scope_normalized",
                layer=live.layer.value,
                list_id=str(live.list_id),
                items=len(fixes),
            )
        report.lists += 1
        report.items += len(fixes)
    return report
