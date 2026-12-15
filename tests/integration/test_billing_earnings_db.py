"""Б-2 03.12, step 2: the cost, the money and the earnings by month (live DB).

``billing.earnings`` reads one month at a time; ``scripts/billing_admin.py
earnings`` prints it; ``owner-summary`` puts it on one page with step 1. The
locks are named by the letters of the task, transliterated in the test names:

(а) ``test_a_…``  the cost agrees with ``costs`` (a school, a course, a student);
(б) ``test_b_…``  the students' money, tax and fee agree with ``partner-report``;
    the author's account apart;
(в) ``test_v_…``  the earnings: after the tax and the fee minus the dollars at
    the settings' rate, rounded once per row;
(г) ``test_g_…``  no rate — a mark, no earnings; no tax — a mark and a count;
(ґ) ``test_gg_…`` the months' edges, UTC, both inclusive;
(д) ``test_d_…``  burned paid units apart, not in the earnings; gifts carry no money;
(е) ``test_e_…``  the link: a review → a course and a student, a processing → a
    course, an action of no course → "without a course";
(є) ``test_ye_…`` service students left out and counted, back with the flag;
(ж) ``test_zh_…`` ``--tenant``: another school never in, the tenant in the queries;
(з) ``test_z_…``  names only with ``--names``, e-mails never;
(и) ``test_y_…``  the page: one file, months and levels nested, money and units
    in tables of their own in both sections, the notes; a future month refused.

(і) — the suites of ``costs``, ``partner-report``, the students' money and step 1
— are run unchanged.

The journal is written by the ledger itself at fixed instants, so the months are
exact whatever day the test runs on. Requires ``docker compose up -d``; run with
``--run-db``.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from fractions import Fraction
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
from scripts import billing_admin
from sqlalchemy import delete, event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.billing import earnings, expiry, ledger, partner_report
from course_supporter.billing import provider_figures as figures_of_provider
from course_supporter.billing.accounts import (
    get_or_create_author_account,
    get_or_create_student_account,
)
from course_supporter.billing.costs import build_cost_report
from course_supporter.billing.errors import BillingInvalidError
from course_supporter.billing.exchange_rates import ExchangeRates, load_exchange_rates
from course_supporter.billing.kinds import ActionKind, PayerSource
from course_supporter.billing.owner_page import earnings_marks
from course_supporter.billing.payments.catalog import FeeTariff
from course_supporter.billing.payments.creem import CREEM
from course_supporter.call_outcome import RequestKind
from course_supporter.cost_kinds import CostKind, TariffWindow
from course_supporter.jobs.job_type import JOB_SUBJECT_TYPE, JobType
from course_supporter.storage.orm import (
    AuthoredDocument,
    CourseNode,
    ExternalServiceCall,
    HomeworkSubmission,
    Job,
    Student,
    Tenant,
)
from tests._helpers.billing_cleanup import drop_billing_of_tenant
from tests._helpers.course_node_factory import make_root_course_node

pytestmark = pytest.mark.requires_db

Factory = async_sessionmaker[AsyncSession]
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.")

OCT = date(2026, 10, 1)
NOV = date(2026, 11, 1)
IN_OCT = datetime(2026, 10, 15, 12, tzinfo=UTC)
SEP_1 = datetime(2026, 9, 1, tzinfo=UTC)
NOW = datetime(2026, 12, 3, 10, tzinfo=UTC)

TARIFFS = {CREEM: FeeTariff(percent=Decimal("3.9"), fixed_minor={"EUR": 37, "USD": 40})}
"""Creem's tariff with a fixed part in EUR (37 cents, as the owner set it)."""

RATES = load_exchange_rates()
"""The rates as shipped: 1 € = 1.0907 $ (the ECB's, 2026-12-01)."""


# ── A school ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Course:
    node: uuid.UUID
    task: uuid.UUID
    material: uuid.UUID


@dataclass(frozen=True)
class School:
    tenant_id: uuid.UUID
    name: str
    author: uuid.UUID
    courses: dict[str, Course]
    students: dict[str, uuid.UUID]
    accounts: dict[str, uuid.UUID]


async def _make_school(
    factory: Factory, courses: list[str], students: dict[str, bool]
) -> School:
    """A tenant, its courses (a homework task and a material each), its
    students (``True``: a service one) with an e-mail in their metadata."""
    async with factory() as session:
        tenant = Tenant(name=f"b2-earn-{uuid.uuid4().hex[:8]}")
        session.add(tenant)
        await session.flush()
        nodes = {
            title: make_root_course_node(tenant_id=tenant.id, title=title, order=i)
            for i, title in enumerate(courses)
        }
        session.add_all(nodes.values())
        await session.flush()

        def document(
            node: CourseNode, title: str, kind: str | None
        ) -> AuthoredDocument:
            return AuthoredDocument(
                course_node_id=node.id,
                course_root_id=node.id,
                source_type="text",
                source_url=f"https://example.com/{uuid.uuid4().hex}",
                title=title,
                task_type=kind,
            )

        tasks = {t: document(n, f"Завдання {t}", "task") for t, n in nodes.items()}
        materials = {t: document(n, f"Матеріал {t}", None) for t, n in nodes.items()}
        session.add_all([*tasks.values(), *materials.values()])
        rows = {
            key: Student(
                tenant_id=tenant.id,
                external_id=f"{key}-{uuid.uuid4().hex[:8]}",
                display_name=f"Олеся-{key}",
                is_test_student=service,
                metadata_={"email": f"{key}@example.com"},
            )
            for key, service in students.items()
        }
        session.add_all(rows.values())
        await session.flush()
        author = await get_or_create_author_account(session, tenant_id=tenant.id)
        accounts = {
            key: (
                await get_or_create_student_account(
                    session, tenant_id=tenant.id, student_id=student.id
                )
            ).id
            for key, student in rows.items()
        }
        await session.commit()
        return School(
            tenant_id=tenant.id,
            name=tenant.name,
            author=author.id,
            courses={
                t: Course(nodes[t].id, tasks[t].id, materials[t].id) for t in nodes
            },
            students={key: row.id for key, row in rows.items()},
            accounts=accounts,
        )


