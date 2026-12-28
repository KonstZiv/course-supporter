"""The assembler writes one review in three languages (task 04, block B2).

``TestAcceptance::test_one_fixture_assembles_in_three_languages`` is the
end-to-end proof of this task's acceptance criterion under rule P1: one
structure, three snapshots, character for character, and no model called.

**The snapshots are not regenerated.** There is no flag here that rewrites
them, and none should be added: a snapshot a test can rewrite records what the
code does, not what the code should do, and the three files are the only place
the Persian and English wording is checked by something other than trust.
Changing them is an edit to the file, made on purpose, reviewed as text.

They live beside this file, in ``snapshots/``, because the difference between
expected and actual is read by eye in three languages — two of which the reader
cannot read at all. A diff of files can be read that way; a diff of a long
string inside an assert cannot.

Persian is here for one reason: it is the only right-to-left language on the
allowed list, so it is the only one whose snapshot would change if the
assembler ever grew a dependency on writing direction.
"""

from __future__ import annotations

import doctest
import re
from pathlib import Path
from typing import Any, get_args

import pytest

from course_supporter.homework import review_assembler
from course_supporter.homework.review_assembler import (
    MissingPhraseError,
    _literal,
    assemble_review,
)
from course_supporter.models import review_structure
from course_supporter.models.review_schema import REVIEW_SCHEMA_VERSION
from course_supporter.models.review_structure import (
    SECTION_ORDER,
    PassBasis,
    PassRule,
    Position,
    Reference,
    Remark,
    Reply,
    ReviewStructureV1,
    Verdict,
    Verification,
)
from course_supporter.phrasebook import phrases_for

SNAPSHOTS = Path(__file__).parent / "snapshots"

# Splits a phrase on its placeholders, so the literal parts can be looked for
# in the output whatever the placeholder was filled with.
_PLACEHOLDER = re.compile(r"\{[^{}]*\}")

# The three the task names: the source language, the fallback, and the one
# right-to-left language on the list.
SNAPSHOT_LANGUAGES = ("ukr", "eng", "fas")


