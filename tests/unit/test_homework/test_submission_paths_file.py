"""The checked-in submission-path file (config/submission_paths.yaml)."""

from __future__ import annotations

import math
from pathlib import Path

import pytest
import yaml

from course_supporter.config import get_settings
from course_supporter.homework.author_guide import MAX_GUIDE_CHARS
from course_supporter.homework.evaluator_version import evaluator_version
from course_supporter.homework.path_config import (
    CodeStage,
    ModelStage,
    PathConfig,
    PathKey,
    ServedBy,
    SubmissionState,
    in_test_mode,
    load_path_config,
    model_stages,
    path_ceiling_estimate,
    validate_path_config,
)
from course_supporter.homework.path_stages import validate_stage_executors
from course_supporter.homework.result_builders import validate_result_builders
from course_supporter.homework.student_replies import THREADS_BUDGET_CHARS
from course_supporter.homework.text_budget import path_context_budget_chars
from course_supporter.homework.work_blocks import MAX_CHANGE_CHARS
from course_supporter.llm.ladder_config import load_ladder_config
from course_supporter.llm.registry import ModelRegistryConfig, load_registry
from course_supporter.models.source import AssignmentType

_PATHS_FILE = Path("config/submission_paths.yaml")
_REGISTRY_FILE = Path("config/external_services.yaml")

# Starting content of both stage definitions: (provider, model, pin). A change
# here is a conscious recalibration of the new path, not of today's Mentor.
_COPIED_RUNGS = [
    ("mistral", "mistral-small-latest", None),
    ("deepseek", "deepseek-flash", 8192),
    ("gemini", "gemini-3.5-flash-lite", None),
]


@pytest.fixture(scope="module")
def config() -> PathConfig:
    return load_path_config(_PATHS_FILE)


@pytest.fixture(scope="module")
def registry() -> ModelRegistryConfig:
    return load_registry(_REGISTRY_FILE)


