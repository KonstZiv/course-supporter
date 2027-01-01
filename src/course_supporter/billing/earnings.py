"""The owner's summary, step 2: cost, money and earnings by month (Б-2 03.12).

Purpose:
    The platform's owner asks, month by month, whether the platform earns: in
    total → a school (a tenant: a school or an author) → its courses and its
    students. Per row: what the external services cost (and the part the
    platform took on), the money got for the units used, Creem's tax and fee,
    and the earnings before the fixed costs (the server, the storage and the
    mail are not in them). Read by ``scripts/billing_admin.py earnings`` and
    ``owner-summary``; the page is :mod:`.owner_page`.

A month is a calendar month, UTC, both edges inclusive (:func:`.costs.utc_bounds`,
as :mod:`.spending`): a movement at 23:59:59 of its last day is in it, one at
00:00:00 of the next month's first day is not.

What a row holds:

    * ``cost_usd`` and ``platform_usd`` (the part of it the platform took on),
      ``unknown_calls`` — the cost report's own numbers
      (:func:`.costs.build_cost_report`) for the same month and the same cut,
      never counted again here: the total and a school — the author rows
      (``by="both"``); a course — its task rows summed (``by="task"``, the
      course's processing among them), "without a course" — the row with no
      course; a student — the student row.
    * the money got for the units used — the ``debit`` movements of the month
      from batches with money (:func:`.review_money.paid_batch`) on ANY account
      of the school, its students' and its author's, each worth
      :func:`.review_money.batch_share` of its batch, per currency; and the
      ``difference_repaid`` ones: the units of a batch that repaid a debt
      (the author's, for an action already done) are money of the month of
      the repayment, linked by the action the debt arose from (the journal's
      ``difference_id``) and its beneficiary — as a debit of that action. A course
      gets an action's money by :func:`.links.link_actions` — the link the cost
      report by task uses (a review → its task's course, a processing → its
      document's course; an action that leads to no course — "without a
      course"); a student gets the money of their reviews, whoever paid (their
      own account, or the author's under a rule — the movement's beneficiary,
      as the cost report's student units). "Of which the author's account"
      shows apart what the author's account paid. ``gift_units`` — the units
      debited (or repaying a debt) from batches without money.
    * Creem's tax and fee — :func:`.partner_report.provider_batches` and
      :class:`.partner_report.ProviderMoney`, the very functions of the
      partner's report: each batch's tax and fee in proportion to the units
      spent from it; the fee Creem does not give — by its tariff; a batch whose
      tax Creem has not told is counted (``tax_unknown_batches``), no tax is
      guessed.
    * after the tax and the fee — money - tax - fee, per currency
      (:attr:`.partner_report.MoneyLine.net_minor`).
    * ``earnings_minor`` — the earnings before the fixed costs, in the base
      currency of :mod:`.exchange_rates` (EUR): the money after the tax and the
      fee brought to it by the settings' rate, minus ``cost_usd`` brought to it
      by the same rates; exact, rounded ONCE per row, half up. A currency of
      the row without a rate — no earnings (``no_rate``). A row with batches
      of unknown tax still has its earnings, marked.
    * the paid units that burned in the month (``batch_expired`` from batches
      with money) and the money under them — in the total, a school and a
      student (their own account); never a course's. They are NOT in the
      earnings: shown apart.

Service students (``students.is_test_student``) are left out unless
``include_test_students``: the movements on their own accounts are not in any
row, and their student rows are gathered into :attr:`MonthReport.excluded`.
Their dollars stay in the school's, as in the cost report (its dollars are not
touched by the mark: the calls were real), and so does what the author paid
for their reviews.

Dating: the dollars are dated by the call, the money by the movement of units
(:data:`EARNINGS_DATING_NOTE`).

What agrees by construction (tests lock it): a school's month — its dollars are
the cost report's; the money, tax and fee of its students' own accounts are the
partner's report's (:class:`CurrencyLine.students`); the rest of its money is the
author's account (:class:`CurrencyLine.author`).

Read-only; every query of this module carries the tenant when one is asked for
(``impl-rules#9``).
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from fractions import Fraction
from typing import TYPE_CHECKING, Final

from sqlalchemy import ColumnElement, ScalarSelect, func, select
from sqlalchemy.orm import InstrumentedAttribute, aliased

from course_supporter.billing.costs import (
    SpendSummary,
    build_cost_report,
    utc_bounds,
)
from course_supporter.billing.errors import BillingInvalidError
from course_supporter.billing.exchange_rates import (
    ExchangeRates,
    load_exchange_rates,
    minor_exponent,
)
from course_supporter.billing.kinds import AccountKind, ActionKind, MovementKind
from course_supporter.billing.links import ActionRef, link_actions
from course_supporter.billing.partner_report import (
    MoneyLine,
    ProviderBatch,
    ProviderMoney,
    month_bounds,
    provider_batches,
)
from course_supporter.billing.payer import paid_as
from course_supporter.billing.payments.catalog import get_catalog
from course_supporter.billing.review_money import batch_share, paid_batch, round_minor
from course_supporter.storage.orm import (
    BillingAccount,
    BillingBatch,
    BillingDifference,
    BillingMovement,
    BillingTestBatch,
    CourseNode,
    Student,
    Tenant,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from sqlalchemy.ext.asyncio import AsyncSession

    from course_supporter.billing.payments.catalog import FeeTariff

COST_CURRENCY: Final = "USD"
"""The currency of the external services' cost."""

