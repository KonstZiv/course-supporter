"""Б-2 03.12, step 2: the pure parts of the earnings (no database).

The rate of the settings, the formula of the earnings (rounded once), the months
asked, the marks of a row.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest

from course_supporter.billing.earnings import (
    earnings_minor,
    resolve_months,
    tax_unknown_note,
)
from course_supporter.billing.errors import BillingInvalidError
from course_supporter.billing.exchange_rates import (
    ExchangeRates,
    load_exchange_rates,
    minor_exponent,
    no_rate_note,
)
from course_supporter.billing.owner_page import month_name, usd_text

RATES = ExchangeRates(
    base="EUR", as_of=date(2026, 12, 1), source="ЄЦБ", rates={"USD": Decimal("1.0907")}
)
NOW = datetime(2026, 12, 3, 10, tzinfo=UTC)


def test_the_shipped_rate_is_the_ecbs_of_the_first_of_december() -> None:
    rates = load_exchange_rates(Path("config/exchange_rates.yaml"))
    assert (rates.base, rates.as_of, rates.source) == ("EUR", date(2026, 12, 1), "ЄЦБ")
    assert rates.rate("USD") == Decimal("1.0907") and rates.rate("EUR") == 1
    assert rates.rate("GBP") is None


def test_a_rate_file_of_another_shape_is_refused(tmp_path: Path) -> None:
    bad = tmp_path / "rates.yaml"
    bad.write_text("base: EUR\ndate: 2026-12-01\nsource: x\nrates: {USD: 0}\n")
    with pytest.raises(ValueError, match="positive"):
        load_exchange_rates(bad)
    bad.write_text("base: EUR\ndate: 2026-12-01\nsource: x\nrates: {EUR: 1}\n")
    with pytest.raises(ValueError, match="no rate of its own"):
        load_exchange_rates(bad)
    with pytest.raises(FileNotFoundError):
        load_exchange_rates(tmp_path / "none.yaml")


def test_minor_units_are_converted_exactly() -> None:
    assert RATES.to_base_minor(Fraction(10907), "USD") == 10000
    assert RATES.to_base_minor(Fraction(5), "EUR") == 5
    assert RATES.to_base_minor(Fraction(1), "GBP") is None
    assert (minor_exponent("EUR"), minor_exponent("JPY"), minor_exponent("KWD")) == (
        2,
        0,
        3,
    )


def test_v_the_earnings_are_after_minus_dollars_in_euro_rounded_once() -> None:
    """(в) 458 euro cents after the tax and the fee; 1.0961535 $ = 100.5 euro
    cents: once — 357.5 → 358; rounding the dollars first would give 357."""
    assert earnings_minor({"EUR": 458}, Decimal("1.0961535"), RATES) == (358, ())
    # dollars of money and of cost by the same rate
    assert earnings_minor({"USD": 10907}, Decimal("1.0907"), RATES) == (9900, ())
    assert earnings_minor({"EUR": 100, "USD": 10907}, Decimal(0), RATES) == (
        10100,
        (),
    )
    # a loss is a negative number
    assert earnings_minor({}, Decimal("2.1814"), RATES) == (-200, ())


def test_g_no_rate_means_no_earnings_and_the_currencies_named() -> None:
    """(г) A currency of the row, or the dollars of a cost, without a rate."""
    assert earnings_minor({"GBP": 100}, Decimal(0), RATES) == (None, ("GBP",))
    no_usd = ExchangeRates(base="EUR", as_of=date(2026, 12, 1), source="x", rates={})
    assert earnings_minor({"EUR": 100}, Decimal("0.01"), no_usd) == (None, ("USD",))
    assert earnings_minor({"EUR": 100}, Decimal(0), no_usd) == (100, ())
    assert no_rate_note("GBP") == "курс для GBP не задано"


def test_the_marks_read_the_ukrainian_way() -> None:
    assert tax_unknown_note(1) == "податок невідомий для 1 партії"
    assert tax_unknown_note(2) == "податок невідомий для 2 партій"
    assert tax_unknown_note(11) == "податок невідомий для 11 партій"
    assert tax_unknown_note(21) == "податок невідомий для 21 партії"
    assert month_name(date(2026, 12, 1)) == "Грудень 2026"
    assert usd_text(Decimal("12.345")) == "12,35"


def test_gg_months_are_a_range_and_a_future_one_is_refused() -> None:
    """(ґ) The months asked; the current month is allowed, a later one not."""
    assert resolve_months(date(2026, 11, 1), None, NOW) == [date(2026, 11, 1)]
    assert resolve_months(date(2025, 12, 1), date(2026, 2, 1), NOW) == [
        date(2025, 12, 1),
        date(2026, 1, 1),
        date(2026, 2, 1),
    ]
    assert resolve_months(date(2026, 12, 1), None, NOW) == [date(2026, 12, 1)]
    with pytest.raises(BillingInvalidError, match="has not come yet"):
        resolve_months(date(2027, 1, 1), None, NOW)
    with pytest.raises(BillingInvalidError, match="after"):
        resolve_months(date(2026, 11, 1), date(2026, 10, 1), NOW)