def full_review(language: str) -> ReviewStructureV1:
    """A review that uses every phrase in the dictionary.

    Deliberately maximal: all ten sections, both halves of the verification,
    all three kinds of reply, one remark carrying each of the four kinds of
    position, and a test with a right answer, a wrong one with an explanation
    and a wrong one of two correct options with none. A fixture that exercised
    less would let a phrase rot unnoticed — the snapshot would still match, and
    the unused phrase would be wrong in sixty files before anyone found out.
    No real review carries a test beside remarks; this one does because it is a
    fixture of phrases, not of reviews.

    Every phrase but one: the verdict here fails, so ``verdict.passed`` is the
    single key this cannot reach, and ``test_every_phrase_is_used`` covers it
    with the one other review it needs.

    The bodies are English in every language on purpose: they stand for what a
    model writes, and this task's claim is about the words AROUND them.
    """
    return ReviewStructureV1(
        schema_version=REVIEW_SCHEMA_VERSION,
        language=language,
        verdict=Verdict(passed=False, why="Two of the four requirements are met."),
        test=review_structure.TestSection(
            score=50,
            questions=[
                review_structure.TestQuestionResult(number="1", correct=True),
                review_structure.TestQuestionResult(
                    number="2",
                    correct=False,
                    correct_answer=[
                        review_structure.TestOption(
                            label="б", text="The text the model sees in one call"
                        )
                    ],
                    explanation="The window is what the model reads at once.",
                ),
                review_structure.TestQuestionResult(
                    number="3",
                    correct=False,
                    correct_answer=[
                        review_structure.TestOption(label="а", text="Yes"),
                        review_structure.TestOption(label="в", text="Only with a key"),
                    ],
                ),
                review_structure.TestQuestionResult(number="4", correct=True),
            ],
            explanations_in_course_language=True,
            retry_offer=True,
        ),
        fixed=[
            Remark(
                what="The loop read past the end of the list.",
                why="It crashed on an empty input.",
                todo="It is fixed — the bound is now len(items).",
                position=Position(kind="file", value="main.py"),
            )
        ],
        new_remarks=[
            Remark(
                what="The password is written in the source.",
                why="Everyone who opens the file can see it.",
                todo="Move it into an environment variable.",
                read=[
                    Reference(title="Keeping secrets", url="https://example.test/s"),
                    Reference(title="Environment", url="https://example.test/e"),
                ],
                position=Position(kind="video", value="03:41"),
            ),
            Remark(
                what="The function does three things.",
                why="A reader has to hold all three at once.",
                todo="Split it where the comments already divide it.",
                position=Position(kind="paragraph", value="7"),
            ),
        ],
        open=[
            Remark(
                what="There are still no tests for the error path.",
                why="A change there would break silently.",
                todo="Add one test for the empty input.",
                position=Position(kind="slide", value="12"),
            )
        ],
        broken=[
            Remark(
                what="Sorting no longer keeps equal items in order.",
                why="It worked in the previous submission.",
                todo="Use a stable sort.",
            )
        ],
        mentor_voice="You are close. The structure is right; the details are not yet.",
        replies=[
            Reply(
                kind="question",
                said="Why is a global variable bad here?",
                answer="Because two parts of the program can change it at once.",
            ),
            Reply(
                kind="objection",
                said="The tutorial does it this way.",
                answer="It does, and it says that is for brevity, not for production.",
            ),
            Reply(
                kind="comment",
                said="This took me longer than I expected.",
                answer="It takes everyone longer. The second time it will not.",
            ),
        ],
        verification=Verification(
            by_run=[
                "The program starts and answers on the given input.",
                "The test for the empty input fails.",
            ],
            by_reading=[
                "The names follow the convention of the course.",
                "The error path is not covered.",
            ],
        ),
        progress="Third submission in a row with no remarks about style.",
    )


# The phrases that reach a reader not through this assembler's own phrases
# but as the text of a review's ``replies`` (task 12a, K4): the answers the
# explanation stage and the copy of the same work write, and what the builder
# shows in place of a hostile reply's words. Their use is locked in
# ``tests/integration/test_reply_stages_db.py`` and
# ``tests/integration/test_reply_answers_db.py``.
_THE_EXPLANATIONS_ANSWERS = frozenset(
    {
        "reply.work_only",
        "reply.hostile.fallback",
        "reply.off_topic.wrap_up",
        # M-61: the first sentence of an answer on the work, the code's.
        "reply.understood.question",
        "reply.understood.objection",
        "reply.understood.comment",
        "reply.said.withheld",
    }
)


