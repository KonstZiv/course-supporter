"""Б-2 02.12, step 1: the money under units not yet spent (live DB).

``billing.unspent`` rebuilds the state of every batch at a moment from the
journal; ``scripts/billing_admin.py unspent`` prints it; ``billing.owner_page``
makes the one-file page of it. The journal is written by the ledger itself at
fixed instants, so a past moment is exact whatever day the test runs on; the
tests that compare with ``journal.positions`` / ``ledger.balance`` (they read
"now") write relative to now. The locks are named by the letters of the task
(а)-(ж); (з) — the ``costs`` and the billing-route tests — is the unchanged
suite.

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import argparse
import re
import uuid
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
from scripts import billing_admin
from sqlalchemy import delete, event, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.billing import (
    accounts,
    journal,
    ledger,
    owner_page,
    refunds,
    testmark,
    unspent,
)
from course_supporter.billing.accounts import (
    get_or_create_author_account,
    get_or_create_student_account,
)
from course_supporter.billing.errors import BillingInvalidError
from course_supporter.billing.kinds import (
    ActionKind,
    MarkOrigin,
    MovementKind,
    PayerSource,
)
from course_supporter.storage.orm import (
    BillingAccount,
    BillingBatch,
    BillingTestBatch,
    Student,
    Tenant,
)
from tests._helpers.billing_cleanup import drop_billing_of_tenant

pytestmark = pytest.mark.requires_db

Factory = async_sessionmaker[AsyncSession]
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.")

D = datetime
S1 = D(2026, 9, 1, tzinfo=UTC)


@dataclass(frozen=True)
class Learner:
    student_id: uuid.UUID
    account_id: uuid.UUID


@dataclass(frozen=True)
class World:
    tenant_id: uuid.UUID
    name: str
    author: uuid.UUID
    learners: dict[str, Learner]


@dataclass(frozen=True)
class Who:
    """A student: a name; a service student; a deleted one."""

    name: str | None = None
    service: bool = False
    deleted: bool = False


async def _make_world(factory: Factory, learners: dict[str, Who]) -> World:
    async with factory() as session:
        tenant = Tenant(name=f"bil-unspent-{uuid.uuid4().hex[:8]}")
        session.add(tenant)
        await session.flush()
        students = {
            key: Student(
                tenant_id=tenant.id,
                external_id=f"{key}-{uuid.uuid4().hex[:8]}",
                display_name=who.name,
                is_test_student=who.service,
                deleted_at=D(2026, 10, 20, tzinfo=UTC) if who.deleted else None,
                metadata_={"email": f"{key}@example.com"},
            )
            for key, who in learners.items()
        }
        session.add_all(students.values())
        await session.flush()
        author = await get_or_create_author_account(session, tenant_id=tenant.id)
        made = {
            key: await get_or_create_student_account(
                session, tenant_id=tenant.id, student_id=student.id
            )
            for key, student in students.items()
        }
        await session.commit()
        return World(
            tenant_id=tenant.id,
            name=tenant.name,
            author=author.id,
            learners={key: Learner(students[key].id, made[key].id) for key in students},
        )


async def _drop_world(factory: Factory, world: World) -> None:
    async with factory() as session:
        owned = select(BillingAccount.id).where(
            BillingAccount.tenant_id == world.tenant_id
        )
        batches = select(BillingBatch.id).where(BillingBatch.account_id.in_(owned))
        await session.execute(
            delete(BillingTestBatch).where(BillingTestBatch.batch_id.in_(batches))
        )
        await session.commit()
    anonymous = []
    async with factory() as session:
        anonymous = list(
            (
                await session.execute(
                    select(BillingAccount.id).where(
                        BillingAccount.id.in_(
                            [a.account_id for a in world.learners.values()]
                        )
                    )
                )
            ).scalars()
        )
    await drop_billing_of_tenant(factory, world.tenant_id, also_accounts=anonymous)
    async with factory() as session:
        await session.execute(
            delete(Student).where(Student.tenant_id == world.tenant_id)
        )
        await session.execute(delete(Tenant).where(Tenant.id == world.tenant_id))
        await session.commit()


@pytest.fixture()
async def worlds(session_factory: Factory) -> AsyncGenerator[list[World]]:
    made: list[World] = []
    yield made
    for world in made:
        await _drop_world(session_factory, world)


async def _world(
    factory: Factory, worlds: list[World], learners: dict[str, Who]
) -> World:
    world = await _make_world(factory, learners)
    worlds.append(world)
    return world


async def _buy(
    factory: Factory,
    account: uuid.UUID,
    units: int,
    minor: int,
    currency: str,
    at: datetime,
    *,
    marked: bool = False,
    order: str | None = None,
) -> uuid.UUID:
    async with factory() as session:
        credit = await ledger.credit_purchase(
            session,
            account_id=account,
            units=units,
            amount_paid_minor=minor,
            currency=currency,
            provider="fake",
            provider_transaction_id=order,
            provider_line_id=None if order is None else f"{order}-line",
            now=at,
        )
        if marked:
            await testmark.mark(
                session, batch_id=credit.batch.id, origin=MarkOrigin.CREDIT, now=at
            )
        await session.commit()
        return credit.batch.id


async def _gift(factory: Factory, account: uuid.UUID, units: int, at: datetime) -> None:
    async with factory() as session:
        await ledger.credit_admin(
            session, account_id=account, units=units, reason="pilot", actor="t", now=at
        )
        await session.commit()


async def _reserve(
    factory: Factory, account: uuid.UUID, key: str, units: int, at: datetime
) -> None:
    async with factory() as session:
        await ledger.reserve(
            session,
            action_kind=ActionKind.REVIEW,
            action_key=key,
            account_id=account,
            units=units,
            now=at,
        )
        await session.commit()


async def _settle(
    factory: Factory, account: uuid.UUID, key: str, fact: int, at: datetime
) -> None:
    async with factory() as session:
        await ledger.settle(
            session,
            action_kind=ActionKind.REVIEW,
            action_key=key,
            fact_units=fact,
            beneficiary_account_id=account,
            payer_source=PayerSource.DEFAULT,
            account_id=account,
            now=at,
        )
        await session.commit()


async def _report(
    factory: Factory, world: World | None, at: datetime, **kw: Any
) -> unspent.UnspentReport:
    async with factory() as session:
        return await unspent.build_unspent(
            session,
            at=at,
            tenant_id=None if world is None else world.tenant_id,
            **kw,
        )


async def _run(factory: Factory, *argv: str) -> str:
    """The command, as ``billing_admin.run`` runs it, in its own transaction."""
    args = billing_admin.build_parser().parse_args(["unspent", *argv])
    async with factory() as session, session.begin():
        return await billing_admin.unspent_cmd(session, args)


def _account(
    report: unspent.UnspentReport, account_id: uuid.UUID
) -> unspent.AccountRow:
    return next(
        a for t in report.tenants for a in t.accounts if a.account_id == account_id
    )


def _eur(figures: unspent.Figures) -> unspent.CurrencyFigures:
    return next(m for m in figures.money if m.currency == "EUR")


# ── (а) the same numbers as the journal's own ──────────────────────────


async def test_a_agrees_with_positions_and_balance_now(
    session_factory: Factory, worlds: list[World]
) -> None:
    """(а) At now each batch's remaining / reserved / held are
    ``journal.positions``', and an account's sums are ``ledger.balance``'s."""
    world = await _world(session_factory, worlds, {"s1": Who()})
    acc = world.learners["s1"].account_id
    now = D.now(UTC)
    day = timedelta(days=1)
    await _buy(session_factory, acc, 100, 10000, "EUR", now - 20 * day)
    batch_b = await _buy(session_factory, acc, 50, 6000, "EUR", now - 10 * day)
    await _gift(session_factory, acc, 25, now - 8 * day)
    await _reserve(session_factory, acc, "r1", 30, now - 5 * day)
    await _reserve(session_factory, acc, "r2", 20, now - 4 * day)
    await _settle(session_factory, acc, "r2", 12, now - 3 * day)
    async with session_factory() as session:
        await refunds.refund_hold(
            session,
            account_id=acc,
            batch_id=batch_b,
            units=10,
            provider="fake",
            provider_adjustment_id="adj-a",
            now=now - 2 * day,
        )
        await session.commit()

    at = D.now(UTC)
    async with session_factory() as session:
        states = {
            s.batch_id: s
            for s in await unspent.batch_states(
                session, at=at, tenant_id=world.tenant_id
            )
        }
        found = await journal.positions(session, acc)
        balance = await ledger.balance(session, acc, now=at)
    assert len(found) == len(states) == 3
    for position in found:
        state = states[position.batch.id]
        assert (state.remaining, state.reserved, state.held) == (
            position.remaining,
            position.reserved,
            position.held,
        )
        assert state.free == position.free
    assert sum(s.remaining for s in states.values()) == balance.balance
    assert sum(s.reserved for s in states.values()) == balance.reserved
    assert sum(s.held for s in states.values()) == balance.held
    assert sum(s.free for s in states.values()) == balance.available

    row = _account(await _report(session_factory, world, at), acc)
    assert row.figures.total_units + row.figures.gifted_units == balance.balance
    assert (row.figures.reserved_units, row.figures.held_units) == (30, 10)
    assert row.figures.gifted_units == 25


