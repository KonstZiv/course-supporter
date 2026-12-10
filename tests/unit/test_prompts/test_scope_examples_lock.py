"""Lock: the scope prompts of addendum 3 are their predecessors plus one block.

``prompts/criteria_decomposition/v4.md`` is ``v3.md`` with one marked block of
examples of ``scope``; ``prompts/criteria_scope_marking/v2.md`` is ``v1.md``
with the same block — and nothing else in either file moved (task 13b,
addendum 3; locked in step 3). Read as files, not rendered: a change outside
the block — in a template tag, a comment, a blank line — turns this red even
where a render would hide it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_BEGIN = "{# ── 13b addendum 3: examples of scope — begin ── #}"
_END = "{# ── 13b addendum 3: examples of scope — end ── #}"

_PAIRS = [
    ("prompts/criteria_decomposition/v3.md", "prompts/criteria_decomposition/v4.md"),
    ("prompts/criteria_scope_marking/v1.md", "prompts/criteria_scope_marking/v2.md"),
]


def _read(ref: str) -> str:
    return (_REPO_ROOT / ref).read_text(encoding="utf-8")


def _split(ref: str) -> tuple[str, str]:
    """The file without its marked block, and the block, marks included."""
    raw = _read(ref)
    assert raw.count(_BEGIN) == raw.count(_END) == 1, ref
    start = raw.index(_BEGIN)
    end = raw.index(_END) + len(_END)
    assert start < end
    return raw[:start] + raw[end:], raw[start:end]


@pytest.mark.parametrize(("before", "after"), _PAIRS)
def test_the_new_file_is_the_old_one_with_the_block(before: str, after: str) -> None:
    without, _ = _split(after)
    assert without == _read(before)


@pytest.mark.parametrize(("before", "_after"), _PAIRS)
def test_the_old_file_has_no_block(before: str, _after: str) -> None:
    raw = _read(before)
    assert _BEGIN not in raw
    assert _END not in raw


def test_the_block_is_the_same_in_both_files() -> None:
    blocks = {_split(after)[1] for _, after in _PAIRS}
    assert len(blocks) == 1
    [block] = blocks
    assert "### Examples of `scope`" in block
    assert '"У кожній із трьох задач присутня секція Goal." → `work`' in block
