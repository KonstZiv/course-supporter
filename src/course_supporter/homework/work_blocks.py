"""The blocks of a work: what a verdict of one place depends on (task 13b, step 2).

Purpose:
    The resubmission safeguard keeps an earlier "met" only while no block of
    the work its item depends on has changed since the submission where the
    model itself said "met" (the operator's rule of 2026-12-05). This module
    says what a block of a work is, which blocks hold a quote's lines, and
    what changed between two works — for the safeguard and for the
    explanation, which is shown the changes since the previous attempt. Pure:
    no session, no clock, no file system.

Interface:
    :func:`squeezed` — a text as quotes and blocks are compared.
    :class:`BlockFile` — what is read of a file (``criteria_verdicts.WorkFile``
    has it).
    :class:`BlockKind`, :class:`BlockKey`, :class:`Block` — a block and its key.
    :class:`WorkBlocks` — a work cut into blocks: :meth:`WorkBlocks.get`,
    :meth:`WorkBlocks.holding`, :meth:`WorkBlocks.same_work`.
    :func:`paired` — an earlier work keyed as a later one reads it: the one
    place where two works are matched, for the safeguard and the explanation.
    :func:`compare`, :class:`BlockChanges` — the blocks removed, added and
    changed between two works; :func:`change_lines` — the same as the lines
    the explanation is shown; :func:`is_cut` — whether those lines were cut
    short (Z-5: the explanation is then told its list is incomplete).

The blocks (each file of a work on its own — a project file by file):

* Markdown and plain text (``.md``, ``.markdown``, ``.txt``) — the sections of
  their ATX headings (``#`` to ``######``, at most three spaces before them,
  never inside a fenced code block). A section runs from its heading to the
  next heading of any level; its key is the path of titles — its own and of
  the headings above it, by level — so ``## Task 2 / ### Tests`` and
  ``## Task 3 / ### Tests`` are two keys. The text before the first heading
  is a block of its own; a file without a heading is one block.
* Python (``.py``) — each top-level function and class, its decorators
  included, keyed by its name; every other line of the module together is
  one more block, "the rest of the module". A module that does not parse is
  one block.
* Any other file — other code, a notebook — and a file without lines
  (``has_lines`` false: docx, pdf) is one block.

A key is the file, the kind, the path and an ordinal: 1, and 2, 3… for the
next blocks of the same file, kind and path. Two works of exactly one file
each are the same file, whatever its name (:func:`paired`): the file's name is
then no part of the match. A work of several files — a project — is matched
by path. A text before the first heading
and a rest of the module of nothing but whitespace are no block: adding a
blank line is no change. "A block has not changed" — its :func:`squeezed`
text is the same: NFC, no byte-order mark, no whitespace at all, the
comparison of a quote with the work (``criteria_verdicts.SubmittedWork.find``)
— so CRLF, indentation, a decomposed accent and a re-wrapped line are no
change, while a line put into a comment is.

Replacing:
    The safeguard and the explanation depend on :class:`WorkBlocks`,
    :func:`compare` and :func:`change_lines` alone; another way of cutting a
    work replaces ``_cut`` and the functions it calls.
"""

from __future__ import annotations

import ast
import re
import unicodedata
import warnings
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from types import MappingProxyType
from typing import Final, Protocol

from course_supporter.llm.prompt_json import prompt_json

BOM: Final = chr(0xFEFF)
"""The byte-order mark, which no comparison sees."""

MAX_CHANGE_LINES: Final = 20
"""The most lines :func:`change_lines` gives the explanation (task 13b)."""

MAX_CHANGE_CHARS: Final = 2_000
"""The most characters of the lines :func:`change_lines` gives, as the slot
``<work_changes>`` holds them: their JSON by the prompts' own rule
(``llm.prompt_json``, ``<`` and ``>`` escaped) — about 572 tokens at the
router's 3.5 characters a token, the number the explanation's ceilings count
(``config/submission_paths.yaml``). A heading is the student's: its length is
not ours to bound."""

_TEXT_SUFFIXES: Final = frozenset({"md", "markdown", "txt"})
_PYTHON_SUFFIXES: Final = frozenset({"py"})

