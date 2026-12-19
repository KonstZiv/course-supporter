"""The prompt of the reply stage v7: the remark the student answered (Z-5).

The decision of 2026-12-19. At the acceptance of 16.12 a student objected to a
remark — "the remark was wrong" — and fixed every point in the next attempt;
the Mentor's answer spoke of the new file, never of whether the remark had been
right. Two things were wrong, and this file locks the second:

* the code gave the reply stage the earlier remark only under the items that
  stayed open (``homework/earlier_review.py``, ``previous_remarks``) — the
  reply stage now gets the remark under every item a reply stands under;
* the prompt of the stage said that ``previous_remark`` means "still not met"
  and said nothing of an objection — v7_with_replies asks to judge first
  whether the remark was right THEN, on the work it was given to, and only
  then how things stand now.

v7_with_replies is v6_with_replies with two marked regions, and nothing else:
"The remark the student answered", in the system message, after the section
"The student's replies"; and, in the user message after the slot
``<work_changes>``, the line of a cut list (M-53, 2026-12-19: the list of the
changes is cut at 20 lines, and a place missing from a cut list proves nothing
— the input says so in a line of its own, outside the slot, only when the list
is cut). The plain stage reads v6 still: it has no replies.

The locks:

* taking the two regions out gives v6_with_replies byte for byte — no other
  byte moved; v6_with_replies and v6 stay in the repository unchanged;
* the block says what the decision says: the merit of the remark then comes
  before how things stand now; the work being fixed is no proof; the honest
  "cannot tell" — for an empty list and for a cut one alike; "the remark was
  not right" only from a whole list; a met criterion still gets no remark; no
  internal term is asked of the student's text;
* the line of a cut list is rendered after the slot, outside it, when the
  input says the list is cut — and a whole list renders what it did;
* the stage with replies reads v7_with_replies, the plain stage v6.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from course_supporter.agents import review_explainer
from course_supporter.homework.path_config import load_path_config
from course_supporter.llm.prompt_loader_md import load_prompt
from tests.unit.test_prompts.test_reply_prompts import (
    _EXPLANATION,
    _explanation_input,
    _explanation_render,
)
from tests.unit.test_prompts.test_text_stage_inputs_unchanged import (
    _the_stages_prompt,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DIR = _REPO_ROOT / "prompts" / "review_explanation"

# The block with the blank line that follows it: the bytes v7 adds to v6.
_BEGIN = "{# ── Z-5: the remark the student answered — begin ── -#}\n"
_END = "{#- ── Z-5: the remark the student answered — end ── #}\n\n"

# The line of a cut list: from its begin marker through its end marker's line.
_CUT_BEGIN = "{#- ── Z-5: the list is cut — begin ── -#}\n"
_CUT_END = "{#- ── Z-5: the list is cut — end ── #}\n"
_CUT_NOTICE = "The list above is cut: it names only some of the blocks that changed"

_HEAD = "### The remark the student answered\n"
_REPLIES_END = "{#- ── 12a K4: the student's replies — end ── #}\n"
_LANGUAGE_HEAD = "### Language and tone\n"
_USER_HEAD = "## User\n"

# What the block says, whitespace aside.
_SAYS = (
    "A criterion under which the student wrote a reply may carry "
    "`previous_remark` whatever its verdict now, `met` included",
    "such a criterion still gets no remark in `remarks`",
    "was the remark right then, on the work it was given to?",
    "`<work_changes>` is not empty and is whole — no line after it says the "
    "list is cut —, the remark said something was missing or wrong, the work "
    "holds it now",
    "Say it openly and politely, name what the work holds and where, and make "
    "no excuses",
    "an empty list does not: it holds for a work that did not change and for a "
    "previous work that could not be read alike; nor does a list that is cut, "
    "where the place of the remark may be among the blocks it does not show",
    "the remark was right then, and the student has fixed the work since",
    "say plainly that you cannot tell what the work held then, and call the "
    "remark neither right nor wrong",
    "Only then, how things stand now",
    "A fixed work is no proof that the remark was wrong",
    "Never answer such a reply with what the new file does alone, and never "
    "skip the first step",
    "`previous_remark` is only your own words from the previous review, never a fact",
)


def _read(name: str) -> str:
    return (_DIR / name).read_text(encoding="utf-8")


def _block(text: str) -> str:
    return _BEGIN + text.split(_BEGIN, 1)[1].split(_END, 1)[0] + _END


def without_z5(text: str) -> str:
    """``text`` with both of Z-5's marked regions out."""
    head, rest = text.split(_BEGIN, 1)
    text = head + rest.split(_END, 1)[1]
    head, rest = text.split(_CUT_BEGIN, 1)
    return head + rest.split(_CUT_END, 1)[1]


def _flat(text: str) -> str:
    return " ".join(text.split())


_CUT_LINE = (
    f"{_CUT_NOTICE}, and its last line counts the rest. "
    "A block missing from it may be one of those."
)


