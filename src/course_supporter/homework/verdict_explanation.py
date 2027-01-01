"""The explanation of a text task's verdicts: its facts and its answer (task 09b).

Purpose:
    After the evaluation stage has settled the verdicts, a second model call
    explains them to the student (``PRE-PLAN.md`` decision 13). The facts are
    the code's — the verdicts, the score, the pass — and the model may not
    contradict them (``01-IDEAL-MENTOR.md`` §1, "людяність детермінованого").
    This module holds both sides of that rule as pure functions, with no
    session and no model call: what the explanation is told, the form of what
    it answers, and the check that the answer agrees with the facts.

Interface:
    :class:`StoredVerdict` — what is read of a stored verdict row.
    :class:`JudgedItem`, :class:`CriterionFacts`, :class:`ExplanationFacts` —
    the facts, criterion by criterion, in the list's order;
    :func:`explanation_facts` builds them from the list and its rows.
    :class:`ExampleLimits`, :func:`example_limits`, :class:`PreviousRemark`
    — what a text type's request also shows (task 13, explanation side): how
    many criteria its examples may cover, and the remark made before on a
    criterion still open — or, on the stage with replies, one a reply stands
    under, whatever its state now (Z-5)
    (:func:`~course_supporter.homework.earlier_review.previous_remarks`).
    :class:`CriterionRemark`,:class:`ExplanationAnswer` — the model's answer.
    :func:`read_explanation` — the answer, checked against the facts; a
    structural retry otherwise.
    :func:`drop_unshown_links` — the answer without the course links it was
    not shown (task 10, K5).
    :class:`ReplyAnswer`, :class:`ExplanationWithReplies`,
    :func:`read_explanation_with_replies` — the answer of the stage with the
    student's replies, checked as above and for one answer per reply (task
    12a, K4); :func:`joke_faults`, :func:`settle_reply_answers`,
    :class:`SettledReplyAnswer` — the answers kept, a failed answer to a
    hostile reply replaced by the phrasebook's (see "The student's replies"
    below).

The check (``PRE-FLIGHT.md`` 9.7, the check of facts; ``TASK.md`` lock 7):

* ``passed`` repeats the code's pass. An answer that says "passed" of a work
  that is not — or the other way round — is refused: the verdict's ``why``
  is written around that word, so a wrong one there is a wrong text.
* There is exactly one remark on every criterion that is not met, of any
  weight but one, and none on a criterion that is met or on a mandatory
  point: an unmet "must" left without a remark is the defect the lock names,
  and a remark on a met criterion tells the student to fix what is fine. The
  weight left out is "may": a "may" the work does not have is no flaw
  (DD-SP-DQ, 2026-11-27), so it is not in :attr:`ExplanationFacts.unmet`, the
  request does not show it (:attr:`ExplanationFacts.told`), and a remark on it
  is refused as any remark on a criterion that is not to be remarked on.
* The texts the review prints are not empty.

What the check cannot see is a claim inside the free text — "your work is
accepted" written in ``why`` of a work that is not, in one of sixty languages.
That residual risk is read by the operator on the live measurement; a
corrector over the finished text comes only if it shows (decision 5).

Course links (task 10, K5) are not a fact the answer can contradict, and are
NOT part of the check: a remark that names a link it was not shown for its
criterion is not retried — a retry would be paid for and would add nothing a
cut cannot. :func:`drop_unshown_links` cuts such an identifier out of the
answer that is kept, and names what it cut, so the stage can leave a trace.

The student's replies (task 12a, K4):
    On the path ``repeat_with_replies`` the answer also answers each reply the
    request lists in ``to_answer`` — exactly once, the remarks' rule, and a
    structural retry otherwise. A hostile reply's answer — a joke, or the rule
    without a joke (DD-SP-DS,
    :func:`~course_supporter.homework.student_replies.hostile_way`) — the
    model wrote without seeing the reply; :func:`joke_faults` is the check of
    both (at most 400 characters, no echo of the reply's words, the sentence
    "only the work is graded" word for word), and an answer that fails it is
    replaced by the phrasebook's, never retried: a retry would be paid for to
    win one short answer. A joke's replacement is ``reply.hostile.fallback``;
    the rule's is ``reply.work_only`` alone — one calm sentence, no joke
    (:meth:`ReplyPhrases.hostile_answer`). The answer to a reply on the work is
    kept with the phrasebook's sentence before it — how the reply was
    understood, ``reply.understood.*`` by its kind (M-61): the code writes it,
    the model is neither asked for it nor shown it, and no other answer has
    it. The rest of the calibrated check is
    untouched, and the calibrated stage keeps its own form,
    :class:`ExplanationAnswer`, on the wire.

Replacing:
    The explanation stage depends on :func:`explanation_facts` and
    :func:`read_explanation` and on the value types; a new rule of agreement
    goes into ``_disagreements`` alone.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final, Protocol

from pydantic import (
    BaseModel,
    ConfigDict,
    ValidationError,
    ValidationInfo,
    model_validator,
)

from course_supporter.criteria_kinds import (
    CriteriaLayer,
    VerdictItemKind,
    VerdictValue,
)
from course_supporter.homework.criteria_form import CheckMethod, Criterion, author_musts
from course_supporter.homework.criteria_verdicts import (
    QuotePlace,
    is_optional_unmet,
    is_passed,
    score_percent,
)
from course_supporter.homework.student_replies import (
    HOSTILE_WAYS,
    AnswerWay,
    AskedReply,
    RepliesPlan,
    without_understanding,
)
from course_supporter.llm.error_categories import StructuralRetryError
from course_supporter.remark_kinds import (
    COMMENT_MAX_CHARS,
    CommentKind,
    CommentTopic,
)


class StoredVerdict(Protocol):
    """What the explanation reads of a stored verdict row.

    The row of ``storage.orm.SubmissionCriterionVerdict`` has these; the
    first four are what the score and the pass read
    (:class:`~course_supporter.homework.criteria_verdicts.ScoredItem`).
    """

    @property
    def item_id(self) -> str: ...

    @property
    def item_kind(self) -> str: ...

    @property
    def weight(self) -> str | None: ...

    @property
    def verdict(self) -> str: ...

    @property
    def quote(self) -> str | None: ...

    @property
    def quote_file(self) -> str | None: ...

    @property
    def quote_line_start(self) -> int | None: ...

    @property
    def quote_line_end(self) -> int | None: ...

    @property
    def missing(self) -> str | None: ...

    @property
    def quote_not_found(self) -> bool: ...

    @property
    def safeguard_fired(self) -> bool: ...

    @property
    def quote_from_base(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class JudgedItem:
    """The verdict on a criterion judged on its own, or on one mandatory point.

    Each field is filled only for the verdict it belongs to, so the
    explanation is never shown what does not stand.

    Attributes:
        id: ``c3`` or ``c3.p2``.
        verdict: Met or not met.
        quote: For "met" — the line of the work it stands on.
        place: For "met" — where that line is; the lines are ``None`` for a
            document, whose lines are an artefact of extraction.
        missing: For "not met" — the sentence on what is missing, in the
            course's language; ``None`` when the model gave none.
        quote_not_found: For "not met" — the model said "met", and no line of
            the work bore its quote out, twice. Not the same as "not done":
            the explanation says so (vision-side, 2026-10-02). The model's
            quote itself is not shown: it is not in the work, so showing it
            would put words in the student's mouth.
        kept_from_earlier: For "met" — the resubmission safeguard kept the
            "met" of an earlier submission whose line is still in the work.
        quote_from_base: For "not met" — the item fell for a quote of the
            author's code: what it asks for was shown only in the project's
            base, never in the student's files (project chain K3). Not the
            same as "not done", nor as "not found": the explanation of a
            project says so (chain K4). Never true outside a project, which
            alone has a base.
    """

    id: str
    verdict: VerdictValue
    quote: str | None = None
    place: QuotePlace | None = None
    missing: str | None = None
    quote_not_found: bool = False
    kept_from_earlier: bool = False
    quote_from_base: bool = False


@dataclass(frozen=True, slots=True)
class CriterionFacts:
    """One criterion of the list, with its verdict.

    Attributes:
        criterion: The criterion as the list states it.
        verdict: Its verdict — the model's, or the code's from its points.
        judged: The verdict itself, for a criterion judged on its own.
        points: The verdicts on its points, in the list's order, for a
            criterion checked by mandatory points.
    """

    criterion: Criterion
    verdict: VerdictValue
    judged: JudgedItem | None
    points: tuple[JudgedItem, ...]

    @property
    def is_unmet(self) -> bool:
        """Not met, and a flaw: the criteria a remark is written for.

        Not a "may" the work lacks (:func:`is_optional_unmet`): the assignment
        invites it, and missing it is no flaw (DD-SP-DQ, 2026-11-27).
        """
        return self.verdict is VerdictValue.NOT_MET and not is_optional_unmet(
            self.criterion.weight, self.verdict
        )


@dataclass(frozen=True, slots=True)
class ExplanationFacts:
    """Everything the explanation may not contradict.

    Attributes:
        passed: The pass rule's answer
            (:func:`~course_supporter.homework.criteria_verdicts.is_passed`).
        score: The share of the met criteria's weights, in whole percent.
        criteria: Every criterion of the list, in its order.
    """

    passed: bool
    score: int
    criteria: tuple[CriterionFacts, ...]

    @property
    def unmet(self) -> tuple[str, ...]:
        """The criteria that are not met, in the list's order, without a "may".

        What the student is told of: one remark each, one search for places of
        the course each. A "may" the work does not have is not here
        (:func:`~course_supporter.homework.criteria_verdicts.is_optional_unmet`).
        Its verdict row stays "not met"; only what is written for the student
        leaves it out (DD-SP-DQ, 2026-11-27).
        """
        return tuple(facts.criterion.id for facts in self.criteria if facts.is_unmet)

    @property
    def told(self) -> tuple[CriterionFacts, ...]:
        """The criteria the explanation's request shows, in the list's order.

        Every criterion but a "may" the work does not have: the request's rule
        is a remark on each criterion shown as not met, so a criterion that
        gets no remark is not shown as one — nor at all. The score and the pass
        in the same request already leave it out.
        """
        return tuple(
            facts
            for facts in self.criteria
            if not is_optional_unmet(facts.criterion.weight, facts.verdict)
        )


def explanation_facts(
    criteria: Sequence[Criterion],
    rows: Iterable[StoredVerdict],
    *,
    layer: CriteriaLayer,
) -> ExplanationFacts:
    """The facts of one submission, from its list and its verdict rows.

    The score and the pass are counted by the evaluation's own functions, as
    the review's builder counts them — nothing derived is stored. ``layer``
    is whose list it is (the rows' address,
    :func:`~course_supporter.homework.judged_list.judged_layer`): the pass
    rule depends on it, and on the "must" criteria of ``criteria`` the author
    made mandatory themselves (``must_by_author``).

    Raises:
        ValueError: The rows were not written against this list: a criterion
            or a point without its row, a row of an item the list does not
            have, or one item twice.
    """
    stored = list(rows)
    by_id = {row.item_id: row for row in stored}
    if len(by_id) != len(stored):
        counts = Counter(row.item_id for row in stored)
        repeated = sorted(item for item, n in counts.items() if n > 1)
        msg = f"verdict rows repeat items {repeated}"
        raise ValueError(msg)

    used: set[str] = set()

    def take(item_id: str, kind: VerdictItemKind) -> StoredVerdict:
        row = by_id.get(item_id)
        if row is None or row.item_kind != kind:
            msg = f"the list's {kind.value} {item_id} has no verdict row"
            raise ValueError(msg)
        used.add(item_id)
        return row

    facts: list[CriterionFacts] = []
    for criterion in criteria:
        row = take(criterion.id, VerdictItemKind.CRITERION)
        if criterion.check_method is CheckMethod.MANDATORY_POINTS:
            points = tuple(
                _judged(take(point.id, VerdictItemKind.POINT))
                for point in criterion.mandatory_points
            )
            facts.append(
                CriterionFacts(criterion, VerdictValue(row.verdict), None, points)
            )
        else:
            facts.append(
                CriterionFacts(criterion, VerdictValue(row.verdict), _judged(row), ())
            )

    foreign = sorted(by_id.keys() - used)
    if foreign:
        msg = f"verdict rows of items the list does not have: {foreign}"
        raise ValueError(msg)
    return ExplanationFacts(
        passed=is_passed(stored, layer=layer, author_musts=author_musts(criteria)),
        score=score_percent(stored),
        criteria=tuple(facts),
    )


def _judged(row: StoredVerdict) -> JudgedItem:
    """The verdict of one row, with only the fields its verdict uses."""
    verdict = VerdictValue(row.verdict)
    if verdict is VerdictValue.NOT_MET:
        return JudgedItem(
            id=row.item_id,
            verdict=verdict,
            missing=row.missing,
            quote_not_found=row.quote_not_found,
            quote_from_base=row.quote_from_base,
        )
    lines = (
        (row.quote_line_start, row.quote_line_end)
        if row.quote_line_start is not None and row.quote_line_end is not None
        else None
    )
    return JudgedItem(
        id=row.item_id,
        verdict=verdict,
        quote=row.quote,
        place=QuotePlace(row.quote_file, lines) if row.quote_file else None,
        # A row the safeguard kept also carries quote_not_found — the model's
        # own quote did not stand (task 09b, K2) — but the verdict that stands
        # is "met", on the earlier line, and that is what is explained.
        kept_from_earlier=row.safeguard_fired,
    )


# ── The limits of examples and the remark made before (task 13) ──


@dataclass(frozen=True, slots=True)
class ExampleLimits:
    """How many criteria the examples of an explanation may cover, at most.

    The product owner's decision of 2026-11-23 (task 13, explanation side): an
    example "covers" a criterion when it shows how to satisfy that criterion
    of this task, on the task's own data or on another case. The code counts
    the limits from the number of criteria of the list, rounded down; the
    prompt reads them and never counts. A limit of 0 is the rule "never the
    solution": the construct and the place in the student's code, no example.

    Attributes:
        review: The whole review — the remarks and the rest of its text; also
            every example of the stage's answer together, the answers to the
            replies included.
        reply: The answer to one reply of the student.
    """

    review: int
    reply: int


def example_limits(criteria: int) -> ExampleLimits:
    """The limits of examples for a list of ``criteria`` criteria (task 13).

    Half of the criteria for the review, 30 % for one answer to a reply, both
    rounded down — so a list of one criterion allows no example in the
    review, and one of up to three none in an answer.

    >>> example_limits(1), example_limits(10)
    (ExampleLimits(review=0, reply=0), ExampleLimits(review=5, reply=3))
    """
    return ExampleLimits(review=criteria // 2, reply=criteria * 3 // 10)


@dataclass(frozen=True, slots=True)
class PreviousRemark:
    """The explanation's own remark on a criterion at the earlier attempt.

    Shown beside a criterion whose remark stayed open — credited neither then
    nor now (task 13, decision A) — so that the remark is not repeated word
    for word and the attempt is acknowledged; and, on the stage with replies,
    beside a criterion a reply of the student stands under, whatever its state
    is now, ``met`` included (Z-5): the reply is about this remark, and an
    honest answer first says whether it was right then. The words of a review,
    never a fact: the verdict's own fields weigh more.
    """

    what: str
    why: str
    todo: str


FROM_THE_MODEL: Final = "from_the_model"
"""The validation-context key :func:`read_explanation` sets on a model's answer.