_HEADING: Final = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?[ \t]*$")
_CLOSING: Final = re.compile(r"(?:^|[ \t]+)#+$")
_FENCE: Final = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def ignored(char: str) -> bool:
    """A character no comparison of a quote or a block sees."""
    return char.isspace() or char == BOM


def squeezed(text: str) -> str:
    """``text`` as quotes and blocks are compared: NFC, no BOM, no whitespace.

    >>> squeezed("def f(x):\\r\\n    return x\\n") == squeezed("def f(x): return x")
    True
    """
    return "".join(c for c in unicodedata.normalize("NFC", text) if not ignored(c))


class BlockFile(Protocol):
    """What the blocks read of one file of a work."""

    @property
    def name(self) -> str: ...

    @property
    def text(self) -> str: ...

    @property
    def has_lines(self) -> bool: ...


class BlockKind(StrEnum):
    """What a block is."""

    FILE = "file"
    """A whole file."""
    BEFORE_HEADINGS = "before_headings"
    """The text of a Markdown or text file before its first heading."""
    SECTION = "section"
    """A heading and its text up to the next heading."""
    DEFINITION = "definition"
    """A top-level function or class of a Python module."""
    MODULE_REST = "module_rest"
    """Every line of a Python module outside its top-level definitions."""


@dataclass(frozen=True, slots=True)
class BlockKey:
    """The name a block keeps from one work to the next.

    Attributes:
        file: The file's name, as the doors read it.
        kind: What the block is.
        path: The titles of a section's heading and of the headings above it,
            outermost first; a definition's name; empty otherwise.
        ordinal: 1, and 2, 3… for the next blocks of the same file, kind and
            path.
    """

    file: str
    kind: BlockKind
    path: tuple[str, ...] = ()
    ordinal: int = 1

    @property
    def label(self) -> str:
        """The key in words, as the explanation is shown it.

        >>> BlockKey("work.md", BlockKind.SECTION, ("Task 2", "Tests")).label
        'work.md :: Task 2 :: Tests'
        >>> BlockKey("main.py", BlockKind.DEFINITION, ("solve",), 2).label
        'main.py :: solve #2'
        """
        parts = [self.file]
        if self.kind is BlockKind.BEFORE_HEADINGS:
            parts.append("(before the first heading)")
        elif self.kind is BlockKind.MODULE_REST:
            parts.append("(the rest of the module)")
        else:
            parts.extend(self.path)
        text = " :: ".join(parts)
        return text if self.ordinal == 1 else f"{text} #{self.ordinal}"


@dataclass(frozen=True, slots=True)
class Block:
    """One block of a work.

    Attributes:
        key: Its name.
        lines: Its runs of physical lines, from 1, first and last of each, in
            order; ``None`` for a file without lines, which is one block.
        squeezed: Its text as blocks are compared (:func:`squeezed`).
    """

    key: BlockKey
    lines: tuple[tuple[int, int], ...] | None
    squeezed: str

    def touches(self, first: int, last: int) -> bool:
        """Whether one of the lines ``first`` to ``last`` is the block's."""
        if self.lines is None:
            return True
        return any(start <= last and first <= end for start, end in self.lines)


