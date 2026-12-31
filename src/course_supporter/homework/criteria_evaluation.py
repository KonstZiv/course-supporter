"""The evaluation stage of a text task: verdicts on the criteria in force (09b).

Purpose:
    The first half of the new path's review of a ``task`` or a ``short_task``:
    a verdict on every criterion of the list in force, each backed by a quote
    the code finds in the work or by a sentence on what is missing, settled by
    the rules of :mod:`course_supporter.homework.criteria_verdicts` and stored
    for the explanation stage and the review's builder.

Interface:
    :func:`evaluate_criteria` — what the stage executor
    (``homework/path_stages.py``) hands its context and its execution to. It
    returns the stage's outcome and writes the verdict rows in the body's
    session, so they are committed together with the checkpoint that marks the
    stage done (``impl-rules#12``; ``homework/path_runner.py``).

    :class:`CriteriaSource` — where the list in force comes from. Production
    reads the stored one (:class:`StoredCriteria`); a test hands its own.

Steps:
    1. The list in force. None — the author changed the task after the work was
       taken — and the revision is held with
       :attr:`FreezeReason.CRITERIA_UNAVAILABLE` before this stage pays for
       anything (decision 6): a review never composes a list, the author pays
       for one and asks for it (M-71). One — the other revisions of the task
       held for it are put back in the queue (``PRE-FLIGHT.md`` 9.2, entry 1).
    2. One request about every item of the list.
    3. The verdicts that cannot stand as given — a quote not found, too long,
       too short, of several lines, missing, or the author's (a project's
       base, chain K3); a "not met" without a sentence — are asked about once
       more, alone, each with its reason, of the rung that answered
       (``PRE-FLIGHT.md`` 9.5 (a); widened 2026-10-02).
    4. The verdicts are settled — the resubmission safeguard reads the latest
       earlier verdicts of the same list (``same_list.py``: another row with
       the same criteria is the same list) and, for the items it may keep, the
       origin of each and that submission's work (task 13b; "The safeguard's
       origin" below) — and written, each with its
       remark's state since the student's earlier attempt (task 12a) and, on
       the text types' two stages, each criterion with its hint's rung (task
       12b; "The hint's rung" below). On a
       project's stage a "not met" keeps the place of its problem in the
       student's files when its line is there (chain K5); nothing is asked
       again for one that is not. A project's request reads its whole
       changed files with the author's lines marked, when the marked text
       fits the project's input budget, and without a mark when it does not
       (chain K5).

The earlier attempt (task 13, K4):
    On the two stages of the text types alone — ``criteria_evaluation`` and
    ``criteria_evaluation_with_replies``, by the stage's name as the switches
    above — and on a repeated attempt alone (a path of a ``repeat_*`` state),
    the first request is also shown what the earlier attempt's review found
    and what changed in the work since
    (:func:`~course_supporter.homework.earlier_review.read_attempt_memory`):
    a hint where to look, never an answer — nothing is carried over by code,
    the verdicts are settled as ever, the safeguard included. The second
    request about some items is what it was. No earlier attempt, or nothing
    of it left to show — the request is a first attempt's. A project's stage
    and a test are shown nothing.

The safeguard's origin (task 13b, step 2):
    Before the verdicts are settled, for each item whose latest earlier
    verdict on this list was "met" and whose settled word is no "met" that
    stands, the stage reads its origin — the latest earlier submission where
    the model itself said "met" on it
    (``SubmissionVerdictRepository.origin_verdicts``) — and that submission's
    work, once per submission, by ``context.earlier_work``: the source the
    earlier attempt's work is read with
    (:class:`~course_supporter.homework.earlier_review.DoorsEarlierWork`).
    ``settle_verdicts`` gets them cut into blocks and stays pure. A work that
    cannot be read is logged (``criteria_evaluation_origin_unreadable``, the
    kind of the error alone) and keeps nothing. A project's origin is read
    by its own door's reading parts — the student's files against that
    submission's base, as its evaluation was handed them — so its blocks are
    cut as this work's are. Every earlier "met" not kept is logged with its
    reason (``criteria_evaluation_safeguard_declined``).

The hint's rung (task 12b):
    On the two stages of the text types alone — ``criteria_evaluation`` and
    ``criteria_evaluation_with_replies``, the switch by the stage's name as
    the earlier attempt's — each criterion's row gets its rung
    (:func:`~course_supporter.homework.criteria_verdicts.with_hint_rungs`),
    counted here, beside the remark's state, from three reads: the earlier
    attempt's rows (the same ``earlier_attempt`` the states are counted
    against), the highest rung of the earlier attempts against the same list
    (``highest_hint_rungs``, read only when a remark is "broken"), and the
    comments under the remarks of the earlier attempt's review and of its copies
    since (``reviews_of_attempt``, the store's
    ``thread``; read only when a remark is "open"). The topics of the replies
    are known here: the reply screen judges them in the doors, before every
    stage (``homework/reply_screen.py``); a reply it could not judge has none
    and gives nothing. A project's stage writes no rung.

The student's replies (task 12a, K4):
    On ``criteria_evaluation_with_replies`` alone — the switch by the stage's
    name, as the project's — the request also shows the student's replies
    that await an answer, on the topic and not hostile
    (:func:`~course_supporter.homework.student_replies.replies_for_evaluation`),
    read from :class:`~course_supporter.homework.reply_source.ReplySource`.
    Nothing after the answer changes: a "met" still stands on a quote of the
    student's files, so a reply can move a verdict only by pointing to a line
    the work has.

Failure:
    No list is not a failure (step 1). A ladder that gives no answer — on
    either request — raises ``LadderExhaustedError`` to the body, which holds
    or retries the stage: a provider that fails must not turn into a "not met"
    for the student. An answer cut off at the output ceiling under the schema
    stops the ladder the same way (task 09a), and nothing is written.

Repeating the task:
    A ladder that gives no answer to the SECOND request makes the body retry
    the whole task (``path_runner._stage_produced_nothing``, ``arq.Retry``),
    and its checkpoint says only "the stage is not done". The first answer,
    paid for, would be asked for again. So when there are items to ask again,
    the stage keeps the first answer in Redis (``StageContext.arq``) before the
    second request, and the next pass of the same task — same input, same
    stage — begins at the second request: ``agent.evaluate`` is not called,
    the kept answer is the first, and ``first_call_id`` of the rows is the
    kept ``call_id``, the register row of the answer that was paid for. The
    key is deleted once the verdict rows are written; a retry that fails
    leaves it to its lifetime. The key, the value and the lifetime are in
    :mod:`course_supporter.homework.first_answer_store`.

    The kept answer is refused, and asked for anew, when it is unreadable or
    when the rung that gave it is no longer on the stage's ladder (the second
    request goes to that rung). No queue, or an error of Redis on a read, a
    write or a delete: the stage goes as it went without all this, and the log
    gets one warning line with a code and no value. The log lines
    (identifiers, codes and numbers only): ``criteria_evaluation_first_answer_kept``,
    ``..._reused`` (``call_id``, ``age_s``) and ``..._discarded`` (``reason``:
    ``unreadable``, ``rung_gone``, ``redis_error``).

    What lies in Redis under the key is the student's quotes and the model's
    words. It lives up to 1980 s (with the settings as they come) from the
    write in the first pass; a reuse does not extend it. After the last failed
    pass the body closes the submission as ``FAILED``, which counts as
    finished, so the student's deletion (the command refuses only while a
    submission is not finished) may come before the lifetime ends: the key then
    goes by itself when the lifetime passes. The key does not see a change of
    the prompt's text under the same ``prompt_ref``.

Replacing:
    The stage depends on :class:`CriteriaSource`, on the agent's two methods
    (:class:`~course_supporter.agents.criteria_evaluator.CriteriaEvaluatorAgent`),
    on the pure rules and on the verdict repository — each replaceable without
    touching the others.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Protocol

import structlog

from course_supporter.agents.criteria_evaluator import (
    CriteriaEvaluatorAgent,
    Evaluated,
    EvaluationInput,
    request_chars,
)
from course_supporter.criteria_kinds import VerdictItemKind, VerdictValue
from course_supporter.homework import remark_comments
from course_supporter.homework.criteria_list_service import (
    CriteriaInForce,
    StoredCriteria,
)
from course_supporter.homework.criteria_verdicts import (
    EvaluationAnswer,
    SafeguardOrigin,
    SubmittedWork,
    item_scopes,
    items_to_ask_again,
    judged_items,
    places_read_as_work,
    safeguard_candidates,
    settle_verdicts,
    with_hint_rungs,
    with_remark_states,
)
from course_supporter.homework.doors import DoorReading
from course_supporter.homework.earlier_review import fit_memory, read_attempt_memory
from course_supporter.homework.first_answer_store import (
    FirstAnswerStore,
    first_answer_key,
)
from course_supporter.homework.mentor_context import mark_authors_lines
from course_supporter.homework.path_checkpoint import FreezeReason
from course_supporter.homework.path_config import (
    ModelStage,
    SubmissionState,
    get_path_config,
)
from course_supporter.homework.path_continuation import resume_awaiting_criteria
from course_supporter.homework.path_stages import (
    CRITERIA_EVALUATION,
    CRITERIA_EVALUATION_WITH_REPLIES,
    PROJECT_CRITERIA_EVALUATION,
    StageOutcome,
)
from course_supporter.homework.remark_comments import ThreadScope
from course_supporter.homework.reply_source import default_reply_source
from course_supporter.homework.same_list import same_lists
from course_supporter.homework.student_replies import replies_for_evaluation
from course_supporter.homework.task_context import load_task_context
from course_supporter.homework.text_budget import project_path_budget_chars
from course_supporter.homework.work_blocks import WorkBlocks
from course_supporter.language import display_name
from course_supporter.remark_kinds import RemarkState
from course_supporter.storage.homework_repository import HomeworkRepository
from course_supporter.storage.orm import (
    AuthoredDocument,
    CourseNode,
    HomeworkSubmission,
)
from course_supporter.storage.submission_verdict_repository import (
    EarlierAttempt,
    SubmissionVerdictRepository,
    VerdictRecord,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from course_supporter.homework.earlier_review import (
        AttemptMemory,
        EarlierWorkSource,
    )
    from course_supporter.homework.path_stages import StageContext
    from course_supporter.homework.remark_comments import CommentRecord
    from course_supporter.homework.reply_source import ReplySource
    from course_supporter.homework.student_replies import EvaluationReply
    from course_supporter.llm.stage_router import StageExecution

logger = structlog.get_logger(__name__)

MEMORY_STAGES: frozenset[str] = frozenset(
    {CRITERIA_EVALUATION, CRITERIA_EVALUATION_WITH_REPLIES}
)
"""The stages shown the earlier attempt (task 13, K4): the text types' two."""