class TestAcceptance:
    """Rule P1: the criterion of this task, proven end to end."""

    @pytest.mark.parametrize("language", SNAPSHOT_LANGUAGES)
    def test_one_fixture_assembles_in_three_languages(self, language: str) -> None:
        """One structure, three languages, character for character, no model.

        This is the acceptance test named in the task package: "a review is
        assembled from its structure by code, in three languages, with no
        synthesis". The snapshots are read, never written — see this module's
        docstring.
        """
        assembled = assemble_review(full_review(language))

        expected = (SNAPSHOTS / f"review_{language}.md").read_text(encoding="utf-8")
        assert assembled == expected

    def test_every_phrase_is_used(self) -> None:
        """Every key of the source reaches a reader through this assembler.

        A phrase nobody renders is a phrase nobody notices going wrong — and it
        was paid for in sixty languages. The reviews below are all it takes
        to reach every key: the maximal one, a passing verdict, which is the
        only thing the first cannot be at the same time, a course link, a
        review repeated for unchanged work (task 13), a verdict under each
        branch of the pass rule of a criteria list (2026-11-12), and a remark
        placed in a file — the maximal review places one only in ``fixed``,
        which prints no place (2026-12-15).
        """
        passed = ReviewStructureV1(
            schema_version=REVIEW_SCHEMA_VERSION,
            language="ukr",
            verdict=Verdict(passed=True, why="Everything asked for is there."),
        )
        rendered = (
            assemble_review(full_review("ukr"))
            + assemble_review(passed)
            + assemble_review(review_with_a_course_link("ukr"))
            + assemble_review(passed.model_copy(update={"unchanged_from_attempt": 1}))
            + assemble_review(
                passed.model_copy(
                    update={
                        "open": [
                            Remark(
                                what="W.",
                                why="Y.",
                                todo="T.",
                                position=Position(kind="file", value="main.py"),
                            )
                        ]
                    }
                )
            )
            + "".join(
                assemble_review(
                    passed.model_copy(
                        update={
                            "verdict": Verdict(
                                passed=basis.endswith(("_met", "_passed")),
                                why="Why.",
                                rule=PassRule(basis=basis, score=82, threshold=80),
                            )
                        }
                    )
                )
                for basis in get_args(PassBasis)
            )
        )

        source = phrases_for("ukr")
        unused = [
            key
            for key, phrase in source.items()
            if key not in _THE_EXPLANATIONS_ANSWERS
            and not all(
                part in rendered for part in _PLACEHOLDER.split(phrase) if part.strip()
            )
        ]

        assert unused == []
        assert source.keys() >= _THE_EXPLANATIONS_ANSWERS

    def test_no_provider_is_reachable_from_here(self) -> None:
        """The assembler imports nothing that could make a call.

        The snapshots would catch a call that changed the text, but not one
        that cost money and returned the same words.
        """
        source = Path(review_assembler.__file__).read_text(encoding="utf-8")

        for forbidden in ("llm", "provider", "stage_router", "httpx", "requests"):
            assert f"import {forbidden}" not in source
            assert f"from course_supporter.{forbidden}" not in source


def review_of_a_test(*, passed: bool | None) -> ReviewStructureV1:
    """A test's review as the builder writes it: a verdict and the questions.

    ``passed`` is the verdict, or ``None`` for a test with no pass mark — no
    verdict at all, and the score opens the test section instead.
    """
    return ReviewStructureV1(
        schema_version=REVIEW_SCHEMA_VERSION,
        language="ukr",
        verdict=None if passed is None else Verdict(passed=passed),
        test=review_structure.TestSection(
            score=60,
            questions=[
                review_structure.TestQuestionResult(number="1", correct=True),
                review_structure.TestQuestionResult(number="2", correct=True),
                review_structure.TestQuestionResult(
                    number="3",
                    correct=False,
                    correct_answer=[
                        review_structure.TestOption(
                            label="б",
                            text="Обсяг тексту, який модель бачить за один виклик",
                        )
                    ],
                    explanation=(
                        "Вікно — це те, що модель читає за один раз, а не те, "
                        "що вона пам'ятає між розмовами."
                    ),
                ),
                review_structure.TestQuestionResult(number="4", correct=True),
                review_structure.TestQuestionResult(
                    number="5",
                    correct=False,
                    correct_answer=[
                        review_structure.TestOption(label="в", text="Температура")
                    ],
                ),
            ],
            retry_offer=passed is False,
        ),
    )


