"""The scope mark never reaches a review's model (task 13b, step 1).

Form 3 puts ``scope`` on every item that gets a verdict, but no review reads
it yet: the rule that will is the next step. Until then a list with the marks
and the same list without them must give every model stage of every review
path the same request, byte for byte — the evaluation and the explanation
each render their criteria field by field
(``agents/criteria_evaluator._criterion_for_prompt``,
``agents/review_explainer._criterion_for_prompt``), and this is the lock on
that. Both the variables the code hands the router and the request each
stage's own prompt renders from them are compared, so the lock holds for the
prompt a stage names today and for any later one.

Because the request does not move, neither does anything the evaluator
version is made of (``homework/evaluator_version.py``): the stages, their
prompts and ``VERDICT_RULES_VERSION`` — the test at the end pins the version
of every type on the new path to its value on ``main`` before the mark.

Step 2 (2026-12-07) reads the mark in the code alone — the resubmission
safeguard (``criteria_verdicts._kept_by_safeguard``) — and still never in a
request: the locks above stand as they are. It moves the evaluator version on
purpose, by its rules (12 -> 13) and the explanation prompts v6; the test at
the end pins the new values.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest

from course_supporter.agents import criteria_evaluator, review_explainer
from course_supporter.criteria_kinds import CriteriaLayer, VerdictValue
from course_supporter.homework import criteria_verdicts
from course_supporter.homework.criteria_form import Criterion, ItemScope
from course_supporter.homework.earlier_review import AttemptMemory, PreviousVerdict
from course_supporter.homework.evaluator_version import evaluator_version
from course_supporter.homework.path_config import ModelStage, load_path_config
from course_supporter.homework.student_replies import EvaluationReply, RepliesView
from course_supporter.homework.verdict_explanation import (
    example_limits,
    explanation_facts,
)
from course_supporter.llm.prompt_loader_md import load_prompt
from course_supporter.models.source import AssignmentType
from course_supporter.remark_kinds import CommentKind

_REPO_ROOT = Path(__file__).resolve().parents[3]
_PATHS = load_path_config(_REPO_ROOT / "config" / "submission_paths.yaml")

_WORK = (
    "--- solution.py ---\n"
    "def fibonacci(n):\n"
    "    if n < 2:\n"
    "        return n\n"
    "    return fibonacci(n - 1) + fibonacci(n - 2)\n"
)


def _criterion(
    cid: str, weight: str, scope: ItemScope | None, points: tuple[ItemScope, ...] = ()
) -> Criterion:
    return Criterion.model_validate(
        {
            "id": cid,
            "text": f"Критерій {cid}",
            "evidence": f"Що показує {cid}",
            "weight": weight,
            "check_method": "mandatory_points" if points else "model_verdict",
            "soft_descent": False,
            "concepts": [],
            "mandatory_points": [
                {"id": f"{cid}.p{n}", "text": f"Пункт {n} критерію {cid}", "scope": s}
                for n, s in enumerate(points, start=1)
            ],
            "scope": None if points else scope,
        }
    )


_MARKED = (
    _criterion("c1", "must", ItemScope.WORK),
    _criterion("c2", "should", None, points=(ItemScope.PLACE, ItemScope.WORK)),
    _criterion("c3", "may", ItemScope.PLACE),
    _criterion("c4", "should", ItemScope.WORK),
)
_UNMARKED = tuple(
    criterion.model_copy(
        update={
            "scope": None,
            "mandatory_points": tuple(
                point.model_copy(update={"scope": None})
                for point in criterion.mandatory_points
            ),
        }
    )
    for criterion in _MARKED
)
_ITEMS = ["c1", "c2.p1", "c2.p2", "c3", "c4"]

_MEMORY = AttemptMemory(
    earlier_submission_id=uuid.UUID(int=13),
    verdicts=(PreviousVerdict("c1", VerdictValue.MET, "def fib(n):", None, False),),
    diff="--- previous\n+++ current\n@@ -1 +1 @@\n-def fib(n):\n+def fibonacci(n):\n",
    criteria_changed=False,
    task_changed=False,
    rewritten=False,
    earlier_work_unavailable=False,
)


class _Row:
    """A stored verdict row, as the explanation's facts read it."""

    def __init__(self, item_id: str, kind: str, weight: str | None, verdict: str):
        self.item_id = item_id
        self.item_kind = kind
        self.weight = weight
        self.verdict = verdict
        met = verdict == "met"
        self.quote = "def fibonacci(n):" if met else None
        self.quote_file = "solution.py" if met else None
        self.quote_line_start = 1 if met else None
        self.quote_line_end = 1 if met else None
        self.missing = None if met else "Немає цього."
        self.quote_not_found = False
        self.safeguard_fired = False
        self.quote_from_base = False


