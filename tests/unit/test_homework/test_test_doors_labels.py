"""The door matches each answer to its question's own labels (G-69, part 2).

A capital and a small letter of one alphabet are one label. A letter of another
alphabet that only looks the same is no option of the question: a Latin ``B``
in a test with Cyrillic labels is refused, not quietly read as ``в``.
"""

from __future__ import annotations

import types
from collections.abc import Iterator, Sequence
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from course_supporter.homework.test_doors import DoorCode, check_test_answers
from course_supporter.homework.test_object import (
    PublishedBody,
    PublishedOption,
    PublishedQuestion,
)
from course_supporter.homework.test_text import canonical_label

CYRILLIC_A = "\N{CYRILLIC SMALL LETTER A}"
CYRILLIC_BE = "\N{CYRILLIC SMALL LETTER BE}"
CYRILLIC_VE = "\N{CYRILLIC SMALL LETTER VE}"
CYRILLIC_GHE = "\N{CYRILLIC SMALL LETTER GHE}"
CYRILLIC_LABELS = (CYRILLIC_A, CYRILLIC_BE, CYRILLIC_VE, CYRILLIC_GHE)
LATIN_LABELS = ("a", "b", "c", "d")


def _published(labels: Sequence[str]) -> types.SimpleNamespace:
    """A published version: question ``1`` with these labels, the first right."""
    body = PublishedBody(
        questions=(
            PublishedQuestion(
                number="1",
                text="Question?",
                options=tuple(
                    PublishedOption(label=label, text="", correct=index == 0)
                    for index, label in enumerate(labels)
                ),
            ),
        )
    )
    return types.SimpleNamespace(content_digest="d" * 64, body=body.to_jsonb())


@pytest.fixture(autouse=True)
def _tests_on_the_new_path() -> Iterator[None]:
    with patch(
        "course_supporter.homework.test_doors.new_path_serves_tests",
        return_value=True,
    ):
        yield


def _check(
    labels: Sequence[str], answers: dict[str, list[str]]
) -> dict[str, list[str]]:
    return check_test_answers(_published(labels), answers, None)  # type: ignore[arg-type]


def _refused(labels: Sequence[str], answers: dict[str, list[str]]) -> HTTPException:
    with pytest.raises(HTTPException) as caught:
        _check(labels, answers)
    return caught.value


class TestALookAlikeOfAnotherAlphabet:
    def test_a_latin_twin_in_a_cyrillic_test_is_refused(self) -> None:
        refusal = _refused(CYRILLIC_LABELS, {"1": ["B"]})

        assert refusal.status_code == 422
        assert refusal.detail["code"] == DoorCode.ANSWERS_DO_NOT_MATCH_TEST.value

    def test_a_small_latin_twin_in_a_cyrillic_test_is_refused(self) -> None:
        refusal = _refused(CYRILLIC_LABELS, {"1": ["a"]})

        assert refusal.status_code == 422
        assert refusal.detail["code"] == DoorCode.ANSWERS_DO_NOT_MATCH_TEST.value


class TestACapitalOfTheSameAlphabet:
    def test_a_capital_in_a_latin_test_is_its_option(self) -> None:
        assert _check(LATIN_LABELS, {"1": ["B"]}) == {"1": ["b"]}

    def test_a_cyrillic_capital_in_a_cyrillic_test_is_its_option(self) -> None:
        answers = {"1": ["\N{CYRILLIC CAPITAL LETTER VE}"]}

        assert _check(CYRILLIC_LABELS, answers) == {"1": [CYRILLIC_VE]}

    def test_spaces_and_a_closing_parenthesis_do_not_matter(self) -> None:
        assert _check(CYRILLIC_LABELS, {"1": [f" {CYRILLIC_VE}) "]}) == {
            "1": [CYRILLIC_VE]
        }

    def test_a_capital_twin_in_a_latin_test_is_stored_canonical(self) -> None:
        """Matched as its own Latin option, stored as every key is: canonical."""
        assert _check(LATIN_LABELS, {"1": ["A"]}) == {"1": [canonical_label("a")]}


class TestWhatIsNotAnAnswer:
    def test_a_lone_parenthesis_is_no_answer(self) -> None:
        assert _check(CYRILLIC_LABELS, {"1": [")"]}) == {"1": []}

    def test_a_refusal_names_every_label_of_the_test(self) -> None:
        refusal = _refused(CYRILLIC_LABELS, {"1": ["z"]})

        assert refusal.detail["code"] == DoorCode.ANSWERS_DO_NOT_MATCH_TEST.value
        details = refusal.detail["details"]
        assert "1: z" in details
        assert f"this test's labels: {', '.join(CYRILLIC_LABELS)}." in details


class TestTheCanonicalLabelIsUnchanged:
    def test_canonical_label_gives_what_it_gave_before(self) -> None:
        """Stored key digests depend on it; recorded from the code before G-69."""
        labels = [
            CYRILLIC_A,
            " \N{CYRILLIC CAPITAL LETTER A}) ",
            "a",
            "B.",
            CYRILLIC_VE,
            "b",
        ]

        assert [canonical_label(label) for label in labels] == [
            CYRILLIC_A,
            CYRILLIC_A,
            CYRILLIC_A,
            CYRILLIC_VE,
            CYRILLIC_VE,
            "b",
        ]
