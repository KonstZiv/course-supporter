"""The blocks of a work (task 13b, step 2): pure, no session and no model.

What a verdict of one place depends on, and what changed between two works:
Markdown and plain text by their headings, nesting included; Python by its
top-level functions and classes, the rest of the module one block; any other
file and a file without lines whole; a project file by file. "Unchanged" is
the comparison of a quote with the work — whitespace, line breaks, NFC/NFD,
the byte-order mark and CRLF aside.
"""

from __future__ import annotations

import doctest
import unicodedata
from dataclasses import dataclass

import pytest

from course_supporter.homework import work_blocks
from course_supporter.homework.work_blocks import (
    BlockChanges,
    BlockKey,
    BlockKind,
    WorkBlocks,
    change_lines,
    compare,
    is_cut,
    paired,
)
from course_supporter.llm.prompt_json import prompt_json

S = BlockKind.SECTION
D = BlockKind.DEFINITION


@dataclass(frozen=True)
class _File:
    name: str
    text: str
    has_lines: bool = True


def _cut(name: str, text: str, *, has_lines: bool = True) -> WorkBlocks:
    return WorkBlocks([_File(name, text, has_lines)])


def _keys(work: WorkBlocks) -> list[BlockKey]:
    return [block.key for block in work.blocks]


def _lines(work: WorkBlocks) -> list[object]:
    return [block.lines for block in work.blocks]


_HOMEWORK = (
    "Студент: Петро\n"  # 1
    "\n"  # 2
    "## Задача 1\n"  # 3
    "Умова один\n"  # 4
    "### Тести\n"  # 5
    "assert one() == 1\n"  # 6
    "## Задача 2\n"  # 7
    "### Тести\n"  # 8
    "assert two() == 2\n"  # 9
)


class TestMarkdown:
    def test_sections_by_their_heading_paths_and_the_text_before(self) -> None:
        work = _cut("hw.md", _HOMEWORK)

        assert _keys(work) == [
            BlockKey("hw.md", BlockKind.BEFORE_HEADINGS),
            BlockKey("hw.md", S, ("Задача 1",)),
            BlockKey("hw.md", S, ("Задача 1", "Тести")),
            BlockKey("hw.md", S, ("Задача 2",)),
            BlockKey("hw.md", S, ("Задача 2", "Тести")),
        ]
        # The line after the last line break is the file's last line (10).
        assert _lines(work) == [((1, 2),), ((3, 4),), ((5, 6),), ((7, 7),), ((8, 10),)]

    def test_a_deeper_heading_after_a_shallower_one_leaves_its_parent(self) -> None:
        text = "# A\n## B\n### C\n## D\n# E\n### F\n"
        paths = [block.key.path for block in _cut("t.md", text).blocks]
        assert paths == [
            ("A",),
            ("A", "B"),
            ("A", "B", "C"),
            ("A", "D"),
            ("E",),
            ("E", "F"),
        ]

    def test_a_file_without_headings_is_one_block(self) -> None:
        work = _cut("notes.txt", "один\nдва\n")
        assert _keys(work) == [BlockKey("notes.txt", BlockKind.FILE)]
        assert _lines(work) == [((1, 3),)]

    def test_a_heading_inside_a_fenced_block_is_no_heading(self) -> None:
        text = "## Код\n```python\n# not a heading\nx = 1\n```\n## Далі\n"
        assert [b.key.path for b in _cut("a.md", text).blocks] == [("Код",), ("Далі",)]

    def test_a_tilde_fence_closes_only_on_a_tilde_fence(self) -> None:
        text = "## A\n~~~\n```\n# still code\n~~~\n# B\n"
        assert [b.key.path for b in _cut("a.md", text).blocks] == [("A",), ("B",)]

    def test_repeated_keys_get_ordinals(self) -> None:
        text = "## Тести\nx\n## Тести\ny\n"
        keys = _keys(_cut("a.md", text))
        assert keys == [
            BlockKey("a.md", S, ("Тести",)),
            BlockKey("a.md", S, ("Тести",), 2),
        ]
        assert keys[1].label == "a.md :: Тести #2"

    def test_a_title_is_read_as_its_words(self) -> None:
        decomposed = unicodedata.normalize("NFD", "Задача й")
        text = f"##   {decomposed}   ##\n"
        [block] = _cut("a.md", text).blocks
        assert block.key.path == ("Задача й",)

    def test_seven_hashes_or_four_spaces_are_no_heading(self) -> None:
        text = "####### seven\n    # indented\n"
        assert _keys(_cut("a.md", text)) == [BlockKey("a.md", BlockKind.FILE)]

    def test_an_empty_text_before_the_first_heading_is_no_block(self) -> None:
        assert _keys(_cut("a.md", "\n\n# A\nx\n")) == [BlockKey("a.md", S, ("A",))]


