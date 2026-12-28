"""The text types' two model stages read what they read before chain K4.

Project chain K4 gives the project its own evaluation and explanation stages
and its own prompts, beside the calibrated ones of ``task`` and
``short_task``. Nothing a text type's model is sent may move with it (lock d):
the prompt files are pinned in ``test_calibrated_prompts_unchanged.py``; here
are the stage definitions the router runs them by, and the WHOLE rendered
request — system and user, every variable the code fills in — of both stages
on one task's input that carries every kind of verdict the explanation can be
shown. The digests were taken on ``main`` before K4 (b40dcf4), so a change
of any byte the model reads is a decision made on purpose, with a new digest
in this file, and never a side effect of the project's chain.

The explanation prompt v3 (2026-11-13) is such a decision: the stage reads
``prompts/review_explanation/v3.md`` since, so its definition and its
request have new digests, taken on purpose. What v3 must NOT move is the
user message — the same variables in the same slots — so the user message's
digest is pinned on its own, taken from v2's request on main (f797553), and
the stage's request must give it byte for byte. v2's whole request is kept
pinned too: v2 stays in the repository unchanged.

The explanation prompt v4 (task 13, explanation side, 2026-11-23) is the next
such decision, and it moves the user message on purpose: a text type's
request shows the limit of examples the code counted from the number of
criteria (``result.example_limit``), on every request, the first attempt
included, and — on a repeated attempt — the explanation's own remark on a
criterion still open (``previous_remark``). So the stage's definition and its
request have new digests, taken on purpose from the input the stage builds
now; on this input, a first attempt, the user message differs from v3's by
the limit alone. v3's request stays pinned as it was calibrated — rendered
from the input without the fields of task 13, as v3's stage sent it — and v3
stays in the repository unchanged.

The evaluation prompt v2 (task 13, K4, 2026-11-23) is the next such
decision: the stage reads ``prompts/criteria_evaluation/v2.md`` since, so its
definition has a new digest, taken on purpose — its ``prompt_ref`` the one
field that changed. What v2 must NOT move is a first attempt's request and
every second request: rendered by the stage's own prompt from the same
input, both are v1's digests byte for byte. A repeated attempt's first
request moves on purpose — the earlier verdicts and the difference of the
work in slots of their own — and its digest is pinned on its own, taken from
the input below with a fixed memory. v1 stays in the repository unchanged.

The explanation prompt v5 (task 12b, the ladder of hints, 2026-12-03) is the
next such decision, and it moves the user message on purpose: every criterion
that is not met carries the rung of its hint the code counted
(``hint_rung``) — 1 on a first attempt, as on this input. So the stage's
definition and its request have new digests, taken on purpose from the input
the stage builds now; on this input the user message differs from v4's by the
rungs alone. v4's request stays pinned as it was — rendered from the input
without the rungs, as v4's stage sent it — and v4 stays in the repository
unchanged.

The explanation prompt v6 (task 13b, step 2, 2026-12-07) is the next such
decision, and it moves the user message on purpose: every request of a text
type carries the list of the work's blocks changed since the previous attempt
(``<work_changes>``) — empty on a first attempt, as on this input. So the
stage's definition and its request have new digests, taken on purpose from
the input the stage builds now; on this input the user message differs from
v5's by the empty slot alone. v5's request stays pinned as it was — rendered
from the same input, which v5 does not read — and v5 stays in the repository
unchanged.

The explanation prompt v7 (M-66, the author's guide, 2026-12-28) moves the
stage's definition and nothing it sends on this input: a section without a
guide renders v6's request byte for byte, so the digest of v6's stays the one
the stage must give. What a guide adds is locked in
``test_author_guide_prompts.py``.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from pathlib import Path

import pytest

from course_supporter.agents import criteria_evaluator, review_explainer
from course_supporter.criteria_kinds import CriteriaLayer, VerdictValue
from course_supporter.homework.criteria_form import Criterion
from course_supporter.homework.earlier_review import AttemptMemory, PreviousVerdict
from course_supporter.homework.path_config import ModelStage, load_path_config
from course_supporter.homework.verdict_explanation import (
    example_limits,
    explanation_facts,
)
from course_supporter.llm.prompt_loader_md import load_prompt
from course_supporter.models.review_structure import Position

_REPO_ROOT = Path(__file__).resolve().parents[3]

# sha256 of the stage's definition as the router is handed it, taken on main;
# review_explanation's re-taken for prompt v3 (2026-11-13), its prompt_ref the
# one field that changed, again for prompt v4 (task 13, 2026-11-23), the
# same field, again for prompt v5 (task 12b, 2026-12-03), the same field
# (with v4: 84d198df8f758e473c789c0b4cd5bd20738549a0933dccb06126e9ab16bb23b8),
# and again for prompt v6 (task 13b, step 2, 2026-12-07), its prompt_ref the
# one field that changed (with v5:
# 5a4fa6f4acc13292947ed24e3f539f52acac63ae08efe0bf46873e1046cd51bf), and again
# for prompt v7 (M-66, 2026-12-28), its prompt_ref and its money_usd — 0.26,
# the author's guide at its bound — the two fields that changed (with v6 and
# 0.24: 046521e918f6ab39c73b9bb7a65e835192380eac4ad407f0d34f41ed523778c7);
# criteria_evaluation's re-taken for prompt v2 (task 13, K4,
# 2026-11-23), its prompt_ref the one field that changed (on main, with v1:
# 4eacfb9544225e13b807b6d95a4978c9317d64963283ee42739fd2f17a0adbc4).
_STAGE_DIGESTS = {
    "criteria_evaluation": (
        "db5e138bf50b49537208ff1fe0485cef9f922634e5e7bbde62136e051de5b505"
    ),
    "review_explanation": (
        "bf0926b51cc1430c74ae431d5f318be9e1374c4edd0cf1305de3446d3facb0b8"
    ),
}
# sha256 of the rendered request (system, NUL, user), taken on main; the three
# of review_explanation re-taken on purpose by DD-SP-DQ (2026-11-27): the
# input's c3 is a "may" the work does not have, so the request no longer lists
# it among the criteria nor among the places of the course — nothing else in it
# moved (the score stays 50).
_REQUEST_DIGESTS = {
    "criteria_evaluation/first": (
        "58ccd2462213953777a7eb8aa3600a005c3b598b02dfff5bdd1afcfd50aa8e6b"
    ),
    "criteria_evaluation/repeat": (
        "f2bad1a66337366dfa495064469a91ecafa5cc2f98404fac5da4e6de919d1395"
    ),
    # The stage's prompt since task 13, K4 (2026-11-23): v2, a repeated
    # attempt's first request, with the earlier attempt (``_MEMORY``).
    "criteria_evaluation/v2/memory": (
        "3571fba975df211f67de7283a2704d1efc9c8349c130d7c35969bfddc2c7872b"
    ),
    "review_explanation/v2": (
        "449b6ce433eb80f82a43f1fa95fbf5e7bf5ec64f77c8862301242517e67e9fc3"
    ),
    # The stage's prompt from 2026-11-13: v3, rendered from the input it was
    # calibrated on — without the fields of task 13.
    "review_explanation/v3": (
        "30afcd3f0ade9bbdd748222baf882c7f844f64a99aa83ccc8486699d17bd18cd"
    ),
    # The stage's prompt from task 13 (2026-11-23): v4, rendered from the
    # input its stage built — with the limit of examples.
    "review_explanation/v4": (
        "2aa2896603c9b0857c3caa7cde413393107472582512c1528777a9f733269132"
    ),
    # The stage's prompt since task 12b (2026-12-03): v5, rendered from the
    # input the stage builds — with the limit and the rungs of a first attempt.
    # Re-taken the same day, on purpose: its rungs 2 and 3 sharpened after the
    # paid measurement, the system message alone (before: 8a56a111…).
    "review_explanation/v5": (
        "eecee5a80b4d84ea3e1bff8c91ef1ba111af2ac28d9e96110e42412c304626d6"
    ),
    # The stage's prompt since task 13b, step 2 (2026-12-07): v6, rendered
    # from the input the stage builds — the limit, the rungs and the empty
    # list of the work's changed blocks of a first attempt.
    "review_explanation/v6": (
        "d04e686255fefe77984ddf2aff43c650401aeaf18aa1bdff5dcfbbb1492b609e"
    ),
}
# sha256 of the explanation's rendered USER message alone, taken on main from
# v2's request: v3 changes the system message and nothing the user one holds.
# Re-taken on purpose by DD-SP-DQ (2026-11-27), as the digests above.
_EXPLANATION_USER_DIGEST = (
    "731ddcff019fdd0466ae40bd71b35526efad3e3d5fd8ce1983ff8e4295874d12"
)

_WORK = (
    "--- solution.py ---\n"
    "def fibonacci(n):\n"
    "    if n < 2:\n"
    "        return n\n"
    "    return fibonacci(n - 1) + fibonacci(n - 2)\n"
    "\n\n=== NOT OPENED (1) ===\ndata/sales.xls · forbidden_type · 855\n"
)


def _criterion(cid: str, weight: str, points: int = 0) -> Criterion:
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
                {"id": f"{cid}.p{n}", "text": f"Пункт {n} критерію {cid}"}
                for n in range(1, points + 1)
            ],
        }
    )


_CRITERIA = (
    _criterion("c1", "must"),
    _criterion("c2", "should", points=2),
    _criterion("c3", "may"),
    _criterion("c4", "should"),
)


@dataclass(frozen=True)
class _Row:
    """A stored verdict row, as a text type writes it: never of the base."""

    item_id: str
    item_kind: str
    weight: str | None
    verdict: str
    quote: str | None = None
    quote_file: str | None = None
    quote_line_start: int | None = None
    quote_line_end: int | None = None
    missing: str | None = None
    quote_not_found: bool = False
    safeguard_fired: bool = False
    quote_from_base: bool = False


_ROWS = (
    _Row("c1", "criterion", "must", "met", "def fibonacci(n):", "solution.py", 1, 1),
    _Row("c2", "criterion", "should", "not_met"),
    _Row(
        "c2.p1",
        "point",
        None,
        "met",
        "return fibonacci(n - 1) + fibonacci(n - 2)",
        "solution.py",
        4,
        4,
        safeguard_fired=True,
    ),
    _Row("c2.p2", "point", None, "not_met", missing="Немає жодного тесту."),
    _Row("c3", "criterion", "may", "not_met", missing=None, quote_not_found=True),
    _Row("c4", "criterion", "should", "not_met", missing="Немає документації."),
)


def _rendered(ref: str, context: dict[str, object]) -> tuple[str, str]:
    rendered = load_prompt(ref, base_path=_REPO_ROOT / "prompts").render(**context)
    assert rendered.system is not None
    assert rendered.user is not None
    return rendered.system, rendered.user


def _digest(ref: str, context: dict[str, object]) -> str:
    system, user = _rendered(ref, context)
    return hashlib.sha256(f"{system}\x00{user}".encode()).hexdigest()


# The earlier attempt a repeated attempt's request is shown (task 13, K4):
# every kind of verdict, a note, and a difference that ends without its LF.
_MEMORY = AttemptMemory(
    earlier_submission_id=uuid.UUID("00000000-0000-7000-8000-000000000013"),
    verdicts=(
        PreviousVerdict("c1", VerdictValue.MET, "def fib(n):", None, False),
        PreviousVerdict("c2.p1", VerdictValue.NOT_MET, None, None, True),
        PreviousVerdict(
            "c2.p2", VerdictValue.NOT_MET, None, "Немає жодного тесту.", False
        ),
    ),
    diff=(
        "--- previous\n+++ current\n@@ -1,2 +1,2 @@\n"
        " --- solution.py ---\n-def fib(n):\n+def fibonacci(n):\n"
    ),
    criteria_changed=False,
    task_changed=True,
    rewritten=False,
    earlier_work_unavailable=False,
)


def _evaluation_request(
    *,
    repeat: bool,
    ref: str = "criteria_evaluation/v1.md",
    memory: AttemptMemory | None = None,
) -> str:
    shown = criteria_evaluator.EvaluationInput(
        task_title="Числа Фібоначчі",
        task_description="Рекурсія",
        task_text="Напишіть функцію fibonacci(n).",
        criteria=_CRITERIA,
        submission_text=_WORK,
        language="Ukrainian",
        memory=memory,
    )
    notes = (
        [
            {
                "id": "c1",
                "problem": "the quote is not in the work",
                "your_answer": {"verdict": "met", "quote": "def fib(n)"},
            }
        ]
        if repeat
        else []
    )
    expected = ["c1"] if repeat else ["c1", "c2.p1", "c2.p2", "c3", "c4"]
    return _digest(
        ref, criteria_evaluator.render_context(shown, expected=expected, repeat=notes)
    )


def _explanation_context(
    *, task_13: bool = False, task_12b: bool = False, task_13b: bool = False
) -> dict[str, object]:
    """The prompt's variables for the shared input.

    ``task_13``: as the stage builds the input since task 13 — with the limit
    of examples counted from the list (a first attempt: no remark made
    before); otherwise as v2's and v3's stages built it. ``task_12b``: and
    with the rung of each criterion not met, as the stage builds it since
    task 12b — 1 on a first attempt. ``task_13b``: and with the list of the
    work's changed blocks, as the stage builds it since task 13b — empty on a
    first attempt.
    """
    facts = explanation_facts(_CRITERIA, _ROWS, layer=CriteriaLayer.MODEL)
    links = {
        "c4": (
            review_explainer.ShownLink(
                id="c4.l1",
                material="Лекція 3",
                position=Position(kind="paragraph", value="2"),
                excerpt="Документація пояснює",
            ),
            review_explainer.ShownLink(
                id="c4.l2", material="Відео", position=None, excerpt=None
            ),
        ),
    }
    shown = review_explainer.ExplanationInput(
        task_title="Числа Фібоначчі",
        task_description="Рекурсія",
        task_text="Напишіть функцію fibonacci(n).",
        facts=facts,
        submission_text=_WORK,
        language="Ukrainian",
        course_links=links,
        example_limits=example_limits(len(_CRITERIA)) if task_13 else None,
        hint_rungs=dict.fromkeys(facts.unmet, 1) if task_12b else {},
        work_changes=() if task_13b else None,
    )
    return review_explainer.render_context(shown)


def _explanation_request(
    ref: str, *, task_13: bool = False, task_12b: bool = False, task_13b: bool = False
) -> str:
    return _digest(
        ref,
        _explanation_context(task_13=task_13, task_12b=task_12b, task_13b=task_13b),
    )


def _the_stages_prompt(name: str = "review_explanation") -> str:
    """A stage's prompt, as ``load_prompt`` takes it here."""
    config = load_path_config(_REPO_ROOT / "config" / "submission_paths.yaml")
    stage = config.stages[name]
    assert isinstance(stage, ModelStage)
    return stage.prompt_ref.removeprefix("prompts/")


