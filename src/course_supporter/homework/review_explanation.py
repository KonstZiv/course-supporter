"""The explanation stage of a text task: the verdicts, told to the student (09b).

Purpose:
    The second half of the new path's review of a ``task`` or a
    ``short_task`` (``PRE-PLAN.md`` decision 13): the verdicts the evaluation
    stage settled, with the score and the pass the code counts from them, go
    to a model that writes the review's reason, the remarks on the criteria
    that are not met, and the Mentor's own word — and may not contradict any
    of them (decision 5). The answer is kept for the builder of the review
    (``homework/text_result.py``).

Interface:
    :func:`explain_verdicts` — what the stage executor
    (``homework/path_stages.py``) hands its context and its execution to. It
    returns the stage's outcome and writes the explanation in the body's
    session, so it is committed together with the checkpoint that marks the
    stage done (``impl-rules#12``; ``homework/path_runner.py``).
    :func:`explanation_input` — steps 1-3 and the language: what the model is
    shown, read without a write. The stage builds its request from it, and a
    read-only tool rebuilds the same input for a measurement
    (``homework/explanation_measure.py``).

Steps:
    1. The submission's verdict rows; the list they were judged against, by
       the address the rows carry — never the list in force now, which an
       author's edit may have replaced since
       (:func:`~course_supporter.homework.judged_list.read_judged_list`).
    2. The facts
       (:func:`~course_supporter.homework.verdict_explanation.explanation_facts`),
       the pass by the rule of the list's layer, read from the same address
       (:func:`~course_supporter.homework.judged_list.judged_layer`).
    3. The course links the search step kept (task 10, K5): for each
       criterion that is not met, up to three places under local
       identifiers (:func:`links_to_show`) — only those that reach
       ``MIN_COURSE_LINK_SCORE``: better "no fitting place" than a wrong
       link. No row kept — a path that did not search — shows none.
    4. One request; the answer is checked against the facts on every rung, and
       one that disagrees is retried with the reason (``PRE-FLIGHT.md`` 9.7).
       Its texts are looked at too, and asked for again once: code of the
       author's guide, letters of another script (M-66,
       :mod:`~course_supporter.homework.explanation_text`).
    5. An identifier the answer names that was not shown for that criterion
       is cut, and each cut leaves a row in the call register without a
       model call (``action = course_link_fabricated``; identifiers only). It
       is not a retry: a made-up link is not a fact the answer contradicts,
       and a retry would be paid for to win nothing the cut does not.
    6. The answer is kept as cut, in the language it was written in.

The limits of examples and the remark made before (task 13, explanation side):
    On a text type's two stages — ``review_explanation`` and
    ``review_explanation_with_replies``, never the project's — the request
    also shows how many criteria the examples may cover, counted from the
    number of criteria of the judged list
    (:func:`~course_supporter.homework.verdict_explanation.example_limits`),
    and, beside each criterion whose remark stayed open since the earlier
    attempt, the explanation's own remark on it then, in the same language
    (:func:`~course_supporter.homework.earlier_review.previous_remarks`). The
    earlier attempt is read by
    :func:`~course_supporter.homework.earlier_review.read_earlier_review` —
    the same attempt the evaluation stage counted the states against. The
    check of the answer is the same.

    On the stage with replies the remark is also shown beside every criterion
    under whose remark a reply stands that the review answers — whatever the
    criterion's state is now, a fixed one included (Z-5, the acceptance of
    2026-12-16: a student objected "the remark was wrong" and fixed all seven
    points in the next attempt, and the answer spoke of the new file, not of
    whether the remark had been right, because the remark was shown for the
    points still open alone). ``prompts/review_explanation/v7_with_replies.md``
    asks the model to judge the remark on the work it was given to first, and
    to say how things stand now only then.

The hint's rung (task 12b):
    On the same two stages alone, each criterion that is not met is shown
    the rung the evaluation stage wrote on its row (``hint_rung``, 1 to 3;
    :func:`~course_supporter.homework.criteria_verdicts.with_hint_rungs`) —
    beside ``previous_remark`` when its remark stayed open, alone when it is
    new or broken. The prompts ``v5.md`` and ``v5_with_replies.md`` say what
    each rung asks of the remark; the third allows one short example on
    another case outside the limit of examples. The project's stage shows
    none, and a row without a rung — written before it — shows none.

One cause, one remark (task 13b, step 2):
    On the same two stages alone, the request also shows which blocks of the
    work were removed, added or changed since the previous attempt, by their
    keys alone, at most twenty lines
    (:func:`~course_supporter.homework.earlier_review.read_work_changes`;
    empty without a previous attempt or its work), and the prompts ``v6.md``
    and ``v6_with_replies.md`` ask for one full remark on the criterion that
    names a shared cause best and a short reference to it on the others. The
    form of the answer and its check are the same: a remark on every
    criterion not met.

The author's guide (M-66):
    On every stage the request also shows the guide the author wrote for
    whoever reviews work in the task's section, when there is one
    (:func:`~course_supporter.homework.author_guide.load_author_guide`; the
    prompts ``v7.md``, ``v8_with_replies.md`` and the project's ``v2.md``). It
    is advice on how to write — the tone, what to praise, what has not been
    taught yet. The evaluation stage never reads it, so no verdict and no
    score can come from it. It is the guide as it stands when the stage runs,
    read by the function the price of the review reads it by.

The student's replies (task 12a, K4):
    On ``review_explanation_with_replies`` alone — the switch by the stage's
    name — the request also shows the threads under the remarks and asks an
    answer to every reply that awaits one
    (:func:`~course_supporter.homework.student_replies.plan_replies`): a reply
    on the topic is answered, the third round off the topic folds the
    conversation, a hostile reply is shown by its category and answered with
    a joke in a style the code chose — or, for a grade asked for without the
    work and for no category, by the rule without a joke (DD-SP-DS,
    :func:`~course_supporter.homework.student_replies.hostile_way`). The
    answer is checked as above and for one answer per reply; the answer to a
    hostile reply that fails its check is replaced by the phrasebook's, and a
    reply from the fourth round off the topic is answered by the phrasebook
    alone
    (:func:`~course_supporter.homework.verdict_explanation.settle_reply_answers`).
    The explanation is kept as on every stage; the answers go to
    :class:`~course_supporter.homework.reply_source.ReplySource`, in the same
    session.

Language (``PRE-FLIGHT.md`` 9.9):
    The student's — the path's own resolution: the language asked for on the
    submission, the student's preference, the task's language — and else the
    language of the course's root, which a task without one inherits.

Failure:
    A ladder that gives no answer that agrees with the facts raises
    ``LadderExhaustedError`` to the body, which holds or retries the stage;
    the evaluation stage is done by then and is not paid for twice. A
    submission without verdict rows, or rows the list does not match, is a
    defect of the path, not a verdict: ``ValueError``.

Replacing:
    The stage depends on the verdict repository, on the pure facts and check,
    and on the agent's one method
    (:class:`~course_supporter.agents.review_explainer.ReviewExplainerAgent`)
    — each replaceable without touching the others.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import structlog

from course_supporter.agents.review_explainer import (
    ExplanationInput,
    ReviewExplainerAgent,
    ShownLink,
)
from course_supporter.criteria_kinds import VerdictItemKind
from course_supporter.homework.author_guide import load_author_guide
from course_supporter.homework.course_link_position import link_position
from course_supporter.homework.course_links import FoundCourseLinks
from course_supporter.homework.earlier_review import (
    previous_remarks,
    read_earlier_review,
    read_work_changes,
)
from course_supporter.homework.judged_list import (
    judged_layer,
    lists_as_judged,
    read_judged_list,
)
from course_supporter.homework.path_stages import (
    REVIEW_EXPLANATION,
    REVIEW_EXPLANATION_WITH_REPLIES,
    StageOutcome,
)
from course_supporter.homework.reply_humor import get_humor_styles
from course_supporter.homework.reply_source import (
    course_name,
    default_reply_source,
    reply_phrases,
)
from course_supporter.homework.review_language import language_for_review
from course_supporter.homework.student_replies import RepliesPlan, plan_replies
from course_supporter.homework.task_context import load_task_context
from course_supporter.homework.verdict_explanation import (
    AnswerSource,
    ExplanationAnswer,
    ReplyPhrases,
    drop_unshown_links,
    example_limits,
    explanation_facts,
    settle_reply_answers,
)
from course_supporter.language import display_name
from course_supporter.models.stored_read import read_stored
from course_supporter.service_logging import CourseLinkTrace, record_course_link_trace
from course_supporter.storage.submission_verdict_repository import (
    SubmissionVerdictRepository,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from course_supporter.homework.criteria_verdicts import WorkFile
    from course_supporter.homework.earlier_review import EarlierWorkSource
    from course_supporter.homework.path_stages import StageContext
    from course_supporter.homework.reply_humor import HumorStyle
    from course_supporter.homework.reply_source import ReplySource
    from course_supporter.homework.student_replies import ThreadEntry
    from course_supporter.homework.verdict_explanation import SettledReplyAnswer
    from course_supporter.llm.stage_router import StageExecution
    from course_supporter.storage.orm import HomeworkSubmission

logger = structlog.get_logger(__name__)

_TEXT_TYPE_STAGES = frozenset({REVIEW_EXPLANATION, REVIEW_EXPLANATION_WITH_REPLIES})
"""The text types' stages: their request shows the limits of examples and the
remarks made before (task 13), and the hints' rungs (task 12b); the project's
stage shows none of them."""


async def explain_verdicts(
    context: StageContext,
    *,
    execution: StageExecution,
    reply_source: ReplySource | None = None,
) -> StageOutcome:
    """Explain the submission's verdicts to its student, and keep the answer.

    Args:
        context: The stage's context; ``submission_text`` is the work as the
            doors read it.
        execution: The stage's description as the router runs it.
        reply_source: Where the student's replies come from and their answers
            go, on the stage with replies alone; ``None`` — the production
            source
            (:func:`~course_supporter.homework.reply_source.default_reply_source`).

    Returns:
        ``ok`` with the explanation written.

    Raises:
        LadderExhaustedError: No answer agreed with the facts (see the module).
        ValueError: The submission has no verdict rows, or rows the list they
            name does not match.
    """
    if context.stage_name == REVIEW_EXPLANATION_WITH_REPLIES:
        return await _explain_with_replies(
            context,
            execution=execution,
            source=reply_source if reply_source is not None else default_reply_source(),
        )
    submission = context.submission
    log = logger.bind(submission_id=str(submission.id), stage=context.stage_name)

    shown, language = await explanation_input(
        context.session,
        submission,
        submission_text=context.submission_text,
        language=context.language,
        text_type=context.stage_name in _TEXT_TYPE_STAGES,
        current_work=context.work,
        earlier_work=context.earlier_work,
    )
    facts = shown.facts
    explained = await ReviewExplainerAgent(context.router).explain(
        shown, execution=execution
    )

    answer, fabricated = await _keep_explanation(
        context, shown, explained.answer, language
    )
    log.info(
        "review_explanation_written",
        language=language,
        passed=facts.passed,
        remarks=len(answer.remarks),
        linked=sum(1 for remark in answer.remarks if remark.links),
        fabricated_links=sum(len(ids) for ids in fabricated.values()),
        mentor_voice=answer.mentor_voice is not None,
        provider=explained.provider,
        model=explained.model,
    )
    return StageOutcome.ok()


async def _keep_explanation(
    context: StageContext,
    shown: ExplanationInput,
    explained: ExplanationAnswer,
    language: str,
) -> tuple[ExplanationAnswer, dict[str, tuple[str, ...]]]:
    """Steps 5-6: cut the links not shown, trace each cut, keep the answer.

    Returns the answer as kept and the identifiers cut, by criterion id.
    """
    submission = context.submission
    answer, fabricated = drop_unshown_links(
        explained,
        {cid: {link.id for link in links} for cid, links in shown.course_links.items()},
    )
    for criterion_id, ids in fabricated.items():
        await record_course_link_trace(
            context.session_factory,
            kind=CourseLinkTrace.FABRICATED,
            criterion_id=criterion_id,
            ids=ids,
        )
    await SubmissionVerdictRepository(context.session).store_explanation(
        tenant_id=submission.tenant_id,
        submission_id=submission.id,
        language=language,
        body=answer.model_dump(mode="json"),
    )
    return answer, fabricated


async def _explain_with_replies(
    context: StageContext, *, execution: StageExecution, source: ReplySource
) -> StageOutcome:
    """The stage with replies: the explanation, and an answer to every reply.

    The steps of the module, with the threads shown and the answers kept
    beside the explanation (see "The student's replies" in the module).
    """
    submission = context.submission
    log = logger.bind(submission_id=str(submission.id), stage=context.stage_name)

    read = await source.replies(
        context.session,
        submission,
        task_type=context.path_key.task_type,
        config=context.config,
    )
    shown, language = await explanation_input(
        context.session,
        submission,
        submission_text=context.submission_text,
        language=context.language,
        text_type=context.stage_name in _TEXT_TYPE_STAGES,
        current_work=context.work,
        earlier_work=context.earlier_work,
        replied=[entry.item_id for entry in read.entries if entry.pending],
    )
    for comment_id in read.unjudged:
        # The id alone: a reply the screen could not judge is shown to no
        # model, answered by no review now, and its text is in no log.
        log.info("review_explanation_reply_unjudged", comment_id=comment_id)
    plan, phrases = replies_plan(
        read.entries,
        language=language,
        course=await course_name(context.session, submission),
    )
    explained = await ReviewExplainerAgent(context.router).explain_with_replies(
        replace(shown, replies=plan.view), execution=execution
    )
    settled = settle_reply_answers(explained.answer, plan, phrases=phrases)

    answer, fabricated = await _keep_explanation(
        context, shown, explained.answer.without_replies(), language
    )
    await source.keep_answers(context.session, submission, settled)
    log.info(
        "review_explanation_written",
        language=language,
        passed=shown.facts.passed,
        remarks=len(answer.remarks),
        linked=sum(1 for remark in answer.remarks if remark.links),
        fabricated_links=sum(len(ids) for ids in fabricated.values()),
        mentor_voice=answer.mentor_voice is not None,
        provider=explained.provider,
        model=explained.model,
    )
    _log_answers(log, settled)
    return StageOutcome.ok()


def replies_plan(
    entries: Iterable[ThreadEntry],
    *,
    language: str,
    course: str,
    styles: Sequence[HumorStyle] | None = None,
    style_for: Callable[[str], HumorStyle] | None = None,
) -> tuple[RepliesPlan, ReplyPhrases]:
    """The plan of the replies, and the phrasebook's words for them.

    Public so the measurement builds exactly what the stage builds, from
    threads of its own (``scripts/measure_replies.py``).

    Args:
        entries: The threads under the remarks of the task.
        language: The explanation's language, ISO 639-3: the phrases' too.
        course: The course's name, which a folded conversation points to.
        styles: The joke's styles; ``None`` — the shipped file
            (:func:`~course_supporter.homework.reply_humor.get_humor_styles`).
        style_for: Another choice of a joke's style than by the reply's id —
            the measurement's sweep; ``None`` in production.
    """
    phrases = reply_phrases(language, course)
    plan = plan_replies(
        entries,
        styles=styles if styles is not None else get_humor_styles(),
        course=course,
        work_only=phrases.work_only,
        understood=phrases.understood.values(),
        style_for=style_for,
    )
    return plan, phrases


def _log_answers(log: Any, settled: Sequence[SettledReplyAnswer]) -> None:
    """One event per answer to a hostile reply replaced, then the summary.

    The event keeps its name from the joke, the first way; ``way`` tells a
    joke from the rule without a joke.
    """
    for answer in settled:
        if answer.source is AnswerSource.FALLBACK:
            log.info(
                "review_explanation_joke_replaced",
                comment_id=answer.comment_id,
                way=answer.way.value,
                faults=[fault.value for fault in answer.faults],
            )
    ways = Counter(answer.way.value for answer in settled)
    sources = Counter(answer.source.value for answer in settled)
    log.info(
        "review_explanation_replies_answered",
        replies=len(settled),
        ways=dict(ways),
        sources=dict(sources),
    )


async def explanation_input(
    session: AsyncSession,
    submission: HomeworkSubmission,
    *,
    submission_text: str,
    language: str | None,
    text_type: bool,
    current_work: Sequence[WorkFile] = (),
    earlier_work: EarlierWorkSource | None = None,
    replied: Iterable[str] = (),
) -> tuple[ExplanationInput, str]:
    """What the model is shown about the submission, and its language code.

    Steps 1-3 of the module and the language: the verdict rows, the list they
    were judged against, the facts, the course links the search step kept,
    the task's texts, the author's guide. It only reads — no write, no model
    call — so the same input can be rebuilt outside the stage, from the rows a
    submission left.

    Args:
        session: Where the rows are read.
        submission: The submission explained.
        submission_text: The work exactly as the doors read it.
        language: The path's resolution of the language, as an ISO 639-3
            code; ``None`` takes the course root's.
        text_type: The stage of a ``task`` or a ``short_task``: the input
            also carries the limits of examples and the remarks made before
            (task 13), and the hints' rungs (task 12b; see the module).
            ``False`` — the project's stage, whose request stays what it was.
        current_work: The work's files as the doors read them, for the
            changes of its structure since the previous attempt (task 13b);
            a text type's stage alone reads them.
        earlier_work: Where the previous attempt's work is read from
            (``context.earlier_work``); ``None`` — no changes are shown.
        replied: The items under whose remark a reply stands that this review
            answers (the stage with replies; Z-5): their earlier remark is
            shown whatever the criterion's state is now
            (:func:`~course_supporter.homework.earlier_review.previous_remarks`).
            ``()`` — no replies, the remark of the open criteria alone.

    Returns:
        The input of :class:`ReviewExplainerAgent`, and the language of the
        explanation as an ISO 639-3 code (the input names it by its name).

    Raises:
        ValueError: The submission has no verdict rows, rows the list they
            name does not match, or no language at all (see the module).
    """
    verdicts = SubmissionVerdictRepository(session)
    rows = await verdicts.list_for_submission(
        tenant_id=submission.tenant_id, submission_id=submission.id
    )
    if not rows:
        msg = (
            "the explanation stage needs the verdicts of the evaluation stage, "
            "and the submission has none"
        )
        raise ValueError(msg)
    criteria = await read_judged_list(session, submission, rows)
    facts = explanation_facts(criteria, rows, layer=judged_layer(rows))
    kept_links = await verdicts.get_candidates(
        tenant_id=submission.tenant_id, submission_id=submission.id
    )
    shown_links = links_to_show(
        facts.unmet,
        read_stored(FoundCourseLinks, kept_links.body, submission_id=submission.id)
        if kept_links is not None
        else FoundCourseLinks(criteria=()),
    )

    code = await _explanation_language(session, submission, language)
    title, description, text = await load_task_context(
        session, submission.authored_document_id
    )
    guide = await load_author_guide(
        session, submission.authored_document_id, tenant_id=submission.tenant_id
    )
    shown = ExplanationInput(
        task_title=title,
        task_description=description,
        task_text=text,
        facts=facts,
        submission_text=submission_text,
        language=display_name(code),
        course_links=shown_links,
        author_guide=guide.text,
    )
    if text_type:
        shown = replace(
            shown,
            example_limits=example_limits(len(criteria)),
            previous_remarks=previous_remarks(
                rows,
                await read_earlier_review(
                    session,
                    submission,
                    lists=await lists_as_judged(session, submission, rows),
                ),
                language=code,
                replied=replied,
            ),
            hint_rungs={
                row.item_id: row.hint_rung
                for row in rows
                if row.item_kind == VerdictItemKind.CRITERION
                and row.hint_rung is not None
            },
            work_changes=await read_work_changes(
                session, submission, current=current_work, source=earlier_work
            ),
        )
    return shown, code


def links_to_show(
    unmet: Sequence[str], found: FoundCourseLinks
) -> dict[str, tuple[ShownLink, ...]]:
    """The places of the course the explanation is shown, by criterion id.

    For each criterion of ``unmet``, the first places the search kept for
    it that reach ``MIN_COURSE_LINK_SCORE`` (``MAX_LINKS`` at most), best
    first, each under a local identifier: the criterion's id, ``.l`` and its
    rank from 1 (``c3.l1``;
    :meth:`~course_supporter.homework.course_links.FoundCourseLinks.shown`).
    The same inputs give the same identifiers, so a later reader of the kept
    answer resolves them against the same kept places. A criterion without
    places — or with only places below the threshold, which the row keeps for
    review but the model never sees — maps to an empty tuple; places kept for
    a criterion that is met are not shown. A place whose anchor does not fit
    its material is shown without a position (:func:`link_position`), and the
    stage goes on.
    """
    return {
        criterion_id: tuple(
            ShownLink(
                id=local_id,
                material=candidate.material_title,
                position=link_position(
                    candidate.anchor,
                    candidate.source_type,
                    segment_id=candidate.segment_id,
                ),
                excerpt=candidate.excerpt,
            )
            for local_id, candidate in found.shown(criterion_id)
        )
        for criterion_id in unmet
    }


async def _explanation_language(
    session: AsyncSession, submission: HomeworkSubmission, explicit: str | None
) -> str:
    """The language of the explanation as an ISO 639-3 code.

    The path's resolution first (``explicit``); without it, the course
    root's language, read only then — the one rule of
    :func:`~course_supporter.homework.review_language.language_for_review`,
    which the key of a copy and the price read too.

    Raises:
        ValueError: Neither gives a language — a root without one is refused
            by the database and by every write of it, so this is a defect.
    """
    code = await language_for_review(
        session, course_node_id=submission.course_node_id, doors_language=explicit
    )
    if code is None:
        msg = "neither the student nor the course root gives a language"
        raise ValueError(msg)
    return code
