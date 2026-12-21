"""The state of a remark between attempts (task 12a, K2): the pure rule.

The product owner's table of 2026-11-16, row for row, and the rule of
"credited" it stands on — the score's own (:func:`is_credited`): met, or
unconfirmed. No database: which attempt is the earlier one is pinned in
``tests/integration/test_submission_verdict_repository_db.py``, the review's
sections in ``test_text_result.py``, and the whole walk in
``tests/integration/test_text_review_e2e_db.py``.
"""

from __future__ import annotations

import uuid
from dataclasses import fields, replace
from types import SimpleNamespace

import pytest

from course_supporter.criteria_kinds import (
    CriteriaLayer,
    VerdictItemKind,
    VerdictValue,
    WeightCategory,
)
from course_supporter.homework import criteria_verdicts
from course_supporter.homework.criteria_verdicts import (
    credited_items,
    is_credited,
    remark_states,
    score_percent,
    with_remark_states,
)
from course_supporter.remark_kinds import RemarkState
from course_supporter.storage.submission_verdict_repository import VerdictRecord

MET, NOT_MET = VerdictValue.MET, VerdictValue.NOT_MET


def _met(item_id: str = "c3") -> VerdictRecord:
    return _row(item_id, MET, MET)


def _not_met(item_id: str = "c3") -> VerdictRecord:
    return _row(item_id, NOT_MET, NOT_MET)


def _unconfirmed(item_id: str = "c3") -> VerdictRecord:
    """The model said "met" and no line of the work bore it out."""
    return _row(item_id, NOT_MET, MET, quote_not_found=True)


def _row(
    item_id: str,
    verdict: VerdictValue,
    model_verdict: VerdictValue,
    *,
    quote_not_found: bool = False,
) -> VerdictRecord:
    point = "." in item_id
    return VerdictRecord(
        item_id,
        VerdictItemKind.POINT if point else VerdictItemKind.CRITERION,
        None if point else WeightCategory.SHOULD,
        verdict,
        model_verdict,
        quote_not_found=quote_not_found,
    )


def _state(earlier: dict[str, bool] | None, row: VerdictRecord) -> RemarkState | None:
    return remark_states(earlier, [row])[row.item_id]


class TestTheTableRowByRow:
    """Each row of the table, credited by the score's rule."""

    @pytest.mark.parametrize(
        "earlier",
        [None, {"c1": True}],
        ids=["nothing-to-compare-with", "the-item-is-only-in-this-attempt"],
    )
    def test_no_earlier_word_and_not_credited_is_new(
        self, earlier: dict[str, bool] | None
    ) -> None:
        """A first attempt, one at another version of the task (both read
        ``None``), or an earlier attempt without the item — an author added
        a criterion."""
        assert _state(earlier, _not_met()) is RemarkState.NEW

    @pytest.mark.parametrize(
        "earlier",
        [None, {"c1": False}],
        ids=["nothing-to-compare-with", "the-item-is-only-in-this-attempt"],
    )
    def test_no_earlier_word_and_credited_has_no_state(
        self, earlier: dict[str, bool] | None
    ) -> None:
        assert _state(earlier, _met()) is None

    def test_not_credited_then_and_now_is_open(self) -> None:
        assert _state({"c3": False}, _not_met()) is RemarkState.OPEN

    def test_not_credited_then_and_credited_now_is_fixed(self) -> None:
        assert _state({"c3": False}, _met()) is RemarkState.FIXED

    def test_credited_then_and_not_now_is_broken(self) -> None:
        assert _state({"c3": True}, _not_met()) is RemarkState.BROKEN

    def test_credited_then_and_now_has_no_state(self) -> None:
        assert _state({"c3": True}, _met()) is None


class TestTheItems:
    def test_an_item_gone_since_the_earlier_attempt_has_no_state(self) -> None:
        """An author removed the criterion: nothing now to say a state of —
        and the items that are still here read as before."""
        states = remark_states({"c3": False, "c9": False}, [_not_met("c3")])

        assert states == {"c3": RemarkState.OPEN}

    def test_every_row_has_its_state_criteria_and_points_alike(self) -> None:
        earlier = {"c1": True, "c2": False, "c2.p1": False, "c3": False}
        rows = [
            _met("c1"),
            _not_met("c2"),
            _met("c2.p1"),
            _not_met("c2.p2"),
            _met("c3"),
            _not_met("c4"),
        ]

        assert remark_states(earlier, rows) == {
            "c1": None,
            "c2": RemarkState.OPEN,
            "c2.p1": RemarkState.FIXED,
            "c2.p2": RemarkState.NEW,
            "c3": RemarkState.FIXED,
            "c4": RemarkState.NEW,
        }

    def test_nothing_to_compare_with_leaves_only_the_new(self) -> None:
        """A first attempt: what is not credited is new, the rest has none —
        the review lays out everything as before the states."""
        rows = [_met("c1"), _not_met("c2"), _unconfirmed("c3")]

        assert remark_states(None, rows) == {
            "c1": None,
            "c2": RemarkState.NEW,
            "c3": None,
        }


