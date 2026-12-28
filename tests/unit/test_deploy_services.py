"""The deploy's lists of our services match ``docker-compose.prod.yaml``.

A service with a ``build`` section that the deploy does not name keeps running
an old image (DD-SP-B). The workflow checks its first list on the server, in
the middle of a deploy; here every list is checked, in CI: the two build lists,
the rollback hints and the "stop the writers" step of the restore hint.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "deploy.yml"
BACKUP = ROOT / "scripts" / "deploy" / "pre_migrate_backup.sh"

_COMPOSE = yaml.safe_load(
    (ROOT / "docker-compose.prod.yaml").read_text(encoding="utf-8")
)["services"]
_OURS = {name for name, service in _COMPOSE.items() if "build" in service}

_LISTS = {
    "build": (WORKFLOW, re.compile(r'BUILD_SERVICES="([a-z -]+)"'), 2),
    "rollback": (WORKFLOW, re.compile(r"for svc in ([a-z][a-z -]+);"), 2),
    "rollback after a restore": (BACKUP, re.compile(r"for svc in ([a-z -]+);"), 1),
    "stop before a restore": (BACKUP, re.compile(r'yaml stop ([a-z -]+)"'), 1),
}


@pytest.mark.parametrize("name", _LISTS)
def test_every_list_names_every_service_we_build(name: str) -> None:
    path, pattern, times = _LISTS[name]

    found = pattern.findall(path.read_text(encoding="utf-8"))

    assert len(found) == times
    assert all(set(services.split()) == _OURS for services in found), found


def test_our_containers_are_named_as_the_deploy_inspects_them() -> None:
    for name in _OURS:
        assert _COMPOSE[name]["container_name"] == f"course-supporter-{name}"


def _rollback_commands() -> list[str]:
    """The command as printed for the operator and as written in the comment."""
    lines = WORKFLOW.read_text(encoding="utf-8").splitlines()
    printed = [
        m.group(1) for ln in lines if (m := re.search(r"echo '\s+(for svc.*)'$", ln))
    ]
    comment = [m.group(1) for ln in lines if (m := re.search(r"# Rollback: (.*)", ln))]
    return printed + comment


def test_the_rollback_does_not_stop_at_a_service_without_a_previous_image(
    tmp_path: Path,
) -> None:
    """The first deploy of a service: it has no ``:previous`` to go back to.

    The commands run against a ``docker`` that knows no ``:previous`` of the
    mail worker and writes down what it was asked to do.
    """
    calls = tmp_path / "calls"
    docker = tmp_path / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        f'case "$*" in *mail-worker:previous*) exit 1;; esac\necho "$*" >> {calls}\n'
    )
    docker.chmod(0o755)
    commands = _rollback_commands()
    assert len(commands) == 2 and commands[0] == commands[1]

    done = subprocess.run(  # noqa: S603
        ["/bin/bash", "-c", commands[0]],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.returncode == 0, done.stderr
    asked = calls.read_text(encoding="utf-8").splitlines()
    assert [a for a in asked if a.startswith("tag ")] == [
        f"tag course-supporter-{s}:previous course-supporter-{s}:latest"
        for s in ("app", "worker", "homework-worker")
    ]
    assert asked[-1].endswith("up -d")
    assert "mail-worker" in done.stdout


def test_the_mail_worker_waits_for_redis_only() -> None:
    """It must come up, and stay up, without the database; and it is bounded:
    the server's memory is shared with the video worker."""
    mail = _COMPOSE["mail-worker"]

    assert mail["command"][-1] == "course_supporter.mail_worker.MailWorkerSettings"
    assert set(mail["depends_on"]) == {"redis"}
    assert mail["networks"] == ["default"]
    assert mail["deploy"]["resources"]["limits"]["memory"] == "256M"
