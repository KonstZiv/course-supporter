"""When a purchase is credited — Creem's ``checkout.completed`` (Б-2, 19.12).

Units are credited only when the event answers the platform's own checkout
(``checkout_ref`` → ``billing_checkouts``: the same provider, account and
package, not linked to another purchase) and the product paid for is the
catalog's product of that package in the provider's mode. Anything else —
and a purchase the adapter cannot read, and a refund of a purchase that
credited nothing — is recorded FAILED, for a person to settle, and answered
2xx so the provider does not send it again.

Over HTTP, through the webhook route, with Creem's adapter (nothing leaves
the process). Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from collections.abc import AsyncGenerator, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.api.app import app
from course_supporter.api.deps import (
    get_billing_catalog,
    get_payment_registry,
    get_session,
)
from course_supporter.billing import ledger
from course_supporter.billing.payments.catalog import Catalog, Package
from course_supporter.billing.payments.creem import (
    CREEM,
    LIVE_API_BASE,
    SIGNATURE_HEADER,
    TEST_API_BASE,
    CreemProvider,
)
from course_supporter.billing.payments.registry import ProviderRegistry
from course_supporter.storage.orm import (
    BillingAccount,
    BillingAuditEntry,
    BillingBatch,
    BillingBatchProviderFigures,
    BillingCheckout,
    BillingMovement,
    BillingProviderEvent,
    BillingRefund,
    BillingTestBatch,
    Student,
    Tenant,
)

pytestmark = pytest.mark.requires_db

WEBHOOK = f"/api/v1/billing/webhooks/{CREEM}"
SECRET = "whsec_for_settlement_tests_only"

SMALL = Package(id="small", units=500, prices_minor={"EUR": 999}, active=True)
LARGE = Package(id="large", units=10000, prices_minor={"EUR": 6999}, active=True)
CATALOG = Catalog(
    packages=(SMALL, LARGE),
    providers={CREEM: {"small": "prod_small_test", "large": "prod_large_test"}},
    providers_live={CREEM: {"small": "prod_small_live", "large": "prod_large_live"}},
)
PRICE = {"small": 999, "large": 6999}


@dataclass
class World:
    tenant_id: uuid.UUID
    alice: uuid.UUID
    """A student's account: the payer of these tests."""
    bob: uuid.UUID
    """Another student's account."""
    token: str
    live: bool = False
    """The registry's Creem is in its live mode."""
    made: list[str] = field(default_factory=list)

    def id(self, prefix: str, name: str) -> str:
        return f"{prefix}_{self.token}_{name}"

    @property
    def creem(self) -> CreemProvider:
        return CreemProvider(
            api_key="creem_key_for_tests_only",
            webhook_secret=SECRET,
            api_base=LIVE_API_BASE if self.live else TEST_API_BASE,
            transport=httpx.MockTransport(lambda _: httpx.Response(500)),
        )