_MODULE = (
    "import math\n"  # 1
    "\n"  # 2
    "@cache\n"  # 3
    "def solve(n):\n"  # 4
    "    def inner():\n"  # 5
    "        return n\n"  # 6
    "    return inner()\n"  # 7
    "\n"  # 8
    "class Box:\n"  # 9
    "    size = 1\n"  # 10
    "\n"  # 11
    "LIMIT = 10\n"  # 12
)


class TestPython:
    def test_top_level_definitions_and_the_rest_of_the_module(self) -> None:
        work = _cut("main.py", _MODULE)

        assert _keys(work) == [
            BlockKey("main.py", D, ("solve",)),
            BlockKey("main.py", D, ("Box",)),
            BlockKey("main.py", BlockKind.MODULE_REST),
        ]
        # The decorator belongs to its function; the rest is the lines outside.
        assert _lines(work) == [((3, 7),), ((9, 10),), ((1, 2), (8, 8), (11, 13))]

    def test_a_nested_function_is_its_parents(self) -> None:
        assert all(b.key.path != ("inner",) for b in _cut("m.py", _MODULE).blocks)

    def test_a_module_that_does_not_parse_is_one_block(self) -> None:
        work = _cut("broken.py", "def solve(n)\n    return n\n")
        assert _keys(work) == [BlockKey("broken.py", BlockKind.FILE)]

    def test_a_module_of_definitions_alone_has_no_rest(self) -> None:
        work = _cut("m.py", "def a():\n    pass\n")
        assert _keys(work) == [BlockKey("m.py", D, ("a",))]

    def test_a_redefined_name_gets_an_ordinal(self) -> None:
        work = _cut("m.py", "def a():\n    pass\ndef a():\n    return 1\n")
        assert _keys(work) == [
            BlockKey("m.py", D, ("a",)),
            BlockKey("m.py", D, ("a",), 2),
        ]

    def test_a_bom_and_crlf_still_parse(self) -> None:
        text = work_blocks.BOM + "def a():\r\n    pass\r\n"
        assert _keys(_cut("m.py", text)) == [BlockKey("m.py", D, ("a",))]


class TestWholeFiles:
    @pytest.mark.parametrize(
        "name", ["app.js", "nb.ipynb", "Makefile", "data.json", "style.css"]
    )
    def test_any_other_file_is_one_block(self, name: str) -> None:
        work = _cut(name, "# looks like a heading\nfunction f() {}\n")
        assert _keys(work) == [BlockKey(name, BlockKind.FILE)]

    def test_a_file_without_lines_is_one_block_without_lines(self) -> None:
        work = _cut("essay.md", "# A\nx\n# B\ny\n", has_lines=False)
        assert _keys(work) == [BlockKey("essay.md", BlockKind.FILE)]
        assert _lines(work) == [None]
        assert len(work.holding("essay.md", (1, 1))) == 1

    def test_a_project_is_cut_file_by_file(self) -> None:
        work = WorkBlocks(
            [_File("a.py", "def f():\n    pass\n"), _File("b.md", "# B\nx\n")]
        )
        assert _keys(work) == [
            BlockKey("a.py", D, ("f",)),
            BlockKey("b.md", S, ("B",)),
        ]