# ── (б) a past date, the history of one batch ──────────────────────────


async def test_b_history_on_each_moment_between_events(
    session_factory: Factory, worlds: list[World]
) -> None:
    """(б) Purchase -> reserve -> settle -> hold -> approval -> burn: the right
    numbers at each moment between the events, at the edges themselves, a batch
    made after ``at`` is not in, a batch expired at ``at`` is not in even with
    no burn written."""
    world = await _world(session_factory, worlds, {"s1": Who()})
    acc = world.learners["s1"].account_id
    old = await _buy(session_factory, acc, 10, 1000, "EUR", D(2026, 3, 1, tzinfo=UTC))
    batch = await _buy(session_factory, acc, 100, 10000, "EUR", S1)
    await _reserve(session_factory, acc, "h1", 30, D(2026, 9, 10, tzinfo=UTC))
    await _settle(session_factory, acc, "h1", 20, D(2026, 9, 12, tzinfo=UTC))
    async with session_factory() as session:
        await refunds.refund_hold(
            session,
            account_id=acc,
            batch_id=batch,
            units=15,
            provider="fake",
            provider_adjustment_id="adj-b",
            now=D(2026, 9, 15, tzinfo=UTC),
        )
        await session.commit()
    async with session_factory() as session:
        await refunds.refund_approve(
            session,
            provider="fake",
            provider_adjustment_id="adj-b",
            now=D(2026, 9, 20, tzinfo=UTC),
        )
        await session.commit()
    await _buy(session_factory, acc, 40, 6000, "EUR", D(2026, 10, 1, tzinfo=UTC))

    async def at(moment: datetime) -> tuple[int, int, int, int, int]:
        """units free / reserved / held / total, EUR total, of the account."""
        report = await _report(session_factory, world, moment)
        if not report.tenants:
            return (0, 0, 0, 0, 0)
        f = _account(report, acc).figures
        return (
            f.free_units,
            f.reserved_units,
            f.held_units,
            f.total_units,
            _eur(f).total_minor,
        )

    # before the second purchase: only the old batch (not yet expired: 2026-09-01)
    assert await at(D(2026, 8, 31, 23, tzinfo=UTC)) == (10, 0, 0, 10, 1000)
    # the old batch expired at 2026-09-01 and no burn is written: it is not in
    assert await at(D(2026, 9, 5, 12, tzinfo=UTC)) == (100, 0, 0, 100, 10000)
    assert await at(D(2026, 9, 10, 12, tzinfo=UTC)) == (70, 30, 0, 100, 10000)
    assert await at(D(2026, 9, 11, 12, tzinfo=UTC)) == (70, 30, 0, 100, 10000)
    # the settle's instant: the reserve is over and the debit is in
    assert await at(D(2026, 9, 12, tzinfo=UTC)) == (80, 0, 0, 80, 8000)
    assert await at(D(2026, 9, 13, tzinfo=UTC)) == (80, 0, 0, 80, 8000)
    assert await at(D(2026, 9, 16, tzinfo=UTC)) == (65, 0, 15, 80, 8000)
    # the decision's instant: the hold is over and the units are out
    assert await at(D(2026, 9, 20, tzinfo=UTC)) == (65, 0, 0, 65, 6500)
    # a batch made after ``at`` is not in; at its own instant it is
    assert await at(D(2026, 9, 30, tzinfo=UTC)) == (65, 0, 0, 65, 6500)
    assert await at(D(2026, 10, 1, tzinfo=UTC)) == (105, 0, 0, 105, 12500)
    assert await at(D(2026, 10, 2, tzinfo=UTC)) == (105, 0, 0, 105, 12500)

    # the burn of the old batch, written later, changes nothing of the past
    async with session_factory() as session:
        journal.write(
            session,
            account_id=acc,
            kind=MovementKind.BATCH_EXPIRED,
            units=10,
            now=D(2026, 9, 2, tzinfo=UTC),
            batch_id=old,
        )
        await session.commit()
    assert await at(D(2026, 8, 31, 23, tzinfo=UTC)) == (10, 0, 0, 10, 1000)
    assert await at(D(2026, 9, 5, 12, tzinfo=UTC)) == (100, 0, 0, 100, 10000)


