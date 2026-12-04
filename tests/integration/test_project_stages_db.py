"""A project's own two stages on recorded answers (project chain K4).

``project_criteria_evaluation`` and ``project_review_explanation`` with their
real descriptions from ``config/submission_paths.yaml``, resolved by name as
the path's body resolves them, on what the project's door really reads
(``tests/_helpers/recorded_project.py``) — through the real router over two
fake providers, so the project's own prompts are loaded and rendered as in
production, and the real verdict repository on a live database:

* lock v — a quote of the student's NEW file stands; a quote of the author's
  NEIGHBOR file, or of a line the author left in a changed file, is asked
  about again with its reason (``RepeatReason.QUOTE_FROM_BASE``); a second
  one is "not met" with ``quote_from_base`` — chain K3, through the new stage;
* lock h — the explanation of those verdicts is shown the flag where it
  stands, and an answer that says it in plain words is kept as it was
  written, with none of the check's mechanics;
* chain K5 — a "not met" on a line of the student's file keeps that place,
  and the review built from the rows points its remark to it; a line the
  student's files do not have keeps none and asks nothing again; the text
  types' own stage, handed the very same answer, keeps no place. The
  project's request reads its whole changed file with the author's lines
  marked — or, when the marked text would not fit the project's input
  budget, without a single mark; the text stage's request never has them.

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from course_supporter.criteria_kinds import CriteriaLayer, RepeatReason, VerdictValue
from course_supporter.homework import criteria_evaluation
from course_supporter.homework.criteria_form import Criterion, criteria_to_document
from course_supporter.homework.criteria_list_service import CriteriaInForce
from course_supporter.homework.criteria_verdicts import RepeatItem
from course_supporter.homework.doors import DoorReading
from course_supporter.homework.judged_list import judged_author_musts, judged_layer
from course_supporter.homework.mentor_context import mark_authors_lines
from course_supporter.homework.path_config import (
    PathKey,
    SubmissionState,
    load_path_config,
)
from course_supporter.homework.path_stages import (
    CRITERIA_EVALUATION,
    PROJECT_CRITERIA_EVALUATION,
    PROJECT_REVIEW_EXPLANATION,
    StageContext,
    StageOutcome,
    get_stage_executor,
)
from course_supporter.homework.review_assembler import assemble_review
from course_supporter.homework.text_result import build_text_review
from course_supporter.homework.verdict_explanation import ExplanationAnswer
from course_supporter.llm.error_categories import ErrorCategory
from course_supporter.llm.ladder_config import LadderConfig
from course_supporter.llm.providers.base import LLMProvider
from course_supporter.llm.registry import load_registry
from course_supporter.llm.schemas import LLMRequest, LLMResponse
from course_supporter.llm.stage_router import StageRouter
from course_supporter.models.review_structure import Position
from course_supporter.models.source import AssignmentType
from course_supporter.storage.homework_repository import HomeworkRepository
from course_supporter.storage.orm import (
    AuthoredDocument,
    CourseNode,
    HomeworkSubmission,
    Student,
    SubmissionCriterionVerdict,
    Tenant,
)
from course_supporter.storage.student_repository import StudentRepository
from course_supporter.storage.submission_verdict_repository import (
    SubmissionVerdictRepository,
)
from course_supporter.storage.task_criteria_override_repository import (
    TaskCriteriaOverrideRepository,
)
from tests._helpers.course_node_factory import make_root_course_node
from tests._helpers.recorded_project import (
    QUOTE_OF_AUTHORS_LINE,
    QUOTE_OF_CHANGED,
    QUOTE_OF_NEIGHBOR,
    QUOTE_OF_NEW,
    read_recorded_project,
)

pytestmark = pytest.mark.requires_db

_REPO_ROOT = Path(__file__).resolve().parents[2]
_FROM_BASE = RepeatItem("c2.p1", RepeatReason.QUOTE_FROM_BASE).feedback

# What a remark to the student must never name: the check's mechanics.
_MECHANICS = ("цитат", "перепит", "парсер", "quote", "repeat", "parser")


def _criterion(cid: str, weight: str, points: int = 0) -> Criterion:
    return Criterion.model_validate(
        {
            "id": cid,
            "text": f"Criterion {cid}",
            "evidence": f"What shows {cid}",
            "weight": weight,
            "check_method": "mandatory_points" if points else "model_verdict",
            "soft_descent": False,
            "concepts": [],
            "mandatory_points": [
                {"id": f"{cid}.p{n}", "text": f"Point {n} of {cid}"}
                for n in range(1, points + 1)
            ],
        }
    )


# c1 "must" on its own; c2 "should" by two points: p1 — reading the lines,
# p2 — printing the statistics.
_CRITERIA = (_criterion("c1", "must"), _criterion("c2", "should", points=2))


def _verdicts(*verdicts: dict[str, Any]) -> str:
    return json.dumps({"verdicts": list(verdicts)}, ensure_ascii=False)


def _met(item: str, quote: str) -> dict[str, Any]:
    return {"id": item, "verdict": "met", "quote": quote, "missing": None}


_MISSING = "Порожній список рядків не обробляється окремо."


def _not_met(item: str, quote: str | None) -> dict[str, Any]:
    return {"id": item, "verdict": "not_met", "quote": quote, "missing": _MISSING}


_HUMAN_EXPLANATION = json.dumps(
    {
        "passed": False,
        "why": (
            "Ви додали власний модуль статистики, і середню довжину рядка "
            "пораховано охайно."
        ),
        "remarks": [
            {
                "id": "c2",
                "what": (
                    "Читання рядків з файлу є лише в коді стартового проєкту, "
                    "а не у вашій роботі."
                ),
                "why": (
                    "Завдання просило, щоб цю частину написали саме ви: без "
                    "неї не видно, що ви розібралися з читанням файлів."
                ),
                "todo": (
                    "Напишіть читання файлу у власному модулі й скористайтеся "
                    "ним у main."
                ),
                "links": [],
            }
        ],
        "mentor_voice": None,
    },
    ensure_ascii=False,
)


def _provider(*contents: str) -> Any:
    provider = AsyncMock(spec=LLMProvider)
    provider.enabled = True
    provider.complete = AsyncMock(
        side_effect=[
            LLMResponse(content=content, provider="p", model_id="m")
            for content in contents
        ]
    )
    provider.classify_error = lambda _exc: ErrorCategory.SEMANTIC
    return provider


def _router(qwen: Any) -> StageRouter:
    """The real router; qwen answers, the fallbacks are never asked."""
    return StageRouter(
        LadderConfig(),
        {"dashscope": qwen, "deepseek_thinking": _provider(), "deepseek": _provider()},
        registry=load_registry(_REPO_ROOT / "config" / "external_services.yaml"),
        prompt_base_path=_REPO_ROOT,
    )


def _sent(provider: Any) -> list[LLMRequest]:
    return [call.args[0] for call in provider.complete.await_args_list]


def _work_sent(request: LLMRequest) -> str:
    """What a request carried in its ``<student_submission>`` slot."""
    work = request.prompt.split("\n<student_submission>\n", 1)[1]
    return work.split("\n</student_submission>\n", 1)[0]


def _marked(reading: DoorReading) -> str:
    """The door's context with the author's lines marked, under no tight budget."""
    marked = mark_authors_lines(
        reading.text,
        student={file.name: file.text for file in reading.files},
        base={file.name: file.text for file in reading.base_files},
        budget_chars=10**9,
    )
    assert marked != reading.text
    return marked


@pytest.fixture()
async def reading(monkeypatch: pytest.MonkeyPatch) -> DoorReading:
    return await read_recorded_project(monkeypatch)


@pytest.fixture()
async def root(db_session: AsyncSession, seed_tenant: Tenant) -> CourseNode:
    node = make_root_course_node(tenant_id=seed_tenant.id, title="Course", order=0)
    db_session.add(node)
    await db_session.flush()
    return node


@pytest.fixture()
async def doc(db_session: AsyncSession, root: CourseNode) -> AuthoredDocument:
    document = AuthoredDocument(
        course_node_id=root.id,
        course_root_id=root.id,
        source_type="text",
        source_url=f"https://example.com/{uuid.uuid4().hex}",
        task_type="project",
    )
    db_session.add(document)
    await db_session.flush()
    return document


@pytest.fixture()
async def submission(
    db_session: AsyncSession,
    seed_tenant: Tenant,
    root: CourseNode,
    doc: AuthoredDocument,
) -> HomeworkSubmission:
    student: Student = await StudentRepository(db_session).create(
        tenant_id=seed_tenant.id, external_id=f"ext-{uuid.uuid4().hex[:8]}"
    )
    return await HomeworkRepository(db_session).create(
        tenant_id=seed_tenant.id,
        student_id=student.id,
        course_node_id=root.id,
        node_id=root.id,
        authored_document_id=doc.id,
        file_url="s3://bucket/proj.zip",
        file_type="application/zip",
        original_filename="proj.zip",
    )


@pytest.fixture()
async def authors_list(
    db_session: AsyncSession, doc: AuthoredDocument, monkeypatch: pytest.MonkeyPatch
) -> CriteriaInForce:
    """The author's list, live — and the one the evaluation is handed."""
    edit = await TaskCriteriaOverrideRepository(db_session).replace(
        authored_document_id=doc.id,
        source_content_hash="h" * 64,
        source_task_type="project",
        criteria=criteria_to_document(_CRITERIA),
    )
    in_force = CriteriaInForce(
        criteria=_CRITERIA, layer=CriteriaLayer.AUTHOR, source_id=edit.id
    )

    class _Source:
        async def get_or_compose(self, _document_id: uuid.UUID) -> CriteriaInForce:
            return in_force

    monkeypatch.setattr(
        "course_supporter.homework.criteria_evaluation.build_criteria_list_service",
        lambda *_args, **_kwargs: _Source(),
    )
    return in_force


