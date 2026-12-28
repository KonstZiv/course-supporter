"""Verdicts on a task's criteria: from the model's answer to the score (task 09b).

Purpose:
    The evaluation stage of a text task asks a model for a verdict on every
    criterion of the list in force and on every mandatory point. Everything
    after the answer is the code's, and lives here: pure functions with no
    session, no clock and no model call, so the same answer on the same work
    against the same list gives the same verdicts, score and pass every time
    (``TASK.md`` section 5, lock 9). The stage reads the model's answer and
    settles the verdicts to store with them; the review's builder recounts the
    score and the pass from the stored rows with the same two functions, so
    nothing derived is ever stored beside its source.

Interface:
    :class:`ItemVerdict`, :class:`EvaluationAnswer` — the model's answer.
    :func:`judged_items` — what the model is asked about.
    :func:`read_answer` — the answer as a whole, checked; a structural retry
    otherwise.
    :class:`WorkFile`, :class:`SubmittedWork`, :class:`QuotePlace` — the work,
    and where in it a quote stands.
    :func:`items_to_ask_again`, :class:`RepeatItem` — the verdicts that
    cannot stand as given, each with its reason
    (:class:`~course_supporter.criteria_kinds.RepeatReason`): the stage asks
    once more about these alone, and the row of each keeps its reason.
    :class:`EarlierVerdict` — what the resubmission safeguard reads of a
    verdict on an earlier submission; :class:`OriginVerdict`,
    :class:`SafeguardOrigin` — the submission it may keep a "met" from, with
    its work cut into blocks (task 13b); :func:`item_scopes` — what each
    item depends on, a model's ``place`` mark checked against
    ``criteria_form.WHOLE_WORK_SIGNS``; :func:`places_read_as_work` — the
    items that check widened; :func:`safeguard_candidates` — the items whose origin is
    worth reading.
    :func:`settle_verdicts` — the verdict rows to store.
    :class:`ScoredItem`, :func:`score_percent`, :func:`is_passed` — the score
    and the pass, from rows; :func:`pass_decision`, :class:`PassDecision` —
    the pass with the branch of the rule that decided it, for the review's
    phrase; :data:`PASS_THRESHOLD_AUTHOR_MUSTS`,
    :data:`PASS_THRESHOLD_NO_AUTHOR_MUSTS` — its two thresholds;
    :func:`is_credited` — whether the score counts a row as met;
    :func:`is_optional_unmet` — a "may" the work lacks, outside the score and
    the remarks.
    :func:`credited_items`, :func:`remark_states` — where the remark on each
    item stands since the student's earlier attempt (task 12a), in the words
    of :class:`~course_supporter.remark_kinds.RemarkState`;
    :func:`with_remark_states` — the rows to store, each with its state.
    :func:`hint_rung`, :data:`MAX_HINT_RUNG` — how concrete the explanation's
    remark on a criterion is (task 12b); :func:`replied_on_topic` — the
    criteria a reply on the topic stands under; :func:`with_hint_rungs` — the
    rows to store, each criterion with its rung.

The rules (``PRE-PLAN.md`` decisions 2, 3, 4, 7, 11; ``PRE-FLIGHT.md`` 9.4,
9.8, 9.10; the item-level repeat, ratified 2026-10-02; the whole line and
"unconfirmed", ratified 2026-11-07):

* A "met" stands on a quote of one line and at most :data:`MAX_QUOTE_CHARS`
  characters that IS in the work. Quote and work are compared in NFC,
  without the byte-order mark and without any whitespace, inside one file's
  text at a time. A quote of fewer than :data:`MIN_QUOTE_CHARS`
  non-whitespace characters is not found — a quote that short is found in
  any work and proves nothing — unless it is a WHOLE line of a file with
  lines: then the line is all the evidence there is (``.venv/`` in a
  ``.gitignore``), and the quote is placed on that line. A blank line is
  never evidence. A "not met" stands on a sentence on what is missing.
* Only a defect of the answer as a whole — not JSON of this form, an item
  missing, unknown or repeated — repeats the whole answer. A verdict that
  cannot stand as given — a "met" without a quote that stands, a "not met"
  without a sentence — is asked about once more on its own, with its reason.
  The field a verdict does not use — the sentence of a "met", the quote of a
  "not met" — is ignored, never a defect.
* A "met" that still does not stand after the repeat — the repeat gave
  another quote that does not stand, or took back as "not met" a "met" whose
  quote was too short but in the work — is UNCONFIRMED: it reads "not met",
  flagged for the author (``quote_not_found``), unless the safeguard keeps
  an earlier "met". The model said "done", and the check found no line to
  bear it out: that is not the same as "not done". A "met" taken back after
  any other defect of its quote — a short quote the work does not have, a
  quote not found in the work — is "not met": the model most likely erred
  first. A "not met" given in the first answer is "not met";
  one still without a sentence reads "not met" without one.
* A criterion checked by mandatory points is met when every point is, and
  unconfirmed when every point is met or unconfirmed — one at least
  unconfirmed.
* The score is the share of the weights of the met criteria (3 / 2 / 1) in
  the sum of all weights, in whole percent, rounded DOWN — 100 only when
  everything required is met or unconfirmed. A "may" — "a plus the assignment
  invites; missing it is not a flaw" — that the work does not have (not
  credited, :func:`is_credited`) stands in NEITHER the numerator NOR the
  denominator (the operator's decision of 2026-11-27, DD-SP-DQ): it does not
  lower the score. A "may" met or unconfirmed stands in both, a plus. A list
  with nothing but "may" criteria the work lacks scores 100: all that is
  required — nothing — is done. The same "may" gets no remark in the review
  (:func:`is_optional_unmet`; ``verdict_explanation``, ``course_links``,
  ``text_result``). Its verdict row stays "not met": the author's screen shows
  the fact as before, and only what is counted and written for the student
  changes.
* The pass (the product owner's decisions of 2026-11-12 and 2026-11-17)
  depends on whose list the rows were judged against and on the "must"
  criteria the author made mandatory themselves (``must_by_author``,
  ``criteria_form``). The author's list with such a "must": each of them met
  or unconfirmed AND a score of 70 or more. Any other list — the model's, or
  the author's with no "must" of their own: a score of 80 or more. A "must"
  without the author's mark — the model's, or one the author kept from it —
  weighs in the score and is shown, but blocks nothing alone.
* The resubmission safeguard (the operator's rule of 2026-12-05, task 13b):
  a "not met" on an item whose LATEST earlier verdict on the same list was
  "met" stays "met" — and says so in its row — only while no block of the
  work the item depends on has changed since its ORIGIN: the latest earlier
  submission where the model itself said "met" on it and its quote stood,
  never a row the safeguard kept. The blocks are
  :mod:`~course_supporter.homework.work_blocks`'s. An item of one place
  (``scope`` ``place``) depends on the blocks that held the origin's quote —
  found by the file and the lines of the origin's row, never by a search for
  its text; an item of the whole work (``work``), and one without the mark,
  on the whole work. A model's ``place`` mark holds only while the item's
  text has no sign of the whole work (``criteria_form.WHOLE_WORK_SIGNS``): a
  mark is a model's word, and a ``place`` written on "each of the three
  tasks" would keep what the rule exists to drop; with a sign the item is of
  the whole work. A mark the author set (``scope_by_author``, step 3) holds
  as set: the author's word is theirs to give. The
  origin's work is read as the earlier attempt's is; no origin, a work that
  cannot be read, a block or a work changed — the model's answer stands, and
  the log says why
  (:class:`~course_supporter.criteria_kinds.SafeguardDecline`). A kept
  "met" stands on the origin's quote, placed in the same block of this work.
* A quote of the author's code is not the student's (project chain K3): a
  quote that the search above finds in ANY text file of the project's base —
  a piece of a line for a quote of :data:`MIN_QUOTE_CHARS` or more, a whole
  line for a shorter one — in the unchanged lines of a changed file, in a
  file moved or renamed, or in a file the student did not touch, is asked
  about once more like any other that does not stand. A "met" that still
  stands on the base after the repeat, that the repeat took back, or whose
  second quote is not in the student's work at all (made up, or none) is
  "not met" with the author's flag ``quote_from_base`` — not unconfirmed:
  the model never showed the student's code. A criterion checked by
  mandatory points carries the flag when one of its points does. The
  safeguard does not keep a quote of the base either. Without a base (every
  type but a project) nothing changes.
* The place of a problem (project chain K5): a project's "not met" may carry,
  in its unused ``quote``, the line of the student's file where its problem
  stands. When the stage asks for it, the code looks for that line in the
  student's files by the same search (:meth:`SubmittedWork.find`) and keeps
  it, with its file and lines, beside the "not met" — the review shows the
  student where to look. A line the student's files do not have — made up,
  an unchanged neighbour's, one a difference shows removed, the base's alone
  — gives no place and nothing is asked again; the verdict and its sentence
  stand as they are. An author's line left in a file the student changed IS
  in the student's file, and may be just where the problem is: it is a
  place. Only an item whose last word is "not met" has one: an unconfirmed
  "met" and an item fallen for the base's quote do not — their quote was
  failed evidence, not a place. The text types' stage does not ask: their
  "not met" keeps no quote, as before.
* The state of a remark between attempts (task 12a; the product owner's
  decision of 2026-11-16: the code counts it from the verdicts, never the
  model). An item is compared, by its id, with its row on the student's
  earlier attempt at the same version of the task; "credited" is the
  score's own rule — met, or unconfirmed (:func:`is_credited`). Not
  credited now: "new" when there is nothing to compare with or the earlier
  attempt had no such item, "open" when it was not credited then either,
  "broken" when it was. Credited now: "fixed" when it was not credited
  then, no state otherwise.
* The rung of the hint (task 12b; the operator's decision of 2026-12-03: the
  code counts it, never the model). Per criterion — never per point — of a
  ``task`` or a ``short_task``, from its remark's state: "new" — 1; "open" —
  the rung of the criterion's row on the earlier attempt (1 when that row
  has none, written before the rung) + 1 + R, at most :data:`MAX_HINT_RUNG`;
  "broken" — the highest rung the criterion reached on the earlier attempts
  at the same version of the task against the same list, at least 1; credited
  ("fixed", or no state) — none; and none for a "may" the work does not have
  (:func:`is_optional_unmet`), which gets no remark to be concrete about,
  whatever its state. R is 1 when, after the earlier attempt's
  review, the student wrote at least one reply on the topic under the remark
  of the criterion or of one of its points — whatever its kind, however
  many — and 0 otherwise; a hostile reply or one off the topic gives none.

Replacing:
    The stage depends on the functions above and on their value types; a new
    rule replaces a function's body, not its signature. The score formula is
    :func:`score_percent` alone, the pass rule is :func:`pass_decision` alone,
    the matching of a quote is :meth:`SubmittedWork.find` alone, what lets a
    single verdict stand is ``_repeat_reason`` alone, which of the model's
    words an item is settled on is ``_word_to_settle`` alone, the safeguard's
    condition is ``_kept_by_safeguard`` alone (its blocks are
    ``work_blocks``'s), where a "not met"'s problem
    stands is ``_problem_place`` alone, what the score counts as met is
    :func:`is_credited` alone, the state of a remark between attempts is
    ``_STATES`` alone, the rung of a hint is :func:`hint_rung` alone and its
    R is :func:`replied_on_topic` alone. A change of any of these rules raises
    :data:`VERDICT_RULES_VERSION` — as does any other change of code that
    changes what a review says; the rung's own coming is the exception named
    there.
"""

