"""Б-2 02.12, step 1: the pure parts of the owner's summary (no database)."""

from __future__ import annotations

from datetime import UTC, datetime
from fractions import Fraction

import pytest

from course_supporter.billing.errors import BillingInvalidError
from course_supporter.billing.owner_page import (
    Section,
    money_text,
    plural,
    render_page,
    units_text,
)
from course_supporter.billing.review_money import batch_share, round_minor
from course_supporter.billing.unspent import resolve_at

NOW = datetime(2026, 12, 2, 10, 30, tzinfo=UTC)


def test_at_is_now_by_default_the_end_of_a_day_or_a_minute() -> None:
    assert resolve_at(None, NOW) == NOW
    day = resolve_at("2026-11-30", NOW)
    assert (day.date().isoformat(), day.hour, day.minute, day.second) == (
        "2026-11-30",
        23,
        59,
        59,
    )
    assert day.microsecond == 999999 and day.utcoffset() is not None
    assert resolve_at("2026-12-02T10:30", NOW) == NOW
    assert resolve_at("2026-12-01T00:00", NOW) == datetime(2026, 12, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    "value", ["2026-12-02", "2026-12-02T10:31", "2027-01-01", "2999-01-01T00:00"]
)
def test_a_moment_that_has_not_come_is_refused_with_the_reason(value: str) -> None:
    with pytest.raises(BillingInvalidError, match="future"):
        resolve_at(value, NOW)


@pytest.mark.parametrize(
    "value", ["", "yesterday", "2026-13-01", "2026-12-01 10:00", "26-1-1"]
)
def test_other_spellings_are_refused(value: str) -> None:
    with pytest.raises(BillingInvalidError, match="--at"):
        resolve_at(value, NOW)


def test_the_share_of_a_batch_is_exact_and_rounded_once_half_up() -> None:
    assert batch_share(1, 100, 3) == Fraction(100, 3)
    assert round_minor(batch_share(1, 100, 3)) == 33
    assert round_minor(batch_share(2, 100, 3)) == 67
    assert round_minor(Fraction(1, 2)) == 1  # half up
    assert round_minor(Fraction(0)) == 0


def test_numbers_read_the_ukrainian_way() -> None:
    assert units_text(1234567) == "1 234 567"
    assert money_text(123450, "EUR") == "1 234,50"
    assert money_text(5, "EUR") == "0,05"
    assert money_text(1500, "JPY") == "1 500"
    assert money_text(1500, "KWD") == "1,500"


def test_the_page_is_made_of_sections_and_escapes_what_it_is_given() -> None:
    page = render_page(
        title="<b>t</b>",
        meta=[("a<", "b&")],
        sections=[Section("one", "Перший", "<p>x</p>"), Section("two", "Другий", "")],
    )
    assert "&lt;b&gt;t&lt;/b&gt;" in page and "a&lt;" in page and "b&amp;" in page
    assert page.index('id="one"') < page.index('id="two"')
    assert "<p>x</p>" in page and "<script" not in page


def test_a_noun_after_a_number_takes_its_ukrainian_form() -> None:
    forms = ("рахунок", "рахунки", "рахунків")
    assert [plural(n, *forms) for n in (1, 2, 4, 5, 11, 12, 21, 22, 25, 111)] == [
        "рахунок",
        "рахунки",
        "рахунки",
        "рахунків",
        "рахунків",
        "рахунків",
        "рахунок",
        "рахунки",
        "рахунків",
        "рахунків",
    ]