@pytest.fixture()
async def world(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[World]:
    async with session_factory() as session:
        tenant = Tenant(name=f"bil-settle-{uuid.uuid4().hex[:8]}")
        session.add(tenant)
        await session.flush()
        students = [
            Student(tenant_id=tenant.id, external_id=f"settle-{name}")
            for name in ("alice", "bob")
        ]
        session.add_all(students)
        await session.flush()
        accounts = [
            BillingAccount(kind="student", tenant_id=tenant.id, student_id=s.id)
            for s in students
        ]
        session.add_all(accounts)
        await session.commit()
    made = World(
        tenant_id=tenant.id,
        alice=accounts[0].id,
        bob=accounts[1].id,
        token=uuid.uuid4().hex[:12],
    )

    yield made

    async with session_factory() as session:
        ids = [made.alice, made.bob]
        batches = select(BillingBatch.id).where(BillingBatch.account_id.in_(ids))
        owned = list((await session.execute(batches)).scalars())
        await session.execute(
            delete(BillingProviderEvent).where(
                or_(
                    BillingProviderEvent.provider_event_id.like(f"evt_{made.token}_%"),
                    BillingProviderEvent.account_id.in_(ids),
                )
            )
        )
        await session.execute(
            delete(BillingTestBatch).where(BillingTestBatch.batch_id.in_(batches))
        )
        await session.execute(
            delete(BillingBatchProviderFigures).where(
                BillingBatchProviderFigures.batch_id.in_(batches)
            )
        )
        for model, column in (
            (BillingMovement, BillingMovement.account_id),
            (BillingRefund, BillingRefund.account_id),
            (BillingCheckout, BillingCheckout.account_id),
            (BillingBatch, BillingBatch.account_id),
        ):
            await session.execute(delete(model).where(column.in_(ids)))
        await session.execute(
            delete(BillingAuditEntry).where(
                BillingAuditEntry.entity_id.in_(ids + owned)
            )
        )
        await session.execute(delete(BillingAccount).where(BillingAccount.id.in_(ids)))
        await session.execute(
            delete(Student).where(Student.tenant_id == made.tenant_id)
        )
        await session.execute(delete(Tenant).where(Tenant.id == made.tenant_id))
        await session.commit()


@pytest.fixture()
def routes(
    session_factory: async_sessionmaker[AsyncSession], world: World
) -> Iterator[None]:
    async def _session() -> AsyncGenerator[AsyncSession]:
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_session] = _session
    app.dependency_overrides[get_payment_registry] = lambda: ProviderRegistry(
        [world.creem]
    )
    app.dependency_overrides[get_billing_catalog] = lambda: CATALOG
    yield
    app.dependency_overrides.clear()


# ── Helpers ────────────────────────────────────────────────────────────


async def _checkout(
    session_factory: async_sessionmaker[AsyncSession],
    world: World,
    *,
    account: uuid.UUID,
    package: str,
) -> uuid.UUID:
    """A checkout the platform opened (as ``start_checkout`` records it)."""
    ref = uuid.uuid4()
    async with session_factory() as session:
        session.add(
            BillingCheckout(
                id=ref,
                account_id=account,
                package_id=package,
                provider=CREEM,
                provider_checkout_id=world.id("ch", ref.hex[:8]),
            )
        )
        await session.commit()
    return ref


def _paid(
    world: World,
    name: str,
    *,
    account: uuid.UUID,
    package: str | None,
    product: str,
    checkout_ref: uuid.UUID | None,
    amount_paid: int | None = -1,
    units: int = 1,
) -> dict[str, Any]:
    """Creem's ``checkout.completed`` (https://docs.creem.io/code/webhooks).

    ``amount_paid`` -1: the package's price; None: absent. ``package`` None:
    no ``package_id`` in the metadata.
    """
    metadata: dict[str, Any] = {"account_id": str(account)}
    if package is not None:
        metadata["package_id"] = package
    if checkout_ref is not None:
        metadata["checkout_ref"] = str(checkout_ref)
    order: dict[str, Any] = {
        "object": "order",
        "id": world.id("ord", name),
        "product": product,
        "currency": "EUR",
        "status": "paid",
        "type": "onetime",
    }
    if amount_paid is not None:
        order["amount_paid"] = (
            PRICE.get(package or "", 999) if amount_paid == -1 else amount_paid
        )
    return {
        "id": world.id("evt", name),
        "eventType": "checkout.completed",
        "created_at": 1766100000000,
        "object": {
            "id": world.id("ch", name),
            "object": "checkout",
            "order": order,
            "product": {"id": product, "object": "product"},
            "units": units,
            "customer": {"id": "cust_1", "email": "customer@emaildomain"},
            "status": "completed",
            "metadata": metadata,
        },
    }


def _refund(world: World, name: str, order: str, amount: int) -> dict[str, Any]:
    return {
        "id": world.id("evt", name),
        "eventType": "refund.created",
        "created_at": 1766100100000,
        "object": {
            "id": world.id("ref", name),
            "object": "refund",
            "status": "succeeded",
            "refund_amount": amount,
            "refund_currency": "EUR",
            "transaction": {"id": "tran_x", "object": "transaction", "order": order},
            "order": {"object": "order", "id": order, "currency": "EUR"},
        },
    }