async def _drop_school(factory: Factory, school: School) -> None:
    async with factory() as session:
        jobs = select(Job.id).where(Job.tenant_id == school.tenant_id)
        await session.execute(
            delete(ExternalServiceCall).where(ExternalServiceCall.job_id.in_(jobs))
        )
        await session.execute(delete(Job).where(Job.tenant_id == school.tenant_id))
        await session.execute(
            delete(HomeworkSubmission).where(
                HomeworkSubmission.tenant_id == school.tenant_id
            )
        )
        await session.commit()
    await drop_billing_of_tenant(factory, school.tenant_id)
    async with factory() as session:
        roots = [c.node for c in school.courses.values()]
        await session.execute(
            delete(AuthoredDocument).where(AuthoredDocument.course_root_id.in_(roots))
        )
        await session.execute(delete(CourseNode).where(CourseNode.id.in_(roots)))
        await session.execute(
            delete(Student).where(Student.tenant_id == school.tenant_id)
        )
        await session.execute(delete(Tenant).where(Tenant.id == school.tenant_id))
        await session.commit()


@pytest.fixture()
async def schools(session_factory: Factory) -> AsyncGenerator[list[School]]:
    made: list[School] = []
    yield made
    for school in made:
        await _drop_school(session_factory, school)


async def _school(
    factory: Factory,
    schools: list[School],
    courses: list[str],
    students: dict[str, bool],
) -> School:
    school = await _make_school(factory, courses, students)
    schools.append(school)
    return school


# ── The journal and the register ───────────────────────────────────────


async def _buy(
    factory: Factory,
    account: uuid.UUID,
    *,
    units: int,
    paid: int,
    currency: str = "EUR",
    at: datetime = SEP_1,
    tax: int | None = None,
    fee: int | None = None,
) -> uuid.UUID:
    """A Creem purchase on the account; ``tax``, ``fee`` — what Creem told."""
    order = f"ord_{uuid.uuid4().hex[:16]}"
    async with factory() as session:
        credit = await ledger.credit_purchase(
            session,
            account_id=account,
            units=units,
            amount_paid_minor=paid,
            currency=currency,
            provider=CREEM,
            provider_transaction_id=order,
            provider_line_id=order,
            now=at,
        )
        if tax is not None or fee is not None:
            await figures_of_provider.record_from_purchase(
                session, batch=credit.batch, tax_minor=tax, fee_minor=fee, now=at
            )
        await session.commit()
        return credit.batch.id


async def _gift(factory: Factory, account: uuid.UUID, units: int) -> None:
    async with factory() as session:
        await ledger.credit_admin(
            session,
            account_id=account,
            units=units,
            reason="pilot",
            actor="t",
            now=SEP_1,
        )
        await session.commit()


async def _review(
    factory: Factory,
    school: School,
    who: str,
    course: str,
    units: int,
    *,
    at: datetime = IN_OCT,
    author_pays: bool = False,
) -> uuid.UUID:
    """A review of the student's work on the course's task, settled to
    ``units`` on their own account — or on the author's under a rule."""
    c = school.courses[course]
    async with factory() as session:
        submission = HomeworkSubmission(
            tenant_id=school.tenant_id,
            student_id=school.students[who],
            course_node_id=c.node,
            node_id=c.node,
            authored_document_id=c.task,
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
            beneficiary_account_id=school.accounts[who],
            payer_source=PayerSource.COURSE_RULE
            if author_pays
            else PayerSource.DEFAULT,
            account_id=school.author if author_pays else school.accounts[who],
            now=at,
        )
        await session.commit()
        return submission.id


async def _job(
    factory: Factory,
    school: School,
    course: str,
    job_type: JobType,
    subject: uuid.UUID,
) -> uuid.UUID:
    async with factory() as session:
        job = Job(
            tenant_id=school.tenant_id,
            course_node_id=school.courses[course].node,
            job_type=job_type.value,
            subject_type=JOB_SUBJECT_TYPE[job_type],
            subject_id=subject,
            status="complete",
        )
        session.add(job)
        await session.commit()
        return job.id


async def _processing(
    factory: Factory,
    school: School,
    course: str,
    units: int,
    *,
    at: datetime = IN_OCT,
    linked: bool = True,
) -> uuid.UUID:
    """The processing of the course's material (``linked``) — or of a document
    that is gone (no course) — paid by the author's account."""
    subject = school.courses[course].material if linked else uuid.uuid4()
    job = await _job(factory, school, course, JobType.DOCUMENT_PROCESSING, subject)
    async with factory() as session:
        await ledger.settle(
            session,
            action_kind=ActionKind.PROCESSING,
            action_key=str(job),
            fact_units=units,
            beneficiary_account_id=school.author,
            payer_source=PayerSource.DEFAULT,
            account_id=school.author,
            now=at,
        )
        await session.commit()
    return job


async def _calls(
    factory: Factory,
    job: uuid.UUID,
    calls: Sequence[
        tuple[str, CostKind, str | None]
        | tuple[str, CostKind, str | None, RequestKind | None]
    ],
    *,
    at: datetime = IN_OCT,
) -> None:
    """Calls of the job: ``(action, kind, usd)`` or with ``request_kind``."""
    async with factory() as session:
        for item in calls:
            action, kind, usd = item[:3]
            request_kind = item[3] if len(item) == 4 else None
            exact = kind == CostKind.EXACT
            session.add(
                ExternalServiceCall(
                    job_id=job,
                    action=action,
                    provider="gemini",
                    model_id="gemini-2.5-flash",
                    success=True,
                    request_kind=None if request_kind is None else request_kind.value,
                    cost_usd=Decimal(usd) if usd is not None else None,
                    cost_kind=kind.value,
                    catalog_version="test-catalog" if exact else None,
                    tariff_window=TariffWindow.FLAT.value if exact else None,
                    call_started_at=at,
                    created_at=at,
                )
            )
        await session.commit()


