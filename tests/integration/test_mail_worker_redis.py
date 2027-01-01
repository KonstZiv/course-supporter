"""The mail process end to end: a real ARQ worker, Redis and an SMTP server.

* a signup's letter goes through the ``mail`` queue and the process started
  exactly as in production, and carries a link that confirms;
* a letter goes out while the default worker is busy;
* a temporary failure is tried again and a final one is not, in the number of
  attempts and of ERROR lines; none of it logs the address or its domain;
* a stop lets a letter being sent finish, and only a slower one goes out again.

No test waits for a pause: the pauses are zero here, their real values are
checked in ``tests/unit/test_email_send_task.py``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
from asyncio.subprocess import Process
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
import structlog
from arq.connections import ArqRedis
from arq.constants import default_queue_name, in_progress_key_prefix
from arq.worker import Worker, func, get_kwargs
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from course_supporter import mail_worker
from course_supporter.config import get_settings
from course_supporter.enqueue import enqueue_email
from course_supporter.mail_worker import MailWorkerSettings
from course_supporter.worker import WorkerSettings
from course_supporter.workers import email_send
from tests._helpers.open_courses import (
    app_client,
    confirm,
    drop_world,
    make_world,
    open_link,
    signup,
)
from tests._helpers.redis_isolation import redis_test_db, redis_test_settings
from tests._helpers.smtp_server import DROP, smtp_server

pytestmark = pytest.mark.requires_redis

LOCAL = "zq7student"
DOMAIN = "zq7-mail.example"
ADDRESS = f"{LOCAL}@{DOMAIN}"


@pytest.fixture()
def no_pauses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        email_send, "RETRY_PAUSES_S", (0,) * len(email_send.RETRY_PAUSES_S)
    )


@pytest.fixture()
def quiet_startup(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The worker's own startup, but the test's log handlers stay in place."""
    monkeypatch.setattr(mail_worker, "configure_logging", lambda **_: None)
    monkeypatch.setattr(email_send, "logger", structlog.get_logger())
    arq_log = logging.getLogger("arq.worker")
    level = arq_log.level
    yield
    arq_log.setLevel(level)


@asynccontextmanager
async def _worker(settings: Any, **override: Any) -> AsyncIterator[Worker]:
    """An ARQ worker of a settings class on the tests' Redis database, that
    stops when its queue is empty."""
    kwargs = {
        **get_kwargs(settings),
        "redis_settings": redis_test_settings(),
        "burst": True,
        "handle_signals": False,
        "poll_delay": 0.01,
        **override,
    }
    worker = Worker(**kwargs)
    try:
        yield worker
    finally:
        await worker.close()


async def _order_letter(pool: ArqRedis, to: str = ADDRESS) -> None:
    # The one letter with no values: nothing pushes its address out of the
    # arguments ARQ would log (it cuts them at 80 characters).
    await enqueue_email(
        arq=pool,
        message_id="recovery_email_changed",
        to=to,
        context={},
        recipient_masked="***",
    )


async def _send_all() -> Worker:
    async with _worker(MailWorkerSettings) as worker:
        await worker.async_run()
        return worker


async def _start_production_process(port: int, *options: str) -> Process:
    """The command of ``docker-compose.prod.yaml``, on the tests' Redis database
    and the test's mail server."""
    base = get_settings().redis_url.rsplit("/", 1)[0]
    return await asyncio.create_subprocess_exec(
        *(sys.executable, "-m", "arq"),
        *("course_supporter.mail_worker.MailWorkerSettings", *options),
        env={
            **os.environ,
            "REDIS_URL": f"{base}/{redis_test_db()}",
            "SMTP_HOST": "127.0.0.1",
            "SMTP_PORT": str(port),
        },
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )


