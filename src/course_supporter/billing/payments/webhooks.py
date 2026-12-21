"""A payment provider's webhook: each event in a transaction of its own (BIL-PAY).

Purpose:
    The provider tells what happened; the journal follows once per event,
    however many times the provider repeats it. The route
    (``POST /api/v1/billing/webhooks/{provider}``) checks nothing but the
    signature (the adapter's :meth:`~.port.PaymentProvider.parse_webhook`)
    and hands the events here.

One event, one transaction:
    1. The event is locked by its key, ``(provider, provider_event_id)`` — a
       transaction-scoped advisory lock — so two deliveries of one event
       never run side by side: the second waits and finds the first's row.
    2. A row of ``billing_provider_events`` already there, and not failed: a
       repeat. Nothing changes, and the provider is answered 200.
    3. The journal's action:

       * :class:`~.port.PurchaseCompleted` — credited ONLY when every
         condition holds (Б-2, operator 2026-12-18), checked before anything
         is written:

         - the account the custom data names exists and is active;
         - (c) the package is in the catalog (on sale or not by now — it was
           paid for);
         - (b) the product paid for (:attr:`~.port.PurchaseCompleted.product_id`)
           is the catalog's product of that package in the provider's mode
           (:meth:`.catalog.Catalog.provider_item`, ``test_mode``): the
           package in the custom data alone proves nothing, since a payer can
           write custom data on a provider's public link;
         - (a) the event names a checkout of the platform (``checkout_ref``)
           opened at this provider for that account and package and linked to
           no other purchase (:func:`.checkout.checkout_refusal`, its row
           locked).
         - no refund or dispute of its transaction came before it (a row of
           ``refund_approved`` / ``chargeback`` with that
           ``provider_transaction_id``, in any state; Б-2, operator
           2026-12-19) — unless the order is credited already, a repeat that
           credits nothing new. A refund the provider rejected
           (``refund_rejected``) does not count: it returns no money, so the
           purchase after it is credited. The transaction is held by an
           advisory lock (``billing_provider_transaction:{provider}:{id}``)
           that a refund and a dispute take too, so whichever comes second
           sees the first.

         Then :func:`.ledger.credit_purchase`: the units of the package from
         the catalog, the amount and currency the provider says were paid,
         its transaction and line. The tax and the fee the event carries
         (Creem: the tax) go on the batch with it
         (:func:`.provider_figures.record_from_purchase`, Б-3), and the batch
         is linked to the checkout (:func:`.checkout.link_purchase`), so the
         screen asking the checkout's state finds it credited. A condition
         that does not hold: FAILED for a person (below). No test-mode guard
         here: what was paid is credited. But a test purchase — its checkout
         opened as one (``billing_checkouts.test_purchase``: the provider in
         its test mode or ``BILLING_PURCHASE_MARKED_ONLY`` on THEN,
         :func:`.checkout.is_test_purchase`), or the provider that signed the
         event is in its test mode now — is MARKED as such in the same
         transaction as its credit (:func:`..testmark.mark`, BIL-TESTMARK):
         its units are taken out by one administrator's command before
         charging is switched on. The setting as it is now is not read: one
         switched on while a payer was on the provider's page must not mark a
         real purchase, nor one switched off leave a test purchase unmarked.
         Nor is ``BILLING_SALES_OPEN``: sales closed still credit what was
         paid.
       * :class:`~.port.PurchaseUnreadable` — a signed purchase the adapter
         cannot read as one (no package, no amount, more than one unit):
         FAILED for a person.
       * :class:`~.port.RefundApproved` / :class:`~.port.RefundRejected` —
         :func:`.refunds.refund_approve` / :func:`.refunds.refund_reject` of
         the provider's adjustment. An approval of an adjustment the journal
         never held — a refund made in the provider's dashboard — that names
         its transaction: :func:`.refunds.refund_at_provider` takes the units
         the money stands for, no more than are free (the rest is the
         platform's loss), with a WARNING ``billing_refund_at_provider``; no
         purchase of that transaction credited (Б-2): FAILED for a person
         (the purchase, if it comes later, is then not credited either).
       * :class:`~.port.Chargeback` — :func:`.refunds.dispute_hold`: the free
         units of the purchase are held until the dispute ends
         (``scripts/billing_admin.py dispute-lost`` / ``dispute-won``), with a
         WARNING ``billing_chargeback``; PROCESSED (operator 2026-11-12). No
         purchase of that transaction credited (Б-2, operator 2026-12-19):
         FAILED for a person, answered 200.
       * :class:`~.port.Unknown` — IGNORED.

    4. The row is written with the outcome — the normalized fields, the
       SHA-256 of the body, never the body — and committed with the action.

FAILED — for a person to settle (Б-2):
    A purchase not credited (any condition above), an unreadable one, a
    refund or a dispute of a purchase that credited nothing: the row is
    written FAILED in the event's own transaction, nothing in the journal
    moves, and the provider is answered 200 — sending it again would not
    help. ``error`` says why in plain English, ending "for a person to
    settle", without personal data (an account by its first 8 characters at
    most); a WARNING ``billing_event_for_a_person``
    (``billing_purchase_without_account`` for the account) gives the event's
    id and why. When the event comes again it is decided afresh, as any
    failed row, and fails the same way: the same state, no new row, no
    movement. Not a valid signature: refused (400), no row, as before.

A failure:
    Anything raised in 1-4 rolls the transaction back, the journal's action
    with it; the event is then written as FAILED — what failed, without
    personal data — in a transaction of its own, and
    :class:`EventHandlingError` tells the route to answer 500, so the provider
    sends the event again. A failed row is handled afresh when the event comes
    again (point 2 is for the other states).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, assert_never

import structlog
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from course_supporter.billing import ledger, provider_figures, refunds, testmark
from course_supporter.billing.errors import BillingConflictError, BillingError
from course_supporter.billing.kinds import (
    AccountStatus,
    EventKind,
    EventState,
    MarkOrigin,
)
from course_supporter.billing.payments.catalog import Catalog
from course_supporter.billing.payments.checkout import checkout_refusal, link_purchase
from course_supporter.billing.payments.port import (
    Chargeback,
    ProviderEvent,
    PurchaseCompleted,
    PurchaseUnreadable,
    RefundApproved,
    RefundRejected,
    Unknown,
)
from course_supporter.storage.orm import (
    BillingAccount,
    BillingBatch,
    BillingCheckout,
    BillingProviderEvent,
)

log = structlog.get_logger()

_MAX_ERROR: Final = 1000
_MAX_PROVIDER_TYPE: Final = 64
FOR_A_PERSON: Final = "nothing credited, for a person to settle"
"""The end of a failed purchase's ``error``: the event is answered 2xx and
waits for a person (module docstring)."""


@dataclass(frozen=True, slots=True)
class Handled:
    """What became of one event."""

    event_id: str
    state: EventState
    repeated: bool
    """True when the event was handled before: nothing changed now."""


class EventHandlingError(Exception):
    """An event failed: its action was rolled back and its row says why.

    The events before it in the same body were handled and committed.
    """


async def handle_events(
    session: AsyncSession,
    *,
    provider: str,
    events: Sequence[ProviderEvent],
    body_sha256: str,
    catalog: Catalog,
    test_mode: bool,
    now: datetime | None = None,
) -> list[Handled]:
    """Handle each event in a transaction of its own (module docstring).

    ``test_mode``: the provider that checked the events' signature is in its
    test mode (:attr:`~.port.PaymentProvider.test_mode`) — a purchase's
    product is matched against the catalog of that mode, and a purchase
    credited is a test purchase whatever its checkout says (its batch is
    marked).

    Commits and rolls back ``session`` itself: give it a session with nothing
    to keep.

    Raises:
        EventHandlingError: an event failed; it is recorded as failed.
    """
    handled: list[Handled] = []
    for event in events:
        at = now or datetime.now(UTC)
        try:
            outcome = await _handle(
                session,
                provider=provider,
                event=event,
                body_sha256=body_sha256,
                catalog=catalog,
                test_mode=test_mode,
                now=at,
            )
            await session.commit()
        except Exception as exc:
            await session.rollback()
            error = _describe(exc)
            log.exception(
                "billing_event_failed",
                provider=provider,
                event_id=event.event_id,
                event_type=event.kind.value,
                error=error,
            )
            await _record_failure(
                session,
                provider=provider,
                event=event,
                body_sha256=body_sha256,
                error=error,
                now=at,
            )
            await session.commit()
            msg = f"{provider} event {event.event_id} failed: {error}"
            raise EventHandlingError(msg) from exc
        log.info(
            "billing_event_handled",
            provider=provider,
            event_id=event.event_id,
            event_type=event.kind.value,
            state=outcome.state.value,
            repeated=outcome.repeated,
        )
        handled.append(outcome)
    return handled


# ── One event ──────────────────────────────────────────────────────────


async def _handle(
    session: AsyncSession,
    *,
    provider: str,
    event: ProviderEvent,
    body_sha256: str,
    catalog: Catalog,
    test_mode: bool,
    now: datetime,
) -> Handled:
    await _lock(session, provider, event.event_id)
    row = await _row(session, provider, event.event_id)
    if row is not None and row.state != EventState.FAILED.value:
        return Handled(event.event_id, EventState(row.state), repeated=True)
    state, error = await _act(
        session,
        provider=provider,
        event=event,
        catalog=catalog,
        test_mode=test_mode,
        now=now,
    )
    await _write(
        session,
        row=row,
        provider=provider,
        event=event,
        body_sha256=body_sha256,
        state=state,
        error=error,
        now=now,
    )
    return Handled(event.event_id, state, repeated=False)


async def _act(
    session: AsyncSession,
    *,
    provider: str,
    event: ProviderEvent,
    catalog: Catalog,
    test_mode: bool,
    now: datetime,
) -> tuple[EventState, str | None]:
    """The journal's action; the event's state and, when it failed, why."""
    match event:
        case PurchaseCompleted():
            return await _credit(
                session,
                provider,
                event,
                catalog,
                test_mode=test_mode,
                now=now,
            )
        case PurchaseUnreadable():
            return _for_a_person(provider, event, event.reason)
        case RefundApproved():
            return await _approve(session, provider, event, now)
        case RefundRejected():
            await refunds.refund_reject(
                session,
                provider=provider,
                provider_adjustment_id=event.adjustment_id,
                now=now,
            )
            return EventState.PROCESSED, None
        case Chargeback():
            if await _uncredited(session, provider, event.transaction_id):
                return _after_nothing(
                    provider,
                    event,
                    f"a dispute of {provider} transaction {event.transaction_id}, "
                    "a purchase that credited nothing: no units held",
                )
            held = await refunds.dispute_hold(
                session,
                provider=provider,
                dispute_id=event.dispute_id,
                transaction_id=event.transaction_id,
                now=now,
            )
            log.warning(
                "billing_chargeback",
                provider=provider,
                event_id=event.event_id,
                dispute_id=event.dispute_id,
                account_id=str(held.account_id),
                batch_id=str(held.batch_id),
                transaction_id=event.transaction_id,
                amount_minor=event.amount_minor,
                currency=event.currency,
                held_units=held.units,
                repeated=held.repeated,
            )
            return EventState.PROCESSED, None
        case Unknown():
            return EventState.IGNORED, None
    assert_never(event)


async def _approve(
    session: AsyncSession, provider: str, event: RefundApproved, now: datetime
) -> tuple[EventState, str | None]:
    """A held refund approved; else a refund made at the provider, followed;
    a refund of a purchase that credited nothing fails for a person (Б-2)."""
    held = await refunds.find_refund(
        session, provider=provider, provider_adjustment_id=event.adjustment_id
    )
    if (
        held is not None
        or event.transaction_id is None
        or event.amount_minor is None
        or event.currency is None
    ):
        await refunds.refund_approve(
            session,
            provider=provider,
            provider_adjustment_id=event.adjustment_id,
            now=now,
        )
        return EventState.PROCESSED, None
    if await _uncredited(session, provider, event.transaction_id):
        return _after_nothing(
            provider,
            event,
            f"a refund of {provider} transaction {event.transaction_id}, "
            "a purchase that credited nothing: no units taken",
        )
    taken = await refunds.refund_at_provider(
        session,
        provider=provider,
        provider_adjustment_id=event.adjustment_id,
        transaction_id=event.transaction_id,
        amount_minor=event.amount_minor,
        currency=event.currency,
        now=now,
    )
    log.warning(
        "billing_refund_at_provider",
        provider=provider,
        event_id=event.event_id,
        adjustment_id=event.adjustment_id,
        account_id=str(taken.account_id),
        batch_id=str(taken.batch_id),
        transaction_id=event.transaction_id,
        amount_minor=event.amount_minor,
        currency=event.currency,
        units_wanted=taken.wanted,
        units_taken=taken.units,
        units_lost=taken.lost,
        repeated=taken.repeated,
    )
    return EventState.PROCESSED, None


_AFTER_A_PURCHASE: Final = (
    EventKind.REFUND_APPROVED.value,
    EventKind.CHARGEBACK.value,
)
"""Events that follow a purchase and mean the money is already returned or
disputed: one recorded before the purchase stops its credit. A rejected refund
returns nothing, so it is not here."""


async def _lock_transaction(
    session: AsyncSession, provider: str, transaction_id: str
) -> None:
    """Hold the provider's transaction until the transaction ends: its
    purchase and a refund or dispute of it are decided one after the other,
    whatever order they come in (module docstring)."""
    key = func.hashtextextended(
        f"billing_provider_transaction:{provider}:{transaction_id}", 0
    )
    await session.execute(select(func.pg_advisory_xact_lock(key)))


async def _uncredited(
    session: AsyncSession, provider: str, transaction_id: str
) -> bool:
    """Whether no purchase batch of the provider's transaction exists (under
    the transaction's lock)."""
    await _lock_transaction(session, provider, transaction_id)
    credited = await session.scalar(
        select(BillingBatch.id)
        .where(
            BillingBatch.provider == provider,
            BillingBatch.provider_transaction_id == transaction_id,
        )
        .limit(1)
    )
    return credited is None


