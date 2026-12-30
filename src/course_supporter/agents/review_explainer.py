"""The explanation of a text task's verdicts, asked of a model (task 09b).

A pure LLM transform, like
:class:`~course_supporter.agents.criteria_evaluator.CriteriaEvaluatorAgent`:
no session, no repository, no knowledge of the path. What the facts are and
what an answer must agree with belong to
:mod:`course_supporter.homework.verdict_explanation`; the stage that reads the
verdicts and keeps the answer is :mod:`course_supporter.homework.review_explanation`.
This module renders the request — with the prompt its stage names:
``prompts/review_explanation/v7.md`` for a text type,
``prompts/review_explanation_project/v2.md`` for a project (chain K4); the
same variables fill both — holds the answer's form and returns what the model
said.

Since task 10 (K5) the request also shows, for each criterion that is not
met, up to three places of the course the code found for it
(:class:`ShownLink`), each under a local identifier (``c3.l1``); the answer
names the ones it points to. The identifiers the answer was not shown for a
criterion are cut by the stage, not by the check here
(:func:`~course_supporter.homework.verdict_explanation.drop_unshown_links`).

The stage with the student's replies (task 12a, K4) renders
``prompts/review_explanation/v8_with_replies.md``: the same variables and one
more, ``replies`` — the threads under the remarks and the replies to answer
now (:class:`~course_supporter.homework.student_replies.RepliesView`) — and
asks through :meth:`ReviewExplainerAgent.explain_with_replies`, whose answer
has its own form with the answers to the replies. Every other stage renders
and asks exactly what it did.

Since task 13 (explanation side, 2026-11-23) a text type's request — both
of its stages, prompts ``v4.md`` and ``v4_with_replies.md`` then, ``v5.md``
and ``v5_with_replies.md`` since task 12b — also shows the
limits of examples the code counted from the number of criteria
(:class:`~course_supporter.homework.verdict_explanation.ExampleLimits`):
``result.example_limit`` on every request, and ``result.reply_example_limit``
on the stage with replies; and, beside a criterion whose remark stayed open
since the earlier attempt — and, on the stage with replies, beside every
criterion a reply of the student stands under, whatever its state now (Z-5)
— ``previous_remark``: the explanation's own remark on it then
(:func:`~course_supporter.homework.earlier_review.previous_remarks`).
Since task 12b (2026-12-03) a criterion of a text type that is not met also
carries ``hint_rung`` — how concrete its remark is, 1 to 3, as the evaluation
stage wrote it on the criterion's row
(:func:`~course_supporter.homework.criteria_verdicts.with_hint_rungs`); the
prompts ``v5.md`` and ``v5_with_replies.md`` read it. An input without them —
the project's — renders exactly what it did.
Since task 13b (2026-12-07) a text type's request also carries
``work_changes`` — the blocks of the work removed, added and changed since
the previous attempt, by their keys
(:func:`~course_supporter.homework.earlier_review.read_work_changes`) — and
its prompts are ``v6.md`` and ``v6_with_replies.md``: v5's with one rule,
"One cause, one remark", and the slot that shows them. Since Z-5 the stage
with replies reads ``v7_with_replies.md``: v6_with_replies with the block that
asks to judge an objection first on the remark's merit then, on the work it
was given to, and only then on how things stand now. The list of changes is
cut at a few lines (``work_blocks.change_lines``), and the place of a remark
can be among those not shown: a list that is cut carries
``work_changes_incomplete`` beside it, and v7 says so in a line of its own
after the slot (:func:`~course_supporter.homework.work_blocks.is_cut`).
Since M-66 (2026-12-28) every request also shows ``author_guide`` — the guide
the author of the course wrote for whoever reviews work in the task's section
(:func:`~course_supporter.homework.author_guide.load_author_guide`) — when the
section has one, and the prompts are ``v7.md``, ``v8_with_replies.md`` and the
project's ``v2.md``: the ones before them with one marked rule and one slot.
The guide changes how a remark is worded, never a verdict; a request without
one is the earlier prompt's byte for byte.

The answer is held twice, as the evaluation's is. On the wire, by the strict
schema of :class:`~course_supporter.homework.verdict_explanation.ExplanationAnswer`
without its descriptions (:func:`~course_supporter.agents.wire_schema.wire_schema`).
In code, by :func:`~course_supporter.homework.verdict_explanation.read_explanation`,
because a schema holds the form and never the content: an answer that
repeats the pass wrongly or leaves an unmet criterion without its remark is a
structural retry — the router asks the same rung again with the reason, then
the next one (``PRE-FLIGHT.md`` 9.7, on a failed check).

The texts are looked at beside the facts since M-66
(:mod:`course_supporter.homework.explanation_text`): the first answer of a run
that hands over code of the author's guide, or holds letters of another script,
is asked for again on the same rung. Only once, and a review never fails for it:
a later answer is kept as it is, and when none comes the first one is — both
with a WARNING ``review_text_kept_with_faults``.

Replacing:
    The stage depends on :meth:`ReviewExplainerAgent.explain` and on
    :class:`ExplanationInput` and :class:`Explained` alone; another way of
    writing the explanation is another class with the same method.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any, Final

import structlog

from course_supporter.agents.wire_schema import wire_schema
from course_supporter.criteria_kinds import VerdictValue
from course_supporter.homework.explanation_text import (
    ShownTexts,
    TextFault,
    fault_counts,
    fault_feedback,
    faults_of,
)
from course_supporter.homework.student_replies import HOSTILE_WAYS
from course_supporter.homework.verdict_explanation import (
    CriterionFacts,
    ExplanationAnswer,
    ExplanationFacts,
    ExplanationWithReplies,
    JudgedItem,
    read_explanation,
    read_explanation_with_replies,
)
from course_supporter.homework.work_blocks import is_cut
from course_supporter.llm.error_categories import StructuralRetryError
from course_supporter.llm.prompt_json import prompt_json
from course_supporter.remark_kinds import CommentTopic

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from course_supporter.homework.student_replies import (
        RepliesView,
        ShownAsk,
        ShownEntry,
    )
    from course_supporter.homework.verdict_explanation import (
        ExampleLimits,
        PreviousRemark,
    )
    from course_supporter.llm.stage_router import StageExecution, StageRouter
    from course_supporter.models.review_structure import Position

logger = structlog.get_logger(__name__)


RESPONSE_SCHEMA: Final = wire_schema(ExplanationAnswer)
"""The schema of the answer, as the router puts it on the wire (task 09a)."""

RESPONSE_SCHEMA_WITH_REPLIES: Final = wire_schema(ExplanationWithReplies)
"""The schema of the answer of the stage with replies (task 12a, K4)."""


@dataclass(frozen=True, slots=True)
class ShownLink:
    """One place of the course, as the explanation is shown it (task 10, K5).

    Attributes:
        id: The local identifier the answer names it by: the criterion's id,
            ``.l`` and its rank — ``c3.l1`` is the best place for ``c3``. Not
            a database id: it means something for one request only.
        material: The material's title, as the course author wrote it.
        position: Where in the material the place starts; ``None`` when the
            anchor names none.
        excerpt: The place's first characters; ``None`` when it has no text.
    """

    id: str
    material: str
    position: Position | None
    excerpt: str | None


@dataclass(frozen=True, slots=True)
class ExplanationInput:
    """What the model is shown about one submission.

    Attributes:
        task_title: The task, as the author published it.
        task_description: Its description.
        task_text: Its text.
        facts: The verdicts, the score and the pass, as the code settled them.
        submission_text: The work exactly as the doors read it — files framed
            by name, and the block of what was not opened. Shown so that a
            remark can say how the work does it now (``PRE-FLIGHT.md`` 9.7,
            the input); the facts are what the remark may not contradict.
        language: The language of the explanation by name (``"Ukrainian"``):
            the student's, else the course's (``PRE-FLIGHT.md`` 9.9).
        course_links: The places of the course shown for each criterion that
            is not met, by criterion id; a criterion missing here, or mapped
            to an empty tuple, is shown none.
        replies: The threads and the replies to answer, on the stage with
            replies (task 12a, K4); ``None`` on every other stage, whose
            request has no slot for them and stays what it was.
        example_limits: How many criteria the examples may cover, on a text
            type's stage (task 13); ``None`` on the project's, whose request
            has no field for them and stays what it was.
        previous_remarks: The explanation's own remark at the earlier
            attempt, by criterion id, for each criterion whose remark stayed
            open (task 13) and, on the stage with replies, each one a reply
            of the student stands under, whatever its state now (Z-5);
            empty when there is none to show.
        hint_rungs: How concrete the remark on each criterion is, 1 to 3, by
            criterion id — the rungs the evaluation stage wrote on the rows
            (task 12b); empty on the project's stage, and for a row written
            before the rung.
        work_changes: The blocks of the work removed, added and changed since
            the previous attempt, one line each (task 13b,
            ``earlier_review.read_work_changes``), on a text type's stage —
            empty when there is none to show; ``None`` on the project's,
            whose request has no slot for them and stays what it was. A
            list the last line of which counts blocks not shown is cut
            (:func:`~course_supporter.homework.work_blocks.is_cut`).
        author_guide: The guide the author wrote for whoever reviews work in
            the task's section (M-66), on every stage; ``""`` when the section
            has none, and the request is then what it was.
    """

    task_title: str
    task_description: str
    task_text: str
    facts: ExplanationFacts
    submission_text: str
    language: str
    course_links: Mapping[str, tuple[ShownLink, ...]]
    replies: RepliesView | None = None
    example_limits: ExampleLimits | None = None
    previous_remarks: Mapping[str, PreviousRemark] = field(default_factory=dict)
    hint_rungs: Mapping[str, int] = field(default_factory=dict)
    work_changes: tuple[str, ...] | None = None
    author_guide: str = ""


@dataclass(frozen=True, slots=True)
class Explained:
    """What the model said, and which rung of the ladder said it."""

    answer: ExplanationAnswer
    provider: str
    model: str


@dataclass(frozen=True, slots=True)
class ExplainedWithReplies:
    """What the model said on the stage with replies, and which rung said it."""

    answer: ExplanationWithReplies
    provider: str
    model: str


class ReviewExplainerAgent:
    """Asks a model to explain the verdicts on a submission to its student."""

    def __init__(self, stage_router: StageRouter) -> None:
        self._stage_router = stage_router

    async def explain(
        self, shown: ExplanationInput, *, execution: StageExecution
    ) -> Explained:
        """The explanation, agreeing with the facts, its texts asked for twice at most.

        Raises:
            LadderExhaustedError: No rung gave an answer that agrees with the
                facts (propagated; the path decides what that means).
        """
        check = _Check(
            ExplanationAnswer, partial(read_explanation, facts=shown.facts), shown
        )
        return Explained(
            *await self._ask(shown, check, RESPONSE_SCHEMA, execution=execution)
        )

    async def explain_with_replies(
        self, shown: ExplanationInput, *, execution: StageExecution
    ) -> ExplainedWithReplies:
        """The explanation, agreeing with the facts, and an answer per reply.

        ``shown.replies`` names the replies to answer; each is answered
        exactly once, or the router asks again (task 12a, K4).

        Raises:
            ValueError: ``shown`` carries no replies — the stage without them
                asks :meth:`explain`.
            LadderExhaustedError: As :meth:`explain`.
        """
        if shown.replies is None:
            msg = "the stage with replies needs the replies it answers"
            raise ValueError(msg)
        to_answer = tuple(ask.id for ask in shown.replies.to_answer)
        check = _Check(
            ExplanationWithReplies,
            partial(
                read_explanation_with_replies, facts=shown.facts, to_answer=to_answer
            ),
            shown,
        )
        return ExplainedWithReplies(
            *await self._ask(
                shown, check, RESPONSE_SCHEMA_WITH_REPLIES, execution=execution
            )
        )

    async def _ask[Answer: ExplanationAnswer](
        self,
        shown: ExplanationInput,
        check: _Check[Answer],
        schema: dict[str, Any],
        *,
        execution: StageExecution,
    ) -> tuple[Answer, str, str]:
        """The answer that stands, and the provider and the model that gave it.

        An answer refused for its texts alone is not lost: when nothing after it
        came to an answer, whatever the reason, it is the one that stands.
        """
        ended_by: str | None = None
        try:
            result = await execution.run(
                self._stage_router,
                response_validator=check,
                expects_json=True,
                response_schema=schema,
                **render_context(shown),
            )
            answered_by = (result.provider_used, result.model_used)
        except Exception as exc:
            if check.asked is None or not check.fit:
                raise
            answered_by = check.asked.answered_by
            ended_by = type(exc).__name__
        answer, faults = check.fit[-1]
        if faults:
            logger.warning(
                "review_text_kept_with_faults",
                text_faults=fault_counts(faults),
                ended_by=ended_by,
            )
        return answer, *answered_by


class _Check[Answer: ExplanationAnswer]:
    """The router's validator for one run of the stage.

    The facts are held on every answer. The texts
    (:mod:`course_supporter.homework.explanation_text`) are held once: the first
    answer with a fault in them is refused, every later one that agrees with the
    facts is accepted whatever its texts.

    Attributes:
        fit: The answers that agree with the facts, with the faults of their
            texts: the one refused for them, when there was one, then the one
            accepted, at which the router stops.
        asked: The refusal for the texts; ``None`` until there is one.
    """

    def __init__(
        self, form: type[Answer], read: Callable[[str], Answer], shown: ExplanationInput
    ) -> None:
        self._form = form
        self._read = read
        self._texts = shown_texts(shown)
        self.fit: list[tuple[Answer, tuple[TextFault, ...]]] = []
        self.asked: StructuralRetryError | None = None

    def __call__(self, content: str) -> None:
        faults = faults_of(content, self._form, self._texts)
        ask_again = bool(faults) and self.asked is None
        try:
            self.fit.append((self._read(content), faults))
        except StructuralRetryError as refusal:
            if ask_again:
                raise self._refusal(faults, feedback=refusal.feedback) from refusal
            logger.warning(
                "review_explanation_answer_refused", feedback=refusal.feedback
            )
            raise
        if ask_again:
            raise self._refusal(faults)

    def _refusal(
        self, faults: tuple[TextFault, ...], **facts: str
    ) -> StructuralRetryError:
        """Ask again for the texts, and for the facts when they are wrong too.

        ``facts`` is the ``feedback`` of their check then, else empty. The
        fragments go to the model alone: the log and the register get the
        kinds of the faults and their numbers.
        """
        counts = fault_counts(faults)
        logger.warning("review_explanation_answer_refused", text_faults=counts, **facts)
        self.asked = StructuralRetryError(
            " ".join([*facts.values(), fault_feedback(faults, self._texts.language)]),
            recorded=" ".join([*facts.values(), f"text faults: {counts}"]),
        )
        return self.asked


def shown_texts(shown: ExplanationInput) -> ShownTexts:
    """What of ``shown`` the texts of its answer are compared with (M-66)."""
    criteria = [facts.criterion for facts in shown.facts.criteria]
    links = [link for places in shown.course_links.values() for link in places]
    return ShownTexts(
        guide=shown.author_guide,
        open_texts=(
            shown.task_title,
            shown.task_description,
            shown.task_text,
            shown.submission_text,
            *(text for c in criteria for text in (c.text, c.evidence)),
            *(point.text for c in criteria for point in c.mandatory_points),
            *(text for link in links for text in (link.material, link.excerpt or "")),
        ),
        everything=prompt_json(render_context(shown)),
        language=shown.language,
    )


def render_context(shown: ExplanationInput) -> dict[str, Any]:
    """The prompt's variables for one request.

    Public so the prompt's locks render exactly what a request renders.
    ``replies`` is a variable only of the stage with replies (task 12a, K4):
    every other request's variables are what they were. The limits of
    examples and the remarks made before (task 13) are fields of ``result``
    and of a criterion, present only when the input carries them; so is the
    hint's rung of a criterion (task 12b). ``work_changes`` is a variable of
    a text type's request alone (task 13b): the project's are what they were.
    ``work_changes_incomplete`` goes with it only when the list is cut (Z-5):
    a request with a whole list has the variables it had. ``author_guide``
    (M-66) is a variable only when there is a guide.
    """
    context: dict[str, Any] = {
        "task_title": shown.task_title,
        "task_description": shown.task_description,
        "task_text": shown.task_text,
        "result": _result_for_prompt(shown),
        "criteria": [
            _criterion_for_prompt(
                c,
                shown.previous_remarks.get(c.criterion.id),
                shown.hint_rungs.get(c.criterion.id),
            )
            for c in shown.facts.told
        ],
        "submission_text": shown.submission_text,
        "language": shown.language,
        "course_links": [
            {
                "criterion": criterion_id,
                "links": [
                    _link_for_prompt(link)
                    for link in shown.course_links.get(criterion_id, ())
                ],
            }
            for criterion_id in shown.facts.unmet
        ],
    }
    if shown.replies is not None:
        context["replies"] = _replies_for_prompt(shown.replies)
    if shown.work_changes is not None:
        context["work_changes"] = list(shown.work_changes)
        if is_cut(shown.work_changes):
            context["work_changes_incomplete"] = True
    if shown.author_guide:
        context["author_guide"] = shown.author_guide
    return context


def _result_for_prompt(shown: ExplanationInput) -> dict[str, Any]:
    """The pass and the score; on a text type's stage, the limits of examples.

    ``reply_example_limit`` goes only with the replies it limits: the stage
    without them has no answer to a reply.
    """
    result: dict[str, Any] = {"passed": shown.facts.passed, "score": shown.facts.score}
    limits = shown.example_limits
    if limits is not None:
        result["example_limit"] = limits.review
        if shown.replies is not None:
            result["reply_example_limit"] = limits.reply
    return result


def _replies_for_prompt(view: RepliesView) -> dict[str, Any]:
    """The threads and the replies to answer, as the model reads them.

    A field without a value is left out, so an entry carries only what
    applies to it. A hostile reply has no text here: the view never holds
    one (:func:`~course_supporter.homework.student_replies.plan_replies`).
    """
    return {
        "threads": [
            {
                "item": thread.item,
                "entries": [_entry_for_prompt(entry) for entry in thread.entries],
            }
            for thread in view.threads
        ],
        "to_answer": [_ask_for_prompt(ask) for ask in view.to_answer],
    }


def _entry_for_prompt(entry: ShownEntry) -> dict[str, Any]:
    """One entry of a thread: a hostile reply by ``hostile`` alone, never text.

    ``hostile`` is the category the safety check named, ``null`` when it
    named none — present on every hostile entry, so the prompt can tell
    "no category" from "not hostile".
    """
    shown: dict[str, Any] = {
        "id": entry.id,
        "author": entry.author.value,
        "kind": entry.kind.value,
        "in_reply_to": entry.in_reply_to,
    }
    if entry.topic is not None:
        shown["topic"] = entry.topic.value
    if entry.text is not None:
        shown["text"] = entry.text
    if entry.topic is CommentTopic.HOSTILE:
        shown["hostile"] = entry.hostile
    return shown


def _ask_for_prompt(ask: ShownAsk) -> dict[str, Any]:
    shown: dict[str, Any] = {"id": ask.id, "how": ask.how.value, "item": ask.item}
    if ask.off_topic_round is not None:
        shown["off_topic_round"] = ask.off_topic_round
    if ask.course is not None:
        shown["course"] = ask.course
    if ask.how in HOSTILE_WAYS:
        shown["hostile"] = ask.hostile
    if ask.style is not None:
        shown["style"] = {
            "id": ask.style.id,
            "description": ask.style.description,
            "example": ask.style.example,
        }
    if ask.work_only is not None:
        shown["work_only"] = ask.work_only
    return shown


def _link_for_prompt(link: ShownLink) -> dict[str, Any]:
    """One place of the course, as the model reads it: the four fields alone."""
    return {
        "id": link.id,
        "material": link.material,
        "position": (
            None
            if link.position is None
            else {"kind": link.position.kind, "value": link.position.value}
        ),
        "excerpt": link.excerpt,
    }


def _criterion_for_prompt(
    facts: CriterionFacts, previous: PreviousRemark | None, rung: int | None
) -> dict[str, Any]:
    """One criterion with its verdict, as the model reads it.

    A criterion judged on its own carries its verdict's fields; one checked
    by mandatory points carries its points, each with its own. A criterion
    whose remark stayed open — or, on the stage with replies, a criterion a
    reply stands under, a met one included (Z-5) — also carries
    ``previous_remark``, on the criterion, never on a point, and only then
    (task 13). A criterion not
    met carries ``hint_rung`` when the input has one for it (task 12b) — on
    the criterion, never on a point; a met one has none to carry.
    """
    criterion = facts.criterion
    shown: dict[str, Any] = {
        "id": criterion.id,
        "weight": criterion.weight.value,
        "text": criterion.text,
        "evidence": criterion.evidence,
        "verdict": facts.verdict.value,
    }
    if facts.judged is not None:
        shown |= _verdict_for_prompt(facts.judged)
    else:
        texts = {point.id: point.text for point in criterion.mandatory_points}
        shown["points"] = [
            {"id": item.id, "text": texts[item.id], **_verdict_for_prompt(item)}
            for item in facts.points
        ]
    if previous is not None:
        shown["previous_remark"] = {
            "what": previous.what,
            "why": previous.why,
            "todo": previous.todo,
        }
    if rung is not None and facts.verdict is VerdictValue.NOT_MET:
        shown["hint_rung"] = rung
    return shown


def _verdict_for_prompt(item: JudgedItem) -> dict[str, Any]:
    """The fields of one verdict that stand — never the ones that do not.

    A "met" shows the line it stands on and where it is; a "not met" shows
    the sentence on what is missing and whether a quote was not found. The
    quote that was not found is never shown (see
    :class:`~course_supporter.homework.verdict_explanation.JudgedItem`).

    A "not met" that fell for a quote of the author's code also says so,
    ``quote_from_base: true`` (project chain K4) — and only then. Only a
    project has a base, so the field never appears in a text type's request,
    which stays byte for byte what its calibrated prompt was measured on;
    the project's prompt names the field and reads its absence as false.
    This is the one place the two requests differ, and it is a fact of the
    verdict, not a branch on the stage.
    """
    if item.verdict is VerdictValue.MET:
        place = item.place
        return {
            "verdict": item.verdict.value,
            "quote": item.quote,
            "place": (
                None
                if place is None
                else {
                    "file": place.file,
                    "lines": list(place.lines) if place.lines else None,
                }
            ),
            "kept_from_earlier": item.kept_from_earlier,
        }
    shown: dict[str, Any] = {
        "verdict": item.verdict.value,
        "missing": item.missing,
        "quote_not_found": item.quote_not_found,
    }
    if item.quote_from_base:
        shown["quote_from_base"] = True
    return shown