def _context(
    session: AsyncSession,
    router: StageRouter,
    submission: HomeworkSubmission,
    reading: DoorReading,
    stage_name: str,
) -> StageContext:
    """What the path's body hands a project's stage (``path_runner._run_stage``)."""
    config = load_path_config(_REPO_ROOT / "config" / "submission_paths.yaml")
    return StageContext(
        session=session,
        router=router,
        submission=submission,
        submission_text=reading.text,
        language="ukr",
        path_key=PathKey(AssignmentType.PROJECT, SubmissionState.FIRST),
        stage_name=stage_name,
        stage=config.stages[stage_name],
        session_factory=AsyncMock(),
        door=reading,
        work=reading.files,
    )


async def _evaluate(
    session: AsyncSession,
    submission: HomeworkSubmission,
    reading: DoorReading,
    *answers: str,
    stage_name: str = PROJECT_CRITERIA_EVALUATION,
) -> tuple[Any, dict[str, SubmissionCriterionVerdict]]:
    qwen = _provider(*answers)
    context = _context(session, _router(qwen), submission, reading, stage_name)

    outcome = await get_stage_executor(stage_name)(context)

    assert outcome == StageOutcome.ok()
    rows = await SubmissionVerdictRepository(session).list_for_submission(
        tenant_id=submission.tenant_id, submission_id=submission.id
    )
    return qwen, {row.item_id: row for row in rows}