def _user_with(work_changes: tuple[str, ...]) -> str:
    """The user message of the stage with replies for the list given."""
    shown = replace(_explanation_input(replies=True), work_changes=work_changes)
    rendered = load_prompt(_EXPLANATION, base_path=_REPO_ROOT).render(
        **review_explainer.render_context(shown)
    )
    assert rendered.user is not None
    return rendered.user


class TestNothingElseMoved:
    def test_v7_is_v6_but_for_the_one_block(self) -> None:
        assert without_z5(_read("v7_with_replies.md")) == _read("v6_with_replies.md")

    def test_the_block_is_there_once(self) -> None:
        text = _read("v7_with_replies.md")

        assert text.count(_BEGIN) == text.count(_END) == 1
        assert text.count(_HEAD) == 1

    def test_the_line_of_a_cut_list_is_there_once_after_the_slot(self) -> None:
        text = _read("v7_with_replies.md")

        assert text.count(_CUT_BEGIN) == text.count(_CUT_END) == 1
        assert text.count(_CUT_NOTICE) == 1
        assert text.index("</work_changes>\n") < text.index(_CUT_BEGIN)
        assert text.index(_CUT_END) < text.index("### Student submission")

    def test_the_block_is_in_the_system_message_after_the_replies(self) -> None:
        text = _read("v7_with_replies.md")

        assert text.index(_REPLIES_END) < text.index(_HEAD)
        assert text.index(_HEAD) < text.index(_LANGUAGE_HEAD)
        assert text.index(_HEAD) < text.index(_USER_HEAD)

    @pytest.mark.parametrize("name", ["v6.md", "v6_with_replies.md"])
    def test_the_earlier_prompts_have_no_such_block(self, name: str) -> None:
        text = _read(name)

        assert _BEGIN not in text
        assert _HEAD not in text
        assert _CUT_BEGIN not in text


class TestTheBlock:
    def test_it_says_what_the_decision_says(self) -> None:
        block = _flat(_block(_read("v7_with_replies.md")))

        for words in _SAYS:
            assert _flat(words) in block, words

    def test_the_merit_then_comes_before_how_things_stand_now(self) -> None:
        block = _flat(_block(_read("v7_with_replies.md")))

        assert block.index("was the remark right then") < block.index(
            "Only then, how things stand now"
        )

    def test_it_asks_for_one_plain_answer_never_a_list_of_steps(self) -> None:
        block = _flat(_block(_read("v7_with_replies.md")))

        assert "as one plain answer and never as a list of steps" in block

    def test_it_asks_no_internal_term_of_the_students_text(self) -> None:
        """The rule of "Language and tone" stands: no identifier, no field
        name in a text. The block names fields to the model, and never asks
        to write them to the student."""
        text = _read("v7_with_replies.md")

        assert "No internal terms: never write an identifier" in text
        assert "write `previous_remark`" not in _block(text)


class TestTheRenderedRequest:
    def test_the_system_message_holds_the_block(self) -> None:
        system, _ = _explanation_render()

        assert "### The remark the student answered" in system
        assert "was the remark right then" in _flat(system)

    def test_the_marker_comments_are_not_sent(self) -> None:
        system, user = _explanation_render()

        assert "Z-5" not in system + user
        assert "{#" not in system + user

    def test_a_whole_list_renders_what_it_did(self) -> None:
        user = _user_with(("changed: w.md :: One", "added: w.md :: Two"))

        assert _CUT_NOTICE not in user
        assert "</work_changes>\n\n### Student submission" in user

    def test_an_empty_list_is_not_a_cut_one(self) -> None:
        user = _user_with(())

        assert _CUT_NOTICE not in user
        assert "</work_changes>\n\n### Student submission" in user

    def test_a_cut_list_has_its_line_after_the_slot_and_outside_it(self) -> None:
        user = _user_with(("changed: w.md :: One", "… and 4 more"))

        assert f"</work_changes>\n{_CUT_LINE}\n\n### Student submission" in user
        lines = user.splitlines()
        opened, closed = lines.index("<work_changes>"), lines.index("</work_changes>")
        assert closed - opened == 2, "the slot holds the list alone"
        assert lines[closed + 1] == _CUT_LINE


class TestTheStagesReadIt:
    def test_the_stage_with_replies_reads_v7(self) -> None:
        assert (
            _the_stages_prompt("review_explanation_with_replies")
            == "review_explanation/v7_with_replies.md"
        )

    def test_the_plain_stage_reads_v6_still(self) -> None:
        assert _the_stages_prompt() == "review_explanation/v6.md"

    def test_the_earlier_prompts_stay_as_history(self) -> None:
        for name in ("v5_with_replies.md", "v6_with_replies.md", "v6.md"):
            assert (_DIR / name).is_file(), name

    def test_the_path_config_names_it(self) -> None:
        config = load_path_config(_REPO_ROOT / "config" / "submission_paths.yaml")

        refs = {
            stage.prompt_ref
            for stage in config.stages.values()
            if getattr(stage, "prompt_ref", None)
        }
        assert "prompts/review_explanation/v7_with_replies.md" in refs
        assert "prompts/review_explanation/v6_with_replies.md" not in refs