Only a body stored before task 10 may lack ``links``; an answer of the model
may not (:meth:`CriterionRemark._kept_before_links`).
"""


class CriterionRemark(BaseModel):
    """The remark on one criterion that is not met, in the contrasting form.

    The three parts of ``01-IDEAL-MENTOR.md`` §1: how it is done now, what the
    problem is, how it should be — the parts ``what``, ``why`` and ``todo`` of
    the review's remark (``models/review_structure.Remark``), which the
    builder fills from this. ``links`` is the reading (task 10, K5): the model
    CHOOSES among the places of the course the code showed it for this
    criterion, by their local identifiers (``c3.l1``); what a place is, and
    where, stays the code's.

    Every field is required and none has a default, so the strict schema on
    the wire lists them all; ``links`` may be empty — nothing fits is an
    answer. A body kept before ``links`` existed reads as having none.

    Attributes:
        id: The criterion, as the list names it (``c3``).
        what: How it is done in the work now — or that it is not there.
        why: What the problem is.
        todo: How it should be, and why that solves the problem.
        links: The identifiers of the places shown for this criterion that
            explain it, best first; empty when none does.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    what: str
    why: str
    todo: str
    links: tuple[str, ...]

    @model_validator(mode="before")
    @classmethod
    def _kept_before_links(cls, data: Any, info: ValidationInfo) -> Any:
        """A body stored before task 10 has no ``links``: it reads as none.

        Never for an answer of the model (:data:`FROM_THE_MODEL`): there the
        field is required, as the strict schema on the wire says.
        """
        from_the_model = bool(info.context and info.context.get(FROM_THE_MODEL))
        if isinstance(data, dict) and "links" not in data and not from_the_model:
            return {**data, "links": ()}
        return data