def _after_nothing(
    provider: str, event: RefundApproved | Chargeback, why: str
) -> tuple[EventState, str]:
    """A refund or a dispute of a purchase that credited nothing: FAILED,
    answered 2xx, waiting for a person (module docstring, Б-2)."""
    log.warning(
        "billing_event_for_a_person",
        provider=provider,
        event_id=event.event_id,
        event_type=event.kind.value,
        reason=why,
    )
    return EventState.FAILED, f"{why}, for a person to settle"


async def _followed_first(
    session: AsyncSession, provider: str, event: PurchaseCompleted
) -> str | None:
    """Why the purchase is not credited because a refund or dispute of its
    transaction came first (in any state); None when none did, or when the
    order is credited already (a repeat credits nothing new)."""
    await _lock_transaction(session, provider, event.transaction_id)
    credited = await session.scalar(
        select(BillingBatch.id).where(
            BillingBatch.provider == provider,
            BillingBatch.provider_line_id == event.line_id,
        )
    )
    if credited is not None:
        return None
    earlier = await session.scalar(
        select(BillingProviderEvent.id)
        .where(
            BillingProviderEvent.provider == provider,
            BillingProviderEvent.provider_transaction_id == event.transaction_id,
            BillingProviderEvent.event_type.in_(_AFTER_A_PURCHASE),
        )
        .limit(1)
    )
    if earlier is None:
        return None
    return "a refund or dispute of this transaction came before the purchase"


