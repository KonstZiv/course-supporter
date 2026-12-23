"""The student's replies, blanked where a later review repeats them (Б-2).

A review that answered the student's replies to remarks keeps each one word
for word beside its answer: ``said`` in ``review_result.replies``
(``homework/text_result.py``, ``replies_answered``) and the same words in
``review_markdown`` (``homework/review_assembler.py``, ``_replies_section``).
The deletion blanks the reply itself (``remark_comments.body``), so the copies
go with it; the Mentor's answers stay.
"""

from __future__ import annotations

import re
from typing import Any


def blank_replies(
    review: dict[str, Any] | None, markdown: str | None, blank: str
) -> tuple[dict[str, Any] | None, str | None, int]:
    """The review and its markdown with ``blank`` for the student's words, and
    how many replies were blanked."""
    replies = review.get("replies") if isinstance(review, dict) else None
    if review is None or not isinstance(replies, list):
        return review, markdown, 0
    rewritten: list[Any] = []
    pairs: dict[tuple[str, str], None] = {}
    blanked = 0
    for reply in replies:
        said = reply.get("said") if isinstance(reply, dict) else None
        if not isinstance(said, str) or not said or said == blank:
            rewritten.append(reply)
            continue
        rewritten.append({**reply, "said": blank})
        blanked += 1
        pairs[said, str(reply.get("answer"))] = None
    if not blanked:
        return review, markdown, 0
    if markdown is not None:
        for said, answer in pairs:
            markdown = _blank_in_markdown(markdown, said, answer, blank)
    return {**review, "replies": rewritten}, markdown, blanked


def _blank_in_markdown(markdown: str, said: str, answer: str, blank: str) -> str:
    """The reply blanked between its label and its answer's line, so that a
    short one ("ok") is not blanked across the review; a markdown that is not
    laid out so loses the words wherever they stand whole."""
    laid_out = (
        rf"(?m)(?<=:\*\* ){re.escape(said)}(?=\n- \*\*[^\n]+:\*\* {re.escape(answer)}$)"
    )
    for pattern in (laid_out, rf"(?<!\w){re.escape(said)}(?!\w)"):
        rewritten, found = re.subn(pattern, lambda _: blank, markdown)
        if found:
            return rewritten
    return markdown
