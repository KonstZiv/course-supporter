"""The measurement of the explanation prompts, on a recorded input, offline.

Lock e of the order on prompt v3: the measuring script renders v2 and v3 from
a recorded input without the network. The recorded input is
``tests/fixtures/review_explanation/recorded_input.json`` — synthetic, in the
format ``scripts/record_explanation_input.py`` writes. Here:

* the record reads back to the agent's input and writes out to the same JSON;
* each prompt is rendered by the real router for the stage's first rung,
  pinned and limited as the path runs it, and nothing is sent: on a record
  with an author's guide v6 renders the request its stage sent, without it, and
  v7 the same with the guide in its slot; on one without, v7's is v6's;
* one call per prompt over a provider double — no retry even on an answer
  the stage would refuse — priced by the registry and checked by the facts;
* the summary and the answers land in the output folder;
* the script's dry run prints the same, with no key and no call.

Since task 13 (2026-11-23) the pair measured was v3 against v4, since task
12b (2026-12-03) v4 against v5, since task 13b (2026-12-07) v5 against v6, and
since M-66 (2026-12-28) it is v6 against v7, on the same record. The pair of
the stage with replies (``PROMPT_REFS_WITH_REPLIES``) needs replies a record
does not keep: the stand of the replies sends it
(``tests/unit/test_homework/test_replies_measure.py``).

The composition of the task's criteria is measured by the same script from the
same record (``homework/composition_measure.py``, M-66): v4 against v5, each
request the one the agent's own walk sends.
"""

from __future__ import annotations

import json
from dataclasses import asdict, replace
from decimal import Decimal
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from scripts import measure_explanation_prompt

from course_supporter.agents.criteria_decomposer import CriteriaDecomposerAgent
from course_supporter.agents.review_explainer import RESPONSE_SCHEMA, render_context
from course_supporter.homework import composition_measure
from course_supporter.homework import explanation_measure as measure
from course_supporter.homework.composition_input import CompositionInput
from course_supporter.homework.path_config import ModelStage, load_path_config
from course_supporter.homework.path_stages import _execution
from course_supporter.homework.verdict_explanation import (
    ExampleLimits,
    PreviousRemark,
    read_explanation,
)
from course_supporter.llm.error_categories import ErrorCategory
from course_supporter.llm.ladder_config import LadderConfig, load_ladder_config
from course_supporter.llm.prompt_loader_md import load_prompt
from course_supporter.llm.providers.base import LLMProvider
from course_supporter.llm.registry import ModelRegistryConfig, load_registry
from course_supporter.llm.schemas import LLMRequest, LLMResponse, SchemaMode
from course_supporter.llm.stage_router import StageRouter

_REPO_ROOT = Path(__file__).resolve().parents[3]
_GUIDE = "Методичка\n\nНе вимагайте type hints: їх ще не вчили."
_RECORD = (
    _REPO_ROOT / "tests" / "fixtures" / "review_explanation" / "recorded_input.json"
)


@pytest.fixture(scope="module")
def record() -> dict[str, Any]:
    return cast("dict[str, Any]", json.loads(_RECORD.read_text(encoding="utf-8")))


@pytest.fixture(scope="module")
def stage() -> ModelStage:
    config = load_path_config(_REPO_ROOT / "config" / "submission_paths.yaml")
    found = config.stages[measure.STAGE_NAME]
    assert isinstance(found, ModelStage)
    return found


@pytest.fixture(scope="module")
def registry() -> ModelRegistryConfig:
    return load_registry(_REPO_ROOT / "config" / "external_services.yaml")


class _Provider(LLMProvider):
    """A provider double: answers in turn, counts what it is asked."""

    def __init__(self, *responses: LLMResponse | Exception) -> None:
        super().__init__()
        self.provider_name = "dashscope"
        self._responses = list(responses)
        self.requests: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        answer = self._responses.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def classify_error(self, exc: Exception) -> ErrorCategory:
        return ErrorCategory.INFRASTRUCTURE