async def test_b_a_lost_dispute_takes_its_units_out_of_the_batch(
    session_factory: Factory, worlds: list[World]
) -> None:
    """(б) A dispute held the free units; lost, they leave the batch (a
    ``refund_completed`` movement, an outflow): held before, gone after."""
    world = await _world(session_factory, worlds, {"s1": Who()})
    acc = world.learners["s1"].account_id
    await _buy(session_factory, acc, 100, 10000, "EUR", S1, order="ord-d")
    async with session_factory() as session:
        await refunds.dispute_hold(
            session,
            provider="fake",
            dispute_id="disp-1",
            transaction_id="ord-d",
            now=D(2026, 9, 5, tzinfo=UTC),
        )
        await session.commit()
    async with session_factory() as session:
        await refunds.dispute_lost(
            session, provider="fake", dispute_id="disp-1", now=D(2026, 9, 9, tzinfo=UTC)
        )
        await session.commit()
    during = _account(
        await _report(session_factory, world, D(2026, 9, 7, tzinfo=UTC)), acc
    ).figures
    assert (during.free_units, during.held_units) == (0, 100)
    assert _eur(during).held_minor == 10000
    after = await _report(session_factory, world, D(2026, 9, 9, tzinfo=UTC))
    assert after.tenants == ()


async def test_b_a_partly_refunded_order_hold_keeps_what_was_held(
    session_factory: Factory, worlds: list[World]
) -> None:
    """(б) A hold by order of 50 units, refunded for 30: the row's ``units`` is
    overwritten with 30 at the decision, yet before it 50 were held."""
    world = await _world(session_factory, worlds, {"s1": Who()})
    acc = world.learners["s1"].account_id
    await _buy(session_factory, acc, 100, 10000, "EUR", S1, order="ord-p")
    async with session_factory() as session:
        await refunds.order_hold(
            session,
            provider="fake",
            order_id="ord-p",
            units=50,
            now=D(2026, 9, 5, tzinfo=UTC),
        )
        await session.commit()
    async with session_factory() as session:
        taken = await refunds.refund_at_provider(
            session,
            provider="fake",
            provider_adjustment_id="adj-p",
            transaction_id="ord-p",
            amount_minor=3000,
            currency="EUR",
            now=D(2026, 9, 9, tzinfo=UTC),
        )
        await session.commit()
    assert taken.units == 30
    before = _account(
        await _report(session_factory, world, D(2026, 9, 7, tzinfo=UTC)), acc
    ).figures
    assert (before.free_units, before.held_units) == (50, 50)
    after = _account(
        await _report(session_factory, world, D(2026, 9, 10, tzinfo=UTC)), acc
    ).figures
    assert (after.free_units, after.held_units, after.total_units) == (70, 0, 70)


