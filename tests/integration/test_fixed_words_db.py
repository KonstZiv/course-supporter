"""The words under "fixed": the attempt that raised the remark (M-64).

A remark on a criterion still "open" is written as a continuation ("still
missing"), so under "fixed" it denies the heading. The builder takes the
words from the attempt where the criterion's unbroken run of "not met" began.

Each walk seeds a history of attempts straight into the tables — the states a
review was laid out by are on the rows — and builds the review of the last one
with the real builder. The walk through the whole path is in
``test_text_review_e2e_db.py``.

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.criteria_kinds import (
    CriteriaLayer,
    VerdictItemKind,
    VerdictValue,
    WeightCategory,
)
from course_supporter.homework.result_builders import BuildContext
from course_supporter.homework.text_result import TextResultBuilder
from course_supporter.models.review_structure import Remark
from course_supporter.remark_kinds import RemarkState
from course_supporter.storage.orm import HomeworkSubmission, Student, Tenant
from course_supporter.storage.submission_verdict_repository import (
    SubmissionVerdictRepository,
    VerdictRecord,
)
from tests.integration.test_text_review_e2e_db import (
    _criterion,
    _seeded_world,
    _versioned_task,
)

pytestmark = pytest.mark.requires_db

_LIST = (_criterion("c1", "must"), _criterion("c2", "should"))
_T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

# What an attempt's row of a criterion says: the verdict, its state, and whether
# the "not met" is unconfirmed.
_ROWS: Mapping[str, tuple[VerdictValue, RemarkState | None, bool]] = {
    "new": (VerdictValue.NOT_MET, RemarkState.NEW, False),
    "open": (VerdictValue.NOT_MET, RemarkState.OPEN, False),
    "broken": (VerdictValue.NOT_MET, RemarkState.BROKEN, False),
    "stateless": (VerdictValue.NOT_MET, None, False),
    "unconfirmed": (VerdictValue.NOT_MET, RemarkState.FIXED, True),
    "fixed": (VerdictValue.MET, RemarkState.FIXED, False),
    "met": (VerdictValue.MET, None, False),
}


@pytest.fixture()
async def task(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[dict[str, Any]]:
    """A versioned ``task`` with the two criteria of ``_LIST``, and one student."""
    async for world in _seeded_world(session_factory, _LIST):
        yield await _versioned_task(session_factory, world, _LIST)


class _History:
    """The attempts of one student at one task, oldest first."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        task: dict[str, Any],
    ) -> None:
        self._session_factory = session_factory
        self._task = task
        self._minute = 0

    @property
    def tenant_id(self) -> uuid.UUID:
        tenant_id: uuid.UUID = self._task["tenant_id"]
        return tenant_id

    async def attempt(
        self,
        rows: Mapping[str, str],
        said: str | None = None,
        *,
        language: str = "ukr",
        body: dict[str, Any] | None = None,
        status: str = "delivered",
        deleted: bool = False,
        version: str | None = "a" * 64,
        student_id: uuid.UUID | None = None,
        tenant_id: uuid.UUID | None = None,
        rows_tenant_id: uuid.UUID | None = None,
        explanation_tenant_id: uuid.UUID | None = None,
        source_id: uuid.UUID | None = None,
    ) -> uuid.UUID:
        """One submission: its rows, and an explanation worded ``said``.

        The explanation has a remark on every criterion "not met", told apart
        by ``said``; ``said=None`` — no explanation, unless ``body`` is given.
        ``rows={}`` — a submission without verdict rows, as a copy is.
        """
        self._minute += 1
        tenant = tenant_id or self._task["tenant_id"]
        async with self._session_factory() as session:
            submission = HomeworkSubmission(
                tenant_id=tenant,
                student_id=student_id or self._task["student_id"],
                course_node_id=self._task["node_id"],
                node_id=self._task["node_id"],
                authored_document_id=self._task["doc_id"],
                file_url="s3://bucket/homework/answers.py",
                file_type="text/plain",
                status=status,
                task_version=version,
                created_at=_T0 + timedelta(minutes=self._minute),
                deleted_at=_T0 if deleted else None,
            )
            session.add(submission)
            await session.flush()
            stored = SubmissionVerdictRepository(session)
            if rows:
                await stored.replace_for_submission(
                    tenant_id=rows_tenant_id or tenant,
                    submission_id=submission.id,
                    criteria_layer=CriteriaLayer.MODEL,
                    criteria_source_id=source_id or self._task["in_force"].source_id,
                    records=[_record(cid, kind) for cid, kind in rows.items()],
                )
            if body is None and said is not None:
                body = {
                    "passed": False,
                    "why": "Причина.",
                    "mentor_voice": None,
                    "remarks": [
                        {
                            "id": cid,
                            "what": f"{said}: що з {cid}",
                            "why": f"{said}: чому {cid}",
                            "todo": f"{said}: зробіть {cid}",
                            "links": [],
                        }
                        for cid, kind in rows.items()
                        if _ROWS[kind][0] is VerdictValue.NOT_MET
                    ],
                }
            if body is not None:
                await stored.store_explanation(
                    tenant_id=explanation_tenant_id or tenant,
                    submission_id=submission.id,
                    language=language,
                    body=body,
                )
            await session.commit()
        self._task["submissions"].append(submission.id)
        return submission.id

    async def fixed(self, rows: Mapping[str, str] | None = None) -> list[Remark]:
        """The "fixed" section of the next attempt's review, built in full."""
        current = await self.attempt(
            rows or {"c1": "fixed"}, "Нинішня", status="reviewing"
        )
        async with self._session_factory() as session:
            submission = await session.get(HomeworkSubmission, current)
            assert submission is not None
            built = await TextResultBuilder().build(
                BuildContext(
                    session=session,
                    session_factory=self._session_factory,
                    submission=submission,
                    submission_text="",
                    review_language=None,
                    redis=None,
                )
            )
        return list(built.structure.fixed)

    async def words(self) -> str:
        """What "fixed" says of c1 in the next attempt's review."""
        [remark] = await self.fixed()
        return remark.what


