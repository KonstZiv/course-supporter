"""The code of the guide and the foreign letters in an explanation's texts (M-66).

What the live measurement of 2026-12-29 showed: at the first attempt a review
handed the student three ready lines that stand only in the author's guide, and
held Chinese characters in the middle of a Ukrainian sentence. The locks: those
are faults; a name, a word of the course, whatever the task, the criteria, the
work or the course shows, and a review written in those letters are not.
"""

from __future__ import annotations

import json
import time
from typing import Any

import pytest

from course_supporter.homework.explanation_text import (
    ShownTexts,
    TextFaultKind,
    fault_counts,
    fault_feedback,
    faults_of,
)
from course_supporter.homework.verdict_explanation import (
    ExplanationAnswer,
    ExplanationWithReplies,
)

GUIDE = """# Методичка

Готовий рядок: `if ref in ("S", "W")`, а камеру бери через
`exif.get("Model") or "камера невідома"`. Радіани дає `math.radians()`,
змінна — `first_name`.

```python
input("Ім'я: ")
total = total + 1
    return a + b
```

1. ~~~
   print("усе")
   ~~~
"""

THE_THREE = (
    'if ref in ("S", "W")',
    'exif.get("Model") or "камера невідома"',
    'input("Ім\'я: ")',
)


def _shown(**changes: Any) -> ShownTexts:
    fields: dict[str, Any] = {
        "guide": GUIDE,
        "open_texts": ("Напиши анкету.",),
        "everything": GUIDE + "Напиши анкету.",
        "language": "Ukrainian",
    }
    return ShownTexts(**(fields | changes))


def _content(why: str = "Добре.", **changes: Any) -> str:
    answer: dict[str, Any] = {
        "passed": True,
        "why": why,
        "remarks": [],
        "mentor_voice": None,
    }
    return json.dumps(answer | changes, ensure_ascii=False)


def _found(content: str, shown: ShownTexts | None = None) -> list[tuple[str, str]]:
    faults = faults_of(content, ExplanationAnswer, shown or _shown())
    return [(fault.kind.value, fault.place) for fault in faults]


_CODE_IN_WHY = [("guide_code", "why")]


class TestTheCodeOfTheGuide:
    @pytest.mark.parametrize("line", THE_THREE)
    def test_the_measured_lines_are_faults(self, line: str) -> None:
        """In backticks in the guide, or a line of its fenced block."""
        assert _found(_content(f"Зроби так: `{line}`.")) == _CODE_IN_WHY

    def test_a_block_inside_a_list_item_is_read(self) -> None:
        assert _found(_content('Пиши `print("усе")`.')) == _CODE_IN_WHY

    def test_spaces_and_backticks_do_not_hide_it(self) -> None:
        assert _found(_content('`if ref  in("S","W")`')) == _CODE_IN_WHY

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param("Радіани дає `math.radians()`.", id="a-name-with-brackets"),
            pytest.param("Назви змінну `first_name`.", id="a-name"),
            pytest.param("Рядок `return a + b` тут зайвий.", id="under-12-characters"),
            pytest.param("Готовий рядок: а камеру бери через.", id="the-guides-prose"),
        ],
    )
    def test_what_is_not_a_line_of_code_is_none(self, text: str) -> None:
        assert _found(_content(text)) == []

    @pytest.mark.parametrize(
        ("fragment", "is_code"),
        [
            # The acceptance's examples (M-69).
            ("background-color", False),
            ("std::unique_ptr", False),
            ("Option<String>", False),
            ("Content-Type", False),
            ("uv run pytest -q", False),
            ("tests/test_main.py", False),
            ("@SuppressWarnings", False),
            ("if __name__ == '__main__':", True),
            ("SELECT * FROM users", False),
            ("kebab-case-names", False),
            ("math.radians(x)", True),
            # Names, paths, commands.
            ("std::vector<int>", False),
            ("docker compose up -d", False),
            ("solutions/base.py", False),
            # Empty brackets, at the end or before it: a name still.
            ("collector.run().stop()", False),
            # A line without a sign of code: let through knowingly.
            ("SELECT name FROM users WHERE age > 18", False),
            # One sign each: a bracket, "=", ";", a quote.
            (THE_THREE[0], True),
            (THE_THREE[1], True),
            (THE_THREE[2], True),
            ("EARTH_RADIUS_KM = 6371", True),
            ("for (let i = 0; i < n; i++)", True),
            ("matrix[row][column]", True),
            ("break_the_loop;", True),
            ('return "unknown camera"', True),
        ],
    )
    def test_a_line_of_code_has_a_sign_a_name_has_not(
        self, fragment: str, is_code: bool
    ) -> None:
        for guide in (f"Готове: `{fragment}`", f"```\n{fragment}\n```"):
            found = _found(_content(f"Пиши `{fragment}`."), _shown(guide=guide))
            assert found == (_CODE_IN_WHY if is_code else [])

    @pytest.mark.parametrize(
        "guide",
        ["~" * 29_999 + "`", "`" * 30_000],
        ids=["tildes-and-a-backtick", "backticks"],
    )
    def test_a_long_line_of_marks_takes_no_time(self, guide: str) -> None:
        """3.5 seconds of a standing worker before M-69; milliseconds now."""
        started = time.perf_counter()

        assert _found(_content(), _shown(guide=guide)) == []

        assert time.perf_counter() - started < 0.5

    @pytest.mark.parametrize("line", THE_THREE)
    def test_what_the_request_shows_openly_may_be_repeated(self, line: str) -> None:
        shown = _shown(open_texts=("Напиши анкету.", f"Приклад:\n    {line}\n"))

        assert _found(_content(f"Зроби так: `{line}`."), shown) == []

    def test_twelve_characters_are_a_line_and_eleven_are_not(self) -> None:
        shown = _shown(guide="`abcdefgh(12)` і `abcdefg(12)`")

        assert _found(_content("abcdefgh(12)"), shown) == _CODE_IN_WHY
        assert _found(_content("abcdefg(12)"), shown) == []

    def test_every_text_the_student_reads_is_looked_at(self) -> None:
        line = THE_THREE[0]
        remark = {"id": "c2", "what": line, "why": line, "todo": line, "links": []}
        content = json.dumps(
            {
                "passed": False,
                "why": line,
                "remarks": [remark],
                "mentor_voice": line,
                "replies": [{"comment_id": "r1", "answer": line}],
            }
        )

        faults = faults_of(content, ExplanationWithReplies, _shown())

        assert [fault.place for fault in faults] == [
            "why",
            "remarks[c2].what",
            "remarks[c2].why",
            "remarks[c2].todo",
            "mentor_voice",
            "replies[r1].answer",
        ]
        assert {fault.fragment for fault in faults} == {line}

    def test_without_a_guide_there_is_none(self) -> None:
        line = THE_THREE[0]

        assert _found(_content(line), _shown(guide="")) == []