class WorkBlocks:
    """A work cut into blocks, file by file, in the order given.

    >>> work = WorkBlocks([_File("a.md", "# One\\nx\\n# Two\\ny\\n")])
    >>> [block.key.label for block in work.blocks]
    ['a.md :: One', 'a.md :: Two']
    >>> [block.key.label for block in work.holding("a.md", (4, 4))]
    ['a.md :: Two']
    """

    def __init__(self, files: Iterable[BlockFile]) -> None:
        by_file: dict[str, tuple[Block, ...]] = {}
        texts: dict[str, str] = {}
        for file in files:
            if file.name in by_file:
                continue
            by_file[file.name] = _cut(file)
            texts[file.name] = squeezed(file.text)
        self._hold(by_file, texts)

    def _hold(
        self, by_file: dict[str, tuple[Block, ...]], texts: dict[str, str]
    ) -> None:
        """Keep the blocks by the file's own name and the texts by their key's."""
        self._by_file: Mapping[str, tuple[Block, ...]] = MappingProxyType(by_file)
        self._texts: Mapping[str, str] = MappingProxyType(texts)
        self._by_key = {block.key: block for block in self.blocks}

    def _keyed_as(self, name: str) -> WorkBlocks:
        """This work of one file, its blocks keyed under the file name ``name``.

        :meth:`holding` still finds them by the file's own name: the name a
        quote of this work was placed in.
        """
        [(own, blocks)] = self._by_file.items()
        [text] = self._texts.values()
        work = WorkBlocks(())
        work._hold(
            {own: tuple(replace(b, key=replace(b.key, file=name)) for b in blocks)},
            {name: text},
        )
        return work

    @property
    def blocks(self) -> tuple[Block, ...]:
        """Every block, file by file, each file's in its order."""
        return tuple(block for blocks in self._by_file.values() for block in blocks)

    def get(self, key: BlockKey) -> Block | None:
        """The block of this key, or ``None``."""
        return self._by_key.get(key)

    def holding(self, file: str, lines: tuple[int, int] | None) -> tuple[Block, ...]:
        """The blocks that hold a quote's lines in ``file``.

        Normally one: a quote is one line of the work, at most a line the
        search found across a line break, inside a block. ``lines`` ``None``
        — a file without lines, or no lines known — gives every block of the
        file, so the whole file is what is compared. Empty when the file is
        not in the work or the lines are not in the file.
        """
        blocks = self._by_file.get(file, ())
        if lines is None:
            return blocks
        first, last = lines
        return tuple(block for block in blocks if block.touches(first, last))

    def same_work(self, other: WorkBlocks) -> bool:
        """Whether the two works are the same: the same files, each the same.

        Each file's whole text, :func:`squeezed`, by its name.
        """
        return dict(self._texts) == dict(other._texts)


@dataclass(frozen=True, slots=True)
class BlockChanges:
    """What changed in a work's blocks since another.

    Attributes:
        removed: Keys of the earlier work the later does not have, in the
            earlier work's order.
        added: Keys of the later work the earlier did not have, in its order.
        changed: Keys of both whose text is not the same, in the later
            work's order.
    """

    removed: tuple[BlockKey, ...]
    added: tuple[BlockKey, ...]
    changed: tuple[BlockKey, ...]


def paired(before: WorkBlocks, after: WorkBlocks) -> WorkBlocks:
    """``before`` keyed as ``after`` reads it — where two works are matched.

    Addendum 4 (2026-12-07): when each of the two works is exactly one file,
    it is the same file, whatever its name — ``tasks.md`` handed in again as
    ``tasks-wrong.md`` or ``tasks (1).md``. The file's name is then no part of
    the match: the earlier file's blocks are keyed under the later file's
    name, so a section left as it was is the same block, and a key's label
    keeps the name the work has now. A work of several files — a project —
    is matched by path, as it is. Both readers match through this function:
    :func:`compare` (the explanation's list of changes) and the safeguard
    (``criteria_verdicts._kept_by_safeguard``).

    >>> before = WorkBlocks([_File("tasks.md", "# One\\nx\\n")])
    >>> after = WorkBlocks([_File("tasks-wrong.md", "# One\\nx\\n")])
    >>> [b.key.label for b in paired(before, after).blocks]
    ['tasks-wrong.md :: One']
    """
    if len(before._by_file) != 1 or len(after._by_file) != 1:
        return before
    [name] = after._by_file
    return before if name in before._by_file else before._keyed_as(name)


def compare(before: WorkBlocks, after: WorkBlocks) -> BlockChanges:
    """The blocks removed, added and changed from ``before`` to ``after``.

    The two works are matched by :func:`paired`.
    """
    before = paired(before, after)
    removed = tuple(
        block.key for block in before.blocks if after.get(block.key) is None
    )
    added: list[BlockKey] = []
    changed: list[BlockKey] = []
    for block in after.blocks:
        earlier = before.get(block.key)
        if earlier is None:
            added.append(block.key)
        elif earlier.squeezed != block.squeezed:
            changed.append(block.key)
    return BlockChanges(removed=removed, added=tuple(added), changed=tuple(changed))