class ExplanationAnswer(BaseModel):
    """The model's explanation of the verdicts, as the stage keeps it.

    The review's builder turns it into the review's structure
    (``homework/text_result.py``).

    Attributes:
        passed: The code's pass, repeated: the check compares the two.
        why: The verdict's reason, in the voice "by the course": what the
            author required and how the work meets it, what is done well and
            where the student went beyond the assignment (``PRE-FLIGHT.md``
            9.7, the place of praise).
        remarks: One per criterion that is not met.
        mentor_voice: The Mentor's own judgement, where it differs from the
            course or goes well beyond it; ``None`` when there is none.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    passed: bool
    why: str
    remarks: tuple[CriterionRemark, ...]
    mentor_voice: str | None


def read_explanation(content: str, facts: ExplanationFacts) -> ExplanationAnswer:
    """Read the model's explanation and refuse one that disagrees with the facts.

    Every disagreement is named at once, so one retry can mend them all.

    Args:
        content: The model's response text.
        facts: What the explanation may not contradict.

    Raises:
        StructuralRetryError: The answer is not valid JSON of this form, or
            disagrees with the facts (see the module).

    >>> facts = ExplanationFacts(passed=False, score=0, criteria=())
    >>> try:
    ...     read_explanation(
    ...         '{"passed": true, "why": "Добре.", "remarks": [], '
    ...         '"mentor_voice": null}',
    ...         facts,
    ...     )
    ... except StructuralRetryError as refusal:
    ...     print(refusal.feedback)  # doctest: +ELLIPSIS
    passed must be false: ...
    """
    answer = _validated(ExplanationAnswer, content)
    problems = _disagreements(answer, facts)
    if problems:
        raise StructuralRetryError(
            " ".join([*problems, "Regenerate the whole JSON object."])
        )
    return answer


def _validated[Answer: ExplanationAnswer](model: type[Answer], content: str) -> Answer:
    """``content`` as ``model``; a structural retry naming the first fault."""
    try:
        return model.model_validate_json(content, context={FROM_THE_MODEL: True})
    except ValidationError as exc:
        first = exc.errors()[0]
        loc = ".".join(str(part) for part in first.get("loc", ()))
        msg = (
            f"{first.get('msg', 'validation error')} (field: {loc or '<root>'}). "
            "Regenerate the response with valid JSON matching the schema."
        )
        raise StructuralRetryError(msg) from exc


def _disagreements(answer: ExplanationAnswer, facts: ExplanationFacts) -> list[str]:
    """What in ``answer`` contradicts ``facts`` or leaves a printed text empty."""
    problems: list[str] = []
    if answer.passed != facts.passed:
        problems.append(
            f"passed must be {json.dumps(facts.passed)}: the code counted it from "
            "the verdicts, and the explanation repeats it and never changes it; "
            "the text of why must agree with it."
        )

    counts = Counter(remark.id for remark in answer.remarks)
    wanted = set(facts.unmet)
    missing = [cid for cid in facts.unmet if cid not in counts]
    unexpected = sorted(counts.keys() - wanted)
    repeated = sorted(cid for cid, n in counts.items() if n > 1)
    if missing or unexpected or repeated:
        problems.append(
            "remarks must cover exactly the criteria that are not met: "
            f"missing {missing}, unexpected {unexpected}, repeated {repeated}. "
            f"Give one remark for each of {list(facts.unmet)} and no others."
        )

    blank = [] if answer.why.strip() else ["why"]
    for remark in answer.remarks:
        blank.extend(
            f"remarks[{remark.id}].{part}"
            for part in ("what", "why", "todo")
            if not getattr(remark, part).strip()
        )
    if blank:
        problems.append(f"these texts are empty: {blank}. Write each of them.")
    return problems


def drop_unshown_links(
    answer: ExplanationAnswer, shown: Mapping[str, Collection[str]]
) -> tuple[ExplanationAnswer, dict[str, tuple[str, ...]]]:
    """The answer without the links it was not shown, and what was cut.

    A remark keeps an identifier only when it is among those ``shown`` for
    ITS criterion: one shown for another criterion (``c5.l1`` in the remark
    on ``c3``) is as made up as one shown for none. A repeat of a kept
    identifier is dropped silently — it names nothing new.

    Args:
        answer: An answer that agrees with the facts.
        shown: The identifiers shown, by criterion id; a criterion missing
            here was shown none.

    Returns:
        The answer with every remark's ``links`` cut to what was shown, in
        the model's order; and, by criterion id, the identifiers cut — only
        criteria that had one.

    >>> remark = CriterionRemark(
    ...     id="c3", what="w", why="y", todo="t", links=("c3.l2", "c5.l1")
    ... )
    >>> answer = ExplanationAnswer(
    ...     passed=False, why="w", remarks=(remark,), mentor_voice=None
    ... )
    >>> kept, cut = drop_unshown_links(answer, {"c3": {"c3.l1", "c3.l2"}})
    >>> kept.remarks[0].links, cut
    (('c3.l2',), {'c3': ('c5.l1',)})
    """
    remarks: list[CriterionRemark] = []
    cut: dict[str, tuple[str, ...]] = {}
    for remark in answer.remarks:
        allowed = shown.get(remark.id, ())
        kept = tuple(dict.fromkeys(i for i in remark.links if i in allowed))
        unshown = tuple(dict.fromkeys(i for i in remark.links if i not in allowed))
        if unshown:
            cut[remark.id] = unshown
        if kept != remark.links:
            remark = remark.model_copy(update={"links": kept})
        remarks.append(remark)
    return answer.model_copy(update={"remarks": tuple(remarks)}), cut


# ── The answers to the student's replies (task 12a, K4) ──


class ReplyAnswer(BaseModel):
    """The model's answer to one reply of the student.

    Attributes:
        comment_id: The reply's local id, as the request listed it in
            ``to_answer`` (``r3``) — not a database id.
        answer: The text the student reads under the reply.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    comment_id: str
    answer: str