class TestTheTestSection:
    """A test's review (task 07): the score at the top, then every question."""

    def test_a_test_review_reads_as_its_snapshot(self) -> None:
        """What the student of a failed test reads, character for character."""
        expected = (SNAPSHOTS / "review_test_ukr.md").read_text(encoding="utf-8")

        assert assemble_review(review_of_a_test(passed=False)) == expected

    def test_the_score_stands_under_the_verdict(self) -> None:
        lines = assemble_review(review_of_a_test(passed=True)).splitlines()

        verdict = lines.index("## Зараховано")
        assert lines[verdict + 1 : verdict + 3] == ["", "Бал: 60 %"]

    def test_without_a_pass_mark_the_score_opens_the_test_section(self) -> None:
        """No verdict to carry it, so the section does (03-BINDING 4.4, point 4)."""
        assembled = assemble_review(review_of_a_test(passed=None))
        lines = assembled.splitlines()

        heading = lines.index("## Питання тесту")
        assert lines[heading + 1 : heading + 3] == ["", "Бал: 60 %"]
        assert "Зараховано" not in assembled
        assert assembled.count("Бал: 60 %") == 1

    def test_the_offer_to_try_again_is_the_last_line_only_when_not_passed(
        self,
    ) -> None:
        failed = assemble_review(review_of_a_test(passed=False))
        passed = assemble_review(review_of_a_test(passed=True))

        assert failed.splitlines()[-1] == "Спробуйте пройти тест ще раз."
        assert "Спробуйте пройти тест ще раз." not in passed

    def test_the_course_language_line_appears_only_when_asked_for(self) -> None:
        review = review_of_a_test(passed=False)
        assert review.test is not None
        flagged = review.model_copy(
            update={
                "test": review.test.model_copy(
                    update={"explanations_in_course_language": True}
                )
            }
        )

        line = "Пояснення подано мовою курсу."
        assert line not in assemble_review(review)
        lines = assemble_review(flagged).splitlines()
        assert lines.count(line) == 1
        assert lines.index(line) < lines.index("**Питання 1:** Правильно"), (
            "said before the questions it is about"
        )

    def test_an_option_text_is_shown_literally(self) -> None:
        """The author's text is text: its own marks are not the review's markup."""
        review = ReviewStructureV1(
            schema_version=REVIEW_SCHEMA_VERSION,
            language="ukr",
            verdict=Verdict(passed=False),
            test=review_structure.TestSection(
                score=0,
                questions=[
                    review_structure.TestQuestionResult(
                        number="1",
                        correct=False,
                        correct_answer=[
                            review_structure.TestOption(
                                label="б", text="__init__ і *args"
                            )
                        ],
                    )
                ],
                retry_offer=True,
            ),
        )

        lines = assemble_review(review).splitlines()

        assert r"- **Правильна відповідь:** б) \_\_init\_\_ і \*args" in lines


class TestLiteral:
    """An author's text, escaped so that markdown shows it as written."""

    @pytest.mark.parametrize("mark", list(r"\`*_[]<>|~&"))
    def test_every_mark_is_escaped(self, mark: str) -> None:
        assert _literal(f"a{mark}b") == f"a\\{mark}b"

    @pytest.mark.parametrize("line_break", ["\r\n", "\n", "\r"])
    def test_a_line_break_is_one_space(self, line_break: str) -> None:
        assert _literal(f"a{line_break}b") == "a b"

    def test_other_punctuation_is_left_alone(self) -> None:
        assert _literal("f(a, b).") == "f(a, b)."


def review_with_a_course_link(
    language: str, *, url: str | None = None, later_in_course: bool = True
) -> ReviewStructureV1:
    """A remark whose reading is a course link (task 10): a recording, a time,
    an excerpt the markdown must not print, and a place later in the course.

    The snapshots above stay as they were: they hold no course link, which is
    lock a's other half — a review without the new fields prints as before.
    """
    return ReviewStructureV1(
        schema_version=REVIEW_SCHEMA_VERSION,
        language=language,
        new_remarks=[
            Remark(
                what="The password is written in the source.",
                why="Everyone who opens the file can see it.",
                todo="Move it into an environment variable.",
                read=[
                    Reference(
                        title="Environment variables",
                        url=url,
                        position=Position(kind="audio", value="1:02:05"),
                        excerpt="A password is never written in the code.",
                        segment_id="0192f6a0-0000-7000-8000-000000000001",
                        later_in_course=later_in_course,
                    )
                ],
            )
        ],
    )