HINT_RUNG_STAGES: frozenset[str] = frozenset(
    {CRITERIA_EVALUATION, CRITERIA_EVALUATION_WITH_REPLIES}
)
"""The stages that write each criterion's hint rung (task 12b): the text
types' two; a project's evaluation writes none."""


class CriteriaSource(Protocol):
    """Where a review takes the list in force from."""

    async def in_force(
        self, authored_document_id: uuid.UUID
    ) -> CriteriaInForce | None: ...


async def evaluate_criteria(
    context: StageContext,
    *,
    execution: StageExecution,
    criteria_source: CriteriaSource | None = None,
    reply_source: ReplySource | None = None,
) -> StageOutcome:
    """Give the submission its verdicts on the criteria in force.

    Args:
        context: The stage's context; ``work`` must carry the files the doors
            read. For a project, ``door.base_files`` is the author's base its
            quotes are told apart from (chain K3).
        execution: The stage's description as the router runs it.
        criteria_source: Where the list comes from; ``None`` — the stored one,
            read in a session of its own (``context.session_factory``).
        reply_source: Where the student's replies come from, on the stage
            with replies alone; ``None`` — the production source
            (:func:`~course_supporter.homework.reply_source.default_reply_source`).

    Returns:
        ``ok`` with the verdicts written; ``freezes`` when there is no list.

    Raises:
        LadderExhaustedError: A request got no answer (see the module).
        ValueError: ``context.work`` is empty — the doors read no files, so no
            quote could be found and every "met" would read "not met".
    """
    submission = context.submission
    log = logger.bind(submission_id=str(submission.id), stage=context.stage_name)

    source = (
        criteria_source
        if criteria_source is not None
        else StoredCriteria(context.session_factory)
    )
    listed = await source.in_force(submission.authored_document_id)
    if listed is None:
        log.info("criteria_evaluation_awaiting_criteria")
        return StageOutcome.freezes(FreezeReason.CRITERIA_UNAVAILABLE)
    await _continue_the_waiting(context, log=log)
    # Everything read of the earlier attempts below goes by this list,
    # whatever row of it they were judged against.
    listed = replace(
        listed,
        same_as=await same_lists(
            context.session,
            submission.authored_document_id,
            (listed.layer, listed.source_id),
        ),
    )

    if not context.work:
        msg = (
            "the evaluation stage needs the work file by file, and the doors gave none"
        )
        raise ValueError(msg)
    base = context.door.base_files if context.door is not None else ()
    work = SubmittedWork(context.work, base=base)
    # The one switch of project chain K5, by the stage's name. The project's
    # prompt reads the marks of the author's lines in a whole changed file
    # and asks a "not met" for the line where its problem stands, which its
    # review shows. The text types' prompt is calibrated: their input, rows
    # and reviews stay byte for byte what they were.
    project = context.stage_name == PROJECT_CRITERIA_EVALUATION

    title, description, text = await load_task_context(
        context.session, submission.authored_document_id
    )
    shown = EvaluationInput(
        task_title=title,
        task_description=description,
        task_text=text,
        criteria=listed.criteria,
        submission_text=_marked(context) if project else context.submission_text,
        language=await course_language(context.session, submission),
        replies=await _replies_shown(context, reply_source, log=log),
    )
    shown = replace(shown, memory=await _memory_shown(context, listed, shown, log=log))
    agent = CriteriaEvaluatorAgent(context.router)

    # The first answer of an earlier pass of this very task, when the second
    # request failed it (module: "Repeating the task").
    store = _first_answer_store(context, shown, execution, log=log)
    reused = await _reused_first_answer(store, execution, log=log)
    first = (
        reused
        if reused is not None
        else await agent.evaluate(shown, execution=execution)
    )
    again: Evaluated | None = None
    repeat: EvaluationAnswer | None = None
    to_repeat = items_to_ask_again(first.answer, work)
    if to_repeat:
        if store is not None and reused is None:
            await store.keep(first, items=len(to_repeat))
        log.info(
            "criteria_evaluation_asking_again",
            items={item.id: item.reason.value for item in to_repeat},
            provider=first.provider,
            model=first.model,
        )
        again = await agent.ask_again(
            shown, to_repeat, first.answer, execution=_on_the_rung(execution, first)
        )
        repeat = again.answer

    verdicts = SubmissionVerdictRepository(context.session)
    earlier = await verdicts.previous_verdicts(
        tenant_id=submission.tenant_id,
        submission_id=submission.id,
        lists=listed.addresses,
    )
    origins = await _safeguard_origins(
        context,
        verdicts,
        listed,
        safeguard_candidates(listed, first.answer, repeat, work=work, earlier=earlier),
        log=log,
    )
    records = settle_verdicts(
        listed,
        first.answer,
        repeat,
        work=work,
        earlier=earlier,
        origins=origins,
        place_unmet=project,
        first_call_id=first.call_id,
        repeat_call_id=again.call_id if again is not None else None,
    )
    # The state of each remark since the earlier attempt (task 12a), written
    # with the rows: counted anew whenever the stage writes them.
    attempt = await verdicts.earlier_attempt(
        tenant_id=submission.tenant_id,
        submission_id=submission.id,
        lists=listed.addresses,
    )
    records = with_remark_states(
        records,
        attempt.rows if attempt is not None else None,
        lists=listed.addresses,
    )
    records = await _with_hint_rungs(context, verdicts, listed, records, attempt)
    await verdicts.replace_for_submission(
        tenant_id=submission.tenant_id,
        submission_id=submission.id,
        criteria_layer=listed.layer,
        criteria_source_id=listed.source_id,
        records=records,
    )
    if store is not None and (to_repeat or store.found):
        await store.forget()
    _log_settled(log, records, first, listed=listed, origins=origins)
    return StageOutcome.ok()


