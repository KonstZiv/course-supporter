"""The explanation prompts v5 of a text task: the rung of a hint (task 12b).

v5 is v4, and v5_with_replies is v4_with_replies, with two changes and
nothing else — v5_with_replies has also the marked block of the way ``rule``
(DD-SP-DS, ``test_explanation_prompt_v5_with_replies.py``), merged into the
same file on 2026-12-03:

* a new section "How concrete a remark is", before "Examples": the three
  rungs the code puts on a criterion not met (``hint_rung``), what each adds,
  and that the one example of rung 3 is allowed even when ``example_limit`` is
  0 or used up, and does not count toward it;
* in "Examples", the paragraph on the limit 0 names that one example as the
  exception.

The locks:

* taking the section out and putting the old paragraph back gives v4 (and,
  with the block of ``rule`` out too, v4_with_replies) byte for byte — no
  other byte moved;
* the merge of v5_with_replies: the block of ``rule`` out gives this task's
  file as it was before the merge, and the ladder out gives DD-SP-DS's — each
  by its sha256 then;
* the old rule "Show the way…" stands in "Examples" word for word;
* the prompts name the field the code fills in — ``hint_rung``;
* the stage's request for a criterion on rung 3 with ``example_limit`` 0
  carries the rung, the limit and the permission of the example — together.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from course_supporter.agents import review_explainer
from course_supporter.criteria_kinds import CriteriaLayer
from course_supporter.homework.verdict_explanation import (
    ExampleLimits,
    explanation_facts,
)
from tests.unit.test_prompts.test_explanation_prompt_v4 import _RULE
from tests.unit.test_prompts.test_explanation_prompt_v5_with_replies import (
    _without_block,
)
from tests.unit.test_prompts.test_text_stage_inputs_unchanged import (
    _CRITERIA,
    _ROWS,
    _WORK,
    _rendered,
    _the_stages_prompt,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DIR = _REPO_ROOT / "prompts" / "review_explanation"

_LADDER_HEAD = "### How concrete a remark is\n"
_EXAMPLES_HEAD = "### Examples\n"

_V4_ZERO = """When `example_limit` is 0, give no example at all. For every criterion no
example covers — every criterion, when the limit is 0 — the rule is:
"""
_V5_ZERO = """The one example of a remark on rung 3 (see "How concrete a remark is") is
outside this limit: it is given even when `example_limit` is 0 or used up,
and it does not count toward it.

