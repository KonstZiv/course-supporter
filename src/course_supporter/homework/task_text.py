"""Shared budgeted stitcher for the mentor-facing ``task_text``.

task-code-materials commit 6 (ratified R5(b): every consumer guards its
own input). Code segments are verbatim source files, so the stitched
task_text of a project task can reach megabytes — where the previous
unguarded ``"\\n\\n".join`` would ride straight into the mentor stages'
context windows and die with a provider error. The stitch site —
:func:`course_supporter.homework.task_context.load_task_context`, which the
criteria-list service reads the task through as well (task 08 retired the
criteria cache and its private twin of this join) — calls
:class:`TaskTextStitcher`, segment by segment; any new site must call it or
:func:`stitch_task_text`.

Managed degradation (mirror of the ``mentor_context`` drop-with-marker
pattern): segments are added whole, in reading order, until the budget
is hit; the remainder is dropped whole and a visible marker line
records how many segments were skipped. Never a hard failure.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final

# Budget for the stitched task text. It used to mirror a same-sized cap inside
# the delta-context builder; step E removed that one (the project branch now
# refuses an oversize submission before assembly, at a smaller number), so this
# is the only 512 KiB ceiling left. It stays, and on its own reasons: this
# string is the TASK, it rides into the mentor prompts on every branch — not
# just the project one — and nothing upstream bounds it.
MENTOR_TASK_TEXT_MAX_BYTES: Final[int] = 512 * 1024

_SKIP_MARKER: Final[str] = (
    "[TASK_TEXT TRUNCATED: {skipped} of {total} segments dropped "
    "over the {budget}-byte budget]"
)


def stitch_task_text(
    rows: Iterable[str | None],
    *,
    max_bytes: int = MENTOR_TASK_TEXT_MAX_BYTES,
) -> str:
    """Join segment contents with ``"\\n\\n"`` under a byte budget.

    Empty/None rows are dropped (byte-identical to the previous
    unguarded joins for every under-budget input). Over budget,
    trailing segments are dropped WHOLE (a half-segment of source code
    misleads the mentor more than its absence) and a visible marker is
    appended so the degradation is never silent.
    """
    text = TaskTextStitcher(max_bytes)
    for row in rows:
        text.add(row)
    return text.stitched()


class TaskTextStitcher:
    """:func:`stitch_task_text`, a segment at a time.

    Holds what fits the budget and nothing else, so the texts of a whole course
    can be read from the database without all of them being in memory.
    """

    def __init__(self, max_bytes: int = MENTOR_TASK_TEXT_MAX_BYTES) -> None:
        self._max_bytes = max_bytes
        self._included: list[str] = []
        self._used = 0
        self._skipped = 0

    def add(self, content: str | None) -> None:
        """The next segment, in reading order."""
        if not content:
            return
        block_bytes = len(content.encode("utf-8")) + 2  # the "\n\n" joiner
        if self._used + block_bytes <= self._max_bytes:
            self._included.append(content)
            self._used += block_bytes
        else:
            self._skipped += 1

    def stitched(self) -> str:
        """The segments that fit, and the marker if any did not."""
        parts = list(self._included)
        if self._skipped:
            total = len(parts) + self._skipped
            parts.append(
                _SKIP_MARKER.format(
                    skipped=self._skipped, total=total, budget=self._max_bytes
                )
            )
        return "\n\n".join(parts)