async def _review_calls(
    factory: Factory,
    school: School,
    course: str,
    submission: uuid.UUID,
    calls: Sequence[
        tuple[str, CostKind, str | None]
        | tuple[str, CostKind, str | None, RequestKind | None]
    ],
) -> None:
    job = await _job(factory, school, course, JobType.HOMEWORK_PROCESSING, submission)
    await _calls(factory, job, calls)


async def _report(
    factory: Factory,
    school: School | None,
    *months: date,
    rates: ExchangeRates = RATES,
    **flags: Any,
) -> earnings.EarningsReport:
    async with factory() as session:
        return await earnings.build_earnings(
            session,
            months=months or (OCT,),
            tenant_id=None if school is None else school.tenant_id,
            rates=rates,
            fee_tariffs=TARIFFS,
            **flags,
        )


def _only(report: earnings.EarningsReport) -> earnings.SchoolRow:
    [month] = report.months
    [school] = month.schools
    return school


def _course(school: earnings.SchoolRow, node: uuid.UUID | None) -> earnings.CourseRow:
    [found] = [c for c in school.courses if c.course_node_id == node]
    return found


def _student(school: earnings.SchoolRow, student: uuid.UUID) -> earnings.StudentRow:
    [found] = [s for s in school.students if s.student_id == student]
    return found


def _eur(figures: earnings.EarningsFigures) -> earnings.CurrencyLine:
    line = figures.line("EUR")
    assert line is not None
    return line


async def _cli(factory: Factory, *argv: str) -> str:
    """One command of ``billing_admin`` in a transaction of its own, as ``run``."""
    args = billing_admin.build_parser().parse_args(list(argv))
    async with factory() as session, session.begin():
        return str(await billing_admin.COMMANDS[args.command](session, args))


# ── (а) the cost is the cost report's ──────────────────────────────────


async def test_a_the_cost_of_a_school_course_and_student_is_the_cost_reports(
    session_factory: Factory, schools: list[School]
) -> None:
    """(а) A school's month: ``cost_usd``, ``platform_usd`` and ``unknown_calls``
    are the cost report's author row; a course's — its task rows summed; a
    student's — the student row; nothing counted again."""
    school = await _school(
        session_factory, schools, ["Python", "SQL"], {"ann": False, "bob": False}
    )
    await _buy(session_factory, school.accounts["ann"], units=100, paid=1210)
    await _buy(session_factory, school.accounts["bob"], units=100, paid=1210)
    await _buy(session_factory, school.author, units=100, paid=1210)
    ann = await _review(session_factory, school, "ann", "Python", 10)
    bob = await _review(session_factory, school, "bob", "SQL", 20)
    await _review_calls(
        session_factory,
        school,
        "Python",
        ann,
        [
            ("review", CostKind.EXACT, "0.120000"),
            ("reply_safety", CostKind.EXACT, "0.010000"),  # the platform's
            ("criteria_decomposition", CostKind.ESTIMATED, "0.050000"),
            ("review", CostKind.UNKNOWN, None),
        ],
    )
    await _review_calls(
        session_factory, school, "SQL", bob, [("review", CostKind.ESTIMATED, "0.3")]
    )
    job = await _processing(session_factory, school, "SQL", 5)
    await _calls(session_factory, job, [("ingest_pdf", CostKind.EXACT, "1.000001")])

    report = await _report(session_factory, school)
    row = _only(report)
    async with session_factory() as session:
        both = await build_cost_report(
            session,
            from_date=OCT,
            to_date=date(2026, 10, 31),
            tenant_id=school.tenant_id,
        )
        by_task = await build_cost_report(
            session,
            from_date=OCT,
            to_date=date(2026, 10, 31),
            tenant_id=school.tenant_id,
            by="task",
        )
    [author] = both.authors
    assert (row.figures.cost_usd, row.figures.platform_usd) == (
        author.spend.known_usd,
        author.spend.platform_usd,
    )
    assert row.figures.unknown_calls == author.spend.unknown_calls == 1
    assert row.figures.cost_usd == Decimal("1.480001")
    assert row.figures.platform_usd == Decimal("0.01")
    assert report.months[0].totals.cost_usd == both.authors_total.spend.known_usd

    for course in school.courses.values():
        mine = _course(row, course.node).figures
        theirs = [t.spend for t in by_task.tasks if t.course_node_id == course.node]
        assert mine.cost_usd == sum((s.known_usd for s in theirs), Decimal(0))
        assert mine.platform_usd == sum((s.platform_usd for s in theirs), Decimal(0))
        assert mine.unknown_calls == sum(s.unknown_calls for s in theirs)
    assert _course(row, school.courses["SQL"].node).figures.cost_usd == Decimal(
        "1.300001"
    )

    for who in ("ann", "bob"):
        student = _student(row, school.students[who]).figures
        [cost_row] = [s for s in both.students if s.student_id == school.students[who]]
        assert (student.cost_usd, student.platform_usd, student.unknown_calls) == (
            cost_row.spend.known_usd,
            cost_row.spend.platform_usd,
            cost_row.spend.unknown_calls,
        )
    # the preparation stage inside the review is the task's, not the student's
    assert _student(row, school.students["ann"]).figures.cost_usd == Decimal("0.13")


# ── (б) the students' money is the partner report's ───────────────────