class TestUnchanged:
    """The comparison of a quote with the work: what is no change, what is."""

    def _same(self, before: str, after: str, name: str = "m.py") -> bool:
        [one] = _cut(name, before).blocks
        [two] = _cut(name, after).blocks
        return one.key == two.key and one.squeezed == two.squeezed

    @pytest.mark.parametrize(
        "after",
        [
            "def a():\r\n    return 1\r\n",  # CRLF
            work_blocks.BOM + "def a():\n    return 1\n",  # BOM
            "def a():\n        return    1\n",  # indentation, spaces
            "def a():\n    return 1\n\n\n",  # blank lines
            "def a(\n):\n    return 1\n",  # a line re-wrapped
        ],
    )
    def test_reformatting_is_no_change(self, after: str) -> None:
        assert self._same("def a():\n    return 1\n", after)

    def test_nfd_and_nfc_are_the_same(self) -> None:
        text = "# Розв'язок й\nвідповідь й\n"
        assert self._same(text, unicodedata.normalize("NFD", text), "a.md")

    def test_a_line_put_into_a_comment_is_a_change(self) -> None:
        assert not self._same("def a():\n    return 1\n", "def a():\n    # return 1\n")


class TestHolding:
    def test_the_block_of_a_quotes_lines(self) -> None:
        work = _cut("hw.md", _HOMEWORK)
        [held] = work.holding("hw.md", (6, 6))
        assert held.key == BlockKey("hw.md", S, ("Задача 1", "Тести"))

    def test_lines_across_two_blocks_give_both(self) -> None:
        held = _cut("hw.md", _HOMEWORK).holding("hw.md", (6, 7))
        assert [b.key.path for b in held] == [("Задача 1", "Тести"), ("Задача 2",)]

    def test_no_lines_give_every_block_of_the_file(self) -> None:
        assert len(_cut("hw.md", _HOMEWORK).holding("hw.md", None)) == 5

    def test_another_file_or_lines_outside_give_nothing(self) -> None:
        work = _cut("hw.md", _HOMEWORK)
        assert work.holding("other.md", (1, 1)) == ()
        assert work.holding("hw.md", (40, 41)) == ()


class TestCompare:
    def test_removed_added_and_changed_keys(self) -> None:
        before = _cut("w.md", "## Задача 1\na\n## Задача 2\nb\n## Задача 3\nc\n")
        after = _cut("w.md", "## Задача 1\na\n## Задача 2\nB\n## Задача 4\nd\n")

        changes = compare(before, after)

        assert changes == BlockChanges(
            removed=(BlockKey("w.md", S, ("Задача 3",)),),
            added=(BlockKey("w.md", S, ("Задача 4",)),),
            changed=(BlockKey("w.md", S, ("Задача 2",)),),
        )
        assert change_lines(changes) == (
            "removed: w.md :: Задача 3",
            "changed: w.md :: Задача 2",
            "added: w.md :: Задача 4",
        )

    def test_the_same_work_reformatted_has_no_change(self) -> None:
        before = _cut("w.md", "## A\nx y\n")
        after = _cut("w.md", "## A\r\nx  y\r\n\r\n")
        assert change_lines(compare(before, after)) == ()
        assert before.same_work(after)

    def test_a_file_added_or_removed_is_its_blocks(self) -> None:
        one = WorkBlocks([_File("a.md", "# A\nx\n")])
        two = WorkBlocks([_File("a.md", "# A\nx\n"), _File("b.py", "x = 1\n")])
        # A module without a definition is one block, the whole file.
        assert change_lines(compare(one, two)) == ("added: b.py",)
        assert change_lines(compare(two, one)) == ("removed: b.py",)
        assert not one.same_work(two)

    def test_at_most_twenty_lines_the_last_counting_the_rest(self) -> None:
        text = "".join(f"## T{n}\nx\n" for n in range(25))
        lines = change_lines(compare(WorkBlocks([]), _cut("w.md", text)))
        assert len(lines) == work_blocks.MAX_CHANGE_LINES == 20
        assert lines[-1] == "… and 6 more"
        assert lines[0] == "added: w.md :: T0"