def _stage_digest(name: str) -> str:
    config = load_path_config(_REPO_ROOT / "config" / "submission_paths.yaml")
    stage = config.stages[name]
    assert isinstance(stage, ModelStage)
    canonical = json.dumps(stage.model_dump(mode="json"), sort_keys=True)
    return hashlib.sha256(canonical.encode()).hexdigest()


@pytest.mark.parametrize("name", sorted(_STAGE_DIGESTS))
def test_the_stage_is_defined_as_before(name: str) -> None:
    """Ladder, ceilings, prompt, flags: the same bytes the router is handed."""
    assert _stage_digest(name) == _STAGE_DIGESTS[name], name


def test_the_first_evaluation_request_is_byte_for_byte_the_same() -> None:
    assert (
        _evaluation_request(repeat=False)
        == (_REQUEST_DIGESTS["criteria_evaluation/first"])
    )


def test_the_repeated_evaluation_request_is_byte_for_byte_the_same() -> None:
    assert (
        _evaluation_request(repeat=True)
        == (_REQUEST_DIGESTS["criteria_evaluation/repeat"])
    )


def test_the_evaluation_stage_sends_v2_which_is_v1_on_a_first_attempt() -> None:
    """Task 13, K4: the stage reads v2, and a first attempt's request — the
    first and the second alike — is v1's byte for byte."""
    ref = _the_stages_prompt("criteria_evaluation")

    assert ref == "criteria_evaluation/v2.md"
    assert (
        _evaluation_request(repeat=False, ref=ref)
        == _REQUEST_DIGESTS["criteria_evaluation/first"]
    )
    assert (
        _evaluation_request(repeat=True, ref=ref)
        == _REQUEST_DIGESTS["criteria_evaluation/repeat"]
    )