async def test_b_the_students_money_tax_and_fee_are_the_partner_reports(
    session_factory: Factory, schools: list[School]
) -> None:
    """(б) The money, tax and fee of the reviews the students paid from their
    own accounts are the partner report's; the rest of the school's money is
    the author's account, shown apart."""
    school = await _school(
        session_factory, schools, ["Python"], {"ann": False, "bob": False}
    )
    await _buy(session_factory, school.accounts["ann"], units=100, paid=1210, tax=210)
    await _buy(session_factory, school.accounts["bob"], units=30, paid=1000, tax=173)
    await _buy(session_factory, school.author, units=200, paid=2420, tax=420)
    await _review(session_factory, school, "ann", "Python", 33)
    await _review(session_factory, school, "ann", "Python", 17)
    await _review(session_factory, school, "bob", "Python", 7)
    await _review(session_factory, school, "bob", "Python", 11, author_pays=True)
    await _processing(session_factory, school, "Python", 40)

    row = _only(await _report(session_factory, school))
    async with session_factory() as session:
        partner = await partner_report.partner_report(
            session, tenant_id=school.tenant_id, month=OCT, fee_tariffs=TARIFFS
        )
    theirs = next(m for m in partner.totals.money if m.currency == "EUR")
    mine = _eur(row.figures)
    assert (
        mine.students.gross_minor,
        mine.students.tax_minor,
        mine.students.fee_minor,
        mine.students.net_minor,
    ) == (theirs.gross_minor, theirs.tax_minor, theirs.fee_minor, theirs.net_minor)
    # ann 50/100 of 1210, bob 7/30 of 1000
    assert theirs.gross_minor == round(Fraction(605) + Fraction(7000, 30))
    # the author: 11 + 40 units of 200 for 2420
    assert mine.author.gross_minor == 617
    assert mine.total.gross_minor == mine.students.gross_minor + mine.author.gross_minor
    assert mine.total.gross_minor - partner.totals.money[0].gross_minor == 617
    assert row.figures.paid_units == 33 + 17 + 7 + 11 + 40


# ── (в) the earnings ───────────────────────────────────────────────────


async def test_v_the_earnings_are_after_tax_and_fee_minus_dollars_in_euro(
    session_factory: Factory, schools: list[School]
) -> None:
    """(в) An EUR purchase with its tax and fee, dollars of the calls: the
    earnings are after the tax and the fee minus the dollars ÷ 1.0907, rounded
    once on the row (half a cent here: once — up; twice — down)."""
    school = await _school(session_factory, schools, ["Python"], {"ann": False})
    await _buy(session_factory, school.accounts["ann"], units=100, paid=1210, tax=210)
    sub = await _review(session_factory, school, "ann", "Python", 50)
    # 100.5 euro cents exactly: 1.0961535 $ = 100.5 x 1.0907 / 100
    await _review_calls(
        session_factory,
        school,
        "Python",
        sub,
        [("review", CostKind.EXACT, "1.0961535")],
    )
    row = _only(await _report(session_factory, school))
    line = _eur(row.figures)
    # 50 of 100 units: 605 got; tax 105; fee (round(1210 x 3.9 %) + 37) / 2 = 42
    assert (line.total.gross_minor, line.total.tax_minor, line.total.fee_minor) == (
        605,
        105,
        42,
    )
    assert line.total.net_minor == 458
    assert row.figures.cost_usd == Decimal("1.0961535")
    assert row.figures.earnings_minor == 358  # round_half_up(458 - 100.5)
    assert row.figures.no_rate == () and not row.figures.tax_unknown
    for level in (row.courses[0].figures, row.students[0].figures):
        assert level.earnings_minor == 358


async def test_v_zero_amount_eur_batch_has_zero_tariff_fee(
    session_factory: Factory, schools: list[School]
) -> None:
    """(в) A 0 EUR purchase (100% discount code) has 0 tariff fee in EUR."""
    school = await _school(session_factory, schools, ["Python"], {"ann": False})
    await _buy(session_factory, school.accounts["ann"], units=100, paid=0, tax=0)
    await _review(session_factory, school, "ann", "Python", 40)

    row = _only(await _report(session_factory, school))
    line = _eur(row.figures)
    assert (line.total.gross_minor, line.total.tax_minor, line.total.fee_minor) == (
        0,
        0,
        0,
    )
    assert line.total.net_minor == 0


async def test_v_the_platform_share_of_the_cost_is_subtracted_from_the_earnings(
    session_factory: Factory, schools: list[School]
) -> None:
    """(в) The platform's own share (``platform_usd``, e.g. an infra retry)
    is part of ``known_usd`` and is real platform spend, so the earnings
    subtract all of ``known_usd`` ÷ 1.0907, not just ``known_usd - platform_usd``."""
    school = await _school(session_factory, schools, ["Python"], {"ann": False})
    await _buy(session_factory, school.accounts["ann"], units=100, paid=1210, tax=210)
    sub = await _review(session_factory, school, "ann", "Python", 50)
    # 50.00 euro cents (payer's) + 50.00 euro cents (infra retry, platform's) = 1.00 €
    await _review_calls(
        session_factory,
        school,
        "Python",
        sub,
        [
            ("review", CostKind.EXACT, "0.54535", RequestKind.FIRST),
            ("review", CostKind.EXACT, "0.54535", RequestKind.INFRA_RETRY),
        ],
    )
    report = await _report(session_factory, school)
    row = _only(report)
    line = _eur(row.figures)
    assert line.total.net_minor == 458
    assert row.figures.cost_usd == Decimal("1.09070")
    assert row.figures.platform_usd == Decimal("0.54535")
    assert row.figures.earnings_minor == 358  # 458 - 100, not 458 - 50
    for level in (
        report.months[0].totals,
        row.courses[0].figures,
        row.students[0].figures,
    ):
        assert level.platform_usd == Decimal("0.54535")
        assert level.earnings_minor == 358


async def test_v_dollars_of_money_are_converted_by_the_same_rate(
    session_factory: Factory, schools: list[School]
) -> None:
    """(в) Money paid in dollars is brought to euro by the same rate; the
    currencies stay apart in the lines."""
    school = await _school(session_factory, schools, ["Python"], {"ann": False})
    await _buy(
        session_factory,
        school.accounts["ann"],
        units=10,
        paid=10907,
        currency="USD",
        tax=0,
        fee=0,
    )
    await _review(session_factory, school, "ann", "Python", 10)
    row = _only(await _report(session_factory, school))
    assert [m.currency for m in row.figures.money] == ["USD"]
    assert row.figures.earnings_minor == 10000  # 109.07 $ = 100.00 €


# ── (г) no rate, no tax ────────────────────────────────────────────────