async def _safeguard_origins(
    context: StageContext,
    verdicts: SubmissionVerdictRepository,
    listed: CriteriaInForce,
    wanted: frozenset[str],
    *,
    log: Any,
) -> dict[str, SafeguardOrigin]:
    """Each item's origin and its work, for the safeguard (task 13b).

    Read only for the items the safeguard will be asked about
    (``safeguard_candidates``) — a "met" of theirs on the same list before,
    and no "met" of the model's that stands now — and each origin's work once,
    by the source the earlier attempt's work is read with
    (``context.earlier_work``, ``earlier_review.DoorsEarlierWork``), before
    ``settle_verdicts``, which stays pure. A project's origin is read by that
    source as the project's door read it — the student's files against the
    origin's own base (``project_submission.read_project_work``) — so its
    blocks carry the keys this work's do.
    """
    if not wanted:
        return {}
    submission = context.submission
    rows = await verdicts.origin_verdicts(
        tenant_id=submission.tenant_id,
        submission_id=submission.id,
        lists=listed.addresses,
        item_ids=wanted,
    )
    source = context.earlier_work
    works: dict[uuid.UUID, WorkBlocks | None] = {}
    for row in rows.values():
        if row.submission_id not in works:
            works[row.submission_id] = await _origin_work(
                context, row.submission_id, source, log=log
            )
    return {
        item_id: SafeguardOrigin(verdict=row, work=works[row.submission_id])
        for item_id, row in rows.items()
    }