def _record(cid: str, kind: str) -> VerdictRecord:
    verdict, state, unconfirmed = _ROWS[kind]
    return VerdictRecord(
        cid,
        VerdictItemKind.CRITERION,
        WeightCategory.MUST if cid == "c1" else WeightCategory.SHOULD,
        verdict,
        verdict,
        remark_state=state,
        # A "met" row carries the quote that bore it out, by the table's check.
        quote="def solve(n):" if verdict is VerdictValue.MET else None,
        quote_not_found=unconfirmed,
    )


@pytest.fixture()
def history(
    session_factory: async_sessionmaker[AsyncSession], task: dict[str, Any]
) -> _History:
    return _History(session_factory, task)


class TestTheWordsOfTheAttemptThatRaisedTheRemark:
    @pytest.mark.parametrize("length", [2, 4])
    async def test_a_run_of_attempts(self, history: _History, length: int) -> None:
        await history.attempt({"c1": "new"}, "Перша")
        for number in range(2, length + 1):
            await history.attempt({"c1": "open"}, f"Ще раз {number}")

        [remark] = await history.fixed()

        # All three from the one remark.
        assert (remark.what, remark.why, remark.todo) == (
            "Перша: що з c1",
            "Перша: чому c1",
            "Перша: зробіть c1",
        )

    async def test_a_remark_raised_on_the_earlier_attempt_is_its_own(
        self, history: _History
    ) -> None:
        await history.attempt({"c1": "new"}, "Перша")
        await history.attempt({"c1": "met"}, "Друга")
        await history.attempt({"c1": "broken"}, "Третя")

        assert await history.words() == "Третя: що з c1"

    async def test_the_run_begins_where_it_broke_not_at_the_first_attempt(
        self, history: _History
    ) -> None:
        await history.attempt({"c1": "new"}, "Найперша")
        await history.attempt({"c1": "fixed"}, "Виконано")
        await history.attempt({"c1": "broken"}, "Зламалося")
        await history.attempt({"c1": "open"}, "Досі")

        assert await history.words() == "Зламалося: що з c1"

    async def test_rows_without_a_state(self, history: _History) -> None:
        await history.attempt({"c1": "stateless"}, "Давня")
        await history.attempt({"c1": "stateless"}, "Пізніша")
        await history.attempt({"c1": "open"}, "Досі")

        assert await history.words() == "Пізніша: що з c1"

    async def test_two_fixed_criteria_each_from_its_own_attempt(
        self, history: _History
    ) -> None:
        await history.attempt({"c1": "new", "c2": "met"}, "Перша")
        await history.attempt({"c1": "open", "c2": "broken"}, "Друга")
        await history.attempt({"c1": "open", "c2": "open"}, "Третя")

        fixed = await history.fixed({"c1": "fixed", "c2": "fixed"})

        assert [remark.what for remark in fixed] == [
            "Перша: що з c1",
            "Друга: що з c2",
        ]

    async def test_a_copy_of_a_review_in_the_run_is_passed_over(
        self, history: _History
    ) -> None:
        await history.attempt({"c1": "new"}, "Перша")
        await history.attempt({}, "Копія")
        await history.attempt({"c1": "open"}, "Досі")

        assert await history.words() == "Перша: що з c1"