class TestCreditedIsTheScoresRule:
    """Not a second rule: "credited" is what the score counts as met."""

    @pytest.mark.parametrize(
        ("row", "credited"),
        [(_met(), True), (_not_met(), False), (_unconfirmed(), True)],
        ids=["met", "not-met", "unconfirmed"],
    )
    def test_the_score_counts_exactly_the_credited(
        self, row: VerdictRecord, credited: bool
    ) -> None:
        assert is_credited(row) is credited
        assert score_percent([row]) == (100 if credited else 0)

    def test_unconfirmed_then_and_not_met_now_is_broken(self) -> None:
        earlier = credited_items([_unconfirmed()])

        assert earlier == {"c3": True}
        assert _state(earlier, _not_met()) is RemarkState.BROKEN

    def test_not_met_then_and_unconfirmed_now_is_fixed(self) -> None:
        assert _state(credited_items([_not_met()]), _unconfirmed()) is (
            RemarkState.FIXED
        )

    def test_a_point_is_credited_on_the_same_terms(self) -> None:
        assert credited_items(
            [_met("c2.p1"), _not_met("c2.p2"), _unconfirmed("c2.p3")]
        ) == {"c2.p1": True, "c2.p2": False, "c2.p3": True}


_LIST = uuid.UUID("00000000-0000-7000-8000-00000000000a")
_OTHER_LIST = uuid.UUID("00000000-0000-7000-8000-00000000000b")


def _on(
    records: list[VerdictRecord],
    layer: CriteriaLayer = CriteriaLayer.MODEL,
    source_id: uuid.UUID = _LIST,
) -> list[SimpleNamespace]:
    """The earlier attempt's rows: the records with the list they were judged
    against — the address a stored verdict carries."""
    return [
        SimpleNamespace(
            **{field.name: getattr(record, field.name) for field in fields(record)},
            criteria_layer=layer,
            criteria_source_id=source_id,
        )
        for record in records
    ]


def _stored(
    settled: tuple[VerdictRecord, ...], earlier: list[SimpleNamespace] | None
) -> tuple[VerdictRecord, ...]:
    """What the stage writes for ``settled`` judged against ``_LIST``."""
    return with_remark_states(
        settled,
        earlier,  # type: ignore[arg-type]
        criteria_layer=CriteriaLayer.MODEL,
        criteria_source_id=_LIST,
    )


class TestTheRecordsToStore:
    """What the evaluation stage writes: each record with its state."""

    def test_each_record_gets_its_items_state_and_nothing_else_moves(self) -> None:
        settled = (_met("c1"), _not_met("c2"), _met("c2.p1"), _not_met("c3"))
        earlier = _on([_not_met("c1"), _not_met("c2"), _met("c2.p1"), _met("c3")])

        stored = _stored(settled, earlier)

        assert [record.remark_state for record in stored] == [
            RemarkState.FIXED,
            RemarkState.OPEN,
            None,
            RemarkState.BROKEN,
        ]
        assert [replace(record, remark_state=None) for record in stored] == list(
            settled
        )

    def test_nothing_to_compare_with_writes_only_new(self) -> None:
        stored = _stored((_met("c1"), _not_met("c2")), None)

        assert [record.remark_state for record in stored] == [None, RemarkState.NEW]

    def test_the_same_records_and_rows_give_the_same_states(self) -> None:
        """A stage run again writes its states again as they were."""
        settled = (_met("c1"), _not_met("c2"))
        earlier = _on([_not_met("c1"), _met("c2")])

        assert _stored(settled, earlier) == _stored(settled, earlier)