def _answer(*, passed: bool, remarks: tuple[str, ...]) -> str:
    return json.dumps(
        {
            "passed": passed,
            "why": "Функцію написано чисто; тестів поки замало.",
            "remarks": [
                {
                    "id": cid,
                    "what": "Зараз цього в роботі немає.",
                    "why": "Без цього розв'язок не перевірено.",
                    "todo": "Додайте перевірку у файлі тестів.",
                    "links": [],
                }
                for cid in remarks
            ],
            "mentor_voice": None,
        },
        ensure_ascii=False,
    )


def _response(content: str, **usage: Any) -> LLMResponse:
    return LLMResponse(
        content=content, provider="dashscope", model_id="qwen3.7-max", **usage
    )


class TestTheRecord:
    def test_it_reads_back_to_the_agents_input_and_out_again(
        self, record: dict[str, Any]
    ) -> None:
        shown = measure.input_of(record)

        assert shown.facts.unmet == ("c2", "c3", "c4")
        assert shown.facts.passed is False
        assert (
            measure.record_of(
                shown,
                submission_id=record["submission_id"],
                provenance=record["provenance"],
            )
            == record
        )

    def test_the_limits_are_counted_from_the_criteria_as_the_stage_counts(
        self, record: dict[str, Any]
    ) -> None:
        """Task 13: four criteria — 2 for the review, 1 for an answer."""
        shown = measure.input_of(record)

        assert shown.example_limits == ExampleLimits(review=2, reply=1)
        assert shown.previous_remarks == {}

    def test_the_remarks_made_before_are_kept_and_read_back(
        self, record: dict[str, Any]
    ) -> None:
        remark = PreviousRemark(what="Тестів немає.", why="Не перевірено.", todo="Т")
        with_remark = measure.record_of(
            replace(measure.input_of(record), previous_remarks={"c4": remark}),
            submission_id=record["submission_id"],
            provenance=record["provenance"],
        )

        assert with_remark["input"]["previous_remarks"] == {
            "c4": {"what": "Тестів немає.", "why": "Не перевірено.", "todo": "Т"}
        }
        assert measure.input_of(with_remark).previous_remarks == {"c4": remark}

    def test_a_prompt_before_task_13_reads_neither(
        self, record: dict[str, Any]
    ) -> None:
        remark = PreviousRemark(what="w", why="y", todo="t")
        shown = replace(measure.input_of(record), previous_remarks={"c4": remark})

        v3 = measure.as_prompt_reads(shown, "prompts/review_explanation/v3.md")
        v4 = measure.as_prompt_reads(shown, "prompts/review_explanation/v4.md")

        assert (v3.example_limits, v3.previous_remarks) == (None, {})
        assert v4 == replace(shown, work_changes=None)

    def test_the_rungs_are_kept_and_read_back(self, record: dict[str, Any]) -> None:
        """Task 12b: only when there are some — a record without them is as
        it was."""
        shown = measure.input_of(record)
        assert shown.hint_rungs == {}
        assert "hint_rungs" not in measure.record_of(shown)["input"]
        with_rungs = measure.record_of(
            replace(shown, hint_rungs={"c2": 1, "c4": 3}),
            submission_id=record["submission_id"],
            provenance=record["provenance"],
        )

        assert with_rungs["input"]["hint_rungs"] == {"c2": 1, "c4": 3}
        assert measure.input_of(with_rungs).hint_rungs == {"c2": 1, "c4": 3}

    def test_the_changes_of_the_work_are_kept_and_read_back(
        self, record: dict[str, Any]
    ) -> None:
        """Task 13b, step 2: only when there are some — a record without them
        reads as the empty list v6 is shown on a first attempt."""
        shown = measure.input_of(record)
        assert shown.work_changes == ()
        assert "work_changes" not in measure.record_of(shown)["input"]
        lines = ("removed: w.md :: Задача 3", "changed: w.md :: Задача 2")
        with_changes = measure.record_of(
            replace(shown, work_changes=lines),
            submission_id=record["submission_id"],
            provenance=record["provenance"],
        )

        assert with_changes["input"]["work_changes"] == list(lines)
        assert measure.input_of(with_changes).work_changes == lines

    def test_a_prompt_before_task_12b_reads_no_rung(
        self, record: dict[str, Any]
    ) -> None:
        shown = replace(measure.input_of(record), hint_rungs={"c4": 3})

        v3 = measure.as_prompt_reads(shown, "prompts/review_explanation/v3.md")
        v4 = measure.as_prompt_reads(shown, "prompts/review_explanation/v4.md")
        v5 = measure.as_prompt_reads(shown, "prompts/review_explanation/v5.md")

        assert v3.hint_rungs == v4.hint_rungs == {}
        assert v4.example_limits == shown.example_limits
        assert v5 == replace(shown, work_changes=None)

    @pytest.mark.parametrize(
        ("prompt", "reads_the_list"),
        [
            ("v5.md", False),
            ("v5_with_replies.md", False),
            ("v6.md", True),
            ("v6_with_replies.md", True),
            ("v7_with_replies.md", True),
        ],
    )
    def test_only_a_prompt_of_task_13b_reads_the_changed_blocks(
        self, record: dict[str, Any], prompt: str, reads_the_list: bool
    ) -> None:
        lines = ("changed: w.md :: Задача 2",)
        shown = replace(measure.input_of(record), hint_rungs={"c4": 3})
        shown = replace(shown, work_changes=lines)

        read = measure.as_prompt_reads(shown, f"prompts/review_explanation/{prompt}")

        assert read.work_changes == (lines if reads_the_list else None)
        assert read.hint_rungs == {"c4": 3}, "every one of them reads the rungs"

    def test_the_guide_is_kept_and_read_back(self, record: dict[str, Any]) -> None:
        """M-66: a record without the key reads as a section without a guide."""
        shown = replace(measure.input_of(record), author_guide=_GUIDE)

        assert "author_guide" not in record["input"]
        assert measure.input_of(measure.record_of(shown)) == shown
        assert measure.input_of(record).author_guide == ""

    def test_another_format_is_refused(self, record: dict[str, Any]) -> None:
        with pytest.raises(ValueError, match="not a recorded explanation input"):
            measure.input_of({**record, "format": "something/else"})