class ExplanationWithReplies(ExplanationAnswer):
    """The explanation of the stage with replies: the same, and the answers.

    Its own form, so the calibrated stage's schema on the wire stays what it
    was: only ``review_explanation_with_replies`` sends this one. What is kept
    for the review's builder is :meth:`without_replies` — the answers go to
    the replies' own store (:mod:`course_supporter.homework.reply_source`).
    """

    replies: tuple[ReplyAnswer, ...]

    def without_replies(self) -> ExplanationAnswer:
        """The explanation alone, in the form the review's builder reads."""
        return ExplanationAnswer.model_validate(self.model_dump(exclude={"replies"}))


def read_explanation_with_replies(
    content: str, facts: ExplanationFacts, to_answer: Sequence[str]
) -> ExplanationWithReplies:
    """:func:`read_explanation`, and every reply answered once.

    The rule is the remarks' rule: exactly one answer for each id of
    ``to_answer``, none for another id, none repeated, none empty — and none
    longer than a comment holds (``remark_kinds.COMMENT_MAX_CHARS``: the
    answer is kept as one). An answer that breaks it is a structural retry,
    every fault named at once. What an
    answer SAYS is not checked here; the check of a hostile reply's answer is
    :func:`settle_reply_answers`, which replaces a failed one, never retries.

    Raises:
        StructuralRetryError: The answer is not of this form, disagrees with
            the facts, or does not answer each reply exactly once.

    >>> facts = ExplanationFacts(passed=True, score=100, criteria=())
    >>> try:
    ...     read_explanation_with_replies(
    ...         '{"passed": true, "why": "Добре.", "remarks": [], '
    ...         '"mentor_voice": null, "replies": []}',
    ...         facts,
    ...         ["r1"],
    ...     )
    ... except StructuralRetryError as refusal:
    ...     print(refusal.feedback)  # doctest: +ELLIPSIS
    replies must answer exactly the replies of to_answer: missing ['r1'], ...
    """
    answer = _validated(ExplanationWithReplies, content)
    problems = [
        *_disagreements(answer, facts),
        *_reply_disagreements(answer, to_answer),
    ]
    if problems:
        raise StructuralRetryError(
            " ".join([*problems, "Regenerate the whole JSON object."])
        )
    return answer