# ── (в) the money ──────────────────────────────────────────────────────


async def test_c_money_rounds_once_per_row_and_sums_from_exact_shares(
    session_factory: Factory, worlds: list[World]
) -> None:
    """(в) Two batches of different price on one account: the sum of their
    shares; one third of 1.00 on each of two accounts rounds to 0.33 + 0.33 on
    the rows and to 0.67 on the school and the total."""
    world = await _world(session_factory, worlds, {"s1": Who(), "s2": Who()})
    s1, s2 = world.learners["s1"].account_id, world.learners["s2"].account_id
    third = await _buy(session_factory, s1, 3, 100, "EUR", S1)
    await _buy(session_factory, s1, 7, 250, "EUR", S1 + timedelta(days=1))
    await _buy(session_factory, s2, 3, 100, "EUR", S1)
    await _settle(session_factory, s1, "c1", 2, S1 + timedelta(days=2))
    await _settle(session_factory, s2, "c2", 2, S1 + timedelta(days=2))
    at = S1 + timedelta(days=3)
    report = await _report(session_factory, world, at, include_test_students=True)

    # s1: 1 unit of 100/3 = 33.333.. plus 7 units of 250/7 = 250 -> 283.33.. -> 283
    assert _eur(_account(report, s1).figures).free_minor == 283
    assert _eur(_account(report, s1).figures).total_minor == 283
    assert _eur(_account(report, s2).figures).free_minor == 33  # 33.33.. once
    school = report.tenants[0].figures
    assert _eur(school).free_minor == 317  # 316.66.. from the exact shares
    assert _eur(report.totals).free_minor == 317
    assert 283 + 33 == 316  # not the rounded rows' sum
    del third

    # one third on each of two accounts, nothing else: 33 + 33 on the rows, 67 up
    world2 = await _world(session_factory, worlds, {"a": Who(), "b": Who()})
    for key in ("a", "b"):
        acc = world2.learners[key].account_id
        await _buy(session_factory, acc, 3, 100, "EUR", S1)
        await _settle(session_factory, acc, f"c-{key}", 2, S1 + timedelta(days=1))
    two = await _report(session_factory, world2, at)
    assert [_eur(a.figures).free_minor for a in two.tenants[0].accounts] == [33, 33]
    assert _eur(two.tenants[0].figures).free_minor == 67
    assert _eur(two.totals).free_minor == 67


