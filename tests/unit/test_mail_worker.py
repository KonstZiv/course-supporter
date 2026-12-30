"""The mail process: light, letters only, and nothing of the others' startup."""

from __future__ import annotations

import logging
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml
from structlog.testing import capture_logs

from course_supporter import mail_worker
from course_supporter.mail_worker import MailWorkerSettings
from course_supporter.worker import WorkerSettings
from course_supporter.workers.email_send import arq_send_email

_COMPOSE = Path(__file__).resolve().parents[2] / "docker-compose.prod.yaml"

# Ours, and the heavy libraries they bring: any of them turns ~50 MB into ~270.
_HEAVY = (
    "course_supporter.worker",
    "course_supporter.api",
    "course_supporter.llm",
    "course_supporter.boot",
    "course_supporter.storage",
    "course_supporter.homework",
    "sqlalchemy",
    "fastapi",
    "aiobotocore",
)


def test_the_process_loads_none_of_the_heavy_modules() -> None:
    """In a clean interpreter: this one has them all loaded already."""
    code = (
        "import sys, course_supporter.mail_worker;"
        f"print([m for m in {_HEAVY!r} if m in sys.modules])"
    )
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert done.stdout.strip() == "[]"


class TestSettings:
    def test_letters_only_on_their_own_queue(self) -> None:
        assert MailWorkerSettings.queue_name == "mail"
        assert MailWorkerSettings.functions == [arq_send_email]
        assert not hasattr(MailWorkerSettings, "cron_jobs")

    def test_several_letters_at_once_each_within_a_minute(self) -> None:
        assert MailWorkerSettings.max_jobs == 4
        assert MailWorkerSettings.job_timeout == 60

    def test_a_stop_waits_for_the_letters_within_dockers_ten_seconds(self) -> None:
        mail = yaml.safe_load(_COMPOSE.read_text(encoding="utf-8"))["services"][
            "mail-worker"
        ]
        assert "stop_grace_period" not in mail
        assert MailWorkerSettings.job_completion_wait == 8

    @pytest.mark.parametrize(
        "name",
        ["keep_result", "poll_delay", "expires_extra_ms", "health_check_interval"],
    )
    def test_the_rest_is_as_the_neighbours_have_it(self, name: str) -> None:
        assert getattr(MailWorkerSettings, name) == getattr(WorkerSettings, name)


class TestStartup:
    @pytest.fixture(autouse=True)
    def _arq_level(self) -> Iterator[None]:
        arq_log = logging.getLogger("arq.worker")
        level = arq_log.level
        yield
        arq_log.setLevel(level)

    async def test_configures_the_log_and_opens_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        configured = MagicMock()
        monkeypatch.setattr(mail_worker, "configure_logging", configured)
        ctx: dict[str, object] = {}

        with capture_logs() as logs:
            await MailWorkerSettings.on_startup(ctx)

        configured.assert_called_once()
        assert ctx == {}
        assert [e["event"] for e in logs] == ["mail_worker_started"]

    async def test_arq_does_not_write_the_arguments_of_a_letter(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(mail_worker, "configure_logging", MagicMock())
        await MailWorkerSettings.on_startup({})
        assert not logging.getLogger("arq.worker").isEnabledFor(logging.INFO)
