"""The students' and authors' money under units not yet spent (Б-2 02.12, step 1).

What the platform still owes a service for: units that were paid for, are not
spent and have not burned. The owner asks for it at any moment, now or at a past
instant ``at`` (UTC), and wants it as a tree: everything -> a school (tenant) →
an account (the author's and its students').

Read-only: nothing here writes, and nothing of the journal's functions is
changed. Every query carries the tenant when one is asked for (``impl-rules#9``).

The state at ``at`` (a batch enters if ``created_at <= at < expires_at``; the
journal is insert-only, so the past is rebuilt from it, not stored):

    remaining = units - sum of movements of :data:`.kinds.OUTFLOW_KINDS` with
                ``created_at <= at``
    reserved  = units of the reservations that were in force at ``at``
                (``created_at <= at`` and no ``finished_at`` or one after
                ``at``), by their ``allocation``
    held      = units of the refunds and disputes that were held at ``at``
                (``created_at <= at`` and no ``decided_at`` or one after ``at``)
    free      = remaining - reserved - held

    ``held`` takes a refund's units from its ``refund_hold`` movement, not from
    the row: a refund made by order and refunded in part has its row's
    ``units`` overwritten by what was taken
    (:func:`.refunds._complete_order_hold`), so before its decision the row
    understates what was held. The movement keeps the first figure. At the
    present moment both are the same (the journal's own
    :func:`.journal.positions` reads the row of a held refund).

A batch with money is a purchase not marked as a test one (``billing_test_batches``;
the mark covers the batch's whole life) with a price and a currency — the
same rule as :func:`.review_money.review_debits`. Any other batch is a gift:
units only, no money. A share of a batch's price is
:func:`.review_money.batch_share`, exact; a figure is rounded ONCE, half up
(:func:`.review_money.round_minor`) — a row, a school and the total each from
their own exact sum, never from rounded rows below them.

Not in these numbers: the author's difference (the debt, ``billing_differences``
— units the account owes, not units it holds) and reservations without a batch
(an action settled without a reserve, ``allocation`` empty). The reserved or
held part of a batch that has expired at ``at`` is out as well: the batch is
(``expires_at <= at``), as the owner asked; :func:`.ledger.balance` still counts
it for as long as its action runs.

An account whose owner was deleted is anonymized (``tenant_id`` erased): its
units are shown under no school, as the rows of "a school unknown", closed.
``--tenant`` cannot reach them, the school is not known any more.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from fractions import Fraction
from typing import TYPE_CHECKING

from sqlalchemy import ColumnElement, func, select

from course_supporter.billing.errors import BillingInvalidError
from course_supporter.billing.journal import allocation_parts
from course_supporter.billing.kinds import (
    OUTFLOW_KINDS,
    AccountKind,
    AccountStatus,
    MovementKind,
)
from course_supporter.billing.review_money import (
    batch_share,
    paid_batch,
    round_minor,
)
from course_supporter.storage.orm import (
    BillingAccount,
    BillingBatch,
    BillingMovement,
    BillingRefund,
    BillingReservation,
    BillingTestBatch,
    Student,
    Tenant,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sqlalchemy.ext.asyncio import AsyncSession

_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_MINUTE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")


def resolve_at(value: str | None, now: datetime) -> datetime:
    """The moment to look at (UTC): ``YYYY-MM-DD`` is the end of that day,
    ``YYYY-MM-DDTHH:MM`` that minute; nothing is ``now``.

    Raises:
        BillingInvalidError: not one of those spellings, or a moment that has
            not come yet (the journal has no future; a day that has not ended
            is such a moment — leave ``--at`` out for now).
    """
    if value is None:
        return now
    try:
        if _DAY.fullmatch(value):
            at = datetime.combine(date.fromisoformat(value), time.max, tzinfo=UTC)
        elif _MINUTE.fullmatch(value):
            at = datetime.fromisoformat(value).replace(tzinfo=UTC)
        else:
            raise ValueError(value)
    except ValueError as exc:
        raise BillingInvalidError(
            f"--at {value!r} is not YYYY-MM-DD or YYYY-MM-DDTHH:MM (UTC)"
        ) from exc
    if at > now:
        raise BillingInvalidError(
            f"--at {value!r} is in the future (now is {now:%Y-%m-%dT%H:%M} UTC); "
            "the journal cannot be looked at ahead — a day counts to its end, so "
            "today is only given as a time, or leave --at out for now"
        )
    return at


# ── Figures ────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class CurrencyFigures:
    """The money of a row in one currency, whole minor units, each rounded once
    from its own exact sum (so the parts may differ from the total by one)."""

    currency: str
    free_minor: int
    reserved_minor: int
    held_minor: int
    total_minor: int


@dataclass(frozen=True, slots=True)
class Figures:
    """What lies under a row: units of the paid batches by group, their money by
    currency (sorted by code), and the units of the gifts (``total_units`` is
    free + reserved + held of the paid batches; gifts are counted apart)."""

    free_units: int = 0
    reserved_units: int = 0
    held_units: int = 0
    total_units: int = 0
    gifted_units: int = 0
    money: tuple[CurrencyFigures, ...] = ()

    def total_in(self, currency: str | None) -> int:
        """The money of all groups in the currency (0 if there is none)."""
        return next((m.total_minor for m in self.money if m.currency == currency), 0)


@dataclass(frozen=True, slots=True)
class PackageRow:
    """One batch of an account, as the owner reads it: a package of units."""

    created_at: datetime
    expires_at: datetime
    gift: bool
    units: int
    remaining: int
    figures: Figures


@dataclass(frozen=True, slots=True)
class AccountRow:
    """An account with units under it. ``student_id`` is ``None`` for the
    author's account and for an anonymized one; ``display_name`` only when
    names were asked for and the student is not deleted."""

    account_id: uuid.UUID
    kind: AccountKind
    student_id: uuid.UUID | None
    display_name: str | None
    closed: bool
    deleted: bool
    figures: Figures
    packages: tuple[PackageRow, ...]


@dataclass(frozen=True, slots=True)
class TenantRow:
    """A school: ``tenant_id`` and ``name`` are ``None`` for the accounts that
    were anonymized (the school is not known any more)."""

    tenant_id: uuid.UUID | None
    name: str | None
    figures: Figures
    accounts: tuple[AccountRow, ...]


@dataclass(frozen=True, slots=True)
class Excluded:
    """The accounts of service students left out, and what lay under them."""

    accounts: int
    figures: Figures


@dataclass(frozen=True, slots=True)
class UnspentReport:
    """The units under accounts at ``at``, as a tree (module docstring)."""

    at: datetime
    tenant_id: uuid.UUID | None
    include_test_students: bool
    names: bool
    totals: Figures
    tenants: tuple[TenantRow, ...]
    excluded: Excluded


# ── The state of each batch at ``at`` ──────────────────────────────────


@dataclass(slots=True)
class BatchState:
    """One batch at ``at``: its units by group, and what they were paid with."""

    batch_id: uuid.UUID
    account_id: uuid.UUID
    units: int
    created_at: datetime
    expires_at: datetime
    amount_paid_minor: int | None
    currency: str | None
    paid: bool
    """A batch with money: a purchase, not marked as a test one, with a price."""
    remaining: int
    reserved: int = 0
    held: int = 0

    @property
    def free(self) -> int:
        """Units neither reserved nor held."""
        return self.remaining - self.reserved - self.held

    def share(self, units: int) -> Fraction:
        """The exact money of ``units`` of this batch; zero for a gift."""
        if not self.paid or self.amount_paid_minor is None:
            return Fraction(0)
        return batch_share(units, self.amount_paid_minor, self.units)


def _of_tenant(tenant_id: uuid.UUID | None) -> tuple[ColumnElement[bool], ...]:
    """The tenant's condition on a query that joined ``billing_accounts``."""
    return () if tenant_id is None else (BillingAccount.tenant_id == tenant_id,)


