"""The platform's tariff: what the payer's work costs, whatever the hour.

The owner, 2026-12-31: for the payer the cost of an action is the work really
done at the platform's tariff — the model's HIGHEST price — and not the
provider's bill; the difference is the platform's earnings. In the platform's
own accounts the real cost stays.

THE definition of "the highest price", read by everyone who prices or charges
in units:

* an estimate prices each step in :func:`top_window` (``cost_estimate.core``);
* the payer's fact brings the register's rows to it (:func:`platform_costs`,
  ``billing.charging``);
* an estimate stored while the hour still priced it is brought by its steps
  (:func:`platform_estimate`; ``billing.public_numbers``, ``billing.held``);
* the calibration report puts both beside each other in it
  (``cost_estimate.report``).

A row or a step is brought by the window it was priced in: every price of a
model, the cached input's too, is multiplied by the window's one multiplier
(``llm/pricing.py``), so its cost times the ratio of the two multipliers is its
exact cost in the highest window. The multipliers are those of today's catalog,
not of the row's ``catalog_version``: a charge follows its calls at once, so only
the reports over older rows would see a tariff that has changed since.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any, Final

import structlog

from course_supporter.cost_kinds import TariffWindow
from course_supporter.llm.registry import ModelConfig

logger = structlog.get_logger(__name__)

_BY_THE_HOUR: Final = (TariffWindow.PEAK, TariffWindow.OFF_PEAK)
_AS_IS: Final = Decimal(1)


def top_window(model: ModelConfig) -> TariffWindow:
    """The window of the model's highest price; ``FLAT`` without a tariff."""
    if model.tariff is None:
        return TariffWindow.FLAT
    return max(_BY_THE_HOUR, key=model.tariff.multiplier)


def _times(
    model_id: str | None, window: str | None, models: Mapping[str, ModelConfig]
) -> Decimal:
    """What a cost priced in ``window`` is multiplied by; 1 when no hour priced
    it, and — with a WARNING — when its model is no longer in the catalog."""
    if window not in _BY_THE_HOUR:
        return _AS_IS
    model = models.get(model_id or "")
    if model is None:
        logger.warning("platform_tariff_model_not_in_catalog", model_id=model_id)
        return _AS_IS
    if model.tariff is None:
        return _AS_IS
    multiplier = model.tariff.multiplier
    return multiplier(top_window(model)) / multiplier(TariffWindow(window))


def platform_costs[K](
    costs: Iterable[tuple[K, str | None, str | None, Decimal]],
    models: Mapping[str, ModelConfig],
) -> dict[K, Decimal]:
    """``(key, model, window, usd)`` costs at the platform's tariff, summed by key."""
    times: dict[tuple[str | None, str | None], Decimal] = {}
    total: dict[K, Decimal] = defaultdict(Decimal)
    for key, model_id, window, usd in costs:
        priced_by = (model_id, window)
        if priced_by not in times:
            times[priced_by] = _times(model_id, window, models)
        total[key] += usd * times[priced_by]
    return dict(total)


def platform_estimate(
    e_usd: Decimal,
    breakdown: Iterable[Mapping[str, Any]],
    models: Mapping[str, ModelConfig],
) -> Decimal:
    """A stored estimate at the platform's tariff, by the steps it was made of.

    One made since the tariff is in it already and stays; one written while an
    estimate was priced by the hour has its cheaper steps brought up.
    """
    steps = [
        (None, step.get("model"), step.get("window"), Decimal(str(step["cost_usd"])))
        for step in breakdown
    ]
    written = sum((usd for *_, usd in steps), Decimal(0))
    return e_usd - written + sum(platform_costs(steps, models).values(), Decimal(0))
