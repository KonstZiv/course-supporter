"""How long a migration may wait for a table lock before it gives up.

``alembic upgrade head`` in the deploy runs while the old app still serves
traffic. A DDL statement such as ``ALTER TABLE`` needs an ACCESS EXCLUSIVE
lock; behind a long transaction it queues, and every later query on that
table queues behind it — prod stops until the migration gets its lock.
``lock_timeout`` turns that wait into an error after a few seconds: the
migration transaction rolls back, the deploy retries, and prod keeps
serving in the meantime.

Only the wait for a lock is bounded. ``statement_timeout`` is left alone on
purpose: a data migration that holds its locks has the right to run long.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

from sqlalchemy import Connection, text

MIGRATION_LOCK_TIMEOUT_ENV = "MIGRATION_LOCK_TIMEOUT"
DEFAULT_MIGRATION_LOCK_TIMEOUT = "5s"


def migration_lock_timeout(environ: Mapping[str, str] | None = None) -> str:
    """The ``lock_timeout`` for migrations: the env value, else ``'5s'``.

    Any value Postgres accepts for ``lock_timeout`` works (``'10s'``,
    ``'500ms'``, ``'0'`` to wait forever); an invalid one makes Postgres
    refuse it, so the migration fails before it touches anything. An empty
    or blank value reads as unset.

    Write the value with a unit, e.g. ``5s``: Postgres reads a bare number as
    milliseconds, so ``5`` is 5 ms, not 5 s. (``0`` needs no unit.)
    """
    env = os.environ if environ is None else environ
    value = env.get(MIGRATION_LOCK_TIMEOUT_ENV, "").strip()
    return value or DEFAULT_MIGRATION_LOCK_TIMEOUT


def apply_migration_lock_timeout(connection: Connection, value: str) -> None:
    """Set ``lock_timeout`` for the session of ``connection`` and commit.

    ``set_config`` with ``is_local => false`` is ``SET`` at session level, with
    the value bound as a parameter rather than spliced into SQL. The commit
    closes the transaction SQLAlchemy opened for it, so the migrations start
    their own and the setting, being session-level, carries into it.
    """
    connection.execute(
        text("SELECT set_config('lock_timeout', :value, false)"), {"value": value}
    )
    connection.commit()
