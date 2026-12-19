"""Unit tests for arq_send_email (R1 SMTP microcycle).

Mirrors the s3_cleanup transient-vs-permanent policy: permanent SMTP
rejections are swallowed (logged), transient / connection errors propagate so
ARQ's max_tries retry fires. ``send_email`` is patched — no real SMTP.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import aiosmtplib
import pytest
import structlog
from structlog.testing import capture_logs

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


class TestPermanentSwallowed:
    """5xx and recipients-refused are permanent — return, do not raise."""

    @patch(_SEND, new_callable=AsyncMock)
    async def test_5xx_response_swallowed(self, mock_send: AsyncMock) -> None:
        mock_send.side_effect = aiosmtplib.SMTPResponseException(550, "No such user")
        result = await arq_send_email(
            _ctx(),
            message_id="password_reset",
            to="ghost@example.com",
            context=_reset_context(),
        )
        assert result["sent"] is False
        assert "550" in result["error"]

    @patch(_SEND, new_callable=AsyncMock)
    async def test_recipients_refused_swallowed(self, mock_send: AsyncMock) -> None:
        mock_send.side_effect = aiosmtplib.SMTPRecipientsRefused([])
        result = await arq_send_email(
            _ctx(),
            message_id="password_reset",
            to="ghost@example.com",
            context=_reset_context(),
        )
        assert result["sent"] is False


class TestTransientPropagates:
    """4xx and connection-level errors propagate so ARQ retries."""

    @patch(_SEND, new_callable=AsyncMock)
    async def test_4xx_response_propagates(self, mock_send: AsyncMock) -> None:
        mock_send.side_effect = aiosmtplib.SMTPResponseException(421, "Try later")
        with pytest.raises(aiosmtplib.SMTPResponseException):
            await arq_send_email(
                _ctx(),
                message_id="password_reset",
                to="s@example.com",
                context=_reset_context(),
            )

    @patch(_SEND, new_callable=AsyncMock)
    async def test_connection_error_propagates(self, mock_send: AsyncMock) -> None:
        mock_send.side_effect = aiosmtplib.SMTPServerDisconnected("gone")
        with pytest.raises(aiosmtplib.SMTPServerDisconnected):
            await arq_send_email(
                _ctx(),
                message_id="password_reset",
                to="s@example.com",
                context=_reset_context(),
            )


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
