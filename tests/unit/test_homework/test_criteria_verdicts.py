"""Unit tests for the verdicts on criteria (mentor-rebuild task 09b, K2).

Pure functions, no session and no model. Locks of ``TASK.md`` section 5 held
here: 1 (the score against a count by hand), 2 (passed ⇔ every "must"), 3 (a
criterion with points ⇔ every point), the pure part of 4 (a quote the work does
not have gives no "met"), the pure part of 5 (the safeguard, within one list
only), 9 (the same input, the same result), and the item-level repeat ratified
2026-10-02 (a defect of one verdict repeats that verdict alone, never the whole
answer; the field a verdict does not use is ignored). Every score below is counted by
hand in the comment beside it.
"""

from __future__ import annotations

import doctest
import json
import unicodedata
import uuid
from dataclasses import dataclass, replace
from typing import Any

import pytest
from tests._helpers.safeguard_origins import origin_of, unchanged_origins

from course_supporter.criteria_kinds import (
    CriteriaLayer,
    RepeatReason,
    SafeguardDecline,
    VerdictItemKind,
    VerdictValue,
    WeightCategory,
)
from course_supporter.homework import criteria_verdicts
from course_supporter.homework.criteria_form import Criterion
from course_supporter.homework.criteria_list_service import CriteriaInForce
from course_supporter.homework.criteria_verdicts import (
    MAX_QUOTE_CHARS,
    MIN_QUOTE_CHARS,
    EvaluationAnswer,
    PassDecision,
    QuotePlace,
    RepeatItem,
    SafeguardOrigin,
    SubmittedWork,
    WorkFile,
    is_passed,
    items_to_ask_again,
    judged_items,
    pass_decision,
    read_answer,
    score_percent,
    settle_verdicts,
)
from course_supporter.llm.error_categories import StructuralRetryError
from course_supporter.storage.orm import SubmissionCriterionVerdict
from course_supporter.storage.submission_verdict_repository import VerdictRecord

MET = VerdictValue.MET
AUTHOR = CriteriaLayer.AUTHOR
"""The author's list: with :func:`_own_musts`, the strict branch of the pass rule."""
NOT_MET = VerdictValue.NOT_MET


def _own_musts(rows: Any) -> frozenset[str]:
    """Every "must" criterion of ``rows`` — as one the author marked themselves.

    The pass these locks check is the strict branch, whose "must" criteria
    are the author's own (``must_by_author``, 2026-11-17); the rule itself,
    the author's own beside the kept ones, is ``test_pass_rule.py``'s.
    """
    return frozenset(
        row.item_id
        for row in rows
        if row.item_kind == VerdictItemKind.CRITERION
        and row.weight == WeightCategory.MUST
    )


_BOM = chr(0xFEFF)
_NBSP = chr(0xA0)

_LIST_ID = uuid.UUID("01999999-0000-7000-8000-000000000001")
_OTHER_LIST_ID = uuid.UUID("01999999-0000-7000-8000-000000000002")
_EARLIER_SUBMISSION = uuid.UUID("01999999-0000-7000-8000-0000000000e1")


def _criterion(
    cid: str, weight: str, points: int = 0, *, method: str | None = None
) -> Criterion:
    check = method or ("mandatory_points" if points else "model_verdict")
    return Criterion.model_validate(
        {
            "id": cid,
            "text": f"Criterion {cid}",
            "evidence": f"What shows {cid}",
            "weight": weight,
            "check_method": check,
            "soft_descent": check == "code_test",
            "concepts": [],
            "mandatory_points": [
                {"id": f"{cid}.p{n}", "text": f"Point {n} of {cid}"}
                for n in range(1, points + 1)
            ],
        }
    )


def _in_force(
    *criteria: Criterion,
    layer: CriteriaLayer = CriteriaLayer.MODEL,
    source_id: uuid.UUID = _LIST_ID,
) -> CriteriaInForce:
    return CriteriaInForce(criteria=criteria, layer=layer, source_id=source_id)


# The list most tests judge against. Weights: c1 3, c2 3, c3 2, c4 1, c5 2 —
# 11 in all. c2 and c5 are checked by mandatory points.
_LIST = _in_force(
    _criterion("c1", "must"),
    _criterion("c2", "must", points=2),
    _criterion("c3", "should"),
    _criterion("c4", "may"),
    _criterion("c5", "should", points=3),
)

_SOLUTION = (
    "def fibonacci(n):\n"  # 1
    "    if n < 2:\n"  # 2
    "        return n\n"  # 3
    "    return fibonacci(n - 1) + fibonacci(n - 2)\n"  # 4
    "\n"  # 5
    "\n"  # 6
    "def test_fibonacci():\n"  # 7
    "    assert fibonacci(10) == 55\n"  # 8
)
_WORK = SubmittedWork([WorkFile("fibonacci.py", _SOLUTION, has_lines=True)])

_ABSENT = "return memo[n]"  # a quote the work does not have
# A comment line longer than a quote may be.
_LONG_LINE = "# " + "x" * MAX_QUOTE_CHARS
# A piece of line 2 ("if n < 2:"), five characters besides spaces: too short
# to count, and not a whole line, so the whole-line rule does not take it.
_SHORT = "if n < 2"


def _met(item: str, quote: str) -> dict[str, Any]:
    return {"id": item, "verdict": "met", "quote": quote, "missing": None}


def _not_met(item: str, missing: str = "The work does not do this.") -> dict[str, Any]:
    return {"id": item, "verdict": "not_met", "quote": None, "missing": missing}


def _content(*verdicts: dict[str, Any]) -> str:
    return json.dumps({"verdicts": list(verdicts)})


def _answer(*verdicts: dict[str, Any]) -> EvaluationAnswer:
    """An answer as the stage gets it: read and checked by :func:`read_answer`."""
    return read_answer(_content(*verdicts), [v["id"] for v in verdicts])


def _settle(
    answer: EvaluationAnswer,
    repeat: EvaluationAnswer | None = None,
    *,
    criteria: CriteriaInForce = _LIST,
    work: SubmittedWork = _WORK,
    earlier: dict[str, Any] | None = None,
    origins: dict[str, SafeguardOrigin] | None = None,
) -> dict[str, VerdictRecord]:
    """Settled rows by item id. Without ``origins``, each earlier row is its
    own origin, of a work the same as ``work`` (``unchanged_origins``)."""
    earlier = earlier or {}
    records = settle_verdicts(
        criteria,
        answer,
        repeat,
        work=work,
        earlier=earlier,
        origins=unchanged_origins(earlier, work) if origins is None else origins,
    )
    return {record.item_id: record for record in records}


# Case A: c1 met (3); c2 not met — one of its two points is not (0); c3 met
# (2); c4 not met — a "may" the work lacks, outside the score; c5 met — all
# three points are (2).
_CASE_A = _answer(
    _met("c1", "def fibonacci(n):"),
    _met("c2.p1", "return fibonacci(n - 1)"),
    _not_met("c2.p2"),
    _met("c3", "assert fibonacci(10) == 55"),
    _not_met("c4"),
    _met("c5.p1", "def test_fibonacci():"),
    _met("c5.p2", "fibonacci(n - 2)"),
    _met("c5.p3", "def fibonacci(n):"),
)

# Case B: both "must" met (3 + 3), nothing else — c5 lost one point; c4, a
# "may" not met, is outside the score.
_CASE_B = _answer(
    _met("c1", "def fibonacci(n):"),
    _met("c2.p1", "return fibonacci(n - 1)"),
    _met("c2.p2", "fibonacci(n - 2)"),
    _not_met("c3"),
    _not_met("c4"),
    _met("c5.p1", "def test_fibonacci():"),
    _not_met("c5.p2"),
    _met("c5.p3", "def fibonacci(n):"),
)

# Case C: everything met but c1, a "must": 3 + 2 + 1 + 2.
_CASE_C = _answer(
    _not_met("c1"),
    _met("c2.p1", "return fibonacci(n - 1)"),
    _met("c2.p2", "fibonacci(n - 2)"),
    _met("c3", "assert fibonacci(10) == 55"),
    _met("c4", "return fibonacci(n - 1)"),
    _met("c5.p1", "def test_fibonacci():"),
    _met("c5.p2", "fibonacci(n - 2)"),
    _met("c5.p3", "def fibonacci(n):"),
)

_ALL_MET = _answer(
    _met("c1", "def fibonacci(n):"),
    _met("c2.p1", "return fibonacci(n - 1)"),
    _met("c2.p2", "fibonacci(n - 2)"),
    _met("c3", "assert fibonacci(10) == 55"),
    _met("c4", "return fibonacci(n - 1)"),
    _met("c5.p1", "def test_fibonacci():"),
    _met("c5.p2", "fibonacci(n - 2)"),
    _met("c5.p3", "def fibonacci(n):"),
)

_NONE_MET = _answer(
    *(_not_met(item) for item in ("c1", "c2.p1", "c2.p2", "c3", "c4")),
    *(_not_met(item) for item in ("c5.p1", "c5.p2", "c5.p3")),
)


def _records(answer: EvaluationAnswer) -> tuple[VerdictRecord, ...]:
    return settle_verdicts(_LIST, answer, None, work=_WORK, earlier={})