class TestIsCut:
    """Z-5, M-53: the explanation is told when its list of changes is cut —
    a place missing from a cut list proves nothing."""

    @staticmethod
    def _lines(sections: int, heading: str = "T") -> tuple[str, ...]:
        text = "".join(f"## {heading}{n}\nx\n" for n in range(sections))
        return change_lines(compare(WorkBlocks([]), _cut("w.md", text)))

    def test_a_list_cut_by_the_number_of_lines_is_cut(self) -> None:
        assert is_cut(self._lines(25))

    def test_a_list_cut_by_the_characters_is_cut(self) -> None:
        lines = self._lines(12, heading="Задача " * 40)

        assert len(lines) < 13
        assert is_cut(lines)

    def test_a_whole_list_is_not_cut_up_to_the_last_line_it_holds(self) -> None:
        full = self._lines(work_blocks.MAX_CHANGE_LINES)

        assert len(full) == work_blocks.MAX_CHANGE_LINES
        assert not is_cut(full)
        assert not is_cut(self._lines(1))

    def test_an_empty_list_is_not_cut(self) -> None:
        assert not is_cut(())

    def test_a_heading_of_the_student_cannot_pass_for_the_cut(self) -> None:
        """Every line of a list begins with what happened to the block."""
        lines = self._lines(1, heading="… and 3 more")

        assert lines == ("added: w.md :: … and 3 more0",)
        assert not is_cut(lines)


class TestPaired:
    """Addendum 4: two works of one file each are the same file, whatever its
    name; works of several files are matched by path."""

    def test_one_file_each_is_keyed_under_the_later_name(self) -> None:
        before = _cut("tasks.md", _HOMEWORK)
        after = _cut("tasks (1).md", _HOMEWORK)

        keyed = paired(before, after)

        assert _keys(keyed) == _keys(after)
        assert [block.squeezed for block in keyed.blocks] == [
            block.squeezed for block in before.blocks
        ]
        assert keyed.same_work(after)
        assert [block.key for block in keyed.holding("tasks.md", (6, 6))] == [
            BlockKey("tasks (1).md", S, ("Задача 1", "Тести"))
        ], "a quote of the earlier work is still found by its own file's name"

    def test_the_same_name_is_the_same_work(self) -> None:
        before = _cut("tasks.md", _HOMEWORK)
        assert paired(before, _cut("tasks.md", "# Інше\n")) is before

    def test_several_files_are_matched_by_path(self) -> None:
        before = WorkBlocks([_File("a.md", "# A\nx\n"), _File("b.py", "x = 1\n")])
        after = WorkBlocks([_File("a2.md", "# A\nx\n"), _File("b.py", "x = 1\n")])

        assert paired(before, after) is before
        assert change_lines(compare(before, after)) == (
            "removed: a.md :: A",
            "added: a2.md :: A",
        )

    def test_one_file_against_two_is_matched_by_path(self) -> None:
        before = _cut("a.md", "# A\nx\n")
        after = WorkBlocks([_File("a2.md", "# A\nx\n"), _File("b.py", "x = 1\n")])

        assert paired(before, after) is before


class TestTheCharactersOfTheSlot:
    """Task 13b, addendum 2: the list is bounded by its characters too."""

    @staticmethod
    def _slot(lines: tuple[str, ...]) -> int:
        return len(prompt_json(list(lines), sort_keys=True))

    def test_long_headings_are_counted_with_the_rest(self) -> None:
        text = "".join(f"## {n} {'Задача ' * 40}\nx\n" for n in range(12))
        lines = change_lines(compare(WorkBlocks([]), _cut("w.md", text)))

        assert self._slot(lines) <= work_blocks.MAX_CHANGE_CHARS == 2_000
        *whole, more = lines
        assert len(whole) < 12
        assert more == f"… and {12 - len(whole)} more"
        assert all(line.startswith("added: w.md :: ") for line in whole)
        assert all(line.endswith("Задача") for line in whole), "no line is cut"

    def test_the_escaped_brackets_are_counted_as_the_slot_holds_them(self) -> None:
        """``<`` is six characters in the slot (``\\u003c``)."""
        text = "".join(f"## {n} {'<' * 150}\nx\n" for n in range(4))
        lines = change_lines(compare(WorkBlocks([]), _cut("w.md", text)))

        assert sum(len(line) for line in lines) < work_blocks.MAX_CHANGE_CHARS
        assert self._slot(lines) <= work_blocks.MAX_CHANGE_CHARS
        assert lines[-1].startswith("… and ")

    def test_a_short_list_is_whole(self) -> None:
        lines = change_lines(compare(WorkBlocks([]), _cut("w.md", "## A\nx\n")))
        assert lines == ("added: w.md :: A",)


def test_documentation_examples_run() -> None:
    result = doctest.testmod(work_blocks)
    assert result.attempted > 0
    assert result.failed == 0
