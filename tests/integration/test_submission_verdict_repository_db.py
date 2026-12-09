"""Storage of verdicts and explanations against a live database (task 09b, K1).

What only a real PostgreSQL answers is here: that a repeat write of a
submission's verdicts leaves one set of rows; that every read is bounded by the
tenant; that the resubmission safeguard reads back exactly the LATEST earlier
verdict of the same item of the same list — not another student's, not another
task's, not another list's, not a soft-deleted submission's, not a later one's;
and that the rows go with a hard delete of their submission.

Submissions written in one transaction share ``now()`` as their creation time,
so "earlier" falls through to the id here — which is the tie-break the
repository promises, tested by the same token.

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.exc import NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession

from course_supporter.criteria_kinds import (
    CriteriaLayer,
    VerdictItemKind,
    VerdictValue,
    WeightCategory,
)
from course_supporter.storage.homework_repository import HomeworkRepository
from course_supporter.storage.orm import (
    AuthoredDocument,
    CourseNode,
    HomeworkSubmission,
    Student,
    SubmissionCourseLinkCandidates,
    SubmissionCriterionVerdict,
    SubmissionExplanation,
    Tenant,
)
from course_supporter.storage.student_repository import StudentRepository
from course_supporter.storage.submission_verdict_repository import (
    SubmissionVerdictRepository,
    VerdictRecord,
)
from tests._helpers.course_node_factory import make_root_course_node

pytestmark = pytest.mark.requires_db


async def _student(session: AsyncSession, tenant: Tenant) -> Student:
    return await StudentRepository(session).create(
        tenant_id=tenant.id, external_id=f"ext-{uuid.uuid4().hex[:8]}"
    )


async def _submission(
    session: AsyncSession,
    *,
    tenant: Tenant,
    student: Student,
    root: CourseNode,
    doc: AuthoredDocument,
) -> HomeworkSubmission:
    return await HomeworkRepository(session).create(
        tenant_id=tenant.id,
        student_id=student.id,
        course_node_id=root.id,
        node_id=root.id,
        authored_document_id=doc.id,
        file_url="s3://bucket/solution.py",
        file_type="text/plain",
        original_filename="solution.py",
    )


async def _other_task(session: AsyncSession, root: CourseNode) -> AuthoredDocument:
    doc = AuthoredDocument(
        course_node_id=root.id,
        course_root_id=root.id,
        source_type="web",
        source_url="https://example.com/other",
    )
    session.add(doc)
    await session.flush()
    return doc


async def _other_tenant(session: AsyncSession) -> tuple[Tenant, CourseNode]:
    tenant = Tenant(name=f"other-tenant-{uuid.uuid4().hex[:8]}")
    session.add(tenant)
    await session.flush()
    root = make_root_course_node(tenant_id=tenant.id, title="Other", order=0)
    session.add(root)
    await session.flush()
    return tenant, root


def _met(item_id: str, quote: str) -> VerdictRecord:
    return VerdictRecord(
        item_id=item_id,
        item_kind=VerdictItemKind.CRITERION,
        weight=WeightCategory.MUST,
        verdict=VerdictValue.MET,
        model_verdict=VerdictValue.MET,
        quote=quote,
        quote_file="solution.py",
        quote_lines=(2, 3),
    )


def _not_met(item_id: str) -> VerdictRecord:
    return VerdictRecord(
        item_id=item_id,
        item_kind=VerdictItemKind.CRITERION,
        weight=WeightCategory.SHOULD,
        verdict=VerdictValue.NOT_MET,
        model_verdict=VerdictValue.NOT_MET,
        missing="Немає перевірки порожнього списку.",
    )


async def _write(
    session: AsyncSession,
    submission: HomeworkSubmission,
    records: list[VerdictRecord],
    *,
    source_id: uuid.UUID,
    layer: CriteriaLayer = CriteriaLayer.MODEL,
) -> None:
    await SubmissionVerdictRepository(session).replace_for_submission(
        tenant_id=submission.tenant_id,
        submission_id=submission.id,
        criteria_layer=layer,
        criteria_source_id=source_id,
        records=records,
    )


async def _previous(
    session: AsyncSession,
    submission: HomeworkSubmission,
    *,
    source_id: uuid.UUID,
    layer: CriteriaLayer = CriteriaLayer.MODEL,
    tenant_id: uuid.UUID | None = None,
) -> dict[str, SubmissionCriterionVerdict]:
    return await SubmissionVerdictRepository(session).previous_verdicts(
        tenant_id=tenant_id or submission.tenant_id,
        submission_id=submission.id,
        criteria_layer=layer,
        criteria_source_id=source_id,
    )


@pytest.fixture()
async def student(db_session: AsyncSession, seed_tenant: Tenant) -> Student:
    return await _student(db_session, seed_tenant)


@pytest.fixture()
async def first(
    db_session: AsyncSession,
    seed_tenant: Tenant,
    student: Student,
    seed_root_node: CourseNode,
    seed_material_entry: AuthoredDocument,
) -> HomeworkSubmission:
    return await _submission(
        db_session,
        tenant=seed_tenant,
        student=student,
        root=seed_root_node,
        doc=seed_material_entry,
    )


class TestReplaceForSubmission:
    async def test_the_records_are_written_with_the_list_address(
        self, db_session: AsyncSession, first: HomeworkSubmission
    ) -> None:
        source = uuid.uuid4()
        await _write(
            db_session, first, [_met("c1", "a = 1"), _not_met("c2")], source_id=source
        )

        rows = await SubmissionVerdictRepository(db_session).list_for_submission(
            tenant_id=first.tenant_id, submission_id=first.id
        )

        assert [(r.item_id, r.verdict) for r in rows] == [
            ("c1", "met"),
            ("c2", "not_met"),
        ]
        assert {(r.criteria_layer, r.criteria_source_id) for r in rows} == {
            ("model", source)
        }
        assert (rows[0].quote_line_start, rows[0].quote_line_end) == (2, 3)
        assert rows[1].missing == "Немає перевірки порожнього списку."

    async def test_a_repeat_write_leaves_one_set_of_rows(
        self, db_session: AsyncSession, first: HomeworkSubmission
    ) -> None:
        """A stage that runs again after a crash rewrites, it does not add."""
        source = uuid.uuid4()
        await _write(
            db_session, first, [_met("c1", "a = 1"), _not_met("c2")], source_id=source
        )
        await _write(db_session, first, [_not_met("c1")], source_id=source)

        rows = await SubmissionVerdictRepository(db_session).list_for_submission(
            tenant_id=first.tenant_id, submission_id=first.id
        )

        assert [(r.item_id, r.verdict) for r in rows] == [("c1", "not_met")]

    async def test_another_submissions_rows_are_left_alone(
        self,
        db_session: AsyncSession,
        seed_tenant: Tenant,
        student: Student,
        seed_root_node: CourseNode,
        seed_material_entry: AuthoredDocument,
        first: HomeworkSubmission,
    ) -> None:
        second = await _submission(
            db_session,
            tenant=seed_tenant,
            student=student,
            root=seed_root_node,
            doc=seed_material_entry,
        )
        source = uuid.uuid4()
        await _write(db_session, first, [_met("c1", "a = 1")], source_id=source)
        await _write(db_session, second, [_not_met("c1")], source_id=source)

        kept = await SubmissionVerdictRepository(db_session).list_for_submission(
            tenant_id=first.tenant_id, submission_id=first.id
        )

        assert [(r.item_id, r.verdict) for r in kept] == [("c1", "met")]

    async def test_the_safeguard_flag_follows_its_source(
        self, db_session: AsyncSession, first: HomeworkSubmission
    ) -> None:
        kept_from = uuid.uuid4()
        record = VerdictRecord(
            item_id="c1",
            item_kind=VerdictItemKind.CRITERION,
            weight=WeightCategory.MUST,
            verdict=VerdictValue.MET,
            model_verdict=VerdictValue.NOT_MET,
            quote="a = 1",
            quote_file="solution.py",
            quote_lines=(1, 1),
            safeguard_submission_id=kept_from,
        )
        await _write(db_session, first, [record], source_id=uuid.uuid4())

        (row,) = await SubmissionVerdictRepository(db_session).list_for_submission(
            tenant_id=first.tenant_id, submission_id=first.id
        )

        assert row.safeguard_fired is True
        assert row.safeguard_submission_id == kept_from
        assert (row.model_verdict, row.verdict) == ("not_met", "met")


class TestEveryReadIsBoundedByTheTenant:
    async def test_another_tenant_reads_no_verdicts(
        self, db_session: AsyncSession, first: HomeworkSubmission
    ) -> None:
        await _write(db_session, first, [_met("c1", "a = 1")], source_id=uuid.uuid4())
        stranger, _ = await _other_tenant(db_session)
        repo = SubmissionVerdictRepository(db_session)

        own = await repo.list_for_submission(
            tenant_id=first.tenant_id, submission_id=first.id
        )
        foreign = await repo.list_for_submission(
            tenant_id=stranger.id, submission_id=first.id
        )

        assert len(own) == 1  # the premise: there is something to hide
        assert foreign == []

    async def test_another_tenant_reads_no_previous_verdicts(
        self,
        db_session: AsyncSession,
        seed_tenant: Tenant,
        student: Student,
        seed_root_node: CourseNode,
        seed_material_entry: AuthoredDocument,
        first: HomeworkSubmission,
    ) -> None:
        source = uuid.uuid4()
        await _write(db_session, first, [_met("c1", "a = 1")], source_id=source)
        second = await _submission(
            db_session,
            tenant=seed_tenant,
            student=student,
            root=seed_root_node,
            doc=seed_material_entry,
        )
        stranger, _ = await _other_tenant(db_session)

        own = await _previous(db_session, second, source_id=source)
        foreign = await _previous(
            db_session, second, source_id=source, tenant_id=stranger.id
        )

        assert set(own) == {"c1"}
        assert foreign == {}

    async def test_another_tenant_reads_no_explanation(
        self, db_session: AsyncSession, first: HomeworkSubmission
    ) -> None:
        repo = SubmissionVerdictRepository(db_session)
        await repo.store_explanation(
            tenant_id=first.tenant_id,
            submission_id=first.id,
            language="ukr",
            body={"why": "Усе на місці."},
        )
        stranger, _ = await _other_tenant(db_session)

        own = await repo.get_explanation(
            tenant_id=first.tenant_id, submission_id=first.id
        )
        foreign = await repo.get_explanation(
            tenant_id=stranger.id, submission_id=first.id
        )

        assert own is not None
        assert foreign is None


class TestPreviousVerdicts:
    """What the resubmission safeguard reads: the last earlier verdict per item."""

    async def test_the_latest_earlier_submission_wins_per_item(
        self,
        db_session: AsyncSession,
        seed_tenant: Tenant,
        student: Student,
        seed_root_node: CourseNode,
        seed_material_entry: AuthoredDocument,
        first: HomeworkSubmission,
    ) -> None:
        source = uuid.uuid4()
        second = await _submission(
            db_session,
            tenant=seed_tenant,
            student=student,
            root=seed_root_node,
            doc=seed_material_entry,
        )
        third = await _submission(
            db_session,
            tenant=seed_tenant,
            student=student,
            root=seed_root_node,
            doc=seed_material_entry,
        )
        await _write(
            db_session,
            first,
            [_met("c1", "first"), _met("c2", "only first")],
            source_id=source,
        )
        await _write(db_session, second, [_not_met("c1")], source_id=source)

        previous = await _previous(db_session, third, source_id=source)

        # c1: the second submission is the latest earlier one — its "not met"
        # stands, not the first one's "met"; c2: only the first judged it.
        assert {item: row.verdict for item, row in previous.items()} == {
            "c1": "not_met",
            "c2": "met",
        }
        assert previous["c2"].submission_id == first.id

    async def test_a_later_submission_is_not_earlier(
        self,
        db_session: AsyncSession,
        seed_tenant: Tenant,
        student: Student,
        seed_root_node: CourseNode,
        seed_material_entry: AuthoredDocument,
        first: HomeworkSubmission,
    ) -> None:
        source = uuid.uuid4()
        later = await _submission(
            db_session,
            tenant=seed_tenant,
            student=student,
            root=seed_root_node,
            doc=seed_material_entry,
        )
        await _write(db_session, later, [_met("c1", "later")], source_id=source)

        assert await _previous(db_session, first, source_id=source) == {}
        # The premise, from the other side: the later one does see the first.
        await _write(db_session, first, [_met("c1", "first")], source_id=source)
        assert set(await _previous(db_session, later, source_id=source)) == {"c1"}

    async def test_the_submission_itself_is_not_its_own_past(
        self, db_session: AsyncSession, first: HomeworkSubmission
    ) -> None:
        source = uuid.uuid4()
        await _write(db_session, first, [_met("c1", "a = 1")], source_id=source)

        assert await _previous(db_session, first, source_id=source) == {}

    @pytest.mark.parametrize("differs_by", ["list", "layer"])
    async def test_another_list_is_not_the_same_list(
        self,
        db_session: AsyncSession,
        seed_tenant: Tenant,
        student: Student,
        seed_root_node: CourseNode,
        seed_material_entry: AuthoredDocument,
        first: HomeworkSubmission,
        differs_by: str,
    ) -> None:
        """Identifiers are stable within one list only (task 08, decision 21)."""
        source = uuid.uuid4()
        await _write(db_session, first, [_met("c1", "a = 1")], source_id=source)
        second = await _submission(
            db_session,
            tenant=seed_tenant,
            student=student,
            root=seed_root_node,
            doc=seed_material_entry,
        )

        same = await _previous(db_session, second, source_id=source)
        other = (
            await _previous(db_session, second, source_id=uuid.uuid4())
            if differs_by == "list"
            else await _previous(
                db_session, second, source_id=source, layer=CriteriaLayer.AUTHOR
            )
        )

        assert set(same) == {"c1"}
        assert other == {}

    async def test_another_student_is_not_this_students_past(
        self,
        db_session: AsyncSession,
        seed_tenant: Tenant,
        seed_root_node: CourseNode,
        seed_material_entry: AuthoredDocument,
        first: HomeworkSubmission,
    ) -> None:
        source = uuid.uuid4()
        await _write(db_session, first, [_met("c1", "a = 1")], source_id=source)
        someone_else = await _submission(
            db_session,
            tenant=seed_tenant,
            student=await _student(db_session, seed_tenant),
            root=seed_root_node,
            doc=seed_material_entry,
        )

        assert await _previous(db_session, someone_else, source_id=source) == {}

    async def test_another_task_is_not_this_tasks_past(
        self,
        db_session: AsyncSession,
        seed_tenant: Tenant,
        student: Student,
        seed_root_node: CourseNode,
        first: HomeworkSubmission,
    ) -> None:
        source = uuid.uuid4()
        await _write(db_session, first, [_met("c1", "a = 1")], source_id=source)
        elsewhere = await _submission(
            db_session,
            tenant=seed_tenant,
            student=student,
            root=seed_root_node,
            doc=await _other_task(db_session, seed_root_node),
        )

        assert await _previous(db_session, elsewhere, source_id=source) == {}

    async def test_a_soft_deleted_submission_does_not_count(
        self,
        db_session: AsyncSession,
        seed_tenant: Tenant,
        student: Student,
        seed_root_node: CourseNode,
        seed_material_entry: AuthoredDocument,
        first: HomeworkSubmission,
    ) -> None:
        source = uuid.uuid4()
        await _write(db_session, first, [_met("c1", "a = 1")], source_id=source)
        second = await _submission(
            db_session,
            tenant=seed_tenant,
            student=student,
            root=seed_root_node,
            doc=seed_material_entry,
        )
        assert set(await _previous(db_session, second, source_id=source)) == {"c1"}

        first.deleted_at = datetime.now(UTC)
        await db_session.flush()

        assert await _previous(db_session, second, source_id=source) == {}


class TestEachTenantConditionHoldsOnItsOwn:
    """The safeguard's read is bounded by the tenant three times over: on the
    verdict rows, on the submission asked about, and on the earlier one.

    With consistent data any one of the three would do, and a mutation that
    drops one of them stays green on every other test here. The database does
    not tie a verdict's tenant to its submission's, nor a submission's tenant to
    its student's — the mismatches below can only come from a writer's bug, and
    each test builds one of them, so each condition is proven on its own
    (``impl-rules#9``: an exemption argued from the shape of today's data is an
    exemption by form, not by area).
    """

    async def test_a_verdict_written_under_another_tenant_is_not_read(
        self,
        db_session: AsyncSession,
        seed_tenant: Tenant,
        student: Student,
        seed_root_node: CourseNode,
        seed_material_entry: AuthoredDocument,
        first: HomeworkSubmission,
    ) -> None:
        stranger, _ = await _other_tenant(db_session)
        source = uuid.uuid4()
        # The writer's bug: this tenant's submission, the stranger's tenant id.
        await SubmissionVerdictRepository(db_session).replace_for_submission(
            tenant_id=stranger.id,
            submission_id=first.id,
            criteria_layer=CriteriaLayer.MODEL,
            criteria_source_id=source,
            records=[_met("c1", "a = 1")],
        )
        second = await _submission(
            db_session,
            tenant=seed_tenant,
            student=student,
            root=seed_root_node,
            doc=seed_material_entry,
        )

        assert await _previous(db_session, second, source_id=source) == {}

    async def test_a_submission_of_another_tenant_reads_no_past(
        self,
        db_session: AsyncSession,
        seed_tenant: Tenant,
        student: Student,
        seed_root_node: CourseNode,
        seed_material_entry: AuthoredDocument,
    ) -> None:
        stranger, stranger_root = await _other_tenant(db_session)
        source = uuid.uuid4()
        # The stranger's own submission and verdicts — but naming this
        # tenant's student and task, as only a writer's bug could.
        theirs = await _submission(
            db_session,
            tenant=stranger,
            student=student,
            root=stranger_root,
            doc=seed_material_entry,
        )
        await _write(db_session, theirs, [_met("c1", "a = 1")], source_id=source)
        ours = await _submission(
            db_session,
            tenant=seed_tenant,
            student=student,
            root=seed_root_node,
            doc=seed_material_entry,
        )

        assert (
            await _previous(db_session, ours, source_id=source, tenant_id=stranger.id)
            == {}
        )

    async def test_an_earlier_submission_of_another_tenant_is_not_this_past(
        self,
        db_session: AsyncSession,
        seed_tenant: Tenant,
        student: Student,
        seed_root_node: CourseNode,
        seed_material_entry: AuthoredDocument,
    ) -> None:
        stranger, stranger_root = await _other_tenant(db_session)
        source = uuid.uuid4()
        theirs = await _submission(
            db_session,
            tenant=stranger,
            student=student,
            root=stranger_root,
            doc=seed_material_entry,
        )
        # The writer's bug: the stranger's submission, this tenant's verdicts.
        await SubmissionVerdictRepository(db_session).replace_for_submission(
            tenant_id=seed_tenant.id,
            submission_id=theirs.id,
            criteria_layer=CriteriaLayer.MODEL,
            criteria_source_id=source,
            records=[_met("c1", "a = 1")],
        )
        ours = await _submission(
            db_session,
            tenant=seed_tenant,
            student=student,
            root=seed_root_node,
            doc=seed_material_entry,
        )

        assert await _previous(db_session, ours, source_id=source) == {}


class TestTheRowsGoWithTheirSubmission:
    async def test_a_hard_delete_of_the_submission_takes_its_rows(
        self, db_session: AsyncSession, first: HomeworkSubmission
    ) -> None:
        await _write(db_session, first, [_met("c1", "a = 1")], source_id=uuid.uuid4())
        await SubmissionVerdictRepository(db_session).store_explanation(
            tenant_id=first.tenant_id,
            submission_id=first.id,
            language="ukr",
            body={"why": "x"},
        )

        await db_session.execute(
            delete(HomeworkSubmission).where(HomeworkSubmission.id == first.id)
        )

        for model in (SubmissionCriterionVerdict, SubmissionExplanation):
            count = await db_session.scalar(
                select(func.count())
                .select_from(model)
                .where(model.submission_id == first.id)
            )
            assert count == 0, model.__tablename__


class TestTheExplanation:
    async def test_a_repeat_store_replaces_the_answer(
        self, db_session: AsyncSession, first: HomeworkSubmission
    ) -> None:
        repo = SubmissionVerdictRepository(db_session)
        await repo.store_explanation(
            tenant_id=first.tenant_id,
            submission_id=first.id,
            language="ukr",
            body={"why": "перше"},
        )
        await repo.store_explanation(
            tenant_id=first.tenant_id,
            submission_id=first.id,
            language="eng",
            body={"why": "second"},
        )

        stored = await repo.get_explanation(
            tenant_id=first.tenant_id, submission_id=first.id
        )
        count = await db_session.scalar(
            select(func.count())
            .select_from(SubmissionExplanation)
            .where(SubmissionExplanation.submission_id == first.id)
        )

        assert count == 1
        assert stored is not None
        assert (stored.language, stored.body) == ("eng", {"why": "second"})

    async def test_another_tenants_answer_is_never_overwritten(
        self, db_session: AsyncSession, first: HomeworkSubmission
    ) -> None:
        repo = SubmissionVerdictRepository(db_session)
        await repo.store_explanation(
            tenant_id=first.tenant_id,
            submission_id=first.id,
            language="ukr",
            body={"why": "своє"},
        )
        stranger, _ = await _other_tenant(db_session)

        with pytest.raises(NoResultFound):
            await repo.store_explanation(
                tenant_id=stranger.id,
                submission_id=first.id,
                language="eng",
                body={"why": "foreign"},
            )

        stored = await repo.get_explanation(
            tenant_id=first.tenant_id, submission_id=first.id
        )
        assert stored is not None
        assert (stored.language, stored.body) == ("ukr", {"why": "своє"})


_FOUND = {
    "criteria": [
        {
            "item_id": "c2",
            "candidates": [
                {"segment_id": "s-1", "title": "Змінні середовища", "position": None}
            ],
        }
    ]
}


class TestTheCourseLinkCandidates:
    """Lock h (task 10, K4): one row per submission, replaced, gone with it."""

    async def test_what_is_stored_is_read_back(
        self, db_session: AsyncSession, first: HomeworkSubmission
    ) -> None:
        repo = SubmissionVerdictRepository(db_session)
        await repo.store_candidates(
            tenant_id=first.tenant_id, submission_id=first.id, body=_FOUND
        )

        stored = await repo.get_candidates(
            tenant_id=first.tenant_id, submission_id=first.id
        )

        assert stored is not None
        assert stored.body == _FOUND

    async def test_nothing_stored_reads_as_none(
        self, db_session: AsyncSession, first: HomeworkSubmission
    ) -> None:
        assert (
            await SubmissionVerdictRepository(db_session).get_candidates(
                tenant_id=first.tenant_id, submission_id=first.id
            )
            is None
        )

    async def test_a_repeat_store_replaces_the_row(
        self, db_session: AsyncSession, first: HomeworkSubmission
    ) -> None:
        repo = SubmissionVerdictRepository(db_session)
        await repo.store_candidates(
            tenant_id=first.tenant_id, submission_id=first.id, body=_FOUND
        )
        await repo.store_candidates(
            tenant_id=first.tenant_id, submission_id=first.id, body={"criteria": []}
        )

        stored = await repo.get_candidates(
            tenant_id=first.tenant_id, submission_id=first.id
        )
        count = await db_session.scalar(
            select(func.count())
            .select_from(SubmissionCourseLinkCandidates)
            .where(SubmissionCourseLinkCandidates.submission_id == first.id)
        )

        assert count == 1
        assert stored is not None
        assert stored.body == {"criteria": []}

    async def test_another_tenants_row_is_never_overwritten_nor_read(
        self, db_session: AsyncSession, first: HomeworkSubmission
    ) -> None:
        repo = SubmissionVerdictRepository(db_session)
        await repo.store_candidates(
            tenant_id=first.tenant_id, submission_id=first.id, body=_FOUND
        )
        stranger, _ = await _other_tenant(db_session)

        with pytest.raises(NoResultFound):
            await repo.store_candidates(
                tenant_id=stranger.id, submission_id=first.id, body={"criteria": []}
            )

        assert (
            await repo.get_candidates(tenant_id=stranger.id, submission_id=first.id)
            is None
        )
        stored = await repo.get_candidates(
            tenant_id=first.tenant_id, submission_id=first.id
        )
        assert stored is not None
        assert stored.body == _FOUND

    async def test_a_hard_delete_of_the_submission_takes_the_row(
        self, db_session: AsyncSession, first: HomeworkSubmission
    ) -> None:
        await SubmissionVerdictRepository(db_session).store_candidates(
            tenant_id=first.tenant_id, submission_id=first.id, body=_FOUND
        )

        await db_session.execute(
            delete(HomeworkSubmission).where(HomeworkSubmission.id == first.id)
        )

        count = await db_session.scalar(
            select(func.count())
            .select_from(SubmissionCourseLinkCandidates)
            .where(SubmissionCourseLinkCandidates.submission_id == first.id)
        )
        assert count == 0


@dataclass(frozen=True, slots=True)
class _Place:
    """Whose submissions, at which task: the four rows a submission names."""

    tenant: Tenant
    student: Student
    root: CourseNode
    doc: AuthoredDocument


@pytest.fixture()
def place(
    seed_tenant: Tenant,
    student: Student,
    seed_root_node: CourseNode,
    seed_material_entry: AuthoredDocument,
) -> _Place:
    return _Place(seed_tenant, student, seed_root_node, seed_material_entry)


async def _attempt(
    session: AsyncSession,
    at: _Place,
    *,
    status: str = "delivered",
    task_version: str | None = "v1",
    rows: list[VerdictRecord] | None = None,
) -> HomeworkSubmission:
    """A submission at ``task_version`` with ``status`` and, if given, rows."""
    submission = await _submission(
        session, tenant=at.tenant, student=at.student, root=at.root, doc=at.doc
    )
    submission.status = status
    submission.task_version = task_version
    await session.flush()
    if rows:
        await _write(session, submission, rows, source_id=uuid.uuid4())
    return submission


async def _earlier(
    session: AsyncSession, submission: HomeworkSubmission
) -> tuple[uuid.UUID, list[tuple[str, str]]] | None:
    """The attempt compared with, as (its id, its rows' items and verdicts)."""
    found = await SubmissionVerdictRepository(session).earlier_attempt(
        tenant_id=submission.tenant_id, submission_id=submission.id
    )
    if found is None:
        return None
    return found.submission_id, [(r.item_id, r.verdict) for r in found.rows]


class TestTheEarlierAttempt:
    """What the remarks of a review are compared with (task 12a, K2).

    The latest earlier attempt of the same student at the same task and the
    same version of it, that has verdict rows; ``None`` — nothing to compare
    with. Created in one transaction, the submissions are ordered by id.
    """

    async def test_the_latest_earlier_attempt_with_its_rows_in_order(
        self, db_session: AsyncSession, place: _Place
    ) -> None:
        await _attempt(db_session, place, rows=[_met("c1", "first")])
        second = await _attempt(
            db_session,
            place,
            status="completed",
            rows=[_not_met("c1"), _met("c2", "second")],
        )
        current = await _attempt(db_session, place, status="received")

        assert await _earlier(db_session, current) == (
            second.id,
            [("c1", "not_met"), ("c2", "met")],
        )

    async def test_a_copy_of_an_unchanged_work_is_passed_over(
        self, db_session: AsyncSession, place: _Place
    ) -> None:
        """The dedup's copy (``dedup_of``) has no rows: the attempt it
        repeated is the one compared with."""
        judged = await _attempt(db_session, place, rows=[_not_met("c1")])
        copy = await _attempt(db_session, place)
        copy.attempt_receipt = {"attempt_no": 2, "dedup_of": 1}
        await db_session.flush()
        current = await _attempt(db_session, place, status="received")

        assert await _earlier(db_session, current) == (judged.id, [("c1", "not_met")])

    async def test_another_version_of_the_task_is_nothing_to_compare_with(
        self, db_session: AsyncSession, place: _Place
    ) -> None:
        await _attempt(db_session, place, task_version="v0", rows=[_met("c1", "x")])
        current = await _attempt(db_session, place, status="received")

        assert await _earlier(db_session, current) is None

    async def test_an_attempt_at_another_version_between_is_passed_over(
        self, db_session: AsyncSession, place: _Place
    ) -> None:
        """The version is a condition of the attempt, as the rows are: an
        edit taken back makes the attempt before it the same version again."""
        same = await _attempt(db_session, place, rows=[_not_met("c1")])
        await _attempt(db_session, place, task_version="v2", rows=[_met("c1", "y")])
        current = await _attempt(db_session, place, status="received")

        assert await _earlier(db_session, current) == (same.id, [("c1", "not_met")])

    @pytest.mark.parametrize("status", ["received", "reviewing", "failed"])
    async def test_a_submission_in_flight_is_not_an_attempt(
        self, db_session: AsyncSession, place: _Place, status: str
    ) -> None:
        """Two submissions in flight: the other one already has its rows
        (its evaluation ran) but no review — only the completed attempt
        before both is compared with. A failed one is no attempt either."""
        completed = await _attempt(db_session, place, rows=[_not_met("c1")])
        await _attempt(db_session, place, status=status, rows=[_met("c1", "z")])
        current = await _attempt(db_session, place, status="received")

        assert await _earlier(db_session, current) == (
            completed.id,
            [("c1", "not_met")],
        )

    async def test_a_first_attempt_has_nothing_to_compare_with(
        self, db_session: AsyncSession, place: _Place
    ) -> None:
        current = await _attempt(db_session, place, status="received")

        assert await _earlier(db_session, current) is None

    async def test_an_unrecorded_version_is_never_the_same(
        self, db_session: AsyncSession, place: _Place
    ) -> None:
        """Before the ledger, or when the doors refused: no ``task_version``."""
        await _attempt(db_session, place, task_version=None, rows=[_not_met("c1")])
        current = await _attempt(
            db_session, place, status="received", task_version=None
        )

        assert await _earlier(db_session, current) is None

    async def test_a_later_or_deleted_attempt_is_not_compared_with(
        self, db_session: AsyncSession, place: _Place
    ) -> None:
        deleted = await _attempt(db_session, place, rows=[_not_met("c1")])
        deleted.deleted_at = datetime.now(UTC)
        current = await _attempt(db_session, place, status="received")
        await _attempt(db_session, place, rows=[_met("c1", "later")])

        assert await _earlier(db_session, current) is None

    async def test_another_student_task_or_tenant_is_not_this_past(
        self, db_session: AsyncSession, place: _Place
    ) -> None:
        someone_else = replace(place, student=await _student(db_session, place.tenant))
        another_task = replace(place, doc=await _other_task(db_session, place.root))
        await _attempt(db_session, someone_else, rows=[_not_met("c1")])
        await _attempt(db_session, another_task, rows=[_not_met("c1")])
        current = await _attempt(db_session, place, status="received")

        assert await _earlier(db_session, current) is None

        # The premise: the student's own earlier attempt, beside the others,
        # is found …
        judged = await _attempt(db_session, place, rows=[_not_met("c1")])
        later = await _attempt(db_session, place, status="received")
        assert await _earlier(db_session, later) == (judged.id, [("c1", "not_met")])
        # … and never through another tenant.
        stranger, _ = await _other_tenant(db_session)
        assert (
            await SubmissionVerdictRepository(db_session).earlier_attempt(
                tenant_id=stranger.id, submission_id=later.id
            )
            is None
        )


def _kept(item_id: str, quote: str, origin: uuid.UUID) -> VerdictRecord:
    """A row the safeguard kept: "met", the model said "not met"."""
    return VerdictRecord(
        item_id=item_id,
        item_kind=VerdictItemKind.CRITERION,
        weight=WeightCategory.MUST,
        verdict=VerdictValue.MET,
        model_verdict=VerdictValue.NOT_MET,
        quote=quote,
        quote_file="solution.py",
        quote_lines=(2, 3),
        safeguard_submission_id=origin,
    )


class TestOriginVerdicts:
    """Where the safeguard may keep a "met" from (task 13b, step 2): the
    latest earlier submission where the model itself said "met" — a row the
    safeguard kept is never an origin."""

    async def _origins(
        self,
        session: AsyncSession,
        submission: HomeworkSubmission,
        *,
        source_id: uuid.UUID,
        item_ids: tuple[str, ...] = ("c1", "c2"),
    ) -> dict[str, SubmissionCriterionVerdict]:
        return await SubmissionVerdictRepository(session).origin_verdicts(
            tenant_id=submission.tenant_id,
            submission_id=submission.id,
            criteria_layer=CriteriaLayer.MODEL,
            criteria_source_id=source_id,
            item_ids=item_ids,
        )

    async def _three(
        self,
        session: AsyncSession,
        tenant: Tenant,
        student: Student,
        root: CourseNode,
        doc: AuthoredDocument,
    ) -> tuple[HomeworkSubmission, HomeworkSubmission, HomeworkSubmission]:
        made = [
            await _submission(
                session, tenant=tenant, student=student, root=root, doc=doc
            )
            for _ in range(3)
        ]
        return made[0], made[1], made[2]

    async def test_a_kept_row_never_becomes_the_origin(
        self,
        db_session: AsyncSession,
        seed_tenant: Tenant,
        student: Student,
        seed_root_node: CourseNode,
        seed_material_entry: AuthoredDocument,
    ) -> None:
        source = uuid.uuid4()
        one, two, three = await self._three(
            db_session, seed_tenant, student, seed_root_node, seed_material_entry
        )
        await _write(db_session, one, [_met("c1", "the model's own")], source_id=source)
        await _write(
            db_session, two, [_kept("c1", "the model's own", one.id)], source_id=source
        )

        origins = await self._origins(db_session, three, source_id=source)
        previous = await _previous(db_session, three, source_id=source)

        assert origins["c1"].submission_id == one.id
        assert (origins["c1"].quote_file, origins["c1"].quote_line_start) == (
            "solution.py",
            2,
        )
        # The premise: the latest earlier verdict is the kept one.
        assert previous["c1"].submission_id == two.id
        assert previous["c1"].safeguard_fired is True

    async def test_the_latest_of_the_models_own_mets_wins(
        self,
        db_session: AsyncSession,
        seed_tenant: Tenant,
        student: Student,
        seed_root_node: CourseNode,
        seed_material_entry: AuthoredDocument,
    ) -> None:
        source = uuid.uuid4()
        one, two, three = await self._three(
            db_session, seed_tenant, student, seed_root_node, seed_material_entry
        )
        await _write(
            db_session,
            one,
            [_met("c1", "first"), _met("c2", "c2 first")],
            source_id=source,
        )
        await _write(
            db_session, two, [_met("c1", "second"), _not_met("c2")], source_id=source
        )

        origins = await self._origins(db_session, three, source_id=source)

        assert {item: row.submission_id for item, row in origins.items()} == {
            "c1": two.id,
            "c2": one.id,
        }

    async def test_only_the_items_asked_about_and_only_this_list(
        self,
        db_session: AsyncSession,
        seed_tenant: Tenant,
        student: Student,
        seed_root_node: CourseNode,
        seed_material_entry: AuthoredDocument,
    ) -> None:
        source, other = uuid.uuid4(), uuid.uuid4()
        one, _two, three = await self._three(
            db_session, seed_tenant, student, seed_root_node, seed_material_entry
        )
        await _write(
            db_session, one, [_met("c1", "a"), _met("c2", "b")], source_id=source
        )

        assert set(
            await self._origins(db_session, three, source_id=source, item_ids=("c2",))
        ) == {"c2"}
        assert (
            await self._origins(db_session, three, source_id=source, item_ids=()) == {}
        )
        assert await self._origins(db_session, three, source_id=other) == {}

    async def test_a_later_submission_is_no_origin(
        self,
        db_session: AsyncSession,
        seed_tenant: Tenant,
        student: Student,
        seed_root_node: CourseNode,
        seed_material_entry: AuthoredDocument,
    ) -> None:
        source = uuid.uuid4()
        one, _two, three = await self._three(
            db_session, seed_tenant, student, seed_root_node, seed_material_entry
        )
        await _write(db_session, three, [_met("c1", "later")], source_id=source)

        assert await self._origins(db_session, one, source_id=source) == {}
