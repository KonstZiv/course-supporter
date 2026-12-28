"""Б-1: a deleted task is named shortly in the three spending reports (live DB).

One school with one course and four documents, each with a review the student
paid (the platform's cost report by task, the partner's report) and one the
author paid under a rule (the platform's report, the author's spending): an
assignment deleted now, a test written in the system deleted now, a document
deleted long ago whose title the deletion of that time left, and a live one.

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.billing import ledger, partner_report, spending
from course_supporter.billing.accounts import (
    get_or_create_author_account,
    get_or_create_student_account,
)
from course_supporter.billing.costs import build_cost_report
from course_supporter.billing.kinds import ActionKind, PayerSource
from course_supporter.storage.cascade import scrub_authored_document
from course_supporter.storage.orm import (
    AuthoredDocument,
    CourseNode,
    HomeworkSubmission,
    Student,
    Tenant,
)
from tests._helpers.billing_cleanup import drop_billing_of_tenant
from tests._helpers.course_node_factory import make_root_course_node

pytestmark = pytest.mark.requires_db

Factory = async_sessionmaker[AsyncSession]

FROM, TO = date(2026, 10, 1), date(2026, 10, 31)
IN_OCTOBER = datetime(2026, 10, 15, 12, tzinfo=UTC)
BOUGHT = datetime(2026, 9, 1, tzinfo=UTC)
DELETED_AT = datetime(2026, 11, 3, 1, 30, tzinfo=timezone(timedelta(hours=3)))
"""2 November in UTC, 3 November on the author's clock: the report says UTC."""
LONG_AGO = datetime(2026, 5, 20, 9, tzinfo=UTC)

STUDENTS_UNITS, AUTHORS_UNITS = 10, 7


@dataclass(frozen=True)
class School:
    tenant_id: uuid.UUID
    author: uuid.UUID
    names: dict[uuid.UUID, str]
    """Each document and the name the reports call it by."""


@pytest.fixture()
async def school(session_factory: Factory) -> AsyncGenerator[School]:
    async with session_factory() as session:
        tenant = Tenant(name=f"b1-titles-{uuid.uuid4().hex[:8]}")
        session.add(tenant)
        await session.flush()
        course = make_root_course_node(tenant_id=tenant.id, title="Курс", order=0)
        session.add(course)
        await session.flush()

        def doc(title: str, *, source_type: str = "text") -> AuthoredDocument:
            return AuthoredDocument(
                course_node_id=course.id,
                course_root_id=course.id,
                source_type=source_type,
                source_url=f"https://example.com/{uuid.uuid4().hex}",
                title=title,
                task_type="test" if source_type == "test_object" else "task",
            )

        assignment = doc("Завдання")
        test = doc("Тест", source_type="test_object")
        old = doc("Стара назва")
        alive = doc("Живе завдання")
        student = Student(tenant_id=tenant.id, external_id=f"s-{uuid.uuid4().hex[:8]}")
        session.add_all([assignment, test, old, alive, student])
        await session.flush()
        for deleted in (assignment, test):
            await scrub_authored_document(deleted)
            deleted.deleted_at = DELETED_AT
        old.deleted_at = LONG_AGO

        author = await get_or_create_author_account(session, tenant_id=tenant.id)
        paying = await get_or_create_student_account(
            session, tenant_id=tenant.id, student_id=student.id
        )
        for account in (author.id, paying.id):
            await ledger.credit_purchase(
                session,
                account_id=account,
                units=1000,
                amount_paid_minor=500,
                currency="EUR",
                provider="fake",
                now=BOUGHT,
            )
        for task in (assignment, test, old, alive):
            for payer, units, source in (
                (paying.id, STUDENTS_UNITS, PayerSource.DEFAULT),
                (author.id, AUTHORS_UNITS, PayerSource.COURSE_RULE),
            ):
                submission = HomeworkSubmission(
                    tenant_id=tenant.id,
                    student_id=student.id,
                    course_node_id=course.id,
                    node_id=course.id,
                    authored_document_id=task.id,
                    file_url="s3://bucket/work.py",
                    file_type="text/plain",
                    original_filename="work.py",
                    status="completed",
                )
                session.add(submission)
                await session.flush()
                await ledger.settle(
                    session,
                    action_kind=ActionKind.REVIEW,
                    action_key=str(submission.id),
                    fact_units=units,
                    beneficiary_account_id=paying.id,
                    payer_source=source,
                    account_id=payer,
                    now=IN_OCTOBER,
                )
        await session.commit()
        made = School(
            tenant.id,
            author.id,
            {
                assignment.id: "видалене завдання (02.11.2026)",
                test.id: "видалене завдання (02.11.2026)",
                old.id: "видалене завдання (20.05.2026)",
                alive.id: "Живе завдання",
            },
        )
    yield made
    await drop_billing_of_tenant(session_factory, made.tenant_id)
    async with session_factory() as session:
        for model in (HomeworkSubmission, Student):
            await session.execute(
                delete(model).where(model.tenant_id == made.tenant_id)
            )
        await session.execute(
            delete(AuthoredDocument).where(AuthoredDocument.id.in_(made.names))
        )
        await session.execute(
            delete(CourseNode).where(CourseNode.tenant_id == made.tenant_id)
        )
        await session.execute(delete(Tenant).where(Tenant.id == made.tenant_id))
        await session.commit()


async def test_the_platforms_cost_report(
    session_factory: Factory, school: School
) -> None:
    async with session_factory() as session:
        report = await build_cost_report(
            session,
            from_date=FROM,
            to_date=TO,
            tenant_id=school.tenant_id,
            by="task",
        )

    assert {
        row.authored_document_id: (
            row.task_title,
            row.units.students_units,
            row.units.author_units,
        )
        for row in report.tasks
    } == {
        doc: (name, STUDENTS_UNITS, AUTHORS_UNITS) for doc, name in school.names.items()
    }


async def test_the_authors_spending(session_factory: Factory, school: School) -> None:
    async with session_factory() as session:
        found = await spending.author_spending(
            session, account_id=school.author, from_date=FROM, to_date=TO
        )

    (course,) = found.courses
    assert {
        task.authored_document_id: (task.title, task.reviews, task.units.billed_units)
        for task in course.tasks
    } == {doc: (name, 1, AUTHORS_UNITS) for doc, name in school.names.items()}


async def test_the_partners_report(session_factory: Factory, school: School) -> None:
    async with session_factory() as session:
        report = await partner_report.partner_report(
            session, tenant_id=school.tenant_id, month=FROM, fee_tariffs={}
        )

    (course,) = report.courses
    assert {
        task.authored_document_id: (task.title, task.figures.reviews)
        for task in course.tasks
    } == {doc: (name, 1) for doc, name in school.names.items()}