class TestScore:
    """Lock 1: the score is the share of weights, counted by hand."""

    def test_case_a(self) -> None:
        # 3 + 2 + 2 = 7 of 3 + 3 + 2 + 2 = 10 (c4, a "may" not met, is not in
        # the sum) -> 70. Before DD-SP-DQ (2026-11-27): 7 of 11 -> 63.
        assert score_percent(_records(_CASE_A)) == 70

    def test_case_b(self) -> None:
        # 3 + 3 = 6 of 10 (c4 is not in the sum) -> 60. Before DD-SP-DQ: 6 of
        # 11 -> 54.
        assert score_percent(_records(_CASE_B)) == 60

    def test_case_c(self) -> None:
        # 3 + 2 + 1 + 2 = 8 of 11 -> 800 // 11 = 72 (72.7: to the nearest, 73).
        assert score_percent(_records(_CASE_C)) == 72

    def test_everything_met_is_100(self) -> None:
        assert score_percent(_records(_ALL_MET)) == 100

    def test_nothing_met_is_0(self) -> None:
        assert score_percent(_records(_NONE_MET)) == 0

    def test_a_met_may_among_heavy_weights_reads_0(self) -> None:
        # 1 of 34 * 3 + 1 = 103 -> 100 // 103 = 0 (PRE-FLIGHT.md 9.10).
        criteria = _in_force(
            *(_criterion(f"c{n}", "must") for n in range(1, 35)),
            _criterion("c35", "may"),
        )
        answer = _answer(
            *(_not_met(f"c{n}") for n in range(1, 35)),
            _met("c35", "def fibonacci(n):"),
        )
        records = settle_verdicts(criteria, answer, None, work=_WORK, earlier={})
        assert score_percent(records) == 0

    def test_a_may_not_met_is_outside_the_denominator(self) -> None:
        # DD-SP-DQ (2026-11-27): 3 (c1) + 2 (c2) of 5 -> 100, not 5 of 6 -> 83.
        criteria = _in_force(
            _criterion("c1", "must"),
            _criterion("c2", "should"),
            _criterion("c3", "may"),
        )
        answer = _answer(
            _met("c1", "def fibonacci(n):"),
            _met("c2", "return fibonacci(n - 1)"),
            _not_met("c3"),
        )
        records = settle_verdicts(criteria, answer, None, work=_WORK, earlier={})
        assert {r.item_id: r.verdict for r in records}["c3"] == NOT_MET
        assert score_percent(records) == 100

    def test_a_may_met_is_in_the_numerator_and_the_denominator(self) -> None:
        # 3 (c1, met) + 1 (c3, met) of 3 + 2 + 1 = 6 -> 66: the "should" not
        # met still costs, and the "may" met is a plus, in both sums.
        criteria = _in_force(
            _criterion("c1", "must"),
            _criterion("c2", "should"),
            _criterion("c3", "may"),
        )
        answer = _answer(
            _met("c1", "def fibonacci(n):"),
            _not_met("c2"),
            _met("c3", "assert fibonacci(10) == 55"),
        )
        records = settle_verdicts(criteria, answer, None, work=_WORK, earlier={})
        assert score_percent(records) == 66

    def test_a_may_met_beside_a_may_not_met_counts_only_the_met_one(self) -> None:
        # 3 + 1 of 3 + 2 + 1 = 6 (the second "may" is outside) -> 100 * 4 // 6.
        criteria = _in_force(
            _criterion("c1", "must"),
            _criterion("c2", "should"),
            _criterion("c3", "may"),
            _criterion("c4", "may"),
        )
        answer = _answer(
            _met("c1", "def fibonacci(n):"),
            _not_met("c2"),
            _met("c3", "assert fibonacci(10) == 55"),
            _not_met("c4"),
        )
        records = settle_verdicts(criteria, answer, None, work=_WORK, earlier={})
        assert score_percent(records) == 66

    def test_an_unconfirmed_may_is_credited_as_before(self) -> None:
        # The model said "met" and no line bore it out: unconfirmed, credited
        # (is_credited) — in the numerator and the denominator, as it was.
        # 3 (c1) + 1 (c3, unconfirmed) of 3 + 2 + 1 = 6 -> 66.
        criteria = _in_force(
            _criterion("c1", "must"),
            _criterion("c2", "should"),
            _criterion("c3", "may"),
        )
        first = _answer(
            _met("c1", "def fibonacci(n):"),
            _not_met("c2"),
            _met("c3", _SHORT),
        )
        repeat = _answer(_not_met("c3", "The quote is too short."))
        records = settle_verdicts(criteria, first, repeat, work=_WORK, earlier={})
        settled = {r.item_id: r for r in records}
        assert (settled["c3"].verdict, settled["c3"].quote_not_found) == (NOT_MET, True)
        assert score_percent(records) == 66

    def test_nothing_but_a_may_not_met_has_nothing_to_divide_by(self) -> None:
        # Everything required is done, for nothing is required: 100.
        criteria = _in_force(_criterion("c1", "may"), _criterion("c2", "may"))
        answer = _answer(_not_met("c1"), _not_met("c2"))
        records = settle_verdicts(criteria, answer, None, work=_WORK, earlier={})
        assert score_percent(records) == 100

    def test_a_must_met_beside_a_may_not_met_is_100(self) -> None:
        # The doctest's case, through the rows: [must met, may not_met].
        criteria = _in_force(_criterion("c1", "must"), _criterion("c2", "may"))
        answer = _answer(_met("c1", "def fibonacci(n):"), _not_met("c2"))
        records = settle_verdicts(criteria, answer, None, work=_WORK, earlier={})
        assert score_percent(records) == 100

    def test_the_rows_of_a_may_not_met_are_stored_as_they_were(self) -> None:
        # The author's screen shows the fact: the row stays "not met".
        criteria = _in_force(_criterion("c1", "must"), _criterion("c2", "may"))
        answer = _answer(_met("c1", "def fibonacci(n):"), _not_met("c2"))
        records = settle_verdicts(criteria, answer, None, work=_WORK, earlier={})
        row = {r.item_id: r for r in records}["c2"]
        assert (row.verdict, row.weight, row.quote_not_found) == (
            NOT_MET,
            WeightCategory.MAY,
            False,
        )

    def test_a_may_by_points_not_met_is_outside_too(self) -> None:
        criteria = _in_force(
            _criterion("c1", "must"), _criterion("c2", "may", points=2)
        )
        answer = _answer(
            _met("c1", "def fibonacci(n):"),
            _met("c2.p1", "return fibonacci(n - 1)"),
            _not_met("c2.p2"),
        )
        records = settle_verdicts(criteria, answer, None, work=_WORK, earlier={})
        assert {r.item_id: r.verdict for r in records}["c2"] == NOT_MET
        assert score_percent(records) == 100

    def test_points_count_only_through_their_criterion(self) -> None:
        # c2 has one of two points met and counts 0, not half of 3.
        records = _records(_CASE_A)
        assert {
            r.item_id: r.verdict for r in records if r.item_id.startswith("c2")
        } == {
            "c2": NOT_MET,
            "c2.p1": MET,
            "c2.p2": NOT_MET,
        }
        assert score_percent(records) == 70

    def test_stored_rows_give_the_score_the_records_gave(self) -> None:
        # The review's builder recounts from stored rows, whose words are
        # plain strings, not enum members.
        rows = [
            SubmissionCriterionVerdict(
                item_id=record.item_id,
                item_kind=record.item_kind.value,
                weight=record.weight.value if record.weight else None,
                verdict=record.verdict.value,
            )
            for record in _records(_CASE_A)
        ]
        assert score_percent(rows) == 70
        assert is_passed(rows, layer=AUTHOR, author_musts=_own_musts(rows)) is False

    def test_no_criterion_has_no_score(self) -> None:
        point = VerdictRecord("c1.p1", VerdictItemKind.POINT, None, MET, MET)
        with pytest.raises(ValueError, match="no score"):
            score_percent([point])

    def test_a_criterion_without_weight_is_refused(self) -> None:
        criterion = VerdictRecord("c1", VerdictItemKind.CRITERION, None, MET, MET)
        with pytest.raises(ValueError, match="c1 has no weight"):
            score_percent([criterion])


class TestPassed:
    """The pass on the author's list: every "must" of theirs AND 70 (2026-11-12).

    Before the rule of 2026-11-12 the pass was every "must" alone (lock 2).
    The rule's own locks, on either list: ``test_pass_rule.py``.
    """

    def test_every_must_met_does_not_pass_below_the_threshold(self) -> None:
        records = _records(_CASE_B)
        assert score_percent(records) == 60
        assert pass_decision(
            records, layer=AUTHOR, author_musts=_own_musts(records)
        ) == PassDecision(False, "author_musts_below_threshold", 60, 70)

    def test_one_must_not_met_fails_with_everything_else_met(self) -> None:
        records = _records(_CASE_C)
        assert score_percent(records) == 72
        assert (
            is_passed(records, layer=AUTHOR, author_musts=_own_musts(records)) is False
        )

    def test_a_must_with_one_point_missing_fails(self) -> None:
        assert (
            is_passed(
                _records(_CASE_A),
                layer=AUTHOR,
                author_musts=_own_musts(_records(_CASE_A)),
            )
            is False
        )

    def test_everything_met_passes(self) -> None:
        assert (
            is_passed(
                _records(_ALL_MET),
                layer=AUTHOR,
                author_musts=_own_musts(_records(_ALL_MET)),
            )
            is True
        )

    def test_a_list_without_must_is_passed_by_the_score_alone(self) -> None:
        criteria = _in_force(_criterion("c1", "should"), _criterion("c2", "may"))
        answer = _answer(_not_met("c1"), _not_met("c2"))
        records = settle_verdicts(criteria, answer, None, work=_WORK, earlier={})
        assert score_percent(records) == 0
        assert pass_decision(
            records, layer=AUTHOR, author_musts=_own_musts(records)
        ) == PassDecision(False, "no_author_musts_failed", 0, 80)