class TestCheckedInPaths:
    def test_file_passes_the_startup_checks(
        self, config: PathConfig, registry: ModelRegistryConfig
    ) -> None:
        # Exactly what the app and the worker run at boot: the shipped ladders
        # supply the names a path stage may not reuse, and the prompt files are
        # resolved from the repository root, as in production. Since task 07
        # this is also the proof that the switch of ``test`` passes the boot.
        validate_path_config(
            config,
            registry,
            ladder_stage_names=load_ladder_config(
                get_settings().ladders_dir
            ).stages.keys(),
        )
        validate_stage_executors(config.stages)
        # Project chain K6: every type the new path serves has a builder.
        validate_result_builders(config)

    def test_no_stage_name_repeats_a_ladder_stage(self, config: PathConfig) -> None:
        """Shared names would make the register sum two stages' costs as one."""
        ladder_names = set(load_ladder_config(get_settings().ladders_dir).stages)

        assert set(config.stages) & ladder_names == set()

    def test_every_stage_names_a_prompt_that_exists(self, config: PathConfig) -> None:
        for name, stage in model_stages(config).items():
            assert Path(stage.prompt_ref).is_file(), (
                f"stage {name!r} names a prompt that is not there: {stage.prompt_ref}"
            )

    def test_every_type_is_on_the_new_path_and_none_in_test_mode(
        self, config: PathConfig
    ) -> None:
        """Task 10, K5 (lock g), BIL-TESTMODE (2026-11-17), project chain K8
        and M-10 (2026-11-26): every type is on the new path. ``task``,
        ``short_task`` and ``project`` are out of test mode — whether a review
        is charged for is the billing switches' decision, not the file's (the
        project left test mode in M-10); ``test`` stays as it was, charged as
        usual (it costs nothing).

        Until task 07 every type stood on today's Mentor; task 07 moved
        ``test``, task 10 the text types, K8 the project. A type moves by an
        edit of these assertions, beside the file's own line — never as a side
        effect of some other change.
        """
        assert {t: d.served_by for t, d in config.task_types.items()} == {
            AssignmentType.TEST: ServedBy.NEW_PATH,
            AssignmentType.SHORT_TASK: ServedBy.NEW_PATH,
            AssignmentType.TASK: ServedBy.NEW_PATH,
            AssignmentType.PROJECT: ServedBy.NEW_PATH,
        }
        assert {t: in_test_mode(t, config) for t in AssignmentType} == {
            AssignmentType.TEST: False,
            AssignmentType.SHORT_TASK: False,
            AssignmentType.TASK: False,
            AssignmentType.PROJECT: False,
        }

    def test_every_type_describes_all_three_paths(self, config: PathConfig) -> None:
        """Twelve: four types by three states, ``short_task`` included (09b)."""
        described = [
            PathKey(t, s) for t, d in config.task_types.items() for s in d.paths
        ]
        assert len(described) == 12

    def test_test_paths_make_no_model_call(self, config: PathConfig) -> None:
        paths = config.task_types[AssignmentType.TEST].paths
        assert paths == {state: [] for state in SubmissionState}

    def test_a_project_is_judged_then_explained_on_every_path(
        self, config: PathConfig
    ) -> None:
        """Project chain K8: a text task's path under the project's own stage
        names; the classifier on the first submission only, as on ``task``."""
        paths = config.task_types[AssignmentType.PROJECT].paths
        assert paths[SubmissionState.FIRST] == [
            "safety",
            "attempt_classifier",
            "project_criteria_evaluation",
            "course_link_lookup",
            "project_review_explanation",
        ]
        for state in (
            SubmissionState.REPEAT_WITHOUT_REPLIES,
            SubmissionState.REPEAT_WITH_REPLIES,
        ):
            assert paths[state] == [
                "safety",
                "project_criteria_evaluation",
                "course_link_lookup",
                "project_review_explanation",
            ]

    @pytest.mark.parametrize(
        "task_type", [AssignmentType.TASK, AssignmentType.SHORT_TASK]
    )
    def test_a_text_task_is_judged_then_explained_on_every_path(
        self, config: PathConfig, task_type: AssignmentType
    ) -> None:
        """Task 09b: the verdicts, then their explanation, last on each path;
        the classifier on the first submission only. Task 10: the search for
        course links between the two, on every path. Task 12a, K4: a
        submission with the student's replies is judged and explained by the
        two stages that see them."""
        paths = config.task_types[task_type].paths
        assert paths[SubmissionState.FIRST] == [
            "safety",
            "attempt_classifier",
            "criteria_evaluation",
            "course_link_lookup",
            "review_explanation",
        ]
        assert paths[SubmissionState.REPEAT_WITHOUT_REPLIES] == [
            "safety",
            "criteria_evaluation",
            "course_link_lookup",
            "review_explanation",
        ]
        assert paths[SubmissionState.REPEAT_WITH_REPLIES] == [
            "safety",
            "criteria_evaluation_with_replies",
            "course_link_lookup",
            "review_explanation_with_replies",
        ]

    def test_the_course_link_lookup_is_deterministic_code(
        self, config: PathConfig
    ) -> None:
        """Task 10: no ladder, no prompt, no ceilings — and no money."""
        assert config.stages["course_link_lookup"] == CodeStage(
            code=True, deterministic=True
        )
        assert "course_link_lookup" not in model_stages(config)

    def test_the_explanation_reads_prompt_v7(self, config: PathConfig) -> None:
        """2026-11-13: v3 drops the rule of the pass; task 13 (2026-11-23):
        v4 — the limits of examples and the remark made before; task 12b
        (2026-12-03): v5 — the rung of the hint; task 13b, step 2
        (2026-12-07): v6 — one cause, one remark, and the work's changed
        blocks; M-66 (2026-12-28): v7 — the author's guide. v6, v5, v4, v3, v2
        (task 10, K5: the course links) and v1 stay as history."""
        stage = config.stages["review_explanation"]
        assert isinstance(stage, ModelStage)
        assert stage.prompt_ref == "prompts/review_explanation/v7.md"
        assert stage.ceilings.money_usd == 0.26
        assert Path("prompts/review_explanation/v6.md").is_file()
        assert Path("prompts/review_explanation/v5.md").is_file()
        assert Path("prompts/review_explanation/v4.md").is_file()
        assert Path("prompts/review_explanation/v3.md").is_file()
        assert Path("prompts/review_explanation/v2.md").is_file()
        assert Path("prompts/review_explanation/v1.md").is_file()

    def test_the_explanations_money_covers_its_dearest_attempts(
        self, config: PathConfig, registry: ModelRegistryConfig
    ) -> None:
        """The arithmetic beside the stage, recounted for v3, for v4 (task 13),
        for v5 (task 12b), for v6 (task 13b, step 2) and for v7 (M-66): the
        input v2's ceiling was counted for, v3's prompt over v2's, v4's over
        v3's, v5's over v4's, v6's over v5's and v7's over v6's — and two slots
        at their bounds: the work's changed blocks (addendum 2:
        ``work_blocks.MAX_CHANGE_CHARS``) and the author's guide
        (``author_guide.MAX_GUIDE_CHARS``)."""
        stage = config.stages["review_explanation"]
        assert isinstance(stage, ModelStage)
        tokens_in = (
            _TEXT_EXPLANATION_TOKENS
            + _over(
                "prompts/review_explanation/v3.md", "prompts/review_explanation/v2.md"
            )
            + _over(
                "prompts/review_explanation/v4.md", "prompts/review_explanation/v3.md"
            )
            + _over(
                "prompts/review_explanation/v5.md", "prompts/review_explanation/v4.md"
            )
            + _over(
                "prompts/review_explanation/v6.md", "prompts/review_explanation/v5.md"
            )
            + math.ceil(MAX_CHANGE_CHARS / _CHARS_PER_TOKEN)
            + _over(
                "prompts/review_explanation/v7.md", "prompts/review_explanation/v6.md"
            )
            + math.ceil(MAX_GUIDE_CHARS / _CHARS_PER_TOKEN)
        )
        qwen = _price(registry, "qwen3.7-max", tokens_in, 8_192)
        deepseek = _price(registry, "deepseek-flash", tokens_in, 8_192)
        reasoning = _price(registry, "qwen3.7-max", 0, _QWEN_REASONING_TOKENS)
        dearest = qwen + deepseek + reasoning

        assert tokens_in == 89_049
        assert dearest == pytest.approx(0.255272, abs=1e-6)
        assert dearest <= stage.ceilings.money_usd < dearest + 0.01
        # Both rungs stay reachable: the second fits in what the first leaves.
        assert stage.ceilings.money_usd - qwen >= deepseek

    def test_the_money_of_the_explanation_with_replies_covers_them_too(
        self, config: PathConfig, registry: ModelRegistryConfig
    ) -> None:
        """M-66: the number is this stage's own since the author's guide. The
        base stage's input as above, what this prompt adds to it, the threads
        at their budget and twelve replies to answer, as counted beside it."""
        stage = config.stages["review_explanation_with_replies"]
        assert isinstance(stage, ModelStage)
        tokens_in = (
            89_049
            + _over(
                "prompts/review_explanation/v6_with_replies.md",
                "prompts/review_explanation/v6.md",
            )
            + math.floor(THREADS_BUDGET_CHARS / _CHARS_PER_TOKEN)
            + math.floor(_REPLIES_TO_ANSWER_CHARS / _CHARS_PER_TOKEN)
            + _over(
                "prompts/review_explanation/v7_with_replies.md",
                "prompts/review_explanation/v6_with_replies.md",
            )
        )
        qwen = _price(registry, "qwen3.7-max", tokens_in, 8_192)
        deepseek = _price(registry, "deepseek-flash", tokens_in, 8_192)
        reasoning = _price(registry, "qwen3.7-max", 0, _QWEN_REASONING_TOKENS)
        dearest = qwen + deepseek + reasoning

        # M-66's regions are the base stage's, counted in its 89 049.
        assert _over(
            "prompts/review_explanation/v8_with_replies.md",
            "prompts/review_explanation/v7_with_replies.md",
        ) == _over(
            "prompts/review_explanation/v7.md", "prompts/review_explanation/v6.md"
        )
        assert tokens_in == 99_288
        assert dearest == pytest.approx(0.273702, abs=1e-6)
        assert dearest <= stage.ceilings.money_usd < dearest + 0.01
        assert stage.ceilings.money_usd - qwen >= deepseek

    @pytest.mark.parametrize(
        ("task_type", "state", "estimate"),
        [
            (AssignmentType.TEST, SubmissionState.FIRST, 0.0),
            # 0.05 + 0.05 + 0.55 + 0 + 0.26: safety, the classifier, the
            # evaluation, the course links (code, free) and the explanation.
            (AssignmentType.TASK, SubmissionState.FIRST, 0.91),
            (AssignmentType.TASK, SubmissionState.REPEAT_WITH_REPLIES, 0.88),
            (AssignmentType.SHORT_TASK, SubmissionState.FIRST, 0.91),
            (AssignmentType.SHORT_TASK, SubmissionState.REPEAT_WITHOUT_REPLIES, 0.86),
            # 0.05 + 0.05 + 0.56 + 0 + 0.26: the project's own two stages in
            # place of the text ones (chain K8).
            (AssignmentType.PROJECT, SubmissionState.FIRST, 0.92),
            (AssignmentType.PROJECT, SubmissionState.REPEAT_WITHOUT_REPLIES, 0.87),
        ],
    )
    def test_path_ceiling_estimates(
        self,
        config: PathConfig,
        task_type: AssignmentType,
        state: SubmissionState,
        estimate: float,
    ) -> None:
        key = PathKey(task_type, state)
        assert path_ceiling_estimate(config, key) == pytest.approx(estimate)

    @pytest.mark.parametrize("stage_name", ["safety", "attempt_classifier"])
    def test_stage_starts_from_the_copied_rungs(
        self, config: PathConfig, stage_name: str
    ) -> None:
        stage = config.stages[stage_name]
        assert isinstance(stage, ModelStage)
        rungs = [(r.provider, r.model, r.max_output_tokens) for r in stage.ladder]

        assert rungs == _COPIED_RUNGS
        assert all(r.reasoning is None for r in stage.ladder)
        assert stage.deterministic is True
        assert (
            stage.ceilings.tool_steps,
            stage.ceilings.money_usd,
            stage.ceilings.output_tokens,
        ) == (0, 0.05, 8192)