def test_a_repeated_attempts_second_request_is_v1s_byte_for_byte() -> None:
    """The memory is shown to the first request alone: the second, about some
    items, is what it was (``repeat``, ``<previous_problems>``)."""
    ref = _the_stages_prompt("criteria_evaluation")

    assert (
        _evaluation_request(repeat=True, ref=ref, memory=_MEMORY)
        == _REQUEST_DIGESTS["criteria_evaluation/repeat"]
    )


def test_a_repeated_attempts_first_request_is_pinned() -> None:
    """Moved on purpose by task 13, K4: the earlier verdicts, the difference
    and the note, in v2's slots — a new digest, taken from this input."""
    ref = _the_stages_prompt("criteria_evaluation")

    assert (
        _evaluation_request(repeat=False, ref=ref, memory=_MEMORY)
        == _REQUEST_DIGESTS["criteria_evaluation/v2/memory"]
    )


def test_the_explanation_request_v2_renders_is_byte_for_byte_the_same() -> None:
    """The fact the project's explanation is shown (``quote_from_base``) is
    never shown here: a text type has no base, so no row carries it."""
    assert (
        _explanation_request("review_explanation/v2.md")
        == _REQUEST_DIGESTS["review_explanation/v2"]
    )


def test_v3_renders_its_calibrated_request_byte_for_byte() -> None:
    """v3 stays as it was calibrated: from the input without task 13's fields."""
    assert (
        _explanation_request("review_explanation/v3.md")
        == _REQUEST_DIGESTS["review_explanation/v3"]
    )


