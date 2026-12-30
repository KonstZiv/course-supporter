"""The texts of an explanation are asked for again once, and never lost (M-66).

Through the real router over the shipped stages; only the two providers are
fakes. What is a fault is held by ``test_explanation_text.py``; here — what is
done about one:

* the first answer with a fault is refused and asked for again on the same rung,
  with the places and the fragments in the hint;
* later answers are held to the facts alone, as strictly as ever: one that
  agrees is kept, a fault left in it is a WARNING;
* when none comes, whatever stopped the run, the first answer is kept and the
  model it names is the one that gave it;
* no log holds the guide or the review's text.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from structlog.testing import capture_logs

from course_supporter.agents.review_explainer import (
    Explained,
    ExplainedWithReplies,
    ExplanationInput,
    ReviewExplainerAgent,
    ShownLink,
)
from course_supporter.criteria_kinds import VerdictValue
from course_supporter.homework.criteria_form import Criterion
from course_supporter.homework.path_config import ModelStage, load_path_config
from course_supporter.homework.path_stages import (
    REVIEW_EXPLANATION,
    REVIEW_EXPLANATION_WITH_REPLIES,
    _execution,
)
from course_supporter.homework.student_replies import (
    AnswerWay,
    RepliesView,
    ShownAsk,
)
from course_supporter.homework.verdict_explanation import (
    CriterionFacts,
    ExplanationFacts,
    JudgedItem,
)
from course_supporter.llm.error_categories import ErrorCategory, LadderExhaustedError
from course_supporter.llm.ladder_config import LadderConfig
from course_supporter.llm.providers.base import LLMProvider
from course_supporter.llm.registry import load_registry
from course_supporter.llm.schemas import LLMRequest, LLMResponse
from course_supporter.llm.stage_router import StageRouter
from tests.unit.test_homework.test_explanation_text import GUIDE, THE_THREE

_REPO_ROOT = Path(__file__).resolve().parents[3]
_PATHS = load_path_config(_REPO_ROOT / "config" / "submission_paths.yaml")
_FOREIGN = "Програма продовжувала запитувати коди,直到 користувач не введе порожній."
_CLEAN = "Робота ще не зарахована: перевір напрямок."
_CRITERION = Criterion.model_validate(
    {
        "id": "c1",
        "text": "Напрямок враховано",
        "evidence": "Знак залежить від напрямку",
        "weight": "must",
        "check_method": "model_verdict",
        "soft_descent": False,
        "concepts": [],
        "mandatory_points": [],
    }
)
_SHOWN = ExplanationInput(
    task_title="Координати",
    task_description="Знімки.",
    task_text="Прочитай координати знімка.",
    facts=ExplanationFacts(
        passed=False,
        score=0,
        criteria=(
            CriterionFacts(
                _CRITERION,
                VerdictValue.NOT_MET,
                JudgedItem(
                    id="c1", verdict=VerdictValue.NOT_MET, missing="Знаку немає."
                ),
                (),
            ),
        ),
    ),
    submission_text="--- solution.py ---\nprint(ref)\n",
    language="Ukrainian",
    course_links={"c1": ()},
    work_changes=(),
    author_guide=GUIDE,
)
_REPLIES = RepliesView(
    threads=(), to_answer=(ShownAsk(id="r1", how=AnswerWay.ANSWER, item="c1"),)
)


def _answer(why: str = _CLEAN, *, passed: bool = False, **changes: Any) -> str:
    remark = {
        "id": "c1",
        "what": "Напрямок не враховано.",
        "why": "Точка опиниться в іншій півкулі.",
        "todo": "Зроби знак від'ємним для півдня й заходу.",
        "links": [],
    }
    answer = {
        "passed": passed,
        "why": why,
        "remarks": [remark],
        "mentor_voice": None,
    }
    return json.dumps(answer | changes, ensure_ascii=False)


def _provider(*answers: str | Exception) -> Any:
    provider = AsyncMock(spec=LLMProvider)
    provider.enabled = True
    provider.complete = AsyncMock(
        side_effect=[
            answer
            if isinstance(answer, Exception)
            else LLMResponse(content=answer, provider="p", model_id="m")
            for answer in answers
        ]
    )
    provider.classify_error = lambda _exc: ErrorCategory.SEMANTIC
    return provider


async def _explain(
    qwen: Any,
    deepseek: Any,
    shown: ExplanationInput = _SHOWN,
    *,
    ceiling_usd: float | None = None,
    session_factory: Any = None,
) -> tuple[Explained | ExplainedWithReplies, list[dict[str, Any]]]:
    """The explanation, and the events of the check of its texts and facts."""
    name = REVIEW_EXPLANATION if not shown.replies else REVIEW_EXPLANATION_WITH_REPLIES
    stage = _PATHS.stages[name]
    assert isinstance(stage, ModelStage)
    execution = _execution(cast("Any", SimpleNamespace(stage=stage, stage_name=name)))
    if ceiling_usd is not None:
        execution = replace(execution, money_ceiling_usd=ceiling_usd)
    router = StageRouter(
        LadderConfig(),
        {"dashscope": qwen, "deepseek": deepseek},
        registry=load_registry(_REPO_ROOT / "config" / "external_services.yaml"),
        session_factory=session_factory,
        prompt_base_path=_REPO_ROOT,
    )
    agent = ReviewExplainerAgent(router)
    with capture_logs() as logs:
        explained = await (
            agent.explain_with_replies if shown.replies else agent.explain
        )(shown, execution=execution)
    whole = json.dumps(logs, ensure_ascii=False, default=str)
    for secret in (*THE_THREE, "直到", "Готовий рядок", "Напрямок не враховано"):
        assert json.dumps(secret, ensure_ascii=False)[1:-1] not in whole
        assert secret not in whole
    return explained, [dict(e) for e in logs if e["event"].startswith("review_")]


def _sent(provider: Any, number: int) -> str:
    request: LLMRequest = provider.complete.await_args_list[number].args[0]
    return request.prompt


def _refused(**counts: int) -> dict[str, Any]:
    return {
        "event": "review_explanation_answer_refused",
        "log_level": "warning",
        "text_faults": counts,
    }


def _kept(ended_by: str | None, **counts: int) -> dict[str, Any]:
    return {
        "event": "review_text_kept_with_faults",
        "log_level": "warning",
        "text_faults": counts,
        "ended_by": ended_by,
    }


_FAULTY = pytest.mark.parametrize(
    ("why", "kind", "todo", "fragment"),
    [
        *(
            pytest.param(f"Пиши `{line}`.", "guide_code", "say it in words", line)
            for line in THE_THREE
        ),
        pytest.param(_FOREIGN, "foreign_letters", "write it in Ukrainian", "直到"),
    ],
    ids=["a-condition", "a-lookup", "a-call", "foreign-letters"],
)


class TestAFaultIsAskedAgainOnce:
    @_FAULTY
    async def test_the_same_rung_is_told_the_place_and_the_fragment(
        self, why: str, kind: str, todo: str, fragment: str
    ) -> None:
        qwen, deepseek = _provider(_answer(why), _answer()), _provider()

        explained, events = await _explain(qwen, deepseek)

        assert explained.answer.why == _CLEAN
        deepseek.complete.assert_not_awaited()
        hint = _sent(qwen, 1).removeprefix(_sent(qwen, 0))
        assert "why " in hint
        assert todo in hint
        assert json.dumps(fragment, ensure_ascii=False) in hint
        assert events == [_refused(**{kind: 1})]

    @_FAULTY
    async def test_the_second_is_kept_as_it_is_with_a_warning(
        self, why: str, kind: str, todo: str, fragment: str
    ) -> None:
        qwen, deepseek = _provider(_answer(why), _answer(why)), _provider()

        explained, events = await _explain(qwen, deepseek)

        assert explained.answer.why == why
        assert qwen.complete.await_count == 2
        deepseek.complete.assert_not_awaited()
        assert events == [_refused(**{kind: 1}), _kept(None, **{kind: 1})]

    async def test_with_replies_an_answer_to_a_reply_is_looked_at_too(self) -> None:
        def answer(text: str) -> str:
            return _answer(replies=[{"comment_id": "r1", "answer": text}])

        qwen = _provider(answer(f"Ось: `{THE_THREE[0]}`"), answer("Перевір знак."))
        shown = replace(_SHOWN, replies=_REPLIES)

        explained, events = await _explain(qwen, _provider(), shown)

        assert isinstance(explained, ExplainedWithReplies)
        assert explained.answer.replies[0].answer == "Перевір знак."
        assert "replies[r1].answer" in _sent(qwen, 1)
        assert events == [_refused(guide_code=1)]


class TestTheFirstAnswerIsNotLost:
    WHY = f"Пиши `{THE_THREE[0]}`."

    @pytest.mark.parametrize(
        ("rest_of_qwen", "of_deepseek"),
        [
            pytest.param(
                (RuntimeError("down"),), (RuntimeError("down"),), id="the-providers"
            ),
            pytest.param(
                (_answer(passed=True),),
                (_answer(passed=True), _answer(passed=True)),
                id="the-facts-on-every-rung",
            ),
        ],
    )
    async def test_when_nothing_came_after_it(
        self, rest_of_qwen: tuple[Any, ...], of_deepseek: tuple[Any, ...]
    ) -> None:
        qwen = _provider(_answer(self.WHY), *rest_of_qwen)
        deepseek = _provider(*of_deepseek)

        explained, events = await _explain(qwen, deepseek)

        assert explained.answer.why == self.WHY
        assert (explained.provider, explained.model) == ("dashscope", "qwen3.7-max")
        assert deepseek.complete.await_count == len(of_deepseek)
        assert events[0] == _refused(guide_code=1)
        assert events[-1] == _kept("LadderExhaustedError", guide_code=1)

    async def test_when_the_money_ended_before_the_next_rung(self) -> None:
        """The ceiling lets the first rung alone be called."""
        qwen = _provider(_answer(self.WHY), RuntimeError("down"))
        deepseek = _provider()

        explained, events = await _explain(qwen, deepseek, ceiling_usd=0.052)

        assert explained.answer.why == self.WHY
        deepseek.complete.assert_not_awaited()
        assert events[-1] == _kept("LadderExhaustedError", guide_code=1)

    async def test_it_names_the_rung_that_gave_it(self) -> None:
        qwen = _provider(RuntimeError("down"))
        deepseek = _provider(_answer(self.WHY), RuntimeError("down"))

        explained, _ = await _explain(qwen, deepseek)

        assert (explained.provider, explained.model) == ("deepseek", "deepseek-flash")

    async def test_a_later_one_that_agrees_with_the_facts_comes_before_it(self) -> None:
        qwen = _provider(_answer(self.WHY), RuntimeError("down"))

        explained, events = await _explain(qwen, _provider(_answer()))

        assert explained.answer.why == _CLEAN
        assert (explained.provider, explained.model) == ("deepseek", "deepseek-flash")
        assert events == [_refused(guide_code=1)]


class TestTheFactsStayStrict:
    WHY = f"Пиши `{THE_THREE[0]}`."

    async def test_an_answer_wrong_in_both_is_told_both(self) -> None:
        qwen = _provider(_answer(self.WHY, passed=True), _answer())

        explained, events = await _explain(qwen, _provider())

        assert explained.answer.why == _CLEAN
        hint = _sent(qwen, 1).removeprefix(_sent(qwen, 0))
        assert "passed must be false" in hint
        assert json.dumps(THE_THREE[0]) in hint
        (refused,) = events
        assert refused["text_faults"] == {"guide_code": 1}
        assert refused["feedback"].startswith("passed must be false")

    async def test_the_second_against_the_facts_is_refused(self) -> None:
        qwen = _provider(_answer(self.WHY), _answer(self.WHY, passed=True))

        explained, events = await _explain(qwen, _provider(_answer()))

        assert explained.answer.why == _CLEAN
        assert "text_faults" not in events[1]
        assert events[1]["feedback"].startswith("passed must be false")

    async def test_an_answer_wrong_in_both_is_never_kept(self) -> None:
        wrong = _answer(self.WHY, passed=True)

        with pytest.raises(LadderExhaustedError) as exhausted:
            await _explain(_provider(wrong, wrong), _provider(wrong, wrong))

        assert THE_THREE[0] not in str(exhausted.value)


class TestWhatIsNoFaultCostsNothing:
    @pytest.mark.parametrize(
        ("why", "changes"),
        [
            pytest.param(_CLEAN, {}, id="a-guide-and-a-clean-text"),
            pytest.param(_CLEAN, {"author_guide": ""}, id="no-guide"),
            pytest.param("Є `math.radians()`, є `first_name`.", {}, id="names"),
            pytest.param(
                f"Як у завданні: `{THE_THREE[0]}`.",
                {"task_text": f"Приклад: {THE_THREE[0]}"},
                id="code-of-the-assignment",
            ),
            pytest.param(
                f"У тебе `{THE_THREE[1]}`.",
                {"submission_text": f"camera = {THE_THREE[1]}"},
                id="the-students-own-mistake-the-guide-quotes",
            ),
            pytest.param(
                f"У лекції є `{THE_THREE[2]}`.",
                {
                    "course_links": {
                        "c1": (ShownLink("c1.l1", "Лекція", None, THE_THREE[2]),)
                    }
                },
                id="code-of-the-course",
            ),
            pytest.param(
                "Програма друкує «直到».",
                {"submission_text": 'print("直到")'},
                id="characters-of-the-work",
            ),
            pytest.param(
                "还没有通过。", {"language": "Mandarin Chinese"}, id="in-chinese"
            ),
        ],
    )
    async def test_one_call_and_no_event(
        self, why: str, changes: dict[str, Any]
    ) -> None:
        qwen, deepseek = _provider(_answer(why)), _provider()

        explained, events = await _explain(qwen, deepseek, replace(_SHOWN, **changes))

        assert explained.answer.why == why
        assert qwen.complete.await_count == 1
        assert events == []

    async def test_code_of_a_criterion_may_be_repeated(self) -> None:
        criterion = _CRITERION.model_copy(update={"evidence": THE_THREE[0]})
        (fact,) = _SHOWN.facts.criteria
        shown = replace(
            _SHOWN,
            facts=replace(_SHOWN.facts, criteria=(replace(fact, criterion=criterion),)),
        )
        qwen = _provider(_answer(f"Бракує `{THE_THREE[0]}`."))

        _, events = await _explain(qwen, _provider(), shown)

        assert qwen.complete.await_count == 1
        assert events == []