class TestShortTaskPathsByConfigurationAlone:
    """Acceptance 5: a type's paths are added by editing the file, not the code."""

    def test_copy_with_short_task_paths_passes_the_startup_checks(
        self, tmp_path: Path, registry: ModelRegistryConfig
    ) -> None:
        raw = yaml.safe_load(_PATHS_FILE.read_text(encoding="utf-8"))
        raw["task_types"]["short_task"]["paths"] = {
            "first": ["safety", "attempt_classifier"],
            "repeat_without_replies": ["safety"],
            "repeat_with_replies": ["safety"],
        }
        copy_path = tmp_path / "submission_paths.yaml"
        copy_path.write_text(yaml.safe_dump(raw), encoding="utf-8")

        edited = load_path_config(copy_path)
        validate_path_config(edited, registry)

        described = sum(len(d.paths) for d in edited.task_types.values())
        assert described == 12
        key = PathKey(AssignmentType.SHORT_TASK, SubmissionState.FIRST)
        assert path_ceiling_estimate(edited, key) == pytest.approx(0.10)


# Project chain K4: each project stage, its text twin, its prompt, its money.
_PROJECT_STAGES = {
    "project_criteria_evaluation": (
        "criteria_evaluation",
        "prompts/criteria_evaluation_project/v1.md",
        0.56,
    ),
    "project_review_explanation": (
        "review_explanation",
        "prompts/review_explanation_project/v2.md",
        0.26,
    ),
}
# What the twins' money ceilings were counted on (config/submission_paths.yaml):
# the router's characters a token, the text stages' largest inputs in tokens,
# and the reserve for qwen's reasoning on each of its requests.
_CHARS_PER_TOKEN = 3.5
_TEXT_EVALUATION_TOKENS = 56_021
_TEXT_EXPLANATION_TOKENS = 77_017
_QWEN_REASONING_TOKENS = 10_000
_REPLIES_TO_ANSWER_CHARS = 3_000
_CRITERIA = 37
_FLAG_IN_JSON = len(', "quote_from_base": true')