@pytest.mark.usefixtures("authors_list")
class TestTheEvaluationOfAProject:
    """Lock v: chain K3's rule, through the project's own stage and prompt."""

    async def test_the_request_is_the_projects_prompt_over_its_context(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        reading: DoorReading,
    ) -> None:
        qwen, _ = await _evaluate(
            db_session,
            submission,
            reading,
            _verdicts(
                _met("c1", QUOTE_OF_NEW),
                _met("c2.p1", QUOTE_OF_CHANGED),
                _met("c2.p2", QUOTE_OF_CHANGED),
            ),
        )

        [request] = _sent(qwen)
        assert request.system_prompt is not None
        assert "`NEIGHBOR` — a file of the base" in request.system_prompt
        assert "a quote of the author's code does not count" in " ".join(
            request.system_prompt.split()
        )
        # Chain K5: the door's context, its whole changed file marked.
        work = request.prompt.split("\n<student_submission>\n", 1)[1]
        assert work.startswith(_marked(reading) + "\n</student_submission>\n")

    async def test_a_quote_of_a_new_file_stands_without_a_repeat(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        reading: DoorReading,
    ) -> None:
        qwen, rows = await _evaluate(
            db_session,
            submission,
            reading,
            _verdicts(
                _met("c1", QUOTE_OF_NEW),
                _met("c2.p1", QUOTE_OF_CHANGED),
                _met("c2.p2", QUOTE_OF_CHANGED),
            ),
        )

        assert qwen.complete.await_count == 1
        c1 = rows["c1"]
        assert c1.verdict == VerdictValue.MET
        assert (c1.quote_file, c1.quote_line_start) == ("stats.py", 4)
        assert (c1.retried, c1.quote_from_base) == (False, False)
        assert rows["c2.p2"].quote_file == "app.py"
        assert not any(row.quote_from_base for row in rows.values())

    @pytest.mark.parametrize(
        "authors", [QUOTE_OF_NEIGHBOR, QUOTE_OF_AUTHORS_LINE], ids=["neighbor", "kept"]
    )
    async def test_a_quote_of_the_authors_code_is_asked_again_then_flagged(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        reading: DoorReading,
        authors: str,
    ) -> None:
        qwen, rows = await _evaluate(
            db_session,
            submission,
            reading,
            _verdicts(
                _met("c1", QUOTE_OF_NEW),
                _met("c2.p1", authors),
                _met("c2.p2", QUOTE_OF_CHANGED),
            ),
            _verdicts(_met("c2.p1", authors)),
        )

        first, again = _sent(qwen)
        assert '["c2.p1"]' in again.prompt
        problems = again.prompt.split("\n<previous_problems>\n", 1)[1]
        (note,) = json.loads(problems.split("\n</previous_problems>\n", 1)[0])
        assert note["problem"] == _FROM_BASE
        assert again.system_prompt is not None
        assert "second request" in again.system_prompt
        p1 = rows["c2.p1"]
        assert (p1.verdict, p1.model_verdict) == (
            VerdictValue.NOT_MET,
            VerdictValue.MET,
        )
        assert (p1.quote_from_base, p1.quote_not_found, p1.retried) == (
            True,
            False,
            True,
        )
        # The project's stage keeps the reason on the row too.
        assert p1.repeat_reason == RepeatReason.QUOTE_FROM_BASE
        assert rows["c1"].repeat_reason is None
        assert (rows["c2"].verdict, rows["c2"].quote_from_base) == (
            VerdictValue.NOT_MET,
            True,
        )
        assert rows["c1"].verdict == VerdictValue.MET
        # Both requests are the project's prompt, on the rung that answered.
        assert first.system_prompt is not None
        assert "`NEIGHBOR`" in first.system_prompt
        assert "`NEIGHBOR`" in again.system_prompt

    async def test_a_repeat_on_the_students_own_line_stands(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        reading: DoorReading,
    ) -> None:
        _, rows = await _evaluate(
            db_session,
            submission,
            reading,
            _verdicts(
                _met("c1", QUOTE_OF_NEW),
                _met("c2.p1", QUOTE_OF_NEIGHBOR),
                _met("c2.p2", QUOTE_OF_CHANGED),
            ),
            _verdicts(_met("c2.p1", QUOTE_OF_CHANGED)),
        )

        p1 = rows["c2.p1"]
        assert (p1.verdict, p1.quote_file, p1.quote_line_start) == (
            VerdictValue.MET,
            "app.py",
            8,
        )
        assert (p1.retried, p1.quote_from_base) == (True, False)
        # Mended on the repeat; the row still names why it was asked.
        assert p1.repeat_reason == RepeatReason.QUOTE_FROM_BASE

    async def test_a_criterion_not_met_has_its_state_and_no_hint_rung(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        reading: DoorReading,
    ) -> None:
        """Task 12b: the rung of a hint is the text types' alone."""
        _, rows = await _evaluate(
            db_session,
            submission,
            reading,
            _verdicts(
                _not_met("c1", QUOTE_OF_NEW),
                _met("c2.p1", QUOTE_OF_CHANGED),
                _met("c2.p2", QUOTE_OF_CHANGED),
            ),
        )

        assert (rows["c1"].verdict, rows["c1"].remark_state) == (
            VerdictValue.NOT_MET,
            "new",
        )
        assert {row.hint_rung for row in rows.values()} == {None}