class TestOtherwiseTheEarlierAttemptsWords:
    async def test_the_attempt_that_began_the_run_is_deleted(
        self, history: _History
    ) -> None:
        await history.attempt({"c1": "new"}, "Перша", deleted=True)
        await history.attempt({"c1": "open"}, "Друга")
        await history.attempt({"c1": "open"}, "Досі")

        assert await history.words() == "Досі: що з c1"

    async def test_an_older_run_is_not_reached_past_a_deleted_one(
        self, history: _History
    ) -> None:
        await history.attempt({"c1": "new"}, "Старий ряд")
        await history.attempt({"c1": "fixed"}, "Виконано", deleted=True)
        await history.attempt({"c1": "broken"}, "Зламалося", deleted=True)
        await history.attempt({"c1": "open"}, "Досі")

        assert await history.words() == "Досі: що з c1"

    @pytest.mark.parametrize("credited", ["met", "fixed", "unconfirmed"])
    async def test_a_credited_row_is_not_where_a_run_began(
        self, history: _History, credited: str
    ) -> None:
        """What a student's deletion leaves when the row that began the run
        went with it: an older, credited attempt, and the "open" ones."""
        await history.attempt({"c1": credited}, "Зарахована")
        await history.attempt({"c1": "open"}, "Досі")

        assert await history.words() == "Досі: що з c1"

    @pytest.mark.parametrize(
        "start",
        [
            {"said": "First", "language": "eng"},
            {"body": {"passed": "a word the schema refuses"}},
            {
                "body": {
                    "passed": False,
                    "why": "w",
                    "remarks": [],
                    "mentor_voice": None,
                }
            },
            {},
        ],
        ids=["another-language", "unreadable", "no-remark", "no-explanation"],
    )
    async def test_an_explanation_the_words_cannot_be_taken_from(
        self, history: _History, start: dict[str, Any]
    ) -> None:
        await history.attempt({"c1": "new"}, **start)
        await history.attempt({"c1": "open"}, "Досі")

        assert await history.words() == "Досі: що з c1"

    async def test_with_neither_the_criterions_own_words(
        self, history: _History
    ) -> None:
        await history.attempt({"c1": "new"})
        await history.attempt({"c1": "open"})

        assert await history.words() == "Criterion c1"


class TestTheRunGoesOnOverTheKeptCriteria:
    """The same list under another version of the task: the run is one (M-71)."""

    async def test_it_began_at_the_earlier_version(self, history: _History) -> None:
        await history.attempt({"c1": "new"}, "Перша", version="b" * 64)
        await history.attempt({"c1": "open"}, "Досі")

        assert await history.words() == "Перша: що з c1"

    async def test_a_version_never_recorded_is_not_of_it(
        self, history: _History
    ) -> None:
        """The words stay those of the attempt compared with."""
        await history.attempt({"c1": "new"}, "Без версії", version=None)
        await history.attempt({"c1": "open"}, "Досі")

        assert await history.words() == "Досі: що з c1"