from __future__ import annotations

import bisect
import unicodedata
import uuid
from collections import Counter
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from itertools import count
from types import MappingProxyType
from typing import Final, NamedTuple, Protocol

from pydantic import BaseModel, ConfigDict, ValidationError

from course_supporter.criteria_kinds import (
    CriteriaLayer,
    RepeatReason,
    SafeguardDecline,
    VerdictItemKind,
    VerdictValue,
    WeightCategory,
)
from course_supporter.homework.criteria_form import (
    WEIGHT_NUMBERS,
    CheckMethod,
    Criterion,
    ItemScope,
    model_scope,
)
from course_supporter.homework.criteria_list_service import CriteriaInForce
from course_supporter.homework.work_blocks import (
    Block,
    WorkBlocks,
    ignored,
    paired,
    squeezed,
)
from course_supporter.llm.error_categories import StructuralRetryError
from course_supporter.models.review_structure import PassBasis
from course_supporter.remark_kinds import CommentTopic, RemarkState
from course_supporter.storage.submission_verdict_repository import VerdictRecord

MAX_QUOTE_CHARS: Final = 200
"""Characters of a quote at most (``PRE-FLIGHT.md`` 9.4).

A quote is evidence the author and the student glance at, not a passage; a
longer one is asked about again.
"""

MIN_QUOTE_CHARS: Final = 8
"""Non-whitespace characters of a quote at least (``PRE-FLIGHT.md`` 9.4).

A shorter quote counts as not found and is asked about again: ``x = 1`` is in
almost any work, so finding it proves nothing about the criterion. A shorter
quote that is a whole line of the work is found (:meth:`SubmittedWork.find`).
"""

# правило заліку: обов'язкові критерії автора
# і пороги 70 / 80 (2026-11-12)  # noqa: RUF003
# поріг збігу посилань на курс 0,3 (2026-11-13)
# відтворюваність: зерно для deterministic-стадій (2026-11-13)
# стани зауважень між спробами: розділи рецензії (2026-11-16)
# сувора гілка заліку — лише власні must автора (2026-11-17)
# відповіді на репліки студента: розділ replies, копія без нього
# (2026-11-17; злито після суворої гілки 2026-11-22)
# пояснення бачить своє минуле зауваження до відкритого критерію,
# межі прикладів рахує код (задача 13, сторона пояснення, 2026-11-23)
# оцінка повторної спроби бачить різницю з попередньою спробою
# та попередні вердикти (задача 13, K4, 2026-11-23)
# невиконаний «may» не входить у знаменник бала й не дає зауваження  # noqa: RUF003
# (рішення оператора 2026-11-27, DD-SP-DQ)
# запобіжник повторної подачі за блоками роботи від подачі-походження
# (правило оператора 2026-12-05, задача 13б, крок 2)  # noqa: RUF003
# позначку автора запобіжник читає як поставлено, без сітки
# (рішення оператора 2026-12-09, задача 13б, крок 3)  # noqa: RUF003
# вид репліки студента визначає модель, відповідь на репліку про роботу
# починається з речення розмовника (рішення власника 2026-12-27,
# задача М-61 2026-12-28); місця одного матеріалу в «Де почитати» стоять  # noqa: RUF003
# під однією назвою, «Виправлено» бере слова спроби, де зауваження  # noqa: RUF003
# з'явилося, речення розмовника у відповіді одне  # noqa: RUF003
# (задача М-64, 2026-12-28)  # noqa: RUF003
VERDICT_RULES_VERSION: Final[int] = 16
"""The version of the code that shapes a review's content (task 13).

Raise it on ANY change of code that changes what a review says: the verdicts
(the quote check, "unconfirmed", the safeguard), the pass and the score, the
check of the explanation against the facts (``verdict_explanation``), the
search and the check of course links (``course_links``,
``course_link_delivery``), the builder (``text_result``, ``review_assembler``).
2 — after the quote check was fixed on 2026-11-07; 3 — project chain K3: a
quote of the base's code is not the student's; 4 — the pass rule of
2026-11-12: the author's "must" criteria and the thresholds 70 / 80; 5 — the
course-link score threshold of 2026-11-13 (``MIN_COURSE_LINK_SCORE``); 6 — the
reproducibility seed of the deterministic stages, which changes what the
verdict stages answer (2026-11-13, ``llm/reproducibility.py``); 7 — the
states of the remarks between attempts (task 12a, 2026-11-16): the builder
lays the remarks out in the sections "fixed", "new", "open" and "broken"
instead of all in "new" (:func:`remark_states`); 8 — the strict branch of the
pass by the author's own "must" criteria alone (2026-11-17,
:func:`pass_decision`): a "must" the author kept from the model's list no
longer blocks the pass; 9 — the answers to the student's replies (task 12a,
K4, 2026-11-17; merged after the strict branch on 2026-11-22): the check of
the explanation asks one answer per reply, a joke that fails its check is
replaced by the phrasebook's, the builder lays the answers out in the section
"replies", and the copy of a review given to the same work carries no section
of replies; 10 — the explanation sees its earlier remark on a criterion still
open, and the code's limits of examples (task 13, explanation side,
2026-11-23): a criterion whose remark stayed open since the earlier attempt
is shown the explanation's own remark on it then, in the same language
(``earlier_review.previous_remarks``), and a text type's request shows how
many criteria the examples may cover — half of the list's criteria in the
review, 30 % in one answer to a reply, rounded down
(``verdict_explanation.example_limits``); 11 — the evaluation of a repeat
attempt sees the difference from the earlier attempt and its earlier verdicts
(task 13, K4, 2026-11-23): the first request about a repeated attempt of
``task`` or ``short_task`` is shown, as a hint where to look, the earlier
attempt's verdicts on the items judged now and the line difference of the
work (``earlier_review.read_attempt_memory``) — without the verdicts when
the criteria list changed since, without the difference when the work was
rewritten (``attempt_memory.rewritten_share`` of the submission-path file)
or the earlier work cannot be read; the difference with
``attempt_memory.diff_context_lines`` lines of context, and the whole memory
under the ceiling ``attempt_memory.max_growth`` of the request's growth
(``earlier_review.fit_memory``; the operator's decision of 2026-11-23,
21:42, inside 11, never released before it). A change of any of the three
settings raises this number too. The safeguard and every rule above are
unchanged; 12 — a "may" the work does not have no longer lowers the score and
gets no remark (the operator's decision of 2026-11-27, DD-SP-DQ):
:func:`score_percent` leaves it out of the numerator and the denominator, the
explanation's facts do not list it as unmet and the request does not show it
(``verdict_explanation``), the search for course links does not look for it
(``course_links``), and the builder keeps no place of a problem for it and
does not count it in the review's authenticity (``text_result``); a work
handed in again unchanged is reviewed anew, not given a copy; 13 — the
safeguard by the blocks of the work (the operator's rule of 2026-12-05, task
13b, step 2): an earlier "met" is kept only while no block the item depends
on — the blocks of its quote for ``place``, the whole work for ``work`` and
for an item without the mark — changed since its origin, the latest earlier
submission where the model itself said "met" (``_kept_by_safeguard``,
``homework/work_blocks.py``); a kept row names the origin; an item marked
``place`` whose text has a sign of the whole work is read as ``work``
(``criteria_form.WHOLE_WORK_SIGNS``, addendum 3 of 2026-12-07), and two
works of one file
each are the same file, whatever its name (``work_blocks.paired``, addendum
4) — both inside 13, never released before it; 14 — whose mark it is (the
operator's decision of 2026-12-09, task 13b, step 3): a mark the author set
(``scope_by_author``) is read as set, a ``place`` on a text with a sign of
the whole work included, and only a model's mark goes through the net
(:func:`item_scopes`); 15 — the net itself and the author's word on it (xm6,
2026-12-25): the net (``criteria_form.WHOLE_WORK_SIGNS``) also catches the
other forms of the verbs of agreement («збігаються», «відповідають»,
«узгоджуються»), «жоден», a negated action («не використовує», «не містить»,
``does not``), «щонайбільше», «лише» / ``only`` and «обидва» / ``both``, and no
longer reads «відповідає на питання» — an answer that is there — as an agreement
(DD-SP-DY); a ``place`` the author leaves on a text with a sign is stored as
theirs and read as set (``criteria_edit_service.apply_edit``); 16 — what a
student's reply is, the model says (the product owner's decision of
2026-12-27; M-61, 2026-12-28): the kind — a question, an objection, a comment — that the
evaluation, the explanation and the review's section "replies" read is the
topic model's (``reply_topic``), not the student's choice, and the answer to a
reply on the work opens with the phrasebook's sentence on how it was understood
(``verdict_explanation.settle_reply_answers``). No verdict and no score moves.
Inside 16 too, never released before it (M-64, 2026-12-28): the course places
of one material that a remark gives to read are printed under one title
(``review_assembler``); a criterion "fixed" that was "open" on the earlier
attempt is worded by the attempt where its remark was first raised
(``earlier_review.read_run_start_remarks``); and that sentence stands once, the
reply's own, however the model opened its answer, with no space after ``。``.

Not raised by Z-5 (the decision of 2026-12-19), on purpose: the remarks'
states are compared on the same list only, an optional item gets no state, the
reply stage is shown the remark the student answered whatever its state, and
the earlier explanation that cannot be read gives no hints instead of failing
the job — all of it changes what a review says, and the number stayed 14. What
carries the change is the reply stage's new prompt (``v7_with_replies.md``):
its hash moves the version of ``task`` and ``short_task``, and the version of
``project``, which has no reply stage of its own, stays (the precedent of
12b: the version moves by the prompts alone). A review written before Z-5 on
an unchanged project work is still given again as a copy.

The number enters the evaluator's
version (:func:`~course_supporter.homework.evaluator_version.evaluator_version`):
prompts and models the version sees itself, the code only through this number,
so a review written by other code is never given again as a copy of unchanged
work.

Not raised by the rung of the hint (task 12b, 2026-12-03): the rung reaches a
review only through the field ``hint_rung`` of the explanation's request, and
only the new prompts of the text types' explanation read it
(``prompts/review_explanation/v5.md``, ``v5_with_replies.md``). Their hash
enters the version of ``task`` and ``short_task`` alone, so a review of either
written before is never given again as a copy; this number enters the version
of every type, and raising it would change the project's, whose review the
rung does not touch (the operator's condition of 2026-12-03).
"""