def test_v4_renders_its_request_byte_for_byte() -> None:
    """v4 stays as its stage sent it: the limit of examples, no rung (task 13)."""
    assert (
        _explanation_request("review_explanation/v4.md", task_13=True)
        == _REQUEST_DIGESTS["review_explanation/v4"]
    )


def test_v5_renders_its_request_byte_for_byte() -> None:
    """v5 stays as its stage sent it: the limit and the rungs (task 12b); the
    list of task 13b, which v5 does not read, moves none of its bytes."""
    for task_13b in (False, True):
        assert (
            _explanation_request(
                "review_explanation/v5.md",
                task_13=True,
                task_12b=True,
                task_13b=task_13b,
            )
            == _REQUEST_DIGESTS["review_explanation/v5"]
        )


def test_the_stage_sends_v6s_request() -> None:
    """v6 (task 13b, step 2), and the stage's own prompt read from its
    definition — v7 since M-66, this section without a guide — render the one
    request from the input the stage builds."""
    assert _the_stages_prompt() == "review_explanation/v7.md"
    for ref in ("review_explanation/v6.md", _the_stages_prompt()):
        assert (
            _explanation_request(ref, task_13=True, task_12b=True, task_13b=True)
            == _REQUEST_DIGESTS["review_explanation/v6"]
        ), ref