_ROWS = (
    _Row("c1", "criterion", "must", "met"),
    _Row("c2", "criterion", "should", "not_met"),
    _Row("c2.p1", "point", None, "met"),
    _Row("c2.p2", "point", None, "not_met"),
    _Row("c3", "criterion", "may", "met"),
    _Row("c4", "criterion", "should", "not_met"),
)


def _stage_prompt(name: str) -> str:
    stage = _PATHS.stages[name]
    assert isinstance(stage, ModelStage)
    return stage.prompt_ref


def _render(prompt_ref: str, context: dict[str, Any]) -> str:
    rendered = load_prompt(prompt_ref, base_path=_REPO_ROOT).render(**context)
    return f"{rendered.system}\x00{rendered.user}"


def _evaluation_context(
    criteria: tuple[Criterion, ...], *, replies: bool, memory: bool, repeat: bool
) -> dict[str, Any]:
    shown = criteria_evaluator.EvaluationInput(
        task_title="Числа Фібоначчі",
        task_description="Рекурсія",
        task_text="Напишіть функцію fibonacci(n).",
        criteria=criteria,
        submission_text=_WORK,
        language="Ukrainian",
        replies=(
            (EvaluationReply("c4", CommentKind.OBJECTION, "Документація є."),)
            if replies
            else None
        ),
        memory=_MEMORY if memory else None,
    )
    notes = (
        [{"id": "c1", "problem": "not in the work", "your_answer": {"verdict": "met"}}]
        if repeat
        else []
    )
    return criteria_evaluator.render_context(
        shown, expected=["c1"] if repeat else _ITEMS, repeat=notes
    )


def _explanation_context(
    criteria: tuple[Criterion, ...], *, replies: bool, text_type: bool
) -> dict[str, Any]:
    facts = explanation_facts(criteria, _ROWS, layer=CriteriaLayer.MODEL)
    shown = review_explainer.ExplanationInput(
        task_title="Числа Фібоначчі",
        task_description="Рекурсія",
        task_text="Напишіть функцію fibonacci(n).",
        facts=facts,
        submission_text=_WORK,
        language="Ukrainian",
        course_links={},
        replies=RepliesView(threads=(), to_answer=()) if replies else None,
        example_limits=example_limits(len(criteria)) if text_type else None,
        hint_rungs=dict.fromkeys(facts.unmet, 2) if text_type else {},
        work_changes=("changed: solution.py :: fibonacci",) if text_type else None,
    )
    return review_explainer.render_context(shown)


_EVALUATIONS = [
    pytest.param("criteria_evaluation", {}, id="text/first"),
    pytest.param("criteria_evaluation", {"memory": True}, id="text/repeat-memory"),
    pytest.param("criteria_evaluation", {"repeat": True}, id="text/second-request"),
    pytest.param("criteria_evaluation_with_replies", {"replies": True}, id="replies"),
    pytest.param("project_criteria_evaluation", {}, id="project"),
]
_EXPLANATIONS = [
    pytest.param("review_explanation", {"text_type": True}, id="text"),
    pytest.param(
        "review_explanation_with_replies",
        {"text_type": True, "replies": True},
        id="replies",
    ),
    pytest.param("project_review_explanation", {}, id="project"),
]


@pytest.mark.parametrize(("stage", "flags"), _EVALUATIONS)
def test_the_evaluation_request_is_the_same_with_the_marks(
    stage: str, flags: dict[str, bool]
) -> None:
    options = {"replies": False, "memory": False, "repeat": False} | flags
    marked = _evaluation_context(_MARKED, **options)
    unmarked = _evaluation_context(_UNMARKED, **options)

    assert marked == unmarked
    assert "scope" not in repr(marked)
    prompt = _stage_prompt(stage)
    assert _render(prompt, marked) == _render(prompt, unmarked)