class TestTheFirstRung:
    def test_it_is_the_paths_own_cut_to_its_first_rung(self, stage: ModelStage) -> None:
        """The translation agrees with the path's (``path_stages._execution``)."""
        context = SimpleNamespace(stage=stage, stage_name=measure.STAGE_NAME)
        path = _execution(context)  # type: ignore[arg-type]

        own = measure.first_rung(stage, path.stage.prompt_ref)

        assert own.ladder == path.stage.ladder[:1]
        assert own.model_dump(exclude={"ladder"}) == path.stage.model_dump(
            exclude={"ladder"}
        )


class TestRenderedWithoutTheNetwork:
    """Lock e: both prompts, rendered from the record, nothing sent."""

    async def test_each_prompt_renders_its_own_system_and_its_stages_user(
        self, record: dict[str, Any], stage: ModelStage, registry: ModelRegistryConfig
    ) -> None:
        # As a record written since task 13b keeps them: c2 on the second
        # rung, one block of the work changed.
        shown = replace(
            measure.input_of(record),
            hint_rungs={"c2": 2},
            work_changes=("changed: solution.py :: fibonacci",),
            author_guide=_GUIDE,
        )

        sent = [
            await measure.send_once(
                shown,
                ref,
                stage=stage,
                registry=registry,
                provider=None,
                prompt_base_path=_REPO_ROOT,
            )
            for ref in measure.PROMPT_REFS
        ]

        for item in sent:
            assert item.request is not None
            assert item.response is None  # captured, never sent
            rendered = load_prompt(item.prompt_ref, base_path=_REPO_ROOT).render(
                **render_context(measure.as_prompt_reads(shown, item.prompt_ref))
            )
            assert item.request.system_prompt == rendered.system
            assert item.request.prompt == rendered.user
            # As the stage sends it: the first rung, its pin, the schema.
            assert (item.provider, item.request.model) == ("dashscope", "qwen3.7-max")
            assert item.request.max_tokens == 8192
            assert item.request.expects_json is True
            assert item.request.response_schema == RESPONSE_SCHEMA
            assert item.request.schema_mode is SchemaMode.STRICT
        assert measure.PROMPT_REFS == (
            "prompts/review_explanation/v6.md",
            "prompts/review_explanation/v7.md",
        )
        v6, v7 = sent
        assert v6.request is not None
        assert v7.request is not None
        assert "### The author's guide\n" in (v7.request.system_prompt or "")
        assert "author_guide" not in (v6.request.system_prompt or "")
        assert "**Ukrainian**" in (v7.request.system_prompt or "")
        assert v6.request_hash != v7.request_hash
        # v6's user message is its stage's, without the guide; v7's shows it.
        assert not measure.same_user_message(sent)
        slot = f"\n<author_guide>\n{_GUIDE}\n</author_guide>"
        assert v7.request.prompt.replace(slot, "", 1) == v6.request.prompt
        assert slot in v7.request.prompt
        # Both show the rung (task 12b) and the limit of examples (task 13).
        for request in (v6.request, v7.request):
            assert request.prompt.count('"hint_rung": 2, "id": "c2"') == 1
            assert '"example_limit": 2' in request.prompt
        # The work and the course links went in whole.
        assert shown.submission_text in v7.request.prompt
        assert "Тестування з pytest" in v7.request.prompt


