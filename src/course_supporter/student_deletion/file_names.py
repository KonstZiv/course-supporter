"""The old file name, replaced wherever the platform wrote it (Б-2, addendum 1).

A review names the submitted file where a remark points — ``quote_file`` and
the position ``name:12-14`` in ``review_result`` (``homework/text_result.py``),
the italic position line in ``review_markdown``
(``homework/review_assembler.py``), the model's answers in the call register —
and free text may mention it. Owner's decision of 26.11: the command replaces
the old name everywhere except in the stored file's own content and the
container logs.

The rule is an EXACT match of the whole name (with its extension), standing on
its own: not part of a longer word or name (``a.py`` is not replaced inside
``data.py``) and not after a path separator — ``src/main.py`` inside a
project's archive is a path of the work, not the name of the upload, and is
not touched. A position's ``:12`` after the name is not part of the name and
stays. In JSON both keys and string values are rewritten; numbers, booleans and
nulls never hold a name.

The same name written another way is still the name:

* in the other Unicode form — Stage 1 gives the review the NFC form, while
  ``original_filename`` keeps the upload's own (NFD from macOS);
* after ``./``, and inside markdown emphasis with underscores (``_name.py_``);
* escaped, in a column that holds raw JSON text: ``\\uXXXX`` letters, or a
  name right after ``\\n``. The text is read through its escapes and only the
  name's own characters are rewritten, so it works for JSON that is cut off or
  stands inside other text, and the rest keeps its bytes.
"""

from __future__ import annotations

import json
import re
import unicodedata
from bisect import bisect_right
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

_ESCAPE: Final = re.compile(
    r"\\(?:u[dD][89abAB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}"
    r'|u[0-9a-fA-F]{4}|["\\/bfnrt_])'
)
"""A JSON escape (a surrogate pair is one), or markdown's escaped underscore."""

_MAX_ESCAPE_DEPTH: Final = 3
"""JSON text inside a JSON string inside ...: how deep the escapes are read."""

_MAX_EMPHASIS: Final = 500
"""How far after a name its emphasis may close: a bound on the search."""

_LETTER: Final = r"\w\u0300-\u036f"
"""A character of a word; the marks are the tail of a decomposed letter."""


def _unescape(escape: str) -> str:
    return "_" if escape == r"\_" else str(json.loads(f'"{escape}"'))


@dataclass(frozen=True, slots=True)
class _Unescaped:
    """A text read through its escapes, and where each part of it stood."""

    text: str
    at: list[int]
    source: list[int]
    """``text[at[i]]`` stood at ``source[i]``; up to ``at[i + 1]`` the two run
    in step."""

    @classmethod
    def of(cls, value: str) -> _Unescaped | None:
        """None when ``value`` holds no escape."""
        parts: list[str] = []
        at, source, length, last = [0], [0], 0, 0
        for escape in _ESCAPE.finditer(value):
            for part, end in (
                (value[last : escape.start()], escape.start()),
                (_unescape(escape.group()), escape.end()),
            ):
                parts.append(part)
                length += len(part)
                at.append(length)
                source.append(end)
            last = escape.end()
        if not parts:
            return None
        return cls("".join([*parts, value[last:]]), at, source)

    def origin(self, position: int) -> int:
        i = bisect_right(self.at, position) - 1
        return self.source[i] + position - self.at[i]


@dataclass(frozen=True, slots=True)
class NameReplacer:
    """Replaces each old name of a mapping by its new name (module docstring)."""

    pattern: re.Pattern[str] | None
    mapping: Mapping[str, str]

    def text(self, value: str) -> tuple[str, int]:
        """The text with every old name replaced, and how many were."""
        parts: list[str] = []
        last = 0
        # From the left, the longer first: a name read through the escapes
        # may cover a shorter one found in the text as it stands.
        for start, end, new in sorted(
            self._found(value, _MAX_ESCAPE_DEPTH), key=lambda f: (f[0], -f[1])
        ):
            if start >= last:
                parts += [value[last:start], new]
                last = end
        if not parts:
            return value, 0
        return "".join([*parts, value[last:]]), len(parts) // 2

    def _found(self, value: str, depth: int) -> set[tuple[int, int, str]]:
        """Where the names stand in ``value``, each with its new name."""
        if self.pattern is None:
            return set()
        found = {
            (*m.span("name"), self.mapping[m["name"]])
            for m in self.pattern.finditer(value)
        }
        if depth and "\\" in value and (inner := _Unescaped.of(value)) is not None:
            found |= {
                (inner.origin(start), inner.origin(end), new)
                for start, end, new in self._found(inner.text, depth - 1)
            }
        return found

    def value(self, value: Any) -> tuple[Any, int]:
        """A column's value (text or JSON) rewritten, and the replacements."""
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, list):
            items = [self.value(item) for item in value]
            return [v for v, _ in items], sum(n for _, n in items)
        if isinstance(value, dict):
            rewritten: dict[Any, Any] = {}
            total = 0
            for key, item in value.items():
                new_key, in_key = self.text(key) if isinstance(key, str) else (key, 0)
                new_item, in_item = self.value(item)
                rewritten[new_key] = new_item
                total += in_key + in_item
            return rewritten, total
        return value, 0


def name_replacer(mapping: Mapping[str, str]) -> NameReplacer:
    """A replacer for ``mapping`` (old name → new name), each old name in the
    form given, in NFC and in NFD; names equal to their new name, and empty
    ones, are left out."""
    kept = {
        form: new
        for old, new in mapping.items()
        if old and old != new
        for form in (
            unicodedata.normalize("NFD", old),
            unicodedata.normalize("NFC", old),
            old,
        )
    }
    if not kept:
        return NameReplacer(None, {})
    # The longest first: a name that is the tail of another must not win.
    names = sorted(kept, key=len, reverse=True)
    alternatives = "|".join(re.escape(name) for name in names)
    pattern = re.compile(
        # Underscores before the name are emphasis only when the same run
        # closes soon on the line; otherwise they begin a longer name. An
        # escape after it may be a letter: the unescaped text decides.
        rf"(?<![{_LETTER}.\-/\\])(?P<open>_{{1,3}})?(?:\./)?"
        rf"(?P<name>{alternatives})"
        rf"(?=_{{0,3}}(?![{_LETTER}\-]|\.?\\u[0-9a-fA-F]{{4}}|\.\w|\\_))"
        rf"(?(open)(?=(?:[^\n]{{0,{_MAX_EMPHASIS}}}?\S)?(?P=open)(?!\w)))"
    )
    return NameReplacer(pattern, kept)