@pytest.mark.usefixtures("authors_list")
class TestTheExplanationOfAProject:
    """Lock h: the flag reaches the explanation, and a plain answer is kept."""

    async def test_the_authors_code_is_said_in_plain_words(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        reading: DoorReading,
    ) -> None:
        await _evaluate(
            db_session,
            submission,
            reading,
            _verdicts(
                _met("c1", QUOTE_OF_NEW),
                _met("c2.p1", QUOTE_OF_NEIGHBOR),
                _met("c2.p2", QUOTE_OF_CHANGED),
            ),
            _verdicts(_met("c2.p1", QUOTE_OF_NEIGHBOR)),
        )
        qwen = _provider(_HUMAN_EXPLANATION)
        context = _context(
            db_session, _router(qwen), submission, reading, PROJECT_REVIEW_EXPLANATION
        )

        outcome = await get_stage_executor(PROJECT_REVIEW_EXPLANATION)(context)

        assert outcome == StageOutcome.ok()
        [request] = _sent(qwen)
        assert request.system_prompt is not None
        assert "present only in the code of the starting project" in " ".join(
            request.system_prompt.split()
        )
        verdicts = request.prompt.split("\n<verdicts>\n", 1)[1].split(
            "\n</verdicts>\n", 1
        )[0]
        [c1, c2] = json.loads(verdicts)
        p1, p2 = c2["points"]
        assert p1["quote_from_base"] is True
        # The author's line the model gave is never shown to it again.
        assert "quote" not in p1
        assert QUOTE_OF_NEIGHBOR not in verdicts
        assert "quote_from_base" not in p2
        assert "quote_from_base" not in c1
        # Task 13 is the text types' alone: the project's request shows no
        # limit of examples and no remark made before.
        result = request.prompt.split("\n<result>\n", 1)[1].split("\n</result>\n", 1)[0]
        assert set(json.loads(result)) == {"passed", "score"}
        assert "previous_remark" not in request.prompt

        kept = await SubmissionVerdictRepository(db_session).get_explanation(
            tenant_id=submission.tenant_id, submission_id=submission.id
        )
        assert kept is not None
        assert kept.body == json.loads(_HUMAN_EXPLANATION)
        [remark] = kept.body["remarks"]
        assert remark["id"] == "c2"
        assert "стартового проєкту" in remark["what"]
        texts = " ".join(
            [kept.body["why"], remark["what"], remark["why"], remark["todo"]]
        ).lower()
        assert not [word for word in _MECHANICS if word in texts]