async def test_c_money_follows_the_group_of_the_units(
    session_factory: Factory, worlds: list[World]
) -> None:
    """(в) Free, reserved and held money are the share of their own units."""
    world = await _world(session_factory, worlds, {"s1": Who()})
    acc = world.learners["s1"].account_id
    batch = await _buy(session_factory, acc, 100, 10000, "EUR", S1)
    await _reserve(session_factory, acc, "g1", 30, S1 + timedelta(days=1))
    async with session_factory() as session:
        await refunds.refund_hold(
            session,
            account_id=acc,
            batch_id=batch,
            units=10,
            provider="fake",
            provider_adjustment_id="adj-g",
            now=S1 + timedelta(days=1),
        )
        await session.commit()
    f = _account(
        await _report(session_factory, world, S1 + timedelta(days=2)), acc
    ).figures
    eur = _eur(f)
    assert (f.free_units, f.reserved_units, f.held_units) == (60, 30, 10)
    assert (eur.free_minor, eur.reserved_minor, eur.held_minor, eur.total_minor) == (
        6000,
        3000,
        1000,
        10000,
    )


# ── (г) gifts: units only ──────────────────────────────────────────────


async def test_d_gifts_and_marked_test_purchases_carry_no_money(
    session_factory: Factory, worlds: list[World]
) -> None:
    """(г) An admin credit and a marked test purchase are units only; the mark
    covers the batch's whole life, so a past moment also has no money for it."""
    world = await _world(session_factory, worlds, {"s1": Who()})
    acc = world.learners["s1"].account_id
    await _gift(session_factory, acc, 40, S1)
    await _buy(session_factory, acc, 20, 500, "EUR", S1, marked=True)
    for at in (S1 + timedelta(days=1), D.now(UTC)):
        f = _account(await _report(session_factory, world, at), acc).figures
        assert f.gifted_units == 60
        assert (f.free_units, f.reserved_units, f.total_units) == (0, 0, 0)
        assert f.money == ()
    assert (
        await _report(session_factory, world, S1 + timedelta(days=1))
    ).totals.money == ()


# ── (ґ) two currencies ─────────────────────────────────────────────────