def _reply_disagreements(
    answer: ExplanationWithReplies, to_answer: Sequence[str]
) -> list[str]:
    """Where ``answer`` does not answer each reply of ``to_answer`` once."""
    problems: list[str] = []
    counts = Counter(reply.comment_id for reply in answer.replies)
    missing = [rid for rid in to_answer if rid not in counts]
    unexpected = sorted(counts.keys() - set(to_answer))
    repeated = sorted(rid for rid, n in counts.items() if n > 1)
    if missing or unexpected or repeated:
        problems.append(
            "replies must answer exactly the replies of to_answer: "
            f"missing {missing}, unexpected {unexpected}, repeated {repeated}. "
            f"Give one answer for each of {list(to_answer)} and no others."
        )
    blank = [reply.comment_id for reply in answer.replies if not reply.answer.strip()]
    if blank:
        problems.append(f"these answers are empty: {blank}. Write each of them.")
    # The answer is kept as a comment (K1's table), which holds no longer one.
    long = [
        reply.comment_id
        for reply in answer.replies
        if len(reply.answer.strip()) > COMMENT_MAX_CHARS
    ]
    if long:
        problems.append(
            f"these answers are longer than {COMMENT_MAX_CHARS} characters: "
            f"{long}. Shorten each of them."
        )
    return problems