def _dispute(world: World, name: str, order: str, amount: int) -> dict[str, Any]:
    """Creem's ``dispute.created`` (https://docs.creem.io/code/webhooks)."""
    return {
        "id": world.id("evt", name),
        "eventType": "dispute.created",
        "created_at": 1766100200000,
        "object": {
            "id": world.id("disp", name),
            "object": "dispute",
            "amount": amount,
            "currency": "EUR",
            "transaction": {"id": "tran_x", "object": "transaction", "order": order},
            "order": {"object": "order", "id": order, "currency": "EUR"},
            "checkout": {"id": "ch_x", "object": "checkout", "status": "completed"},
        },
    }


async def _send(payload: dict[str, Any]) -> Response:
    body = json.dumps(payload).encode()
    signature = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.post(
            WEBHOOK, content=body, headers={SIGNATURE_HEADER: signature}
        )


@dataclass(frozen=True)
class Seen:
    """What the journal holds for the tests' accounts."""

    units: int
    batches: int
    movements: int
    events: int
    linked: int


async def _seen(
    session_factory: async_sessionmaker[AsyncSession], world: World
) -> Seen:
    ids = [world.alice, world.bob]
    async with session_factory() as session:
        units = await session.scalar(
            select(func.coalesce(func.sum(BillingBatch.units), 0)).where(
                BillingBatch.account_id.in_(ids)
            )
        )
        batches = await session.scalar(
            select(func.count()).where(BillingBatch.account_id.in_(ids))
        )
        movements = await session.scalar(
            select(func.count()).where(BillingMovement.account_id.in_(ids))
        )
        events = await session.scalar(
            select(func.count()).where(
                BillingProviderEvent.provider_event_id.like(f"evt_{world.token}_%")
            )
        )
        linked = await session.scalar(
            select(func.count()).where(
                BillingCheckout.account_id.in_(ids),
                BillingCheckout.batch_id.is_not(None),
            )
        )
    return Seen(
        units=int(units or 0),
        batches=int(batches or 0),
        movements=int(movements or 0),
        events=int(events or 0),
        linked=int(linked or 0),
    )


async def _event(
    session_factory: async_sessionmaker[AsyncSession], world: World, name: str
) -> BillingProviderEvent | None:
    async with session_factory() as session:
        return (
            await session.execute(
                select(BillingProviderEvent).where(
                    BillingProviderEvent.provider == CREEM,
                    BillingProviderEvent.provider_event_id == world.id("evt", name),
                )
            )
        ).scalar_one_or_none()


async def _failed_for_a_person(
    session_factory: async_sessionmaker[AsyncSession],
    world: World,
    name: str,
    response: Response,
) -> BillingProviderEvent:
    """The event is answered 2xx and recorded FAILED, for a person to settle,
    without personal data."""
    assert response.status_code == 200, response.text
    row = await _event(session_factory, world, name)
    assert row is not None
    assert row.state == "failed"
    assert row.error is not None
    assert "for a person to settle" in row.error
    for account in (world.alice, world.bob):
        assert str(account) not in row.error  # 8 characters at most
    assert "@" not in row.error
    return row


# ── (1) The product paid for is the package's ──────────────────────────