async def batch_states(
    session: AsyncSession, *, at: datetime, tenant_id: uuid.UUID | None = None
) -> list[BatchState]:
    """Every batch in force at ``at`` (``created_at <= at < expires_at``) with
    its remaining, reserved and held units then; ``tenant_id`` limits it to one
    school's accounts, in every query."""
    marked = BillingTestBatch.batch_id.is_not(None)
    rows = await session.execute(
        select(
            BillingBatch.id,
            BillingBatch.account_id,
            BillingBatch.units,
            BillingBatch.created_at,
            BillingBatch.expires_at,
            BillingBatch.source,
            BillingBatch.amount_paid_minor,
            BillingBatch.currency,
            marked.label("marked"),
        )
        .join(BillingAccount, BillingAccount.id == BillingBatch.account_id)
        .outerjoin(BillingTestBatch, BillingTestBatch.batch_id == BillingBatch.id)
        .where(
            BillingBatch.created_at <= at,
            BillingBatch.expires_at > at,
            *_of_tenant(tenant_id),
        )
        .order_by(BillingBatch.created_at, BillingBatch.id)
    )
    states: dict[uuid.UUID, BatchState] = {}
    for (
        b_id,
        a_id,
        units,
        created,
        expires,
        source,
        paid,
        currency,
        is_marked,
    ) in rows.tuples():
        states[b_id] = BatchState(
            batch_id=b_id,
            account_id=a_id,
            units=int(units),
            created_at=created,
            expires_at=expires,
            amount_paid_minor=None if paid is None else int(paid),
            currency=currency,
            paid=paid_batch(
                source=source,
                marked=bool(is_marked),
                amount_paid_minor=paid,
                currency=currency,
            ),
            remaining=int(units),
        )
    if not states:
        return []

    outflow = await session.execute(
        select(BillingMovement.batch_id, func.sum(BillingMovement.units))
        .join(BillingAccount, BillingAccount.id == BillingMovement.account_id)
        .where(
            BillingMovement.batch_id.is_not(None),
            BillingMovement.kind.in_([kind.value for kind in OUTFLOW_KINDS]),
            BillingMovement.created_at <= at,
            *_of_tenant(tenant_id),
        )
        .group_by(BillingMovement.batch_id)
    )
    for out_id, taken in outflow.tuples():
        if out_id is not None and out_id in states:
            states[out_id].remaining -= int(taken)

    reservations = await session.execute(
        select(BillingReservation)
        .join(BillingAccount, BillingAccount.id == BillingReservation.account_id)
        .where(
            BillingReservation.created_at <= at,
            (BillingReservation.finished_at.is_(None))
            | (BillingReservation.finished_at > at),
            *_of_tenant(tenant_id),
        )
    )
    for reservation in reservations.scalars():
        for b_id, units in allocation_parts(reservation):
            if b_id in states:
                states[b_id].reserved += units

    hold_units = (
        select(
            BillingMovement.refund_id.label("refund_id"),
            func.sum(BillingMovement.units).label("units"),
        )
        .join(BillingAccount, BillingAccount.id == BillingMovement.account_id)
        .where(
            BillingMovement.kind == MovementKind.REFUND_HOLD.value,
            BillingMovement.refund_id.is_not(None),
            *_of_tenant(tenant_id),
        )
        .group_by(BillingMovement.refund_id)
        .subquery()
    )
    held = await session.execute(
        select(
            BillingRefund.batch_id,
            func.sum(func.coalesce(hold_units.c.units, BillingRefund.units)),
        )
        .join(BillingAccount, BillingAccount.id == BillingRefund.account_id)
        .outerjoin(hold_units, hold_units.c.refund_id == BillingRefund.id)
        .where(
            BillingRefund.created_at <= at,
            (BillingRefund.decided_at.is_(None)) | (BillingRefund.decided_at > at),
            *_of_tenant(tenant_id),
        )
        .group_by(BillingRefund.batch_id)
    )
    for b_id, units in held.tuples():
        if b_id in states:
            states[b_id].held += int(units)
    return list(states.values())


