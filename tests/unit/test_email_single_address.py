"""One plain email address: the rule the request schemas and the mail sender share.

The shape check once split only at the first ``@``, so
``"me@evil.com, victim@x.com"`` passed, went to ``To:`` as it was, and the
mailer sent to every address in the list. Locks: the open-course email
(``JoinEmail`` — lower-cased) and the recovery email (case kept) refuse a list,
a display name, a header injection and a second ``@``; a plain address passes.
"""

from __future__ import annotations

import pytest
from pydantic import TypeAdapter, ValidationError

from course_supporter.api.schemas import JoinEmail, RecoveryEmailRequest
from course_supporter.email_address import single_email_address

#: Not one plain address: a list, a display name, a line break, a quoted
#: local part, an address literal, a second ``@``, another spelling of a mailbox.
BAD_ADDRESSES = [
    "a@b.com, c@d.com",
    "a@b.com;c@d.com",
    "A <a@b.com>",
    "a@b.com c@d.com",
    "a@b@c.com",
    "a@b.com\r\nBcc: x@y.com",
    "a@b.com\n",
    "a\t@b.com",
    "a\x00@b.com",
    "a\u200b@b.com",
    "\ufeffa@b.com",
    "a@b.com\u202e",
    "(c)a@b.com",
    '"a b"@c.com',
    "a@[1.2.3.4]",
    "me@evil.com, victim@x.com, v2@y.com",
    # Encoded words: a ``To:`` header decodes each of them to ``victim@x.com``.
    "=?utf-8?q?victim?=@x.com",
    "=?utf-8?q?=76ictim?=@x.com",
    "=?utf-8?b?dmljdGlt?=@x.com",
    "=?utf-8?q?vic?=tim@x.com",
]
_JOIN = TypeAdapter(JoinEmail)


class TestSingleEmailAddress:
    @pytest.mark.parametrize("raw", BAD_ADDRESSES)
    def test_refuses_without_echoing_the_value(self, raw: str) -> None:
        with pytest.raises(ValueError, match="single address") as caught:
            single_email_address(raw)
        assert "@" not in str(caught.value).replace("name@example.com", "")

    @pytest.mark.parametrize("raw", ["@b.com", "a@", "a", "", "@", "a\u2003@b.com"])
    def test_refuses_the_shape_and_unicode_whitespace(self, raw: str) -> None:
        with pytest.raises(ValueError, match="single address"):
            single_email_address(raw)

    def test_strips_and_keeps_the_case(self) -> None:
        assert single_email_address("  Name@Example.COM ") == "Name@Example.COM"

    @pytest.mark.parametrize(
        "raw", ["name@example.com", "a+tag@example.com", "first.last@sub.example.co.uk"]
    )
    def test_accepts(self, raw: str) -> None:
        assert single_email_address(raw) == raw


class TestJoinEmail:
    @pytest.mark.parametrize("raw", BAD_ADDRESSES)
    def test_refuses(self, raw: str) -> None:
        with pytest.raises(ValidationError):
            _JOIN.validate_python(raw)

    @pytest.mark.parametrize(
        ("raw", "kept"),
        [
            ("name@example.com", "name@example.com"),
            ("  Name@Example.COM  ", "name@example.com"),
            ("a+tag@example.com", "a+tag@example.com"),
            ("first.last@sub.example.co.uk", "first.last@sub.example.co.uk"),
        ],
    )
    def test_accepts_lower_cased(self, raw: str, kept: str) -> None:
        assert _JOIN.validate_python(raw) == kept


class TestRecoveryEmailRequest:
    @pytest.mark.parametrize("raw", BAD_ADDRESSES)
    def test_refuses(self, raw: str) -> None:
        with pytest.raises(ValidationError):
            RecoveryEmailRequest(email=raw)

    @pytest.mark.parametrize(
        ("raw", "kept"),
        [
            ("name@example.com", "name@example.com"),
            ("Name@Example.com", "Name@Example.com"),
            ("  Name@Example.com  ", "Name@Example.com"),
            ("a+tag@example.com", "a+tag@example.com"),
            ("first.last@sub.example.co.uk", "first.last@sub.example.co.uk"),
        ],
    )
    def test_accepts_and_keeps_the_case(self, raw: str, kept: str) -> None:
        assert RecoveryEmailRequest(email=raw).email == kept
