"""Unit tests for arq_send_email: what is tried again, what is final, what is logged.

``send_email`` is patched but in the connection tests; the same policy against a
real server, Redis and ARQ is in ``tests/integration/test_mail_worker_redis.py``.
"""

from __future__ import annotations

import socket
from typing import Any
from unittest.mock import AsyncMock, patch

import aiosmtplib
import pytest
import structlog
from arq import Retry
from structlog.testing import capture_logs

from course_supporter.config import get_settings
from course_supporter.mail_worker import MailWorkerSettings
from course_supporter.workers import email_send
from course_supporter.workers.email_send import arq_send_email

_SEND = "course_supporter.workers.email_send.send_email"


@pytest.fixture(autouse=True)
def _fresh_logger(monkeypatch: pytest.MonkeyPatch) -> None:
    """The module's logger swapped for a fresh one.

    A logger bound by an earlier test is cached (``cache_logger_on_first_use``)
    with the processors of that test and would slip past ``capture_logs``.
    """
    monkeypatch.setattr(email_send, "logger", structlog.get_logger())


def _ctx() -> dict[str, Any]:
    return {}


def _reset_context() -> dict[str, str]:
    return {"reset_url": "https://portal.example/t/reset?token=abc", "ttl": "30 хвилин"}


class TestHappyPath:
    @patch(_SEND, new_callable=AsyncMock)
    async def test_renders_and_sends(self, mock_send: AsyncMock) -> None:
        result = await arq_send_email(
            _ctx(),
            message_id="password_reset",
            to="student@example.com",
            context=_reset_context(),
        )
        assert result == {"sent": True}
        mock_send.assert_awaited_once()
        kwargs = mock_send.await_args.kwargs
        assert kwargs["to"] == "student@example.com"
        assert kwargs["subject"] == "Відновлення пароля"
        assert "https://portal.example/t/reset?token=abc" in kwargs["body"]


class TestLanguageSelection:
    @patch(_SEND, new_callable=AsyncMock)
    async def test_without_language_sends_ukrainian(self, mock_send: AsyncMock) -> None:
        result = await arq_send_email(
            _ctx(),
            message_id="password_reset",
            to="student@example.com",
            context=_reset_context(),
        )
        assert result == {"sent": True}
        mock_send.assert_awaited_once()
        kwargs = mock_send.await_args.kwargs
        assert kwargs["subject"] == "Відновлення пароля"
        assert "30 хвилин" in kwargs["body"]

    @patch(_SEND, new_callable=AsyncMock)
    async def test_with_english_language_sends_english(
        self, mock_send: AsyncMock
    ) -> None:
        result = await arq_send_email(
            _ctx(),
            message_id="password_reset",
            to="student@example.com",
            context={
                "reset_url": "https://portal.example/t/reset?token=abc",
                "ttl": "30 minutes",
            },
            language="eng",
        )
        assert result == {"sent": True}
        mock_send.assert_awaited_once()
        kwargs = mock_send.await_args.kwargs
        assert kwargs["subject"] == "Password reset"
        assert "30 minutes" in kwargs["body"]


_RECIPIENT = "someone@private-mail.example"
_SERVER_TEXT = f"<{_RECIPIENT}> says no"


def _refused(code: int) -> aiosmtplib.SMTPRecipientsRefused:
    return aiosmtplib.SMTPRecipientsRefused(
        [aiosmtplib.SMTPRecipientRefused(code, _SERVER_TEXT, _RECIPIENT)]
    )


async def _send(attempt: int = 1, **override: Any) -> dict[str, Any]:
    kwargs = {
        "message_id": "password_reset",
        "to": _RECIPIENT,
        "context": _reset_context(),
        **override,
    }
    return await arq_send_email({"job_try": attempt}, **kwargs)


_TEMPORARY = [
    pytest.param(aiosmtplib.SMTPDataError(451, _SERVER_TEXT), 451, id="4xx"),
    pytest.param(_refused(450), 450, id="recipient-4xx"),
    pytest.param(aiosmtplib.SMTPAuthenticationError(454, "later"), 454, id="login-4xx"),
    pytest.param(aiosmtplib.SMTPServerDisconnected("gone"), None, id="disconnected"),
    pytest.param(aiosmtplib.SMTPConnectError("refused"), None, id="connect"),
    pytest.param(aiosmtplib.SMTPReadTimeoutError("slow"), None, id="read-timeout"),
    pytest.param(TimeoutError(), None, id="budget"),
    pytest.param(ConnectionResetError(), None, id="os-error"),
]