# The explanation of the answer below: c1 "must" not met, the work not passed.
_EXPLANATION_OF_C1 = json.dumps(
    {
        "passed": False,
        "why": "Модуль статистики є, але один обов'язковий критерій не виконано.",
        "remarks": [
            {
                "id": "c1",
                "what": "Середня довжина рахується без перевірки списку.",
                "why": "Без неї порожній файл зупинить програму.",
                "todo": "Перевірте список до ділення.",
                "links": [],
            }
        ],
        "mentor_voice": None,
    },
    ensure_ascii=False,
)

# c1 not met on the line of the student's NEW file where its problem stands.
_PLACED = _verdicts(
    _not_met("c1", QUOTE_OF_NEW),
    _met("c2.p1", QUOTE_OF_CHANGED),
    _met("c2.p2", QUOTE_OF_CHANGED),
)


@pytest.mark.usefixtures("authors_list")
class TestThePlaceOfAProblem:
    """Chain K5, through the project's own stages and the review's builder."""

    async def test_the_row_keeps_the_place_and_the_review_shows_it(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        reading: DoorReading,
    ) -> None:
        qwen, rows = await _evaluate(db_session, submission, reading, _PLACED)

        # Lock a: placed, with no repeat.
        assert qwen.complete.await_count == 1
        c1 = rows["c1"]
        assert (c1.verdict, c1.model_verdict, c1.missing) == (
            VerdictValue.NOT_MET,
            VerdictValue.NOT_MET,
            _MISSING,
        )
        assert (c1.quote, c1.quote_file) == (QUOTE_OF_NEW, "stats.py")
        assert (c1.quote_line_start, c1.quote_line_end) == (4, 4)

        # The explanation is not shown the place: its request is what it was.
        explainer = _provider(_EXPLANATION_OF_C1)
        context = _context(
            db_session,
            _router(explainer),
            submission,
            reading,
            PROJECT_REVIEW_EXPLANATION,
        )
        assert (
            await get_stage_executor(PROJECT_REVIEW_EXPLANATION)(context)
            == StageOutcome.ok()
        )
        [request] = _sent(explainer)
        verdicts = request.prompt.split("\n<verdicts>\n", 1)[1].split(
            "\n</verdicts>\n", 1
        )[0]
        shown_c1 = json.loads(verdicts)[0]
        assert shown_c1["verdict"] == "not_met"
        assert "quote" not in shown_c1
        assert "place" not in shown_c1
        assert QUOTE_OF_NEW not in verdicts

        # The review, built from the stored rows and the stored explanation.
        stored = SubmissionVerdictRepository(db_session)
        listed = await stored.list_for_submission(
            tenant_id=submission.tenant_id, submission_id=submission.id
        )
        kept = await stored.get_explanation(
            tenant_id=submission.tenant_id, submission_id=submission.id
        )
        assert kept is not None
        structure, _ = build_text_review(
            rows=listed,
            layer=judged_layer(listed),
            author_musts=await judged_author_musts(db_session, submission, listed),
            explanation=ExplanationAnswer.model_validate(kept.body),
            language=kept.language,
        )
        [remark] = structure.new_remarks
        assert remark.position == Position(kind="file", value="stats.py:4")
        markdown = assemble_review(structure)
        assert (
            "*файл stats.py:4*\n\n- **Що не так:** Середня довжина рахується"
            in markdown
        )

    @pytest.mark.parametrize(
        "quote",
        [QUOTE_OF_NEIGHBOR, "return statistics.mean(lines)"],
        ids=["neighbor", "made_up"],
    )
    async def test_a_line_the_students_files_do_not_have_is_no_place(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        reading: DoorReading,
        quote: str,
    ) -> None:
        qwen, rows = await _evaluate(
            db_session,
            submission,
            reading,
            _verdicts(
                _not_met("c1", quote),
                _met("c2.p1", QUOTE_OF_CHANGED),
                _met("c2.p2", QUOTE_OF_CHANGED),
            ),
        )

        # Lock c: as many calls as without a quote — one; no flag, no place.
        assert qwen.complete.await_count == 1
        c1 = rows["c1"]
        assert (c1.verdict, c1.missing, c1.retried) == (
            VerdictValue.NOT_MET,
            _MISSING,
            False,
        )
        assert (c1.quote, c1.quote_file, c1.quote_line_start) == (None, None, None)
        assert (c1.quote_not_found, c1.quote_from_base) == (False, False)

    async def test_the_text_stage_keeps_no_place(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        reading: DoorReading,
    ) -> None:
        """Lock g: the switch is the stage's name — the same answer, no place."""
        qwen, rows = await _evaluate(
            db_session, submission, reading, _PLACED, stage_name=CRITERIA_EVALUATION
        )

        assert qwen.complete.await_count == 1
        c1 = rows["c1"]
        assert (c1.verdict, c1.missing) == (VerdictValue.NOT_MET, _MISSING)
        assert (c1.quote, c1.quote_file, c1.quote_line_start) == (None, None, None)
        assert rows["c2.p1"].quote_file == "app.py"


