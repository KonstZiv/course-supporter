"""One rule for an email address: the request schemas and the mail sender share it."""

from __future__ import annotations

import unicodedata

#: Characters that turn one address into a list, a display name, a quoted or
#: bracketed form or a header — none is allowed anywhere in the address.
_ADDRESS_FORBIDDEN = frozenset(',;<>()"\\[]:')


def single_email_address(raw: str) -> str:
    """Return ``raw`` stripped, if it is exactly one plain address.

    The shape is one ``@`` with a non-empty local part and domain. Refused
    anywhere in the value: whitespace of any kind, control characters (a
    control character at an end is refused too, not stripped), the characters
    ``, ; < > ( ) " \\ [ ] :`` and a second ``@`` — so a list of addresses, a
    display name or an injected header never reaches ``To:``. Nothing else is
    checked (no dot in the domain, no IDN rules): the confirm mail proves the
    rest. The case is kept; the message never repeats the value.
    """
    value = raw.strip()
    local, sep, domain = value.partition("@")
    if (
        not sep
        or not local
        or not domain
        or "@" in domain
        or any(unicodedata.category(c) == "Cc" for c in raw)
        or any(c.isspace() or c in _ADDRESS_FORBIDDEN for c in value)
    ):
        msg = "email must be a single address (e.g. name@example.com)"
        raise ValueError(msg)
    return value