async def _origin_work(
    context: StageContext,
    origin_id: uuid.UUID,
    source: EarlierWorkSource | None,
    *,
    log: Any,
) -> WorkBlocks | None:
    """The origin's work cut into blocks; ``None`` when it cannot be read.

    One log line when it cannot, with the kind of the error — never its
    message, which may quote the work — as the memory of the evaluation does.
    """
    origin = await context.session.get(HomeworkSubmission, origin_id)
    if source is None or origin is None:
        log.warning(
            "criteria_evaluation_origin_unreadable",
            origin_submission_id=str(origin_id),
            error="no_source" if source is None else "no_submission",
        )
        return None
    try:
        reading = await source.read(context.session, origin)
    except Exception as exc:
        category = getattr(getattr(exc, "category", None), "value", None)
        log.warning(
            "criteria_evaluation_origin_unreadable",
            origin_submission_id=str(origin_id),
            error=type(exc).__name__,
            category=category if isinstance(category, str) else None,
        )
        return None
    return WorkBlocks(reading.files)


async def _with_hint_rungs(
    context: StageContext,
    verdicts: SubmissionVerdictRepository,
    listed: CriteriaInForce,
    records: tuple[VerdictRecord, ...],
    attempt: EarlierAttempt | None,
) -> tuple[VerdictRecord, ...]:
    """Each criterion's hint rung, on the text types' stages alone (task 12b).

    ``records`` carry their states (``with_remark_states``); see the module,
    "The hint's rung", for what is read and when. A project's records are
    returned as they are.
    """
    if context.stage_name not in HINT_RUNG_STAGES:
        return records
    submission = context.submission
    states = {
        record.item_id: record.remark_state
        for record in records
        if record.item_kind is VerdictItemKind.CRITERION
    }
    highest = (
        await verdicts.highest_hint_rungs(
            tenant_id=submission.tenant_id,
            submission_id=submission.id,
            lists=listed.addresses,
        )
        if RemarkState.BROKEN in states.values()
        else {}
    )
    still_open = {item for item, state in states.items() if state is RemarkState.OPEN}
    replies: Sequence[CommentRecord] = ()
    if attempt is not None and still_open and attempt.task_version is not None:
        reviews = await verdicts.reviews_of_attempt(
            tenant_id=submission.tenant_id,
            submission_id=submission.id,
            attempt_id=attempt.submission_id,
        )
        under = await remark_comments.build_remark_comment_repository(
            context.session
        ).thread(
            ThreadScope(
                tenant_id=submission.tenant_id,
                student_id=submission.student_id,
                authored_document_id=submission.authored_document_id,
                # Where the replies to its remarks are: its version, not ours. One
                # of an earlier version counts only if it was judged there: the
                # doors read the replies of the version in force alone.
                task_version=attempt.task_version,
            ),
            [
                record.item_id
                for record in records
                if record.item_id.partition(".")[0] in still_open
            ],
        )
        replies = [comment for comment in under if comment.submission_id in reviews]
    return with_hint_rungs(
        records,
        earlier=attempt.rows if attempt is not None else None,
        highest=highest,
        replies=replies,
    )