def change_lines(
    changes: BlockChanges,
    *,
    limit: int = MAX_CHANGE_LINES,
    max_chars: int = MAX_CHANGE_CHARS,
) -> tuple[str, ...]:
    """The changes as the explanation is shown them: one block a line.

    ``removed``, then ``changed``, then ``added``, each with the block's
    :attr:`BlockKey.label`; at most ``limit`` lines and ``max_chars``
    characters of their JSON (:data:`MAX_CHANGE_CHARS`), the last line
    counting the rest when there are more. A line is never cut in the middle:
    one that does not fit is counted with the rest. :func:`is_cut` tells such a
    list from a whole one.

    >>> change_lines(
    ...     BlockChanges(
    ...         removed=(BlockKey("w.md", BlockKind.SECTION, ("Task 3",)),),
    ...         added=(),
    ...         changed=(BlockKey("w.md", BlockKind.SECTION, ("Task 1",)),),
    ...     )
    ... )
    ('removed: w.md :: Task 3', 'changed: w.md :: Task 1')
    """
    lines = [
        *(f"removed: {key.label}" for key in changes.removed),
        *(f"changed: {key.label}" for key in changes.changed),
        *(f"added: {key.label}" for key in changes.added),
    ]
    if len(lines) <= limit and _slot_chars(lines) <= max_chars:
        return tuple(lines)
    kept = lines[: limit - 1]
    while kept and _slot_chars([*kept, _more(len(lines) - len(kept))]) > max_chars:
        kept.pop()
    return (*kept, _more(len(lines) - len(kept)))


_MORE_PREFIX: Final = "… and "
"""How the last line of a cut list begins. A line of a whole list begins with
``removed: ``, ``changed: `` or ``added: ``, never with this."""


def _more(count: int) -> str:
    return f"{_MORE_PREFIX}{count} more"


def is_cut(lines: Sequence[str]) -> bool:
    """Whether ``lines`` — :func:`change_lines`' result — were cut short.

    The place a remark stood on can be among the blocks not shown: a list
    that is cut proves nothing about a place missing from it (Z-5, M-53).

    >>> is_cut(("removed: w.md :: Task 3", "… and 4 more"))
    True
    >>> is_cut(("removed: w.md :: Task 3",)), is_cut(())
    (False, False)
    """
    return bool(lines) and lines[-1].startswith(_MORE_PREFIX)


def _slot_chars(lines: Sequence[str]) -> int:
    """The characters ``lines`` take in their slot, as the prompt renders them."""
    return len(prompt_json(list(lines), sort_keys=True))


# ── Cutting a file ──


def _cut(file: BlockFile) -> tuple[Block, ...]:
    """The blocks of one file, in its order (see the module for the rules)."""
    suffix = _suffix(file.name)
    if file.has_lines and suffix in _TEXT_SUFFIXES:
        return _keyed(file, _sections(file.text))
    if file.has_lines and suffix in _PYTHON_SUFFIXES:
        return _keyed(file, _definitions(file.text))
    return (
        Block(
            key=BlockKey(file.name, BlockKind.FILE),
            lines=None if not file.has_lines else ((1, _line_count(file.text)),),
            squeezed=squeezed(file.text),
        ),
    )


# One block before its key's ordinal is known: kind, path, runs of lines.
_Piece = tuple[BlockKind, tuple[str, ...], tuple[tuple[int, int], ...]]


def _keyed(file: BlockFile, pieces: Sequence[_Piece]) -> tuple[Block, ...]:
    """Each piece as a block of ``file``: its ordinal counted, its text squeezed.

    A text before the first heading, or a rest of the module, of nothing but
    whitespace is left out: a blank line added there is no change. A whole
    file is never left out, however empty.
    """
    lines = file.text.split("\n")
    seen: Counter[tuple[BlockKind, tuple[str, ...]]] = Counter()
    blocks: list[Block] = []
    for kind, path, runs in pieces:
        text = squeezed("\n".join(_runs_text(lines, runs)))
        if not text and kind in {BlockKind.BEFORE_HEADINGS, BlockKind.MODULE_REST}:
            continue
        seen[(kind, path)] += 1
        key = BlockKey(file.name, kind, path, seen[(kind, path)])
        blocks.append(Block(key=key, lines=runs, squeezed=text))
    return tuple(blocks)


