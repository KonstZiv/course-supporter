"""Fixtures and gating for the first-wave reproduction suite (Z-2, 2026-12-18).

Every test in this package proves that a reviewed defect EXISTS at b64732a8:
green means "reproduced". The suite is evidence for the fix tasks, not a guard
of desired behaviour -- once a defect is fixed, its test here turns red by
design and is retired together with the fix.

Long measurements are marked ``slow`` and run only with ``REPRO_SLOW=1``, so
the ordinary gate never pays for them. The marker is registered here rather
than in ``pyproject.toml`` because this branch must not change repository
configuration.
"""

from __future__ import annotations

import os

import pytest

# The DB fixtures of the integration suite, reused as-is for the portal
# account-takeover scenario (zone 1).
from tests.integration.conftest import async_engine, session_factory

__all__ = ["async_engine", "session_factory"]


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers", "slow: long reproduction measurement (run with REPRO_SLOW=1)"
    )


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    if os.environ.get("REPRO_SLOW") == "1":
        return
    skip = pytest.mark.skip(reason="slow measurement: set REPRO_SLOW=1")
    for item in items:
        if "slow" in item.keywords:
            item.add_marker(skip)