class ItemVerdict(BaseModel):
    """The model's verdict on one criterion or one mandatory point.

    Every field is required and none has a default, so the model's JSON
    schema lists them all as required — the form a strict schema on the wire
    (task 09a) asks for. ``quote`` and ``missing`` are both present; the one
    ``verdict`` does not use is ignored (:func:`settle_verdicts`).

    Attributes:
        id: The item as the list names it: ``c3`` or ``c3.p2``.
        verdict: Met or not met.
        quote: For "met" — one line of the work, copied word for word. For
            a project's "not met" — the line of the student's file where its
            problem stands, or ``None`` (chain K5); a text type's prompt asks
            for ``None``.
        missing: For "not met" — one sentence on what is missing, in the
            language of the course.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    verdict: VerdictValue
    quote: str | None
    missing: str | None


class EvaluationAnswer(BaseModel):
    """The model's whole answer: one verdict per item it was asked about.

    A list rather than a mapping keyed by identifier: a strict schema names
    its keys in advance, and these keys are the list's data.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    verdicts: tuple[ItemVerdict, ...]


def judged_items(criteria: Sequence[Criterion]) -> tuple[str, ...]:
    """The items the model gives a verdict on, in the list's order.

    A criterion checked by mandatory points is judged through its points
    alone: its own verdict is the code's (decision 3), so the model is not
    asked for one it could contradict. A ``code_test`` criterion is judged by
    a model verdict while nothing runs code tests — its ``soft_descent``
    (``homework/criteria_form.py``, :class:`CheckMethod`).
    """
    items: list[str] = []
    for criterion in criteria:
        if criterion.check_method is CheckMethod.MANDATORY_POINTS:
            items.extend(point.id for point in criterion.mandatory_points)
        else:
            items.append(criterion.id)
    return tuple(items)


def read_answer(content: str, expected: Collection[str]) -> EvaluationAnswer:
    """Read the model's answer and refuse one the stage cannot use as a whole.

    A schema holds the form, not the content: under a strict schema a model
    still invented a criterion's identifier (``09a-schema/LIVE-SCHEMA-CHECK.md``).
    So the code checks that the answer is JSON of this form and gives one
    verdict on each expected item, no other and none twice — and refuses with
    feedback the router appends to its retry of the whole answer.

    Nothing about a single verdict is refused here. A verdict that cannot
    stand as given is asked about again on its own (:func:`items_to_ask_again`)
    instead of paying for the whole answer once more.

    Args:
        content: The model's response text.
        expected: The items asked about — :func:`judged_items` for the first
            request, the ids of :func:`items_to_ask_again` for the repeat.

    Returns:
        The answer, its verdicts in the model's order.

    Raises:
        StructuralRetryError: The answer is not valid JSON of this form, or an
            expected item is missing, unknown or repeated.

    >>> try:
    ...     read_answer('{"verdicts": []}', ["c1", "c2.p1"])
    ... except StructuralRetryError as refusal:
    ...     print(refusal.feedback)  # doctest: +ELLIPSIS
    verdicts must cover exactly the items asked about: missing ['c1', 'c2.p1'], ...
    """
    try:
        answer = EvaluationAnswer.model_validate_json(content)
    except ValidationError as exc:
        first = exc.errors()[0]
        loc = ".".join(str(part) for part in first.get("loc", ()))
        msg = (
            f"{first.get('msg', 'validation error')} (field: {loc or '<root>'}). "
            "Regenerate the response with valid JSON matching the schema."
        )
        raise StructuralRetryError(msg) from exc

    counts = Counter(item.id for item in answer.verdicts)
    wanted = set(expected)
    missing = sorted(wanted - counts.keys())
    unexpected = sorted(counts.keys() - wanted)
    repeated = sorted(i for i, n in counts.items() if n > 1)
    if missing or unexpected or repeated:
        msg = (
            "verdicts must cover exactly the items asked about: "
            f"missing {missing}, unexpected {unexpected}, repeated {repeated}. "
            f"Regenerate with one verdict for each of {sorted(wanted)} and no "
            "others."
        )
        raise StructuralRetryError(msg)
    return answer


def _given(text: str | None) -> str | None:
    """``text`` without its outer whitespace, or ``None`` when nothing is left."""
    stripped = (text or "").strip()
    return stripped or None


@dataclass(frozen=True, slots=True)
class WorkFile:
    """One file of a submitted work, as the review reads it.

    Attributes:
        name: The archive member's path, or the submitted file's own name.
        text: The file's text as read; the search normalizes it, not the
            caller.
        has_lines: ``False`` for a document (docx, pdf): its lines are an
            artefact of text extraction, not what the student sees, so a quote
            in it is placed by the file alone (``PRE-FLIGHT.md`` 9.3).
    """

    name: str
    text: str
    has_lines: bool


@dataclass(frozen=True, slots=True)
class QuotePlace:
    """Where a quote stands in the work.

    Attributes:
        file: The :attr:`WorkFile.name` of the file it is in.
        lines: Its first and last physical line in that file, from 1 — or
            ``None`` for a file without lines (:attr:`WorkFile.has_lines`).
    """

    file: str
    lines: tuple[int, int] | None


# The comparison of a quote with the work is the blocks' own: one function,
# so "a block has not changed" and "the quote is in the work" never drift
# apart (task 13b, ``homework/work_blocks.py``).
_ignored = ignored
_squeezed = squeezed


class _SearchableFile:
    """One file squeezed for the search, with where each of its lines begins."""

    __slots__ = ("file", "line_starts", "squeezed")

    def __init__(self, file: WorkFile) -> None:
        self.file = file
        kept: list[str] = []
        # line_starts[k] is how many squeezed characters come before line k+1,
        # so a squeezed offset's line is a bisection, with no table per
        # character. NFC never composes across a newline, so normalizing the
        # whole text keeps every newline where it was.
        self.line_starts = [0]
        for char in unicodedata.normalize("NFC", file.text):
            if char == "\n":
                self.line_starts.append(len(kept))
            elif not _ignored(char):
                kept.append(char)
        self.squeezed = "".join(kept)

    def line_of(self, offset: int) -> int:
        """The physical line, from 1, of the squeezed character at ``offset``."""
        return bisect.bisect_right(self.line_starts, offset)

    def lines(self) -> Iterator[tuple[int, int, int]]:
        """Each physical line: its number from 1, and its squeezed span.

        Nothing for a file without lines, whose lines are an artefact of text
        extraction (:attr:`WorkFile.has_lines`), not lines the student wrote.
        """
        if not self.file.has_lines:
            return
        ends = [*self.line_starts[1:], len(self.squeezed)]
        yield from zip(count(1), self.line_starts, ends)

    def whole_line(self, needle: str) -> int | None:
        """The first physical line, from 1, that is ``needle`` and nothing else.

        Both squeezed. ``None`` for an empty needle — a blank line proves
        nothing — and for a file without lines (:meth:`lines`).
        """
        if not needle:
            return None
        for number, start, end in self.lines():
            if end - start == len(needle) and self.squeezed.startswith(needle, start):
                return number
        return None

    def line_holding(self, needle: str) -> int | None:
        """The first physical line, from 1, holding ``needle`` whole or as a piece.

        Both squeezed. ``None`` for an empty needle and for a file without
        lines (:meth:`lines`).
        """
        if not needle:
            return None
        for number, start, end in self.lines():
            if self.squeezed.find(needle, start, end) >= 0:
                return number
        return None

    def place_of(self, needle: str) -> QuotePlace | None:
        """Where the squeezed ``needle`` first stands in this file, or ``None``."""
        if len(needle) < MIN_QUOTE_CHARS:
            line = self.whole_line(needle)
            return None if line is None else QuotePlace(self.file.name, (line, line))
        start = self.squeezed.find(needle)
        if start < 0:
            return None
        if not self.file.has_lines:
            return QuotePlace(file=self.file.name, lines=None)
        first = self.line_of(start)
        last = self.line_of(start + len(needle) - 1)
        return QuotePlace(file=self.file.name, lines=(first, last))

    def place_within(
        self, needle: str, runs: Sequence[tuple[int, int]] | None
    ) -> QuotePlace | None:
        """Where the squeezed ``needle`` first stands inside ``runs`` of lines.

        :meth:`place_of`, kept to the lines of a block (task 13b): a quote
        found elsewhere in the file is not found here. ``runs`` ``None`` — a
        file without lines, one block — is the whole file. Adjacent runs are
        searched as one, so a quote across the boundary of two given blocks
        is found.
        """
        if runs is None or not self.file.has_lines:
            return self.place_of(needle)
        joined = _joined(runs)
        if len(needle) < MIN_QUOTE_CHARS:
            if not needle:
                return None
            for number, start, end in self.lines():
                inside = any(first <= number <= last for first, last in joined)
                if (
                    inside
                    and end - start == len(needle)
                    and self.squeezed.startswith(needle, start)
                ):
                    return QuotePlace(self.file.name, (number, number))
            return None
        count = len(self.line_starts)
        for first, last in joined:
            if first > count:
                continue
            start = self.line_starts[first - 1]
            end = self.line_starts[last] if last < count else len(self.squeezed)
            found = self.squeezed.find(needle, start, end)
            if found >= 0:
                return QuotePlace(
                    self.file.name,
                    (self.line_of(found), self.line_of(found + len(needle) - 1)),
                )
        return None