def _short(account_id: uuid.UUID) -> str:
    """An account in a reason: its first 8 characters, never the whole id."""
    return str(account_id)[:8]


def _for_a_person(
    provider: str, event: PurchaseCompleted | PurchaseUnreadable, why: str
) -> tuple[EventState, str]:
    """A purchase not credited: FAILED, answered 2xx, waiting for a person
    (module docstring); a WARNING with the event's id and why."""
    log.warning(
        "billing_event_for_a_person",
        provider=provider,
        event_id=event.event_id,
        event_type=event.kind.value,
        reason=why,
    )
    return EventState.FAILED, f"{why}: {FOR_A_PERSON}"


def _product_refusal(
    provider: str, event: PurchaseCompleted, catalog: Catalog, *, test_mode: bool
) -> str | None:
    """Why the purchase is not of its package by the catalog (conditions (b)
    and (c)); None when it is."""
    package = catalog.package(event.package_id)
    if package is None:
        # Not the package's id: the payer can write it (custom data); the
        # row keeps it in its own column.
        return "the package the purchase names is not in the catalog"
    mode = "test" if test_mode else "live"
    expected = catalog.provider_item(provider, package.id, test_mode=test_mode)
    if expected is None:
        return f"the catalog has no {provider} product of package {package.id} ({mode})"
    if event.product_id is None:
        return "the purchase names no product"
    if event.product_id != expected:
        return (
            f"product {event.product_id} paid for is not the {mode} product "
            f"of package {package.id} ({expected})"
        )
    return None