def _runs_text(lines: Sequence[str], runs: Iterable[tuple[int, int]]) -> Iterator[str]:
    for first, last in runs:
        yield from lines[first - 1 : last]


def _sections(text: str) -> list[_Piece]:
    """The sections of a Markdown or text file, and the text before them."""
    lines = text.split("\n")
    starts: list[tuple[int, tuple[str, ...]]] = []
    stack: list[tuple[int, str]] = []
    fence: str | None = None
    for number, raw in enumerate(lines, start=1):
        line = raw.removesuffix("\r")
        if number == 1:
            line = line.removeprefix(BOM)
        fenced = _FENCE.match(line)
        if fence is not None:
            if fenced and _closes(fence, fenced):
                fence = None
            continue
        if fenced and not (fenced.group(1)[0] == "`" and "`" in fenced.group(2)):
            fence = fenced.group(1)
            continue
        heading = _HEADING.match(line)
        if heading is None:
            continue
        level = len(heading.group(1))
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, _title(heading.group(2) or "")))
        starts.append((number, tuple(title for _, title in stack)))
    if not starts:
        return [(BlockKind.FILE, (), ((1, len(lines)),))]
    pieces: list[_Piece] = []
    if starts[0][0] > 1:
        pieces.append((BlockKind.BEFORE_HEADINGS, (), ((1, starts[0][0] - 1),)))
    ends = [number - 1 for number, _ in starts[1:]] + [len(lines)]
    for (first, path), last in zip(starts, ends, strict=True):
        pieces.append((BlockKind.SECTION, path, ((first, last),)))
    return pieces


def _closes(fence: str, fenced: re.Match[str]) -> bool:
    """Whether a fence line closes the block ``fence`` opened."""
    marks = fenced.group(1)
    return (
        marks[0] == fence[0]
        and len(marks) >= len(fence)
        and not fenced.group(2).strip()
    )


def _title(text: str) -> str:
    """A heading's title as its key holds it: NFC, one space between words."""
    title = _CLOSING.sub("", text.strip())
    return " ".join(unicodedata.normalize("NFC", title).split())


def _definitions(text: str) -> list[_Piece]:
    """The top-level definitions of a Python module, and the rest of it.

    A module that does not parse — or whose lines Python would count other
    than by line feeds (a lone carriage return) — is one block.
    """
    lines = text.split("\n")
    source = text.removeprefix(BOM).replace("\r\n", "\n")
    whole: list[_Piece] = [(BlockKind.FILE, (), ((1, len(lines)),))]
    if "\r" in source:
        return whole
    try:
        with warnings.catch_warnings():
            # A student's invalid escape is their code's business, not a
            # warning of the review's: the same module parses the same way
            # whatever the interpreter's warning filters are.
            warnings.simplefilter("ignore")
            tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return whole
    spans: list[tuple[int, int, str]] = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            last = node.end_lineno if node.end_lineno is not None else node.lineno
            spans.append((first, last, node.name))
    if not spans:
        return whole
    pieces: list[_Piece] = [
        (BlockKind.DEFINITION, (name,), ((first, last),)) for first, last, name in spans
    ]
    rest = _outside(len(lines), [(first, last) for first, last, _ in spans])
    if rest:
        pieces.append((BlockKind.MODULE_REST, (), rest))
    return pieces


def _outside(
    count: int, taken: Sequence[tuple[int, int]]
) -> tuple[tuple[int, int], ...]:
    """The runs of lines 1 to ``count`` outside the ``taken`` runs (in order)."""
    runs: list[tuple[int, int]] = []
    line = 1
    for first, last in sorted(taken):
        if first > line:
            runs.append((line, first - 1))
        line = max(line, last + 1)
    if line <= count:
        runs.append((line, count))
    return tuple(runs)


def _suffix(name: str) -> str:
    """The lower-cased extension of a file's name, without the dot."""
    base = name.rsplit("/", 1)[-1]
    head, dot, tail = base.rpartition(".")
    return tail.lower() if dot and head else ""


def _line_count(text: str) -> int:
    """Physical lines, counted as the quote search counts them: by line feeds."""
    return text.count("\n") + 1


@dataclass(frozen=True, slots=True)
class _File:
    """A file for the examples above."""

    name: str
    text: str
    has_lines: bool = True