# A version-1 review as the database holds it before task 10: a reference is a
# title and a url, nothing else. ``review_v1_stored_ukr.md`` is what the
# assembler of main printed for it BEFORE the change — generated once from the
# old code, never by this file.
STORED_BEFORE_TASK_10: dict[str, Any] = {
    "schema_version": "1",
    "language": "ukr",
    "verdict": {"passed": False, "why": "Дві з трьох вимог виконано."},
    "test": None,
    "fixed": [],
    "new_remarks": [
        {
            "what": "Пароль записано у вихідному коді.",
            "why": "Його побачить кожен, хто відкриє файл.",
            "todo": "Перенести пароль до змінної середовища.",
            "read": [
                {"title": "Секрети в коді", "url": "https://example.test/secrets"},
                {"title": "Змінні середовища", "url": "https://example.test/env"},
            ],
            "position": {"kind": "video", "value": "03:41"},
        }
    ],
    "open": [],
    "broken": [],
    "mentor_voice": None,
    "replies": [],
    "verification": None,
    "progress": "Третє завдання поспіль без зауважень до стилю.",
}


class TestAStoredVersion1Review:
    """Lock a: a review stored before task 10 prints byte for byte as before."""

    def test_it_prints_as_the_old_assembler_printed_it(self) -> None:
        review = ReviewStructureV1.model_validate(STORED_BEFORE_TASK_10)

        expected = (SNAPSHOTS / "review_v1_stored_ukr.md").read_text(encoding="utf-8")
        assert assemble_review(review) == expected


class TestCourseLinks:
    """Lock b: a course link prints its title, its place, and "later" when so."""

    def test_without_an_address_the_title_is_plain_text(self) -> None:
        assembled = assemble_review(review_with_a_course_link("ukr"))

        assert (
            "- **Де почитати:** Environment variables "
            "(аудіо, 1:02:05; Докладніше — далі в курсі)"
        ) in assembled.splitlines()
        assert "](" not in assembled

    def test_with_an_address_the_title_is_a_link(self) -> None:
        assembled = assemble_review(
            review_with_a_course_link(
                "eng", url="https://example.test/env", later_in_course=False
            )
        )

        assert (
            "- **Read more:** [Environment variables](https://example.test/env) "
            "(audio, 1:02:05)"
        ) in assembled.splitlines()
        assert "later in the course" not in assembled

    def test_later_in_course_alone(self) -> None:
        review = review_with_a_course_link("eng")
        remark = review.new_remarks[0]
        no_place = remark.read[0].model_copy(update={"position": None})
        review = review.model_copy(
            update={"new_remarks": [remark.model_copy(update={"read": [no_place]})]}
        )

        assert (
            "- **Read more:** Environment variables (More on this later in the course)"
        ) in assemble_review(review).splitlines()

    def test_the_excerpt_and_the_fragment_id_are_not_printed(self) -> None:
        """The portal shows the excerpt; the markdown names the place only."""
        assembled = assemble_review(review_with_a_course_link("ukr"))

        assert "never written in the code" not in assembled
        assert "0192f6a0" not in assembled

    @pytest.mark.parametrize("language", SNAPSHOT_LANGUAGES)
    def test_no_brace_survives_in_any_language(self, language: str) -> None:
        assembled = assemble_review(review_with_a_course_link(language))

        assert "{" not in assembled
        assert "}" not in assembled


def reading_of(*places: tuple[str, str]) -> list[Reference]:
    """Course links of the given materials and places, in that order."""
    return [
        Reference(
            title=title,
            position=Position(kind="paragraph", value=place),
            segment_id=f"segment-{number}",
        )
        for number, (title, place) in enumerate(places)
    ]


def read_line(read: list[Reference]) -> str:
    """The "read" line of a review whose one remark gives ``read``."""
    review = review_with_a_course_link("ukr")
    remark = review.new_remarks[0].model_copy(update={"read": read})
    assembled = assemble_review(review.model_copy(update={"new_remarks": [remark]}))
    [line] = [ln for ln in assembled.splitlines() if "Де почитати" in ln]
    return line.removeprefix("- **Де почитати:** ")