# ── Sums ───────────────────────────────────────────────────────────────

_ZERO = Fraction(0)


class _Tally:
    """Exact sums of batch states, kept until a figure is rounded."""

    __slots__ = ("free", "gifted", "held", "money", "reserved")

    def __init__(self) -> None:
        self.free = self.reserved = self.held = self.gifted = 0
        self.money: dict[str, list[Fraction]] = {}

    def add(self, state: BatchState) -> None:
        if not state.paid or state.currency is None:
            self.gifted += state.remaining
            return
        self.free += state.free
        self.reserved += state.reserved
        self.held += state.held
        free, reserved, held = self.money.setdefault(state.currency, [_ZERO] * 3)
        parts = (state.free, state.reserved, state.held)
        self.money[state.currency] = [
            total + state.share(units)
            for total, units in zip((free, reserved, held), parts, strict=True)
        ]

    def merge(self, other: _Tally) -> None:
        self.free += other.free
        self.reserved += other.reserved
        self.held += other.held
        self.gifted += other.gifted
        for currency, parts in other.money.items():
            mine = self.money.setdefault(currency, [_ZERO] * 3)
            self.money[currency] = [a + b for a, b in zip(mine, parts, strict=True)]

    @property
    def has_units(self) -> bool:
        return bool(self.free or self.reserved or self.held or self.gifted)

    def figures(self) -> Figures:
        """Round once, half up, each figure from its own exact sum."""
        return Figures(
            free_units=self.free,
            reserved_units=self.reserved,
            held_units=self.held,
            total_units=self.free + self.reserved + self.held,
            gifted_units=self.gifted,
            money=tuple(
                CurrencyFigures(
                    currency=currency,
                    free_minor=round_minor(free),
                    reserved_minor=round_minor(reserved),
                    held_minor=round_minor(held),
                    total_minor=round_minor(free + reserved + held),
                )
                for currency, (free, reserved, held) in sorted(self.money.items())
            ),
        )