class TestOneCallPerPrompt:
    async def _measured(
        self,
        record: dict[str, Any],
        stage: ModelStage,
        registry: ModelRegistryConfig,
        provider: _Provider,
    ) -> measure.Measured:
        shown = measure.input_of(record)
        sent = await measure.send_once(
            shown,
            measure.PROMPT_REFS[1],
            stage=stage,
            registry=registry,
            provider=provider,
            prompt_base_path=_REPO_ROOT,
        )
        return measure.measured(
            sent, partial(read_explanation, facts=shown.facts), registry=registry
        )

    async def test_an_answer_is_priced_by_the_registry_and_checked(
        self, record: dict[str, Any], stage: ModelStage, registry: ModelRegistryConfig
    ) -> None:
        provider = _Provider(
            _response(
                _answer(passed=False, remarks=("c2", "c3", "c4")),
                tokens_in=10_000,
                tokens_out=1_000,
            )
        )

        result = await self._measured(record, stage, registry, provider)

        assert len(provider.requests) == 1
        assert result.check == "agrees"
        assert (result.label, result.tokens_in, result.tokens_out) == (
            "v7",
            10_000,
            1_000,
        )
        prices = registry.models["qwen3.7-max"].prices
        assert prices.in_per_1k is not None
        assert prices.out_per_1k is not None
        expected = (10_000 * prices.in_per_1k + 1_000 * prices.out_per_1k) / 1000
        assert result.cost_usd is not None
        assert float(result.cost_usd) == pytest.approx(float(expected), abs=1e-6)
        assert result.cost_kind == "exact"

    async def test_an_answer_against_the_facts_is_kept_and_not_retried(
        self, record: dict[str, Any], stage: ModelStage, registry: ModelRegistryConfig
    ) -> None:
        provider = _Provider(
            _response(_answer(passed=True, remarks=("c2", "c3", "c4")))
        )

        result = await self._measured(record, stage, registry, provider)

        assert len(provider.requests) == 1
        assert result.check.startswith("refused: ")
        assert result.content is not None

    async def test_a_failed_call_is_one_call_and_says_why(
        self, record: dict[str, Any], stage: ModelStage, registry: ModelRegistryConfig
    ) -> None:
        provider = _Provider(TimeoutError("timed out"))

        result = await self._measured(record, stage, registry, provider)

        assert len(provider.requests) == 1
        assert result.content is None
        assert result.check == "no answer"
        assert result.failure is not None


