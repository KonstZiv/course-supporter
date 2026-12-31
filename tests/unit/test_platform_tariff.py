"""The platform's tariff: a cost at its model's highest price, once.

The one definition (``cost_estimate/platform_tariff.py``) behind the payer's
fact, the public numbers and the calibration report — over the repository's own
catalog, where the DeepSeek models alone have a time-of-day tariff (the peak is twice the rest).
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from course_supporter.cost_estimate.platform_tariff import (
    platform_costs,
    platform_estimate,
    top_window,
)
from structlog.testing import capture_logs

from course_supporter.cost_kinds import TariffWindow
from course_supporter.llm.registry import ModelConfig, load_registry

DEEPSEEK = "deepseek-v4-pro"
NO_TARIFF = "qwen3.7-max"
USD = Decimal("0.0123")


@pytest.fixture(scope="module")
def models() -> dict[str, ModelConfig]:
    return dict(load_registry(Path("config/external_services.yaml")).models)


def test_the_highest_window_of_a_model(models: dict[str, ModelConfig]) -> None:
    assert top_window(models[DEEPSEEK]) is TariffWindow.PEAK
    assert top_window(models[NO_TARIFF]) is TariffWindow.FLAT


def test_a_tariff_whose_peak_is_cheaper_is_topped_by_the_other_hours(
    models: dict[str, ModelConfig],
) -> None:
    """The highest price, not the word "peak"."""
    model = models[DEEPSEEK]
    assert model.tariff is not None
    night = model.model_copy(
        update={
            "tariff": model.tariff.model_copy(
                update={"peak_multiplier": Decimal("0.5")}
            )
        }
    )
    assert top_window(night) is TariffWindow.OFF_PEAK
    assert platform_costs([("a", DEEPSEEK, "peak", USD)], {DEEPSEEK: night}) == {
        "a": 2 * USD
    }


@pytest.mark.parametrize(
    ("model_id", "window", "times"),
    [
        (DEEPSEEK, "off_peak", 2),
        (DEEPSEEK, "peak", 1),
        (DEEPSEEK, "flat", 1),  # written before the model had a tariff
        (DEEPSEEK, None, 1),  # no price was applied
        (NO_TARIFF, "flat", 1),
        (NO_TARIFF, "off_peak", 1),  # the model lost its tariff since
    ],
)
def test_a_cost_by_its_window(
    models: dict[str, ModelConfig], model_id: str, window: str | None, times: int
) -> None:
    with capture_logs() as logs:
        found = platform_costs([("a", model_id, window, USD)], models)

    assert found == {"a": times * USD}
    assert logs == []


def test_costs_add_up_by_key(models: dict[str, ModelConfig]) -> None:
    found = platform_costs(
        [
            ("a", DEEPSEEK, "off_peak", USD),
            ("a", DEEPSEEK, "peak", USD),
            ("a", NO_TARIFF, "flat", USD),
            ("b", DEEPSEEK, "off_peak", USD),
        ],
        models,
    )

    assert found == {"a": 4 * USD, "b": 2 * USD}


def test_a_model_gone_from_the_catalog_is_as_is_and_named_once(
    models: dict[str, ModelConfig],
) -> None:
    rows = [(key, "deepseek-gone", "off_peak", USD) for key in ("a", "b")]
    with capture_logs() as logs:
        found = platform_costs([*rows, ("a", "flat-gone", "flat", USD)], models)

    assert found == {"a": 2 * USD, "b": USD}
    assert [(e["log_level"], e["event"], e["model_id"]) for e in logs] == [
        ("warning", "platform_tariff_model_not_in_catalog", "deepseek-gone")
    ]


@pytest.mark.parametrize(("window", "times"), [("off_peak", 2), ("peak", 1)])
def test_a_stored_estimate_is_brought_by_its_steps(
    models: dict[str, ModelConfig], window: str, times: int
) -> None:
    breakdown = [
        {"step": "a", "model": DEEPSEEK, "window": window, "cost_usd": "0.02"},
        {"step": "b", "model": NO_TARIFF, "window": "flat", "cost_usd": "0.05"},
    ]

    found = platform_estimate(Decimal("0.07"), breakdown, models)

    assert found == Decimal("0.05") + times * Decimal("0.02")


def test_an_estimate_without_steps_stays(models: dict[str, ModelConfig]) -> None:
    assert platform_estimate(Decimal("0.07"), [], models) == Decimal("0.07")
