"""The answer to one reply given at once: its form and its text (M-74).

Through the real router over the shipped stage; only the two providers are
fakes. What is a fault of the text is held by ``test_explanation_text.py``;
here — that an answer has the form the job needs, that a fault is asked again
once and an answer is never lost for it, and what the model is shown.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from course_supporter.agents.reply_answerer import (
    MAX_ANSWER_CHARS,
    Answered,
    ReplyAnswererAgent,
    ReplyAnswerInput,
    ReviewWords,
    read_answer,
)
from course_supporter.criteria_kinds import VerdictValue
from course_supporter.homework.path_config import load_path_config
from course_supporter.homework.reply_answering import _execution
from course_supporter.homework.student_replies import (
    AnswerWay,
    RepliesView,
    ShownAsk,
    ShownEntry,
    ShownThread,
)
from course_supporter.homework.verdict_explanation import (
    CriterionFacts,
    JudgedItem,
    PreviousRemark,
)
from course_supporter.llm.error_categories import (
    LadderExhaustedError,
    StructuralRetryError,
)
from course_supporter.llm.ladder_config import LadderConfig
from course_supporter.llm.registry import load_registry
from course_supporter.llm.stage_router import StageRouter
from course_supporter.remark_kinds import CommentAuthor, CommentKind, CommentTopic
from tests.unit.test_agents.test_review_explainer_texts import (
    _CRITERION,
    _provider,
    _sent,
)
from tests.unit.test_homework.test_explanation_text import GUIDE, THE_THREE

_REPO_ROOT = Path(__file__).resolve().parents[3]
_PATHS = load_path_config(_REPO_ROOT / "config" / "submission_paths.yaml")
_CLEAN = "Знак залежить від півкулі: перевір другу літеру."
_ASKS = "А хіба знак тут потрібен?"


def _view(entry: ShownEntry, how: AnswerWay = AnswerWay.ANSWER) -> RepliesView:
    return RepliesView(
        threads=(ShownThread(item="c1", entries=(entry,)),),
        to_answer=(ShownAsk(id="r1", how=how, item="c1"),),
    )


_QUESTION = ShownEntry(
    id="r1",
    author=CommentAuthor.STUDENT,
    kind=CommentKind.QUESTION,
    in_reply_to=None,
    topic=CommentTopic.ON_TOPIC,
    text=_ASKS,
)
_SHOWN = ReplyAnswerInput(
    task_title="Координати",
    task_description="Знімки.",
    task_text="Прочитай координати знімка.",
    author_guide=GUIDE,
    submission_text="--- solution.py ---\nprint(ref)\n",
    criteria=(
        CriterionFacts(
            _CRITERION,
            VerdictValue.NOT_MET,
            JudgedItem(id="c1", verdict=VerdictValue.NOT_MET, missing="Знаку немає."),
            (),
        ),
    ),
    about="c1",
    remark=PreviousRemark(
        what="Напрямок не враховано.", why="Інша півкуля.", todo="Зміни знак."
    ),
    review=None,
    hint_rung=1,
    example_limit=1,
    conversation=_view(_QUESTION),
    language="Ukrainian",
)
_ABOUT_THE_WORK = replace(
    _SHOWN,
    about=None,
    remark=None,
    hint_rung=None,
    review=ReviewWords(why="Бракує знака.", mentor_voice=None),
)


def _answer(text: str = _CLEAN, **changes: Any) -> str:
    said: dict[str, Any] = {"answer": text, "remark_was_wrong": False}
    return json.dumps(said | changes, ensure_ascii=False)


async def _ask(first: Any, second: Any, shown: ReplyAnswerInput = _SHOWN) -> Answered:
    router = StageRouter(
        LadderConfig(),
        {"deepseek": first, "dashscope": second},
        registry=load_registry(_REPO_ROOT / "config" / "external_services.yaml"),
        prompt_base_path=_REPO_ROOT,
    )
    return await ReplyAnswererAgent(router).answer(shown, execution=_execution(_PATHS))


class TestTheForm:
    def test_an_answer_under_a_remark_says_whether_it_was_wrong(self) -> None:
        said = read_answer(_answer(remark_was_wrong=True), has_remark=True)
        assert (said.answer, said.remark_was_wrong) == (_CLEAN, True)

    def test_left_out_it_is_asked_again_under_a_remark_alone(self) -> None:
        """It must not be lost where a remark can be wrong."""
        without = json.dumps({"answer": _CLEAN})
        with pytest.raises(StructuralRetryError, match="remark_was_wrong"):
            read_answer(without, has_remark=True)
        assert read_answer(without, has_remark=False).remark_was_wrong is False

    @pytest.mark.parametrize(
        ("content", "why"),
        [
            ("Знак залежить від півкулі.", "not the required JSON"),
            (_answer("  \n"), "empty"),
            (_answer("а" * (MAX_ANSWER_CHARS + 1)), "more briefly"),
            (_answer(score=100), "score"),
        ],
        ids=["no-json", "blank", "too-long", "a-field-of-its-own"],
    )
    def test_anything_else_is_refused_without_its_words(
        self, content: str, why: str
    ) -> None:
        with pytest.raises(StructuralRetryError, match=why) as refused:
            read_answer(content, has_remark=True)
        assert "півкулі" not in str(refused.value)

    def test_the_longest_answer_is_kept(self) -> None:
        text = "а" * MAX_ANSWER_CHARS
        assert read_answer(_answer(text), has_remark=True).answer == text


class TestTheText:
    @pytest.mark.parametrize("line", THE_THREE)
    async def test_a_line_of_the_guide_is_asked_again_once(self, line: str) -> None:
        cheap, dear = _provider(_answer(f"Пиши `{line}`."), _answer()), _provider()

        answered = await _ask(cheap, dear)

        assert answered.answer == _CLEAN
        dear.complete.assert_not_awaited()
        hint = _sent(cheap, 1).removeprefix(_sent(cheap, 0))
        assert "say it in words" in hint

    async def test_letters_of_another_script_too(self) -> None:
        cheap = _provider(_answer("Перевір знак,直到 він зміниться."), _answer())
        assert (await _ask(cheap, _provider())).answer == _CLEAN

    async def test_the_second_answer_stands_as_it_is(self) -> None:
        faulty = f"Пиши `{THE_THREE[0]}`."
        cheap = _provider(_answer(faulty), _answer(faulty))
        assert (await _ask(cheap, _provider())).answer == faulty
        assert cheap.complete.await_count == 2

    async def test_an_answer_refused_for_its_text_is_not_lost(self) -> None:
        """Nothing after it came to an answer: it is the one that stands."""
        faulty = f"Пиши `{THE_THREE[0]}`."
        cheap = _provider(_answer(faulty, remark_was_wrong=True), TimeoutError("x"))
        dear = _provider(TimeoutError("x"))
        answered = await _ask(cheap, dear)
        assert (answered.answer, answered.remark_was_wrong) == (faulty, True)

    async def test_no_answer_of_the_form_is_no_answer(self) -> None:
        with pytest.raises(LadderExhaustedError):
            await _ask(_provider(TimeoutError("x")), _provider(TimeoutError("x")))

    async def test_the_dearer_model_answers_when_the_cheap_one_cannot(self) -> None:
        answered = await _ask(_provider(TimeoutError("x")), _provider(_answer()))
        assert (answered.answer, answered.model) == (_CLEAN, "qwen3.7-max")


class TestWhatIsShown:
    async def test_the_remark_the_work_and_the_question(self) -> None:
        cheap = _provider(_answer())
        await _ask(cheap, _provider())
        sent = _sent(cheap, 0)
        for shown in (_ASKS, "print(ref)", "Напрямок не враховано.", "Напрямок"):
            assert shown in sent

    async def test_without_a_remark_no_remark_was_wrong(self) -> None:
        cheap = _provider(_answer(remark_was_wrong=True))
        answered = await _ask(cheap, _provider(), _ABOUT_THE_WORK)
        assert answered.remark_was_wrong is False
        assert "Бракує знака." in _sent(cheap, 0)

    def test_one_reply_is_answered(self) -> None:
        asks = _SHOWN.conversation.to_answer
        with pytest.raises(ValueError, match="one reply"):
            replace(
                _SHOWN,
                conversation=replace(_SHOWN.conversation, to_answer=(*asks, *asks)),
            )