def _tally(states: Iterable[BatchState]) -> _Tally:
    tally = _Tally()
    for state in states:
        tally.add(state)
    return tally


@dataclass(frozen=True, slots=True)
class _Owner:
    kind: AccountKind
    tenant_id: uuid.UUID | None
    tenant_name: str | None
    student_id: uuid.UUID | None
    display_name: str | None
    closed: bool
    deleted: bool
    test_student: bool


async def _owners(
    session: AsyncSession, ids: set[uuid.UUID], tenant_id: uuid.UUID | None
) -> dict[uuid.UUID, _Owner]:
    """Who each account is, as it is now."""
    rows = await session.execute(
        select(
            BillingAccount.id,
            BillingAccount.kind,
            BillingAccount.tenant_id,
            Tenant.name,
            BillingAccount.student_id,
            BillingAccount.status,
            BillingAccount.anonymized_at,
            Student.id,
            Student.display_name,
            Student.deleted_at,
            Student.is_test_student,
        )
        .outerjoin(Tenant, Tenant.id == BillingAccount.tenant_id)
        .outerjoin(Student, Student.id == BillingAccount.student_id)
        .where(BillingAccount.id.in_(ids), *_of_tenant(tenant_id))
    )
    owners: dict[uuid.UUID, _Owner] = {}
    for (
        a_id,
        kind,
        t_id,
        t_name,
        s_id,
        status,
        anonymized,
        found,
        name,
        deleted_at,
        service,
    ) in rows.tuples():
        gone = anonymized is not None or (s_id is not None and found is None)
        owners[a_id] = _Owner(
            kind=AccountKind(kind),
            tenant_id=t_id,
            tenant_name=t_name,
            student_id=s_id,
            display_name=name,
            closed=status == AccountStatus.CLOSED.value,
            deleted=gone or deleted_at is not None,
            test_student=bool(service),
        )
    return owners


