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

Rungs 2 and 3 sharpened on 2026-12-03, after the paid measurement of v4
against v5: on rung 2 a remark gave the student's own commands over the
work's own files, and on rung 3 an example without the name of its
technique. Now rung 2 is the place and the name alone — never a ready call,
line or fragment with the work's own names, paths or values; rung 3 is all of
rung 2 together with the example, which holds none of them; and a remark may
quote what the criterion's own text names word for word.

The locks:

* taking the section out and putting the old paragraph back gives v4 (and,
  with the block of ``rule`` out too, v4_with_replies) byte for byte — no
  other byte moved; the section is the same bytes in both files;
* the merge of v5_with_replies: the block of ``rule`` out gives this task's
  file, the ladder out gives DD-SP-DS's as it was before the merge — each by
  its sha256;
* the old rule "Show the way…" stands in "Examples" word for word;
* the prompts name the field the code fills in — ``hint_rung``;
* rung 2 forbids the ready call with the work's names, rung 3 asks for the
  name of the technique together with its example;
* v5's request for a criterion on rung 3 with ``example_limit`` 0 carries
  the rung, the limit and the permission of the example — together.

The stages read v6 since task 13b, step 2 (``test_explanation_prompt_v6.py``):
v6 is v5 with two marked blocks, so every lock here holds for it too.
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

# The words of rungs 2 and 3 after the measurement of 2026-12-03, with their
# line breaks collapsed (``_bullet``).
_NAME_ALONE = (
    "the name of the technique, the command or the function it needs: the name "
    "alone, such as `git mv` or `sorted`."
)
_NO_READY_CALL = (
    "Never a ready call, line or fragment with the file names, the paths or the "
    "values of the student's own work"
)
_ALL_OF_RUNG_2 = (
    "everything of rung 2 (the exact place in the work and the name of the "
    "technique, the command or the function), together with one short example "
    "on another case of this very criterion"
)
_NOTHING_OF_THE_WORK = (
    "The example holds none of the file names, the paths or the values of the "
    "student's work."
)
_THE_CRITERIONS_WORDS = (
    "One exception: when the text of a criterion itself names, word for word, "
    "what must be in the work — the lines of a file, say — a remark may quote "
    "those words of the criterion. They are the text of the task, not the "
    "solution."
)


def _read(name: str) -> str:
    return (_DIR / name).read_text(encoding="utf-8")


def _ladder(name: str) -> str:
    return _read(name).split(_LADDER_HEAD, 1)[1].split(_EXAMPLES_HEAD, 1)[0]


def _bullet(name: str, head: str) -> str:
    """The ladder's bullet that starts with ``head``, on one line."""
    (bullet,) = (b for b in _ladder(name).split("\n- ") if b.startswith(head))
    return " ".join(bullet.split())


def without_the_ladder(text: str) -> str:
    """``text`` with task 12b's section out and v4's paragraph on 0 back."""
    head, rest = text.split(_LADDER_HEAD, 1)
    tail = _EXAMPLES_HEAD + rest.split(_EXAMPLES_HEAD, 1)[1]
    return (head + tail).replace(_V5_ZERO, _V4_ZERO)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# sha256 of the two v5_with_replies.md merged into one on 2026-12-03: this
# task's — v4_with_replies with the ladder, its rungs 2 and 3 sharpened the
# same day (948f6297… at e33eb80, before) — and DD-SP-DS's (#757 at 1c3ba59).
_LADDERS_FILE = "b013e44aa97f2a22d450c6eda2ceb1d6bcb5d30a555ab93f9b6735f7abd101fa"
_RULES_FILE = "694bae134117ea7bc5dacefc3760d39e1dc273f484ae8667b497d533aa6d0d51"


class TestNothingElseMoved:
    def test_v5_is_v4_but_for_the_ladder(self) -> None:
        assert without_the_ladder(_read("v5.md")) == _read("v4.md")

    def test_v5_with_replies_is_v4_with_replies_but_for_the_ladder_and_the_rule(
        self,
    ) -> None:
        merged = _read("v5_with_replies.md")
        assert without_the_ladder(_without_block(merged)) == _read("v4_with_replies.md")

    def test_without_the_rule_it_is_the_ladders_file(self) -> None:
        assert _sha256(_without_block(_read("v5_with_replies.md"))) == _LADDERS_FILE

    def test_without_the_ladder_it_is_the_rules_file_before_the_merge(self) -> None:
        assert _sha256(without_the_ladder(_read("v5_with_replies.md"))) == _RULES_FILE

    def test_the_ladder_is_the_same_in_both_files(self) -> None:
        assert _ladder("v5.md") == _ladder("v5_with_replies.md")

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


class TestTheNameNotTheCall:
    """What the measurement of 2026-12-03 found: a ready call over the work's
    own files on rung 2, an example without its technique on rung 3."""

    @pytest.mark.parametrize("name", ["v5.md", "v5_with_replies.md"])
    def test_rung_two_is_the_name_alone_never_a_ready_call(self, name: str) -> None:
        rung = _bullet(name, "Rung 2 —")
        assert _NAME_ALONE in rung
        assert _NO_READY_CALL in rung

    @pytest.mark.parametrize("name", ["v5.md", "v5_with_replies.md"])
    def test_rung_three_names_the_technique_together_with_its_example(
        self, name: str
    ) -> None:
        rung = _bullet(name, "Rung 3 —")
        assert rung.startswith(f"Rung 3 — {_ALL_OF_RUNG_2}")
        assert _NOTHING_OF_THE_WORK in rung

    @pytest.mark.parametrize("name", ["v5.md", "v5_with_replies.md"])
    def test_a_remark_may_quote_what_the_criterion_names(self, name: str) -> None:
        assert _bullet(name, "One exception:") == _THE_CRITERIONS_WORDS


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
        """v5's model reads the rung and the limit 0 in the user message, and
        the permission that lets rung 3's one example past that limit in the
        system message."""
        system, user = _rendered("review_explanation/v5.md", _context({"c4": 3}))

        assert '"example_limit": 0' in user
        assert '"hint_rung": 3, "id": "c4"' in user
        assert user.count('"hint_rung"') == 1
        assert _PERMISSION in system
        assert _V5_ZERO in system

    def test_a_rung_goes_on_a_criterion_not_met_alone(self) -> None:
        """c1 is met and c2.p2 is a point: the code gives them no rung, and a
        rung given to them by mistake is not shown either."""
        _, user = _rendered(
            "review_explanation/v5.md", _context({"c1": 3, "c2": 2, "c2.p2": 3})
        )
        assert user.count('"hint_rung"') == 1
        assert '"hint_rung": 2, "id": "c2"' in user

    def test_the_stage_read_v5_until_v6(self) -> None:
        """The stages read v5 and v5_with_replies from task 12b (2026-12-03)
        until task 13b, step 2 (2026-12-07), which moved them to v6 and
        v6_with_replies (``test_explanation_prompt_v6.py``); v5 stays beside
        them as history."""
        # M-66, 2026-12-28: test_author_guide_prompts.py
        assert _the_stages_prompt() == "review_explanation/v7.md"
        assert (
            _the_stages_prompt("review_explanation_with_replies")
            == "review_explanation/v8_with_replies.md"
        )
        assert (_DIR / "v5.md").is_file()
        assert (_DIR / "v5_with_replies.md").is_file()