class TestTheOutput:
    def test_the_answers_and_the_summary_are_written(
        self, tmp_path: Path, record: dict[str, Any]
    ) -> None:
        def result(label: str, content: str | None, cost: str | None) -> Any:
            return measure.Measured(
                label=label,
                prompt_ref=f"prompts/review_explanation/{label}.md",
                provider="dashscope",
                model="qwen3.7-max",
                request_hash="h",
                content=content,
                failure=None,
                tokens_in=1,
                tokens_in_cached=None,
                tokens_out=1,
                tokens_reasoning=None,
                finish_reason="stop",
                latency_ms=1,
                cost_usd=None if cost is None else Decimal(cost),
                cost_kind="exact",
                tariff_window="flat",
                check="agrees",
            )

        summary = measure.write_measurement(
            tmp_path,
            [result("v2", '{"a": "б"}', "0.01"), result("v3", "not json", "0.02")],
            record=record,
            same_user=True,
        )

        assert json.loads((tmp_path / "v2.answer.json").read_text("utf-8")) == {
            "a": "б"
        }
        assert (tmp_path / "v3.answer.txt").read_text("utf-8") == "not json"
        written = json.loads(summary.read_text("utf-8"))
        assert written["format"] == measure.SUMMARY_FORMAT
        assert written["user_message_identical"] is True
        assert written["cost_usd_total"] == "0.03"
        assert [c["label"] for c in written["calls"]] == ["v2", "v3"]
        assert written["provenance"] == record["provenance"]