async def test_g_a_currency_without_a_rate_marks_the_row_and_counts_no_earnings(
    session_factory: Factory, schools: list[School]
) -> None:
    """(г) No rate for the row's currency, or for the dollars of its cost: the
    mark «курс для … не задано», and no earnings on that row."""
    school = await _school(session_factory, schools, ["Python"], {"ann": False})
    await _buy(session_factory, school.accounts["ann"], units=10, paid=1000, tax=0)
    sub = await _review(session_factory, school, "ann", "Python", 5)
    await _review_calls(
        session_factory, school, "Python", sub, [("review", CostKind.EXACT, "0.5")]
    )
    no_usd = ExchangeRates(base="EUR", as_of=date(2026, 12, 1), source="ЄЦБ", rates={})
    row = _only(await _report(session_factory, school, rates=no_usd))
    assert row.figures.earnings_minor is None
    assert row.figures.no_rate == ("USD",)
    page = await _cli(
        session_factory,
        "earnings",
        "--from-month",
        "2026-10",
        "--tenant",
        str(school.tenant_id),
    )
    assert "курс для" not in page  # the shipped rates have USD

    await _buy(
        session_factory, school.accounts["ann"], units=10, paid=900, currency="GBP"
    )
    await _review(session_factory, school, "ann", "Python", 8)  # 5 EUR + 3 GBP
    row = _only(await _report(session_factory, school))
    assert row.figures.earnings_minor is None
    assert row.figures.no_rate == ("GBP",)
    assert "курс для GBP не задано" in earnings_marks(row.figures)


async def test_g_a_batch_without_creems_tax_is_marked_and_counted(
    session_factory: Factory, schools: list[School]
) -> None:
    """(г) A batch Creem has not told the tax of: its money is in, its tax is
    not guessed; the row has the mark and the count; the earnings are counted."""
    school = await _school(session_factory, schools, ["Python"], {"ann": False})
    await _buy(session_factory, school.accounts["ann"], units=10, paid=1000)
    await _buy(session_factory, school.accounts["ann"], units=10, paid=1000, tax=100)
    await _review(session_factory, school, "ann", "Python", 15)
    report = await _report(session_factory, school)
    row = _only(report)
    assert row.figures.tax_unknown and row.figures.tax_unknown_batches == 1
    assert _eur(row.figures).total.tax_minor == 50  # 5 of 10 of the told one
    assert row.figures.earnings_minor is not None
    assert "податок невідомий для 1 партії" in earnings_marks(row.figures)
    assert report.batches_without_provider_data == 1


# ── (ґ) the months' edges ──────────────────────────────────────────────


async def test_gg_a_months_edges_are_utc_and_both_inclusive(
    session_factory: Factory, schools: list[School]
) -> None:
    """(ґ) A debit at 23:59:59 of the month's last day is in it; one at
    00:00:00 of the next month's first day is in the next."""
    school = await _school(session_factory, schools, ["Python"], {"ann": False})
    await _buy(session_factory, school.accounts["ann"], units=100, paid=10000, tax=0)
    await _review(
        session_factory,
        school,
        "ann",
        "Python",
        3,
        at=datetime(2026, 10, 31, 23, 59, 59, tzinfo=UTC),
    )
    await _review(
        session_factory,
        school,
        "ann",
        "Python",
        7,
        at=datetime(2026, 11, 1, tzinfo=UTC),
    )
    report = await _report(session_factory, school, OCT, NOV)
    october, november = report.months
    assert (october.month, october.from_date, october.to_date) == (
        OCT,
        OCT,
        date(2026, 10, 31),
    )
    assert october.totals.paid_units == 3
    assert november.totals.paid_units == 7
    assert _eur(october.totals).total.gross_minor == 300
    assert _eur(november.totals).total.gross_minor == 700


# ── (д) burned units apart; gifts ──────────────────────────────────────


async def test_d_burned_paid_units_are_shown_apart_and_not_in_the_earnings(
    session_factory: Factory, schools: list[School]
) -> None:
    """(д) Paid units that burned in the month: their money in a column of its
    own on the total, the school and the student — never a course — and not
    in the earnings; gift units carry no money."""
    school = await _school(
        session_factory, schools, ["Python"], {"ann": False, "bob": False}
    )
    # bought in April: expires on 2026-10-10, 6 of its 10 units unused
    await _buy(
        session_factory,
        school.accounts["ann"],
        units=10,
        paid=1000,
        tax=0,
        at=datetime(2026, 4, 10, tzinfo=UTC),
    )
    await _review(
        session_factory,
        school,
        "ann",
        "Python",
        4,
        at=datetime(2026, 10, 5, tzinfo=UTC),
    )
    async with session_factory() as session:
        burned = await expiry.expire_batches(
            session, datetime(2026, 10, 20, tzinfo=UTC)
        )
        await session.commit()
    assert (school.accounts["ann"], 6) in {(b.account_id, b.units) for b in burned}
    await _gift(session_factory, school.accounts["bob"], 9)
    await _review(session_factory, school, "bob", "Python", 9)

    row = _only(await _report(session_factory, school))
    line = _eur(row.figures)
    assert line.burned_minor == 600 and row.figures.burned_units == 6
    ann = _student(row, school.students["ann"]).figures
    assert _eur(ann).burned_minor == 600 and ann.burned_units == 6
    course = row.courses[0].figures
    assert course.burned_units is None and _eur(course).burned_minor is None
    # the earnings: only the 4 units used — 400 cents, minus a fee of 37 + 39
    fee = round(Fraction(4, 10) * (round(Decimal(1000) * Decimal("0.039")) + 37))
    assert line.total.net_minor == 400 - fee
    assert row.figures.earnings_minor == 400 - fee
    assert ann.earnings_minor == 400 - fee
    # gifts: units, no money
    bob = _student(row, school.students["bob"]).figures
    assert bob.gift_units == 9 and bob.money == () and bob.paid_units == 0
    assert row.figures.gift_units == 9


# ── (ї) a debt of the author repaid ─────────────────────────────────────