EARNINGS_DATING_NOTE: Final = (
    "Долари собівартості датовано викликом, гроші — рухом юнітів: дія на межі "
    "місяців може показати витрату в одному місяці, а гроші — в наступному."
)


def tax_unknown_note(batches: int) -> str:
    """The row's tax is not known for some of its batches."""
    noun = "партії" if batches % 10 == 1 and batches % 100 != 11 else "партій"
    return f"податок невідомий для {batches} {noun}"


# ── Months ─────────────────────────────────────────────────────────────


def resolve_months(
    from_month: date, to_month: date | None, now: datetime
) -> list[date]:
    """The months asked, each as its first day: ``from_month`` to ``to_month``
    inclusive, or ``from_month`` alone.

    Raises:
        BillingInvalidError: the range is reversed, or a month has not come
            yet (the current month is allowed: it is counted to now).
    """
    first = from_month.replace(day=1)
    last = (to_month or from_month).replace(day=1)
    if first > last:
        raise BillingInvalidError(
            f"--from-month {first:%Y-%m} is after --to-month {last:%Y-%m}"
        )
    current = now.date().replace(day=1)
    if last > current:
        raise BillingInvalidError(
            f"{last:%Y-%m} has not come yet (now is {now:%Y-%m-%d} UTC): a future "
            "month has no movements and no calls"
        )
    months: list[date] = []
    month = first
    while month <= last:
        months.append(month)
        month = date(month.year + month.month // 12, month.month % 12 + 1, 1)
    return months


# ── Figures ────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class CurrencyLine:
    """One currency of a row: the money got for the units used, its tax, fee
    and what is left (:class:`.partner_report.MoneyLine`, its share empty).

    ``total`` — every account of the row; ``author`` — of which the school
    author's account; ``students`` — of which the students' own accounts (the
    partner's report counts exactly these). Each is rounded once from its own
    exact sum, so the parts may differ from ``total`` by one minor unit.
    ``burned_minor`` — the money under the paid units that burned in the month;
    None on a course's row (burning is an account's, not a course's).
    """

    currency: str
    total: MoneyLine
    author: MoneyLine
    students: MoneyLine
    burned_minor: int | None


@dataclass(frozen=True, slots=True)
class EarningsFigures:
    """What a row holds (module docstring)."""

    cost_usd: Decimal
    """Known dollars of the external services' calls (the cost report's)."""
    platform_usd: Decimal
    """Of ``cost_usd``, the part the platform took on."""
    unknown_calls: int
    """Calls whose price is not known: in no sum."""
    money: tuple[CurrencyLine, ...]
    paid_units: int
    """Units debited, or repaying a debt, from batches with money."""
    gift_units: int
    """Units debited, or repaying a debt, from batches without money."""
    burned_units: int | None
    """Paid units burned in the month; None on a course's row."""
    earnings_minor: int | None
    """Before the fixed costs, in minor units of the rates' base; None — a
    currency of the row has no rate (``no_rate``)."""
    no_rate: tuple[str, ...]
    tax_unknown_batches: int
    """Batches of the row whose tax the provider has not told."""

    @property
    def tax_unknown(self) -> bool:
        """Some batch of the row has no tax of the provider's."""
        return self.tax_unknown_batches > 0

    def line(self, currency: str) -> CurrencyLine | None:
        """The row's line in ``currency``, if it has one."""
        return next((m for m in self.money if m.currency == currency), None)


def earnings_minor(
    after: Mapping[str, int], cost_usd: Decimal, rates: ExchangeRates
) -> tuple[int | None, tuple[str, ...]]:
    """The earnings before the fixed costs, in minor units of the rates' base:
    every currency's money after the tax and the fee brought to the base,
    minus the dollars brought to it — exact, rounded once, half up. ``None``
    and the currencies without a rate when one is missing."""
    needed = set(after)
    if cost_usd:
        needed.add(COST_CURRENCY)
    missing = tuple(sorted(c for c in needed if rates.rate(c) is None))
    if missing:
        return None, missing
    value = Fraction(0)
    for currency, minor in after.items():
        converted = rates.to_base_minor(Fraction(minor), currency)
        assert converted is not None  # checked above
        value += converted
    if cost_usd:
        cost = rates.to_base_minor(
            Fraction(cost_usd) * 10 ** minor_exponent(COST_CURRENCY), COST_CURRENCY
        )
        assert cost is not None  # checked above
        value -= cost
    return round_minor(value), ()


# ── Rows ───────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class CourseRow:
    """A course of the school; ``course_node_id`` None — "without a course"."""

    course_node_id: uuid.UUID | None
    title: str | None
    figures: EarningsFigures


@dataclass(frozen=True, slots=True)
class StudentRow:
    """A student of the school (an id; a name only when asked for and the
    student is not deleted); ``student_id`` None — an anonymized account."""

    student_id: uuid.UUID | None
    display_name: str | None
    deleted: bool
    figures: EarningsFigures


@dataclass(frozen=True, slots=True)
class SchoolRow:
    """A school (a tenant); ``tenant_id`` None — the school unknown: accounts
    anonymized, calls that lead to no school."""

    tenant_id: uuid.UUID | None
    name: str | None
    figures: EarningsFigures
    courses: tuple[CourseRow, ...]
    students: tuple[StudentRow, ...]


@dataclass(frozen=True, slots=True)
class Excluded:
    """The service students left out and what their rows would hold."""

    students: int
    figures: EarningsFigures


@dataclass(frozen=True, slots=True)
class MonthReport:
    """One month: the total, its schools, the service students left out."""

    month: date
    from_date: date
    to_date: date
    totals: EarningsFigures
    schools: tuple[SchoolRow, ...]
    excluded: Excluded


@dataclass(frozen=True, slots=True)
class EarningsReport:
    """The months asked (module docstring)."""

    tenant_id: uuid.UUID | None
    include_test_students: bool
    names: bool
    rates: ExchangeRates
    months: tuple[MonthReport, ...]
    batches_without_provider_data: int
    """Different batches, over all the months, whose tax the provider has
    not told (their money is counted, their tax is not)."""


# ── Reads ──────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _Debit:
    """Units of one action debited from one batch on one account — or
    repaying, from the batch, the debt the action left (``difference_repaid``):
    the same money, the same link."""

    tenant_id: uuid.UUID | None
    payer_kind: AccountKind
    payer_student_id: uuid.UUID | None
    for_student: bool
    """The action was for a student's account (a review): its beneficiary."""
    beneficiary_student_id: uuid.UUID | None
    action: ActionRef
    batch_id: uuid.UUID
    units: int
    currency: str | None
    """None — a batch without money: the units are gift units."""
    money: Fraction


@dataclass(frozen=True, slots=True)
class _Burned:
    """Paid units of one batch that burned on one account."""

    tenant_id: uuid.UUID | None
    account_kind: AccountKind
    student_id: uuid.UUID | None
    units: int
    currency: str
    money: Fraction


@dataclass(frozen=True, slots=True)
class _Person:
    test: bool
    name: str | None
    deleted: bool


_Id = InstrumentedAttribute[uuid.UUID] | InstrumentedAttribute[uuid.UUID | None]
_Text = InstrumentedAttribute[str] | InstrumentedAttribute[str | None]


def _of_tenant(
    column: _Id, tenant_id: uuid.UUID | None
) -> tuple[ColumnElement[bool], ...]:
    """The tenant's condition on a query (none when every school is asked)."""
    return () if tenant_id is None else (column == tenant_id,)


async def _debits(
    session: AsyncSession, start: datetime, end: datetime, tenant_id: uuid.UUID | None
) -> list[_Debit]:
    """The month's units spent from batches on the schools' accounts, by
    account, action, batch: the debits, and the repayments of debts."""
    return [
        *await _spent(session, MovementKind.DEBIT, start, end, tenant_id),
        *await _spent(session, MovementKind.DIFFERENCE_REPAID, start, end, tenant_id),
    ]


async def _spent(
    session: AsyncSession,
    kind: MovementKind,
    start: datetime,
    end: datetime,
    tenant_id: uuid.UUID | None,
) -> list[_Debit]:
    """One kind's units of the month: a ``debit`` — of its own action, for its
    beneficiary; a ``difference_repaid`` — of the action the debt arose from
    (:class:`BillingDifference`), for the beneficiary of that action's
    ``difference_arisen`` (the repayment's own action is only the one whose
    freed units repaid)."""
    beneficiary = aliased(BillingAccount)
    marked = BillingTestBatch.batch_id.is_not(None)
    kind_column: _Text
    key_column: _Text
    beneficiary_id: ScalarSelect[uuid.UUID | None] | _Id
    if kind is MovementKind.DIFFERENCE_REPAID:
        arisen = aliased(BillingMovement)
        kind_column = BillingDifference.action_kind
        key_column = BillingDifference.action_key
        beneficiary_id = (
            select(arisen.beneficiary_account_id)
            .where(
                arisen.difference_id == BillingMovement.difference_id,
                arisen.kind == MovementKind.DIFFERENCE_ARISEN.value,
            )
            .limit(1)
            .scalar_subquery()
        )
    else:
        kind_column = BillingMovement.action_kind
        key_column = BillingMovement.action_key
        beneficiary_id = BillingMovement.beneficiary_account_id
    query = (
        select(
            BillingAccount.tenant_id,
            BillingAccount.kind,
            BillingAccount.student_id,
            beneficiary.kind,
            beneficiary.student_id,
            kind_column,
            key_column,
            BillingBatch.id,
            BillingBatch.source,
            BillingBatch.units,
            BillingBatch.amount_paid_minor,
            BillingBatch.currency,
            marked.label("marked"),
            func.sum(BillingMovement.units),
        )
        .select_from(BillingMovement)
        .join(BillingAccount, BillingAccount.id == BillingMovement.account_id)
        .join(BillingBatch, BillingBatch.id == BillingMovement.batch_id)
        .outerjoin(BillingTestBatch, BillingTestBatch.batch_id == BillingBatch.id)
    )
    if kind is MovementKind.DIFFERENCE_REPAID:
        query = query.join(
            BillingDifference, BillingDifference.id == BillingMovement.difference_id
        )
    rows = await session.execute(
        query.outerjoin(beneficiary, beneficiary.id == beneficiary_id)
        .where(
            BillingMovement.kind == kind.value,
            key_column.is_not(None),
            BillingMovement.created_at >= start,
            BillingMovement.created_at < end,
            *_of_tenant(BillingAccount.tenant_id, tenant_id),
        )
        .group_by(
            BillingAccount.tenant_id,
            BillingAccount.kind,
            BillingAccount.student_id,
            beneficiary.kind,
            beneficiary.student_id,
            kind_column,
            key_column,
            BillingBatch.id,
            BillingBatch.source,
            BillingBatch.units,
            BillingBatch.amount_paid_minor,
            BillingBatch.currency,
            marked,
        )
    )
    found: list[_Debit] = []
    for (
        t_id,
        kind,
        s_id,
        b_kind,
        b_student,
        action_kind,
        key,
        batch_id,
        source,
        batch_units,
        paid,
        currency,
        is_marked,
        units,
    ) in rows.tuples():
        if action_kind is None or key is None:
            continue
        with_money = paid_batch(
            source=source,
            marked=bool(is_marked),
            amount_paid_minor=paid,
            currency=currency,
        )
        found.append(
            _Debit(
                tenant_id=t_id,
                payer_kind=AccountKind(kind),
                payer_student_id=s_id,
                for_student=b_kind == AccountKind.STUDENT.value,
                beneficiary_student_id=b_student,
                action=ActionRef(ActionKind(action_kind), key),
                batch_id=batch_id,
                units=int(units),
                currency=currency if with_money else None,
                money=(
                    batch_share(int(units), int(paid), int(batch_units))
                    if with_money and paid is not None
                    else Fraction(0)
                ),
            )
        )
    return found


async def _burned(
    session: AsyncSession, start: datetime, end: datetime, tenant_id: uuid.UUID | None
) -> list[_Burned]:
    """The month's burned units of batches with money, by account and batch."""
    marked = BillingTestBatch.batch_id.is_not(None)
    rows = await session.execute(
        select(
            BillingAccount.tenant_id,
            BillingAccount.kind,
            BillingAccount.student_id,
            BillingBatch.source,
            BillingBatch.units,
            BillingBatch.amount_paid_minor,
            BillingBatch.currency,
            marked.label("marked"),
            func.sum(BillingMovement.units),
        )
        .select_from(BillingMovement)
        .join(BillingAccount, BillingAccount.id == BillingMovement.account_id)
        .join(BillingBatch, BillingBatch.id == BillingMovement.batch_id)
        .outerjoin(BillingTestBatch, BillingTestBatch.batch_id == BillingBatch.id)
        .where(
            BillingMovement.kind == MovementKind.BATCH_EXPIRED.value,
            BillingMovement.created_at >= start,
            BillingMovement.created_at < end,
            *_of_tenant(BillingAccount.tenant_id, tenant_id),
        )
        .group_by(
            BillingAccount.tenant_id,
            BillingAccount.kind,
            BillingAccount.student_id,
            BillingBatch.id,
            BillingBatch.source,
            BillingBatch.units,
            BillingBatch.amount_paid_minor,
            BillingBatch.currency,
            marked,
        )
    )
    found: list[_Burned] = []
    for (
        t_id,
        kind,
        s_id,
        source,
        batch_units,
        paid,
        currency,
        is_marked,
        units,
    ) in rows.tuples():
        if (
            not paid_batch(
                source=source,
                marked=bool(is_marked),
                amount_paid_minor=paid,
                currency=currency,
            )
            or paid is None
            or currency is None
        ):
            continue
        found.append(
            _Burned(
                tenant_id=t_id,
                account_kind=AccountKind(kind),
                student_id=s_id,
                units=int(units),
                currency=currency,
                money=batch_share(int(units), int(paid), int(batch_units)),
            )
        )
    return found


async def _people(
    session: AsyncSession, ids: set[uuid.UUID], tenant_id: uuid.UUID | None
) -> dict[uuid.UUID, _Person]:
    """Whether each student is a service one, their name, whether deleted.
    No e-mail is read."""
    if not ids:
        return {}
    rows = await session.execute(
        select(
            Student.id,
            Student.is_test_student,
            Student.display_name,
            Student.deleted_at,
        ).where(Student.id.in_(ids), *_of_tenant(Student.tenant_id, tenant_id))
    )
    return {
        s_id: _Person(bool(test), name, deleted is not None)
        for s_id, test, name, deleted in rows.tuples()
    }


async def _school_names(
    session: AsyncSession, ids: set[uuid.UUID], tenant_id: uuid.UUID | None
) -> dict[uuid.UUID, str]:
    if not ids:
        return {}
    rows = await session.execute(
        select(Tenant.id, Tenant.name).where(
            Tenant.id.in_(ids), *_of_tenant(Tenant.id, tenant_id)
        )
    )
    return dict(rows.tuples().all())


async def _course_titles(
    session: AsyncSession, ids: set[uuid.UUID], tenant_id: uuid.UUID | None
) -> dict[uuid.UUID, str]:
    if not ids:
        return {}
    rows = await session.execute(
        select(CourseNode.id, CourseNode.title).where(
            CourseNode.id.in_(ids), *_of_tenant(CourseNode.tenant_id, tenant_id)
        )
    )
    return dict(rows.tuples().all())


# ── Exact sums, kept until rounding ────────────────────────────────────


class _Tally:
    """The exact sums of a row."""

    __slots__ = (
        "author",
        "burned",
        "burned_units",
        "gift_units",
        "paid_units",
        "spend",
        "students",
        "total",
    )

    def __init__(self) -> None:
        self.spend = SpendSummary.zero()
        self.total: dict[str, ProviderMoney] = defaultdict(ProviderMoney)
        self.author: dict[str, ProviderMoney] = defaultdict(ProviderMoney)
        self.students: dict[str, ProviderMoney] = defaultdict(ProviderMoney)
        self.paid_units = 0
        self.gift_units = 0
        self.burned: dict[str, Fraction] = defaultdict(Fraction)
        self.burned_units = 0

    def add_debit(
        self, debit: _Debit, batches: Mapping[uuid.UUID, ProviderBatch]
    ) -> None:
        if debit.currency is None:
            self.gift_units += debit.units
            return
        self.paid_units += debit.units
        batch = batches[debit.batch_id]
        self.total[debit.currency].add(debit, batch)
        part = self.author if debit.payer_kind is AccountKind.AUTHOR else self.students
        part[debit.currency].add(debit, batch)

    def add_burned(self, burned: _Burned) -> None:
        self.burned[burned.currency] += burned.money
        self.burned_units += burned.units

    def no_data(self) -> set[uuid.UUID]:
        """Batches of the row without the provider's tax."""
        return {
            batch
            for money in self.total.values()
            for batches in money.no_data.values()
            for batch in batches
        }

    def figures(self, rates: ExchangeRates, *, burns: bool) -> EarningsFigures:
        """Round once, half up, each figure from its own exact sum; ``burns`` —
        the row is an account's (not a course's): burned units are shown."""
        lines = tuple(
            CurrencyLine(
                currency=currency,
                total=self.total.get(currency, ProviderMoney()).line(currency, None),
                author=self.author.get(currency, ProviderMoney()).line(currency, None),
                students=self.students.get(currency, ProviderMoney()).line(
                    currency, None
                ),
                burned_minor=(
                    round_minor(self.burned.get(currency, Fraction(0)))
                    if burns
                    else None
                ),
            )
            for currency in sorted(
                set(self.total) | (set(self.burned) if burns else set())
            )
        )
        earnings, missing = earnings_minor(
            {m.currency: m.total.net_minor for m in lines if m.currency in self.total},
            self.spend.known_usd,
            rates,
        )
        return EarningsFigures(
            cost_usd=self.spend.known_usd,
            platform_usd=self.spend.platform_usd,
            unknown_calls=self.spend.unknown_calls,
            money=lines,
            paid_units=self.paid_units,
            gift_units=self.gift_units,
            burned_units=self.burned_units if burns else None,
            earnings_minor=earnings,
            no_rate=missing,
            tax_unknown_batches=len(self.no_data()),
        )


# ── The report ─────────────────────────────────────────────────────────

SchoolKey = uuid.UUID | None
CourseKey = tuple[uuid.UUID | None, uuid.UUID | None]
StudentKey = tuple[uuid.UUID | None, uuid.UUID | None]


def _main_currency(figures: EarningsFigures) -> str | None:
    """The currency with the most money got in the month's total (ties: the
    earlier code) — the one rows are ordered by."""
    best = max(
        figures.money, key=lambda m: (m.total.gross_minor, m.currency), default=None
    )
    return None if best is None else best.currency


def _weight(figures: EarningsFigures, currency: str | None) -> tuple[int, Decimal]:
    """Ordering: more money got first, then more cost."""
    line = figures.line(currency) if currency is not None else None
    return (-(line.total.gross_minor if line else 0), -figures.cost_usd)


@dataclass(slots=True)
class _Month:
    """The exact sums of one month, by row."""

    total: _Tally
    excluded: _Tally
    excluded_students: set[uuid.UUID]
    schools: dict[SchoolKey, _Tally]
    courses: dict[CourseKey, _Tally]
    students: dict[StudentKey, _Tally]


async def _gather(
    session: AsyncSession,
    *,
    month: date,
    tenant_id: uuid.UUID | None,
    include_test_students: bool,
    tariffs: Mapping[str, FeeTariff],
) -> tuple[_Month, dict[uuid.UUID, _Person]]:
    first, last = month_bounds(month)
    start, end = utc_bounds(first, last)
    by_school = await build_cost_report(
        session,
        from_date=first,
        to_date=last,
        tenant_id=tenant_id,
        by="both",
        include_test_students=include_test_students,
    )
    by_task = await build_cost_report(
        session,
        from_date=first,
        to_date=last,
        tenant_id=tenant_id,
        by="task",
        include_test_students=include_test_students,
    )
    debits = await _debits(session, start, end, tenant_id)
    burned = await _burned(session, start, end, tenant_id)
    batches = await provider_batches(
        session, {d.batch_id for d in debits if d.currency is not None}, tariffs
    )
    links = await link_actions(session, {d.action for d in debits})
    people = await _people(
        session,
        {
            student
            for student in (
                *(row.student_id for row in by_school.students),
                *(d.payer_student_id for d in debits),
                *(d.beneficiary_student_id for d in debits),
                *(b.student_id for b in burned),
            )
            if student is not None
        },
        tenant_id,
    )

    def left_out(student_id: uuid.UUID | None) -> bool:
        person = people.get(student_id) if student_id is not None else None
        return not include_test_students and person is not None and person.test

    sums = _Month(
        total=_Tally(),
        excluded=_Tally(),
        excluded_students=set(),
        schools=defaultdict(_Tally),
        courses=defaultdict(_Tally),
        students=defaultdict(_Tally),
    )

    # The dollars: the cost report's rows, as they are.
    sums.total.spend = by_school.authors_total.spend
    for author in by_school.authors:
        tally = sums.schools[author.tenant_id]
        tally.spend = tally.spend + author.spend
    for task in by_task.tasks:
        tally = sums.courses[(task.tenant_id, task.course_node_id)]
        tally.spend = tally.spend + task.spend
    for student in by_school.students:
        if left_out(student.student_id):
            sums.excluded.spend = sums.excluded.spend + student.spend
            sums.excluded_students.add(student.student_id)
            continue
        tally = sums.students[(student.tenant_id, student.student_id)]
        tally.spend = tally.spend + student.spend

    # The money of the units used.
    for debit in debits:
        if paid_as(debit.action.kind) is ActionKind.REVIEW and debit.for_student:
            beneficiary = debit.beneficiary_student_id
            if left_out(beneficiary):
                assert beneficiary is not None
                sums.excluded.add_debit(debit, batches)
                sums.excluded_students.add(beneficiary)
            else:
                sums.students[(debit.tenant_id, beneficiary)].add_debit(debit, batches)
        if debit.payer_kind is AccountKind.STUDENT and left_out(debit.payer_student_id):
            continue
        sums.total.add_debit(debit, batches)
        sums.schools[debit.tenant_id].add_debit(debit, batches)
        course = links[debit.action].course_node_id
        sums.courses[(debit.tenant_id, course)].add_debit(debit, batches)

    # The paid units that burned: an account's, never a course's.
    for burn in burned:
        if burn.account_kind is AccountKind.STUDENT:
            if left_out(burn.student_id):
                assert burn.student_id is not None
                sums.excluded.add_burned(burn)
                sums.excluded_students.add(burn.student_id)
                continue
            sums.students[(burn.tenant_id, burn.student_id)].add_burned(burn)
        sums.total.add_burned(burn)
        sums.schools[burn.tenant_id].add_burned(burn)

    for school, _ in [*sums.courses, *sums.students]:
        sums.schools.setdefault(school, _Tally())  # its school is listed too
    return sums, people


async def _month(
    session: AsyncSession,
    *,
    month: date,
    tenant_id: uuid.UUID | None,
    include_test_students: bool,
    names: bool,
    rates: ExchangeRates,
    tariffs: Mapping[str, FeeTariff],
) -> tuple[MonthReport, set[uuid.UUID]]:
    sums, people = await _gather(
        session,
        month=month,
        tenant_id=tenant_id,
        include_test_students=include_test_students,
        tariffs=tariffs,
    )
    totals = sums.total.figures(rates, burns=True)
    currency = _main_currency(totals)
    schools_named = await _school_names(
        session, {s for s in sums.schools if s is not None}, tenant_id
    )
    titles = await _course_titles(
        session, {c for _, c in sums.courses if c is not None}, tenant_id
    )

    def courses_of(school: SchoolKey) -> tuple[CourseRow, ...]:
        rows = [
            CourseRow(
                course,
                titles.get(course) if course else None,
                tally.figures(rates, burns=False),
            )
            for (owner, course), tally in sums.courses.items()
            if owner == school
        ]
        return tuple(
            sorted(
                rows,
                key=lambda r: (
                    r.course_node_id is None,
                    r.title or "",
                    str(r.course_node_id),
                ),
            )
        )

    def students_of(school: SchoolKey) -> tuple[StudentRow, ...]:
        rows = []
        for (owner, student), tally in sums.students.items():
            if owner != school:
                continue
            person = people.get(student) if student is not None else None
            deleted = student is None or person is None or person.deleted
            rows.append(
                StudentRow(
                    student_id=student,
                    display_name=(
                        person.name
                        if names and person is not None and not deleted
                        else None
                    ),
                    deleted=deleted,
                    figures=tally.figures(rates, burns=True),
                )
            )
        return tuple(
            sorted(
                rows, key=lambda r: (*_weight(r.figures, currency), str(r.student_id))
            )
        )

    schools = sorted(
        (
            SchoolRow(
                tenant_id=school,
                name=schools_named.get(school) if school is not None else None,
                figures=tally.figures(rates, burns=True),
                courses=courses_of(school),
                students=students_of(school),
            )
            for school, tally in sums.schools.items()
        ),
        key=lambda r: (r.tenant_id is None, r.name or "", str(r.tenant_id)),
    )
    first, last = month_bounds(month)
    report = MonthReport(
        month=first,
        from_date=first,
        to_date=last,
        totals=totals,
        schools=tuple(schools),
        excluded=Excluded(
            students=len(sums.excluded_students),
            figures=sums.excluded.figures(rates, burns=True),
        ),
    )
    return report, sums.total.no_data()


async def build_earnings(
    session: AsyncSession,
    *,
    months: Iterable[date],
    tenant_id: uuid.UUID | None = None,
    include_test_students: bool = False,
    names: bool = False,
    rates: ExchangeRates | None = None,
    fee_tariffs: Mapping[str, FeeTariff] | None = None,
) -> EarningsReport:
    """Cost, money and earnings of each month (module docstring).

    ``months`` — first days (:func:`resolve_months`); ``rates`` — None: the
    settings' (:func:`.exchange_rates.load_exchange_rates`); ``fee_tariffs`` —
    None: the catalog's (``provider_fees``), as the partner's report. A
    student's name only with ``names`` (never an e-mail).
    """
    rates = load_exchange_rates() if rates is None else rates
    tariffs = get_catalog().provider_fees if fee_tariffs is None else fee_tariffs
    reports: list[MonthReport] = []
    no_data: set[uuid.UUID] = set()
    for month in months:
        report, without = await _month(
            session,
            month=month,
            tenant_id=tenant_id,
            include_test_students=include_test_students,
            names=names,
            rates=rates,
            tariffs=tariffs,
        )
        reports.append(report)
        no_data |= without
    return EarningsReport(
        tenant_id=tenant_id,
        include_test_students=include_test_students,
        names=names,
        rates=rates,
        months=tuple(reports),
        batches_without_provider_data=len(no_data),
    )
