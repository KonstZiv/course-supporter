"""One projection decides what a stored review is (task 04, block B3).

``curated_structure`` is the only place that reads ``review_result`` and says
"this is a version-1 review structure". Both outward surfaces — the portal
detail and the ``reviewed`` webhook — go through it, so neither can grow its own
idea of what the column holds.

The column holds two different things. A pre-rebuild review put the Mentor's
layered working notes there, and those never leave the service. A version-1
review puts a structure there, and a structure is not a trace: every field of it
is written to be read by the student. The version key answers which, so nothing
here guesses from content.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock

import pytest
from structlog.testing import capture_logs

from course_supporter.api.routes._portal_shared import (
    curated_structure,
    curated_verdict,
)
from course_supporter.api.schemas import PortalVerdict
from course_supporter.homework.review_assembler import assemble_review
from course_supporter.homework.test_scoring import score_percent
from course_supporter.homework.webhook import build_reviewed_payload
from course_supporter.models import review_structure
from course_supporter.models.review_schema import REVIEW_SCHEMA_VERSION
from course_supporter.models.review_structure import ReviewStructureV1, Verdict

A_STRUCTURE = ReviewStructureV1(
    schema_version=REVIEW_SCHEMA_VERSION,
    language="ukr",
    verdict=Verdict(passed=True, why="Усе, про що просили, на місці."),
)

# What today's Mentor writes: a layered internal trace, no version key.
A_PRE_REBUILD_TRACE: dict[str, Any] = {
    "verdict": {"passed": True, "correctness": "correct"},
    "layers": {"node": "INTERNAL — secret layered judgment"},
    "denoised_score": 87,
}


def _submission(review_result: dict[str, Any] | None) -> MagicMock:
    sub = MagicMock()
    sub.id = uuid.uuid4()
    sub.score = 87
    sub.review_markdown = "## Good work"
    sub.response_language = "uk"
    sub.review_result = review_result
    sub.created_at = datetime.now(UTC)
    return sub


class TestWhatItReads:
    def test_a_version_1_review_comes_back_whole(self) -> None:
        stored = A_STRUCTURE.model_dump()

        assert curated_structure(stored) == A_STRUCTURE

    def test_a_pre_rebuild_trace_is_not_a_structure(self) -> None:
        """The layered notes stay inside, refused BY THE VERSION KEY.

        The silence matters as much as the None. Without the version check the
        answer would still be None — the trace cannot validate as a structure —
        but it would arrive as a logged error, and every pre-rebuild review in
        production would write one on every read. Asserting only the None left
        that mutation green; this is the missing target.
        """
        with capture_logs() as logs:
            result = curated_structure(A_PRE_REBUILD_TRACE)

        assert result is None
        assert logs == []

    def test_nothing_stored_reads_as_nothing(self) -> None:
        assert curated_structure(None) is None
        assert curated_structure({}) is None

    def test_an_unknown_version_is_refused_rather_than_guessed(self) -> None:
        """A version this code cannot assemble is not read as one it can."""
        future = {**A_STRUCTURE.model_dump(), "schema_version": "2"}

        assert curated_structure(future) is None

    def test_a_row_claiming_version_1_that_does_not_validate_is_logged(self) -> None:
        """Our own bad data, not the student's problem.

        Raising would turn one bad row into a broken page; returning None
        without a word would make it unfindable. So: absent, and in the log.
        """
        broken = {"schema_version": REVIEW_SCHEMA_VERSION, "language": "not-a-code"}

        with capture_logs() as logs:
            result = curated_structure(broken)

        assert result is None
        assert [entry["event"] for entry in logs] == ["review_structure_invalid"]


class TestOneSourceForTwoSurfaces:
    def test_the_webhook_reads_the_structure_through_the_same_projection(
        self,
    ) -> None:
        student = MagicMock()
        student.external_id = "e-1"

        payload = build_reviewed_payload(_submission(A_STRUCTURE.model_dump()), student)

        assert payload.structure == A_STRUCTURE

    def test_the_webhook_sends_null_for_a_pre_rebuild_review(self) -> None:
        """Which is every review in production today."""
        student = MagicMock()
        student.external_id = "e-1"

        payload = build_reviewed_payload(_submission(A_PRE_REBUILD_TRACE), student)

        assert payload.structure is None

    def test_both_surfaces_agree_on_the_same_row(self) -> None:
        """The property the single projection exists for: a change of mind
        about what the column holds cannot reach one surface and miss the
        other, because there is no second place to change it."""
        from course_supporter.api.routes.portal_submissions import _to_detail

        submission = _submission(A_STRUCTURE.model_dump())
        submission.status = "completed"
        submission.original_filename = "solution.py"
        submission.snapshot_manifest = None
        submission.base_id = None
        student = MagicMock()
        student.external_id = "e-1"

        detail = _to_detail(submission)
        payload = build_reviewed_payload(submission, student)

        assert detail.structure == payload.structure == A_STRUCTURE


def _outcome(review_result: dict[str, Any] | None, score: int | None) -> tuple:
    """What each surface says about one row: the webhook's pair, the portal's."""
    submission = _submission(review_result)
    submission.score = score
    student = MagicMock()
    student.external_id = "e-1"
    review = build_reviewed_payload(submission, student).review
    return (review.passed, review.correctness), curated_verdict(
        review_result, score=score
    )


class TestAPreRebuildReviewReadsAsBefore:
    """Today's Mentor, on both surfaces, byte for byte (task 07, decision 14).

    The expected values are what the code gave before task 07 — frozen here,
    not recomputed — and the score is chosen so a version-1 reading would give
    a different answer: a trace is never read through the score.
    """

    @pytest.mark.parametrize(
        ("review_result", "score", "webhook", "portal"),
        [
            (
                A_PRE_REBUILD_TRACE,
                100,
                (True, "correct"),
                PortalVerdict(passed=True, correctness="correct"),
            ),
            (
                {"verdict": {"passed": False, "correctness": "incorrect"}},
                100,
                (False, "incorrect"),
                PortalVerdict(passed=False, correctness="incorrect"),
            ),
            (
                {"verdict": {"passed": True, "correctness": "partially_correct"}},
                0,
                (True, "partially_correct"),
                PortalVerdict(passed=True, correctness="partially_correct"),
            ),
            (
                {"verdict": {}},
                100,
                (False, "incorrect"),
                PortalVerdict(passed=False, correctness="incorrect"),
            ),
            ({"layers": {"node": "trace only"}}, 100, (False, "incorrect"), None),
            (None, 100, (False, "incorrect"), None),
        ],
        ids=["passed", "failed", "partial", "empty-verdict", "no-verdict", "no-review"],
    )
    def test_both_surfaces_give_what_they_gave(
        self,
        review_result: dict[str, Any] | None,
        score: int,
        webhook: tuple[bool, str],
        portal: PortalVerdict | None,
    ) -> None:
        assert _outcome(review_result, score) == (webhook, portal)


def _a_question(number: int, *, correct: bool) -> review_structure.TestQuestionResult:
    """One question of a test review; a wrong one shows its correct option."""
    return review_structure.TestQuestionResult(
        number=str(number),
        correct=correct,
        correct_answer=None
        if correct
        else [review_structure.TestOption(label="a", text="")],
    )


def _a_test_review(*, passed: bool | None, right: int, total: int) -> dict[str, Any]:
    """A version-1 test review as stored; ``passed=None``: no pass mark.

    ``total`` questions, the first ``right`` of them answered right; the score
    is the one the test would get, :func:`score_percent` of the two.
    """
    return ReviewStructureV1(
        schema_version=REVIEW_SCHEMA_VERSION,
        language="ukr",
        verdict=None if passed is None else Verdict(passed=passed),
        test=review_structure.TestSection(
            score=score_percent(right, total),
            questions=[
                _a_question(number, correct=number <= right)
                for number in range(1, total + 1)
            ],
        ),
    ).model_dump()


class TestTheOutcomeOfATest:
    """Version 1 (task 07, decision 14): passed by the pass mark, correctness by
    the counts of right answers — the same answer on the webhook and in the
    portal."""

    def test_a_passed_test_is_not_reported_incorrect(self) -> None:
        webhook, portal = _outcome(
            _a_test_review(passed=True, right=4, total=5), score_percent(4, 5)
        )

        assert webhook == (True, "partially_correct")
        assert portal == PortalVerdict(passed=True, correctness="partially_correct")

    def test_a_test_without_a_pass_mark_is_passed(self) -> None:
        """Nobody set a bar to fail, so a caller gating on it is not held back."""
        webhook, portal = _outcome(
            _a_test_review(passed=None, right=3, total=5), score_percent(3, 5)
        )

        assert webhook == (True, "partially_correct")
        assert portal == PortalVerdict(passed=True, correctness="partially_correct")

    def test_a_review_with_no_verdict_and_no_test_is_not_passed(self) -> None:
        """Only a test's missing verdict means "no bar"; any other stays False."""
        review = ReviewStructureV1(
            schema_version=REVIEW_SCHEMA_VERSION,
            language="ukr",
            progress="Третє завдання поспіль без зауважень до стилю.",
        ).model_dump()

        webhook, portal = _outcome(review, 90)

        assert webhook == (False, "partially_correct")
        assert portal == PortalVerdict(passed=False, correctness="partially_correct")

    def test_a_test_below_its_pass_mark_is_not_passed(self) -> None:
        webhook, portal = _outcome(
            _a_test_review(passed=False, right=2, total=5), score_percent(2, 5)
        )

        assert webhook == (False, "partially_correct")
        assert portal == PortalVerdict(passed=False, correctness="partially_correct")

    @pytest.mark.parametrize(
        ("right", "total", "expected"),
        [
            (5, 5, "correct"),
            (0, 5, "incorrect"),
            (1, 5, "partially_correct"),
            (1, 150, "partially_correct"),
        ],
    )
    def test_correctness_follows_the_counts(
        self, right: int, total: int, expected: str
    ) -> None:
        webhook, portal = _outcome(
            _a_test_review(passed=None, right=right, total=total),
            score_percent(right, total),
        )

        assert webhook[1] == expected
        assert portal is not None
        assert portal.correctness == expected

    def test_one_right_answer_of_150_is_partially_correct(self) -> None:
        """The score is rounded down to 0, yet one answer of 150 is right."""
        review = ReviewStructureV1(
            schema_version=REVIEW_SCHEMA_VERSION,
            language="ukr",
            test=review_structure.TestSection(
                score=0,
                questions=[
                    _a_question(number, correct=number == 1) for number in range(1, 151)
                ],
            ),
        ).model_dump()

        webhook, portal = _outcome(review, 0)

        assert webhook == (True, "partially_correct")
        assert portal == PortalVerdict(passed=True, correctness="partially_correct")