class TestForeignLetters:
    SENTENCE = (
        "Програма продовжувала запитувати коди,直到 користувач не введе порожній."
    )

    @pytest.mark.parametrize("letters", ["直到", "まで", "マデ", "까지"])
    def test_letters_of_the_east_in_a_ukrainian_text_are_a_fault(
        self, letters: str
    ) -> None:
        (fault,) = faults_of(
            _content(self.SENTENCE.replace("直到", letters)),
            ExplanationAnswer,
            _shown(),
        )

        assert (fault.kind, fault.fragment) == (TextFaultKind.FOREIGN_LETTERS, letters)

    def test_letters_the_request_shows_are_none(self) -> None:
        shown = _shown(everything='print("直到")')

        assert _found(_content(self.SENTENCE), shown) == []

    @pytest.mark.parametrize("language", ["Mandarin Chinese", "Japanese", "Korean"])
    def test_a_review_written_with_them_has_none(self, language: str) -> None:
        assert _found(_content("直到用户输入"), _shown(language=language)) == []

    def test_other_scripts_are_not_looked_at(self) -> None:
        assert _found(_content("Цикл while, αβγ, עברית, → 🎉 «ґ»，")) == []


class TestTheHintAndTheLog:
    FAULTS = faults_of(
        _content(f"`{THE_THREE[0]}` коди,直到 кінець", mentor_voice=THE_THREE[1]),
        ExplanationAnswer,
        _shown(),
    )

    def test_the_hint_names_the_places_the_fragments_and_what_to_do(self) -> None:
        hint = fault_feedback(self.FAULTS, "Ukrainian")

        assert json.dumps(THE_THREE[0]) in hint
        assert json.dumps(THE_THREE[1], ensure_ascii=False) in hint
        assert '"直到"' in hint
        assert hint.count("say it in words") == 2
        assert hint.count("write it in Ukrainian") == 1
        assert "why " in hint
        assert "mentor_voice " in hint

    def test_the_log_gets_kinds_and_numbers(self) -> None:
        assert fault_counts(self.FAULTS) == {"guide_code": 2, "foreign_letters": 1}

    def test_what_is_not_an_answer_has_no_faults(self) -> None:
        assert _found("not json") == []
        assert _found('{"passed": true}') == []