@pytest.mark.usefixtures("authors_list")
class TestTheMarksOfTheAuthorsLines:
    """Chain K5, variant A: marked when the whole marked input fits."""

    async def test_the_project_reads_its_changed_file_marked(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        reading: DoorReading,
    ) -> None:
        qwen, rows = await _evaluate(
            db_session,
            submission,
            reading,
            _verdicts(
                _met("c1", QUOTE_OF_NEW),
                _met("c2.p1", QUOTE_OF_CHANGED),
                _met("c2.p2", QUOTE_OF_CHANGED),
            ),
        )

        [request] = _sent(qwen)
        work = _work_sent(request)
        # Lock є: the student's line and the author's, each with its mark.
        assert "\n+    print(len(lines), mean_length(lines))\n" in work
        assert "\n     lines = read_lines(path)\n" in work
        assert len(work) <= 131_072
        # Lock з: the "+" line, copied without its "+", stands where it is.
        p1 = rows["c2.p1"]
        assert (p1.verdict, p1.quote, p1.quote_file, p1.quote_line_start) == (
            VerdictValue.MET,
            QUOTE_OF_CHANGED,
            "app.py",
            8,
        )

    async def test_a_marked_input_over_the_budget_goes_without_a_mark(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        reading: DoorReading,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Lock є', through the stage: one character short of the marked
        length — the door's context, byte for byte."""
        monkeypatch.setattr(
            criteria_evaluation,
            "project_path_budget_chars",
            lambda: len(_marked(reading)) - 1,
        )
        qwen, _ = await _evaluate(
            db_session,
            submission,
            reading,
            _verdicts(
                _met("c1", QUOTE_OF_NEW),
                _met("c2.p1", QUOTE_OF_CHANGED),
                _met("c2.p2", QUOTE_OF_CHANGED),
            ),
        )

        [request] = _sent(qwen)
        assert _work_sent(request) == reading.text

    async def test_the_text_stage_reads_no_mark(
        self,
        db_session: AsyncSession,
        submission: HomeworkSubmission,
        reading: DoorReading,
    ) -> None:
        """Lock g (the text types): the switch is the stage's name — the text
        stage's input is the door's text as it was."""
        qwen, _ = await _evaluate(
            db_session, submission, reading, _PLACED, stage_name=CRITERIA_EVALUATION
        )

        [request] = _sent(qwen)
        assert _work_sent(request) == reading.text