async def test_e_currencies_are_kept_apart(
    session_factory: Factory, worlds: list[World]
) -> None:
    """(ґ) Two currencies: separate sums in the row, the school and the total."""
    world = await _world(session_factory, worlds, {"s1": Who(), "s2": Who()})
    s1, s2 = world.learners["s1"].account_id, world.learners["s2"].account_id
    await _buy(session_factory, s1, 10, 1000, "EUR", S1)
    await _buy(session_factory, s1, 20, 3000, "USD", S1)
    await _buy(session_factory, s2, 5, 500, "EUR", S1)
    report = await _report(session_factory, world, S1 + timedelta(days=1))

    def money(f: unspent.Figures) -> dict[str, int]:
        return {m.currency: m.total_minor for m in f.money}

    assert money(_account(report, s1).figures) == {"EUR": 1000, "USD": 3000}
    assert money(_account(report, s2).figures) == {"EUR": 500}
    assert money(report.tenants[0].figures) == {"EUR": 1500, "USD": 3000}
    assert money(report.totals) == {"EUR": 1500, "USD": 3000}
    assert report.totals.total_units == 35  # units do not depend on the currency
    out = await _run(
        session_factory,
        "--tenant",
        str(world.tenant_id),
        "--at",
        "2026-09-02",
        "--format",
        "csv",
    )
    header = out.splitlines()[0].split(",")
    assert {"EUR_total_minor", "USD_total_minor"} <= set(header)


# ── (д) service students ───────────────────────────────────────────────


async def test_f_service_students_are_left_out_and_counted(
    session_factory: Factory, worlds: list[World]
) -> None:
    """(д) A service student is out by default, the "excluded" line has their
    numbers, and ``--include-test-students`` brings them back."""
    world = await _world(
        session_factory, worlds, {"real": Who(), "svc": Who(service=True)}
    )
    real, svc = world.learners["real"], world.learners["svc"]
    await _buy(session_factory, real.account_id, 10, 1000, "EUR", S1)
    await _buy(session_factory, svc.account_id, 7, 700, "EUR", S1)
    await _gift(session_factory, svc.account_id, 3, S1)
    at = S1 + timedelta(days=1)

    report = await _report(session_factory, world, at)
    assert [a.account_id for a in report.tenants[0].accounts] == [real.account_id]
    assert report.totals.total_units == 10
    assert report.excluded.accounts == 1
    assert report.excluded.figures.free_units == 7
    assert report.excluded.figures.gifted_units == 3
    assert _eur(report.excluded.figures).total_minor == 700

    out = await _run(
        session_factory, "--tenant", str(world.tenant_id), "--at", "2026-09-02"
    )
    assert "excluded: 1 accounts of test students" in out
    assert "free_units 7" in out and "gifted_units 3" in out and "EUR 700" in out
    assert str(svc.student_id) not in out

    with_all = await _report(session_factory, world, at, include_test_students=True)
    assert {a.account_id for a in with_all.tenants[0].accounts} == {
        real.account_id,
        svc.account_id,
    }
    assert with_all.totals.total_units == 17
    assert with_all.excluded.accounts == 0
    out_all = await _run(
        session_factory,
        "--tenant",
        str(world.tenant_id),
        "--at",
        "2026-09-02",
        "--include-test-students",
    )
    assert str(svc.student_id) in out_all
    assert "excluded:" not in out_all


# ── (е) names, never e-mails ───────────────────────────────────────────


async def test_g_names_only_with_the_flag_and_e_mails_never(
    session_factory: Factory, worlds: list[World]
) -> None:
    """(е) Names are not in any format by default; with ``--names`` they are
    (a deleted student's never); e-mails are never."""
    world = await _world(
        session_factory,
        worlds,
        {
            "ann": Who(name="Олена Тестова"),
            "gone": Who(name="Петро Видалений", deleted=True),
        },
    )
    for key in ("ann", "gone"):
        await _buy(session_factory, world.learners[key].account_id, 10, 1000, "EUR", S1)
    base = ("--tenant", str(world.tenant_id), "--at", "2026-09-02")
    for fmt in ("table", "csv", "html"):
        plain = await _run(session_factory, *base, "--format", fmt)
        assert "Олена" not in plain and "Петро" not in plain
        assert str(world.learners["ann"].student_id) in plain
        named = await _run(session_factory, *base, "--format", fmt, "--names")
        assert "Олена Тестова" in named
        assert "Петро" not in named  # deleted: no name
        assert not EMAIL.search(plain + named)
        assert "example.com" not in plain + named