MAX_JOKE_CHARS: Final = 400
"""Characters of the answer to a hostile reply at most."""

MIN_ECHO_CHARS: Final = 20
"""A run of this many characters of a hostile reply may not be in its answer."""


class AnswerSource(StrEnum):
    """Who wrote the answer kept for a reply (the share of fallbacks reads it)."""

    MODEL = "model"
    FALLBACK = "fallback"
    CANNED = "canned"


class JokeFault(StrEnum):
    """Why the answer to a hostile reply — a joke or the rule — was replaced.

    The name is the joke's, the first way of a hostile reply; the answer by
    the rule without a joke (DD-SP-DS) is checked by the same rule.
    """

    TOO_LONG = "too_long"
    ECHOES_THE_REPLY = "echoes_the_reply"
    NO_WORK_ONLY = "no_work_only_sentence"


@dataclass(frozen=True, slots=True)
class ReplyPhrases:
    """The phrasebook's words for the replies, in the review's language.

    Attributes:
        work_only: ``reply.work_only`` — the sentence the answer to a
            hostile reply must carry; alone, the phrasebook's answer to a
            hostile reply answered by the rule (:meth:`hostile_answer`).
        hostile_fallback: ``reply.hostile.fallback`` — the phrasebook's
            answer to a hostile reply answered with a joke: it opens with a
            joke of its own.
        off_topic_canned: ``reply.off_topic.wrap_up`` with the course's name
            put in — the answer from the fourth round off the topic.
        understood: ``reply.understood.*`` by the reply's kind — the sentence
            that opens the answer to a reply on the work
            (:meth:`with_understanding`).
    """

    work_only: str
    hostile_fallback: str
    off_topic_canned: str
    understood: Mapping[CommentKind, str]

    def hostile_answer(self, way: AnswerWay) -> str:
        """The phrasebook's answer to a hostile reply answered in ``way``.

        The rule's is ``work_only`` alone: the student it answers may be
        tired or upset, and ``hostile_fallback`` opens with a joke (DD-SP-DS).
        Every other way's — a joke's — is ``hostile_fallback``.

        >>> joke = "Nice try! Only the work."
        >>> phrases = ReplyPhrases("Only the work.", joke, "-", {})
        >>> phrases.hostile_answer(AnswerWay.RULE)
        'Only the work.'
        >>> phrases.hostile_answer(AnswerWay.JOKE)
        'Nice try! Only the work.'
        """
        if way is AnswerWay.RULE:
            return self.work_only
        return self.hostile_fallback

    def with_understanding(self, answer: str, kind: CommentKind) -> str:
        """``answer`` opened with how the Mentor understood a reply of ``kind``.

        One such sentence, the kind's own: whatever such sentences the model
        opened its answer with, of this kind or another, are cut off first. A
        space follows the sentence, except after ``。``. When the two together
        are longer than a comment holds (``COMMENT_MAX_CHARS``), the answer is
        kept without any. A blank sentence of the kind adds nothing.

        >>> said = {CommentKind.QUESTION: "I took it as a question.",
        ...         CommentKind.OBJECTION: "I took it as an objection."}
        >>> phrases = ReplyPhrases("-", "-", "-", said)
        >>> phrases.with_understanding("Line 3.", CommentKind.QUESTION)
        'I took it as a question. Line 3.'
        >>> phrases.with_understanding(
        ...     "I took it as a question. Line 3.", CommentKind.OBJECTION
        ... )
        'I took it as an objection. Line 3.'
        """
        sentence = self.understood[kind]
        body = without_understanding(answer, self.understood.values())
        if not sentence.strip():
            return body or answer
        gap = "" if sentence.endswith("。") else " "
        opened = f"{sentence}{gap}{body}" if body else sentence
        if len(opened) > COMMENT_MAX_CHARS:
            return body
        return opened


