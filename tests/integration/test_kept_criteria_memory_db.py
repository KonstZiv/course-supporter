"""What the Mentor remembers after the author kept the criteria (M-71, part 3).

The author corrects a letter in the task and answers "keep the same criteria":
the criteria are stored in a new row, for a new version of the text. For the
memory of a student's attempts it is the list they were judged against before —
through the real rows, the real keeping (``CriteriaEditService.keep``) and the
two stages of a review; the model alone is a double.

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

from course_supporter.criteria_kinds import CriteriaLayer, VerdictValue
from course_supporter.homework import text_result
from course_supporter.homework.criteria_edit_service import CriteriaEditService
from course_supporter.homework.criteria_evaluation import evaluate_criteria
from course_supporter.homework.criteria_form import (
    CriterionEdit,
    author_criteria_from_document,
    criteria_from_document,
    criteria_to_document,
)
from course_supporter.homework.criteria_list_service import load_in_force
from course_supporter.homework.path_config import (
    PathKey,
    SubmissionState,
    load_path_config,
)
from course_supporter.homework.path_stages import StageOutcome, _execution
from course_supporter.homework.review_explanation import explain_verdicts
from course_supporter.homework.same_list import same_criteria, same_lists
from course_supporter.models.source import AssignmentType
from course_supporter.remark_kinds import CommentTopic, RemarkState
from course_supporter.storage.orm import (
    AuthoredDocument,
    CourseNode,
    HomeworkSubmission,
    Student,
    SubmissionCriterionVerdict,
    TaskCriteriaList,
    Tenant,
)
from tests._helpers.criteria import give_criteria
from tests.integration import test_criteria_evaluation_stage_db as evaluation
from tests.integration import test_review_explanation_stage_db as explanation

pytestmark = pytest.mark.requires_db

root = evaluation.root
student = evaluation.student
doc = evaluation.doc

_CRITERIA = (
    evaluation._criterion("c1", "must"),
    evaluation._criterion("c2", "should", points=2),
)
_met, _not_met = evaluation._met, evaluation._not_met
_C1_MET = evaluation._ALL_STAND
"""c1 met; c2 not, by its second point."""
_C1_NOT_MET = evaluation._answer(
    _not_met("c1", "Функції немає."),
    _met("c2.p1", evaluation._P1_QUOTE),
    _not_met("c2.p2"),
)
_ALL_MET = evaluation._answer(
    _met("c1", evaluation._C1_QUOTE),
    _met("c2.p1", evaluation._P1_QUOTE),
    _met("c2.p2", "return n"),
)


_SHIPPED = load_path_config(evaluation._REPO_ROOT / "config" / "submission_paths.yaml")
_ROOMY = _SHIPPED.model_copy(
    update={
        "attempt_memory": _SHIPPED.attempt_memory.model_copy(update={"max_growth": 5.0})
    }
)
"""The shipped file with room for the memory beside a task this short."""


@dataclass(frozen=True)
class _Attempt:
    """A reviewed attempt: its rows by item and what the two models were asked."""

    submission: HomeworkSubmission
    rows: dict[str, SubmissionCriterionVerdict]
    evaluated: dict[str, Any]
    explained: dict[str, Any]

    def state(self, item: str) -> tuple[str | None, int | None]:
        return self.rows[item].remark_state, self.rows[item].hint_rung

    def shown_remark(self, item: str) -> str | None:
        """What the explanation was shown of the earlier remark on ``item``."""
        (criterion,) = [c for c in self.explained["criteria"] if c["id"] == item]
        remark = criterion.get("previous_remark")
        return None if remark is None else remark["what"]


class _Task:
    """A task, its author and one student, over the real rows."""

    def __init__(
        self,
        session: AsyncSession,
        people: tuple[Tenant, Student, CourseNode, AuthoredDocument],
    ) -> None:
        self._session = session
        self._people = people
        self.doc = people[3]
        self.author = CriteriaEditService(session)
        self._attempts = 0

    async def change_text(self) -> None:
        self.doc.content_hash = uuid.uuid4().hex * 2
        await self._session.flush()

    async def compose_again(self, criteria: list[dict[str, Any]]) -> None:
        """A new model's list of the present text in the place of the old one."""
        await self._session.execute(
            update(TaskCriteriaList)
            .where(TaskCriteriaList.authored_document_id == self.doc.id)
            .values(deleted_at=datetime.now(UTC))
        )
        await give_criteria(self._session, self.doc, criteria=criteria)

    async def reviewed(self, answer: str) -> _Attempt:
        """The student's next attempt, judged by ``answer`` and explained; the
        remark of attempt N says "remark N"."""
        session = self._session
        tenant, student, root, doc = self._people
        self._attempts += 1
        submission = await evaluation._submission(
            session, tenant=tenant, student=student, root=root, doc=doc
        )
        submission.task_version = doc.content_hash
        await session.flush()
        key = PathKey(
            AssignmentType.TASK,
            SubmissionState.FIRST
            if self._attempts == 1
            else SubmissionState.REPEAT_WITHOUT_REPLIES,
        )
        judge = evaluation._Router(answer)
        context = replace(
            evaluation._context(session, judge, submission, earlier_work=_SameWork({})),
            path_key=key,
            config=_ROOMY,
        )
        in_force = await load_in_force(session, doc.id)
        assert in_force is not None
        assert await evaluate_criteria(
            context,
            execution=_execution(context),
            criteria_source=evaluation._Source(in_force),
        ) == (StageOutcome.ok())

        rows = await evaluation._rows(session, submission)
        unmet = tuple(
            c for c in ("c1", "c2") if rows[c].verdict == VerdictValue.NOT_MET
        )
        told = json.loads(explanation._answer(passed=not unmet, remarks=unmet))
        for remark in told["remarks"]:
            remark["what"] = f"remark {self._attempts}"
        explainer = explanation._Router(json.dumps(told, ensure_ascii=False))
        context = replace(
            explanation._context(session, explainer, submission), path_key=key
        )
        assert await explain_verdicts(context, execution=_execution(context)) == (
            StageOutcome.ok()
        )
        submission.status = "delivered"
        await session.flush()
        return _Attempt(
            submission,
            rows,
            judge.requests[0]["render"],
            explainer.requests[0]["render"],
        )


