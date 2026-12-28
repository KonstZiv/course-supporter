"""The author's own words on what a task is about: its "Коротко" paragraph.

Purpose:
    The portal shows a student what a task is before it is opened. The
    summary a model wrote of the task cannot be shown: it is made from the
    task's text and can hint at the answer. The author may say it instead, in
    a paragraph of the task that starts with the word :data:`BRIEF_WORD`.

Interface:
    :func:`brief_of` — that paragraph of a task's text as one plain line, or
    ``None``.

The rule:
    * The paragraph starts at the first line that begins — after spaces and
      quote marks (``>``) — with the word and a colon, in any case, with
      emphasis or without: ``**Коротко:**``, ``**Коротко**:``, ``Коротко:``.
      The word inside a sentence starts nothing.
    * It goes on to the first blank line or heading.
    * The word, the colon and the Markdown of emphasis, code and links are
      taken off, leaving their text; every run of whitespace is one space.
    * Longer than :data:`MAX_BRIEF_CHARS`, it is cut between words and ends
      with ``…``. Nothing after the colon is no brief.
"""

from __future__ import annotations

import re
from typing import Final

BRIEF_WORD: Final = "Коротко"
"""The word an author starts the paragraph with ("In short").

Agreed with the authors and the portal: it is written in the texts of tasks,
so another word here would leave every paragraph already written unread.
"""

MAX_BRIEF_CHARS: Final = 600
"""The longest brief the portal is given, the ``…`` of a cut one included."""

_LABEL: Final = re.compile(
    rf"[*_]{{0,3}}{BRIEF_WORD}[*_]{{0,3}}\s*:[*_]{{0,3}}", re.IGNORECASE
)
_HEADING: Final = re.compile(r"#{1,6}(?:\s|$)")

# An escaped character, or a code span: its text is the author's, not markup.
# Every quantifier below is bounded, so a hostile text costs linear time.
_LITERAL: Final = re.compile(
    r"\\(?P<escaped>[\\`*_\[\]()<>#])|(?P<ticks>`{1,3})(?P<code>.{1,600}?)(?P=ticks)"
)
_LINK: Final = re.compile(
    r"!?\[(?P<text>[^\[\]]{0,600})\](?:\([^()]{0,2000}\)|\[[^\[\]]{0,600}\])"
)
# The emphasized text holds no mark of its kind but one inside a word (``2*3``,
# ``task_id``): a mark that is never closed is looked for only up to the next
# one, and emphasis within emphasis comes off from the inside.
_EMPHASIS: Final = (
    re.compile(
        r"(?P<mark>\*{1,3})(?=\S)(?P<text>(?:[^*]|(?<=\w)\*(?=\w)){1,600}?)"
        r"(?<=\S)(?P=mark)"
    ),
    # An underscore inside a word is never a mark.
    re.compile(
        r"(?<!\w)(?P<mark>_{1,3})(?=\S)(?P<text>(?:[^_]|(?<=\w)_(?=\w)){1,600}?)"
        r"(?<=\S)(?P=mark)(?!\w)"
    ),
)
_EMPHASIS_DEPTH: Final = 3
"""Emphasis within emphasis is taken off this many levels deep."""


def brief_of(text: str) -> str | None:
    """The author's brief in a task's text, or ``None`` without one.

    >>> brief_of("Завдання 1\\n\\n**Коротко:** напишіть `f(x)`\\nй тест.\\n\\n# 2")
    'напишіть f(x) й тест.'
    >>> brief_of("Опишіть коротко: що зроблено.") is None
    True
    """
    paragraph = _brief_paragraph(text)
    if paragraph is None:
        return None
    # The label goes last: emphasis may close after it (``**Коротко: …**``).
    plain = _LABEL.sub("", " ".join(_without_markdown(paragraph).split()), count=1)
    plain = plain.strip()
    if len(plain) <= MAX_BRIEF_CHARS:
        return plain or None
    head = plain[: MAX_BRIEF_CHARS - 1]
    if plain[MAX_BRIEF_CHARS - 1] != " ":
        head = head.rpartition(" ")[0] or head
    return f"{head.rstrip()}…"


def _brief_paragraph(text: str) -> str | None:
    """The paragraph the word starts, the word included, on one line."""
    paragraph: list[str] = []
    for line in text.split("\n"):
        content = line.lstrip(" \t>")
        if not paragraph:
            if _LABEL.match(content):
                paragraph.append(content)
        elif not content.strip() or _HEADING.match(content):
            break
        else:
            paragraph.append(content)
    return " ".join(paragraph) or None


def _without_markdown(text: str) -> str:
    """``text`` without the marks of emphasis, code and links."""
    literals: list[str] = []

    def keep(match: re.Match[str]) -> str:
        literals.append(match["escaped"] or match["code"])
        return f"\x00{len(literals) - 1}\x00"

    plain = _LITERAL.sub(keep, text.replace("\x00", ""))
    plain = _LINK.sub(lambda match: match["text"], plain)
    for _ in range(_EMPHASIS_DEPTH):
        for emphasis in _EMPHASIS:
            plain = emphasis.sub(lambda match: match["text"], plain)
    return re.sub(r"\x00(\d+)\x00", lambda match: literals[int(match[1])], plain)