class TestCriterionFromPoints:
    """Lock 3: a criterion with mandatory points ⇔ every point."""

    def test_every_point_met_meets_the_criterion(self) -> None:
        c5 = _settle(_CASE_A)["c5"]
        assert c5 == VerdictRecord(
            item_id="c5",
            item_kind=VerdictItemKind.CRITERION,
            weight=WeightCategory.SHOULD,
            verdict=MET,
            model_verdict=None,
        )

    def test_one_point_not_met_fails_the_criterion(self) -> None:
        settled = _settle(_CASE_B)
        assert [settled[i].verdict for i in ("c5.p1", "c5.p2", "c5.p3")] == [
            MET,
            NOT_MET,
            MET,
        ]
        assert settled["c5"].verdict is NOT_MET

    def test_one_point_on_a_quote_the_work_lacks_fails_the_criterion(self) -> None:
        answer = _answer(
            _met("c1", "def fibonacci(n):"),
            _met("c2.p1", "return fibonacci(n - 1)"),
            _met("c2.p2", _ABSENT),
            _not_met("c3"),
            _not_met("c4"),
            *(_not_met(item) for item in ("c5.p1", "c5.p2", "c5.p3")),
        )
        settled = _settle(answer)
        assert settled["c2.p2"].verdict is NOT_MET
        assert settled["c2"].verdict is NOT_MET

    def test_points_are_rows_of_their_own_without_weight(self) -> None:
        settled = _settle(_CASE_A)
        assert settled["c2.p1"].item_kind is VerdictItemKind.POINT
        assert settled["c2.p1"].weight is None
        assert settled["c2.p1"].model_verdict is MET

    def test_rows_follow_the_list_criterion_first_then_its_points(self) -> None:
        records = settle_verdicts(_LIST, _CASE_A, None, work=_WORK, earlier={})
        assert [r.item_id for r in records] == [
            "c1",
            "c2",
            "c2.p1",
            "c2.p2",
            "c3",
            "c4",
            "c5",
            "c5.p1",
            "c5.p2",
            "c5.p3",
        ]


class TestJudgedItems:
    def test_points_replace_their_criterion(self) -> None:
        assert judged_items(_LIST.criteria) == (
            "c1",
            "c2.p1",
            "c2.p2",
            "c3",
            "c4",
            "c5.p1",
            "c5.p2",
            "c5.p3",
        )

    def test_a_code_test_criterion_is_judged_by_a_model_verdict(self) -> None:
        criteria = (_criterion("c1", "must", method="code_test"),)
        assert judged_items(criteria) == ("c1",)


class TestQuoteNotInTheWork:
    """Lock 4, the pure part: a quote the work lacks gives no "met"."""

    def test_met_on_an_absent_quote_reads_not_met_flagged(self) -> None:
        answer = _answer(
            _met("c1", "def fibonacci(n):"),
            _met("c2.p1", "return fibonacci(n - 1)"),
            _met("c2.p2", "fibonacci(n - 2)"),
            _met("c3", _ABSENT),
            _not_met("c4"),
            *(_not_met(item) for item in ("c5.p1", "c5.p2", "c5.p3")),
        )
        assert _settle(answer)["c3"] == VerdictRecord(
            item_id="c3",
            item_kind=VerdictItemKind.CRITERION,
            weight=WeightCategory.SHOULD,
            verdict=NOT_MET,
            model_verdict=MET,
            quote=_ABSENT,
            quote_not_found=True,
        )

    def test_the_mets_the_work_lacks_are_asked_again(self) -> None:
        answer = _answer(
            _met("c1", "def fibonacci(n):"),
            _met("c2.p1", _ABSENT),
            _not_met("c2.p2"),
            _met("c3", _SHORT),
            _met("c4", "fibonacci(n - 2)"),
        )
        assert items_to_ask_again(answer, _WORK) == (
            RepeatItem("c2.p1", RepeatReason.QUOTE_NOT_FOUND),
            RepeatItem("c3", RepeatReason.QUOTE_TOO_SHORT),
        )

    @pytest.mark.parametrize(
        "quote",
        [
            "return   fibonacci( n-1 )",
            "returnfibonacci(n-1)",
            "\treturn fibonacci(n - 1)",
            f"return{_NBSP}fibonacci(n - 1)",
            f"{_BOM}return fibonacci(n - 1)",
        ],
        ids=["spaces", "no-spaces", "tab", "nbsp", "bom"],
    )
    def test_whitespace_and_the_bom_do_not_hide_a_quote(self, quote: str) -> None:
        assert _WORK.find(quote) == QuotePlace("fibonacci.py", (4, 4))

    def test_a_quote_over_a_line_break_is_found(self) -> None:
        assert _WORK.find("if n < 2: return n") == QuotePlace("fibonacci.py", (2, 3))

    def test_crlf_work_is_read_as_lf(self) -> None:
        work = SubmittedWork(
            [WorkFile("fibonacci.py", _SOLUTION.replace("\n", "\r\n"), True)]
        )
        assert work.find("assert fibonacci(10) == 55") == QuotePlace(
            "fibonacci.py", (8, 8)
        )

    def test_a_bom_at_the_start_of_the_work_is_not_seen(self) -> None:
        work = SubmittedWork([WorkFile("fibonacci.py", _BOM + _SOLUTION, True)])
        assert work.find("def fibonacci(n):") == QuotePlace("fibonacci.py", (1, 1))

    def test_a_decomposed_quote_finds_a_composed_work(self) -> None:
        text = "Рекурсія зупиняється на базовому випадку й повертає n.\n"
        work = SubmittedWork([WorkFile("answer.md", text, True)])
        assert text == unicodedata.normalize("NFC", text)
        quote = unicodedata.normalize("NFD", "випадку й повертає")
        assert quote != "випадку й повертає"
        assert work.find(quote) == QuotePlace("answer.md", (1, 1))

    def test_a_composed_quote_finds_a_decomposed_work(self) -> None:
        text = unicodedata.normalize("NFD", "Café: the base case returns n\n")
        work = SubmittedWork([WorkFile("answer.md", text, True)])
        assert text != unicodedata.normalize("NFC", text)
        assert unicodedata.normalize("NFC", "Café") == "Café"
        assert work.find("Café: the base") == QuotePlace("answer.md", (1, 1))

    def test_a_quote_shorter_than_the_minimum_is_not_found(self) -> None:
        # "return f" opens line 4, but it is seven non-whitespace characters
        # and not the whole line.
        assert len("returnf") == MIN_QUOTE_CHARS - 1
        assert _WORK.find("return f") is None

    def test_a_quote_of_the_minimum_length_is_found(self) -> None:
        work = SubmittedWork([WorkFile("a.txt", "x = 1\nab cd ef gh\n", True)])
        assert len("abcdefgh") == MIN_QUOTE_CHARS
        assert work.find("ab cd ef gh") == QuotePlace("a.txt", (2, 2))

    def test_a_quote_never_spans_two_files(self) -> None:
        work = SubmittedWork(
            [
                WorkFile("first.py", "print('first file')\n", True),
                WorkFile("second.py", "print('second file')\n", True),
            ]
        )
        assert work.find("print('first file')") is not None
        assert work.find("file')print('second") is None

    def test_a_file_name_is_not_text_of_the_work(self) -> None:
        work = SubmittedWork(
            [WorkFile("solutions/fibonacci_recursive.py", _SOLUTION, True)]
        )
        assert work.find("fibonacci_recursive.py") is None


class TestQuotePlace:
    def test_one_line(self) -> None:
        assert _WORK.find("def test_fibonacci():") == QuotePlace("fibonacci.py", (7, 7))

    def test_the_first_place_wins(self) -> None:
        # "fibonacci(n" stands on lines 1 and 4.
        assert _WORK.find("fibonacci(n") == QuotePlace("fibonacci.py", (1, 1))

    def test_lines_count_inside_the_file_of_an_archive(self) -> None:
        work = SubmittedWork(
            [
                WorkFile("README.md", "# Fibonacci\n\nRun the tests.\n", True),
                WorkFile("src/fibonacci.py", _SOLUTION, True),
            ]
        )
        assert work.find("assert fibonacci(10) == 55") == QuotePlace(
            "src/fibonacci.py", (8, 8)
        )

    def test_blank_lines_count(self) -> None:
        work = SubmittedWork([WorkFile("a.py", "\n\n\nprint('hello world')\n", True)])
        assert work.find("print('hello world')") == QuotePlace("a.py", (4, 4))

    def test_a_document_is_placed_by_its_file_alone(self) -> None:
        work = SubmittedWork([WorkFile("essay.docx", _SOLUTION, has_lines=False)])
        assert work.find("assert fibonacci(10) == 55") == QuotePlace("essay.docx", None)

    def test_a_met_record_carries_its_place(self) -> None:
        c3 = _settle(_CASE_A)["c3"]
        assert (c3.quote, c3.quote_file, c3.quote_lines) == (
            "assert fibonacci(10) == 55",
            "fibonacci.py",
            (8, 8),
        )


class TestRepeat:
    """The repeated request's word replaces the first one, for its items only."""

    _FIRST = _answer(
        _met("c1", "def fibonacci(n):"),
        _met("c2.p1", _ABSENT),
        _met("c2.p2", _SHORT),
        _not_met("c3"),
        _met("c4", "fibonacci(n - 2)"),
        *(_not_met(item) for item in ("c5.p1", "c5.p2", "c5.p3")),
    )

    def test_found_on_the_repeat_is_met_and_marked_retried(self) -> None:
        repeat = read_answer(
            _content(
                _met("c2.p1", "return fibonacci(n - 1)"),
                _met("c2.p2", "if n < 2: return n"),
            ),
            [item.id for item in items_to_ask_again(self._FIRST, _WORK)],
        )
        settled = _settle(self._FIRST, repeat)
        assert settled["c2.p1"].verdict is MET
        assert settled["c2.p1"].retried is True
        assert settled["c2.p1"].quote_lines == (4, 4)
        assert settled["c2.p2"].quote_lines == (2, 3)
        assert settled["c2"].verdict is MET
        assert settled["c1"].retried is False
        assert settled["c4"].retried is False

    def test_still_unfound_after_the_repeat_is_not_met_flagged(self) -> None:
        repeat = _answer(_met("c2.p1", _ABSENT), _met("c2.p2", _SHORT))
        settled = _settle(self._FIRST, repeat)
        for item in ("c2.p1", "c2.p2"):
            assert settled[item].verdict is NOT_MET
            assert settled[item].model_verdict is MET
            assert settled[item].retried is True
            assert settled[item].quote_not_found is True
        assert settled["c2"].verdict is NOT_MET

    def test_a_repeat_that_takes_a_met_back_reads_by_its_reason(self) -> None:
        # A quote too short: the first "met", unconfirmed (the student's
        # problem 2, TestUnconfirmed). A quote the work lacks: the repeat's
        # "not met", as before 2026-11-07 (TestARealNotMet).
        repeat = _answer(_not_met("c2.p1"), _not_met("c2.p2"))
        settled = _settle(self._FIRST, repeat)
        assert settled["c2.p2"] == VerdictRecord(
            item_id="c2.p2",
            item_kind=VerdictItemKind.POINT,
            weight=None,
            verdict=NOT_MET,
            model_verdict=MET,
            quote=_SHORT,
            retried=True,
            first_model_verdict=MET,
            repeat_reason=RepeatReason.QUOTE_TOO_SHORT,
            quote_not_found=True,
        )
        assert settled["c2.p1"] == VerdictRecord(
            item_id="c2.p1",
            item_kind=VerdictItemKind.POINT,
            weight=None,
            verdict=NOT_MET,
            model_verdict=NOT_MET,
            missing="The work does not do this.",
            retried=True,
            first_model_verdict=MET,
            repeat_reason=RepeatReason.QUOTE_NOT_FOUND,
        )

    def test_answers_that_miss_an_item_are_refused(self) -> None:
        with pytest.raises(ValueError, match="do not cover exactly"):
            _settle(_answer(_met("c1", "def fibonacci(n):")))

    def test_a_repeat_about_an_item_not_in_the_list_is_refused(self) -> None:
        with pytest.raises(ValueError, match="do not cover exactly"):
            _settle(self._FIRST, _answer(_not_met("c9")))