def _first_answer_store(
    context: StageContext,
    shown: EvaluationInput,
    execution: StageExecution,
    *,
    log: Any,
) -> FirstAnswerStore | None:
    """Where the first answer is kept; ``None`` where no queue is at hand."""
    if context.arq is None:
        return None
    key = first_answer_key(context.submission.id, context.stage_name, shown, execution)
    return FirstAnswerStore(context.arq, key, log=log)


async def _reused_first_answer(
    store: FirstAnswerStore | None, execution: StageExecution, *, log: Any
) -> Evaluated | None:
    """The first answer an earlier pass paid for, when it can still be used.

    ``None`` — none kept, or one that is refused: unreadable, or given by a
    rung the stage's ladder no longer has (the second request goes to that
    rung, :func:`_on_the_rung`). The stage then asks the first request itself.
    """
    if store is None:
        return None
    recalled = await store.recall()
    if recalled is None:
        return None
    try:
        _on_the_rung(execution, recalled.evaluated)
    except RuntimeError:
        store.discard("rung_gone")
        return None
    store.reused(recalled)
    return recalled.evaluated


async def _replies_shown(
    context: StageContext, source: ReplySource | None, *, log: Any
) -> tuple[EvaluationReply, ...] | None:
    """The student's replies the request shows: on the stage with replies alone.

    ``None`` on every other stage, whose request has no slot for them and
    stays byte for byte what it was (task 12a, K4).
    """
    if context.stage_name != CRITERIA_EVALUATION_WITH_REPLIES:
        return None
    reader = source if source is not None else default_reply_source()
    read = await reader.replies(
        context.session,
        context.submission,
        task_type=context.path_key.task_type,
        config=context.config,
    )
    shown = replies_for_evaluation(read.entries)
    log.info(
        "criteria_evaluation_replies_shown",
        replies=len(shown),
        unjudged=len(read.unjudged),
    )
    return shown


