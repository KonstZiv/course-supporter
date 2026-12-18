"""Zone 3 No. 4: zero-width characters make the text screen quadratic.

In ``signal`` mode (homework) each U+200B becomes a flag, and ``_flag``
counts newlines from the start of the text for every one of them. Doubling
the file then roughly quadruples the time; a linear screen would double it.
"""

from __future__ import annotations

import time

import pytest

from course_supporter.security.text_screen import screen_text

pytestmark = pytest.mark.slow

_LINE = ("x = 1" + "\u200b") * 9 + "\n"  # nine U+200B per line, as in the finding


def _payload(nbytes: int) -> bytes:
    reps = nbytes // len(_LINE.encode("utf-8"))
    return (_LINE * reps).encode("utf-8")


def _time_screen(nbytes: int) -> tuple[float, int, int]:
    raw = _payload(nbytes)
    t0 = time.perf_counter()
    screened = screen_text(raw, name="main.py", mode="signal", languages=["ukr"])
    return time.perf_counter() - t0, len(raw), len(screened.flags)


def test_repro_zone3_04_quadratic_line_count() -> None:
    sizes = [256 * 1024, 512 * 1024, 1024 * 1024]
    runs = [_time_screen(n) for n in sizes]
    for secs, size, flags in runs:
        print(f"\n{size} bytes: {secs:.2f}s, {flags} flags")
    (t1, _, f1), (t2, _, _), (t3, _, _) = runs

    # Found more than zero: the screen really flagged the zero-width lines.
    assert f1 > 0
    # Quadratic, not linear: each doubling costs well over twice the time.
    assert t2 / t1 > 3.0
    assert t3 / t2 > 3.0
    # And the absolute cost at 1 MiB is already many seconds.
    assert t3 > 5.0