@pytest.mark.usefixtures("routes")
class TestProduct:
    async def test_the_smallest_product_with_the_largest_package_credits_nothing(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """(1) Creem's public link of the smallest package, the metadata of
        the largest — even the payer's own open checkout of it."""
        ref = await _checkout(
            session_factory, world, account=world.alice, package="large"
        )
        response = await _send(
            _paid(
                world,
                "swap",
                account=world.alice,
                package="large",
                product="prod_small_test",
                checkout_ref=ref,
                amount_paid=999,
            )
        )
        row = await _failed_for_a_person(session_factory, world, "swap", response)
        assert row.package_id == "large"
        assert await _seen(session_factory, world) == Seen(0, 0, 0, 1, 0)

    async def test_a_live_product_in_test_mode_credits_nothing(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """(8) The catalog's product of the other mode."""
        ref = await _checkout(
            session_factory, world, account=world.alice, package="small"
        )
        response = await _send(
            _paid(
                world,
                "live-in-test",
                account=world.alice,
                package="small",
                product="prod_small_live",
                checkout_ref=ref,
            )
        )
        await _failed_for_a_person(session_factory, world, "live-in-test", response)
        assert await _seen(session_factory, world) == Seen(0, 0, 0, 1, 0)

    async def test_a_test_product_in_live_mode_credits_nothing(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """(8) And the other way round."""
        world.live = True
        ref = await _checkout(
            session_factory, world, account=world.alice, package="small"
        )
        response = await _send(
            _paid(
                world,
                "test-in-live",
                account=world.alice,
                package="small",
                product="prod_small_test",
                checkout_ref=ref,
            )
        )
        await _failed_for_a_person(session_factory, world, "test-in-live", response)
        assert await _seen(session_factory, world) == Seen(0, 0, 0, 1, 0)

    async def test_the_live_product_in_live_mode_is_credited(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        world.live = True
        ref = await _checkout(
            session_factory, world, account=world.alice, package="small"
        )
        response = await _send(
            _paid(
                world,
                "live",
                account=world.alice,
                package="small",
                product="prod_small_live",
                checkout_ref=ref,
            )
        )
        assert response.status_code == 200
        row = await _event(session_factory, world, "live")
        assert row is not None and row.state == "processed"
        seen = await _seen(session_factory, world)
        assert (seen.units, seen.linked) == (500, 1)


# ── (2) The right purchase ─────────────────────────────────────────────


@pytest.mark.usefixtures("routes")
class TestRightPurchase:
    async def test_credited_and_linked(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """(2) The checkout, the account, the package and the product agree."""
        ref = await _checkout(
            session_factory, world, account=world.alice, package="large"
        )
        response = await _send(
            _paid(
                world,
                "right",
                account=world.alice,
                package="large",
                product="prod_large_test",
                checkout_ref=ref,
            )
        )
        assert response.status_code == 200
        row = await _event(session_factory, world, "right")
        assert row is not None and (row.state, row.error) == ("processed", None)
        async with session_factory() as session:
            checkout = await session.get(BillingCheckout, ref)
            batch = await session.scalar(
                select(BillingBatch).where(BillingBatch.account_id == world.alice)
            )
        assert batch is not None and batch.units == 10000
        assert checkout is not None and checkout.batch_id == batch.id

    async def test_a_resend_under_a_new_event_id_is_the_same_purchase(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """A resend from Creem's dashboard: a new event id, the same order —
        credited once, the link kept."""
        ref = await _checkout(
            session_factory, world, account=world.alice, package="small"
        )
        first = _paid(
            world,
            "once",
            account=world.alice,
            package="small",
            product="prod_small_test",
            checkout_ref=ref,
        )
        assert (await _send(first)).status_code == 200
        again = first | {"id": world.id("evt", "once-again")}
        assert (await _send(again)).status_code == 200
        row = await _event(session_factory, world, "once-again")
        assert row is not None and row.state == "processed"
        seen = await _seen(session_factory, world)
        assert (seen.units, seen.batches, seen.linked) == (500, 1, 1)


# ── (3) The platform's own checkout ────────────────────────────────────


@pytest.mark.usefixtures("routes")
class TestCheckout:
    async def test_no_checkout_ref_credits_nothing(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        response = await _send(
            _paid(
                world,
                "no-ref",
                account=world.alice,
                package="small",
                product="prod_small_test",
                checkout_ref=None,
            )
        )
        await _failed_for_a_person(session_factory, world, "no-ref", response)
        assert await _seen(session_factory, world) == Seen(0, 0, 0, 1, 0)

    async def test_an_unknown_checkout_ref_credits_nothing(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        response = await _send(
            _paid(
                world,
                "unknown-ref",
                account=world.alice,
                package="small",
                product="prod_small_test",
                checkout_ref=uuid.uuid4(),
            )
        )
        await _failed_for_a_person(session_factory, world, "unknown-ref", response)
        assert await _seen(session_factory, world) == Seen(0, 0, 0, 1, 0)

    async def test_anothers_checkout_credits_nothing(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        bobs = await _checkout(
            session_factory, world, account=world.bob, package="small"
        )
        response = await _send(
            _paid(
                world,
                "bobs-ref",
                account=world.alice,
                package="small",
                product="prod_small_test",
                checkout_ref=bobs,
            )
        )
        await _failed_for_a_person(session_factory, world, "bobs-ref", response)
        assert await _seen(session_factory, world) == Seen(0, 0, 0, 1, 0)

    async def test_a_checkout_of_another_package_credits_nothing(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """The metadata and the product agree on the largest package; the
        checkout the platform opened was of the smallest."""
        ref = await _checkout(
            session_factory, world, account=world.alice, package="small"
        )
        response = await _send(
            _paid(
                world,
                "other-package",
                account=world.alice,
                package="large",
                product="prod_large_test",
                checkout_ref=ref,
            )
        )
        await _failed_for_a_person(session_factory, world, "other-package", response)
        assert await _seen(session_factory, world) == Seen(0, 0, 0, 1, 0)

    async def test_a_checkout_linked_to_another_purchase_credits_nothing(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """One checkout, one purchase: a second order naming it gets nothing."""
        ref = await _checkout(
            session_factory, world, account=world.alice, package="small"
        )
        first = _paid(
            world,
            "first",
            account=world.alice,
            package="small",
            product="prod_small_test",
            checkout_ref=ref,
        )
        assert (await _send(first)).status_code == 200
        before = await _seen(session_factory, world)
        assert (before.units, before.linked) == (500, 1)
        second = _paid(
            world,
            "second",
            account=world.alice,
            package="small",
            product="prod_small_test",
            checkout_ref=ref,
        )
        response = await _send(second)
        await _failed_for_a_person(session_factory, world, "second", response)
        after = await _seen(session_factory, world)
        assert (after.units, after.batches, after.movements, after.linked) == (
            before.units,
            before.batches,
            before.movements,
            1,
        )

    async def test_the_payers_text_in_the_package_stays_out_of_the_reason(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """The payer writes ``metadata[package_id]``: the row keeps it in its
        column, the reason never quotes it (code review, Б-2)."""
        ref = await _checkout(
            session_factory, world, account=world.alice, package="small"
        )
        response = await _send(
            _paid(
                world,
                "payers-text",
                account=world.alice,
                package="me@example.org\nforged line",
                product="prod_small_test",
                checkout_ref=ref,
            )
        )
        row = await _failed_for_a_person(
            session_factory, world, "payers-text", response
        )
        assert row.package_id == "me@example.org\nforged line"
        assert row.error is not None and "forged" not in row.error
        assert await _seen(session_factory, world) == Seen(0, 0, 0, 1, 0)

    async def test_a_package_not_in_the_catalog_credits_nothing(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """(в) The package must be in the catalog: FAILED, not 500."""
        ref = await _checkout(
            session_factory, world, account=world.alice, package="gone"
        )
        response = await _send(
            _paid(
                world,
                "gone",
                account=world.alice,
                package="gone",
                product="prod_small_test",
                checkout_ref=ref,
            )
        )
        await _failed_for_a_person(session_factory, world, "gone", response)
        assert await _seen(session_factory, world) == Seen(0, 0, 0, 1, 0)


# ── (4) A purchase the adapter cannot read ─────────────────────────────


UNREADABLE: dict[str, dict[str, Any]] = {
    "no-package": {"package": None},
    "no-amount": {"amount_paid": None},
    "two-units": {"units": 2},
}


@pytest.mark.usefixtures("routes")
class TestUnreadable:
    @pytest.mark.parametrize("case", sorted(UNREADABLE))
    async def test_recorded_failed_answered_2xx_nothing_credited(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: World,
        case: str,
    ) -> None:
        """(4) Signed, but not readable as a purchase."""
        ref = await _checkout(
            session_factory, world, account=world.alice, package="small"
        )
        kwargs: dict[str, Any] = {
            "account": world.alice,
            "package": "small",
            "product": "prod_small_test",
            "checkout_ref": ref,
        } | UNREADABLE[case]
        response = await _send(_paid(world, case, **kwargs))
        row = await _failed_for_a_person(session_factory, world, case, response)
        assert (row.event_type, row.provider_event_type) == (
            "purchase_completed",
            "checkout.completed",
        )
        assert await _seen(session_factory, world) == Seen(0, 0, 0, 1, 0)

    @pytest.mark.parametrize(
        ("status", "state"), [("pending", "ignored"), ("paid", "failed")]
    )
    async def test_another_shape_waits_for_a_person_only_when_its_order_is_paid(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: World,
        status: str,
        state: str,
    ) -> None:
        """(4) A ``checkout.completed`` of another shape (the order names no
        currency): FAILED for a person when its order is ``paid``; when it is
        not, it is no purchase — the event is ignored, answered 2xx."""
        ref = await _checkout(
            session_factory, world, account=world.alice, package="small"
        )
        payload = _paid(
            world,
            f"shape-{status}",
            account=world.alice,
            package="small",
            product="prod_small_test",
            checkout_ref=ref,
        )
        del payload["object"]["order"]["currency"]
        payload["object"]["order"]["status"] = status

        response = await _send(payload)

        if state == "failed":
            await _failed_for_a_person(
                session_factory, world, f"shape-{status}", response
            )
        else:
            assert response.status_code == 200, response.text
            row = await _event(session_factory, world, f"shape-{status}")
            assert row is not None
            assert (row.state, row.error) == (state, None)
        assert await _seen(session_factory, world) == Seen(0, 0, 0, 1, 0)

    async def test_a_wrong_signature_is_refused_and_not_recorded(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        body = json.dumps(
            _paid(
                world,
                "forged",
                account=world.alice,
                package="small",
                product="prod_small_test",
                checkout_ref=None,
            )
        ).encode()
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                WEBHOOK, content=body, headers={SIGNATURE_HEADER: "0" * 64}
            )
        assert response.status_code == 400
        assert await _event(session_factory, world, "forged") is None


# ── (5) Refunds ────────────────────────────────────────────────────────


@pytest.mark.usefixtures("routes")
class TestRefund:
    async def test_a_refund_of_a_purchase_never_credited_is_failed_2xx(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """(5) Creem refunded an order the journal never credited."""
        response = await _send(
            _refund(world, "refund-of-nothing", world.id("ord", "never"), 999)
        )
        await _failed_for_a_person(
            session_factory, world, "refund-of-nothing", response
        )
        assert await _seen(session_factory, world) == Seen(0, 0, 0, 1, 0)

    async def test_a_refund_of_the_swapped_purchase_is_failed_2xx(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """(5) The refund of the purchase of (1), which credited nothing."""
        ref = await _checkout(
            session_factory, world, account=world.alice, package="large"
        )
        swap = _paid(
            world,
            "swap",
            account=world.alice,
            package="large",
            product="prod_small_test",
            checkout_ref=ref,
            amount_paid=999,
        )
        assert (await _send(swap)).status_code == 200
        response = await _send(
            _refund(world, "swap-refund", swap["object"]["order"]["id"], 999)
        )
        await _failed_for_a_person(session_factory, world, "swap-refund", response)
        assert await _seen(session_factory, world) == Seen(0, 0, 0, 2, 0)

    async def test_a_refund_of_a_credited_purchase_takes_its_units(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """(5) As before: the units the money stands for leave the batch."""
        ref = await _checkout(
            session_factory, world, account=world.alice, package="small"
        )
        paid = _paid(
            world,
            "bought",
            account=world.alice,
            package="small",
            product="prod_small_test",
            checkout_ref=ref,
        )
        assert (await _send(paid)).status_code == 200
        before = await _seen(session_factory, world)
        response = await _send(
            _refund(world, "refunded", paid["object"]["order"]["id"], 999)
        )
        assert response.status_code == 200
        row = await _event(session_factory, world, "refunded")
        assert row is not None and row.state == "processed"
        after = await _seen(session_factory, world)
        assert after.movements > before.movements


# ── (10) A refund or a dispute before the purchase ─────────────────────


@pytest.mark.usefixtures("routes")
class TestFollowedFirst:
    async def test_a_refund_before_the_purchase_stops_its_credit(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """(10) Creem's refund comes first (the purchase failed with 500 and
        is sent again later): the refund is FAILED, then the purchase is
        FAILED too — no units, the checkout not linked; again, the same."""
        ref = await _checkout(
            session_factory, world, account=world.alice, package="small"
        )
        paid = _paid(
            world,
            "late",
            account=world.alice,
            package="small",
            product="prod_small_test",
            checkout_ref=ref,
        )
        order = paid["object"]["order"]["id"]
        refund = await _send(_refund(world, "early-refund", order, 999))
        await _failed_for_a_person(session_factory, world, "early-refund", refund)

        response = await _send(paid)
        row = await _failed_for_a_person(session_factory, world, "late", response)
        assert row.error == (
            "a refund or dispute of this transaction came before the purchase: "
            "nothing credited, for a person to settle"
        )
        assert await _seen(session_factory, world) == Seen(0, 0, 0, 2, 0)

        assert (await _send(paid)).status_code == 200
        again = await _event(session_factory, world, "late")
        assert again is not None
        assert (again.id, again.state, again.error) == (row.id, "failed", row.error)
        assert await _seen(session_factory, world) == Seen(0, 0, 0, 2, 0)

    async def test_a_dispute_before_the_purchase_stops_its_credit(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        ref = await _checkout(
            session_factory, world, account=world.alice, package="small"
        )
        paid = _paid(
            world,
            "after-dispute",
            account=world.alice,
            package="small",
            product="prod_small_test",
            checkout_ref=ref,
        )
        order = paid["object"]["order"]["id"]
        assert (
            await _send(_dispute(world, "early-dispute", order, 999))
        ).status_code == 200
        response = await _send(paid)
        row = await _failed_for_a_person(
            session_factory, world, "after-dispute", response
        )
        assert row.error is not None and "came before the purchase" in row.error
        assert await _seen(session_factory, world) == Seen(0, 0, 0, 2, 0)

    async def test_a_rejected_refund_before_the_purchase_does_not_stop_its_credit(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """(10) A refund the provider rejected returns no money: the purchase
        that comes after it is credited and its checkout is linked.

        Creem's adapter reads no rejection (its ``refund.created`` is always
        an approval), so the journal is given the row of one, as another
        provider's adapter would leave it.
        """
        ref = await _checkout(
            session_factory, world, account=world.alice, package="small"
        )
        paid = _paid(
            world,
            "after-rejection",
            account=world.alice,
            package="small",
            product="prod_small_test",
            checkout_ref=ref,
        )
        order = paid["object"]["order"]["id"]
        async with session_factory() as session:
            session.add(
                BillingProviderEvent(
                    provider=CREEM,
                    provider_event_id=world.id("evt", "early-rejection"),
                    event_type="refund_rejected",
                    provider_event_type="refund.rejected",
                    state="processed",
                    body_sha256=hashlib.sha256(b"early-rejection").hexdigest(),
                    processed_at=datetime.now(UTC),
                    provider_transaction_id=order,
                )
            )
            await session.commit()

        response = await _send(paid)

        assert response.status_code == 200, response.text
        row = await _event(session_factory, world, "after-rejection")
        assert row is not None
        assert (row.state, row.error) == ("processed", None)
        seen = await _seen(session_factory, world)
        assert (seen.units, seen.batches, seen.events, seen.linked) == (500, 1, 2, 1)

    async def test_a_refund_after_the_credit_and_the_purchase_again_change_nothing(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """The order credited, then refunded, then its purchase sent again
        under a new event id: a repeat — nothing new, the refund kept."""
        ref = await _checkout(
            session_factory, world, account=world.alice, package="small"
        )
        paid = _paid(
            world,
            "credited",
            account=world.alice,
            package="small",
            product="prod_small_test",
            checkout_ref=ref,
        )
        assert (await _send(paid)).status_code == 200
        order = paid["object"]["order"]["id"]
        assert (await _send(_refund(world, "after", order, 999))).status_code == 200
        before = await _seen(session_factory, world)
        again = paid | {"id": world.id("evt", "credited-again")}
        assert (await _send(again)).status_code == 200
        row = await _event(session_factory, world, "credited-again")
        assert row is not None and row.state == "processed"
        after = await _seen(session_factory, world)
        assert (after.units, after.batches, after.movements) == (
            before.units,
            before.batches,
            before.movements,
        )


# ── (11) A dispute ─────────────────────────────────────────────────────


@pytest.mark.usefixtures("routes")
class TestDispute:
    async def test_a_dispute_of_a_purchase_never_credited_is_failed_2xx(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """(11) No batch of the order: FAILED for a person, answered 200."""
        order = world.id("ord", "never-disputed")
        response = await _send(_dispute(world, "dispute-of-nothing", order, 999))
        row = await _failed_for_a_person(
            session_factory, world, "dispute-of-nothing", response
        )
        assert row.error == (
            f"a dispute of creem transaction {order}, a purchase that credited "
            "nothing: no units held, for a person to settle"
        )
        assert await _seen(session_factory, world) == Seen(0, 0, 0, 1, 0)

    async def test_a_dispute_of_a_credited_purchase_holds_its_units(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """(11) As before: the free units of the purchase are held."""
        ref = await _checkout(
            session_factory, world, account=world.alice, package="small"
        )
        paid = _paid(
            world,
            "disputed",
            account=world.alice,
            package="small",
            product="prod_small_test",
            checkout_ref=ref,
        )
        assert (await _send(paid)).status_code == 200
        order = paid["object"]["order"]["id"]
        response = await _send(_dispute(world, "dispute", order, 999))
        assert response.status_code == 200
        row = await _event(session_factory, world, "dispute")
        assert row is not None and (row.state, row.error) == ("processed", None)
        async with session_factory() as session:
            standing = await ledger.balance(session, world.alice)
        assert (standing.held, standing.available) == (500, 0)


# ── (6) Repeats ────────────────────────────────────────────────────────


@pytest.mark.usefixtures("routes")
class TestRepeat:
    async def test_the_swapped_purchase_again_changes_nothing(
        self, session_factory: async_sessionmaker[AsyncSession], world: World
    ) -> None:
        """(6) The event of (1), delivered again."""
        ref = await _checkout(
            session_factory, world, account=world.alice, package="large"
        )
        swap = _paid(
            world,
            "swap",
            account=world.alice,
            package="large",
            product="prod_small_test",
            checkout_ref=ref,
            amount_paid=999,
        )
        assert (await _send(swap)).status_code == 200
        first = await _event(session_factory, world, "swap")
        seen = await _seen(session_factory, world)
        assert (await _send(swap)).status_code == 200
        again = await _event(session_factory, world, "swap")
        assert first is not None and again is not None
        assert (again.id, again.state, again.error) == (
            first.id,
            "failed",
            first.error,
        )
        assert await _seen(session_factory, world) == seen == Seen(0, 0, 0, 1, 0)

    @pytest.mark.parametrize("case", sorted(UNREADABLE))
    async def test_an_unreadable_purchase_again_changes_nothing(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        world: World,
        case: str,
    ) -> None:
        """(6) The events of (4), delivered again."""
        ref = await _checkout(
            session_factory, world, account=world.alice, package="small"
        )
        kwargs: dict[str, Any] = {
            "account": world.alice,
            "package": "small",
            "product": "prod_small_test",
            "checkout_ref": ref,
        } | UNREADABLE[case]
        payload = _paid(world, case, **kwargs)
        assert (await _send(payload)).status_code == 200
        first = await _event(session_factory, world, case)
        assert (await _send(payload)).status_code == 200
        again = await _event(session_factory, world, case)
        assert first is not None and again is not None
        assert (again.id, again.state, again.error) == (
            first.id,
            "failed",
            first.error,
        )
        assert await _seen(session_factory, world) == Seen(0, 0, 0, 1, 0)