async def _memory_shown(
    context: StageContext,
    listed: CriteriaInForce,
    shown: EvaluationInput,
    *,
    log: Any,
) -> AttemptMemory | None:
    """What the first request is shown of the earlier attempt (task 13, K4).

    ``None`` on every stage but the text types' two and on a first attempt:
    their request stays byte for byte what it was. The current work is the
    doors' reading (``context.door``); a context without one — a test — is
    read from its text and files. The share above which the work counts as
    rewritten, the lines of context and the ceiling of the growth are the
    path file's (``attempt_memory``). The ceiling is measured on this stage's
    own request — ``shown`` (everything but the memory) rendered by its
    prompt with the memory and without it
    (:func:`~course_supporter.homework.earlier_review.fit_memory`); why the
    difference or the memory is not shown is logged with the numbers and no
    text of the work.

    Whether the memory is shown, and why not, is also written into the attempt
    receipt (``attempt_receipt["memory"]``, DD-SP-DP).
    """
    if context.stage_name not in MEMORY_STAGES:
        return None
    if context.path_key.state is SubmissionState.FIRST:
        return None
    config = context.config if context.config is not None else get_path_config()
    current = (
        context.door
        if context.door is not None
        else DoorReading(text=context.submission_text, files=context.work)
    )
    settings = config.attempt_memory
    judged = judged_items(listed.criteria)
    read = await read_attempt_memory(
        context.session,
        context.submission,
        current=current,
        lists=listed.addresses,
        judged=judged,
        source=context.earlier_work,
        rewritten_share=settings.rewritten_share,
        context_lines=settings.diff_context_lines,
    )
    if read is None:
        log.info("criteria_evaluation_memory_none", reason=None)
        await _store_memory_mark(context, reason="nothing_to_show")
        return None
    stage = context.stage
    if not isinstance(stage, ModelStage):  # pragma: no cover - a model stage
        msg = f"{context.stage_name} is not a model stage"
        raise TypeError(msg)
    fitted = fit_memory(
        read,
        request_chars=lambda memory: request_chars(
            replace(shown, memory=memory), prompt_ref=stage.prompt_ref, expected=judged
        ),
        max_growth=settings.max_growth,
    )
    memory = fitted.memory
    if memory is None:
        log.info(
            "criteria_evaluation_memory_none",
            reason=fitted.reason,
            base_chars=fitted.base_chars,
            growth=round(fitted.growth, 4),
            max_growth=settings.max_growth,
        )
        await _store_memory_mark(context, reason=fitted.reason)
        return None
    log.info(
        "criteria_evaluation_memory_shown",
        reason=fitted.reason,
        base_chars=fitted.base_chars,
        growth=round(fitted.growth, 4),
        sent_growth=round(fitted.sent_growth, 4),
        max_growth=settings.max_growth,
        earlier_submission_id=str(memory.earlier_submission_id),
        verdicts=None if memory.verdicts is None else len(memory.verdicts),
        diff_chars=None if memory.diff is None else len(memory.diff),
        lines_added=memory.lines_added,
        lines_removed=memory.lines_removed,
        changed_share=memory.changed_share,
        criteria_changed=memory.criteria_changed,
        task_changed=memory.task_changed,
        rewritten=memory.rewritten,
        earlier_work_unavailable=memory.earlier_work_unavailable,
    )
    await _store_memory_mark(context, reason=fitted.reason, memory=memory)
    return memory