class TestTheRunKeepsItsBounds:
    """Attempts that are not of the run, between it and the attempt that began
    it: none of them words the remark."""

    async def test_another_list_of_criteria(self, history: _History) -> None:
        await history.attempt({"c1": "new"}, "Перша")
        await history.attempt({"c1": "new"}, "Інший перелік", source_id=uuid.uuid4())
        await history.attempt({"c1": "open"}, "Досі")

        assert await history.words() == "Перша: що з c1"

    async def test_another_version_of_the_task(self, history: _History) -> None:
        """Another text of the task has another list, unless the author kept it."""
        await history.attempt({"c1": "new"}, "Перша")
        await history.attempt(
            {"c1": "new"}, "Інша версія", version="b" * 64, source_id=uuid.uuid4()
        )
        await history.attempt({"c1": "open"}, "Досі")

        assert await history.words() == "Перша: що з c1"

    async def test_a_submission_that_got_no_review(self, history: _History) -> None:
        await history.attempt({"c1": "new"}, "Перша")
        await history.attempt({"c1": "new"}, "Провалена", status="failed")
        await history.attempt({"c1": "open"}, "Досі")

        assert await history.words() == "Перша: що з c1"

    async def test_another_student(
        self,
        history: _History,
        session_factory: async_sessionmaker[AsyncSession],
        task: dict[str, Any],
    ) -> None:
        async with session_factory() as session:
            student = Student(tenant_id=task["tenant_id"], external_id="other")
            session.add(student)
            await session.commit()
        await history.attempt({"c1": "new"}, "Перша")
        await history.attempt({"c1": "new"}, "Чужий студент", student_id=student.id)
        await history.attempt({"c1": "open"}, "Досі")

        assert await history.words() == "Перша: що з c1"

    @pytest.mark.parametrize("of_another", ["tenant_id", "rows_tenant_id"])
    async def test_another_tenant(
        self,
        history: _History,
        session_factory: async_sessionmaker[AsyncSession],
        of_another: str,
    ) -> None:
        """Each read keeps the tenant by itself: the submission of another
        tenant, and a row of another tenant on the student's own submission."""
        other = await _another_tenant(session_factory)
        await history.attempt({"c1": "new"}, "Перша")
        if of_another == "tenant_id":
            await history.attempt(
                {"c1": "new"},
                "Чужа подача",
                tenant_id=other,
                rows_tenant_id=history.tenant_id,
            )
        else:
            await history.attempt({"c1": "new"}, "Чужий рядок", rows_tenant_id=other)
        await history.attempt({"c1": "open"}, "Досі")

        assert await history.words() == "Перша: що з c1"

    async def test_an_explanation_of_another_tenant_is_not_read(
        self,
        history: _History,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        other = await _another_tenant(session_factory)
        await history.attempt({"c1": "new"}, "Чужа", explanation_tenant_id=other)
        await history.attempt({"c1": "open"}, "Досі")

        assert await history.words() == "Досі: що з c1"


async def _another_tenant(
    session_factory: async_sessionmaker[AsyncSession],
) -> uuid.UUID:
    async with session_factory() as session:
        tenant = Tenant(name=f"other-{uuid.uuid4().hex[:8]}")
        session.add(tenant)
        await session.commit()
        return tenant.id


class TestTheNumberOfQueries:
    async def test_does_not_grow_with_the_run(
        self,
        history: _History,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        engine = session_factory.kw["bind"].sync_engine
        statements: list[str] = []

        def count(*args: Any) -> None:
            statements.append(args[2])

        async def queries(run: int) -> int:
            await history.attempt({"c1": "broken"}, "Початок")
            for _ in range(run - 1):
                await history.attempt({"c1": "open"}, "Досі")
            current = await history.attempt(
                {"c1": "fixed"}, "Нинішня", status="reviewing"
            )
            async with session_factory() as session:
                submission = await session.get(HomeworkSubmission, current)
                assert submission is not None
                context = BuildContext(
                    session, session_factory, submission, "", None, None
                )
                statements.clear()
                event.listen(engine, "before_cursor_execute", count)
                try:
                    built = await TextResultBuilder().build(context)
                finally:
                    event.remove(engine, "before_cursor_execute", count)
            assert [remark.what for remark in built.structure.fixed] == [
                "Початок: що з c1"
            ]
            return len(statements)

        assert await queries(2) == await queries(6)