_ONE = _in_force(_criterion("c1", "must"), _criterion("c3", "should"))


def _one(verdict: dict[str, Any]) -> EvaluationAnswer:
    """An answer on :data:`_ONE`: ``verdict`` on c1, a standing "met" on c3."""
    return _answer(verdict, _met("c3", "assert fibonacci(10) == 55"))


class TestDefectOfOneVerdict:
    """A defect of one verdict: that verdict alone is asked again, with its reason.

    Ratified 2026-10-02: only a defect of the answer as a whole repeats the
    whole answer (:class:`TestReadAnswer`); the field a verdict does not use is
    ignored.
    """

    @pytest.mark.parametrize(
        ("verdict", "reason"),
        [
            (
                {"id": "c1", "verdict": "met", "quote": None, "missing": None},
                RepeatReason.NO_QUOTE,
            ),
            (_met("c1", "   "), RepeatReason.NO_QUOTE),
            (
                _met("c1", "def fibonacci(n):\n    if n < 2:"),
                RepeatReason.QUOTE_NOT_ONE_LINE,
            ),
            (_met("c1", "x" * (MAX_QUOTE_CHARS + 1)), RepeatReason.QUOTE_TOO_LONG),
            (_met("c1", _SHORT), RepeatReason.QUOTE_TOO_SHORT),
            (_met("c1", _ABSENT), RepeatReason.QUOTE_NOT_FOUND),
            (
                {"id": "c1", "verdict": "not_met", "quote": None, "missing": None},
                RepeatReason.NO_SENTENCE,
            ),
            (
                {"id": "c1", "verdict": "not_met", "quote": None, "missing": " "},
                RepeatReason.NO_SENTENCE,
            ),
        ],
        ids=[
            "no-quote",
            "blank-quote",
            "two-lines",
            "too-long",
            "too-short",
            "not-found",
            "no-sentence",
            "blank-sentence",
        ],
    )
    def test_the_defective_verdict_alone_is_asked_again(
        self, verdict: dict[str, Any], reason: RepeatReason
    ) -> None:
        assert items_to_ask_again(_one(verdict), _WORK) == (RepeatItem("c1", reason),)

    def test_a_two_line_quote_in_the_work_is_still_asked_again(self) -> None:
        quote = "def fibonacci(n):\n    if n < 2:"
        assert _WORK.find(quote) == QuotePlace("fibonacci.py", (1, 2))
        assert items_to_ask_again(_one(_met("c1", quote)), _WORK) == (
            RepeatItem("c1", RepeatReason.QUOTE_NOT_ONE_LINE),
        )

    def test_a_quote_over_the_maximum_in_the_work_is_still_asked_again(self) -> None:
        line = "a" * (MAX_QUOTE_CHARS + 1)
        work = SubmittedWork([WorkFile("long.txt", line + "\n", True)])
        assert work.find(line) is not None
        answer = _answer(_met("c1", line), _not_met("c3"))
        assert items_to_ask_again(answer, work) == (
            RepeatItem("c1", RepeatReason.QUOTE_TOO_LONG),
        )

    def test_a_quote_of_the_maximum_length_stands(self) -> None:
        line = "a" * MAX_QUOTE_CHARS
        work = SubmittedWork([WorkFile("long.txt", line + "\n", True)])
        answer = _answer(_met("c1", line), _not_met("c3"))
        assert items_to_ask_again(answer, work) == ()
        records = settle_verdicts(_ONE, answer, None, work=work, earlier={})
        assert records[0].verdict is MET

    def test_a_trailing_newline_does_not_make_two_lines(self) -> None:
        answer = _one(_met("c1", "def fibonacci(n):\n"))
        assert items_to_ask_again(answer, _WORK) == ()
        c1 = settle_verdicts(_ONE, answer, None, work=_WORK, earlier={})[0]
        assert (c1.verdict, c1.quote) == (MET, "def fibonacci(n):")

    def test_the_sentence_of_a_met_is_ignored(self) -> None:
        answer = _one(
            {
                "id": "c1",
                "verdict": "met",
                "quote": "def fibonacci(n):",
                "missing": "And this is missing.",
            }
        )
        assert items_to_ask_again(answer, _WORK) == ()
        c1 = settle_verdicts(_ONE, answer, None, work=_WORK, earlier={})[0]
        assert (c1.verdict, c1.quote, c1.missing) == (MET, "def fibonacci(n):", None)

    def test_the_sentence_of_a_met_that_falls_is_not_stored(self) -> None:
        # A "met" whose quote does not stand reads "not met"; the sentence the
        # model put beside its "met" is still not the verdict's, so the row has
        # none.
        talkative = {
            "id": "c1",
            "verdict": "met",
            "quote": _ABSENT,
            "missing": "And this is missing.",
        }
        c1 = _settle(_one(talkative), _answer(talkative), criteria=_ONE)["c1"]
        assert (c1.verdict, c1.quote_not_found) == (NOT_MET, True)
        assert c1.missing is None

    def test_the_quote_of_a_not_met_is_ignored_and_not_stored(self) -> None:
        answer = _one(
            {
                "id": "c1",
                "verdict": "not_met",
                "quote": "def fibonacci(n):",
                "missing": "No base case.",
            }
        )
        assert items_to_ask_again(answer, _WORK) == ()
        c1 = settle_verdicts(_ONE, answer, None, work=_WORK, earlier={})[0]
        assert c1 == VerdictRecord(
            item_id="c1",
            item_kind=VerdictItemKind.CRITERION,
            weight=WeightCategory.MUST,
            verdict=NOT_MET,
            model_verdict=NOT_MET,
            missing="No base case.",
        )

    @pytest.mark.parametrize(
        ("quote", "stored", "reason"),
        [
            (None, None, RepeatReason.NO_QUOTE),
            (
                "def fibonacci(n):\n    if n < 2:",
                "def fibonacci(n):\n    if n < 2:",
                RepeatReason.QUOTE_NOT_ONE_LINE,
            ),
            (
                "x" * (MAX_QUOTE_CHARS + 1),
                "x" * (MAX_QUOTE_CHARS + 1),
                RepeatReason.QUOTE_TOO_LONG,
            ),
            (_ABSENT, _ABSENT, RepeatReason.QUOTE_NOT_FOUND),
        ],
        ids=["no-quote", "two-lines", "too-long", "not-found"],
    )
    def test_a_met_that_still_does_not_stand_reads_not_met_flagged(
        self, quote: str | None, stored: str | None, reason: RepeatReason
    ) -> None:
        defective = {"id": "c1", "verdict": "met", "quote": quote, "missing": None}
        repeat = _answer(defective)
        c1 = _settle(_one(defective), repeat, criteria=_ONE)["c1"]
        assert c1 == VerdictRecord(
            item_id="c1",
            item_kind=VerdictItemKind.CRITERION,
            weight=WeightCategory.MUST,
            verdict=NOT_MET,
            model_verdict=MET,
            quote=stored,
            retried=True,
            first_model_verdict=MET,
            repeat_reason=reason,
            quote_not_found=True,
        )

    def test_a_not_met_still_without_a_sentence_reads_not_met_without_one(
        self,
    ) -> None:
        silent = {"id": "c1", "verdict": "not_met", "quote": None, "missing": None}
        c1 = _settle(_one(silent), _answer(silent), criteria=_ONE)["c1"]
        assert c1 == VerdictRecord(
            item_id="c1",
            item_kind=VerdictItemKind.CRITERION,
            weight=WeightCategory.MUST,
            verdict=NOT_MET,
            model_verdict=NOT_MET,
            retried=True,
            first_model_verdict=NOT_MET,
            repeat_reason=RepeatReason.NO_SENTENCE,
        )

    def test_the_safeguard_keeps_a_met_whose_quote_did_not_stand(self) -> None:
        defective = _met("c1", "def fibonacci(n):\n    if n < 2:")
        earlier = {"c1": _Earlier(quote="def fibonacci(n):")}
        c1 = _settle(
            _one(defective), _answer(defective), criteria=_ONE, earlier=earlier
        )["c1"]
        assert (c1.verdict, c1.model_verdict, c1.quote) == (
            MET,
            MET,
            "def fibonacci(n):",
        )
        assert c1.quote_not_found is True
        assert c1.safeguard_submission_id == _EARLIER_SUBMISSION

    def test_the_safeguard_keeps_a_not_met_without_a_sentence(self) -> None:
        silent = {"id": "c1", "verdict": "not_met", "quote": None, "missing": None}
        earlier = {"c1": _Earlier(quote="def fibonacci(n):")}
        c1 = _settle(_one(silent), _answer(silent), criteria=_ONE, earlier=earlier)[
            "c1"
        ]
        assert (c1.verdict, c1.missing) == (MET, None)
        assert c1.safeguard_submission_id == _EARLIER_SUBMISSION

    def test_each_reason_is_put_in_words(self) -> None:
        words = {reason: RepeatItem("c1", reason).feedback for reason in RepeatReason}
        assert all(text.strip() for text in words.values())
        assert len(set(words.values())) == len(RepeatReason)
        assert str(MAX_QUOTE_CHARS) in words[RepeatReason.QUOTE_TOO_LONG]
        assert str(MIN_QUOTE_CHARS) in words[RepeatReason.QUOTE_TOO_SHORT]