def _joined(runs: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    """``runs`` sorted, each run that begins where another ends joined to it."""
    joined: list[tuple[int, int]] = []
    for first, last in sorted(runs):
        if joined and first <= joined[-1][1] + 1:
            joined[-1] = (joined[-1][0], max(joined[-1][1], last))
        else:
            joined.append((first, last))
    return joined


class SubmittedWork:
    """A submitted work, searchable for the quotes verdicts stand on.

    Each file is searched on its own, in the order given: a quote never spans
    two files, and the frames and notes the review's prompt puts around the
    files (their names, the list of what was not opened) are not text of the
    work, so a quote of them is not found.

    ``base`` is the author's code the work was built on -- for a project,
    every text file of its base (project chain K3); empty for every other
    type. A quote found in it is the author's, not the student's
    (:meth:`is_from_base`).

    >>> work = SubmittedWork(
    ...     [WorkFile("main.py", "def double(n):\\r\\n    return n * 2\\n", True)]
    ... )
    >>> work.find("return   n*2")
    QuotePlace(file='main.py', lines=(2, 2))
    >>> work.find("n * 2") is None
    True
    >>> SubmittedWork([WorkFile(".gitignore", "*.pyc\\n  .venv/\\n", True)]).find(
    ...     ".venv/"
    ... )
    QuotePlace(file='.gitignore', lines=(2, 2))
    """

    def __init__(
        self, files: Sequence[WorkFile], *, base: Sequence[WorkFile] = ()
    ) -> None:
        self._files = tuple(_SearchableFile(file) for file in files)
        self._base = tuple(_SearchableFile(file) for file in base)
        self._blocks: WorkBlocks | None = None

    @property
    def blocks(self) -> WorkBlocks:
        """The student's files cut into blocks (task 13b), cut once, when asked."""
        if self._blocks is None:
            self._blocks = WorkBlocks(searchable.file for searchable in self._files)
        return self._blocks

    def find_within(self, quote: str, blocks: Sequence[Block]) -> QuotePlace | None:
        """Where ``quote`` first stands inside ``blocks`` of the work, or ``None``.

        The search of :meth:`find`, kept to the blocks' own lines (task 13b):
        the safeguard places a kept quote in the same block it stood in.
        """
        needle = _squeezed(quote)
        by_name = {searchable.file.name: searchable for searchable in self._files}
        runs: dict[str, list[tuple[int, int]] | None] = {}
        for block in blocks:
            name = block.key.file
            if name in runs and runs[name] is None:
                continue
            if block.lines is None:
                runs[name] = None
            else:
                runs[name] = [*(runs.get(name) or []), *block.lines]
        for name, lines in runs.items():
            searchable = by_name.get(name)
            if searchable is None:
                continue
            place = searchable.place_within(needle, lines)
            if place is not None:
                return place
        return None

    def is_from_base(self, quote: str) -> bool:
        """Whether :meth:`find` would find ``quote`` in a file of the base.

        The same search on the author's files: a piece of a line for a quote
        of :data:`MIN_QUOTE_CHARS` or more, a whole line of a file with lines
        for a shorter one. A short quote that is only a piece of a longer
        line of the base is not the base's -- it is in almost any code.

        >>> work = SubmittedWork(
        ...     [WorkFile(".gitignore", "*.pyc\\n.venv/\\n", True)],
        ...     base=[WorkFile("README.md", "Create .venv/ with uv.\\n", True)],
        ... )
        >>> work.is_from_base(".venv/")
        False
        >>> SubmittedWork(
        ...     [], base=[WorkFile(".gitignore", ".venv/\\n", True)]
        ... ).is_from_base(".venv/")
        True
        """
        needle = _squeezed(quote)
        return any(base.place_of(needle) is not None for base in self._base)

    def is_in_a_line(self, quote: str) -> bool:
        """Whether ``quote`` is in a line of the work, whole or as a piece.

        Compared as :meth:`find` compares, but at any length and only inside
        one line of a file with lines: it tells a quote too short to stand
        that IS in the work from one the work does not have.
        """
        needle = _squeezed(quote)
        return any(
            searchable.line_holding(needle) is not None for searchable in self._files
        )

    def find(self, quote: str) -> QuotePlace | None:
        """Where ``quote`` first stands in the work, or ``None``.

        Compared without whitespace, in NFC and without the byte-order mark on
        both sides, so line breaks, indentation, CRLF and a decomposed accent
        do not hide a quote the student did write. A quote with fewer than
        :data:`MIN_QUOTE_CHARS` non-whitespace characters is found only as a
        whole line of a file with lines — compared the same way — and placed
        on that line; anywhere else it is not found.
        """
        needle = _squeezed(quote)
        for searchable in self._files:
            place = searchable.place_of(needle)
            if place is not None:
                return place
        return None


# What the repeated request tells the model about each item: one defect, said
# so that the model can mend it. English, as every instruction to a model is.
_REPEAT_FEEDBACK: Final[Mapping[RepeatReason, str]] = MappingProxyType(
    {
        RepeatReason.NO_QUOTE: "the verdict is 'met' but gives no quote",
        RepeatReason.QUOTE_NOT_ONE_LINE: "the quote spans several lines",
        RepeatReason.QUOTE_TOO_LONG: (
            f"the quote is longer than {MAX_QUOTE_CHARS} characters"
        ),
        RepeatReason.QUOTE_TOO_SHORT: (
            f"the quote has fewer than {MIN_QUOTE_CHARS} characters besides "
            "spaces, too few to show anything"
        ),
        RepeatReason.QUOTE_NOT_FOUND: "the quote is not in the work word for word",
        RepeatReason.QUOTE_FROM_BASE: (
            "the quote is taken from the code the author gave; a quote from "
            "the student's own code is needed"
        ),
        RepeatReason.NO_SENTENCE: (
            "the verdict is 'not_met' but gives no sentence on what is missing"
        ),
    }
)


@dataclass(frozen=True, slots=True)
class RepeatItem:
    """One verdict to ask about again, and why.

    Attributes:
        id: The item, as the list names it.
        reason: What keeps its verdict from standing as given.
    """

    id: str
    reason: RepeatReason

    @property
    def feedback(self) -> str:
        """The reason in words, for the repeated request to put to the model."""
        return _REPEAT_FEEDBACK[self.reason]


def _standing_quote(
    quote: str | None, work: SubmittedWork
) -> QuotePlace | RepeatReason:
    """Where a "met"'s quote stands in the work, or why the "met" does not stand."""
    text = _given(quote)
    if text is None:
        return RepeatReason.NO_QUOTE
    if len(text.splitlines()) > 1:
        return RepeatReason.QUOTE_NOT_ONE_LINE
    if len(unicodedata.normalize("NFC", text)) > MAX_QUOTE_CHARS:
        return RepeatReason.QUOTE_TOO_LONG
    place = work.find(text)
    if place is not None:
        return RepeatReason.QUOTE_FROM_BASE if work.is_from_base(text) else place
    # A short quote the search did not take as a whole line is named as too
    # short: a longer quote is what mends it, not another place to look.
    if len(_squeezed(text)) < MIN_QUOTE_CHARS:
        return RepeatReason.QUOTE_TOO_SHORT
    # Not in the student's files but in the author's -- an unchanged file the
    # review's context shows: the author's code, not a quote made up.
    if work.is_from_base(text):
        return RepeatReason.QUOTE_FROM_BASE
    return RepeatReason.QUOTE_NOT_FOUND


def _repeat_reason(item: ItemVerdict, work: SubmittedWork) -> RepeatReason | None:
    """Why ``item`` cannot stand as given, or ``None`` when it can."""
    if item.verdict is VerdictValue.NOT_MET:
        return RepeatReason.NO_SENTENCE if _given(item.missing) is None else None
    standing = _standing_quote(item.quote, work)
    return standing if isinstance(standing, RepeatReason) else None


def items_to_ask_again(
    answer: EvaluationAnswer, work: SubmittedWork
) -> tuple[RepeatItem, ...]:
    """The verdicts that cannot stand as given, each with its reason.

    A "met" without a quote that stands — none, more than one line, over
    :data:`MAX_QUOTE_CHARS` characters, too short, not in the work or the
    author's (in the project's base) — and a "not met" without a sentence.
    The stage asks once more about these alone, naming each one's reason
    (decision 11, widened to every defect of a single verdict on 2026-10-02);
    every other item keeps its first answer. The field a verdict does not use
    is never a reason.
    """
    return tuple(
        RepeatItem(item.id, reason)
        for item in answer.verdicts
        if (reason := _repeat_reason(item, work)) is not None
    )


class EarlierVerdict(Protocol):
    """What the safeguard reads of a verdict on an earlier submission.

    A stored row (``storage.orm.SubmissionCriterionVerdict``), as
    ``SubmissionVerdictRepository.previous_verdicts`` returns it, has all of
    these.
    """

    @property
    def submission_id(self) -> uuid.UUID: ...

    @property
    def criteria_layer(self) -> str: ...

    @property
    def criteria_source_id(self) -> uuid.UUID: ...

    @property
    def verdict(self) -> str: ...

    @property
    def quote(self) -> str | None: ...


class OriginVerdict(EarlierVerdict, Protocol):
    """What the safeguard reads of the verdict it may keep (task 13b).

    The row ``SubmissionVerdictRepository.origin_verdicts`` returns: where the
    model itself said "met" — with where its quote stood then.
    """

    @property
    def quote_file(self) -> str | None: ...

    @property
    def quote_line_start(self) -> int | None: ...

    @property
    def quote_line_end(self) -> int | None: ...


@dataclass(frozen=True, slots=True)
class SafeguardOrigin:
    """The submission the safeguard may keep an item's "met" from, as read.

    Attributes:
        verdict: The item's row there: the model's own "met", its quote and
            where it stood (``origin_verdicts``).
        work: That submission's work cut into blocks, read as the earlier
            attempt's work is read (``earlier_review.EarlierWorkSource``);
            ``None`` — it could not be read.
    """

    verdict: OriginVerdict
    work: WorkBlocks | None


_NO_ORIGINS: Final[Mapping[str, SafeguardOrigin]] = MappingProxyType({})


class _JudgedMark(NamedTuple):
    """A judged item's id, text and mark, and whether the author set the mark."""

    item_id: str
    text: str
    scope: ItemScope | None
    by_author: bool


def _judged_marks(criteria: Sequence[Criterion]) -> Iterator[_JudgedMark]:
    """Each judged item's mark (:func:`judged_items`'s order)."""
    for criterion in criteria:
        if criterion.check_method is CheckMethod.MANDATORY_POINTS:
            for point in criterion.mandatory_points:
                yield _JudgedMark(
                    point.id, point.text, point.scope, point.scope_by_author is True
                )
        else:
            yield _JudgedMark(
                criterion.id,
                criterion.text,
                criterion.scope,
                criterion.scope_by_author is True,
            )


def _applied(mark: _JudgedMark) -> ItemScope | None:
    """The mark the safeguard applies: the author's as set, a model's netted."""
    return mark.scope if mark.by_author else model_scope(mark.scope, mark.text)


def item_scopes(criteria: Sequence[Criterion]) -> dict[str, ItemScope | None]:
    """What each judged item depends on, by item id (task 13b).

    The mark of the item that gets a verdict
    (:func:`judged_items`): a criterion without mandatory points carries its
    own, each point of one with points its own; ``None`` — a list stored
    without the mark, which the safeguard reads as the whole work. A
    model's ``place`` mark on a text with a sign of the whole work
    (``criteria_form.WHOLE_WORK_SIGNS``) is read as ``work`` — the safety
    net under a model's mark (addendum 3), the same one its mark is stored
    through (``criteria_form.model_scope``). A mark the author set
    (``scope_by_author``, step 3) is read as set.
    """
    return {mark.item_id: _applied(mark) for mark in _judged_marks(criteria)}


def places_read_as_work(criteria: Sequence[Criterion]) -> frozenset[str]:
    """The items marked ``place`` that :func:`item_scopes` reads as ``work``.

    The line of a declined "met" says by it when the net, not the mark, made
    the item one of the whole work, and ``normalize-scope`` writes ``work``
    there (``criteria_scope_marking.scopes_to_normalize``).
    """
    return frozenset(
        mark.item_id
        for mark in _judged_marks(criteria)
        if mark.scope is ItemScope.PLACE and _applied(mark) is ItemScope.WORK
    )


def safeguard_candidates(
    criteria: CriteriaInForce,
    answer: EvaluationAnswer,
    repeat: EvaluationAnswer | None,
    *,
    work: SubmittedWork,
    earlier: Mapping[str, EarlierVerdict],
) -> frozenset[str]:
    """The items the safeguard will be asked about by :func:`settle_verdicts`.

    Those whose settled word is no "met" that stands on its own, and whose
    latest earlier verdict on this list was "met" — the items whose origin
    the stage reads (task 13b), so that a work is read only when it can
    matter. Pure; the same rules as settling, by the same functions.
    """
    first = {item.id: item for item in answer.verdicts}
    again = {item.id: item for item in repeat.verdicts} if repeat is not None else {}
    return frozenset(
        item_id
        for item_id in judged_items(criteria.criteria)
        if item_id in first
        and _stands(_word_to_settle(first[item_id], again.get(item_id), work), work)
        is None
        and _earlier_met(item_id, criteria=criteria, earlier=earlier) is not None
    )


def settle_verdicts(
    criteria: CriteriaInForce,
    answer: EvaluationAnswer,
    repeat: EvaluationAnswer | None,
    *,
    work: SubmittedWork,
    earlier: Mapping[str, EarlierVerdict],
    origins: Mapping[str, SafeguardOrigin] = _NO_ORIGINS,
    place_unmet: bool = False,
    first_call_id: uuid.UUID | None = None,
    repeat_call_id: uuid.UUID | None = None,
) -> tuple[VerdictRecord, ...]:
    """The verdict rows of a submission, from the model's answers.

    For every item, the model's last word: the repeat's for the items it was
    asked about again, the first answer's for the rest — except a "met" whose
    quote was too short but in the work and which the repeat took back,
    settled on that "met" (:func:`_word_to_settle`). Then, item by item:

    1. "met" on a quote that stands (:func:`items_to_ask_again`) — met,
       placed;
    2. otherwise the resubmission safeguard (task 13b): the latest earlier
       verdict on this item, judged against THIS list (identifiers are stable
       within one list only — task 08, decision 21), said "met"; and no block
       of the work the item depends on changed since its ORIGIN — the latest
       earlier submission where the model itself said "met" on it
       (``origins``): for an item of one place (``scope`` ``place``) the
       blocks that held the origin's quote, for an item of the whole work or
       without the mark the whole work (``_kept_by_safeguard``) — met, kept,
       on the origin's quote placed in the same block, with the origin named.
       Not kept for a reason
       (:class:`~course_supporter.criteria_kinds.SafeguardDecline`), the row
       says why, for the log alone (``safeguard_declined``);
    3. otherwise not met — and a "met" whose quote did not stand is flagged
       for the author: unconfirmed; or, when the item falls for a quote of
       the project's base (:func:`_from_base`), ``quote_from_base``.

    The field a verdict does not use is ignored and not stored: the sentence
    of a "met", the quote of a "not met" — unless ``place_unmet`` asks for
    the place of its problem (project chain K5, :func:`_problem_place`): a
    "not met" of step 3 that is neither unconfirmed nor fallen for the base's
    quote then keeps its quote with its file and lines, when the line is in
    the student's files, and none when it is not. A "not met" without a
    sentence is stored without one.

    A criterion checked by mandatory points is then met when all of its
    points are, and unconfirmed when each is met or unconfirmed — after the
    safeguard, so a kept point counts.

    The row of an item asked about again keeps why it was asked
    (:attr:`VerdictRecord.repeat_reason`): ``_repeat_reason`` of its first
    verdict on ``work`` — what :func:`items_to_ask_again` named in the
    repeated request — whatever the repeat settled, a row the safeguard kept
    included. Every other row, and a criterion derived from its points, has
    none. It keeps the model's first word as well
    (:attr:`VerdictRecord.first_model_verdict`), and every row the model
    judged names the call its settled word came from
    (:attr:`VerdictRecord.answered_by_call_id`): the repeat's when
    :func:`_word_to_settle` chose the repeat's word, the first answer's
    otherwise. Traces for the database alone: no rule reads them.

    Args:
        criteria: The list in force the answers were given against.
        answer: The model's first answer, checked by :func:`read_answer`.
        repeat: The answer to the repeated request, or ``None`` when nothing
            was asked again.
        work: The work the answers are about.
        earlier: The latest earlier verdict of each item, by item id
            (``SubmissionVerdictRepository.previous_verdicts``).
        origins: Each item's origin, by item id, with its work as read
            (``SubmissionVerdictRepository.origin_verdicts``); an item
            missing here has none, and nothing is kept for it.
        place_unmet: Keep where a "not met"'s problem stands — the project's
            evaluation, whose prompt asks for that line; ``False`` for every
            other stage, whose rows stay what they were.
        first_call_id: The register row of the call that gave ``answer``;
            ``None`` when none was written.
        repeat_call_id: The register row of the call that gave ``repeat``;
            ``None`` without a repeat or a row.

    Returns:
        One record per criterion and per mandatory point, in the list's
        order: a criterion first, then its points.

    Raises:
        ValueError: The answers do not cover exactly the list's items.
    """
    expected = judged_items(criteria.criteria)
    first = {item.id: item for item in answer.verdicts}
    again = {item.id: item for item in repeat.verdicts} if repeat is not None else {}
    if first.keys() != set(expected) or not again.keys() <= set(expected):
        msg = f"the answers do not cover exactly the items {list(expected)}"
        raise ValueError(msg)
    scopes = item_scopes(criteria.criteria)

    def judged(
        item_id: str, kind: VerdictItemKind, weight: WeightCategory | None
    ) -> VerdictRecord:
        settled = _word_to_settle(first[item_id], again.get(item_id), work)
        retried = item_id in again
        record = _judged(
            settled,
            kind=kind,
            weight=weight,
            retried=retried,
            # The reason the repeated request named: the same pure rule over
            # the same first answer and work that items_to_ask_again read.
            repeat_reason=_repeat_reason(first[item_id], work) if retried else None,
            from_base=_from_base(first[item_id], settled, work),
            criteria=criteria,
            work=work,
            earlier=earlier,
            origin=origins.get(item_id),
            scope=scopes.get(item_id),
            place_unmet=place_unmet,
        )
        # Traces, not rules: added after settling, so they cannot change it.
        return replace(
            record,
            first_model_verdict=first[item_id].verdict if retried else None,
            answered_by_call_id=(
                first_call_id if settled is first[item_id] else repeat_call_id
            ),
        )

    records: list[VerdictRecord] = []
    for criterion in criteria.criteria:
        if criterion.check_method is not CheckMethod.MANDATORY_POINTS:
            records.append(
                judged(criterion.id, VerdictItemKind.CRITERION, criterion.weight)
            )
            continue
        points = [
            judged(point.id, VerdictItemKind.POINT, None)
            for point in criterion.mandatory_points
        ]
        records.append(_from_points(criterion, points))
        records.extend(points)
    return tuple(records)


def _word_to_settle(
    first: ItemVerdict, repeat: ItemVerdict | None, work: SubmittedWork
) -> ItemVerdict:
    """The verdict an item is settled on: the model's last word, but one case.

    A "met" whose quote was too short (:attr:`RepeatReason.QUOTE_TOO_SHORT`)
    and IS in the work — in a line of a file with lines, as a piece
    (:meth:`SubmittedWork.is_in_a_line`) — taken back as "not met" on the
    repeat, is settled on that first "met": so it reads unconfirmed, as a
    "met" whose second quote did not stand either, and not "not met"
    (ratified 2026-11-07). The evidence was in the work and the rule on a
    quote's length refused it: the repeat answered that refusal, not a
    question about the work — in the student's problem 2 a line too short to
    quote at more length was taken back with a sentence on the quote's
    length. That sentence is about the check, not the work, so it is not
    stored, and the explanation, which reads the stored rows, is told the
    state alone, never the check's mechanics.

    A "met" taken back after any other defect of its quote — a short quote
    the work does not have, a quote not in the work, none, of several lines,
    too long — is "not met", as before the decision: the model most likely
    erred the first time (narrowed by the Mentor session, 2026-11-07). Every
    other item is settled on its last word too: a "not met" of the first
    answer stays one, and the repeat's word on a "not met" without a
    sentence stands.
    """
    if repeat is None:
        return first
    took_back = repeat.verdict is VerdictValue.NOT_MET
    too_short_of_the_work = (
        first.verdict is VerdictValue.MET
        and _repeat_reason(first, work) is RepeatReason.QUOTE_TOO_SHORT
        and work.is_in_a_line(first.quote or "")
    )
    return first if took_back and too_short_of_the_work else repeat


def _from_base(first: ItemVerdict, settled: ItemVerdict, work: SubmittedWork) -> bool:
    """Whether the item falls for a quote of the project's base (K3).

    Its last word is a "met" on a quote of the base; or its first "met" stood
    on one and the repeat did not show the student's code either -- took it
    back, or gave a quote the work does not have at all, or none (decision 2
    of project chain K3; answer 1 of the Mentor session on #649). Then the
    row reads "not met" with ``quote_from_base`` — never unconfirmed, which
    would count the author's code for the student. A repeat that answers
    with the student's own code settles as any other: on a quote that
    stands, met; on one of theirs too long or too short, unconfirmed.
    """
    if _repeat_reason(settled, work) is RepeatReason.QUOTE_FROM_BASE:
        return True
    if _repeat_reason(first, work) is not RepeatReason.QUOTE_FROM_BASE:
        return False
    if settled.verdict is VerdictValue.NOT_MET:
        return True
    quote = settled.quote or ""
    return work.find(quote) is None and not work.is_in_a_line(quote)


def _unconfirmed(item: ScoredItem) -> bool:
    """The model said "met" and no line of the work bore it out: unconfirmed.

    Not "not done" — the check could not confirm it. The flag for the author
    is ``quote_not_found`` on a row that reads "not met"; one the safeguard
    kept reads "met" and is met.
    """
    return item.verdict == VerdictValue.NOT_MET and item.quote_not_found


def _from_points(
    criterion: Criterion, points: Sequence[VerdictRecord]
) -> VerdictRecord:
    """The code's verdict on a criterion checked by mandatory points.

    Met when every point is; unconfirmed — "not met" with the author's flag,
    as an unconfirmed point reads — when every point is met or unconfirmed;
    not met otherwise (decision 3; unconfirmed since 2026-11-07). It carries
    ``quote_from_base`` when one of its points does (project chain K3).
    """
    every_met = all(point.verdict is VerdictValue.MET for point in points)
    unconfirmed = not every_met and all(
        point.verdict is VerdictValue.MET or _unconfirmed(point) for point in points
    )
    return VerdictRecord(
        item_id=criterion.id,
        item_kind=VerdictItemKind.CRITERION,
        weight=criterion.weight,
        verdict=VerdictValue.MET if every_met else VerdictValue.NOT_MET,
        model_verdict=None,
        quote_not_found=unconfirmed,
        quote_from_base=any(point.quote_from_base for point in points),
    )


def _judged(
    item: ItemVerdict,
    *,
    kind: VerdictItemKind,
    weight: WeightCategory | None,
    retried: bool,
    repeat_reason: RepeatReason | None,
    from_base: bool,
    criteria: CriteriaInForce,
    work: SubmittedWork,
    earlier: Mapping[str, EarlierVerdict],
    origin: SafeguardOrigin | None,
    scope: ItemScope | None,
    place_unmet: bool,
) -> VerdictRecord:
    """The record of one item the model judged — steps 1 to 3 of settling."""
    said_met = item.verdict is VerdictValue.MET
    # A "met" on the base's quote was found: the author's, not unconfirmed.
    unconfirmed = said_met and not from_base
    quote = _given(item.quote) if said_met else None
    missing = None if said_met else _given(item.missing)
    standing = _stands(item, work)
    if standing is not None:
        return VerdictRecord(
            item_id=item.id,
            item_kind=kind,
            weight=weight,
            verdict=VerdictValue.MET,
            model_verdict=item.verdict,
            quote=quote,
            quote_file=standing.file,
            quote_lines=standing.lines,
            retried=retried,
            repeat_reason=repeat_reason,
        )
    kept = _kept_by_safeguard(
        item.id,
        scope=scope,
        criteria=criteria,
        work=work,
        earlier=earlier,
        origin=origin,
    )
    if isinstance(kept, tuple):
        before, kept_place = kept
        # The row's quote is the one the verdict now stands on — the origin's,
        # found in the same block of this work; the model's own sentence (or
        # its unfound quote's flag) stays beside it as the proposal (KD20).
        return VerdictRecord(
            item_id=item.id,
            item_kind=kind,
            weight=weight,
            verdict=VerdictValue.MET,
            model_verdict=item.verdict,
            quote=before.quote,
            quote_file=kept_place.file,
            quote_lines=kept_place.lines,
            missing=missing,
            retried=retried,
            repeat_reason=repeat_reason,
            quote_not_found=unconfirmed,
            quote_from_base=from_base,
            safeguard_submission_id=before.submission_id,
        )
    # The place of the problem (K5): only for a last word "not met" — never
    # for an unconfirmed "met" or an item fallen for the base's quote, whose
    # quote was failed evidence, not a place.
    place = (
        _problem_place(item.quote, work)
        if place_unmet and not said_met and not from_base
        else None
    )
    return VerdictRecord(
        item_id=item.id,
        item_kind=kind,
        weight=weight,
        verdict=VerdictValue.NOT_MET,
        model_verdict=item.verdict,
        quote=quote if place is None else _given(item.quote),
        quote_file=None if place is None else place.file,
        quote_lines=None if place is None else place.lines,
        missing=missing,
        retried=retried,
        repeat_reason=repeat_reason,
        quote_not_found=unconfirmed,
        quote_from_base=from_base,
        safeguard_declined=kept,
    )


def _stands(item: ItemVerdict, work: SubmittedWork) -> QuotePlace | None:
    """Where a "met"'s quote stands in the work; ``None`` for anything else.

    Step 1 of settling: a "met" on a quote that stands
    (:func:`_standing_quote`) is met on its own. A "not met", or a "met"
    whose quote does not stand, is not — the safeguard's to look at.
    """
    if item.verdict is not VerdictValue.MET:
        return None
    standing = _standing_quote(_given(item.quote), work)
    return standing if isinstance(standing, QuotePlace) else None


def _problem_place(quote: str | None, work: SubmittedWork) -> QuotePlace | None:
    """Where a "not met"'s problem stands in the student's files, or ``None``.

    The model's line, looked for as a "met"'s quote is
    (:meth:`SubmittedWork.find`) — in the student's files alone, never the
    base: an author's line left in a file the student changed is in their
    file, and the problem may be just that it was not changed (K5, decision
    2). A line they do not have — made up, a neighbour's, one a difference
    shows removed, the base's alone — is no place, and costs no repeat: the
    verdict and its sentence stand without one.
    """
    text = _given(quote)
    return None if text is None else work.find(text)


def _earlier_met(
    item_id: str,
    *,
    criteria: CriteriaInForce,
    earlier: Mapping[str, EarlierVerdict],
) -> EarlierVerdict | None:
    """The item's latest earlier verdict, when it was a "met" on THIS list."""
    before = earlier.get(item_id)
    if before is None or before.verdict != VerdictValue.MET or before.quote is None:
        return None
    if (
        before.criteria_layer != criteria.layer
        or before.criteria_source_id != criteria.source_id
    ):
        return None
    return before


def _kept_by_safeguard(
    item_id: str,
    *,
    scope: ItemScope | None,
    criteria: CriteriaInForce,
    work: SubmittedWork,
    earlier: Mapping[str, EarlierVerdict],
    origin: SafeguardOrigin | None,
) -> tuple[OriginVerdict, QuotePlace] | SafeguardDecline | None:
    """Whether the safeguard keeps ``item_id``'s earlier "met" (task 13b).

    The operator's rule of 2026-12-05: an earlier "met" stands only while no
    block of the work the item depends on has changed since the submission
    where the model itself said "met" — its ORIGIN, never a row the safeguard
    kept. Changed — the model judges the item anew, and its answer stands.

    Returns:
        The origin's row and where its quote stands now — kept: in the same
        block, which for an item of one place (``place``) is unchanged, and
        for an item of the whole work (``work``, or ``None`` — no mark) is
        part of a work unchanged as a whole. The reason it is not kept, when
        the latest earlier verdict was a "met" of this list. ``None`` — there
        was no such "met", or its quote is the base's (project chain K3):
        nothing to keep, as before.
    """
    if _earlier_met(item_id, criteria=criteria, earlier=earlier) is None:
        return None
    if origin is None:
        return SafeguardDecline.NO_ORIGIN
    row = origin.verdict
    if (
        row.verdict != VerdictValue.MET
        or row.quote is None
        or row.criteria_layer != criteria.layer
        or row.criteria_source_id != criteria.source_id
    ):
        return SafeguardDecline.NO_ORIGIN
    if work.is_from_base(row.quote):
        return None
    if origin.work is None or row.quote_file is None:
        return SafeguardDecline.ORIGIN_UNREADABLE
    lines = (
        (row.quote_line_start, row.quote_line_end)
        if row.quote_line_start is not None and row.quote_line_end is not None
        else None
    )
    # The origin's work keyed as this one reads it (work_blocks.paired: one
    # file each — the same file, whatever its name). Its blocks by where the
    # quote stood THEN — never by a search for the quote's text, which may
    # stand in another block too.
    origin_work = paired(origin.work, work.blocks)
    then = origin_work.holding(row.quote_file, lines)
    if not then:
        return SafeguardDecline.ORIGIN_UNREADABLE
    now = [work.blocks.get(block.key) for block in then]
    if scope is ItemScope.PLACE:
        if any(
            block is None or block.squeezed != before.squeezed
            for block, before in zip(now, then, strict=True)
        ):
            return SafeguardDecline.BLOCK_CHANGED
    elif not work.blocks.same_work(origin_work):
        return SafeguardDecline.WORK_CHANGED
    present = [block for block in now if block is not None]
    place = work.find_within(row.quote, present) if len(present) == len(then) else None
    if place is None:
        return SafeguardDecline.BLOCK_CHANGED
    return row, place


class ScoredItem(Protocol):
    """What the score and the pass read of a verdict row.

    Both a :class:`VerdictRecord` and a stored row
    (``storage.orm.SubmissionCriterionVerdict``) have these, so the builder of
    the review recounts from what is stored exactly as the stage counted.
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
    def quote_not_found(self) -> bool: ...


def is_credited(item: ScoredItem) -> bool:
    """Whether the score counts ``item`` as met: met, or unconfirmed.

    An unconfirmed item counts as met: the model said "done" and the check
    could not bear it out, which is no evidence the work lacks it — a score
    that took its weight off would read a fault of the check as the
    student's. The Mentor session's own choice of 2026-11-07, beside the
    operator's on the pass (:func:`pass_decision`); undone by dropping
    ``or _unconfirmed(item)`` here alone. The states of the remarks between
    attempts read "credited" by this rule too (:func:`remark_states`, task
    12a), so they move with the score.

    A criterion or a point alike: a point is credited on the same terms.
    """
    return item.verdict == VerdictValue.MET or _unconfirmed(item)


class _Outcome(NamedTuple):
    """One criterion as the score and the pass read it.

    ``credited`` is the score's rule (:func:`is_credited`); ``met`` and
    ``unconfirmed`` are what the pass reads. The two agree today, and stay
    two decisions (:func:`score_percent`, :func:`pass_decision`).
    """

    item_id: str
    weight: WeightCategory
    met: bool
    unconfirmed: bool
    credited: bool


def _criteria_outcomes(items: Iterable[ScoredItem]) -> list[_Outcome]:
    """Each criterion's weight and state; points are left out."""
    outcomes: list[_Outcome] = []
    for item in items:
        if item.item_kind != VerdictItemKind.CRITERION:
            continue
        if item.weight is None:
            msg = f"criterion {item.item_id} has no weight"
            raise ValueError(msg)
        outcomes.append(
            _Outcome(
                item_id=item.item_id,
                weight=WeightCategory(item.weight),
                met=item.verdict == VerdictValue.MET,
                unconfirmed=_unconfirmed(item),
                credited=is_credited(item),
            )
        )
    return outcomes


def score_percent(items: Iterable[ScoredItem]) -> int:
    """The share of the met criteria's weights, in whole percent, rounded down.

    Rounded down so a score never overstates and 100 means everything is met
    — or unconfirmed (:func:`is_credited`) — (``PRE-FLIGHT.md`` 9.10); the
    portal reads 100 as "correct". Points do not count on their own — their
    criterion does.

    A "may" the work does not have — not credited — is in neither the
    numerator nor the denominator (DD-SP-DQ, 2026-11-27); a "may" that is met
    or unconfirmed is in both, a plus. Nothing but such "may" criteria: 100.

    Raises:
        ValueError: There is no criterion among ``items``, or one has no
            weight.

    >>> def criterion(weight, verdict):
    ...     return VerdictRecord(
    ...         "c1", VerdictItemKind.CRITERION, weight, verdict, model_verdict=None
    ...     )
    >>> score_percent(
    ...     [criterion("must", "met"), criterion("should", "not_met"),
    ...      criterion("may", "met")]
    ... )
    66
    >>> score_percent([criterion("must", "met"), criterion("may", "not_met")])
    100
    """
    met = total = 0
    counted = 0
    for outcome in _criteria_outcomes(items):
        counted += 1
        # A "may" the work does not have is outside the score: the assignment
        # invites it, and missing it is no flaw (DD-SP-DQ, 2026-11-27). Met or
        # unconfirmed it is credited — a plus, in the numerator and the
        # denominator alike.
        if outcome.weight is WeightCategory.MAY and not outcome.credited:
            continue
        number = WEIGHT_NUMBERS[outcome.weight]
        total += number
        # Met or unconfirmed: the rule and its reason are is_credited's.
        if outcome.credited:
            met += number
    if counted == 0:
        msg = "verdicts without a criterion have no score"
        raise ValueError(msg)
    # Nothing but "may" criteria the work lacks: everything required is done,
    # for nothing is required.
    return 100 if total == 0 else (100 * met) // total


def is_optional_unmet(weight: str | None, verdict: str) -> bool:
    """Whether a criterion is a "may" the work does not have: no flaw.

    The weight and the verdict as a row stores them, or as the facts of the
    explanation hold them. Such a criterion is outside the score
    (:func:`score_percent`) and gets no remark: the explanation is not told of
    it, the search for places of the course does not look for it, and no place
    of a problem is kept for it. Its verdict row stays "not met"
    (``DD-SP-DQ``, 2026-11-27). An unconfirmed "may" reads "not met" too, so it
    is left out of the remarks as well, though the score still credits it.
    """
    return weight == WeightCategory.MAY and verdict == VerdictValue.NOT_MET


# The product owner's decision of 2026-11-12: the pass of a work judged by a
# criteria list. The control submission of 2026-11-12 showed a "must" the
# model put on its own list blocking the pass where the model misjudged it.
# The decision of 2026-11-17: the author who corrected one word keeps the
# whole list as their own, the model's "must" marks with it — the control
# submission of 2026-11-16 failed on one. Only the "must" criteria the author
# made mandatory themselves (``must_by_author``) make the pass strict.
PASS_THRESHOLD_AUTHOR_MUSTS: Final = 70
"""The score a work needs when the author made a "must" mandatory and each is met.

The author marked those "must" criteria themselves
(``PUT /documents/{id}/criteria/override``, ``must_by_author``), so they
decide the pass with this threshold beside them.
"""

PASS_THRESHOLD_NO_AUTHOR_MUSTS: Final = 80
"""The score a work needs when no "must" of the author's own stands behind the list.

The model's list, or the author's with no "must" they marked themselves: a
"must" the model put — kept by the author or not — is judged, shown and
weighed in the score, but does not block the pass alone.
"""


@dataclass(frozen=True, slots=True)
class PassDecision:
    """A work's pass, and the branch of the rule that decided it.

    Attributes:
        passed: Whether the work is passed.
        basis: The branch (:data:`~course_supporter.models.review_structure.PassBasis`):
            the review prints its phrase.
        score: :func:`score_percent` of the same rows.
        threshold: The threshold of the branch.
    """

    passed: bool
    basis: PassBasis
    score: int
    threshold: int


def pass_decision(
    items: Iterable[ScoredItem],
    *,
    layer: CriteriaLayer,
    author_musts: Collection[str],
) -> PassDecision:
    """The pass of a work judged by a criteria list, and why (2026-11-12, 2026-11-17).

    * The AUTHOR's list with at least one "must" the author made mandatory
      themselves (``author_musts``): passed when each of them is met or
      unconfirmed AND the score is :data:`PASS_THRESHOLD_AUTHOR_MUSTS` or more.
    * Otherwise — the MODEL's list, or the author's with no "must" of their
      own: passed when the score is :data:`PASS_THRESHOLD_NO_AUTHOR_MUSTS` or
      more. A "must" outside ``author_musts`` — the model's, or one the author
      kept from it — still counts in the score by its weight and is shown met
      or not met, but does not block the pass on its own, in either branch.

    An unconfirmed "must" does not fail the work (the operator's decision of
    2026-11-07): the model said "done", and that no line of the work could
    bear it out is the check's limit, not the student's fault. The author
    sees the flag on its row.

    Args:
        items: The verdict rows, criteria and points alike.
        layer: Whose list the rows were judged against — the address the rows
            carry (``homework/judged_list.py``, ``judged_layer``).
        author_musts: The ids of the criteria of that list the author made
            mandatory themselves — ``must_by_author``
            (``criteria_form.author_musts``); empty for the model's list and
            for an edit stored before the mark.

    Raises:
        ValueError: See :func:`score_percent`; or an id of ``author_musts``
            is not a "must" criterion among the rows — they were not judged
            against the list it was read from.

    >>> def criterion(cid, weight, verdict):
    ...     return VerdictRecord(
    ...         cid, VerdictItemKind.CRITERION, weight, verdict, model_verdict=None
    ...     )
    >>> rows = [criterion("c1", "must", "not_met"),
    ...         *(criterion(f"c{n}", "should", "met") for n in range(2, 8))]
    >>> pass_decision(rows, layer=CriteriaLayer.AUTHOR, author_musts={"c1"})
    PassDecision(passed=False, basis='author_musts_unmet', score=80, threshold=70)
    >>> pass_decision(rows, layer=CriteriaLayer.AUTHOR, author_musts=()).basis
    'no_author_musts_passed'
    """
    rows = list(items)
    score = score_percent(rows)
    outcomes = _criteria_outcomes(rows)
    strangers = sorted(
        set(author_musts)
        - {o.item_id for o in outcomes if o.weight is WeightCategory.MUST}
    )
    if strangers:
        msg = f"the author's own musts {strangers} are not 'must' criteria of the rows"
        raise ValueError(msg)
    required = [
        outcome
        for outcome in outcomes
        if layer is CriteriaLayer.AUTHOR and outcome.item_id in author_musts
    ]
    if required:
        threshold = PASS_THRESHOLD_AUTHOR_MUSTS
        if not all(outcome.met or outcome.unconfirmed for outcome in required):
            return PassDecision(False, "author_musts_unmet", score, threshold)
        if score < threshold:
            return PassDecision(False, "author_musts_below_threshold", score, threshold)
        return PassDecision(True, "author_musts_met", score, threshold)
    threshold = PASS_THRESHOLD_NO_AUTHOR_MUSTS
    if score < threshold:
        return PassDecision(False, "no_author_musts_failed", score, threshold)
    return PassDecision(True, "no_author_musts_passed", score, threshold)


def is_passed(
    items: Iterable[ScoredItem],
    *,
    layer: CriteriaLayer,
    author_musts: Collection[str],
) -> bool:
    """Whether the work is passed: :func:`pass_decision`, its answer alone.

    Every place that counts the pass of a criteria list — the explanation's
    facts, the review's builder, a recount from the stored rows — counts it
    here; the webhook and the portal read the verdict the builder stored.
    """
    return pass_decision(items, layer=layer, author_musts=author_musts).passed


# The table of the product owner's decision of 2026-11-16, row for row: by
# (credited on the earlier attempt — None when it had no such item or there is
# none to compare with — and credited now), the item's state.
_STATES: Final[Mapping[tuple[bool | None, bool], RemarkState | None]] = (
    MappingProxyType(
        {
            (None, False): RemarkState.NEW,
            (None, True): None,
            (False, False): RemarkState.OPEN,
            (False, True): RemarkState.FIXED,
            (True, False): RemarkState.BROKEN,
            (True, True): None,
        }
    )
)


def credited_items(rows: Iterable[ScoredItem]) -> dict[str, bool]:
    """By item id, whether each row is credited (:func:`is_credited`).

    What :func:`remark_states` reads of the earlier attempt's rows: criteria
    and points alike. A "may" the work did not have is not here
    (:func:`is_optional_unmet`): it got no remark, so the earlier attempt said
    nothing about it that a later one could fix (Z-5, 2026-12-19).
    """
    return {
        row.item_id: is_credited(row)
        for row in rows
        if not is_optional_unmet(row.weight, row.verdict)
    }


def remark_states(
    earlier: Mapping[str, bool] | None, rows: Iterable[ScoredItem]
) -> dict[str, RemarkState | None]:
    """The state of each item of ``rows`` since the earlier attempt (task 12a).

    Items are matched by their id — within ONE list. An item id names an item
    in the list it was judged against and nowhere else (task 08, decision 21:
    identifiers are stable within one list, not across lists), so ``earlier``
    holds the rows of the earlier attempt that were judged against THIS list
    (:func:`with_remark_states` picks them by the list's address); an item
    the list did not have then is new (Z-5, 2026-12-19).

    A "may" the work does not have is outside the score and gets no remark
    (:func:`is_optional_unmet`), so it has no state: not "new", "open" or
    "broken" now — and, with :func:`credited_items` leaving it out of
    ``earlier``, not "fixed" when a later attempt does have it.

    Args:
        earlier: By item id, whether the earlier attempt credited it
            (:func:`credited_items`); ``None`` when there is nothing to
            compare with — a first attempt, or none earlier at the same
            version of the task.
        rows: The submission's verdict rows, criteria and points alike.

    Returns:
        By the item id of each row, its state, or ``None`` when it has none.
        An item only the earlier attempt had has no row now and is not here.

    >>> def row(item_id, verdict):
    ...     return VerdictRecord(
    ...         item_id, VerdictItemKind.CRITERION, "should", verdict, verdict
    ...     )
    >>> remark_states(
    ...     {"c1": False, "c2": True, "c3": False},
    ...     [row("c1", "not_met"), row("c2", "not_met"), row("c3", "met"),
    ...      row("c4", "not_met")],
    ... )  # doctest: +NORMALIZE_WHITESPACE
    {'c1': <RemarkState.OPEN: 'open'>, 'c2': <RemarkState.BROKEN: 'broken'>,
     'c3': <RemarkState.FIXED: 'fixed'>, 'c4': <RemarkState.NEW: 'new'>}
    """
    return {
        row.item_id: (
            None
            if is_optional_unmet(row.weight, row.verdict)
            else _STATES[
                (
                    None if earlier is None else earlier.get(row.item_id),
                    is_credited(row),
                )
            ]
        )
        for row in rows
    }


class EarlierRow(ScoredItem, Protocol):
    """What :func:`with_remark_states` reads of a row of the earlier attempt.

    A stored row (``storage.orm.SubmissionCriterionVerdict``) has both: the
    address of the list it was judged against.
    """

    @property
    def criteria_layer(self) -> str: ...

    @property
    def criteria_source_id(self) -> uuid.UUID: ...


def with_remark_states(
    records: Sequence[VerdictRecord],
    earlier: Iterable[EarlierRow] | None,
    *,
    criteria_layer: CriteriaLayer,
    criteria_source_id: uuid.UUID,
) -> tuple[VerdictRecord, ...]:
    """The records to store, each with its remark's state (task 12a).

    What the evaluation stage writes: the states of :func:`remark_states`
    against the earlier attempt's rows
    (``SubmissionVerdictRepository.earlier_attempt``), put on the records it
    settled — after the settling, so a state cannot change a verdict. The
    same settled records against the same earlier rows give the same states,
    so a stage run again writes them again as they were.

    Only the earlier rows judged against the SAME list count: the same layer
    and the same row, the address a verdict names its criterion by. A list
    composed anew for the model under the same version of the task, or the
    author's edit, is another list whose ``c1`` need not be the earlier ``c1``;
    against it every item the earlier attempt had is as good as absent, and
    what it does not credit is new (Z-5, 2026-12-19).

    Args:
        records: The settled records (:func:`settle_verdicts`).
        earlier: The earlier attempt's rows; ``None`` when there is nothing
            to compare with.
        criteria_layer: The list the records were judged against — its layer…
        criteria_source_id: …and its row: the list's address.
    """
    on_this_list = (
        None
        if earlier is None
        else [
            row
            for row in earlier
            if row.criteria_layer == criteria_layer
            and row.criteria_source_id == criteria_source_id
        ]
    )
    states = remark_states(
        None if on_this_list is None else credited_items(on_this_list), records
    )
    return tuple(
        replace(record, remark_state=states[record.item_id]) for record in records
    )


MAX_HINT_RUNG: Final = 3
"""The top rung of a hint (task 12b): what is wrong, the place and the
construct, and one short example on another case. A remark that stays open
there stays on it, coming at the criterion from another side each time."""


class RungRow(Protocol):
    """What :func:`with_hint_rungs` reads of a row of the earlier attempt.

    A stored row (``storage.orm.SubmissionCriterionVerdict``) has both.
    """

    @property
    def item_id(self) -> str: ...

    @property
    def hint_rung(self) -> int | None: ...


class ReplyMark(Protocol):
    """What :func:`replied_on_topic` reads of a comment under a remark.

    A stored comment (``storage.remark_comment_repository.CommentRecord``)
    has both. Only a student's reply carries a topic — the reply screen's
    verdict; the Mentor's answer, and a reply the screen could not judge, have
    none.
    """

    @property
    def item_id(self) -> str: ...

    @property
    def topic(self) -> CommentTopic | None: ...


def replied_on_topic(replies: Iterable[ReplyMark]) -> frozenset[str]:
    """The criteria under whose remark a reply on the topic stands (task 12b).

    The R of :func:`hint_rung`: a reply under a point's remark (``c3.p2``)
    counts for its criterion (``c3``). Only ``on_topic`` counts — a hostile
    reply, one off the topic and one not judged give nothing — and the kind
    (a question, an objection, a comment) does not matter. A set: many
    replies under one criterion give it R once.

    >>> from types import SimpleNamespace as Reply
    >>> sorted(replied_on_topic([
    ...     Reply(item_id="c1", topic=CommentTopic.ON_TOPIC),
    ...     Reply(item_id="c1", topic=CommentTopic.ON_TOPIC),
    ...     Reply(item_id="c2.p1", topic=CommentTopic.ON_TOPIC),
    ...     Reply(item_id="c3", topic=CommentTopic.HOSTILE),
    ...     Reply(item_id="c4", topic=CommentTopic.OFF_TOPIC),
    ...     Reply(item_id="c5", topic=None),
    ... ]))
    ['c1', 'c2']
    """
    return frozenset(
        reply.item_id.partition(".")[0]
        for reply in replies
        if reply.topic == CommentTopic.ON_TOPIC
    )


def hint_rung(
    state: RemarkState | None,
    *,
    earlier: int | None,
    highest: int | None,
    replied: bool,
) -> int | None:
    """The rung of one criterion's hint (task 12b; see the module for the rule).

    Args:
        state: The criterion's remark state now (:func:`remark_states`).
        earlier: Its rung on the earlier attempt's row — what "open" climbs
            from; ``None`` — that row has none (written before the rung), read
            as 1.
        highest: The highest rung it reached on the earlier attempts at the
            same version of the task against the same list — what "broken"
            continues from; ``None`` — none, read as 1.
        replied: The student wrote a reply on the topic under its remark
            after the earlier attempt's review (:func:`replied_on_topic`).

    Returns:
        1, 2 or 3; ``None`` for a credited criterion — "fixed", or no state.

    >>> hint_rung(RemarkState.NEW, earlier=None, highest=None, replied=False)
    1
    >>> hint_rung(RemarkState.OPEN, earlier=1, highest=None, replied=False)
    2
    >>> hint_rung(RemarkState.OPEN, earlier=1, highest=None, replied=True)
    3
    >>> hint_rung(RemarkState.OPEN, earlier=3, highest=3, replied=True)
    3
    >>> hint_rung(RemarkState.BROKEN, earlier=None, highest=2, replied=True)
    2
    >>> hint_rung(RemarkState.FIXED, earlier=2, highest=2, replied=True) is None
    True
    """
    if state is RemarkState.NEW:
        return 1
    if state is RemarkState.OPEN:
        start = 1 if earlier is None else earlier
        return min(MAX_HINT_RUNG, start + 1 + (1 if replied else 0))
    if state is RemarkState.BROKEN:
        return max(1, 1 if highest is None else highest)
    return None


def with_hint_rungs(
    records: Sequence[VerdictRecord],
    *,
    earlier: Iterable[RungRow] | None,
    highest: Mapping[str, int],
    replies: Iterable[ReplyMark],
) -> tuple[VerdictRecord, ...]:
    """The records to store, each criterion with its hint's rung (task 12b).

    What the evaluation stage of a ``task`` or a ``short_task`` writes, after
    :func:`with_remark_states`: :func:`hint_rung` of each criterion's state,
    put on its record. A point's record gets none, nor does a credited
    criterion's, nor a "may" the work does not have
    (:func:`is_optional_unmet`): it is outside the score and gets no remark —
    the same rule the explanation and the review read. The same records
    against the same earlier rows, rungs and replies give the same rungs, so
    a stage run again writes them again as they were.

    Args:
        records: The records with their states (:func:`with_remark_states`).
        earlier: The earlier attempt's rows
            (``SubmissionVerdictRepository.earlier_attempt``) — the attempt
            the states were counted against; ``None`` when there is none.
        highest: By criterion id, the highest rung of the earlier attempts at
            the same version against the same list
            (``SubmissionVerdictRepository.highest_hint_rungs``).
        replies: The comments written under the remarks of the earlier
            attempt's review after it and before this attempt; only those on
            the topic count (:func:`replied_on_topic`).
    """
    before = {} if earlier is None else {row.item_id: row.hint_rung for row in earlier}
    replied = replied_on_topic(replies)

    def rung(record: VerdictRecord) -> int | None:
        if record.item_kind is not VerdictItemKind.CRITERION:
            return None
        if is_optional_unmet(record.weight, record.verdict):
            return None
        return hint_rung(
            record.remark_state,
            earlier=before.get(record.item_id),
            highest=highest.get(record.item_id),
            replied=record.item_id in replied,
        )

    return tuple(replace(record, hint_rung=rung(record)) for record in records)