class TestOnlyTheSameListIsComparedWith:
    """Z-5, finding 5 of the fourth pass: an item id is an item of ONE list.
    The earlier ``c2`` of another list — a list composed anew under the same
    version of the task, the author's edit — is not this ``c2``, so against
    it nothing was credited and nothing was open: what is not met is new."""

    SETTLED = (_met("c1"), _not_met("c2"))

    def test_the_same_list_keeps_the_states(self) -> None:
        earlier = _on([_not_met("c1"), _not_met("c2")])

        stored = _stored(self.SETTLED, earlier)

        assert [r.remark_state for r in stored] == [
            RemarkState.FIXED,
            RemarkState.OPEN,
        ]

    @pytest.mark.parametrize(
        ("layer", "source_id"),
        [
            (CriteriaLayer.MODEL, _OTHER_LIST),
            (CriteriaLayer.AUTHOR, _LIST),
            (CriteriaLayer.AUTHOR, _OTHER_LIST),
        ],
        ids=["recomposed", "other-layer", "authors-edit"],
    )
    def test_another_list_gives_new_and_nothing_more(
        self, layer: CriteriaLayer, source_id: uuid.UUID
    ) -> None:
        earlier = _on([_not_met("c1"), _not_met("c2")], layer, source_id)

        stored = _stored(self.SETTLED, earlier)

        assert [r.remark_state for r in stored] == [None, RemarkState.NEW]

    def test_the_rows_of_two_lists_are_not_mixed(self) -> None:
        """An earlier attempt re-judged on a new list holds rows of both; only
        those of this list count."""
        earlier = _on([_not_met("c2")], CriteriaLayer.MODEL, _OTHER_LIST) + _on(
            [_met("c1")]
        )

        stored = _stored(self.SETTLED, earlier)

        assert [r.remark_state for r in stored] == [None, RemarkState.NEW]


def test_the_states_are_the_four_words_of_the_table() -> None:
    """The words a stored state is written in (``remark_kinds``, the column's
    CHECK): the table's four, no other."""
    assert [state.value for state in RemarkState] == [
        "new",
        "open",
        "fixed",
        "broken",
    ]


def test_the_verdict_rules_were_raised_for_the_states() -> None:
    """The states change what a review says: the version moved 6 -> 7, so a
    review written before them is never given again as a copy."""
    assert criteria_verdicts.VERDICT_RULES_VERSION >= 7


def _may(verdict: VerdictValue, item_id: str = "c5") -> VerdictRecord:
    """A "may": the criterion the author called optional."""
    return VerdictRecord(
        item_id, VerdictItemKind.CRITERION, WeightCategory.MAY, verdict, verdict
    )


class TestAnOptionalItemGivesNoState:
    """Z-5, findings 10 and 11 of the fourth pass: a "may" the work does not
    have is outside the score and gets no remark (DD-SP-DQ). A state would
    put it in a section of the review — "still open", "fixed" — about a thing
    the student was never told."""

    @pytest.mark.parametrize(
        "earlier",
        [None, {"c5": False}, {"c5": True}],
        ids=["nothing-earlier", "not-credited-earlier", "credited-earlier"],
    )
    def test_a_may_not_met_now_has_no_state_whatever_it_was(
        self, earlier: dict[str, bool] | None
    ) -> None:
        assert _state(earlier, _may(NOT_MET)) is None

    def test_a_may_not_met_earlier_and_met_now_is_not_fixed(self) -> None:
        """Nothing was said about it earlier, so nothing is fixed."""
        earlier = credited_items([_may(NOT_MET)])

        assert _state(earlier, _may(MET)) is None

    def test_a_may_unconfirmed_is_left_out_as_well(self) -> None:
        """The score credits it, the remarks leave it out: it reads "not met"."""
        unconfirmed = VerdictRecord(
            "c5",
            VerdictItemKind.CRITERION,
            WeightCategory.MAY,
            NOT_MET,
            MET,
            quote_not_found=True,
        )

        assert _state(credited_items([_may(NOT_MET)]), unconfirmed) is None
        assert _state({"c5": True}, unconfirmed) is None

    def test_a_may_met_both_times_has_no_state_as_before(self) -> None:
        assert _state(credited_items([_may(MET)]), _may(MET)) is None

    def test_a_criterion_that_is_not_a_may_is_fixed_as_before(self) -> None:
        """The control: the same rows, a "should", and the table stands."""
        assert _state(credited_items([_not_met("c3")]), _met("c3")) is (
            RemarkState.FIXED
        )

    def test_the_earlier_may_not_met_is_not_a_word_the_earlier_attempt_said(
        self,
    ) -> None:
        assert credited_items([_may(NOT_MET), _not_met("c3")]) == {"c3": False}
