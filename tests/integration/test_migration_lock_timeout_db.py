"""A migration that cannot get its table lock fails fast (deploy safety, task 8).

Before: ``migrations/env.py`` set no ``lock_timeout``, so an ``ALTER TABLE``
behind any open transaction on that table waited for ever — and every query
on the table queued behind the waiting ALTER, which stops prod during a
deploy. After: the migration session carries ``lock_timeout`` (default
``5s``, ``MIGRATION_LOCK_TIMEOUT`` overrides it), so the migration errors
out, its transaction rolls back and the table is left as it was.

The migration is a probe revision (``migration_lock_probe/``) run by the
real ``alembic`` CLI through the real ``migrations/env.py``, in a schema of
its own (``PGOPTIONS`` search_path): the main revision chain and its
``alembic_version`` row are not touched. One connection holds ACCESS SHARE
on the probe table in an open transaction; the test watches
``pg_stat_activity`` until the migration's backend waits on that lock, then
times how long it keeps waiting.

On ``main`` the default case does not fail: the migration still waits when
the budget runs out. Requires a running Postgres; run with ``--run-db``.
"""

from __future__ import annotations

import configparser
import os
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine, create_engine, text

from course_supporter.config import get_settings

pytestmark = pytest.mark.requires_db

_REPO = Path(__file__).resolve().parents[2]
_PROBE_VERSIONS = Path(__file__).resolve().parent / "migration_lock_probe"
_APP_NAME = "lock_probe_migration"

# How long the migration's backend may take to start waiting on the lock
# (python start-up and imports), and how long a run that should fail may
# keep waiting before the test calls it hung.
_START_BUDGET_S = 60.0
_HUNG_BUDGET_S = 30.0


@pytest.fixture()
def engine() -> Iterator[Engine]:
    engine = create_engine(get_settings().database_url)
    yield engine
    engine.dispose()


@pytest.fixture()
def schema(engine: Engine) -> Iterator[str]:
    name = f"lock_probe_{uuid.uuid4().hex[:12]}"
    with engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{name}"'))
        conn.execute(text(f'CREATE TABLE "{name}".probe (id integer)'))
    yield name
    with engine.begin() as conn:
        conn.execute(text(f'DROP SCHEMA "{name}" CASCADE'))


@pytest.fixture()
def alembic_ini(tmp_path: Path) -> Path:
    """The repo's ``alembic.ini`` with the probe revision as the only version dir."""
    parser = configparser.RawConfigParser()
    parser.read(_REPO / "alembic.ini")
    parser.set("alembic", "script_location", str(_REPO / "migrations"))
    parser.set("alembic", "prepend_sys_path", str(_REPO))
    parser.set("alembic", "version_locations", str(_PROBE_VERSIONS))
    path = tmp_path / "alembic.ini"
    with path.open("w") as fh:
        parser.write(fh)
    return path


def _start_upgrade(
    ini: Path, schema: str, lock_timeout: str | None
) -> subprocess.Popen[str]:
    env = dict(os.environ)
    env["PGOPTIONS"] = f"-c search_path={schema}"
    env["PGAPPNAME"] = _APP_NAME
    env.pop("MIGRATION_LOCK_TIMEOUT", None)
    if lock_timeout is not None:
        env["MIGRATION_LOCK_TIMEOUT"] = lock_timeout
    return subprocess.Popen(  # noqa: S603 — fixed argv, no shell
        [sys.executable, "-m", "alembic", "-c", str(ini), "upgrade", "head"],
        cwd=_REPO,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def _wait_until_blocked(engine: Engine, proc: subprocess.Popen[str]) -> None:
    """Return once the migration's backend waits on a heavyweight lock."""
    deadline = time.monotonic() + _START_BUDGET_S
    query = text(
        "SELECT count(*) FROM pg_stat_activity "
        "WHERE application_name = :app AND wait_event_type = 'Lock'"
    )
    while time.monotonic() < deadline:
        assert proc.poll() is None, proc.communicate()[0]
        with engine.connect() as conn:
            if conn.execute(query, {"app": _APP_NAME}).scalar_one():
                return
        time.sleep(0.05)
    pytest.fail("the migration never started waiting on the lock")


def _blocked_run(
    engine: Engine,
    ini: Path,
    schema: str,
    lock_timeout: str | None,
    hung_budget_s: float = _HUNG_BUDGET_S,
) -> tuple[subprocess.Popen[str], float | None]:
    """Run the upgrade against a held lock; seconds it waited, or None if hung.

    The lock holder stays open until the run ends or the hung budget is
    spent; a hung run is terminated before the holder lets go.
    """
    with engine.connect() as holder:
        holder.execute(text(f'LOCK TABLE "{schema}".probe IN ACCESS SHARE MODE'))
        proc = _start_upgrade(ini, schema, lock_timeout)
        try:
            _wait_until_blocked(engine, proc)
            blocked_at = time.monotonic()
            try:
                proc.wait(timeout=hung_budget_s)
            except subprocess.TimeoutExpired:
                return proc, None
            return proc, time.monotonic() - blocked_at
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)
            holder.rollback()


def _has_added_column(engine: Engine, schema: str) -> bool:
    query = text(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_schema = :schema AND table_name = 'probe' "
        "AND column_name = 'added'"
    )
    with engine.connect() as conn:
        return bool(conn.execute(query, {"schema": schema}).scalar_one())


def test_default_lock_timeout_fails_the_migration_in_seconds_and_leaves_the_table(
    engine: Engine, schema: str, alembic_ini: Path
) -> None:
    proc, waited = _blocked_run(engine, alembic_ini, schema, lock_timeout=None)

    output = proc.communicate()[0]
    assert waited is not None, (
        f"migration still waiting on the lock after {_HUNG_BUDGET_S:.0f}s"
    )
    assert proc.returncode != 0
    assert "lock timeout" in output
    # Default 5s, with room for polling and process exit.
    assert 4.0 <= waited <= 15.0, waited
    assert not _has_added_column(engine, schema)


def test_the_env_variable_overrides_the_lock_timeout(
    engine: Engine, schema: str, alembic_ini: Path
) -> None:
    proc, waited = _blocked_run(engine, alembic_ini, schema, lock_timeout="1s")

    output = proc.communicate()[0]
    assert waited is not None
    assert proc.returncode != 0
    assert "lock timeout" in output
    assert waited < 4.0, waited


def test_zero_waits_for_ever_as_main_did(
    engine: Engine, schema: str, alembic_ini: Path
) -> None:
    """``0`` switches the limit off: the behaviour of ``main``, kept visible."""
    proc, waited = _blocked_run(
        engine, alembic_ini, schema, lock_timeout="0", hung_budget_s=3.0
    )

    proc.communicate()
    assert waited is None, f"migration gave up after {waited:.1f}s"


def test_after_the_lock_is_gone_the_same_upgrade_applies(
    engine: Engine, schema: str, alembic_ini: Path
) -> None:
    """What the deploy's retry relies on: a failed run left nothing half-done."""
    _blocked_run(engine, alembic_ini, schema, lock_timeout="1s")[0].communicate()

    retry = _start_upgrade(alembic_ini, schema, lock_timeout="1s")
    output = retry.communicate(timeout=_START_BUDGET_S)[0]

    assert retry.returncode == 0, output
    assert _has_added_column(engine, schema)