class _SameWork(evaluation._EarlierWorks):
    """Every attempt sends the same work, so any earlier one reads as it."""

    async def read(self, session: AsyncSession, submission: HomeworkSubmission) -> Any:
        self._works[submission.id] = evaluation._FILES
        return await super().read(session, submission)


@pytest.fixture()
async def task(
    db_session: AsyncSession,
    seed_tenant: Tenant,
    student: Student,
    root: CourseNode,
    doc: AuthoredDocument,
) -> _Task:
    await give_criteria(db_session, doc, criteria=criteria_to_document(_CRITERIA))
    return _Task(db_session, (seed_tenant, student, root, doc))


class TestTheCriteriaKept:
    async def test_a_credit_stands_and_the_remark_and_the_hint_go_on(
        self, db_session: AsyncSession, task: _Task
    ) -> None:
        first = await task.reviewed(_C1_MET)
        await evaluation._reply(
            db_session, first.submission, "c2", CommentTopic.ON_TOPIC
        )
        await task.change_text()
        await task.author.keep(task.doc.id)

        second = await task.reviewed(_C1_NOT_MET)

        assert second.submission.task_version != first.submission.task_version
        assert second.rows["c1"].criteria_layer == CriteriaLayer.AUTHOR
        assert second.rows["c1"].model_verdict == VerdictValue.NOT_MET
        assert second.rows["c1"].verdict == VerdictValue.MET
        assert second.rows["c1"].safeguard_submission_id == first.submission.id
        # The reply was judged before the text changed, so it counts: 1 + 1 + 1.
        # One not judged by then never is: the doors read the version in force.
        assert second.state("c2") == (RemarkState.OPEN, 3)
        assert second.shown_remark("c2") == "remark 1"
        shown = second.evaluated["previous_attempt"]
        assert (shown["criteria_changed"], shown["task_changed"]) == (False, True)
        assert evaluation._C1_QUOTE in str(shown["verdicts"])

    async def test_a_fixed_remark_is_worded_as_first_raised_and_a_broken_one_returns(
        self, db_session: AsyncSession, task: _Task
    ) -> None:
        """Two corrections in a row, each with the criteria kept."""
        await task.reviewed(_C1_MET)
        for _ in range(2):
            await task.change_text()
            await task.author.keep(task.doc.id)
            still_open = await task.reviewed(_C1_MET)
        assert still_open.state("c2") == (RemarkState.OPEN, 3)

        await task.change_text()
        await task.author.keep(task.doc.id)
        fixed = await task.reviewed(_ALL_MET)

        assert fixed.state("c2") == (RemarkState.FIXED, None)
        words = await text_result._fixed_words(
            db_session,
            fixed.submission,
            list(fixed.rows.values()),
            states={"c2": RemarkState.FIXED},
            language="ukr",
        )
        assert words is not None
        assert words.remarks["c2"].what == "remark 1"

    async def test_an_edit_that_changes_no_criterion_goes_on_as_well(
        self, task: _Task
    ) -> None:
        """The same version, the author's own edit: the content decides."""
        await task.reviewed(_C1_MET)
        await task.author.replace(task.doc.id, _edits(_CRITERIA))

        second = await task.reviewed(_C1_NOT_MET)

        assert second.rows["c1"].verdict == VerdictValue.MET
        assert second.state("c2") == (RemarkState.OPEN, 2)


