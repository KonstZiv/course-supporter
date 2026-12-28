"""The author's «Коротко» paragraph: marks inside marks, and a hostile text."""

from __future__ import annotations

from time import process_time

import pytest

from course_supporter.homework.task_brief import brief_of
from course_supporter.homework.task_context import TASK_OPENING_CHARS


@pytest.mark.parametrize(
    ("written", "shown"),
    [
        ("**жирний *курсив* тут**", "жирний курсив тут"),
        ("***обидва*** і **лише *один***", "обидва і лише один"),
        ("**2*3** і __task_id__", "2*3 і task_id"),
        ("_my_task_id_ та _курсив **жирний**_", "my_task_id та курсив жирний"),
        ("ціна 2 * 3 * 4", "ціна 2 * 3 * 4"),
        ("*не закрито", "*не закрито"),
    ],
)
def test_emphasis_comes_off_and_the_authors_marks_stay(
    written: str, shown: str
) -> None:
    assert brief_of(f"Коротко: {written}") == shown


@pytest.mark.parametrize(
    "unit", ["*a ", "_a ", "**a *b ***c ", "a**a*a ", "_a_a ", "`a ", "[a]("]
)
def test_marks_never_closed_do_not_hold_the_event_loop(unit: str) -> None:
    """The tree reads a brief for every task, on the loop of the API."""
    opening = ("Коротко: " + unit * TASK_OPENING_CHARS)[:TASK_OPENING_CHARS]

    def spent() -> float:
        started = process_time()
        brief_of(opening)
        return process_time() - started

    # The best of several runs: a busy machine slows some of them, not all.
    assert min(spent() for _ in range(7)) < 0.02