class TestOneMaterialIsNamedOnce:
    """M-64: the places of one material stand under one title."""

    def test_two_places_of_one_material_name_it_once(self) -> None:
        line = read_line(reading_of(("Функції", "3"), ("Функції", "7")))

        assert line == "Функції (абзац 3; абзац 7)"

    def test_materials_in_the_order_they_first_appear(self) -> None:
        line = read_line(reading_of(("A", "3"), ("B", "2"), ("A", "1")))

        assert line == "A (абзац 3; абзац 1), B (абзац 2)"

    def test_one_title_at_two_addresses_is_two_materials(self) -> None:
        first, second = reading_of(("A", "3"), ("A", "7"))
        read = [
            first.model_copy(update={"url": "https://example.test/1"}),
            second.model_copy(update={"url": "https://example.test/2"}),
        ]

        assert read_line(read) == (
            "[A](https://example.test/1) (абзац 3), "
            "[A](https://example.test/2) (абзац 7)"
        )

    def test_a_link_to_one_address_carries_every_place(self) -> None:
        read = [
            reference.model_copy(update={"url": "https://example.test/a"})
            for reference in reading_of(("A", "3"), ("A", "7"))
        ]

        assert read_line(read) == "[A](https://example.test/a) (абзац 3; абзац 7)"

    def test_later_in_the_course_is_another_entry_and_stands_last(self) -> None:
        now, later, again = reading_of(("A", "3"), ("A", "7"), ("A", "9"))
        read = [
            now,
            later.model_copy(update={"later_in_course": True}),
            again.model_copy(update={"later_in_course": True}),
        ]

        assert read_line(read) == (
            "A (абзац 3), A (абзац 7; абзац 9; Докладніше — далі в курсі)"
        )

    def test_the_same_place_is_printed_once(self) -> None:
        line = read_line(reading_of(("A", "3"), ("A", "3"), ("A", "7")))

        assert line == "A (абзац 3; абзац 7)"

    def test_a_place_that_holds_a_comma(self) -> None:
        read = [
            reference.model_copy(
                update={"position": Position(kind="video", value=value)}
            )
            for reference, value in zip(
                reading_of(("A", "1"), ("A", "2")), ("03:41", "05:00"), strict=True
            )
        ]

        assert read_line(read) == "A (відео, 03:41; відео, 05:00)"

    def test_a_reference_without_a_place_adds_nothing(self) -> None:
        placed, bare = reading_of(("A", "3"), ("A", "7"))
        bare = bare.model_copy(update={"position": None})

        assert read_line([bare, placed]) == "A (абзац 3)"
        assert read_line([bare, bare]) == "A"

    def test_the_structure_keeps_every_reference(self) -> None:
        review = review_with_a_course_link("ukr")
        read = reading_of(("A", "3"), ("A", "3"))
        remark = review.new_remarks[0].model_copy(update={"read": read})
        review = review.model_copy(update={"new_remarks": [remark]})
        before = review.model_dump()

        assemble_review(review)

        assert review.model_dump() == before


class TestPurity:
    def test_the_same_structure_gives_the_same_bytes(self) -> None:
        review = full_review("ukr")

        assert assemble_review(review) == assemble_review(review)

    def test_two_equal_structures_give_the_same_bytes(self) -> None:
        """Not the same object: the result depends on the value, not identity."""
        assert assemble_review(full_review("eng")) == assemble_review(
            full_review("eng")
        )

    def test_the_language_is_the_structures_and_nothing_else_decides_it(self) -> None:
        """There is no argument to pass a different one through."""
        ukr = assemble_review(full_review("ukr"))
        fas = assemble_review(full_review("fas"))

        assert ukr != fas
        assert "Рецензія" in ukr
        assert "Рецензія" not in fas