async def _credit(
    session: AsyncSession,
    provider: str,
    event: PurchaseCompleted,
    catalog: Catalog,
    *,
    test_mode: bool,
    now: datetime,
) -> tuple[EventState, str | None]:
    """Credit the purchase when ALL its conditions hold (module docstring):
    an active account; (c) the package in the catalog; (b) the product paid
    for its package's in the provider's mode; (a) the platform's checkout.
    Else nothing is credited and the event fails for a person. The batch is
    marked a test purchase when its checkout opened as one or the provider
    is in its test mode (module docstring)."""
    account = (
        await session.get(BillingAccount, event.account_id)
        if event.account_id is not None
        else None
    )
    if account is None or account.status != AccountStatus.ACTIVE.value:
        if event.account_id is None:
            why = "the purchase names no account"
        elif account is None:
            why = f"account {_short(event.account_id)}… not found"
        else:
            why = f"account {_short(event.account_id)}… is closed"
        log.warning(
            "billing_purchase_without_account",
            provider=provider,
            event_id=event.event_id,
            reason=why,
            transaction_id=event.transaction_id,
        )
        return EventState.FAILED, f"{why}: {FOR_A_PERSON}"
    refusal = _product_refusal(provider, event, catalog, test_mode=test_mode)
    if refusal is None:
        refusal = await _followed_first(session, provider, event)
    if refusal is None:
        refusal = await checkout_refusal(session, provider=provider, event=event)
    if refusal is not None:
        return _for_a_person(provider, event, refusal)
    package = catalog.package(event.package_id)
    assert package is not None  # _product_refusal found it
    checkout = await session.get(BillingCheckout, event.checkout_ref)
    assert checkout is not None  # checkout_refusal found it, under its lock
    test_purchase = test_mode or checkout.test_purchase
    credit = await ledger.credit_purchase(
        session,
        account_id=account.id,
        units=package.units,
        amount_paid_minor=event.amount_paid_minor,
        currency=event.currency,
        provider=provider,
        provider_transaction_id=event.transaction_id,
        provider_line_id=event.line_id,
        now=now,
    )
    await provider_figures.record_from_purchase(
        session,
        batch=credit.batch,
        tax_minor=event.tax_minor,
        fee_minor=event.fee_minor,
        now=now,
    )
    if test_purchase and credit.created:
        await testmark.mark(
            session, batch_id=credit.batch.id, origin=MarkOrigin.CREDIT, now=now
        )
        log.info(
            "billing_test_purchase_marked",
            provider=provider,
            event_id=event.event_id,
            account_id=str(account.id),
            batch_id=str(credit.batch.id),
            units=credit.batch.units,
            checkout_ref=str(checkout.id),
            by_checkout=checkout.test_purchase,
        )
    if not await link_purchase(
        session, provider=provider, event=event, batch=credit.batch
    ):
        # checkout_refusal let it through under the checkout's lock: a broken
        # invariant, so the credit is rolled back (500, sent again).
        raise BillingConflictError(
            f"checkout {event.checkout_ref} could not be linked to batch "
            f"{credit.batch.id}"
        )
    return EventState.PROCESSED, None


