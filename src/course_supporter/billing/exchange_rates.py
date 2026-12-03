"""Exchange rates of the owner's summary, from the settings (Б-2 03.12, step 2).

The owner's earnings are counted in one currency, the base (EUR): the dollars of
the external services and the money paid in another currency are brought to it
by the rates of ``config/exchange_rates.yaml``. The rates are NEVER asked online:
the file names its date and source (the ECB's rate of 2026-12-01, the same one
Creem's fixed fee in EUR was taken from), and only an edit of the file changes
them. A currency without a rate is not converted: whoever converts says so
(:func:`no_rate_note`) and counts no earnings for that row.

A rate is how many units of the currency make one unit of the base
(``USD: 1.0907`` — 1 € = 1.0907 $); the base itself is 1. Amounts are minor units
(cents) of their currency; the conversion is exact (a fraction of a minor unit),
and the caller rounds once.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Final

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

if TYPE_CHECKING:
    from collections.abc import Mapping

DEFAULT_PATH: Final = Path("config/exchange_rates.yaml")
"""Where the rates live, from the project's root (as the other config files)."""

_CURRENCY = re.compile(r"[A-Z]{3}")

_NO_DECIMALS: Final = frozenset(
    {
        *("BIF", "CLP", "DJF", "GNF", "ISK", "JPY", "KMF", "KRW", "PYG"),
        *("RWF", "UGX", "UYI", "VND", "VUV", "XAF", "XOF", "XPF"),
    }
)
_THREE_DECIMALS: Final = frozenset({"BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"})


def minor_exponent(currency: str) -> int:
    """Decimals of the currency's minor unit (ISO 4217): 2 unless listed."""
    if currency in _NO_DECIMALS:
        return 0
    return 3 if currency in _THREE_DECIMALS else 2


def no_rate_note(currency: str) -> str:
    """Why a row has no earnings: a currency of it has no rate."""
    return f"курс для {currency} не задано"


class _Shape(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    base: str = Field(pattern=r"^[A-Z]{3}$")
    date: date
    source: str = Field(min_length=1)
    rates: dict[str, Decimal] = Field(default_factory=dict)

    @field_validator("rates")
    @classmethod
    def _rates(cls, value: dict[str, Decimal]) -> dict[str, Decimal]:
        for currency, rate in value.items():
            if _CURRENCY.fullmatch(currency) is None:
                msg = f"{currency!r} is not an ISO 4217 code"
                raise ValueError(msg)
            if not rate.is_finite() or rate <= 0:
                msg = f"the rate of {currency} must be a positive number"
                raise ValueError(msg)
        return value


@dataclass(frozen=True, slots=True)
class ExchangeRates:
    """The rates of the settings (module docstring)."""

    base: str
    as_of: date
    source: str
    rates: Mapping[str, Decimal]
    """Currency → its units for one unit of the base; the base not listed."""

    def rate(self, currency: str) -> Decimal | None:
        """Units of ``currency`` for one unit of the base; None — not set."""
        if currency == self.base:
            return Decimal(1)
        return self.rates.get(currency)

    def to_base_minor(self, minor: Fraction, currency: str) -> Fraction | None:
        """``minor`` units of ``currency`` in minor units of the base, exact;
        None — the currency has no rate."""
        rate = self.rate(currency)
        if rate is None:
            return None
        scale = Fraction(10) ** (minor_exponent(self.base) - minor_exponent(currency))
        return minor * scale / Fraction(rate)


def load_exchange_rates(path: Path = DEFAULT_PATH) -> ExchangeRates:
    """Read and check the rates (module docstring).

    Raises:
        FileNotFoundError: the file does not exist.
        ValueError: the YAML does not parse, or does not have the shape, or
            gives the base a rate of its own.
    """
    if not path.exists():
        msg = f"Exchange rates not found: {path}"
        raise FileNotFoundError(msg)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        msg = f"Failed to parse '{path}': {exc}"
        raise ValueError(msg) from exc
    shape = _Shape.model_validate(raw)
    if shape.base in shape.rates:
        msg = f"the base {shape.base} has no rate of its own"
        raise ValueError(msg)
    return ExchangeRates(
        base=shape.base, as_of=shape.date, source=shape.source, rates=shape.rates
    )