async def test_yi_a_debt_repaid_from_a_paid_batch_is_money_of_the_repayments_month(
    session_factory: Factory, schools: list[School]
) -> None:
    """(ї) The author's account went into debt in September (a review of a
    student's work under a rule, a processing that leads to no course); an
    October purchase repaid it: the units repaid are money of October, at the
    batch's price, with its tax and fee, the author's — on the course and the
    student of the action the debt arose from, "without a course" otherwise.
    September has no money: a debt is no batch."""
    school = await _school(session_factory, schools, ["Python"], {"ann": False})
    await _review(
        session_factory,
        school,
        "ann",
        "Python",
        30,
        at=datetime(2026, 9, 20, 10, tzinfo=UTC),
        author_pays=True,
    )
    await _processing(
        session_factory,
        school,
        "Python",
        20,
        at=datetime(2026, 9, 21, tzinfo=UTC),
        linked=False,
    )
    # 100 units for 10,00 € with 1,00 € of tax and 0,50 € of fee
    await _buy(
        session_factory, school.author, units=100, paid=1000, tax=100, fee=50, at=IN_OCT
    )

    september = await _report(session_factory, school, date(2026, 9, 1))
    assert september.months[0].totals.money == ()
    assert september.months[0].totals.paid_units == 0

    october = await _report(session_factory, school)
    assert october.months[0].totals.paid_units == 50
    row = _only(october)
    line = _eur(row.figures)
    assert row.figures.paid_units == 50
    assert (line.total.gross_minor, line.total.tax_minor, line.total.fee_minor) == (
        500,
        50,
        25,
    )
    assert line.author.gross_minor == 500 and line.students.gross_minor == 0
    assert row.figures.earnings_minor == 425
    python = _eur(_course(row, school.courses["Python"].node).figures)
    assert (python.total.gross_minor, python.author.gross_minor) == (300, 300)
    assert _eur(_course(row, None).figures).total.gross_minor == 200
    ann = _eur(_student(row, school.students["ann"]).figures)
    assert (ann.total.gross_minor, ann.author.gross_minor) == (300, 300)


# ── (е) the link ───────────────────────────────────────────────────────


async def test_e_actions_are_linked_as_the_cost_report_links_them(
    session_factory: Factory, schools: list[School]
) -> None:
    """(е) A student's review → its course and the student; a processing of a
    material → its course (no student); an action that leads to no course →
    "without a course"."""
    school = await _school(
        session_factory, schools, ["Python", "SQL"], {"ann": False, "bob": False}
    )
    await _buy(session_factory, school.accounts["ann"], units=100, paid=10000, tax=0)
    await _buy(session_factory, school.accounts["bob"], units=100, paid=10000, tax=0)
    await _buy(session_factory, school.author, units=100, paid=10000, tax=0)
    await _review(session_factory, school, "ann", "Python", 2)
    await _review(session_factory, school, "bob", "SQL", 3)
    await _review(session_factory, school, "bob", "Python", 4, author_pays=True)
    await _processing(session_factory, school, "SQL", 5)
    gone = await _processing(session_factory, school, "SQL", 6, linked=False)
    await _calls(session_factory, gone, [("ingest_pdf", CostKind.EXACT, "0.25")])

    row = _only(await _report(session_factory, school))
    python = _course(row, school.courses["Python"].node)
    sql = _course(row, school.courses["SQL"].node)
    nowhere = _course(row, None)
    assert (python.figures.paid_units, sql.figures.paid_units) == (2 + 4, 3 + 5)
    assert nowhere.figures.paid_units == 6 and nowhere.title is None
    assert nowhere.figures.cost_usd == Decimal("0.25")
    assert _eur(python.figures).author.gross_minor == 400
    ann = _student(row, school.students["ann"])
    bob = _student(row, school.students["bob"])
    assert ann.figures.paid_units == 2
    assert bob.figures.paid_units == 3 + 4  # the author paid for one of them
    assert _eur(bob.figures).author.gross_minor == 400
    assert {s.student_id for s in row.students} == set(school.students.values())
    assert [c.course_node_id for c in row.courses][-1] is None  # "without" last
    assert row.figures.paid_units == 2 + 3 + 4 + 5 + 6


# ── (є) service students ───────────────────────────────────────────────


async def test_ye_service_students_are_left_out_and_counted_and_return_with_the_flag(
    session_factory: Factory, schools: list[School]
) -> None:
    """(є) A service student's own money is in no row by default; their row
    is gathered into "excluded"; ``--include-test-students`` brings it back."""
    school = await _school(
        session_factory, schools, ["Python"], {"ann": False, "qa": True}
    )
    await _buy(session_factory, school.accounts["ann"], units=10, paid=1000, tax=0)
    await _buy(session_factory, school.accounts["qa"], units=10, paid=2000, tax=0)
    await _review(session_factory, school, "ann", "Python", 1)
    qa = await _review(session_factory, school, "qa", "Python", 5)
    await _review_calls(
        session_factory, school, "Python", qa, [("review", CostKind.EXACT, "0.2")]
    )

    report = await _report(session_factory, school)
    row = _only(report)
    assert _eur(row.figures).total.gross_minor == 100
    assert [s.student_id for s in row.students] == [school.students["ann"]]
    excluded = report.months[0].excluded
    assert excluded.students == 1
    assert _eur(excluded.figures).total.gross_minor == 1000
    assert excluded.figures.cost_usd == Decimal("0.2")
    assert row.figures.cost_usd == Decimal("0.2")  # as in costs: the calls were real
    out = await _cli(
        session_factory,
        "earnings",
        "--from-month",
        "2026-10",
        "--tenant",
        str(school.tenant_id),
    )
    assert "excluded: 1 test students" in out and "EUR received 1000 minor" in out

    report = await _report(session_factory, school, include_test_students=True)
    row = _only(report)
    assert _eur(row.figures).total.gross_minor == 1100
    assert set(s.student_id for s in row.students) == set(school.students.values())
    assert report.months[0].excluded.students == 0


# ── (ж) --tenant ───────────────────────────────────────────────────────