# ── The row ────────────────────────────────────────────────────────────


async def _lock(session: AsyncSession, provider: str, event_id: str) -> None:
    """Hold the event's key until the transaction ends (module docstring, 1)."""
    key = func.hashtextextended(f"billing_provider_event:{provider}:{event_id}", 0)
    await session.execute(select(func.pg_advisory_xact_lock(key)))


async def _row(
    session: AsyncSession, provider: str, event_id: str
) -> BillingProviderEvent | None:
    return (
        await session.execute(
            select(BillingProviderEvent)
            .where(
                BillingProviderEvent.provider == provider,
                BillingProviderEvent.provider_event_id == event_id,
            )
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


def _fields(event: ProviderEvent) -> dict[str, Any]:
    """The event's normalized fields, as the row keeps them."""
    account_id: uuid.UUID | None = None
    fields: dict[str, Any] = {
        "event_type": event.kind.value,
        "provider_event_type": event.provider_type[:_MAX_PROVIDER_TYPE],
        "occurred_at": event.occurred_at,
        "package_id": None,
        "amount_minor": None,
        "currency": None,
        "provider_transaction_id": None,
        "provider_line_id": None,
        "provider_adjustment_id": None,
    }
    match event:
        case PurchaseCompleted():
            account_id = event.account_id
            fields |= {
                "package_id": event.package_id,
                "amount_minor": event.amount_paid_minor,
                "currency": event.currency,
                "provider_transaction_id": event.transaction_id,
                "provider_line_id": event.line_id,
            }
        case PurchaseUnreadable():
            account_id = event.account_id
            fields |= {
                "package_id": event.package_id,
                "amount_minor": event.amount_minor,
                "currency": event.currency,
                "provider_transaction_id": event.transaction_id,
            }
        case RefundApproved() | RefundRejected():
            fields |= {
                "amount_minor": event.amount_minor,
                "currency": event.currency,
                "provider_transaction_id": event.transaction_id,
                "provider_adjustment_id": event.adjustment_id,
            }
        case Chargeback():
            account_id = event.account_id
            fields |= {
                "amount_minor": event.amount_minor,
                "currency": event.currency,
                "provider_transaction_id": event.transaction_id,
                "provider_adjustment_id": event.dispute_id,
            }
        case Unknown():
            pass
    return fields | {"account_id": account_id}


async def _write(
    session: AsyncSession,
    *,
    row: BillingProviderEvent | None,
    provider: str,
    event: ProviderEvent,
    body_sha256: str,
    state: EventState,
    error: str | None,
    now: datetime,
) -> None:
    values = _fields(event) | {
        "state": state.value,
        "error": error,
        "body_sha256": body_sha256,
        "processed_at": now,
    }
    if row is None:
        session.add(
            BillingProviderEvent(
                provider=provider,
                provider_event_id=event.event_id,
                received_at=now,
                **values,
            )
        )
    else:
        await session.execute(
            update(BillingProviderEvent)
            .where(BillingProviderEvent.id == row.id)
            .values(**values)
        )
    await session.flush()


async def _record_failure(
    session: AsyncSession,
    *,
    provider: str,
    event: ProviderEvent,
    body_sha256: str,
    error: str,
    now: datetime,
) -> None:
    """Write the event as failed, unless another delivery handled it meanwhile."""
    await _lock(session, provider, event.event_id)
    row = await _row(session, provider, event.event_id)
    if row is not None and row.state != EventState.FAILED.value:
        return
    await _write(
        session,
        row=row,
        provider=provider,
        event=event,
        body_sha256=body_sha256,
        state=EventState.FAILED,
        error=error,
        now=now,
    )


def _describe(exc: BaseException) -> str:
    """What failed, for the row: billing's own refusals keep their words (ids
    and figures, never a name or an address); anything else is named by its
    class only, since its message may quote values."""
    if isinstance(exc, BillingError):
        return f"{type(exc).__name__}: {exc}"[:_MAX_ERROR]
    return type(exc).__name__