class TestTheScriptsDryRun:
    @pytest.mark.parametrize(
        "guide", ["", _GUIDE], ids=["a-record-without-a-guide", "a-record-with-one"]
    )
    async def test_it_calls_nothing_and_says_whether_the_user_messages_are_the_same(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        record: dict[str, Any],
        guide: str,
    ) -> None:
        def no_providers(*_args: Any) -> None:
            raise AssertionError("a dry run builds no provider")

        monkeypatch.setattr(
            measure_explanation_prompt, "create_providers", no_providers
        )
        recorded = tmp_path / "record.json"
        recorded.write_text(
            json.dumps(
                measure.record_of(
                    replace(
                        measure.input_of(record),
                        hint_rungs={"c4": 3},
                        author_guide=guide,
                    ),
                    submission_id=record["submission_id"],
                    provenance=record["provenance"],
                ),
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        monkeypatch.chdir(_REPO_ROOT)
        args = measure_explanation_prompt._arguments([str(recorded), "--dry-run"])

        code = await measure_explanation_prompt._main(args)

        out = capsys.readouterr().out
        assert code == 0
        # v7 shows the guide, v6 has no slot for it; without one v7 is v6.
        assert f"user messages identical: {not guide}" in out
        for ref in measure.PROMPT_REFS:
            assert f"{ref}: dashscope/qwen3.7-max" in out


class TestTheScriptShowsTheFaultsOfTheTexts:
    """M-66: what the stage would ask the texts again for, answer by answer."""

    async def test_on_the_screen_with_the_fragment_in_the_summary_by_number(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        record: dict[str, Any],
    ) -> None:
        line = 'if ref in ("S", "W")'
        path = tmp_path / "record.json"
        shown = replace(measure.input_of(record), author_guide=f"Готове: `{line}`")
        recorded = measure.record_of(
            shown, submission_id=record["submission_id"], provenance={}
        )
        path.write_text(json.dumps(recorded), encoding="utf-8")
        clean = _answer(passed=False, remarks=("c2", "c3", "c4"))
        faulty = clean.replace(
            "Без цього розв'язок не перевірено.", json.dumps(f"直到 {line}")[1:-1]
        )
        providers = {"dashscope": _Provider(_response(clean), _response(faulty))}
        monkeypatch.setattr(
            measure_explanation_prompt, "create_providers", lambda _settings: providers
        )
        monkeypatch.chdir(_REPO_ROOT)
        args = measure_explanation_prompt._arguments(
            [str(path), "--out", str(tmp_path)]
        )

        assert await measure_explanation_prompt._main(args) == 0

        out = capsys.readouterr().out
        assert out.count(f"  guide_code in remarks[c2].why: {line}\n") == 1
        assert out.count("  foreign_letters in remarks[c4].why: 直到\n") == 1
        written = (tmp_path / "summary.json").read_text(encoding="utf-8")
        assert [
            (c["label"], c["check"], c["text_faults"])
            for c in json.loads(written)["calls"]
        ] == [
            ("v6", "agrees", {}),
            ("v7", "agrees", {"guide_code": 3, "foreign_letters": 3}),
        ]
        assert "ref in" not in written


_COMPOSITION = CompositionInput(
    task_title="Числа Фібоначчі",
    task_description="Рекурсія",
    task_text="Напишіть функцію fibonacci(n).",
    task_type="task",
    language="Ukrainian",
    node_description="Рекурсія в Python.",
    node_concepts=("Recursion",),
    root_concepts=(),
    author_guide=_GUIDE,
    learning_objectives=("писати рекурсію",),
    success_criteria=(),
    common_mistakes=("немає базового випадку",),
)
_LIST = json.dumps(
    {
        "criteria": [
            {
                "text": "Є базовий випадок",
                "evidence": "fibonacci(0) повертає 0",
                "weight": "must",
                "check_method": "model_verdict",
                "concepts": [],
                "mandatory_points": [],
                "scope": "place",
            }
        ],
        "contradictions": [],
    },
    ensure_ascii=False,
)


class TestTheComposition:
    """The other stage of M-66, measured from the same record."""

    @pytest.fixture()
    def recorded(self, record: dict[str, Any]) -> dict[str, Any]:
        whole = {**record, "composition": asdict(_COMPOSITION)}
        return cast("dict[str, Any]", json.loads(json.dumps(whole)))

    def test_the_record_reads_back_to_the_input(
        self, record: dict[str, Any], recorded: dict[str, Any]
    ) -> None:
        assert composition_measure.composition_of(recorded) == _COMPOSITION
        with pytest.raises(ValueError, match="record it again"):
            composition_measure.composition_of(record)

    async def test_the_request_is_the_agents_own(
        self, registry: ModelRegistryConfig
    ) -> None:
        stage = load_ladder_config(_REPO_ROOT / "config").get_stage(
            composition_measure.STAGE_NAME
        )
        provider = _Provider(_response(_LIST))
        router = StageRouter(
            LadderConfig(), {stage.ladder[0].provider: provider}, registry=registry
        )
        await CriteriaDecomposerAgent(router, stage=stage).compose(
            **asdict(_COMPOSITION)
        )

        v4, v5 = [
            await composition_measure.send_once(
                _COMPOSITION, ref, stage=stage, registry=registry, provider=None
            )
            for ref in composition_measure.PROMPT_REFS
        ]

        assert [v5.request] == provider.requests
        assert v5.prompt_ref == stage.prompt_ref
        assert v4.request is not None
        assert _GUIDE not in v4.request.prompt
        assert "немає базового випадку" not in v4.request.prompt

    async def test_the_script_measures_it_from_the_same_record(
        self,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        recorded: dict[str, Any],
    ) -> None:
        path = tmp_path / "record.json"
        path.write_text(json.dumps(recorded), encoding="utf-8")
        providers = {"deepseek_thinking": _Provider(*[_response(_LIST)] * 2)}
        monkeypatch.setattr(
            measure_explanation_prompt, "create_providers", lambda _settings: providers
        )
        monkeypatch.chdir(_REPO_ROOT)
        args = measure_explanation_prompt._arguments(
            [str(path), "--stage", "criteria_decomposition", "--out", str(tmp_path)]
        )

        assert await measure_explanation_prompt._main(args) == 0

        summary = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
        assert [(c["label"], c["check"]) for c in summary["calls"]] == [
            ("v4", "agrees"),
            ("v5", "agrees"),
        ]
        assert (tmp_path / "v5.answer.json").is_file()