async def test_zh_tenant_keeps_another_school_out_and_is_in_the_queries(
    session_factory: Factory, schools: list[School]
) -> None:
    """(ж) ``--tenant``: the other school is in no row and no total; every
    query of the module that reads the journal or the students carries the
    tenant."""
    mine = await _school(session_factory, schools, ["Python"], {"ann": False})
    other = await _school(session_factory, schools, ["Python"], {"ann": False})
    for school in (mine, other):
        await _buy(session_factory, school.accounts["ann"], units=10, paid=1000, tax=0)
        await _review(session_factory, school, "ann", "Python", 2)
    report = await _report(session_factory, mine)
    assert [s.tenant_id for s in report.months[0].schools] == [mine.tenant_id]
    assert report.months[0].totals.paid_units == 2
    wide = await _report(session_factory, None)
    assert {mine.tenant_id, other.tenant_id} <= {
        s.tenant_id for s in wide.months[0].schools
    }

    statements: list[str] = []

    def spy(_c: Any, _cur: Any, statement: str, *_a: Any) -> None:
        statements.append(statement)

    async with session_factory() as session:
        sync_engine = session.bind.sync_engine
        event.listen(sync_engine, "before_cursor_execute", spy)
        try:
            await earnings.build_earnings(
                session, months=[OCT], tenant_id=mine.tenant_id, fee_tariffs=TARIFFS
            )
        finally:
            event.remove(sync_engine, "before_cursor_execute", spy)
    journal = [s for s in statements if "FROM billing_movements" in s]
    assert len(journal) >= 4  # costs' units and reviews, debits, burns
    assert all(re.search(r"billing_accounts(_\d)?\.tenant_id = ", s) for s in journal)
    people = [s for s in statements if "FROM students" in s]
    assert people and all("students.tenant_id = " in s for s in people)

    out = await _cli(
        session_factory, "earnings", "--from-month", "2026-10", "--tenant", mine.name
    )
    assert str(other.tenant_id) not in out and other.name not in out
    assert str(mine.tenant_id) in out


# ── (з) names and e-mails ──────────────────────────────────────────────


async def test_z_names_only_with_the_flag_and_e_mails_never(
    session_factory: Factory, schools: list[School]
) -> None:
    """(з) A student is an id; ``--names`` adds the name; an e-mail never."""
    school = await _school(session_factory, schools, ["Python"], {"ann": False})
    await _buy(session_factory, school.accounts["ann"], units=10, paid=1000, tax=0)
    await _review(session_factory, school, "ann", "Python", 2)
    base = ["--from-month", "2026-10", "--tenant", str(school.tenant_id)]
    for fmt in ("table", "csv", "html"):
        plain = await _cli(session_factory, "earnings", *base, "--format", fmt)
        named = await _cli(
            session_factory, "earnings", *base, "--format", fmt, "--names"
        )
        assert str(school.students["ann"]) in plain and "Олеся" not in plain
        assert "Олеся-ann" in named
        assert not EMAIL.search(plain) and not EMAIL.search(named)
    row = _only(await _report(session_factory, school))
    assert row.students[0].display_name is None
    row = _only(await _report(session_factory, school, names=True))
    assert row.students[0].display_name == "Олеся-ann"


# ── (и) the page ───────────────────────────────────────────────────────


class _Page(HTMLParser):
    """What the page's HTML contains: tags, attributes, the nesting of details."""

    def __init__(self) -> None:
        super().__init__()
        self.tags: list[str] = []
        self.attrs: list[tuple[str, str | None]] = []
        self.stack: list[str] = []
        self.details_depths: set[int] = set()
        self.grids_in: dict[str, int] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append(tag)
        self.attrs += attrs
        if tag not in {"meta", "br", "link", "img", "input"}:
            self.stack.append(tag)
        if tag == "details":
            self.details_depths.add(self.stack.count("details"))
        if ("class", "grid") in attrs:
            section = self._section
            self.grids_in[section] = self.grids_in.get(section, 0) + 1
        if tag == "section":
            self._section = dict(attrs).get("id") or ""

    _section = ""

    def handle_endtag(self, tag: str) -> None:
        while self.stack and self.stack.pop() != tag:
            pass


def _files(folder: Path) -> list[str]:
    return [entry.name for entry in folder.iterdir()]


async def test_y_the_page_is_one_file_with_months_levels_and_separate_tables(
    session_factory: Factory, schools: list[School], tmp_path: Path, monkeypatch: Any
) -> None:
    """(и) ``owner-summary``: one file without scripts or external references;
    months and levels are nested ``<details>`` (the last month open); the money
    and the units in tables of their own in both sections; the notes about the
    rate, the tax and the dating; the column names; nothing written to the
    disk; no e-mail, no provider's order."""
    school = await _school(session_factory, schools, ["Python"], {"ann": False})
    await _buy(session_factory, school.accounts["ann"], units=100, paid=1210, tax=210)
    await _buy(session_factory, school.accounts["ann"], units=10, paid=1000)
    sub = await _review(session_factory, school, "ann", "Python", 105)
    await _review_calls(
        session_factory, school, "Python", sub, [("review", CostKind.EXACT, "1.5")]
    )
    await _review(
        session_factory,
        school,
        "ann",
        "Python",
        1,
        at=datetime(2026, 9, 20, tzinfo=UTC),
    )
    # the rates are read from the project's config/ (as the catalog): read
    # before the working directory moves to the empty folder
    monkeypatch.setattr(earnings, "load_exchange_rates", lambda: RATES)
    monkeypatch.chdir(tmp_path)
    page = await _cli(
        session_factory,
        "owner-summary",
        "--from-month",
        "2026-09",
        "--to-month",
        "2026-10",
        "--tenant",
        str(school.tenant_id),
    )
    assert _files(tmp_path) == []
    assert page.startswith("<!doctype html>")
    parsed = _Page()
    parsed.feed(page)
    assert "script" not in parsed.tags and "link" not in parsed.tags
    assert not {"img", "iframe", "object", "embed", "audio", "video"} & set(parsed.tags)
    assert not [a for a, _ in parsed.attrs if a in {"src", "href", "srcset", "action"}]
    assert not re.search(r"https?:|//|@import|url\(|\son[a-z]+=", page)
    assert 'name="robots" content="noindex' in page and '<html lang="uk">' in page
    # month > all > school > by courses / by students
    assert {1, 2, 3, 4} <= parsed.details_depths
    assert page.index('<details class="month">') < page.index(
        '<details class="month" open>'
    )  # September closed, October (the last) open
    # two tables in each of the two months, two in step 1
    assert parsed.grids_in == {"unspent": 2, "earnings": 4}
    assert page.count("<h3>Гроші</h3>") == 2 and page.count("<h3>Юніти</h3>") == 3
    assert "<h3>Гроші сплачено з податком</h3>" in page
    text = page.replace("\u00a0", " ")  # numbers and symbols keep no-break spaces
    for phrase in (
        "Собівартість і заробіток",
        "Гроші під невитраченими юнітами",
        "Курси валют онлайн не уточнюються: долари переведено в євро за курсом ЄЦБ "
        "на 01.12.2026 (1 € = 1,0907 $) із налаштувань; точні суми — у "
        "розрахункових документах",
        "Податок і комісія Creem — з даних Creem, комісія без них — за тарифом; "
        "партій без даних Creem: 1",
        earnings.EARNINGS_DATING_NOTE,
        "Вартість зовнішніх сервісів, $",
        "з неї взяла на себе платформа, $",
        "Отримано за використані юніти, EUR",
        "з них — рахунок автора, EUR",
        "Податок, EUR",
        "Комісія Creem, EUR",
        "Після податку й комісії, EUR",
        "Заробіток до постійних витрат (сервер, сховище, пошта не входять), €",
        "Згорілі оплачені юніти (у заробіток не входять), EUR",
        "Подаровані юніти",
        "податок невідомий для 1 партії",
        "у заробіток не входять",
        "Жовтень 2026",
        "Вересень 2026",
    ):
        assert phrase in text, phrase
    assert "ord_" not in page and not EMAIL.search(page)
    assert school.name in page and str(school.tenant_id) in page