class TestABrokenVersionKey:
    """A version key that is not a string is our own bad data: no review."""

    def test_a_non_string_version_reads_as_no_review(self) -> None:
        broken: dict[str, Any] = {"schema_version": 1, "language": "ukr"}

        with capture_logs() as logs:
            assert curated_structure(broken) is None
            assert curated_verdict(broken, score=50) is None

        assert [e["event"] for e in logs] == ["review_schema_version_invalid"] * 2
        assert all("schema_version" not in e for e in logs)


def _a_text_review(*, passed: bool) -> dict[str, Any]:
    """A version-1 review of a text task, as its builder stores it (task 09b)."""
    return ReviewStructureV1(
        schema_version=REVIEW_SCHEMA_VERSION,
        language="ukr",
        verdict=Verdict(passed=passed, why="Причина вердикту за курсом."),
        new_remarks=[
            review_structure.Remark(
                what="Тестів немає.",
                why="Не видно, що крайній випадок працює.",
                todo="Додайте тест для порожнього списку.",
            )
        ],
    ).model_dump()


class TestTheOutcomeOfATextTask:
    """Task 09b, decision 17: a text task's review reads by the rule of a test.

    ``passed`` is its verdict — every "must" met — and ``correctness`` its
    score, the share of the met criteria's weights; the two are shown apart,
    so an accepted work with a criterion left undone is not "correct".
    """

    def test_accepted_with_a_criterion_undone_is_partially_correct(self) -> None:
        webhook, portal = _outcome(_a_text_review(passed=True), 66)

        assert webhook == (True, "partially_correct")
        assert portal == PortalVerdict(passed=True, correctness="partially_correct")

    def test_not_accepted_reads_its_verdict_not_its_score(self) -> None:
        """Every "must" undone and the rest done: not passed, yet not zero."""
        webhook, portal = _outcome(_a_text_review(passed=False), 40)

        assert webhook == (False, "partially_correct")
        assert portal == PortalVerdict(passed=False, correctness="partially_correct")

    @pytest.mark.parametrize(
        ("passed", "score", "expected"),
        [
            (True, 100, "correct"),
            (False, 0, "incorrect"),
            (True, 1, "partially_correct"),
        ],
    )
    def test_correctness_follows_the_score(
        self, passed: bool, score: int, expected: str
    ) -> None:
        webhook, portal = _outcome(_a_text_review(passed=passed), score)

        assert webhook == (passed, expected)
        assert portal == PortalVerdict(passed=passed, correctness=expected)


