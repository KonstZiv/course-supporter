"""What a data file of a task may be: a text by its beginning, not a program.

An author adds a file the student's program reads: ``cities.csv``, ``map.geojson``,
``server.log``. It goes to no model and is never opened in a browser, only
downloaded, so its encoding, hidden characters and suspicious phrases are not
checked, unlike a material's (``security/stage1.py``): a file in an old or a
mixed encoding may be the very task of the lesson.

The list of extensions is its own. No other kind of material, and no student's
work, takes a file because it is here (``security/policies.py``).
"""

from __future__ import annotations

from typing import Final

from course_supporter.security.exceptions import ErrorCategory, SecurityRejectedError
from course_supporter.security.file_type import detect_charset, extension_of

DATA_FILE_EXTENSIONS: Final = frozenset({"csv", "json", "geojson", "log", "txt"})
DATA_FILE_MAX_BYTES: Final = 10 * 1024 * 1024


def check_data_file_name(filename: str) -> None:
    """Refuse (``FORBIDDEN_TYPE``) a name whose extension is not in the list."""
    extension = extension_of(filename)
    if extension not in DATA_FILE_EXTENSIONS:
        raise SecurityRejectedError(
            ErrorCategory.FORBIDDEN_TYPE,
            f"extension {extension!r} is not one of a data file: "
            f"{', '.join(sorted(DATA_FILE_EXTENSIONS))}",
        )


def check_data_file_size(size: int) -> None:
    """Refuse (``SIZE_LIMIT``) a file over :data:`DATA_FILE_MAX_BYTES`."""
    if size > DATA_FILE_MAX_BYTES:
        raise SecurityRejectedError(
            ErrorCategory.SIZE_LIMIT,
            f"the data file is over {DATA_FILE_MAX_BYTES} bytes",
        )


def check_data_file_content(content: bytes) -> None:
    """Refuse a file that is empty, too large or that libmagic takes for binary.

    ``EMPTY_DOCUMENT``, ``SIZE_LIMIT``, ``MAGIC_MISMATCH``. libmagic judges by the
    beginning of the file, so what follows a long text is not seen, and UTF-16
    without its byte order mark is binary to it. CPU-bound: a route runs it in a
    thread.
    """
    check_data_file_size(len(content))
    if not content:
        raise SecurityRejectedError(
            ErrorCategory.EMPTY_DOCUMENT, "the data file is empty"
        )
    if detect_charset(content) is None:
        raise SecurityRejectedError(
            ErrorCategory.MAGIC_MISMATCH,
            "the data file is not a text: a table, JSON or a log is expected",
        )
