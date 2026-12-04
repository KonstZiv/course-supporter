"""The rung of a hint (task 12b): the pure rule, branch by branch.

The rule of the product owner's brief of 2026-12-03, per criterion:

* ``new`` → 1;
* ``open`` → min(3, the earlier attempt's rung + 1 + R), a row without a rung
  read as 1;
* ``broken`` → the highest rung over the earlier attempts at the same version
  against the same list, at least 1;
* credited (``fixed``, or no state) → none.

R is 1 when the student wrote a reply on the topic under the remark of the
criterion or of one of its points after the earlier attempt's review — the
kind of reply does not matter, a hostile one and one off the topic give
nothing, and many give R once. No database: the reads the stage makes and the
rung it writes are pinned in
``tests/integration/test_criteria_evaluation_stage_db.py``.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from course_supporter.criteria_kinds import (
    VerdictItemKind,
    VerdictValue,
    WeightCategory,
)
from course_supporter.homework.criteria_verdicts import (
    MAX_HINT_RUNG,
    hint_rung,
    replied_on_topic,
    with_hint_rungs,
)
from course_supporter.remark_kinds import CommentKind, CommentTopic, RemarkState
from course_supporter.storage.submission_verdict_repository import VerdictRecord

NEW, OPEN, FIXED, BROKEN = (
    RemarkState.NEW,
    RemarkState.OPEN,
    RemarkState.FIXED,
    RemarkState.BROKEN,
)


def _open(earlier: int | None, *, replied: bool = False) -> int | None:
    return hint_rung(OPEN, earlier=earlier, highest=None, replied=replied)


def _broken(highest: int | None, *, earlier: int | None = None) -> int | None:
    return hint_rung(BROKEN, earlier=earlier, highest=highest, replied=False)


def _reply(
    item_id: str,
    topic: CommentTopic | None = CommentTopic.ON_TOPIC,
    kind: CommentKind = CommentKind.QUESTION,
) -> SimpleNamespace:
    return SimpleNamespace(item_id=item_id, topic=topic, kind=kind)


def _record(
    item_id: str,
    state: RemarkState | None,
    weight: WeightCategory = WeightCategory.MUST,
) -> VerdictRecord:
    point = "." in item_id
    credited = state in {None, FIXED}
    verdict = VerdictValue.MET if credited else VerdictValue.NOT_MET
    return VerdictRecord(
        item_id,
        VerdictItemKind.POINT if point else VerdictItemKind.CRITERION,
        None if point else weight,
        verdict,
        verdict,
        remark_state=state,
    )


class TestNew:
    @pytest.mark.parametrize("replied", [False, True])
    def test_a_new_remark_starts_on_the_first_rung(self, replied: bool) -> None:
        assert hint_rung(NEW, earlier=None, highest=None, replied=replied) == 1

    def test_a_new_remark_starts_on_the_first_whatever_came_before(self) -> None:
        """New on a later attempt — the item was credited, or not on the list:
        no earlier rung lifts it."""
        assert hint_rung(NEW, earlier=3, highest=3, replied=True) == 1


class TestOpen:
    @pytest.mark.parametrize(("earlier", "rung"), [(1, 2), (2, 3)])
    def test_open_without_a_reply_climbs_one_rung(
        self, earlier: int, rung: int
    ) -> None:
        assert _open(earlier) == rung

    def test_open_with_a_reply_on_the_topic_climbs_two_rungs(self) -> None:
        assert _open(1, replied=True) == 3

    @pytest.mark.parametrize(
        ("earlier", "replied"),
        [(2, True), (3, False), (3, True)],
        ids=["two-and-a-reply", "three", "three-and-a-reply"],
    )
    def test_open_never_goes_past_the_third_rung(
        self, earlier: int, replied: bool
    ) -> None:
        assert _open(earlier, replied=replied) == MAX_HINT_RUNG == 3

    @pytest.mark.parametrize(("replied", "rung"), [(False, 2), (True, 3)])
    def test_open_after_a_row_without_a_rung_climbs_from_the_first(
        self, replied: bool, rung: int
    ) -> None:
        """A row written before the rung reads as the first rung."""
        assert _open(None, replied=replied) == rung

    def test_open_climbs_from_the_earlier_attempt_not_the_highest(self) -> None:
        assert hint_rung(OPEN, earlier=1, highest=3, replied=False) == 2


class TestBroken:
    @pytest.mark.parametrize("highest", [1, 2, 3])
    def test_broken_comes_back_on_the_highest_rung_it_reached(
        self, highest: int
    ) -> None:
        assert _broken(highest) == highest

    def test_broken_without_an_earlier_rung_is_on_the_first(self) -> None:
        assert _broken(None) == 1

    def test_broken_reads_the_highest_not_the_earlier_attempt(self) -> None:
        """The earlier attempt credited it (no rung there); the one before
        reached the third."""
        assert _broken(3, earlier=None) == 3

    def test_a_reply_does_not_lift_a_broken_remark(self) -> None:
        assert hint_rung(BROKEN, earlier=None, highest=2, replied=True) == 2


class TestCredited:
    @pytest.mark.parametrize("state", [FIXED, None], ids=["fixed", "no-state"])
    def test_a_credited_criterion_has_no_rung(self, state: RemarkState | None) -> None:
        assert hint_rung(state, earlier=3, highest=3, replied=True) is None


class TestTheReplyOnTheTopic:
    def test_many_replies_under_one_criterion_give_it_r_once(self) -> None:
        """R is at most 1: a set of criteria, not a count of replies."""
        replies = [
            _reply("c3"),
            _reply("c3", kind=CommentKind.OBJECTION),
            _reply("c3.p1", kind=CommentKind.COMMENT),
            _reply("c3.p2"),
        ]
        assert replied_on_topic(replies) == {"c3"}
        assert _open(1, replied="c3" in replied_on_topic(replies)) == 3

    def test_a_reply_under_a_point_gives_r_to_its_criterion(self) -> None:
        assert replied_on_topic([_reply("c3.p2")]) == {"c3"}

    @pytest.mark.parametrize(
        "topic",
        [CommentTopic.HOSTILE, CommentTopic.OFF_TOPIC, None],
        ids=["hostile", "off-topic", "not-judged"],
    )
    def test_a_reply_not_on_the_topic_gives_no_r(
        self, topic: CommentTopic | None
    ) -> None:
        assert replied_on_topic([_reply("c3", topic), _reply("c3.p1", topic)]) == set()

    @pytest.mark.parametrize(
        "kind", [CommentKind.QUESTION, CommentKind.OBJECTION, CommentKind.COMMENT]
    )
    def test_the_kind_of_a_reply_on_the_topic_does_not_matter(
        self, kind: CommentKind
    ) -> None:
        assert replied_on_topic([_reply("c3", kind=kind)]) == {"c3"}


class TestTheRecordsToStore:
    def test_each_criterion_gets_its_rung_and_a_point_none(self) -> None:
        records = [
            _record("c1", NEW),
            _record("c2", OPEN),
            _record("c2.p1", OPEN),
            _record("c3", OPEN),
            _record("c4", BROKEN),
            _record("c5", FIXED),
            _record("c6", None),
        ]
        earlier = [
            SimpleNamespace(item_id="c2", hint_rung=1),
            SimpleNamespace(item_id="c2.p1", hint_rung=None),
            SimpleNamespace(item_id="c3", hint_rung=None),
            SimpleNamespace(item_id="c5", hint_rung=2),
        ]
        stored = with_hint_rungs(
            records,
            earlier=earlier,
            highest={"c2": 1, "c4": 2, "c5": 2},
            replies=[
                _reply("c2.p1"),
                _reply("c3", CommentTopic.HOSTILE),
                _reply("c3", CommentTopic.OFF_TOPIC),
            ],
        )
        assert {r.item_id: r.hint_rung for r in stored} == {
            "c1": 1,
            "c2": 3,
            "c2.p1": None,
            "c3": 2,
            "c4": 2,
            "c5": None,
            "c6": None,
        }

    def test_a_first_attempt_puts_every_unmet_criterion_on_the_first_rung(
        self,
    ) -> None:
        stored = with_hint_rungs(
            [_record("c1", NEW), _record("c1.p1", NEW), _record("c2", None)],
            earlier=None,
            highest={},
            replies=[],
        )
        assert [r.hint_rung for r in stored] == [1, None, None]

    def test_the_same_inputs_give_the_same_rungs(self) -> None:
        """A stage run again writes the rungs again as they were."""
        records = [_record("c1", OPEN), _record("c2", BROKEN)]
        earlier = [SimpleNamespace(item_id="c1", hint_rung=2)]

        def once() -> tuple[VerdictRecord, ...]:
            return with_hint_rungs(
                records, earlier=earlier, highest={"c2": 3}, replies=[]
            )

        assert once() == once()
        assert [r.hint_rung for r in once()] == [3, 3]


class TestTheMayTheWorkLacks:
    """A "may" the work does not have is outside the score and gets no remark
    (``is_optional_unmet``, DD-SP-DQ): no rung, whatever its state — the same
    rule the explanation and the review read."""

    @pytest.mark.parametrize("state", [NEW, OPEN, BROKEN])
    def test_an_unmet_may_gets_no_rung(self, state: RemarkState) -> None:
        stored = with_hint_rungs(
            [_record("c3", state, WeightCategory.MAY)],
            earlier=[SimpleNamespace(item_id="c3", hint_rung=2)],
            highest={"c3": 3},
            replies=[_reply("c3")],
        )

        assert [r.hint_rung for r in stored] == [None]

    @pytest.mark.parametrize("weight", [WeightCategory.MUST, WeightCategory.SHOULD])
    def test_another_weight_unmet_gets_its_rung(self, weight: WeightCategory) -> None:
        stored = with_hint_rungs(
            [_record("c3", OPEN, weight)],
            earlier=[SimpleNamespace(item_id="c3", hint_rung=1)],
            highest={},
            replies=[],
        )

        assert [r.hint_rung for r in stored] == [2]

    def test_an_unconfirmed_may_is_credited_and_has_no_rung(self) -> None:
        """The model said "met", no line bore it out: "not met" on the row,
        credited by the score — no remark either way."""
        unconfirmed = VerdictRecord(
            "c3",
            VerdictItemKind.CRITERION,
            WeightCategory.MAY,
            VerdictValue.NOT_MET,
            VerdictValue.MET,
            quote_not_found=True,
            remark_state=FIXED,
        )

        (stored,) = with_hint_rungs([unconfirmed], earlier=None, highest={}, replies=[])

        assert stored.hint_rung is None