class TestSections:
    def test_a_review_with_one_section_carries_only_that_section(self) -> None:
        """All nine are optional, and a silent one leaves no empty heading."""
        review = ReviewStructureV1(
            schema_version=REVIEW_SCHEMA_VERSION,
            language="eng",
            progress="Third submission in a row with no remarks about style.",
        )

        assembled = assemble_review(review)

        expected = (SNAPSHOTS / "review_one_section_eng.md").read_text(encoding="utf-8")
        assert assembled == expected
        # No heading, no separator and no blank tail from the eight that are
        # silent: the difference between "optional" and "empty".
        assert assembled.count("##") == 1

    def test_the_sections_come_in_the_ratified_order(self) -> None:
        assembled = assemble_review(full_review("eng"))
        headings = [line for line in assembled.splitlines() if line.startswith("## ")]

        assert len(headings) == len(SECTION_ORDER)
        # The verdict's heading is the verdict itself; the other eight are the
        # section names, in order.
        assert headings[0] == "## Not passed"
        assert headings[-1] == "## Your progress"

    def test_a_half_empty_verification_prints_only_the_half_it_has(self) -> None:
        review = ReviewStructureV1(
            schema_version=REVIEW_SCHEMA_VERSION,
            language="eng",
            verification=Verification(by_run=["The tests pass."]),
        )

        assembled = assemble_review(review)

        assert "Checked by running" in assembled
        assert "Checked by reading" not in assembled


def _fixed_review(*fixed: Remark, **more: Any) -> ReviewStructureV1:
    return ReviewStructureV1(
        schema_version=REVIEW_SCHEMA_VERSION,
        language="ukr",
        verdict=Verdict(passed=True, why="Усе виконано."),
        fixed=list(fixed),
        **more,
    )


class TestTheFixedSection:
    """``fixed`` prints each remark's substance only (acceptance of 2026-12-15).

    A fixed remark reminds what was wrong; "why", "what to do", what to read
    and the place, in the present tense, read to the student as still open.
    """

    def test_one_remark_is_one_list_item(self) -> None:
        assembled = assemble_review(
            _fixed_review(Remark(what="Лише дві задачі.", why="Y.", todo="T."))
        )

        heading = assembled.splitlines().index("## Виправлено")
        assert assembled.splitlines()[heading:] == [
            "## Виправлено",
            "",
            "- Лише дві задачі.",
        ]

    def test_several_remarks_each_one_line_in_order(self) -> None:
        assembled = assemble_review(
            _fixed_review(
                Remark(what="Перше.", why="Y1.", todo="T1."),
                Remark(what="Друге.", why="Y2.", todo="T2."),
                Remark(what="Третє.", why="Y3.", todo="T3."),
            )
        )

        heading = assembled.splitlines().index("## Виправлено")
        assert assembled.splitlines()[heading + 2 :] == [
            "- Перше.",
            "- Друге.",
            "- Третє.",
        ]

    def test_no_place_no_reading_no_why_no_todo(self) -> None:
        remark = Remark(
            what="Цикл виходив за межі списку.",
            why="WHY-TEXT",
            todo="TODO-TEXT",
            read=[Reference(title="READ-TITLE", url="https://example.test/r")],
            position=Position(kind="file", value="main.py"),
        )

        assembled = assemble_review(_fixed_review(remark))

        assert "- Цикл виходив за межі списку." in assembled.splitlines()
        for absent in (
            "WHY-TEXT",
            "TODO-TEXT",
            "READ-TITLE",
            "example.test",
            "main.py",
            "**Що не так:**",
            "**Чому це важливо:**",
            "**Що зробити:**",
            "**Де почитати:**",
        ):
            assert absent not in assembled

    def test_the_other_remark_sections_print_as_before(self) -> None:
        """``new_remarks``, ``open`` and ``broken`` byte for byte as before.

        ``review_without_fixed_ukr.md`` is what the assembler of main
        (``e1906ba``) printed for this review BEFORE the change — generated
        once from the old code, never by this file.
        """
        review = full_review("ukr").model_copy(update={"fixed": []})

        expected = (SNAPSHOTS / "review_without_fixed_ukr.md").read_text(
            encoding="utf-8"
        )
        assert assemble_review(review) == expected

    def test_with_fixed_the_other_sections_are_unchanged(self) -> None:
        """Adding ``fixed`` changes nothing but the lines of its own section."""
        without = assemble_review(full_review("ukr").model_copy(update={"fixed": []}))
        lines = assemble_review(full_review("ukr")).splitlines()

        start = lines.index("## Виправлено")
        assert lines[start : start + 4] == [
            "## Виправлено",
            "",
            "- The loop read past the end of the list.",
            "",
        ]
        assert lines[:start] + lines[start + 4 :] == without.splitlines()

    def test_broken_keeps_the_full_form(self) -> None:
        review = full_review("ukr")

        lines = assemble_review(review).splitlines()

        start = lines.index("## Зламалося")
        assert lines[start + 2 : start + 5] == [
            "- **Що не так:** Sorting no longer keeps equal items in order.",
            "- **Чому це важливо:** It worked in the previous submission.",
            "- **Що зробити:** Use a stable sort.",
        ]

    def test_a_repeated_review_prints_fixed_the_same_way(self) -> None:
        """The copy of an unchanged work (task 13) goes through this assembler."""
        remark = Remark(
            what="Лише дві задачі.",
            why="WHY-TEXT",
            todo="TODO-TEXT",
            position=Position(kind="file", value="main.py"),
        )

        assembled = assemble_review(_fixed_review(remark, unchanged_from_attempt=2))

        lines = assembled.splitlines()
        heading = lines.index("## Виправлено")
        assert lines[heading:] == ["## Виправлено", "", "- Лише дві задачі."]
        assert "TODO-TEXT" not in assembled
        assert "main.py" not in assembled


