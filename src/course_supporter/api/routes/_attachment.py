"""The one ``Content-Disposition`` of every file the API gives to download.

Purpose:
    A presigned link signs the header the storage answers with, and the header
    names the file for the browser that saves it. Names come from people, often
    in Cyrillic, and a header is ASCII: this is the one place a name becomes a
    header, so every download route follows the same rule.

Interface:
    :func:`attachment_disposition` — a file name to the header's value.
"""

from __future__ import annotations

import re
from urllib.parse import quote

_FILENAME_UNSAFE = re.compile(r'[\x00-\x1f\x7f"\\;]')
_NON_ASCII = re.compile(r"[^\x20-\x7e]")


def attachment_disposition(filename: str, *, fallback: str) -> str:
    """A ``Content-Disposition: attachment`` value for a file name (RFC 6266).

    The name goes in twice: percent-encoded UTF-8 in ``filename*``, which
    browsers prefer, and an ASCII ``filename`` for a client that does not know
    the encoded form — without it such a client would name the file after the
    storage key. The characters that could end the quoted value or add a header
    are taken out of both.

    Args:
        filename: The name as its owner gave it, in any script.
        fallback: The name to use when nothing is left of ``filename``.

    Returns:
        The header's value, ASCII only.

    >>> print(attachment_disposition("код.py", fallback="work"))
    attachment; filename="___.py"; filename*=UTF-8''%D0%BA%D0%BE%D0%B4.py
    """
    clean = _FILENAME_UNSAFE.sub("", filename).strip() or fallback
    ascii_name = _NON_ASCII.sub("_", clean)
    encoded = quote(clean, safe="")
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{encoded}"