@pytest.mark.requires_db
async def test_a_signup_letter_goes_through_the_production_process(
    arq_redis: ArqRedis,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = await make_world(session_factory)
    try:
        with smtp_server(monkeypatch) as (mailbox, port):
            async with app_client(world, session_factory, arq_redis) as client:  # type: ignore[arg-type]
                key = await open_link(client, world.course)
                made = await signup(client, world.tenant_a, key, "one", ADDRESS)
                assert made.status_code == 202, made.text
                await _order_letter(arq_redis)
                assert await arq_redis.zcard("mail") == 2
                assert await arq_redis.zcard(default_queue_name) == 0

                process = await _start_production_process(port, "--burst")
                output, _ = await asyncio.wait_for(process.communicate(), 60)
                log = output.decode()
                assert process.returncode == 0, log

                [letter] = [
                    x for x in mailbox.letters if "Python basics" in x["Subject"]
                ]
                assert letter["To"] == ADDRESS
                body = letter.get_content()
                found = re.search(r"\S+/join/confirm\?token=\S+", body)
                assert found is not None, body
                token = parse_qs(urlparse(found.group()).query)["token"][0]
                done = await confirm(client, token)
                assert done.status_code == 200, done.text
    finally:
        await drop_world(session_factory, world)
    assert len(mailbox.letters) == 2
    assert log.count("email_send.complete") == 2, log
    for secret in (LOCAL, DOMAIN, token):
        assert secret not in log


async def test_a_letter_goes_out_while_the_default_worker_is_busy(
    arq_redis: ArqRedis, quiet_startup: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    started, release = asyncio.Event(), asyncio.Event()

    async def an_hour_of_video(ctx: dict[str, Any]) -> None:
        started.set()
        await release.wait()

    await arq_redis.enqueue_job("video", _queue_name=default_queue_name)
    with smtp_server(monkeypatch) as (mailbox, _):
        async with _worker(
            WorkerSettings,
            functions=[func(an_hour_of_video, name="video"), *WorkerSettings.functions],
            cron_jobs=None,
            on_startup=None,
            on_shutdown=None,
        ) as busy:
            video = asyncio.create_task(busy.async_run())
            try:
                await asyncio.wait_for(started.wait(), 10)
                await _order_letter(arq_redis)
                await _send_all()

                assert [x["To"] for x in mailbox.letters] == [ADDRESS]
                assert not video.done() and busy.jobs_complete == 0
            finally:
                release.set()
                await video


@pytest.mark.usefixtures("no_pauses", "quiet_startup")
class TestAttempts:
    @pytest.mark.parametrize(
        ("at_recipient", "at_data", "attempts", "sent", "errors"),
        [
            pytest.param([], ["451", "250"], 2, 1, 0, id="451-then-accepted"),
            pytest.param([], ["451"], 5, 0, 1, id="451-always"),
            pytest.param(["450", "250"], [], 2, 1, 0, id="greylisted-then-accepted"),
            pytest.param(["450"], [], 5, 0, 1, id="450-always"),
            pytest.param([DROP, "250"], [], 2, 1, 0, id="connection-lost-once"),
            pytest.param(["550"], [], 1, 0, 0, id="no-such-mailbox"),
            pytest.param([], ["554"], 1, 0, 1, id="the-service-refuses-the-letter"),
        ],
    )
    async def test_by_the_answer_of_the_server(
        self,
        arq_redis: ArqRedis,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        at_recipient: list[str],
        at_data: list[str],
        attempts: int,
        sent: int,
        errors: int,
    ) -> None:
        caplog.set_level(logging.DEBUG)
        await _order_letter(arq_redis)
        with smtp_server(monkeypatch) as (mailbox, _), capture_logs() as logs:
            mailbox.at_recipient, mailbox.at_data = list(at_recipient), list(at_data)
            worker = await _send_all()

        assert mailbox.attempts == attempts
        assert len(mailbox.letters) == sent
        assert worker.jobs_retried == attempts - 1
        assert [e["log_level"] for e in logs].count("error") == errors
        ours = [r for r in caplog.records if not r.name.startswith("mail.")]
        assert not [r for r in ours if r.levelno >= logging.ERROR]
        final = logs[-1]
        assert final["message_id"] == "recovery_email_changed"
        assert final["attempt"] == attempts
        self._assert_private(logs, ours)

    async def test_a_refused_login_is_not_tried_again(
        self,
        arq_redis: ArqRedis,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.DEBUG)
        await _order_letter(arq_redis)
        with (
            smtp_server(monkeypatch, refuse_login=True) as (mailbox, _),
            capture_logs() as logs,
        ):
            worker = await _send_all()

        assert (mailbox.attempts, worker.jobs_retried) == (0, 0)
        [error] = [e for e in logs if e["log_level"] == "error"]
        assert (error["code"], error["attempt"]) == (535, 1)
        ours = [r for r in caplog.records if not r.name.startswith("mail.")]
        self._assert_private(logs, ours)

    @staticmethod
    def _assert_private(logs: list[Any], records: list[logging.LogRecord]) -> None:
        written = repr(logs) + "\n".join(
            f"{r.getMessage()} {r.exc_info!r}" for r in records
        )
        assert LOCAL not in written and DOMAIN not in written, written


async def test_a_stop_lets_a_letter_finish_and_cuts_a_slower_one(
    arq_redis: ArqRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The process of production stopped as Docker stops it, then started again.

    The mail service has taken both letters and has not said so yet: a letter
    the stop cuts here goes out twice.
    """
    quick, slow = f"quick@{DOMAIN}", f"slow@{DOMAIN}"
    with smtp_server(monkeypatch) as (mailbox, port):
        mailbox.slow_s = {quick: 3, slow: 60}
        await _order_letter(arq_redis, quick)
        await _order_letter(arq_redis, slow)

        process = await _start_production_process(port)
        try:
            async with asyncio.timeout(30):
                while len(mailbox.letters) < 2:  # noqa: ASYNC110
                    await asyncio.sleep(0.05)
        finally:
            await _stop_as_docker_does(process)

        [cut] = await arq_redis.zrange("mail", 0, -1)
        # A killed process leaves its mark on the job for up to a minute more:
        # here that minute is over.
        await arq_redis.delete(in_progress_key_prefix + cut.decode())
        mailbox.slow_s = {}
        again = await _start_production_process(port, "--burst")
        output, _ = await asyncio.wait_for(again.communicate(), 60)
        assert again.returncode == 0, output.decode()

    assert sorted(str(x["To"]) for x in mailbox.letters) == [quick, slow, slow]


async def _stop_as_docker_does(process: Process) -> None:
    process.terminate()
    try:
        await asyncio.wait_for(process.wait(), 10)
    except TimeoutError:
        process.kill()
        await process.wait()