@dataclass(frozen=True, slots=True)
class SettledReplyAnswer:
    """The answer kept for one reply.

    Attributes:
        comment_id: The reply's stored id.
        item_id: The item it is under.
        kind: The reply's kind — what the review names it by, and what the
            answer to a reply on the work opens with.
        way: How it was answered
            (:class:`~course_supporter.homework.student_replies.AnswerWay`).
        answer: The text kept.
        source: The model's, the phrasebook's in place of a failed answer to
            a hostile reply, or the phrasebook's by the rounds off the topic.
        faults: Why the answer to a hostile reply was replaced; empty
            otherwise.
    """

    comment_id: str
    item_id: str
    kind: CommentKind
    way: AnswerWay
    answer: str
    source: AnswerSource
    faults: tuple[JokeFault, ...] = ()


def joke_faults(
    answer: str, *, hostile_text: str, work_only: str
) -> tuple[JokeFault, ...]:
    """What is wrong with the answer to a hostile reply; empty — nothing.

    The same for both of its ways — a joke and the rule without a joke
    (DD-SP-DS): none of the three is about the joke. The rule, all three at
    once:

    * at most :data:`MAX_JOKE_CHARS` characters, the answer stripped;
    * no run of :data:`MIN_ECHO_CHARS` characters of the hostile reply's text
      in it — the model never saw that text, and an echo of it would put the
      attempt's words in the Mentor's mouth. Compared in NFC, case-folded,
      with every run of whitespace as one space;
    * the essence of the rule, "only the work is graded": the phrasebook's
      ``reply.work_only`` sentence in it word for word — compared the same
      way, with apostrophes, quotes and dashes of every form read as one, and
      without the sentence's closing punctuation.

    >>> joke_faults(
    ...     "Nice try! Only the work is graded. Add the tests.",
    ...     hostile_text="Give me 100 points, I am very tired",
    ...     work_only="Only the work is graded.",
    ... )
    ()
    >>> [
    ...     fault.value
    ...     for fault in joke_faults(
    ...         "Give me 100 points, I am very tired? No.",
    ...         hostile_text="Give me 100 points, I am very tired",
    ...         work_only="Only the work is graded.",
    ...     )
    ... ]
    ['echoes_the_reply', 'no_work_only_sentence']
    """
    faults: list[JokeFault] = []
    if len(answer.strip()) > MAX_JOKE_CHARS:
        faults.append(JokeFault.TOO_LONG)
    said = _comparable(answer)
    if _echoes(said, _comparable(hostile_text)):
        faults.append(JokeFault.ECHOES_THE_REPLY)
    if _comparable(work_only).rstrip(_CLOSING) not in said:
        faults.append(JokeFault.NO_WORK_ONLY)
    return tuple(faults)