def _package(state: BatchState) -> PackageRow:
    return PackageRow(
        created_at=state.created_at,
        expires_at=state.expires_at,
        gift=not state.paid,
        units=state.units,
        remaining=state.remaining,
        figures=_tally([state]).figures(),
    )


def _main_currency(totals: Figures) -> str | None:
    """The currency with the most money in the total, the one rows are ordered
    by (ties: the earlier code)."""
    best = max(totals.money, key=lambda m: (m.total_minor, m.currency), default=None)
    return None if best is None else best.currency


def _order_key(
    currency: str | None, figures: Figures, row_id: uuid.UUID | None
) -> tuple[int, int, int, str]:
    return (
        -figures.total_in(currency),
        -figures.total_units,
        -figures.gifted_units,
        str(row_id or ""),
    )


async def build_unspent(
    session: AsyncSession,
    *,
    at: datetime,
    tenant_id: uuid.UUID | None = None,
    include_test_students: bool = False,
    names: bool = False,
) -> UnspentReport:
    """The units under accounts at ``at`` (module docstring).

    ``names`` — the display names of the students that are not deleted; their
    e-mails are never read. A service student's accounts are left out unless
    ``include_test_students`` and counted in :attr:`UnspentReport.excluded`.

    Raises:
        BillingInvalidError: ``at`` has no time zone.
    """
    if at.utcoffset() is None:
        raise BillingInvalidError("the moment needs a time zone")
    states = [
        s
        for s in await batch_states(session, at=at, tenant_id=tenant_id)
        if s.remaining > 0 or s.reserved or s.held
    ]
    owners = await _owners(session, {s.account_id for s in states}, tenant_id)

    by_account: dict[uuid.UUID, list[BatchState]] = {}
    for state in states:
        if state.account_id in owners:
            by_account.setdefault(state.account_id, []).append(state)

    total, gone = _Tally(), _Tally()
    excluded_accounts = 0
    by_tenant: dict[uuid.UUID | None, list[uuid.UUID]] = {}
    tallies: dict[uuid.UUID, _Tally] = {}
    for account_id, own in by_account.items():
        tally = tallies[account_id] = _tally(own)
        if not tally.has_units:
            continue
        if owners[account_id].test_student and not include_test_students:
            gone.merge(tally)
            excluded_accounts += 1
            continue
        total.merge(tally)
        by_tenant.setdefault(owners[account_id].tenant_id, []).append(account_id)

    totals = total.figures()
    currency = _main_currency(totals)
    tenants: list[TenantRow] = []
    for t_id, account_ids in by_tenant.items():
        rows = sorted(
            (
                AccountRow(
                    account_id=a_id,
                    kind=owners[a_id].kind,
                    student_id=owners[a_id].student_id,
                    display_name=(
                        owners[a_id].display_name
                        if names and not owners[a_id].deleted
                        else None
                    ),
                    closed=owners[a_id].closed,
                    deleted=owners[a_id].deleted,
                    figures=tallies[a_id].figures(),
                    packages=tuple(_package(s) for s in by_account[a_id]),
                )
                for a_id in account_ids
            ),
            key=lambda row: _order_key(currency, row.figures, row.account_id),
        )
        school = _Tally()
        for a_id in account_ids:
            school.merge(tallies[a_id])
        tenants.append(
            TenantRow(
                tenant_id=t_id,
                name=owners[account_ids[0]].tenant_name,
                figures=school.figures(),
                accounts=tuple(rows),
            )
        )
    tenants.sort(key=lambda row: _order_key(currency, row.figures, row.tenant_id))
    return UnspentReport(
        at=at,
        tenant_id=tenant_id,
        include_test_students=include_test_students,
        names=names,
        totals=totals,
        tenants=tuple(tenants),
        excluded=Excluded(accounts=excluded_accounts, figures=gone.figures()),
    )
