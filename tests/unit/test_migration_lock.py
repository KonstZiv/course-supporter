"""The lock_timeout value for migrations: default and override (task 8)."""

from __future__ import annotations

import pytest

from course_supporter.storage.migration_lock import (
    DEFAULT_MIGRATION_LOCK_TIMEOUT,
    MIGRATION_LOCK_TIMEOUT_ENV,
    migration_lock_timeout,
)


def test_default_is_five_seconds() -> None:
    assert DEFAULT_MIGRATION_LOCK_TIMEOUT == "5s"
    assert migration_lock_timeout({}) == "5s"


def test_env_variable_overrides_the_default() -> None:
    assert migration_lock_timeout({MIGRATION_LOCK_TIMEOUT_ENV: "30s"}) == "30s"


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_value_reads_as_unset(blank: str) -> None:
    assert migration_lock_timeout({MIGRATION_LOCK_TIMEOUT_ENV: blank}) == "5s"


def test_process_environment_is_read_when_none_is_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(MIGRATION_LOCK_TIMEOUT_ENV, "250ms")
    assert migration_lock_timeout() == "250ms"
    monkeypatch.delenv(MIGRATION_LOCK_TIMEOUT_ENV)
    assert migration_lock_timeout() == "5s"