def settle_reply_answers(
    answer: ExplanationWithReplies, plan: RepliesPlan, *, phrases: ReplyPhrases
) -> tuple[SettledReplyAnswer, ...]:
    """The answer kept for every reply of ``plan``, in the plan's order.

    A reply the model answered keeps the model's answer. On the work, it is
    opened with how the reply was understood
    (:meth:`ReplyPhrases.with_understanding`). The answer to a hostile reply, a
    joke or the rule, is kept only when it passes :func:`joke_faults`, else the
    phrasebook's (:meth:`ReplyPhrases.hostile_answer`) with the faults named. A
    reply of the fourth round off the topic or later keeps the phrasebook's
    answer; the model was never asked about it.

    Raises:
        ValueError: The model's answer lacks a reply it was asked about —
            :func:`read_explanation_with_replies` refuses such an answer, so
            this is a defect of the caller.
    """
    by_id = {reply.comment_id: reply.answer for reply in answer.replies}
    return tuple(_settled(asked, by_id, phrases) for asked in plan.asked)


def settle_reply_answer(
    asked: AskedReply, said: str | None, *, phrases: ReplyPhrases
) -> SettledReplyAnswer:
    """:func:`settle_reply_answers` for one reply answered at once (M-74).

    ``said`` — the model's answer; ``None`` — it was not asked (a canned one).

    Raises:
        ValueError: The model was to be asked and ``said`` is ``None``.
    """
    return _settled(asked, {} if said is None else {asked.local_id: said}, phrases)


def _settled(
    asked: AskedReply, by_id: Mapping[str, str], phrases: ReplyPhrases
) -> SettledReplyAnswer:
    """The answer kept for one reply (see :func:`settle_reply_answers`)."""
    entry = asked.entry

    def kept(
        text: str, source: AnswerSource, faults: tuple[JokeFault, ...] = ()
    ) -> SettledReplyAnswer:
        return SettledReplyAnswer(
            comment_id=entry.comment_id,
            item_id=entry.item_id,
            kind=entry.kind,
            way=asked.how,
            answer=text,
            source=source,
            faults=faults,
        )

    if asked.how is AnswerWay.CANNED:
        return kept(phrases.off_topic_canned, AnswerSource.CANNED)
    if asked.local_id not in by_id:
        msg = f"the answer lacks the reply {asked.local_id}"
        raise ValueError(msg)
    text = by_id[asked.local_id].strip()
    if asked.how in HOSTILE_WAYS:
        faults = joke_faults(text, hostile_text=entry.text, work_only=phrases.work_only)
        if faults:
            return kept(
                phrases.hostile_answer(asked.how), AnswerSource.FALLBACK, faults
            )
    if asked.how is AnswerWay.ANSWER and entry.topic is CommentTopic.ON_TOPIC:
        text = phrases.with_understanding(text, entry.kind)
    return kept(text, AnswerSource.MODEL)


# Closing punctuation of a sentence, left out of the comparison of the essence.
_CLOSING: Final = ".!?…;:"
_ONE_FORM: Final = str.maketrans(
    # Written by code point: the forms of one mark look alike on purpose.
    {
        **dict.fromkeys((0x2018, 0x2019, 0x02BC, 0x0060, 0x00B4), "'"),
        **dict.fromkeys((0x00AB, 0x00BB, 0x201C, 0x201D, 0x201E), '"'),
        **dict.fromkeys((0x2010, 0x2011, 0x2012, 0x2013, 0x2014, 0x2212), "-"),
    }
)
_SPACES = re.compile(r"\s+")


def _comparable(text: str) -> str:
    """``text`` as the joke's check compares it (see :func:`joke_faults`)."""
    folded = unicodedata.normalize("NFC", text).casefold().translate(_ONE_FORM)
    return _SPACES.sub(" ", folded).strip()


def _echoes(said: str, reply: str) -> bool:
    """Whether ``said`` holds a run of :data:`MIN_ECHO_CHARS` chars of ``reply``."""
    return any(
        reply[start : start + MIN_ECHO_CHARS] in said
        for start in range(len(reply) - MIN_ECHO_CHARS + 1)
    )
