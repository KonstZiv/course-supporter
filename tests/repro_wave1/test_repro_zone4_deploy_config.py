"""Zone 4 Nos. 4, 15, 18, 19, 20: defects of the deploy workflow, read as text.

Configuration, so the reproduction is reading: each test names the lines of
``.github/workflows/deploy.yml`` (and, for No. 4, the migration runner) that
carry the defect, and carries a "found more than zero" assertion so that a
moved or renamed file cannot turn the check into a vacuous pass.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_DEPLOY = (_REPO / ".github/workflows/deploy.yml").read_text(encoding="utf-8")
_LINES = _DEPLOY.splitlines()


def _grep(pattern: str) -> list[int]:
    return [i for i, line in enumerate(_LINES, 1) if re.search(pattern, line)]


def test_repro_zone4_04_migrations_without_lock_timeout() -> None:
    migrate = _grep(r"alembic upgrade head")
    up = _grep(r"^\s*docker compose .*\bup -d")  # commands, not the rollback comment
    print(f"\nalembic upgrade head at deploy.yml:{migrate}; first 'up -d' at {up[:1]}")
    assert migrate, "found more than zero: the migration step exists"
    assert up and migrate[0] < up[0]  # migrations run while the old stack is up

    def git_grep(pattern: str, *paths: str) -> list[str]:
        out = subprocess.run(  # noqa: S603 -- fixed argv, patterns from this file
            ["git", "grep", "-n", pattern, "--", *paths],  # noqa: S607
            cwd=_REPO,
            capture_output=True,
            text=True,
            check=False,
        )
        return out.stdout.splitlines()

    # Positive control: the search itself finds the term where it exists.
    assert git_grep("lock_timeout", "tests/integration")
    where = ("migrations", "alembic.ini", ".github", "src/course_supporter/config.py")
    hits = git_grep("lock_timeout\\|PGOPTIONS", *where)
    print(f"lock_timeout/PGOPTIONS in {where}: {hits}")
    assert hits == []


def test_repro_zone4_15_previous_tag_unconditional() -> None:
    tag = _grep(
        r'docker tag "course-supporter-\$svc:latest" "course-supporter-\$svc:previous"'
    )
    build = _grep(r"=== Build ===")
    print(f"\n:latest -> :previous at deploy.yml:{tag}; build at {build}")
    assert tag and build and tag[0] < build[0]
    # The only guard around the tag is "does :latest exist" -- nothing asks
    # whether the image behind :latest ever became healthy.
    guard = _LINES[tag[0] - 2]
    print(f"guard: {guard.strip()}")
    assert "docker image inspect" in guard


def test_repro_zone4_18_ssh_action_floating_tag() -> None:
    uses = _grep(r"uses:\s*appleboy/ssh-action@")
    print(f"\nappleboy/ssh-action at deploy.yml:{uses}")
    assert len(uses) == 3
    for n in uses:
        ref = _LINES[n - 1].split("@", 1)[1].strip()
        assert not re.fullmatch(r"[0-9a-f]{40}", ref), ref  # not pinned to a SHA


def test_repro_zone4_19_no_host_fingerprint() -> None:
    assert len(_grep(r"key: \$\{\{ secrets.VPS_SSH_KEY \}\}")) == 3
    assert _grep(r"^\s*fingerprint:") == []


def test_repro_zone4_20_no_concurrency_group() -> None:
    assert _grep(r"^on:") and _grep(r"^jobs:")
    assert _grep(r"^\s*concurrency:") == []