When `example_limit` is 0, give no example at all but that one. For every
criterion no example covers — every criterion, when the limit is 0, but one
on rung 3 — the rule is:
"""

_PERMISSION = (
    "This example is allowed even when `example_limit` is 0 or used up, and it\n"
    "  does not count toward `example_limit`."
)
"""The sentence of rung 3 that lets its example past the limit, as v5 has it."""


def _read(name: str) -> str:
    return (_DIR / name).read_text(encoding="utf-8")


def without_the_ladder(text: str) -> str:
    """``text`` with task 12b's section out and v4's paragraph on 0 back."""
    head, rest = text.split(_LADDER_HEAD, 1)
    tail = _EXAMPLES_HEAD + rest.split(_EXAMPLES_HEAD, 1)[1]
    return (head + tail).replace(_V5_ZERO, _V4_ZERO)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# sha256 of the two v5_with_replies.md merged into one on 2026-12-03: this
# task's (#762 at e33eb80) and DD-SP-DS's (#757 at 1c3ba59).
_LADDERS_FILE = "948f6297715a4526ef198aac63f272e70e86b285620ae4a6599e9b0225dea513"
_RULES_FILE = "694bae134117ea7bc5dacefc3760d39e1dc273f484ae8667b497d533aa6d0d51"


class TestNothingElseMoved:
    def test_v5_is_v4_but_for_the_ladder(self) -> None:
        assert without_the_ladder(_read("v5.md")) == _read("v4.md")

    def test_v5_with_replies_is_v4_with_replies_but_for_the_ladder_and_the_rule(
        self,
    ) -> None:
        merged = _read("v5_with_replies.md")
        assert without_the_ladder(_without_block(merged)) == _read("v4_with_replies.md")

    def test_without_the_rule_it_is_the_ladders_file_before_the_merge(self) -> None:
        assert _sha256(_without_block(_read("v5_with_replies.md"))) == _LADDERS_FILE

    def test_without_the_ladder_it_is_the_rules_file_before_the_merge(self) -> None:
        assert _sha256(without_the_ladder(_read("v5_with_replies.md"))) == _RULES_FILE

    @pytest.mark.parametrize("name", ["v5.md", "v5_with_replies.md"])
    def test_the_old_rule_stands_word_for_word(self, name: str) -> None:
        assert _RULE in _read(name).split(_EXAMPLES_HEAD, 1)[1]

    @pytest.mark.parametrize("name", ["v5.md", "v5_with_replies.md"])
    def test_the_ladder_comes_before_the_examples(self, name: str) -> None:
        text = _read(name)
        assert text.count(_LADDER_HEAD) == 1
        assert text.index(_LADDER_HEAD) < text.index(_EXAMPLES_HEAD)


class TestTheRungsAreTheCodes:
    @pytest.mark.parametrize("name", ["v5.md", "v5_with_replies.md"])
    def test_each_prompt_names_the_field_and_its_three_rungs(self, name: str) -> None:
        ladder = _read(name).split(_LADDER_HEAD, 1)[1].split(_EXAMPLES_HEAD, 1)[0]
        assert "`hint_rung`: 1, 2 or 3" in ladder
        for rung in ("- Rung 1 —", "- Rung 2 —", "- Rung 3 —"):
            assert rung in ladder
        assert _PERMISSION in ladder
        assert "never the solution of the whole assignment, a corrected\n" in ladder
        assert "Never name the rung to the student" in ladder

    @pytest.mark.parametrize("name", ["v5.md", "v5_with_replies.md"])
    def test_the_limit_names_the_one_example_outside_it(self, name: str) -> None:
        assert _V5_ZERO in _read(name)
        assert _V4_ZERO not in _read(name)


def _context(hint_rungs: dict[str, int]) -> dict[str, object]:
    """The stage's variables for the shared input: no example allowed."""
    facts = explanation_facts(_CRITERIA, _ROWS, layer=CriteriaLayer.MODEL)
    shown = review_explainer.ExplanationInput(
        task_title="Числа Фібоначчі",
        task_description="Рекурсія",
        task_text="Напишіть функцію fibonacci(n).",
        facts=facts,
        submission_text=_WORK,
        language="Ukrainian",
        course_links={},
        example_limits=ExampleLimits(review=0, reply=0),
        hint_rungs=hint_rungs,
    )
    return review_explainer.render_context(shown)


class TestTheRequestOfTheStage:
    def test_rung_three_at_limit_zero_carries_the_permission_of_its_example(
        self,
    ) -> None:
        """The model reads the rung and the limit 0 in the user message, and
        the permission that lets rung 3's one example past that limit in the
        system message."""
        system, user = _rendered(_the_stages_prompt(), _context({"c4": 3}))

        assert '"example_limit": 0' in user
        assert '"hint_rung": 3, "id": "c4"' in user
        assert user.count('"hint_rung"') == 1
        assert _PERMISSION in system
        assert _V5_ZERO in system

    def test_a_rung_goes_on_a_criterion_not_met_alone(self) -> None:
        """c1 is met and c2.p2 is a point: the code gives them no rung, and a
        rung given to them by mistake is not shown either."""
        _, user = _rendered(
            _the_stages_prompt(), _context({"c1": 3, "c2": 2, "c2.p2": 3})
        )
        assert user.count('"hint_rung"') == 1
        assert '"hint_rung": 2, "id": "c2"' in user

    def test_the_stage_reads_v5(self) -> None:
        assert _the_stages_prompt() == "review_explanation/v5.md"
        assert (
            _the_stages_prompt("review_explanation_with_replies")
            == "review_explanation/v5_with_replies.md"
        )