def test_v3s_user_message_is_v2s_byte_for_byte() -> None:
    """v3 moved the system message alone: the user message — every variable
    the code fills in, in its slot — is the one v2 was calibrated on."""
    context = _explanation_context()
    system, user = _rendered("review_explanation/v3.md", context)
    v2_system, v2_user = _rendered("review_explanation/v2.md", context)

    assert hashlib.sha256(user.encode()).hexdigest() == _EXPLANATION_USER_DIGEST
    assert user == v2_user
    assert system != v2_system


def test_v4s_user_message_is_v3s_and_the_limit_on_a_first_attempt() -> None:
    """Task 13 moves the user message by the limit of examples alone on a
    first attempt — four criteria, ``4 // 2`` — and nothing else in it."""
    system, user = _rendered(
        "review_explanation/v4.md", _explanation_context(task_13=True)
    )
    v3_system, v3_user = _rendered("review_explanation/v3.md", _explanation_context())

    assert '"example_limit": 2' in user
    assert "previous_remark" not in user
    assert user == v3_user.replace(
        '{"passed": false, "score": 50}',
        '{"example_limit": 2, "passed": false, "score": 50}',
    )
    assert system != v3_system


def test_v5s_user_message_is_v4s_and_the_rungs_on_a_first_attempt() -> None:
    """Task 12b moves the user message by the rungs alone on a first attempt:
    rung 1 on each of the two criteria not met, on the criterion and never on
    a point — and nothing else in it."""
    system, user = _rendered(
        "review_explanation/v5.md", _explanation_context(task_13=True, task_12b=True)
    )
    v4_system, v4_user = _rendered(
        "review_explanation/v4.md", _explanation_context(task_13=True)
    )

    assert user.count('"hint_rung": 1, "id": "c2"') == 1
    assert user.count('"hint_rung": 1, "id": "c4"') == 1
    assert user.count('"hint_rung"') == 2
    assert user.replace('"hint_rung": 1, ', "") == v4_user
    assert system != v4_system


_EMPTY_CHANGES_SLOT = (
    "### The blocks of the work changed since the previous attempt "
    "(untrusted — names from the work)\n"
    "<work_changes>\n[]\n</work_changes>\n\n"
)
"""The slot of task 13b as a first attempt renders it: the list empty."""


def test_the_stages_user_message_is_v5s_and_the_empty_list_on_a_first_attempt() -> None:
    """Task 13b, step 2 moves the user message by the slot of the work's
    changed blocks alone — empty on a first attempt, before the submission —
    and nothing else in it."""
    context = _explanation_context(task_13=True, task_12b=True, task_13b=True)
    system, user = _rendered(_the_stages_prompt(), context)
    v5_system, v5_user = _rendered("review_explanation/v5.md", context)

    assert user.count(_EMPTY_CHANGES_SLOT) == 1
    assert user.index(_EMPTY_CHANGES_SLOT) < user.index("### Student submission")
    assert user.replace(_EMPTY_CHANGES_SLOT, "") == v5_user
    assert system != v5_system
