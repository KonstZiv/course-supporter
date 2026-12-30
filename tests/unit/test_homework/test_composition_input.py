"""What the author gave a composition, in one short string (M-66).

``homework/composition_input.py``: what moves the fingerprint of a criteria
list and what does not, the form that tells it from the rows written before,
and the size the composition is priced on. The reads of the input itself are in
``tests/integration/test_criteria_list_service_db.py``.
"""

from __future__ import annotations

import hashlib
from dataclasses import replace
from typing import Any

import pytest

from course_supporter.billing.estimates import criteria_decomposition_task_chars
from course_supporter.homework.composition_input import (
    CompositionInput,
    composed_from_current_input,
    input_fingerprint,
)

_GIVEN = CompositionInput(
    task_title="Факторіал",
    task_description="Рекурсія.",
    task_text="Напишіть функцію.",
    task_type="task",
    language="Ukrainian",
    node_description="Рекурсія в Python.",
    node_concepts=("Recursion",),
    root_concepts=("Functions",),
    author_guide="Методичка\n\nНе вимагайте type hints.",
    learning_objectives=("писати рекурсію",),
    success_criteria=("є базовий випадок",),
    common_mistakes=("немає базового випадку",),
)
_OLD_ROW = "0123456789abcdef" * 4


class TestTheFingerprint:
    def test_its_form_fits_the_column_and_is_no_old_one(self) -> None:
        made = input_fingerprint(_GIVEN)

        assert made == input_fingerprint(replace(_GIVEN))
        assert len(made) == 64
        assert made.startswith("a1:")
        int(made.removeprefix("a1:"), 16)

    def test_the_recipe_is_locked(self) -> None:
        """Taken by hand from the five things the author gives and nothing else
        — no prompt, no concepts. Another recipe takes another prefix, or every
        stored list would read as composed before a change."""
        canonical = (
            '{"author_guide":"Методичка\\n\\nНе вимагайте type hints.",'
            '"common_mistakes":["немає базового випадку"],'
            '"learning_objectives":["писати рекурсію"],'
            '"node_description":"Рекурсія в Python.",'
            '"success_criteria":["є базовий випадок"]}'
        )

        digest = hashlib.sha256(canonical.encode()).hexdigest()
        assert input_fingerprint(_GIVEN) == f"a1:{digest[:61]}"

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("author_guide", "Методичка\n\nВимагайте type hints."),
            ("author_guide", ""),
            ("node_description", "Цикли."),
            ("learning_objectives", ()),
            ("success_criteria", ("є базовий випадок", "є тест")),
            ("common_mistakes", ("нескінченна рекурсія",)),
        ],
    )
    def test_what_the_author_gives_moves_it(self, field: str, value: Any) -> None:
        changed = replace(_GIVEN, **{field: value})

        assert input_fingerprint(changed) != input_fingerprint(_GIVEN)
        assert composed_from_current_input(input_fingerprint(_GIVEN), changed) is False

    def test_the_fields_are_not_interchangeable(self) -> None:
        swapped = replace(
            _GIVEN,
            success_criteria=_GIVEN.common_mistakes,
            common_mistakes=_GIVEN.success_criteria,
        )

        assert input_fingerprint(swapped) != input_fingerprint(_GIVEN)

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("task_title", "Інша назва"),
            ("task_description", "Інший опис"),
            ("task_text", "Інший текст"),
            ("task_type", "short_task"),
            ("language", None),
            ("node_concepts", ("Recursion", "Base Case")),
            ("root_concepts", ()),
        ],
    )
    def test_nothing_else_does(self, field: str, value: Any) -> None:
        changed = replace(_GIVEN, **{field: value})

        assert input_fingerprint(changed) == input_fingerprint(_GIVEN)
        assert composed_from_current_input(input_fingerprint(_GIVEN), changed) is True

    @pytest.mark.parametrize("stored", [_OLD_ROW, "a1" + _OLD_ROW[2:], None])
    def test_a_row_of_before_is_told_apart_not_called_changed(
        self, stored: str | None
    ) -> None:
        assert composed_from_current_input(stored, _GIVEN) is None


class TestTheSizeItIsPricedOn:
    def test_the_guide_and_the_three_fields_count_and_the_concepts_do_not(
        self,
    ) -> None:
        bare = replace(
            _GIVEN,
            author_guide="",
            learning_objectives=(),
            success_criteria=(),
            common_mistakes=(),
        )
        task_and_description = sum(
            map(
                len,
                (
                    _GIVEN.task_title,
                    _GIVEN.task_description,
                    _GIVEN.task_text,
                    _GIVEN.node_description,
                ),
            )
        )

        assert criteria_decomposition_task_chars(bare) == task_and_description
        assert criteria_decomposition_task_chars(_GIVEN) == task_and_description + sum(
            map(
                len,
                (
                    _GIVEN.author_guide,
                    *_GIVEN.learning_objectives,
                    *_GIVEN.success_criteria,
                    *_GIVEN.common_mistakes,
                ),
            )
        )