class TestReadAnswer:
    """The answer as a whole: what makes the whole answer be asked again."""

    _EXPECTED = ("c1", "c2.p1")

    def _refusal(self, content: str) -> str:
        with pytest.raises(StructuralRetryError) as caught:
            read_answer(content, self._EXPECTED)
        return caught.value.feedback

    def test_a_well_formed_answer_is_read(self) -> None:
        answer = read_answer(
            _content(_met("c1", "def fibonacci(n):"), _not_met("c2.p1")),
            self._EXPECTED,
        )
        assert [(v.id, v.verdict) for v in answer.verdicts] == [
            ("c1", MET),
            ("c2.p1", NOT_MET),
        ]

    def test_missing_unexpected_and_repeated_items_are_named(self) -> None:
        feedback = self._refusal(
            _content(_not_met("c1"), _not_met("c1"), _not_met("c7"))
        )
        assert "missing ['c2.p1']" in feedback
        assert "unexpected ['c7']" in feedback
        assert "repeated ['c1']" in feedback

    def test_an_invented_identifier_is_refused(self) -> None:
        feedback = self._refusal(
            _content(_not_met("c1"), _not_met("c2.p1"), _not_met("c2.p2"))
        )
        assert "unexpected ['c2.p2']" in feedback

    @pytest.mark.parametrize(
        "verdict",
        [
            {"id": "c1", "verdict": "met", "quote": None, "missing": None},
            _met("c1", "def fibonacci(n):\n    if n < 2:"),
            _met("c1", "x" * (MAX_QUOTE_CHARS + 1)),
            _met("c1", _SHORT),
            _met("c1", _ABSENT),
            {"id": "c1", "verdict": "not_met", "quote": None, "missing": None},
            {"id": "c1", "verdict": "not_met", "quote": None, "missing": " "},
            {
                "id": "c1",
                "verdict": "met",
                "quote": "def fibonacci(n):",
                "missing": "And this is missing.",
            },
            {
                "id": "c1",
                "verdict": "not_met",
                "quote": "def fibonacci(n):",
                "missing": "No base case.",
            },
        ],
        ids=[
            "met-no-quote",
            "two-lines",
            "too-long",
            "too-short",
            "not-found",
            "not-met-no-sentence",
            "not-met-blank-sentence",
            "met-with-sentence",
            "not-met-with-quote",
        ],
    )
    def test_a_defect_of_one_verdict_does_not_refuse_the_answer(
        self, verdict: dict[str, Any]
    ) -> None:
        answer = read_answer(_content(verdict, _not_met("c2.p1")), self._EXPECTED)
        assert [v.id for v in answer.verdicts] == ["c1", "c2.p1"]

    @pytest.mark.parametrize(
        "content",
        [
            "not json",
            '{"verdicts": [{"id": "c1", "verdict": "partly", "quote": null, '
            '"missing": null}]}',
            '{"verdicts": [{"id": "c1", "verdict": "met", "quote": "def f(n):"}]}',
            '{"verdicts": [], "score": 100}',
        ],
        ids=["not-json", "third-state", "field-left-out", "extra-key"],
    )
    def test_an_answer_off_the_schema_is_refused(self, content: str) -> None:
        feedback = self._refusal(content)
        assert feedback.endswith("valid JSON matching the schema.")


class TestAnswerSchema:
    def test_every_field_is_required_and_nothing_else_is_allowed(self) -> None:
        # The form a strict schema on the wire (task 09a) asks for.
        schema = EvaluationAnswer.model_json_schema()
        defs = schema["$defs"].values()
        objects = [schema, *(d for d in defs if d.get("type") == "object")]
        assert len(objects) == 2
        for obj in objects:
            assert obj["additionalProperties"] is False
            assert set(obj["required"]) == set(obj["properties"])


@dataclass(frozen=True)
class _Earlier:
    """An earlier verdict, as ``previous_verdicts`` returns its rows."""

    submission_id: uuid.UUID = _EARLIER_SUBMISSION
    criteria_layer: str = "model"
    criteria_source_id: uuid.UUID = _LIST_ID
    verdict: str = "met"
    quote: str | None = "return fibonacci(n - 1)"


class TestSafeguard:
    """Lock 5, the pure part: an earlier "met" does not get worse."""

    _NOW = _answer(
        _met("c1", "def fibonacci(n):"),
        _not_met("c2.p1", "The recursive step is not there."),
        _met("c2.p2", "fibonacci(n - 2)"),
        _not_met("c3"),
        _met("c4", _ABSENT),
        *(_not_met(item) for item in ("c5.p1", "c5.p2", "c5.p3")),
    )

    def test_a_not_met_with_the_earlier_quote_in_the_work_stays_met(self) -> None:
        settled = _settle(self._NOW, earlier={"c2.p1": _Earlier()})
        assert settled["c2.p1"] == VerdictRecord(
            item_id="c2.p1",
            item_kind=VerdictItemKind.POINT,
            weight=None,
            verdict=MET,
            model_verdict=NOT_MET,
            quote="return fibonacci(n - 1)",
            quote_file="fibonacci.py",
            quote_lines=(4, 4),
            missing="The recursive step is not there.",
            safeguard_submission_id=_EARLIER_SUBMISSION,
        )

    def test_a_kept_point_meets_its_criterion(self) -> None:
        settled = _settle(self._NOW, earlier={"c2.p1": _Earlier()})
        assert settled["c2"].verdict is MET

    def test_a_met_on_an_unfound_quote_is_kept_and_stays_flagged(self) -> None:
        earlier = {"c4": _Earlier(quote="assert fibonacci(10) == 55")}
        c4 = _settle(self._NOW, earlier=earlier)["c4"]
        assert (c4.verdict, c4.model_verdict) == (MET, MET)
        assert c4.quote == "assert fibonacci(10) == 55"
        assert c4.quote_lines == (8, 8)
        assert c4.quote_not_found is True
        assert c4.safeguard_submission_id == _EARLIER_SUBMISSION

    def test_the_earlier_quote_is_matched_as_any_quote(self) -> None:
        earlier = {"c2.p1": _Earlier(quote="return fibonacci( n - 1 )")}
        assert _settle(self._NOW, earlier=earlier)["c2.p1"].verdict is MET

    def test_another_list_of_the_same_layer_does_not_count(self) -> None:
        earlier = {"c2.p1": _Earlier(criteria_source_id=_OTHER_LIST_ID)}
        c2p1 = _settle(self._NOW, earlier=earlier)["c2.p1"]
        assert c2p1.verdict is NOT_MET
        assert c2p1.safeguard_submission_id is None

    def test_another_layer_with_the_same_id_does_not_count(self) -> None:
        earlier = {"c2.p1": _Earlier(criteria_layer="author")}
        c2p1 = _settle(self._NOW, earlier=earlier)["c2.p1"]
        assert c2p1.verdict is NOT_MET
        assert c2p1.safeguard_submission_id is None

    def test_an_earlier_not_met_keeps_nothing(self) -> None:
        earlier = {"c2.p1": _Earlier(verdict="not_met", quote=None)}
        assert _settle(self._NOW, earlier=earlier)["c2.p1"].verdict is NOT_MET

    def test_an_earlier_not_met_on_an_unfound_quote_keeps_nothing(self) -> None:
        # The earlier row a "met" on a quote that was not found leaves: it
        # says not_met and still holds the quote. That quote being in THIS
        # work does not make the earlier verdict a "met" to keep.
        earlier = {"c2.p1": _Earlier(verdict="not_met")}
        assert earlier["c2.p1"].quote == "return fibonacci(n - 1)"
        assert _WORK.find("return fibonacci(n - 1)") is not None
        c2p1 = _settle(self._NOW, earlier=earlier)["c2.p1"]
        assert c2p1.verdict is NOT_MET
        assert c2p1.safeguard_submission_id is None

    def test_an_earlier_quote_gone_from_the_work_keeps_nothing(self) -> None:
        """The origin's work had the quote; this one changed it (task 13b:
        the block changed, and the item without the mark is of the whole
        work)."""
        earlier = {"c2.p1": _Earlier(quote=_ABSENT)}
        text = _SOLUTION.replace("return n\n", _ABSENT + "\n")
        then = SubmittedWork([WorkFile("fibonacci.py", text, has_lines=True)])
        assert then.find(_ABSENT) is not None
        c2p1 = _settle(
            self._NOW,
            earlier=earlier,
            origins={"c2.p1": origin_of(earlier["c2.p1"], then)},
        )["c2.p1"]
        assert c2p1.verdict is NOT_MET
        assert c2p1.safeguard_submission_id is None
        assert c2p1.safeguard_declined is SafeguardDecline.WORK_CHANGED

    def test_an_earlier_verdict_on_another_item_keeps_nothing(self) -> None:
        settled = _settle(self._NOW, earlier={"c3": _Earlier()})
        assert settled["c3"].safeguard_submission_id == _EARLIER_SUBMISSION
        assert settled["c2.p1"].verdict is NOT_MET
        assert settled["c2.p1"].safeguard_submission_id is None

    def test_a_met_that_stands_on_its_own_does_not_fire_it(self) -> None:
        earlier = {"c1": _Earlier(quote="assert fibonacci(10) == 55")}
        c1 = _settle(self._NOW, earlier=earlier)["c1"]
        assert c1.verdict is MET
        assert c1.quote == "def fibonacci(n):"
        assert c1.safeguard_submission_id is None

    def test_the_author_layer_is_matched_too(self) -> None:
        criteria = _in_force(*_LIST.criteria, layer=CriteriaLayer.AUTHOR)
        earlier = {"c2.p1": _Earlier(criteria_layer="author")}
        settled = _settle(self._NOW, criteria=criteria, earlier=earlier)
        assert settled["c2.p1"].safeguard_submission_id == _EARLIER_SUBMISSION


