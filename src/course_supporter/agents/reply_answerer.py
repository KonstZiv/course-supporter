"""The answer to one reply of the student, asked of a model at once (M-74).

Purpose:
    A student's reply to a remark is answered by the review of their next
    submission (task 12a, K4). This is the other way: the same reply, answered
    now, on the same work, without a new check. A pure LLM transform, like
    :class:`~course_supporter.agents.review_explainer.ReviewExplainerAgent`: no
    session, no repository, no money. Who gathers the input and keeps the answer
    is :mod:`course_supporter.homework.reply_answering`.

What the model is shown:
    The assignment, the author's guide, the work, the criterion the reply is
    about with its verdict and hint rung, the remark the student read, the
    conversation under it, and the other criteria by name and state alone. For
    a question about the work as a whole — the review's own words instead of a
    criterion and a remark. What the model may do with them is the prompt's
    (``prompts/reply_answer/v1.md``): the limits are those of the answers a
    review gives (``prompts/review_explanation/v8_with_replies.md``).

    What stays the same for one review — the assignment, the guide, the work —
    goes first, so a second question about it finds the provider's prefix cache.

The answer:
    ``answer`` — the text the student reads, at most :data:`MAX_ANSWER_CHARS`
    characters — and ``remark_was_wrong``: the student objects, and the work
    bears them out. It is a claim of the model, never a verdict: what follows
    from it is a new check of the work, decided by the caller. Without a remark
    there is nothing to be wrong, and the code reads it as ``False``.

The checks:
    An answer that is not of the form, is blank or is too long is asked for
    again by the router, on the same rung, then on the next. Its text is looked
    at as a review's is (:mod:`course_supporter.homework.explanation_text`):
    code only the guide holds, or letters of another script, is asked for again
    ONCE; a later answer is kept as it is, with a WARNING.

Replacing:
    The caller depends on :meth:`ReplyAnswererAgent.answer`,
    :class:`ReplyAnswerInput` and :class:`Answered` alone.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

import structlog
from pydantic import BaseModel, ConfigDict, ValidationError

from course_supporter.agents.review_explainer import (
    criterion_for_prompt,
    replies_for_prompt,
)
from course_supporter.agents.wire_schema import wire_schema
from course_supporter.homework.explanation_text import (
    ShownTexts,
    TextFault,
    fault_counts,
    fault_feedback,
    faults_in,
)
from course_supporter.llm.error_categories import StructuralRetryError
from course_supporter.llm.prompt_json import prompt_json

if TYPE_CHECKING:
    from course_supporter.homework.student_replies import RepliesView
    from course_supporter.homework.verdict_explanation import (
        CriterionFacts,
        PreviousRemark,
    )
    from course_supporter.llm.stage_router import StageExecution, StageRouter

logger = structlog.get_logger(__name__)

MAX_ANSWER_CHARS: Final = 1_200
"""The longest answer kept: a reply is answered, not reviewed."""


class OneReplyAnswer(BaseModel):
    """The model's answer to one reply, as it goes on the wire."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    answer: str
    remark_was_wrong: bool


class _WithoutRemark(OneReplyAnswer):
    """The same answer where no remark can be wrong: the field may be missing."""

    remark_was_wrong: bool = False


RESPONSE_SCHEMA: Final = wire_schema(OneReplyAnswer)
"""The schema of the answer, as the router puts it on the wire."""


@dataclass(frozen=True, slots=True)
class ReviewWords:
    """What the review says of the work as a whole: its reason and own voice."""

    why: str
    mentor_voice: str | None


@dataclass(frozen=True, slots=True)
class ReplyAnswerInput:
    """What the model is shown about one reply.

    Attributes:
        task_title: The task, as the author published it.
        task_description: Its description.
        task_text: Its text.
        author_guide: The guide of the task's section; ``""`` without one.
        submission_text: The work as the review's stages read it.
        criteria: Every criterion the review tells of, with its verdict.
        about: The id of the criterion the reply is under; ``None`` for a
            question about the work as a whole.
        remark: The remark on it, as the student read it; ``None`` without one.
        review: The review's own words, for a question about the whole work.
        hint_rung: How concrete the remark on the criterion is, 1 to 3;
            ``None`` where there is none.
        example_limit: How many criteria the examples of the answer may cover
            (:class:`~course_supporter.homework.verdict_explanation.ExampleLimits`,
            ``reply``).
        conversation: The thread and the ONE reply to answer, as
            :func:`~course_supporter.homework.student_replies.plan_replies`
            shows them: a hostile reply by its category, never by its text.
        language: The language of the answer by name (``"Ukrainian"``).
    """

    task_title: str
    task_description: str
    task_text: str
    author_guide: str
    submission_text: str
    criteria: tuple[CriterionFacts, ...]
    about: str | None
    remark: PreviousRemark | None
    review: ReviewWords | None
    hint_rung: int | None
    example_limit: int
    conversation: RepliesView
    language: str

    def __post_init__(self) -> None:
        if len(self.conversation.to_answer) != 1:
            msg = f"one reply is answered, not {len(self.conversation.to_answer)}"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class Answered:
    """What the model said, and which rung of the ladder said it."""

    answer: str
    remark_was_wrong: bool
    provider: str
    model: str