async def _store_memory_mark(
    context: StageContext,
    *,
    reason: str | None,
    memory: AttemptMemory | None = None,
) -> None:
    """Write the codes-and-numbers memory mark into ``attempt_receipt``."""
    mark: dict[str, Any] = {
        "shown": memory is not None,
        "reason": reason,
        "earlier_submission_id": (
            None if memory is None else str(memory.earlier_submission_id)
        ),
        "verdicts": (
            None if memory is None or memory.verdicts is None else len(memory.verdicts)
        ),
        "diff_chars": (
            None if memory is None or memory.diff is None else len(memory.diff)
        ),
    }
    await HomeworkRepository(context.session).store_attempt_memory(
        context.submission.id, memory=mark
    )


def _marked(context: StageContext) -> str:
    """A project's delta context with the author's lines marked, when it fits.

    The marks of chain K5
    (:func:`~course_supporter.homework.mentor_context.mark_authors_lines`),
    over the student's and the base's files the door read; all or nothing
    against the project's new-path input budget
    (:func:`~course_supporter.homework.text_budget.project_path_budget_chars`):
    a context that would not fit marked goes as the door read it.
    """
    door = context.door
    if door is None:
        return context.submission_text
    return mark_authors_lines(
        context.submission_text,
        student={file.name: file.text for file in door.files},
        base={file.name: file.text for file in door.base_files},
        budget_chars=project_path_budget_chars(),
    )


async def _continue_the_waiting(context: StageContext, *, log: Any) -> None:
    """Put back the task's revisions that wait for the list this stage just got.

    Entry 1 of three (``PRE-FLIGHT.md`` 9.2), and a net under the other two: the
    author's request and edit continue the works themselves. Right after the
    list is got, not after the verdicts: it is in force whatever this
    evaluation's fate.

    In a session of its own: the body's carries this stage's verdict rows to
    the commit that marks the stage done. Best-effort: a queue that refuses
    must not cost this submission its review — the author's edit and the
    worker's start are the other two entries.
    """
    if context.arq is None:
        return
    submission = context.submission
    try:
        async with context.session_factory() as session:
            await resume_awaiting_criteria(
                session,
                context.arq,
                tenant_id=submission.tenant_id,
                authored_document_id=submission.authored_document_id,
            )
    except Exception:
        log.warning("criteria_evaluation_continuation_failed", exc_info=True)