# A project's work: the student's file, and a line of the author's base the
# student's file does not have (project chain K3).
_BASE_WORK = SubmittedWork(
    [WorkFile("app.py", "def doubled(n):\n    return n * 2\n", True)],
    base=[WorkFile("app.py", "def the_authors_helper():\n", True)],
)


class TestTheRowKeepsTheRepeatReason:
    """The reason the repeated request named stays on the item's row.

    Decided on the first answer by the same rule that composed the request
    (``_repeat_reason``), whatever the repeat then settled; ``None`` on every
    other row. The trace of a repeat in the database (product owner,
    2026-11-16): its share and cost by reason.
    """

    @pytest.mark.parametrize(
        ("said", "work", "mended", "reason"),
        [
            pytest.param(
                {"id": "c1", "verdict": "met", "quote": None, "missing": None},
                _WORK,
                _met("c1", "def fibonacci(n):"),
                RepeatReason.NO_QUOTE,
                id="no-quote",
            ),
            pytest.param(
                _met("c1", "def fibonacci(n):\n    if n < 2:"),
                _WORK,
                _met("c1", "def fibonacci(n):"),
                RepeatReason.QUOTE_NOT_ONE_LINE,
                id="two-lines",
            ),
            pytest.param(
                _met("c1", _LONG_LINE),
                _WORK,
                _met("c1", "def fibonacci(n):"),
                RepeatReason.QUOTE_TOO_LONG,
                id="too-long",
            ),
            pytest.param(
                _met("c1", _SHORT),
                _WORK,
                _met("c1", "def fibonacci(n):"),
                RepeatReason.QUOTE_TOO_SHORT,
                id="too-short",
            ),
            pytest.param(
                _met("c1", _ABSENT),
                _WORK,
                _met("c1", "def fibonacci(n):"),
                RepeatReason.QUOTE_NOT_FOUND,
                id="not-found",
            ),
            pytest.param(
                _met("c1", "def the_authors_helper():"),
                _BASE_WORK,
                _met("c1", "def doubled(n):"),
                RepeatReason.QUOTE_FROM_BASE,
                id="from-base",
            ),
            pytest.param(
                {"id": "c1", "verdict": "not_met", "quote": None, "missing": None},
                _WORK,
                _not_met("c1", "No memoisation."),
                RepeatReason.NO_SENTENCE,
                id="no-sentence",
            ),
        ],
    )
    def test_each_reason_reaches_the_row_of_its_item(
        self,
        said: dict[str, Any],
        work: SubmittedWork,
        mended: dict[str, Any],
        reason: RepeatReason,
    ) -> None:
        first = _answer(said, _not_met("c3"))
        # The premise: the repeated request names this reason for c1 alone.
        assert items_to_ask_again(first, work) == (RepeatItem("c1", reason),)

        settled = _settle(first, _answer(mended), criteria=_ONE, work=work)

        # The repeat mended the verdict; the row still says why it was asked.
        assert settled["c1"].verdict == mended["verdict"]
        assert (settled["c1"].retried, settled["c1"].repeat_reason) == (True, reason)
        assert (settled["c3"].retried, settled["c3"].repeat_reason) == (False, None)

    def test_the_rows_reasons_are_the_requests(self) -> None:
        first = TestRepeat._FIRST
        asked = items_to_ask_again(first, _WORK)
        repeat = _answer(
            _met("c2.p1", "return fibonacci(n - 1)"),
            _met("c2.p2", "if n < 2: return n"),
        )

        settled = _settle(first, repeat)

        assert {
            item_id: row.repeat_reason
            for item_id, row in settled.items()
            if row.repeat_reason is not None
        } == {item.id: item.reason for item in asked}
        assert asked == (
            RepeatItem("c2.p1", RepeatReason.QUOTE_NOT_FOUND),
            RepeatItem("c2.p2", RepeatReason.QUOTE_TOO_SHORT),
        )

    def test_an_item_not_asked_again_has_none(self) -> None:
        # Without a repeat — even a verdict that could not stand: the row says
        # why an item WAS asked again, never why it might have been.
        settled = _settle(_one(_met("c1", _ABSENT)), criteria=_ONE)
        assert (settled["c1"].retried, settled["c1"].repeat_reason) == (False, None)
        assert all(row.repeat_reason is None for row in _settle(_CASE_A).values())

    def test_a_criterion_derived_from_its_points_has_none(self) -> None:
        first = TestRepeat._FIRST
        repeat = _answer(_met("c2.p1", _ABSENT), _met("c2.p2", _SHORT))

        settled = _settle(first, repeat)

        assert settled["c2.p1"].repeat_reason is RepeatReason.QUOTE_NOT_FOUND
        assert settled["c2.p2"].repeat_reason is RepeatReason.QUOTE_TOO_SHORT
        # Unconfirmed from its points, never asked about itself.
        assert settled["c2"].quote_not_found is True
        assert (settled["c2"].retried, settled["c2"].repeat_reason) == (False, None)

    def test_a_row_the_safeguard_kept_carries_its_reason(self) -> None:
        defective = _met("c1", _ABSENT)
        earlier = {"c1": _Earlier(quote="def fibonacci(n):")}

        c1 = _settle(
            _one(defective), _answer(defective), criteria=_ONE, earlier=earlier
        )["c1"]

        assert (c1.verdict, c1.safeguard_submission_id) == (MET, _EARLIER_SUBMISSION)
        assert (c1.retried, c1.repeat_reason) == (True, RepeatReason.QUOTE_NOT_FOUND)


class TestSameInputSameResult:
    """Lock 9: the same machine input gives the same rows and the same score."""

    def test_settling_twice_gives_the_same_rows(self) -> None:
        earlier = {"c2.p1": _Earlier()}
        first = settle_verdicts(
            _LIST,
            _CASE_A,
            None,
            work=_WORK,
            earlier=earlier,
            origins=unchanged_origins(earlier, _WORK),
        )
        work = SubmittedWork([WorkFile("fibonacci.py", _SOLUTION, True)])
        second = settle_verdicts(
            _LIST,
            _CASE_A,
            None,
            work=work,
            earlier=earlier,
            origins=unchanged_origins(earlier, work),
        )
        assert first == second
        assert (
            score_percent(first),
            is_passed(first, layer=AUTHOR, author_musts=_own_musts(first)),
        ) == (
            score_percent(second),
            is_passed(second, layer=AUTHOR, author_musts=_own_musts(second)),
        )


# The student's problem 2 (2026-11-07): a mandatory point asks for the line
# ".venv/" in .gitignore — six characters, the whole line, all the evidence
# there is.
_VENV = ".venv/"
_MAIN = "print('hello, world')\n"
_GITIGNORE = "__pycache__/\n*.pyc\n.venv/\n"  # .venv/ is line 3
# A ".gitignore" where ".venv/" is only a piece of a longer line.
_GITIGNORE_PIECE = "__pycache__/\n*.pyc\ncache/.venv/old\n"
_VENV_SENTENCE = "Рядок .venv/ є, але цитата має менше 8 символів, тож її не прийнято."

# c1 "must", checked by one point; c2 "should". Weights 3 + 2 = 5.
_VENV_LIST = _in_force(_criterion("c1", "must", points=1), _criterion("c2", "should"))
_C2_MET = _met("c2", "print('hello, world')")


def _project(gitignore: str) -> SubmittedWork:
    return SubmittedWork(
        [WorkFile("main.py", _MAIN, True), WorkFile(".gitignore", gitignore, True)]
    )