class TestPlaceholders:
    @pytest.mark.parametrize(
        ("kind", "value", "expected"),
        [
            ("video", "03:41", "*video, 03:41*"),
            ("audio", "03:41", "*audio, 03:41*"),
            ("slide", "12", "*slide 12*"),
            ("paragraph", "7", "*paragraph 7*"),
            ("file", "main.py", "*file main.py*"),
        ],
    )
    def test_each_kind_of_position_is_filled_with_its_value(
        self, kind: str, value: str, expected: str
    ) -> None:
        review = ReviewStructureV1(
            schema_version=REVIEW_SCHEMA_VERSION,
            language="eng",
            open=[
                Remark(
                    what="W.",
                    why="Y.",
                    todo="T.",
                    position=Position(kind=kind, value=value),  # type: ignore[arg-type]
                )
            ],
        )

        assert expected in assemble_review(review)

    def test_no_brace_survives_into_the_output(self) -> None:
        """An unfilled placeholder is the failure this is the lock for: the
        student would read the word 'number' in braces instead of a number."""
        assembled = assemble_review(full_review("fas"))

        assert "{" not in assembled
        assert "}" not in assembled


class TestMissingPhrase:
    def test_a_missing_phrase_raises_instead_of_falling_back(self) -> None:
        """The assembler has no second fallback of its own.

        Unreachable past the startup check, which refuses a phrasebook with a
        missing key. If it were reachable, a quiet substitution would give the
        student a review half in their language and nobody an error — the worst
        of the outcomes available here.
        """
        crippled = {
            key: text
            for key, text in review_assembler.phrases_for("eng").items()
            if key != "section.progress"
        }

        with pytest.raises(MissingPhraseError, match=re.escape("section.progress")):
            review_assembler._section(
                ReviewStructureV1(
                    schema_version=REVIEW_SCHEMA_VERSION,
                    language="eng",
                    progress="Good.",
                ),
                "progress",
                crippled,
                "eng",
            )


class TestDocstrings:
    def test_the_examples_in_the_module_run(self) -> None:
        """Doctests are not collected by this project's pytest config, so an
        example is prose until something executes it."""
        results = doctest.testmod(review_assembler, optionflags=doctest.ELLIPSIS)

        assert results.failed == 0
        assert results.attempted > 0