async def test_g_closed_and_deleted_rows_are_marked_and_the_anonymized_have_no_school(
    session_factory: Factory, worlds: list[World]
) -> None:
    """A closed account or a deleted student with units is a marked row; an
    anonymized account is under no school and ``--tenant`` cannot reach it."""
    world = await _world(
        session_factory,
        worlds,
        {"live": Who(), "gone": Who(deleted=True), "anon": Who(deleted=True)},
    )
    for key in world.learners:
        await _buy(session_factory, world.learners[key].account_id, 10, 1000, "EUR", S1)
    gone = world.learners["gone"].account_id
    anon = world.learners["anon"]
    async with session_factory() as session:
        await session.execute(
            update(BillingAccount)
            .where(BillingAccount.id == gone)
            .values(status="closed", closed_at=D(2026, 10, 21, tzinfo=UTC))
        )
        await accounts.anonymize_student_accounts(
            session, anon.student_id, actor="t", now=D(2026, 10, 22, tzinfo=UTC)
        )
        await session.commit()
    at = S1 + timedelta(days=1)
    report = await _report(session_factory, world, at)
    assert {a.account_id for a in report.tenants[0].accounts} == {
        world.learners["live"].account_id,
        gone,
    }
    row = _account(report, gone)
    assert (row.closed, row.deleted) == (True, True)
    assert _account(report, world.learners["live"].account_id).closed is False
    out = await _run(
        session_factory, "--tenant", str(world.tenant_id), "--at", "2026-09-02"
    )
    assert "[closed, deleted]" in out

    everyone = await _report(session_factory, None, at)
    unknown = next(t for t in everyone.tenants if t.tenant_id is None)
    row = next(a for a in unknown.accounts if a.account_id == anon.account_id)
    assert (row.closed, row.deleted, row.student_id) == (True, True, None)


# ── (є) the tenant ─────────────────────────────────────────────────────


async def test_h_tenant_is_in_every_query_and_the_other_school_stays_out(
    session_factory: Factory, worlds: list[World]
) -> None:
    """(є) ``--tenant``: the other school is not in the rows or the totals, and
    every query that reads billing carries the tenant."""
    mine = await _world(session_factory, worlds, {"s1": Who()})
    other = await _world(session_factory, worlds, {"s1": Who()})
    batch = await _buy(
        session_factory, mine.learners["s1"].account_id, 10, 1000, "EUR", S1
    )
    await _buy(session_factory, other.learners["s1"].account_id, 99, 9900, "EUR", S1)
    await _reserve(session_factory, mine.learners["s1"].account_id, "t1", 4, S1)
    async with session_factory() as session:
        await refunds.refund_hold(
            session,
            account_id=mine.learners["s1"].account_id,
            batch_id=batch,
            units=2,
            provider="fake",
            provider_adjustment_id="adj-t",
            now=S1,
        )
        await session.commit()
    at = S1 + timedelta(days=1)
    report = await _report(session_factory, mine, at)
    assert [t.tenant_id for t in report.tenants] == [mine.tenant_id]
    assert report.totals.total_units == 10
    wide = await _report(session_factory, None, at)
    assert {mine.tenant_id, other.tenant_id} <= {t.tenant_id for t in wide.tenants}

    statements: list[str] = []

    def spy(_c: Any, _cur: Any, statement: str, *_a: Any) -> None:
        statements.append(statement)

    async with session_factory() as session:
        sync_engine = session.bind.sync_engine
        event.listen(sync_engine, "before_cursor_execute", spy)
        try:
            await unspent.build_unspent(session, at=at, tenant_id=mine.tenant_id)
        finally:
            event.remove(sync_engine, "before_cursor_execute", spy)
    reads = [s for s in statements if "billing_" in s]
    assert len(reads) >= 5  # batches, outflow, reserves, holds, owners
    assert all("billing_accounts.tenant_id" in s for s in reads)
    refunds_read = next(s for s in reads if "FROM billing_refunds" in s)
    assert refunds_read.count("billing_accounts.tenant_id") == 2  # hold sum too

    out = await _run(session_factory, "--tenant", mine.name, "--at", "2026-09-02")
    assert str(other.tenant_id) not in out and other.name not in out


# ── (ж) the page ───────────────────────────────────────────────────────