_FINAL = [
    pytest.param(_refused(550), "warning", 550, id="recipient-550"),
    pytest.param(
        aiosmtplib.SMTPNotSupported("SMTPUTF8"), "warning", None, id="non-ascii-address"
    ),
    pytest.param(_refused(530), "error", 530, id="recipient-before-login"),
    pytest.param(
        aiosmtplib.SMTPAuthenticationError(535, "bad key"), "error", 535, id="login"
    ),
    pytest.param(
        aiosmtplib.SMTPSenderRefused(553, "x", "us@x"), "error", 553, id="sender"
    ),
    pytest.param(
        aiosmtplib.SMTPDataError(552, _SERVER_TEXT), "error", 552, id="service-limit"
    ),
    pytest.param(
        aiosmtplib.SMTPException("STARTTLS not supported"), "error", None, id="no-tls"
    ),
    pytest.param(RuntimeError(_SERVER_TEXT), "error", None, id="our-mistake"),
]


class TestTemporary:
    @pytest.mark.parametrize(("exc", "code"), _TEMPORARY)
    @patch(_SEND, new_callable=AsyncMock)
    async def test_is_tried_again_after_a_growing_pause(
        self, mock_send: AsyncMock, exc: Exception, code: int | None
    ) -> None:
        mock_send.side_effect = exc
        pauses = []
        with capture_logs() as logs:
            for attempt in (1, 2, 3, 4):
                with pytest.raises(Retry) as asked:
                    await _send(attempt)
                pauses.append(asked.value.defer_score)

        assert pauses == [15_000, 60_000, 300_000, 900_000]
        assert [(e["attempt"], e["code"]) for e in logs] == [
            (n, code) for n in (1, 2, 3, 4)
        ]
        assert {e["log_level"] for e in logs} == {"warning"}
        assert "private-mail" not in repr(logs)

    @pytest.mark.parametrize(("exc", "code"), _TEMPORARY)
    @patch(_SEND, new_callable=AsyncMock)
    async def test_the_last_attempt_is_an_error(
        self, mock_send: AsyncMock, exc: Exception, code: int | None
    ) -> None:
        mock_send.side_effect = exc
        with capture_logs() as logs:
            result = await _send(5)

        assert result["sent"] is False
        [line] = logs
        assert (line["event"], line["log_level"]) == (
            "email_send.attempts_exhausted",
            "error",
        )
        assert (line["message_id"], line["attempt"]) == ("password_reset", 5)
        assert "private-mail" not in repr(logs) + repr(result)

    async def test_a_refused_connection_is_tried_again(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Through the real transport: nothing listens on the port."""
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))  # bound, not listening: refused
            monkeypatch.setattr(get_settings(), "smtp_host", "127.0.0.1")
            monkeypatch.setattr(get_settings(), "smtp_port", taken.getsockname()[1])
            with pytest.raises(Retry):
                await _send()

    def test_the_worker_allows_exactly_the_attempts_the_pauses_give(self) -> None:
        assert MailWorkerSettings.max_tries == len(email_send.RETRY_PAUSES_S) + 1


class TestFinal:
    @pytest.mark.parametrize(("exc", "level", "code"), _FINAL)
    @patch(_SEND, new_callable=AsyncMock)
    async def test_is_not_tried_again_and_logged_once(
        self, mock_send: AsyncMock, exc: Exception, level: str, code: int | None
    ) -> None:
        mock_send.side_effect = exc
        with capture_logs() as logs:
            result = await _send()

        assert result["sent"] is False
        mock_send.assert_awaited_once()
        [line] = logs
        assert (line["log_level"], line["code"]) == (level, code)
        assert "private-mail" not in repr(logs) + repr(result)

    @patch(_SEND, new_callable=AsyncMock)
    async def test_a_mistake_in_a_template_is_an_error(
        self, mock_send: AsyncMock
    ) -> None:
        with capture_logs() as logs:
            result = await _send(context={"ttl": "30"})

        assert result == {"sent": False, "error": "render_failed"}
        mock_send.assert_not_awaited()
        [line] = logs
        assert line["log_level"] == "error" and line["exc_info"]


class TestBadRecipient:
    """Second line of defence: a list of addresses is never sent to."""

    @patch(_SEND, new_callable=AsyncMock)
    async def test_a_list_of_addresses_is_not_sent(self, mock_send: AsyncMock) -> None:
        result = await arq_send_email(
            _ctx(),
            message_id="password_reset",
            to="a@b.com, c@d.com",
            context=_reset_context(),
        )
        assert result == {"sent": False, "error": "bad_recipient"}
        mock_send.assert_not_awaited()

    @patch(_SEND, new_callable=AsyncMock)
    async def test_the_warning_has_no_address_and_no_domain(
        self, mock_send: AsyncMock
    ) -> None:
        with capture_logs() as logs:
            await arq_send_email(
                _ctx(),
                message_id="password_reset",
                to="me@evil-domain.test, victim@x.com",
                context=_reset_context(),
            )
        warnings = [e for e in logs if e["log_level"] == "warning"]
        assert len(warnings) == 1
        assert warnings[0]["message_id"] == "password_reset"
        assert "evil-domain" not in str(warnings[0])
        assert "victim" not in str(warnings[0])
        mock_send.assert_not_awaited()
