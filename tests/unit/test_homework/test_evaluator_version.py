"""The version of the evaluator of a task type (task 13, lock a).

One version per type: every model stage on any path of the type, by the
stage's name. The same configuration gives the same value; another prompt of
any model stage of any path, another first rung, other code rules give
another; a later rung, a code stage and the path a stage is listed on change
nothing — so ``first`` and ``repeat_*`` share one version by construction. No
network, no database: the prompts live in ``tmp_path``.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import structlog
from tests._helpers.path_config import shipped_with_todays_mentor_for

from course_supporter.homework import criteria_verdicts
from course_supporter.homework.evaluator_version import evaluator_version
from course_supporter.homework.path_config import PathConfig, load_path_config
from course_supporter.llm import prompt_loader_md
from course_supporter.models.source import AssignmentType

_REPO_ROOT = Path(__file__).resolve().parents[3]

_TASK = AssignmentType.TASK

# Every model stage on a path of ``task`` below: ``classifier`` on ``first``
# alone, ``recheck`` on the ``repeat_*`` paths alone, the rest on all three.
_MODEL_STAGES = ("safety", "classifier", "evaluation", "explanation", "recheck")
# A model stage on a path of ``short_task`` alone.
_ANOTHER_TYPE_S = "short_only"


def _rung(provider: str, model: str) -> dict[str, Any]:
    return {
        "provider": provider,
        "model": model,
        "reasoning": None,
        "max_output_tokens": None,
    }


def _model_stage(name: str) -> dict[str, Any]:
    return {
        "deterministic": True,
        "prompt_ref": f"prompts/{name}.md",
        "requires": [],
        "input_budget_ratio": None,
        "record_output": False,
        "ceilings": {"tool_steps": 0, "money_usd": 0.05, "output_tokens": 8192},
        "ladder": [_rung("mistral", f"{name}-first"), _rung("deepseek", "second")],
    }


def _raw() -> dict[str, Any]:
    """A ``task`` whose paths differ, a code stage between its model stages."""
    repeat = ["safety", "evaluation", "links", "explanation", "recheck"]
    task_paths = {
        "first": ["safety", "classifier", "evaluation", "links", "explanation"],
        "repeat_without_replies": list(repeat),
        "repeat_with_replies": list(repeat),
    }
    short_paths = {
        state: ["safety", _ANOTHER_TYPE_S, "explanation"] for state in task_paths
    }
    return {
        "stages": {
            **{name: _model_stage(name) for name in (*_MODEL_STAGES, _ANOTHER_TYPE_S)},
            "links": {"code": True, "deterministic": True},
        },
        "task_types": {
            "task": {"served_by": "new_path", "test_mode": True, "paths": task_paths},
            "short_task": {"served_by": "new_path", "paths": short_paths},
            "project": {"served_by": "todays_mentor", "paths": task_paths},
            "test": {
                "served_by": "new_path",
                "paths": {state: [] for state in task_paths},
            },
        },
    }


@pytest.fixture()
def prompts(tmp_path: Path) -> Path:
    """One prompt file per model stage, under ``tmp_path``; returns the base."""
    (tmp_path / "prompts").mkdir()
    for name in (*_MODEL_STAGES, _ANOTHER_TYPE_S):
        _write_prompt(tmp_path, name, f"You judge {name}.")
    return tmp_path


def _write_prompt(base: Path, name: str, system: str) -> None:
    (base / "prompts" / f"{name}.md").write_text(
        f"## System\n{system}\n\n## User\n{{{{ submission }}}}\n", encoding="utf-8"
    )


def _version(
    raw: dict[str, Any], base: Path, *, task_type: AssignmentType = _TASK
) -> str | None:
    return evaluator_version(
        task_type, PathConfig.model_validate(raw), prompt_base_path=base
    )


class TestLockAEvaluatorVersion:
    """Lock a. What changes the version, and what does not."""

    def test_the_same_configuration_gives_the_same_value(self, prompts: Path) -> None:
        value = _version(_raw(), prompts)

        assert value is not None
        assert re.fullmatch(r"ev1:[0-9a-f]{16}", value)
        assert _version(_raw(), prompts) == value

    @pytest.mark.parametrize("stage", _MODEL_STAGES)
    def test_another_prompt_of_any_model_stage_of_any_path_is_another_version(
        self, prompts: Path, stage: str
    ) -> None:
        before = _version(_raw(), prompts)

        _write_prompt(prompts, stage, f"You judge {stage}, and more strictly.")

        assert _version(_raw(), prompts) != before

    def test_an_editorial_section_the_model_never_reads_is_not(
        self, prompts: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The hash is the loader's: of the sections the model is sent.

        The loader warns about the section it drops. Its module logger is
        swapped for a fresh one: bound here (``cache_logger_on_first_use``),
        it would keep the processors of this test and slip past the
        ``capture_logs`` of the loader's own tests.
        """
        monkeypatch.setattr(prompt_loader_md, "logger", structlog.get_logger())
        before = _version(_raw(), prompts)
        path = prompts / "prompts" / "evaluation.md"
        path.write_text(
            path.read_text(encoding="utf-8") + "\n## Examples\nNot sent.\n",
            encoding="utf-8",
        )

        assert _version(_raw(), prompts) == before

    @pytest.mark.parametrize("stage", _MODEL_STAGES)
    @pytest.mark.parametrize(
        ("field", "value"), [("model", "another-model"), ("provider", "gemini")]
    )
    def test_another_first_rung_is_another_version(
        self, prompts: Path, stage: str, field: str, value: str
    ) -> None:
        before = _version(_raw(), prompts)
        raw = _raw()
        raw["stages"][stage]["ladder"][0][field] = value

        assert _version(raw, prompts) != before

    def test_other_code_rules_are_another_version(
        self, prompts: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        before = _version(_raw(), prompts)

        monkeypatch.setattr(
            criteria_verdicts,
            "VERDICT_RULES_VERSION",
            criteria_verdicts.VERDICT_RULES_VERSION + 1,
        )

        assert _version(_raw(), prompts) != before

    @pytest.mark.parametrize(
        "second_rung",
        [_rung("gemini", "another-second"), None],
        ids=["changed", "removed"],
    )
    def test_the_second_rung_is_not_in_it(
        self, prompts: Path, second_rung: dict[str, Any] | None
    ) -> None:
        before = _version(_raw(), prompts)
        raw = _raw()
        for name in _MODEL_STAGES:
            ladder = raw["stages"][name]["ladder"]
            raw["stages"][name]["ladder"] = (
                [ladder[0], second_rung] if second_rung is not None else [ladder[0]]
            )

        assert _version(raw, prompts) == before

    def test_a_code_stage_is_not_in_it(self, prompts: Path) -> None:
        before = _version(_raw(), prompts)

        without = _raw()
        for stages in without["task_types"]["task"]["paths"].values():
            stages.remove("links")
        not_deterministic = _raw()
        not_deterministic["stages"]["links"]["deterministic"] = False
        two_code_stages = _raw()
        two_code_stages["stages"]["more_links"] = {"code": True, "deterministic": True}
        two_code_stages["task_types"]["task"]["paths"]["first"].insert(0, "more_links")

        assert _version(without, prompts) == before
        assert _version(not_deterministic, prompts) == before
        assert _version(two_code_stages, prompts) == before

    def test_first_and_repeat_share_one_version_by_construction(
        self, prompts: Path
    ) -> None:
        """Where a stage is listed, and in what order, is not in it.

        The attempt classifier moved from ``first`` to the ``repeat_*`` paths,
        a path's order reversed: the same version. ``first`` asks it and the
        ``repeat_*`` paths do not — one version still: it is the type's.
        """
        before = _version(_raw(), prompts)

        moved = _raw()
        paths = moved["task_types"]["task"]["paths"]
        paths["first"].remove("classifier")
        paths["repeat_with_replies"].append("classifier")
        reordered = _raw()
        reordered["task_types"]["task"]["paths"]["first"].reverse()

        assert _version(moved, prompts) == before
        assert _version(reordered, prompts) == before

    def test_a_model_stage_gone_from_every_path_is_another_version(
        self, prompts: Path
    ) -> None:
        before = _version(_raw(), prompts)
        raw = _raw()
        raw["task_types"]["task"]["paths"]["first"].remove("classifier")

        assert _version(raw, prompts) != before

    def test_a_stage_of_another_type_alone_is_not_in_it(self, prompts: Path) -> None:
        task_before = _version(_raw(), prompts)
        short_before = _version(_raw(), prompts, task_type=AssignmentType.SHORT_TASK)

        _write_prompt(prompts, _ANOTHER_TYPE_S, "You judge differently now.")

        assert _version(_raw(), prompts) == task_before
        assert (
            _version(_raw(), prompts, task_type=AssignmentType.SHORT_TASK)
            != short_before
        )


class TestNoVersion:
    """``None``: not on the new path, or no model stage on any path."""

    def test_a_type_served_by_todays_mentor(self, prompts: Path) -> None:
        assert _version(_raw(), prompts, task_type=AssignmentType.PROJECT) is None

    def test_a_type_with_no_model_stage(self, prompts: Path) -> None:
        assert _version(_raw(), prompts, task_type=AssignmentType.TEST) is None

        code_only = _raw()
        for state in code_only["task_types"]["task"]["paths"]:
            code_only["task_types"]["task"]["paths"][state] = ["links"]
        assert _version(code_only, prompts) is None

    def test_a_type_the_file_does_not_declare(self, prompts: Path) -> None:
        raw = _raw()
        del raw["task_types"]["short_task"]

        assert _version(raw, prompts, task_type=AssignmentType.SHORT_TASK) is None

    def test_a_type_with_no_paths_described(self, prompts: Path) -> None:
        raw = _raw()
        raw["task_types"]["task"]["paths"] = {}

        assert _version(raw, prompts) is None


class TestShippedFile:
    """The shipped file: the text types and a project have a version, a test not."""

    def test_versions(self) -> None:
        shipped = load_path_config(_REPO_ROOT / "config" / "submission_paths.yaml")

        def version(task_type: AssignmentType) -> str | None:
            return evaluator_version(task_type, shipped, prompt_base_path=_REPO_ROOT)

        task = version(AssignmentType.TASK)
        assert task is not None
        # The two text types walk the same stages: one evaluator.
        assert version(AssignmentType.SHORT_TASK) == task
        assert version(AssignmentType.TEST) is None
        # A project walks its own stages, with its own prompts (chain K8).
        project = version(AssignmentType.PROJECT)
        assert project is not None
        assert project != task

    def test_the_switch_of_the_project_is_its_new_evaluator(self) -> None:
        """Project chain K8 (decision of 2026-11-13): the verdict rules are not
        raised for the switch — the project's evaluator changes by itself,
        because its path does. Served by today's Mentor it had no version, so
        no review of today's Mentor is ever the source of a copy; on the new
        path its version is its own stages', and the text types' is the same
        on either side of the switch.

        The value is pinned as the text types' is below: the receipts of the
        live measurement name it. A later change that moves it updates it on
        purpose.

        Moved on merging main and the strict branch (2026-11-22): the verdict
        rules went 6 -> 8 under this pin (task 12a K2, then the strict branch),
        so the project's version ``ev1:b09ff854f4112f96`` -> ``ev1:9dfee05f5adf1871``.
        Moved again on merging the answers to the replies after it (task 12a,
        K4, 2026-11-22): the verdict rules went 8 -> 9, so the project's
        version ``ev1:9dfee05f5adf1871`` -> ``ev1:dbcfa16ba53d80cb``.
        Moved on purpose by task 13 (explanation side, 2026-11-23): the
        explanation sees its earlier remark on a criterion still open and the
        code's limits of examples — the verdict rules, shared, went 9 -> 10,
        so the project's version ``ev1:dbcfa16ba53d80cb`` ->
        ``ev1:31e41e982208fcef``; its prompts did not move.
        Moved on purpose by task 13, K4 (2026-11-23), rules 10 -> 11: the
        evaluation of a repeated attempt of a text type sees the difference
        from the earlier attempt and its earlier verdicts — the verdict rules,
        shared, went 10 -> 11, so the project's version
        ``ev1:31e41e982208fcef`` -> ``ev1:035d4e8fb7fe6854``; its prompts did
        not move, and its evaluation is shown no memory.
        Moved on purpose by DD-SP-DQ (the operator's decision of 2026-11-27),
        rules 11 -> 12: a "may" the work does not have no longer lowers the
        score and gets no remark — the verdict rules, shared, went 11 -> 12,
        so the project's version ``ev1:035d4e8fb7fe6854`` ->
        ``ev1:523bf33c6ff37d36``; its prompts did not move.
        Moved on purpose by task 13b, step 2 (2026-12-07), rules 12 -> 13: the
        resubmission safeguard keeps an earlier "met" only from its origin
        and only while the blocks of the work the item depends on have not
        changed — the verdict rules, shared, went 12 -> 13, so the project's
        version ``ev1:523bf33c6ff37d36`` -> ``ev1:7ba49cf6a1fc3d42``; its
        prompts did not move.
        Moved on purpose by task 13b, step 3 (2026-12-09), rules 13 -> 14: a
        mark the author set is read as set, only a model's goes through the
        net — the verdict rules, shared, went 13 -> 14, so the project's
        version ``ev1:7ba49cf6a1fc3d42`` -> ``ev1:b543b4bd3cfb5c3b``; its
        prompts did not move.
        Moved on purpose by xm6 (2026-12-25), rules 14 -> 15: the net of the
        whole work reads more forms and no «відповідає на питання», and a
        ``place`` the author leaves on a sign is theirs — the verdict rules, shared,
        went 14 -> 15, so the project's version ``ev1:b543b4bd3cfb5c3b``
        -> ``ev1:0cd2c718260af00c``; its prompts did not move.
        Moved on purpose by M-61 (2026-12-28), rules 15 -> 16: the kind of a
        student's reply is the model's and the answer on the work opens with
        how it was understood — the verdict rules, shared, went 15 -> 16, so
        the project's version ``ev1:0cd2c718260af00c`` ->
        ``ev1:76573d932ca066aa``; its prompts did not move.
        Moved on purpose by M-66 (2026-12-28): the project's explanation reads
        prompt ``review_explanation_project/v2.md``, which shows the author's
        guide, so ``ev1:76573d932ca066aa`` -> ``ev1:e6d4317b9f5a1e75``.
        The prompt alone: the verdict rules stay 16.

        Moved on purpose by M-71 (2026-12-31): two lists of the same criteria
        are one list for the memory of the attempts (rules 16 -> 17), so
        ``ev1:e6d4317b9f5a1e75`` -> ``ev1:64587547199547b3``; its prompts did
        not move.
        """
        shipped = load_path_config(_REPO_ROOT / "config" / "submission_paths.yaml")
        before = shipped_with_todays_mentor_for(AssignmentType.PROJECT)

        def version(task_type: AssignmentType, config: PathConfig) -> str | None:
            return evaluator_version(task_type, config, prompt_base_path=_REPO_ROOT)

        assert version(AssignmentType.PROJECT, before) is None
        assert version(AssignmentType.PROJECT, shipped) == "ev1:64587547199547b3"
        for text_type in (AssignmentType.TASK, AssignmentType.SHORT_TASK):
            assert version(text_type, shipped) == version(text_type, before)
        assert criteria_verdicts.VERDICT_RULES_VERSION == 17

    def test_the_text_types_version_is_unchanged_by_the_traces(self) -> None:
        """Lock (2026-11-16): the call traces leave the evaluator as it was.

        The value on main before the traces of a cheaper evaluation were added
        (``esc_request_traces``): they are recorded, never sent or settled on,
        so no prompt, first rung or verdict rule moved. A later change that
        does move one updates this value on purpose — and with it every
        earlier review stops being given again by the dedup.

        Moved on purpose by task 12a, K2: the states of the remarks between
        attempts change what a review says, so the verdict rules went 6 -> 7
        and the version ``ev1:3cddefc447c114ed`` -> ``ev1:985d508925abb6c7``.

        Moved on purpose on 2026-11-17: the strict branch of the pass by the
        author's own "must" criteria alone changes a review's verdict, so the
        verdict rules went 7 -> 8 and the version ``ev1:985d508925abb6c7`` ->
        ``ev1:575ab64bf49dbf71``.

        Moved on purpose by task 12a, K4 (merged after the strict branch on
        2026-11-22): the two stages of ``repeat_with_replies`` bring their own
        prompts onto a path of the text types, and the answers to the replies
        change what a review says (the section of replies, the copy without
        it), so the verdict rules went 8 -> 9 and the version
        ``ev1:575ab64bf49dbf71`` -> ``ev1:e054de5f5bc7b612``.

        Moved on purpose by task 13 (explanation side, 2026-11-23): the
        explanation stages read prompts v4 and v4_with_replies, and the
        explanation sees its earlier remark on a criterion still open and the
        code's limits of examples, so the verdict rules went 9 -> 10 and the
        version ``ev1:e054de5f5bc7b612`` -> ``ev1:b7d174917a859921``.

        Moved on purpose by task 13, K4 (2026-11-23), rules 10 -> 11: the
        evaluation stages read prompts v2 and v2_with_replies, and the first
        request about a repeated attempt sees the difference from the earlier
        attempt and its earlier verdicts, so the verdict rules went 10 -> 11
        and the version ``ev1:b7d174917a859921`` -> ``ev1:f260114be44c51bd``.

        Moved on purpose by DD-SP-DQ (the operator's decision of 2026-11-27),
        rules 11 -> 12: a "may" the work does not have no longer lowers the
        score and gets no remark, so the verdict rules went 11 -> 12 and the
        version ``ev1:f260114be44c51bd`` -> ``ev1:3c4b6b79794ffb49``. No prompt
        and no first rung moved: the code's share alone.

        Moved on purpose by task 12b (the ladder of hints, 2026-12-03): the
        explanation stages read prompts v5 and v5_with_replies, which read the
        rung of each criterion the code counts, so the version
        ``ev1:3c4b6b79794ffb49`` -> ``ev1:a79785195f8f5b00`` — by the prompts'
        hash alone: the verdict rules stay 12, so the project's version,
        whose review the rung does not touch, stays ``ev1:523bf33c6ff37d36``
        (the lock above).

        Moved on purpose by DD-SP-DS (the operator's decision of 2026-11-20
        and 2026-12-02): the explanation stage with replies reads prompt
        v5_with_replies — a hostile reply that asks for a grade without the
        work or has no category is answered by the rule, without a joke — so
        the version ``ev1:3c4b6b79794ffb49`` -> ``ev1:36b5bd063cebd059``. The
        prompt alone moved: the verdict rules, shared with the project, stay
        12, and the project's version with them.

        Then the two of 2026-12-03 met in one file: v5_with_replies holds both
        the rung of task 12b and the way ``rule`` of DD-SP-DS, so the version
        is ``ev1:ed285d5e6c8d586e`` — neither ``ev1:a79785195f8f5b00`` (the
        rung alone) nor ``ev1:36b5bd063cebd059`` (the rule alone). The verdict
        rules stay 12, and the project's version with them.

        Moved on purpose the same day: the rungs 2 and 3 of both v5 prompts
        sharpened after the paid measurement of v4 against v5 (the name of the
        technique alone, never a ready call with the work's own names; rung 3
        names it together with its example), so ``ev1:ed285d5e6c8d586e`` ->
        ``ev1:c569339282d42941``. The prompts alone: the project's version
        stays.

        Moved on purpose by task 13b, step 2 (2026-12-07): the resubmission
        safeguard by the blocks of the work since the origin (rules 12 -> 13)
        and the explanation stages on prompts v6 and v6_with_replies — one
        cause, one remark, and the list of the work's changed blocks — so
        ``ev1:c569339282d42941`` -> ``ev1:94c535e75d56ec32``.

        Moved on purpose by task 13b, step 3 (2026-12-09): a mark the author
        set is read as set, only a model's goes through the net (rules
        13 -> 14), so ``ev1:94c535e75d56ec32`` -> ``ev1:a0de748a01ae8ed7``. No
        prompt and no first rung moved: the code's share alone.

        Moved on purpose by Z-5, the decision of 2026-12-19: the reply stage
        reads ``v7_with_replies.md`` (the remark the student answered is
        judged first on its merit then, and only then on how things stand
        now), so ``ev1:a0de748a01ae8ed7`` -> ``ev1:21ff3034ba6b3e4c``. The
        prompt alone: the verdict rules stay 14, the project's version stays.

        Moved again before the roll-out by the acceptance of #784 (M-53): the
        prompt gained the line of a cut list of changes and the rule that
        "the remark was not right" is said only from a whole list, so
        ``ev1:21ff3034ba6b3e4c`` -> ``ev1:6ec81b4d766d9b36``.

        Moved on purpose by xm6 (2026-12-25): the wider net of the whole work
        and the author's ``place`` left on a sign (rules 14 -> 15), so
        ``ev1:6ec81b4d766d9b36`` -> ``ev1:5a48cf54eb7127a7``. No prompt and no
        first rung moved: the code's share alone.

        Moved on purpose by M-61 (2026-12-28): the kind of a student's reply
        is the model's and the answer on the work opens with how it was
        understood (rules 15 -> 16), so ``ev1:5a48cf54eb7127a7`` ->
        ``ev1:c0f0abf1f6a48a2d``. No prompt of a path's stage moved: the topic
        question is no part of the evaluator.

        Moved on purpose by M-66 (2026-12-28): the explanation stages read
        prompts v7 and v8_with_replies, which show the author's guide, so
        ``ev1:c0f0abf1f6a48a2d`` -> ``ev1:d2bd41373ae2598d``. The prompts alone:
        the verdict rules stay 16.

        Moved on purpose by M-71 (2026-12-31): two lists of the same criteria
        are one list for the memory of the attempts (rules 16 -> 17), so
        ``ev1:d2bd41373ae2598d`` -> ``ev1:e25292e5a96fcbd6``. No prompt moved.
        """
        shipped = load_path_config(_REPO_ROOT / "config" / "submission_paths.yaml")

        assert (
            evaluator_version(AssignmentType.TASK, shipped, prompt_base_path=_REPO_ROOT)
            == "ev1:e25292e5a96fcbd6"
        )
        assert criteria_verdicts.VERDICT_RULES_VERSION == 17