class ReplyAnswererAgent:
    """Asks a model to answer one reply of the student."""

    def __init__(self, stage_router: StageRouter) -> None:
        self._stage_router = stage_router

    async def answer(
        self, shown: ReplyAnswerInput, *, execution: StageExecution
    ) -> Answered:
        """The answer, its text asked for twice at most (the module).

        Raises:
            LadderExhaustedError: No rung gave an answer of the form
                (propagated; the caller decides what that means).
        """
        check = AnswerCheck(shown)
        ended_by: str | None = None
        try:
            result = await execution.run(
                self._stage_router,
                response_validator=check,
                expects_json=True,
                response_schema=RESPONSE_SCHEMA,
                **render_context(shown),
            )
            provider, model = result.provider_used, result.model_used
        except Exception as exc:
            # An answer refused for its text alone is not lost: when nothing
            # after it came to an answer, it is the one that stands.
            if check.asked is None or not check.fit:
                raise
            provider, model = check.asked.answered_by
            ended_by = type(exc).__name__
        answer, faults = check.fit[-1]
        if faults:
            logger.warning(
                "reply_answer_kept_with_faults",
                text_faults=fault_counts(faults),
                ended_by=ended_by,
            )
        return Answered(
            answer=answer.answer.strip(),
            remark_was_wrong=answer.remark_was_wrong and shown.remark is not None,
            provider=provider,
            model=model,
        )


class AnswerCheck:
    """The router's validator for one run: the form always, the text once.

    Attributes:
        fit: The answers of the form, each with the faults of its text; the
            last one stands.
        asked: The refusal for the text; ``None`` until there is one.
    """

    def __init__(self, shown: ReplyAnswerInput) -> None:
        self._texts = shown_texts(shown)
        self._has_remark = shown.remark is not None
        self.fit: list[tuple[OneReplyAnswer, tuple[TextFault, ...]]] = []
        self.asked: StructuralRetryError | None = None

    def __call__(self, content: str) -> None:
        answer = read_answer(content, has_remark=self._has_remark)
        faults = faults_in([("answer", answer.answer)], self._texts)
        self.fit.append((answer, faults))
        if not faults or self.asked is not None:
            return
        counts = fault_counts(faults)
        logger.warning("reply_answer_refused", text_faults=counts)
        self.asked = StructuralRetryError(
            fault_feedback(faults, self._texts.language),
            recorded=f"text faults: {counts}",
        )
        raise self.asked


def read_answer(content: str, *, has_remark: bool) -> OneReplyAnswer:
    """The answer of the model's response.

    ``has_remark`` — the reply is under a remark. Then an answer that leaves
    ``remark_was_wrong`` out is refused: whether the remark was wrong must not
    be lost. Without a remark there is nothing to be wrong, and a missing field
    reads as ``false``: the cheap model leaves it out of every seventh answer
    (the measurement of 2026-12-31).

    Raises:
        StructuralRetryError: It is not of the form, is blank, or is longer
            than :data:`MAX_ANSWER_CHARS`; the reason names no word of it.
    """
    form = OneReplyAnswer if has_remark else _WithoutRemark
    try:
        answer = form.model_validate_json(content)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(map(str, e['loc'])) or 'the object'}: {e['msg']}"
            for e in exc.errors(include_input=False, include_url=False)
        )
        raise StructuralRetryError(f"not the required JSON: {problems}") from exc
    length = len(answer.answer.strip())
    if not length:
        raise StructuralRetryError("answer is empty")
    if length > MAX_ANSWER_CHARS:
        raise StructuralRetryError(
            f"answer has {length} characters, at most {MAX_ANSWER_CHARS} are "
            f"allowed: say the same more briefly"
        )
    return answer


def shown_texts(shown: ReplyAnswerInput) -> ShownTexts:
    """What of ``shown`` the text of its answer is compared with."""
    criteria = [facts.criterion for facts in shown.criteria]
    remark = shown.remark
    return ShownTexts(
        guide=shown.author_guide,
        open_texts=(
            shown.task_title,
            shown.task_description,
            shown.task_text,
            shown.submission_text,
            *(text for c in criteria for text in (c.text, c.evidence)),
            *(point.text for c in criteria for point in c.mandatory_points),
            # What the student has already read or written is no secret.
            *((remark.what, remark.why, remark.todo) if remark is not None else ()),
            *(
                entry.text or ""
                for thread in shown.conversation.threads
                for entry in thread.entries
            ),
        ),
        everything=prompt_json(render_context(shown)),
        language=shown.language,
    )


def render_context(shown: ReplyAnswerInput) -> dict[str, Any]:
    """The prompt's variables for one request.

    Every variable is always there — ``None`` where it does not apply — because
    the prompt is rendered strictly and chooses its sections by them.
    """
    conversation = replies_for_prompt(shown.conversation)
    about = next(
        (facts for facts in shown.criteria if facts.criterion.id == shown.about), None
    )
    remark, review = shown.remark, shown.review
    return {
        "task_title": shown.task_title,
        "task_description": shown.task_description,
        "task_text": shown.task_text,
        "author_guide": shown.author_guide,
        "submission_text": shown.submission_text,
        "criterion": (
            criterion_for_prompt(about, None, None) if about is not None else None
        ),
        "other_criteria": [
            {"text": facts.criterion.text, "verdict": facts.verdict.value}
            for facts in shown.criteria
            if facts is not about
        ],
        "remark": (
            {"what": remark.what, "why": remark.why, "todo": remark.todo}
            if remark is not None
            else None
        ),
        "review": (
            {"why": review.why, "mentor_voice": review.mentor_voice}
            if review is not None
            else None
        ),
        "hint_rung": shown.hint_rung if remark is not None else None,
        "example_limit": shown.example_limit,
        "conversation": conversation,
        "message": conversation["to_answer"][0],
        "language": shown.language,
    }