def _price(
    registry: ModelRegistryConfig, model: str, tokens_in: int, out: int
) -> float:
    cost = registry.models[model].cost_per_1k
    assert cost is not None, model
    return (tokens_in * cost.input + out * cost.output) / 1000


def _over(prompt: str, twin: str) -> int:
    """Tokens a project prompt adds to its twin's, at the router's estimate."""
    extra = len(Path(prompt).read_text(encoding="utf-8")) - len(
        Path(twin).read_text(encoding="utf-8")
    )
    return math.ceil(extra / _CHARS_PER_TOKEN)


class TestTheProjectsOwnStages:
    """Project chain K4: a project's evaluation and explanation, with their own
    prompts and ceilings, defined and runnable — on the project's paths alone
    since chain K8."""

    @pytest.mark.parametrize("name", sorted(_PROJECT_STAGES))
    def test_a_stage_is_its_text_twin_but_for_the_prompt_and_the_money(
        self, config: PathConfig, name: str
    ) -> None:
        twin_name, prompt, money = _PROJECT_STAGES[name]
        stage, twin = config.stages[name], config.stages[twin_name]
        assert isinstance(stage, ModelStage)
        assert isinstance(twin, ModelStage)

        assert stage.prompt_ref == prompt
        assert stage.ceilings.money_usd == money
        own = {"prompt_ref": True, "ceilings": {"money_usd"}}
        assert stage.model_dump(exclude=own) == twin.model_dump(exclude=own)

    def test_every_path_of_the_project_lists_them_and_no_other_does(
        self, config: PathConfig
    ) -> None:
        """Lock e, turned by chain K8: the switch of ``project`` was a change
        of its own, with its own live measurement after the deploy. Each
        project path lists both stages; no path of another type lists one."""
        project = config.task_types[AssignmentType.PROJECT]
        assert project.served_by is ServedBy.NEW_PATH
        for stage_names in project.paths.values():
            assert set(_PROJECT_STAGES) <= set(stage_names)
        listed_by_others = {
            name
            for task_type, declared in config.task_types.items()
            if task_type is not AssignmentType.PROJECT
            for stage_names in declared.paths.values()
            for name in stage_names
        }
        assert listed_by_others.isdisjoint(_PROJECT_STAGES)

    @pytest.mark.parametrize(
        ("broken", "message"),
        [
            ({"prompt_ref": "prompts/criteria_evaluation_project/v9.md"}, "prompt"),
            (
                {
                    "ladder": [
                        {
                            "provider": "dashscope",
                            "model": "qwen-unknown",
                            "reasoning": None,
                            "max_output_tokens": 16384,
                        }
                    ]
                },
                "qwen-unknown",
            ),
            ({"requires": ["vision"]}, "lacks required capabilities"),
        ],
    )
    def test_the_startup_check_reads_them_although_no_path_does(
        self,
        tmp_path: Path,
        registry: ModelRegistryConfig,
        broken: dict[str, object],
        message: str,
    ) -> None:
        """Lock a: the boot refuses a broken project stage, path or no path —
        its prompt, its ladder against the registry, its capabilities."""
        raw = yaml.safe_load(_PATHS_FILE.read_text(encoding="utf-8"))
        raw["stages"]["project_criteria_evaluation"].update(broken)
        copy_path = tmp_path / "submission_paths.yaml"
        copy_path.write_text(yaml.safe_dump(raw), encoding="utf-8")

        with pytest.raises(ValueError, match="project_criteria_evaluation") as caught:
            validate_path_config(load_path_config(copy_path), registry)
        assert message in str(caught.value)

    def test_a_stage_without_its_executor_stops_the_boot(
        self, config: PathConfig
    ) -> None:
        stages = {**config.stages, "project_extra_stage": config.stages["safety"]}
        with pytest.raises(ValueError, match="'project_extra_stage'"):
            validate_stage_executors(stages)

    def test_the_input_they_were_counted_on_is_the_projects_budget(
        self, config: PathConfig, registry: ModelRegistryConfig
    ) -> None:
        """Both ceilings count the text stages' work of 131 072 characters: the
        new path's budget for ``project`` — with the two stages on its path
        or without them, the first rung of ``safety`` bounds it."""
        switched = path_context_budget_chars(AssignmentType.PROJECT, config, registry)
        raw = config.model_dump(mode="json")
        for state, stage_names in raw["task_types"]["project"]["paths"].items():
            raw["task_types"]["project"]["paths"][state] = [
                name for name in stage_names if name not in _PROJECT_STAGES
            ]
        without = path_context_budget_chars(
            AssignmentType.PROJECT, PathConfig.model_validate(raw), registry
        )

        assert switched == without == 131_072

    def test_the_evaluations_money_covers_its_dearest_attempts(
        self, config: PathConfig, registry: ModelRegistryConfig
    ) -> None:
        """The arithmetic in the file, executed: the first request on each
        rung, the repeat on qwen, qwen's reasoning on both its requests —
        rounded up to the cent, and no more."""
        stage = config.stages["project_criteria_evaluation"]
        assert isinstance(stage, ModelStage)
        tokens_in = _TEXT_EVALUATION_TOKENS + _over(
            "prompts/criteria_evaluation_project/v1.md",
            "prompts/criteria_evaluation/v1.md",
        )
        qwen = _price(registry, "qwen3.7-max", tokens_in, 16_384)
        deepseek = _price(registry, "deepseek-v4-pro", tokens_in, 32_768)
        reasoning = 2 * _price(registry, "qwen3.7-max", 0, _QWEN_REASONING_TOKENS)
        dearest = 2 * qwen + deepseek + reasoning

        assert tokens_in == 57_141
        assert dearest == pytest.approx(0.552413, abs=1e-6)
        assert dearest <= stage.ceilings.money_usd < dearest + 0.01

    def test_the_explanations_money_covers_its_dearest_attempts(
        self, config: PathConfig, registry: ModelRegistryConfig
    ) -> None:
        """As above: both rungs, qwen's reasoning, the flag of the author's
        code on every criterion of the 37 not met, and the author's guide at
        its bound (M-66)."""
        stage = config.stages["project_review_explanation"]
        assert isinstance(stage, ModelStage)
        tokens_in = (
            _TEXT_EXPLANATION_TOKENS
            + _over(
                "prompts/review_explanation_project/v1.md",
                "prompts/review_explanation/v2.md",
            )
            + math.ceil(_CRITERIA * _FLAG_IN_JSON / _CHARS_PER_TOKEN)
            + _over(
                "prompts/review_explanation_project/v2.md",
                "prompts/review_explanation_project/v1.md",
            )
            + math.ceil(MAX_GUIDE_CHARS / _CHARS_PER_TOKEN)
        )
        qwen = _price(registry, "qwen3.7-max", tokens_in, 8_192)
        deepseek = _price(registry, "deepseek-flash", tokens_in, 8_192)
        reasoning = _price(registry, "qwen3.7-max", 0, _QWEN_REASONING_TOKENS)
        dearest = qwen + deepseek + reasoning

        assert tokens_in == 87_295
        assert dearest == pytest.approx(0.252115, abs=1e-6)
        assert dearest <= stage.ceilings.money_usd < dearest + 0.01
        # Both rungs stay reachable: the second fits in what the first leaves.
        assert stage.ceilings.money_usd - qwen >= deepseek

    @pytest.mark.parametrize(
        "task_type",
        [AssignmentType.TASK, AssignmentType.SHORT_TASK, AssignmentType.TEST],
    )
    def test_they_leave_the_evaluator_version_of_every_type_where_it_was(
        self, config: PathConfig, task_type: AssignmentType
    ) -> None:
        """A project's stage is on the project's paths alone, so in no other
        type's version: a review of their unchanged work is still given again
        (task 13), as before chain K4 and K8."""
        raw = config.model_dump(mode="json")
        for name in _PROJECT_STAGES:
            del raw["stages"][name]
        without = PathConfig.model_validate(raw)

        assert evaluator_version(task_type, config) == evaluator_version(
            task_type, without
        )