async def test_y_a_future_month_is_refused(session_factory: Factory) -> None:
    """(и) A month that has not come yet is refused, in every command."""
    for command in ("earnings", "owner-summary"):
        with pytest.raises(BillingInvalidError, match="has not come yet"):
            await _cli(session_factory, command, "--from-month", "2999-01")
        with pytest.raises(BillingInvalidError, match="has not come yet"):
            await _cli(
                session_factory,
                command,
                "--from-month",
                "2026-10",
                "--to-month",
                "2999-01",
            )
    with pytest.raises(BillingInvalidError, match="after"):
        await _cli(
            session_factory,
            "earnings",
            "--from-month",
            "2026-10",
            "--to-month",
            "2026-09",
        )


def test_y_main_refuses_a_future_month_and_writes_nothing(
    tmp_path: Path, monkeypatch: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """(и) Through ``main``: exit status 1, the reason on stderr, no file."""
    monkeypatch.chdir(tmp_path)
    code = billing_admin.main(["owner-summary", "--from-month", "2999-01"])
    captured = capsys.readouterr()
    assert code == 1
    assert "has not come yet" in captured.err and captured.out == ""
    assert _files(tmp_path) == []


async def test_y_csv_has_a_line_per_currency_and_the_figures_once(
    session_factory: Factory, schools: list[School]
) -> None:
    """The CSV: a row of two currencies is two lines, the dollars, units and
    earnings on its first only; every level has its kind."""
    school = await _school(session_factory, schools, ["Python"], {"ann": False})
    await _buy(session_factory, school.accounts["ann"], units=10, paid=1000, tax=0)
    await _buy(
        session_factory,
        school.accounts["ann"],
        units=10,
        paid=1091,
        currency="USD",
        tax=0,
        at=datetime(2026, 9, 2, tzinfo=UTC),
    )
    await _review(session_factory, school, "ann", "Python", 15)
    out = await _cli(
        session_factory,
        "earnings",
        "--from-month",
        "2026-10",
        "--tenant",
        str(school.tenant_id),
        "--format",
        "csv",
    )
    lines = out.splitlines()
    head = lines[0].split(",")
    assert head[:3] == ["month", "row_kind", "tenant_id"]
    assert "earnings_EUR_minor" in head and "tax_unknown" in head
    kinds = [line.split(",")[1] for line in lines[1:]]
    assert kinds.count("school") == 2 and kinds.count("total") == 2
    assert {"course", "student", "excluded"} <= set(kinds)
    school_lines = [line.split(",") for line in lines[1:] if ",school," in line]
    currency = head.index("currency")
    earned = head.index("earnings_EUR_minor")
    assert [r[currency] for r in school_lines] == ["EUR", "USD"]
    assert school_lines[0][earned] != "" and school_lines[1][earned] == ""


async def test_y_the_step_one_page_keeps_working_alone(
    session_factory: Factory, schools: list[School]
) -> None:
    """``unspent --format html`` and ``earnings --format html`` are each a page
    of one section."""
    school = await _school(session_factory, schools, ["Python"], {"ann": False})
    await _buy(session_factory, school.accounts["ann"], units=10, paid=1000, tax=0)
    tenant = ["--tenant", str(school.tenant_id)]
    alone = await _cli(
        session_factory, "unspent", *tenant, "--at", "2026-09-02", "--format", "html"
    )
    assert 'id="unspent"' in alone and 'id="earnings"' not in alone
    months = await _cli(
        session_factory,
        "earnings",
        *tenant,
        "--from-month",
        "2026-09",
        "--format",
        "html",
    )
    assert 'id="earnings"' in months and 'id="unspent"' not in months
    assert "Цього місяця ні витрат, ні грошей немає." in months


def test_y_arguments_are_what_the_task_says() -> None:
    parser = billing_admin.build_parser()
    args = parser.parse_args(["earnings", "--from-month", "2026-11"])
    assert (
        args.from_month,
        args.to_month,
        args.tenant,
        args.names,
        args.include_test_students,
        args.fmt,
    ) == (NOV, None, None, False, False, "table")
    args = parser.parse_args(["owner-summary", "--from-month", "2026-11"])
    assert (args.at, args.to_month) == (None, None)
    assert not hasattr(args, "fmt")
    assert earnings.resolve_months(OCT, None, NOW) == [OCT]
    assert earnings.resolve_months(OCT, date(2026, 12, 1), NOW) == [
        OCT,
        NOV,
        date(2026, 12, 1),
    ]