def _edits(criteria: Any) -> list[CriterionEdit]:
    return [
        CriterionEdit.model_validate(document)
        for document in criteria_to_document(criteria)
    ]


class TestOtherCriteria:
    """From zero, as before: nothing kept, nothing continued."""

    @staticmethod
    def _starts_from_zero(attempt: _Attempt) -> None:
        assert attempt.rows["c1"].verdict == VerdictValue.NOT_MET
        assert attempt.rows["c1"].safeguard_submission_id is None
        assert attempt.state("c1") == (RemarkState.NEW, 1)
        assert attempt.state("c2") == (RemarkState.NEW, 1)
        assert attempt.shown_remark("c2") is None
        shown = attempt.evaluated["previous_attempt"]
        assert shown["criteria_changed"]
        assert shown["verdicts"] is None

    async def test_one_criterion_changed_after_the_keeping(self, task: _Task) -> None:
        await task.reviewed(_C1_MET)
        await task.change_text()
        await task.author.keep(task.doc.id)
        first, second = _edits(_CRITERIA)
        changed = second.model_copy(update={"text": "Another thing is asked"})
        await task.author.replace(task.doc.id, [first, changed])

        self._starts_from_zero(await task.reviewed(_C1_NOT_MET))

    async def test_a_list_composed_again(self, task: _Task) -> None:
        """The same ids at the same version, and other words."""
        await task.reviewed(_C1_MET)
        await task.compose_again(
            [
                {**document, "text": f"New {document['text']}"}
                for document in criteria_to_document(_CRITERIA)
            ]
        )

        self._starts_from_zero(await task.reviewed(_C1_NOT_MET))


class TestTheAddresses:
    async def test_the_kept_and_the_kept_from_are_one_and_another_tasks_is_not(
        self, db_session: AsyncSession, task: _Task, root: CourseNode
    ) -> None:
        stored = criteria_to_document(_CRITERIA)
        machine = await db_session.scalar(
            select(TaskCriteriaList.id).where(
                TaskCriteriaList.authored_document_id == task.doc.id
            )
        )
        await task.change_text()
        view = await task.author.keep(task.doc.id)
        assert view.in_force is not None
        elsewhere = await evaluation._task(db_session, root)
        await give_criteria(db_session, elsewhere, criteria=stored)
        here = (view.in_force.layer, view.in_force.source_id)

        assert await same_lists(db_session, task.doc.id, here) == {
            (CriteriaLayer.MODEL, machine),
            here,
        }

    async def test_a_list_that_does_not_read_is_itself_alone_and_logged(
        self, db_session: AsyncSession, task: _Task
    ) -> None:
        await task.change_text()
        view = await task.author.keep(task.doc.id)
        assert view.in_force is not None
        await db_session.execute(
            update(TaskCriteriaList)
            .where(TaskCriteriaList.authored_document_id == task.doc.id)
            .values(criteria=[{"id": "THE-AUTHORS-WORDS"}])
        )
        here = (view.in_force.layer, view.in_force.source_id)

        with capture_logs() as logs:
            assert await same_lists(db_session, task.doc.id, here) == {here}

        (line,) = logs
        assert line["event"] == "criteria_list_unreadable_for_memory"
        assert "THE-AUTHORS-WORDS" not in repr(logs)


def test_the_two_readings_of_a_kept_list_are_the_same() -> None:
    """An edit stored before the author's mark reads without it and with it."""
    document = criteria_to_document(_CRITERIA)

    assert same_criteria(
        criteria_from_document(document), author_criteria_from_document(document)
    )
