"""``scripts/deploy/pre_migrate_backup.sh`` against stub commands (task 8).

The script's outside commands (alembic, pg_dump, pg_restore --list) are
replaced through its environment hooks, so its own logic — skip, dump,
checks, rotation, refusals — runs here without Docker or a database. The run
against a real Postgres is in the pull request description.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

_SCRIPT = (
    Path(__file__).resolve().parents[2] / "scripts" / "deploy" / "pre_migrate_backup.sh"
)
_SHA = "0123456789abcdef0123456789abcdef01234567"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _alembic_stub(tmp_path: Path, current: str, heads: str) -> str:
    stub = tmp_path / "alembic_stub.sh"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        'echo "INFO  [alembic.runtime.migration] Context impl." >&2\n'
        'case "$1" in\n'
        f"  current) printf '%s' '{current}' ;;\n"
        f"  heads) printf '%s' '{heads}' ;;\n"
        "esac\n"
    )
    stub.chmod(0o755)
    return str(stub)


def _run(
    tmp_path: Path,
    *,
    current: str = "rev_a\n",
    heads: str = "rev_b (head)\n",
    dump: str = "head -c 4096 /dev/zero",
    restore_list: str = "cat >/dev/null",
    extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.update(
        {
            "ALEMBIC_CMD": _alembic_stub(tmp_path, current, heads),
            "PG_DUMP_CMD": dump,
            "PG_RESTORE_LIST_CMD": restore_list,
            "BACKUP_DIR": str(tmp_path / "backups"),
            "GIT_SHA": _SHA,
            "MIN_FREE_BYTES": "1",
        }
    )
    env.update(extra or {})
    bash = shutil.which("bash")
    assert bash is not None
    return subprocess.run(  # noqa: S603 — fixed argv, no shell
        [bash, str(_SCRIPT)], env=env, capture_output=True, text=True, check=False
    )


def _dumps(tmp_path: Path) -> list[Path]:
    return sorted((tmp_path / "backups").glob("pre-migrate-*.dump"))


def test_no_pending_revisions_skips_the_backup(tmp_path: Path) -> None:
    result = _run(tmp_path, current="rev_b (head)\n", heads="rev_b (head)\n")

    assert result.returncode == 0, result.stderr
    assert "pending migrations: none — backup skipped" in result.stdout
    assert not (tmp_path / "backups").exists()


def test_pending_revisions_write_a_checked_private_dump(tmp_path: Path) -> None:
    result = _run(tmp_path)

    assert result.returncode == 0, result.stderr
    [dump] = _dumps(tmp_path)
    assert dump.name.startswith(f"pre-migrate-{_SHA[:12]}-")
    assert dump.stat().st_size == 4096
    assert stat.S_IMODE(dump.stat().st_mode) == 0o600
    assert f"backup: {dump}" in result.stdout
    assert "size: 4096 B" in result.stdout
    assert not list((tmp_path / "backups").glob("*.partial"))


def test_restore_hint_restores_into_a_new_database_first(tmp_path: Path) -> None:
    result = _run(tmp_path)

    assert result.returncode == 0, result.stderr
    hint = result.stdout
    assert "dropdb" not in hint
    assert hint.index("createdb") < hint.index("pg_restore --exit-on-error")
    assert hint.index("pg_restore --exit-on-error") < hint.index("ALTER DATABASE")
    assert "_restore" in hint
    assert "Writes made between this dump and the restore are lost" in hint


def test_an_empty_database_counts_as_pending(tmp_path: Path) -> None:
    result = _run(tmp_path, current="")

    assert result.returncode == 0, result.stderr
    assert len(_dumps(tmp_path)) == 1


def test_rotation_keeps_the_three_newest(tmp_path: Path) -> None:
    backups = tmp_path / "backups"
    backups.mkdir()
    for age, name in enumerate(["old1", "old2", "old3", "old4"]):
        old = backups / f"pre-migrate-{name}.dump"
        old.write_bytes(b"x" * 2048)
        mtime = 1_000_000 - age * 100
        os.utime(old, (mtime, mtime))
    unrelated = backups / "nightly.dump"
    unrelated.write_bytes(b"y")

    result = _run(tmp_path)

    assert result.returncode == 0, result.stderr
    names = {p.name for p in _dumps(tmp_path)}
    assert len(names) == 3
    assert {"pre-migrate-old1.dump", "pre-migrate-old2.dump"} <= names
    assert unrelated.exists()


def test_tiny_dump_fails_and_leaves_nothing(tmp_path: Path) -> None:
    result = _run(tmp_path, dump="head -c 1024 /dev/zero")

    assert result.returncode == 1
    assert "dump is 1024 B" in result.stderr
    assert "prod stays on the old code" in result.stderr
    assert not list((tmp_path / "backups").iterdir())


def test_failing_pg_dump_fails(tmp_path: Path) -> None:
    result = _run(tmp_path, dump="head -c 4096 /dev/zero; exit 3")

    assert result.returncode == 1
    assert "pg_dump failed" in result.stderr
    assert not list((tmp_path / "backups").iterdir())


def test_unreadable_dump_fails(tmp_path: Path) -> None:
    result = _run(tmp_path, restore_list="cat >/dev/null; exit 1")

    assert result.returncode == 1
    assert "pg_restore --list cannot read the dump" in result.stderr
    assert not list((tmp_path / "backups").iterdir())


def test_not_enough_space_without_a_previous_dump_fails(tmp_path: Path) -> None:
    result = _run(tmp_path, extra={"MIN_FREE_BYTES": str(2**62)})

    assert result.returncode == 1
    assert "not enough free space" in result.stderr
    assert not _dumps(tmp_path)


def test_not_enough_space_for_twice_the_previous_dump_fails(tmp_path: Path) -> None:
    backups = tmp_path / "backups"
    backups.mkdir()
    previous = backups / "pre-migrate-previous.dump"
    # Sparse, as large as the free space: twice that cannot fit, no disk used.
    with previous.open("wb") as fh:
        fh.truncate(shutil.disk_usage(backups).free)

    result = _run(tmp_path)

    assert result.returncode == 1
    assert "not enough free space" in result.stderr
    assert _dumps(tmp_path) == [previous]


def test_failing_alembic_fails(tmp_path: Path) -> None:
    result = _run(tmp_path, extra={"ALEMBIC_CMD": "false"})

    assert result.returncode == 1
    assert "alembic current failed" in result.stderr


def test_a_directory_that_cannot_be_chmod_ed_still_gets_the_dump(
    tmp_path: Path,
) -> None:
    """A backups dir owned by someone else: chmod 700 fails, the backup does not."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    real_chmod = shutil.which("chmod")
    assert real_chmod is not None
    fake = bin_dir / "chmod"
    fake.write_text(
        f'#!/usr/bin/env bash\n[ "$1" = 700 ] && exit 1\nexec {real_chmod} "$@"\n'
    )
    fake.chmod(0o755)

    result = _run(tmp_path, extra={"PATH": f"{bin_dir}:{os.environ['PATH']}"})

    assert result.returncode == 0, result.stderr
    assert "warning: cannot chmod 700" in result.stderr
    [dump] = _dumps(tmp_path)
    assert stat.S_IMODE(dump.stat().st_mode) == 0o600