class TestAWholeLineIsEvidence:
    """Decision 1 (2026-11-07): a short quote that is a whole line stands."""

    @pytest.mark.parametrize(
        "gitignore",
        [
            _GITIGNORE,
            "__pycache__/\n*.pyc\n   .venv/ \t\n",
            _GITIGNORE.replace("\n", "\r\n"),
            _BOM + _GITIGNORE,
        ],
        ids=["plain", "spaces-around", "crlf", "bom"],
    )
    def test_a_short_whole_line_is_found_on_its_line(self, gitignore: str) -> None:
        assert len(_VENV) < MIN_QUOTE_CHARS
        assert _project(gitignore).find(_VENV) == QuotePlace(".gitignore", (3, 3))

    @pytest.mark.parametrize("quote", ["  .venv/ ", "\t.venv/", f"{_NBSP}.venv/"])
    def test_spaces_around_the_quote_do_not_hide_the_line(self, quote: str) -> None:
        assert _project(_GITIGNORE).find(quote) == QuotePlace(".gitignore", (3, 3))

    def test_a_decomposed_quote_finds_a_composed_whole_line(self) -> None:
        work = SubmittedWork([WorkFile("words.txt", "first\ncafé/\n", True)])
        quote = unicodedata.normalize("NFD", "café/")
        assert quote != "café/"
        assert work.find(quote) == QuotePlace("words.txt", (2, 2))

    def test_a_short_piece_of_a_longer_line_is_not_found(self) -> None:
        assert _project(_GITIGNORE_PIECE).find(_VENV) is None

    def test_a_short_piece_of_a_longer_line_is_asked_again_as_too_short(
        self,
    ) -> None:
        # As before 2026-11-07.
        answer = _answer(_met("c1.p1", _VENV), _C2_MET)
        assert items_to_ask_again(answer, _project(_GITIGNORE_PIECE)) == (
            RepeatItem("c1.p1", RepeatReason.QUOTE_TOO_SHORT),
        )

    def test_a_short_quote_the_work_lacks_is_asked_again_as_too_short(
        self,
    ) -> None:
        answer = _answer(_met("c1.p1", ".env/"), _C2_MET)
        assert items_to_ask_again(answer, _project(_GITIGNORE)) == (
            RepeatItem("c1.p1", RepeatReason.QUOTE_TOO_SHORT),
        )

    @pytest.mark.parametrize("quote", ["", "   ", "\t\n", _BOM])
    def test_a_blank_line_is_never_evidence(self, quote: str) -> None:
        work = SubmittedWork([WorkFile("a.txt", "first\n\n   \n\t\nlast\n", True)])
        assert work.find(quote) is None

    def test_a_whole_line_of_a_document_is_not_taken(self) -> None:
        # The lines of a docx or a pdf are an artefact of text extraction.
        work = SubmittedWork([WorkFile("notes.docx", "Висновок\nТак\n", False)])
        assert work.find("Так") is None

    def test_the_first_whole_line_of_the_work_wins(self) -> None:
        work = SubmittedWork(
            [
                WorkFile("a/.gitignore", "*.pyc\n.venv/\n", True),
                WorkFile(".gitignore", _GITIGNORE, True),
            ]
        )
        assert work.find(_VENV) == QuotePlace("a/.gitignore", (2, 2))

    @pytest.mark.parametrize(
        ("quote", "held"),
        [
            (_SHORT, True),  # a piece of line 2
            ("return n", True),  # the whole of line 3
            ("x = 9", False),  # not in the work
            ("2: return", False),  # across the break of lines 2 and 3
            ("", False),
        ],
        ids=["piece", "whole-line", "absent", "across-lines", "blank"],
    )
    def test_a_quote_is_in_a_line_only_inside_one_line(
        self, quote: str, *, held: bool
    ) -> None:
        assert _WORK.is_in_a_line(quote) is held

    def test_a_document_has_no_line_to_hold_a_quote(self) -> None:
        work = SubmittedWork([WorkFile("notes.docx", "Висновок: так\n", False)])
        assert work.is_in_a_line("так") is False

    def test_the_minimum_is_unchanged(self) -> None:
        assert MIN_QUOTE_CHARS == 8

    def test_a_met_on_a_whole_short_line_stands_without_a_repeat(self) -> None:
        # The whole-line lock of the stage, its pure part.
        work = _project(_GITIGNORE)
        answer = _answer(_met("c1.p1", _VENV), _C2_MET)
        assert items_to_ask_again(answer, work) == ()
        records = settle_verdicts(_VENV_LIST, answer, None, work=work, earlier={})
        settled = {record.item_id: record for record in records}
        assert settled["c1.p1"] == VerdictRecord(
            item_id="c1.p1",
            item_kind=VerdictItemKind.POINT,
            weight=None,
            verdict=MET,
            model_verdict=MET,
            quote=_VENV,
            quote_file=".gitignore",
            quote_lines=(3, 3),
        )
        assert settled["c1"].verdict is MET
        assert (
            is_passed(records, layer=AUTHOR, author_musts=_own_musts(records)) is True
        )
        assert score_percent(records) == 100


class TestUnconfirmed:
    """Decisions 2 and 3 (2026-11-07): a "met" the check could not confirm.

    The model said "met", its quote did not stand, and the repeat gave
    another quote that did not stand either — or took back a "met" whose
    quote was too short. The row reads "not met" with the author's flag; it
    does not fail the work, and the score counts it as met.
    """

    def test_the_students_problem_reads_unconfirmed_and_passes(self) -> None:
        work = _project(_GITIGNORE_PIECE)
        first = _answer(_met("c1.p1", _VENV), _C2_MET)
        repeat = _answer(_not_met("c1.p1", _VENV_SENTENCE))
        records = settle_verdicts(_VENV_LIST, first, repeat, work=work, earlier={})
        settled = {record.item_id: record for record in records}
        assert settled["c1.p1"] == VerdictRecord(
            item_id="c1.p1",
            item_kind=VerdictItemKind.POINT,
            weight=None,
            verdict=NOT_MET,
            model_verdict=MET,
            quote=_VENV,
            retried=True,
            first_model_verdict=MET,
            repeat_reason=RepeatReason.QUOTE_TOO_SHORT,
            quote_not_found=True,
        )
        # Its criterion is unconfirmed too: its one point is.
        assert settled["c1"] == VerdictRecord(
            item_id="c1",
            item_kind=VerdictItemKind.CRITERION,
            weight=WeightCategory.MUST,
            verdict=NOT_MET,
            model_verdict=None,
            quote_not_found=True,
        )
        assert (
            is_passed(records, layer=AUTHOR, author_musts=_own_musts(records)) is True
        )
        # 3 (c1, unconfirmed, counted as met) + 2 (c2) of 5 -> 100.
        assert score_percent(records) == 100

    def test_a_too_short_met_taken_back_is_unconfirmed(self) -> None:
        first = _one(_met("c1", _SHORT))
        assert items_to_ask_again(first, _WORK) == (
            RepeatItem("c1", RepeatReason.QUOTE_TOO_SHORT),
        )
        repeat = _answer(_not_met("c1", "The quote is too short."))
        records = settle_verdicts(_ONE, first, repeat, work=_WORK, earlier={})
        assert records[0] == VerdictRecord(
            item_id="c1",
            item_kind=VerdictItemKind.CRITERION,
            weight=WeightCategory.MUST,
            verdict=NOT_MET,
            model_verdict=MET,
            quote=_SHORT,
            retried=True,
            first_model_verdict=MET,
            repeat_reason=RepeatReason.QUOTE_TOO_SHORT,
            quote_not_found=True,
        )
        assert (
            is_passed(records, layer=AUTHOR, author_musts=_own_musts(records)) is True
        )
        # 3 (c1, unconfirmed) + 2 (c3, met) of 5 -> 100.
        assert score_percent(records) == 100

    def test_the_score_counts_an_unconfirmed_criterion_as_met(self) -> None:
        first = _answer(_met("c1", _SHORT), _not_met("c3"))
        repeat = _answer(_not_met("c1", "The quote is too short."))
        records = settle_verdicts(_ONE, first, repeat, work=_WORK, earlier={})
        # 3 (c1, unconfirmed) of 5 -> 60; were it not met, 0.
        assert score_percent(records) == 60
        # The unconfirmed "must" does not fail the work; the score, below 70,
        # does (the pass rule of 2026-11-12).
        assert pass_decision(
            records, layer=AUTHOR, author_musts=_own_musts(records)
        ).basis == ("author_musts_below_threshold")

    def test_a_met_whose_second_quote_falls_too_is_unconfirmed(self) -> None:
        # The state the code already had (quote_not_found): now it passes.
        first = _one(_met("c1", _ABSENT))
        records = settle_verdicts(
            _ONE, first, _answer(_met("c1", _ABSENT)), work=_WORK, earlier={}
        )
        assert (records[0].verdict, records[0].quote_not_found) == (NOT_MET, True)
        assert (
            is_passed(records, layer=AUTHOR, author_musts=_own_musts(records)) is True
        )
        assert score_percent(records) == 100

    def test_a_point_really_not_met_beside_an_unconfirmed_one_fails(self) -> None:
        criteria = _in_force(_criterion("c1", "must", points=2))
        first = _answer(_met("c1.p1", _SHORT), _not_met("c1.p2"))
        repeat = _answer(_not_met("c1.p1", "The quote is too short."))
        records = settle_verdicts(criteria, first, repeat, work=_WORK, earlier={})
        settled = {record.item_id: record for record in records}
        assert settled["c1.p1"].quote_not_found is True
        assert (settled["c1"].verdict, settled["c1"].quote_not_found) == (
            NOT_MET,
            False,
        )
        assert (
            is_passed(records, layer=AUTHOR, author_musts=_own_musts(records)) is False
        )
        assert score_percent(records) == 0

    def test_a_point_met_beside_an_unconfirmed_one_leaves_it_unconfirmed(
        self,
    ) -> None:
        criteria = _in_force(_criterion("c1", "must", points=2))
        first = _answer(_met("c1.p1", _SHORT), _met("c1.p2", "def fibonacci(n):"))
        repeat = _answer(_not_met("c1.p1", "The quote is too short."))
        records = settle_verdicts(criteria, first, repeat, work=_WORK, earlier={})
        c1 = records[0]
        assert (c1.item_id, c1.verdict, c1.quote_not_found) == ("c1", NOT_MET, True)
        assert (
            is_passed(records, layer=AUTHOR, author_musts=_own_musts(records)) is True
        )
        assert score_percent(records) == 100

    def test_stored_rows_read_unconfirmed_as_the_records_do(self) -> None:
        work = _project(_GITIGNORE_PIECE)
        first = _answer(_met("c1.p1", _VENV), _not_met("c2"))
        repeat = _answer(_not_met("c1.p1", _VENV_SENTENCE))
        records = settle_verdicts(_VENV_LIST, first, repeat, work=work, earlier={})
        rows = [
            SubmissionCriterionVerdict(
                item_id=record.item_id,
                item_kind=record.item_kind.value,
                weight=record.weight.value if record.weight else None,
                verdict=record.verdict.value,
                quote_not_found=record.quote_not_found,
            )
            for record in records
        ]
        # 3 (c1, unconfirmed) of 5 -> 60: every "must" stands, the score not.
        expected = PassDecision(False, "author_musts_below_threshold", 60, 70)
        assert (
            pass_decision(rows, layer=AUTHOR, author_musts=_own_musts(rows)) == expected
        )
        assert (
            pass_decision(records, layer=AUTHOR, author_musts=_own_musts(records))
            == expected
        )

    def test_the_safeguard_still_keeps_an_earlier_met(self) -> None:
        earlier = {"c1": _Earlier(quote="def fibonacci(n):")}
        first = _one(_met("c1", _SHORT))
        repeat = _answer(_not_met("c1", "The quote is too short."))
        c1 = settle_verdicts(
            _ONE,
            first,
            repeat,
            work=_WORK,
            earlier=earlier,
            origins=unchanged_origins(earlier, _WORK),
        )[0]
        assert (c1.verdict, c1.model_verdict, c1.quote) == (
            MET,
            MET,
            "def fibonacci(n):",
        )
        assert c1.quote_not_found is True
        assert c1.safeguard_submission_id == _EARLIER_SUBMISSION