# A version-1 review as the database holds it before task 10, key for key as
# the old model dumped it: a reference is a title and a url, nothing else.
_STORED_REMARK: dict[str, Any] = {
    "what": "Пароль записано у вихідному коді.",
    "why": "Його побачить кожен, хто відкриє файл.",
    "todo": "Перенести пароль до змінної середовища.",
    "read": [{"title": "Секрети в коді", "url": "https://example.test/secrets"}],
    "position": {"kind": "video", "value": "03:41"},
}
STORED_BEFORE_TASK_10: dict[str, Any] = {
    "schema_version": "1",
    "language": "ukr",
    "verdict": {"passed": False, "why": "Дві з трьох вимог виконано."},
    "test": None,
    "fixed": [],
    "new_remarks": [_STORED_REMARK],
    "open": [],
    "broken": [],
    "mentor_voice": None,
    "replies": [],
    "verification": None,
    "progress": "Третє завдання поспіль без зауважень до стилю.",
}


class TestAReviewStoredBeforeTask10:
    """Lock a (task 10, K4): both surfaces read a stored review as before.

    And lock h of K6: after the rule that a reference points somewhere
    (an address or a fragment), the same stored review still reads, prints
    and passes the projection unchanged; a reference that points nowhere
    makes the row bad data, read as absent.
    """

    def test_after_k6_it_reads_prints_and_passes_as_before(self) -> None:
        structure = curated_structure(STORED_BEFORE_TASK_10)

        assert structure is not None
        assert structure.model_dump(mode="json") == STORED_BEFORE_TASK_10 | {
            "new_remarks": [
                _STORED_REMARK
                | {
                    "read": [
                        _STORED_REMARK["read"][0]
                        | {
                            "position": None,
                            "excerpt": None,
                            "segment_id": None,
                            "later_in_course": False,
                        }
                    ]
                }
            ]
        }
        assert (
            "- **Де почитати:** [Секрети в коді](https://example.test/secrets)"
            in assemble_review(structure).splitlines()
        )

    def test_a_reference_pointing_nowhere_makes_the_row_absent(self) -> None:
        remark = {**_STORED_REMARK, "read": [{"title": "Секрети в коді"}]}
        stored = {**STORED_BEFORE_TASK_10, "new_remarks": [remark]}

        with capture_logs() as logs:
            assert curated_structure(stored) is None

        assert [e["event"] for e in logs] == ["review_structure_invalid"]

    def test_it_passes_the_projection(self) -> None:
        structure = curated_structure(STORED_BEFORE_TASK_10)

        assert structure is not None
        assert structure.new_remarks[0].read[0].url == "https://example.test/secrets"

    def test_the_webhook_carries_it(self) -> None:
        student = MagicMock()
        student.external_id = "e-1"

        payload = build_reviewed_payload(_submission(STORED_BEFORE_TASK_10), student)

        assert payload.structure == curated_structure(STORED_BEFORE_TASK_10)
        assert (payload.review.passed, payload.review.correctness) == (
            False,
            "partially_correct",
        )

    def test_without_references_the_webhook_sends_the_same_keys(self) -> None:
        """Every review stored today: no builder writes a reference yet, so the
        payload of each is the stored structure, key for key."""
        remark = {key: value for key, value in _STORED_REMARK.items() if key != "read"}
        stored = {**STORED_BEFORE_TASK_10, "new_remarks": [{**remark, "read": []}]}
        student = MagicMock()
        student.external_id = "e-1"

        sent = build_reviewed_payload(_submission(stored), student).model_dump(
            mode="json"
        )

        assert sent["structure"] == stored

    def test_a_stored_reference_keeps_its_keys_and_gains_only_defaults(self) -> None:
        """The additive change in full: what was there is sent as it was, and
        the four new fields arrive with their defaults."""
        student = MagicMock()
        student.external_id = "e-1"

        sent = build_reviewed_payload(
            _submission(STORED_BEFORE_TASK_10), student
        ).model_dump(mode="json")

        (reference,) = sent["structure"]["new_remarks"][0]["read"]
        assert reference == {
            "title": "Секрети в коді",
            "url": "https://example.test/secrets",
            "position": None,
            "excerpt": None,
            "segment_id": None,
            "later_in_course": False,
        }