@pytest.mark.parametrize(("stage", "flags"), _EXPLANATIONS)
def test_the_explanation_request_is_the_same_with_the_marks(
    stage: str, flags: dict[str, bool]
) -> None:
    options = {"replies": False, "text_type": False} | flags
    marked = _explanation_context(_MARKED, **options)
    unmarked = _explanation_context(_UNMARKED, **options)

    assert marked == unmarked
    assert "scope" not in repr(marked)
    prompt = _stage_prompt(stage)
    assert _render(prompt, marked) == _render(prompt, unmarked)


def test_the_premise_the_marks_are_there() -> None:
    """The comparison above is between two lists that differ by the marks."""
    assert _MARKED != _UNMARKED
    assert [c.scope for c in _MARKED] == ["work", None, "place", "work"]
    assert [p.scope for p in _MARKED[1].mandatory_points] == ["place", "work"]
    assert {c.scope for c in _UNMARKED} == {None}


# The evaluator version of each type on the new path, taken on main before the
# mark (7ca79d8), and VERDICT_RULES_VERSION with it: the mark moves neither.
# Moved on purpose by step 2 (task 13b, 2026-12-07): the safeguard by the
# blocks of the work (rules 12 -> 13) and the explanation prompts v6 — before:
# ev1:c569339282d42941 for both text types, ev1:523bf33c6ff37d36 for the project.
# Moved on purpose by step 3 (2026-12-09): the author's mark read as set, only a
# model's through the net (rules 13 -> 14) — before: ev1:94c535e75d56ec32 for
# both text types, ev1:7ba49cf6a1fc3d42 for the project.
# Moved on purpose by Z-5 (the decision of 2026-12-19): the reply stage's prompt
# v7_with_replies — before: ev1:a0de748a01ae8ed7 for both text types; the
# project's version and the rules (14) stay.
# Moved again by the acceptance of #784 (M-53): the line of a cut list of
# changes in v7_with_replies — before: ev1:21ff3034ba6b3e4c (never rolled out).
# Moved on purpose by xm6 (2026-12-25): the wider net of the whole work and the
# author's place left on a sign (rules 14 -> 15) — before: ev1:6ec81b4d766d9b36
# for both text types, ev1:b543b4bd3cfb5c3b for the project.
# Moved on purpose by M-61 (2026-12-28): the kind of a student's reply is the
# model's, the answer on the work opens with how it was understood (rules
# 15 -> 16) — before: ev1:5a48cf54eb7127a7 for both text types,
# ev1:0cd2c718260af00c for the project.
# Moved on purpose by M-66 (2026-12-28): the prompts of the three explanation
# stages, which show the author's guide (the rules stay 16) — before:
# ev1:c0f0abf1f6a48a2d for both text types, ev1:76573d932ca066aa for the project.
# Moved on purpose by M-71 (2026-12-31): two lists of the same criteria are one
# list for the memory of the attempts (rules 16 -> 17) — before:
# ev1:d2bd41373ae2598d for both text types, ev1:e6d4317b9f5a1e75 for the project.
_EVALUATOR_VERSIONS_ON_MAIN = {
    AssignmentType.SHORT_TASK: "ev1:e25292e5a96fcbd6",
    AssignmentType.TASK: "ev1:e25292e5a96fcbd6",
    AssignmentType.PROJECT: "ev1:64587547199547b3",
}
_VERDICT_RULES_VERSION_ON_MAIN = 17


@pytest.mark.parametrize("task_type", sorted(_EVALUATOR_VERSIONS_ON_MAIN))
def test_the_evaluator_version_is_the_one_on_main(task_type: AssignmentType) -> None:
    assert criteria_verdicts.VERDICT_RULES_VERSION == _VERDICT_RULES_VERSION_ON_MAIN
    assert (
        evaluator_version(task_type, _PATHS, prompt_base_path=_REPO_ROOT)
        == _EVALUATOR_VERSIONS_ON_MAIN[task_type]
    )