class TestARealNotMet:
    """Decision 2 (2026-11-07): what reads "not met", and fails a "must".

    A "not met" of the first answer, and a "met" taken back after any defect
    of its quote but a short quote that is in the work (narrowed the same
    day).
    """

    def test_a_not_met_in_the_first_answer_fails_a_must(self) -> None:
        first = _one(_not_met("c1", "No base case."))
        assert items_to_ask_again(first, _WORK) == ()
        records = settle_verdicts(_ONE, first, None, work=_WORK, earlier={})
        c1 = records[0]
        assert (c1.verdict, c1.model_verdict, c1.quote_not_found) == (
            NOT_MET,
            NOT_MET,
            False,
        )
        assert c1.missing == "No base case."
        assert (
            is_passed(records, layer=AUTHOR, author_musts=_own_musts(records)) is False
        )
        # 2 (c3) of 5 -> 40.
        assert score_percent(records) == 40

    def test_a_not_met_still_not_met_on_the_repeat_fails_a_must(self) -> None:
        silent = {"id": "c1", "verdict": "not_met", "quote": None, "missing": None}
        repeat = _answer(_not_met("c1", "No base case."))
        records = settle_verdicts(_ONE, _one(silent), repeat, work=_WORK, earlier={})
        c1 = records[0]
        assert (c1.verdict, c1.quote_not_found, c1.missing) == (
            NOT_MET,
            False,
            "No base case.",
        )
        assert (
            is_passed(records, layer=AUTHOR, author_musts=_own_musts(records)) is False
        )

    def test_a_met_on_a_quote_the_work_lacks_taken_back_is_not_met(self) -> None:
        # Narrowed 2026-11-07: the model most likely erred the first time.
        first = _one(_met("c1", _ABSENT))
        assert items_to_ask_again(first, _WORK) == (
            RepeatItem("c1", RepeatReason.QUOTE_NOT_FOUND),
        )
        repeat = _answer(_not_met("c1", "No memoisation in the work."))
        records = settle_verdicts(_ONE, first, repeat, work=_WORK, earlier={})
        assert records[0] == VerdictRecord(
            item_id="c1",
            item_kind=VerdictItemKind.CRITERION,
            weight=WeightCategory.MUST,
            verdict=NOT_MET,
            model_verdict=NOT_MET,
            missing="No memoisation in the work.",
            retried=True,
            first_model_verdict=MET,
            repeat_reason=RepeatReason.QUOTE_NOT_FOUND,
        )
        assert (
            is_passed(records, layer=AUTHOR, author_musts=_own_musts(records)) is False
        )
        # 2 (c3) of 5 -> 40.
        assert score_percent(records) == 40

    def test_a_too_short_met_the_work_lacks_taken_back_is_not_met(self) -> None:
        # Closed by the third commit: too short AND not in the work — the
        # model most likely erred, as on a quote not found.
        absent = "x = 9"
        assert not _WORK.is_in_a_line(absent)
        first = _one(_met("c1", absent))
        assert items_to_ask_again(first, _WORK) == (
            RepeatItem("c1", RepeatReason.QUOTE_TOO_SHORT),
        )
        repeat = _answer(_not_met("c1", "No base case."))
        records = settle_verdicts(_ONE, first, repeat, work=_WORK, earlier={})
        assert records[0] == VerdictRecord(
            item_id="c1",
            item_kind=VerdictItemKind.CRITERION,
            weight=WeightCategory.MUST,
            verdict=NOT_MET,
            model_verdict=NOT_MET,
            missing="No base case.",
            retried=True,
            first_model_verdict=MET,
            repeat_reason=RepeatReason.QUOTE_TOO_SHORT,
        )
        assert (
            is_passed(records, layer=AUTHOR, author_musts=_own_musts(records)) is False
        )
        # 2 (c3) of 5 -> 40.
        assert score_percent(records) == 40

    @pytest.mark.parametrize(
        ("quote", "reason"),
        [
            (None, RepeatReason.NO_QUOTE),
            # Line 4 cut in two: its text IS in a line of the work.
            (
                "return fibonacci(n - 1)\n+ fibonacci(n - 2)",
                RepeatReason.QUOTE_NOT_ONE_LINE,
            ),
            # The long comment line, whole: in the work, but too long a quote.
            (_LONG_LINE, RepeatReason.QUOTE_TOO_LONG),
        ],
        ids=["no-quote", "two-lines", "too-long"],
    )
    def test_a_met_taken_back_after_another_quote_defect_is_not_met(
        self, quote: str | None, reason: RepeatReason
    ) -> None:
        # Only the length, with the quote in the work, makes a take-back
        # unconfirmed: a quote in the work with another defect does not.
        work = SubmittedWork(
            [WorkFile("fibonacci.py", _SOLUTION + _LONG_LINE + "\n", True)]
        )
        if quote is not None:
            assert work.is_in_a_line(quote)
        said = {"id": "c1", "verdict": "met", "quote": quote, "missing": None}
        first = _one(said)
        assert items_to_ask_again(first, work) == (RepeatItem("c1", reason),)
        repeat = _answer(_not_met("c1", "No base case."))
        records = settle_verdicts(_ONE, first, repeat, work=work, earlier={})
        c1 = records[0]
        assert (c1.verdict, c1.model_verdict, c1.quote_not_found) == (
            NOT_MET,
            NOT_MET,
            False,
        )
        assert (c1.quote, c1.missing) == (None, "No base case.")
        assert (
            is_passed(records, layer=AUTHOR, author_musts=_own_musts(records)) is False
        )

    def test_a_not_met_on_a_met_that_stood_is_not_a_take_back(self) -> None:
        # Only a quote's reason makes a "not met" unconfirmed.
        first = _one(_met("c1", "def fibonacci(n):"))
        assert items_to_ask_again(first, _WORK) == ()
        repeat = _answer(_not_met("c1", "No base case."))
        records = settle_verdicts(_ONE, first, repeat, work=_WORK, earlier={})
        c1 = records[0]
        assert (c1.verdict, c1.model_verdict, c1.quote_not_found) == (
            NOT_MET,
            NOT_MET,
            False,
        )
        assert (
            is_passed(records, layer=AUTHOR, author_musts=_own_musts(records)) is False
        )


class TestTracesOfTheCalls:
    """2026-11-16: which call a verdict stands on, and the model's first word.

    Traces for the database, not rules: a row's verdict, flags and quote are
    those of the same answers without them (``TestRepeat`` above).
    """

    _FIRST_CALL = uuid.UUID("01999999-0000-7000-8000-0000000000c1")
    _REPEAT_CALL = uuid.UUID("01999999-0000-7000-8000-0000000000c2")

    def _settle_with_calls(
        self, repeat: EvaluationAnswer | None
    ) -> dict[str, VerdictRecord]:
        records = settle_verdicts(
            _LIST,
            TestRepeat._FIRST,
            repeat,
            work=_WORK,
            earlier={},
            first_call_id=self._FIRST_CALL,
            repeat_call_id=self._REPEAT_CALL if repeat is not None else None,
        )
        return {record.item_id: record for record in records}

    def test_an_item_not_asked_again_names_the_first_call(self) -> None:
        settled = self._settle_with_calls(_answer(_not_met("c2.p1"), _not_met("c2.p2")))

        for item in ("c1", "c3", "c4", "c5.p1"):
            assert settled[item].answered_by_call_id == self._FIRST_CALL
            assert settled[item].first_model_verdict is None

    def test_a_retried_item_settled_on_the_repeat_names_the_repeat(self) -> None:
        settled = self._settle_with_calls(_answer(_not_met("c2.p1"), _not_met("c2.p2")))

        c2p1 = settled["c2.p1"]
        assert c2p1.answered_by_call_id == self._REPEAT_CALL
        # The repeat changed the model's word: "met" first, "not met" after.
        assert (c2p1.first_model_verdict, c2p1.model_verdict) == (MET, NOT_MET)

    def test_a_retried_item_settled_on_its_first_word_names_the_first(
        self,
    ) -> None:
        # _word_to_settle keeps the first "met" of a too-short quote that is
        # in the work, taken back on the repeat: the first call answered it.
        settled = self._settle_with_calls(_answer(_not_met("c2.p1"), _not_met("c2.p2")))

        c2p2 = settled["c2.p2"]
        assert c2p2.repeat_reason is RepeatReason.QUOTE_TOO_SHORT
        assert c2p2.answered_by_call_id == self._FIRST_CALL
        assert (c2p2.first_model_verdict, c2p2.model_verdict) == (MET, MET)

    def test_a_criterion_derived_from_its_points_names_no_call(self) -> None:
        settled = self._settle_with_calls(None)

        for criterion in ("c2", "c5"):
            assert settled[criterion].model_verdict is None
            assert settled[criterion].answered_by_call_id is None
            assert settled[criterion].first_model_verdict is None

    def test_the_traces_do_not_change_what_is_settled(self) -> None:
        repeat = _answer(_not_met("c2.p1"), _not_met("c2.p2"))
        with_calls = self._settle_with_calls(repeat)
        without = _settle(TestRepeat._FIRST, repeat)

        assert with_calls.keys() == without.keys()
        for item, record in with_calls.items():
            assert replace(record, answered_by_call_id=None) == without[item], item

    def test_without_ids_no_call_is_named(self) -> None:
        settled = _settle(
            TestRepeat._FIRST, _answer(_not_met("c2.p1"), _not_met("c2.p2"))
        )

        assert {record.answered_by_call_id for record in settled.values()} == {None}


def test_documentation_examples_run() -> None:
    results = doctest.testmod(criteria_verdicts, verbose=False)
    assert results.attempted > 0, "the module's documentation lost its examples"
    assert results.failed == 0