def _files(folder: Path) -> list[str]:
    """What lies in the folder: the command writes nothing to the disk."""
    return [entry.name for entry in folder.iterdir()]


class _Page(HTMLParser):
    """What the page's HTML contains: tags, attributes, the nesting of details."""

    def __init__(self) -> None:
        super().__init__()
        self.tags: list[str] = []
        self.attrs: list[tuple[str, str | None]] = []
        self.stack: list[str] = []
        self.max_details_depth = 0
        self.details_depths: set[int] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append(tag)
        self.attrs += attrs
        if tag not in {"meta", "br", "link", "img", "input"}:
            self.stack.append(tag)
        if tag == "details":
            depth = self.stack.count("details")
            self.details_depths.add(depth)
            self.max_details_depth = max(self.max_details_depth, depth)

    def handle_endtag(self, tag: str) -> None:
        while self.stack and self.stack.pop() != tag:
            pass


async def test_i_html_is_one_self_contained_file_with_nested_details(
    session_factory: Factory, worlds: list[World], tmp_path: Path, monkeypatch: Any
) -> None:
    """(ж) One file: no script, style link, font, image or request; nested
    ``<details>`` for the school and the account; Ukrainian labels; noindex; no
    e-mail or provider id; a future ``--at`` is refused; nothing is written to
    the disk."""
    world = await _world(session_factory, worlds, {"s1": Who(name="Ім'я")})
    acc = world.learners["s1"].account_id
    await _buy(session_factory, acc, 10, 1000, "EUR", S1, order="ord-secret-77")
    await _buy(session_factory, acc, 5, 800, "USD", S1)
    await _gift(session_factory, acc, 3, S1)
    monkeypatch.chdir(tmp_path)
    page = await _run(
        session_factory,
        "--tenant",
        str(world.tenant_id),
        "--at",
        "2026-09-02",
        "--format",
        "html",
    )
    assert _files(tmp_path) == []
    assert page.startswith("<!doctype html>")
    parsed = _Page()
    parsed.feed(page)
    assert "script" not in parsed.tags and "link" not in parsed.tags
    assert not {"img", "iframe", "object", "embed", "audio", "video"} & set(parsed.tags)
    assert not [a for a, _ in parsed.attrs if a in {"src", "href", "srcset", "action"}]
    assert not re.search(r"https?:|//|@import|url\(|\son[a-z]+=", page)
    assert {1, 2, 3} <= parsed.details_depths  # all > school > account
    assert 'name="robots" content="noindex' in page
    assert '<html lang="uk">' in page
    for phrase in (
        "Вільні юніти",
        "у резерві поточних перевірок",
        "утримано під повернення чи спір",
        "Подаровані юніти",
        "Гроші сплачено з податком",
        "Стан на момент",
        "Зібрано",
        "Імена студентів",
        "Службові студенти",
    ):
        assert phrase.lower() in page.lower()
    assert "партія" not in page.lower() and "рух журналу" not in page.lower()
    assert "ord-secret-77" not in page and not EMAIL.search(page)
    assert world.name in page and str(world.tenant_id) in page

    with pytest.raises(BillingInvalidError, match="future"):
        await _run(session_factory, "--at", "2999-01-01", "--format", "html")
    with pytest.raises(BillingInvalidError, match="future"):
        today = D.now(UTC).strftime("%Y-%m-%d")  # the day has not ended
        await _run(session_factory, "--at", today)


def test_i_main_refuses_a_future_at_and_writes_nothing(
    tmp_path: Path, monkeypatch: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """(ж) Through ``main``: exit status 1, the reason on stderr, no file."""
    monkeypatch.chdir(tmp_path)
    code = billing_admin.main(["unspent", "--at", "2999-01-01", "--format", "html"])
    captured = capsys.readouterr()
    assert code == 1
    assert "future" in captured.err and captured.out == ""
    assert _files(tmp_path) == []


def test_i_arguments_are_what_the_task_says() -> None:
    parser = billing_admin.build_parser()
    args = parser.parse_args(["unspent"])
    assert isinstance(args, argparse.Namespace)
    assert (args.at, args.tenant, args.names, args.include_test_students, args.fmt) == (
        None,
        None,
        False,
        False,
        "table",
    )
    page = owner_page.render_page(title="t", meta=[], sections=[])
    assert "noindex" in page