def _on_the_rung(execution: StageExecution, evaluated: Evaluated) -> StageExecution:
    """The same stage, its ladder cut to the rung that gave the first answer.

    The model whose quotes did not stand is asked to mend them — not a
    stronger one, and not the whole ladder again (``PRE-FLIGHT.md`` 9.5 (a)).
    A ladder that lists one provider and model twice (with two reasoning
    forms, say) is cut to the first of them: the router reports which model
    answered, not which of its rungs.

    The repeat keeps the stage's money ceiling as its own: what is left of it
    after the first request lives inside the router's walk and does not cross
    to a second one. The ceiling was counted with the repeat inside it
    (``PRE-FLIGHT.md`` 9.6), so it bounds the repeat with room to spare.

    The execution is marked as an item repeat on that rung's position
    (``repeat_on_rung``): the register then tells the repeat from the first
    request and keeps the rung's place on the whole ladder. What is sent is
    the same.
    """
    for position, rung in enumerate(execution.stage.ladder, start=1):
        if (rung.provider, rung.model) == (evaluated.provider, evaluated.model):
            return replace(
                execution,
                stage=execution.stage.model_copy(update={"ladder": [rung]}),
                repeat_on_rung=position,
            )
    msg = (
        f"the rung that answered ({evaluated.provider}/{evaluated.model}) is not "
        "on the stage's ladder"
    )
    raise RuntimeError(msg)


async def course_language(
    session: AsyncSession, submission: HomeworkSubmission
) -> str | None:
    """The course's language by name — for the sentences on what is missing.

    The language of the criteria list (``PRE-FLIGHT.md`` 9.9): the task's own,
    else the course root's, which a task inherits when it has none. Public so
    ``scripts/record_evaluation_input.py`` reads it as the stage does.
    """
    document = await session.get(AuthoredDocument, submission.authored_document_id)
    code = document.language if document is not None else None
    if not code:
        root = await session.get(CourseNode, submission.course_node_id)
        code = root.default_language if root is not None else None
    return display_name(code) if code else None


def _log_settled(
    log: Any,
    records: Sequence[VerdictRecord],
    first: Evaluated,
    *,
    listed: CriteriaInForce,
    origins: Mapping[str, SafeguardOrigin],
) -> None:
    """One event per flag a verdict row carries, then the summary.

    The safeguard's every firing is logged (decision 7): it is the one rule
    that can hide a real decline, and the log is where that shows. So is every
    earlier "met" it did not keep, with the reason (task 13b): ``no_origin``,
    ``origin_unreadable``, ``block_changed``, ``work_changed`` — and whether
    the item had no ``scope`` mark, read as the whole work, or a ``place``
    mark the net read as the whole work by a sign in its text
    (``place_read_as_work``, addendum 3). So is every quote
    that did not stand after the repeat, and every item that fell for a quote
    of the project's base — the flags for the author.
    """
    scopes = item_scopes(listed.criteria)
    widened = places_read_as_work(listed.criteria)
    for record in records:
        if record.safeguard_declined is not None:
            origin = origins.get(record.item_id)
            scope = scopes.get(record.item_id)
            log.info(
                "criteria_evaluation_safeguard_declined",
                item_id=record.item_id,
                reason=record.safeguard_declined.value,
                scope=None if scope is None else scope.value,
                unscoped=scope is None,
                place_read_as_work=record.item_id in widened,
                origin_submission_id=(
                    None if origin is None else str(origin.verdict.submission_id)
                ),
            )
        if record.quote_not_found:
            log.info("criteria_evaluation_quote_not_found", item_id=record.item_id)
        if record.quote_from_base:
            log.info("criteria_evaluation_quote_from_base", item_id=record.item_id)
        if record.safeguard_submission_id is not None:
            scope = scopes.get(record.item_id)
            log.info(
                "criteria_evaluation_safeguard_kept",
                item_id=record.item_id,
                model_verdict=(
                    record.model_verdict.value if record.model_verdict else None
                ),
                earlier_submission_id=str(record.safeguard_submission_id),
                scope=None if scope is None else scope.value,
            )
    log.info(
        "criteria_evaluation_settled",
        rows=len(records),
        met=sum(1 for r in records if r.verdict is VerdictValue.MET),
        retried=sum(1 for r in records if r.retried),
        provider=first.provider,
        model=first.model,
    )
