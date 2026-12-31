"""The platform administrator's billing operations (BIL-A).

Purpose:
    One service layer for every administrative read and change of billing
    data: read an account, the settings of an author account, the payment
    rules; find the owner's account to credit units to (BIL-B — the credit
    itself is :func:`.ledger.credit_admin`). Today the only entry point is
    ``scripts/billing_admin.py``, run inside the application container
    (operator decision 2026-11-05: no administrator routes until there is a
    decision on how an administrator signs in). The routes, when they come,
    call these same functions.

Audit:
    Every change writes one audit entry (:mod:`.audit`) in the caller's
    transaction, with the ``actor`` the caller names. A call that changes
    nothing writes nothing.

Rules:
    A payment rule moves an action's payment from its default payer to the
    AUTHOR account of the same tenant (e.g. "reviews on course X are paid by
    the author"). A student never pays for another student: a rule whose payer
    is not that author account is refused. One active rule per (target, kind
    of action); to change a rule, end it and set a new one.

Author settings:
    Benefit (none | monthly_limit | unlimited) and credit. A change of the KIND
    of benefit stamps ``benefit_started_at``; a new limit within monthly_limit
    keeps it. Computing what a limit leaves is BIL-B / BIL-E. The school's
    share rate for the partner's report (``partner_share_bps``, Б-3): 0 to
    10000 hundredths of a per cent, or none; nothing that charges reads it.

Accounts (BIL-E3):
    A read (:func:`get_author_settings`, :func:`find_accounts`,
    :func:`owner_account` without ``create``) creates no account. A change
    creates the owner's account on first need, audited as ``account.create``
    by the administrator's ``actor`` before the change's own entry.

Test purchases (BIL-PAY, operator 2026-11-15):
    While a payment provider is in its test mode, or
    ``BILLING_PURCHASE_MARKED_ONLY`` is on, only an account marked for test
    purchases may buy (``billing.payments.checkout``).
    :func:`set_test_purchase` marks or unmarks the owner's account — created
    on first need, as a credit does — audited as ``account.test_purchase``.

Disputes (BIL-PAY):
    A provider that does not report how a dispute ended (Creem) leaves it to
    the administrator: :func:`end_dispute` — lost, the held units leave the
    batch; won, they are free again (:func:`.refunds.dispute_lost` /
    :func:`.refunds.dispute_won`), audited as ``dispute.lost`` /
    ``dispute.won``.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Final, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from course_supporter.billing import audit, refunds
from course_supporter.billing.accounts import (
    find_active_account,
    get_or_create_author_account,
    get_or_create_student_account,
)
from course_supporter.billing.errors import (
    BillingConflictError,
    BillingInvalidError,
    BillingNotFoundError,
)
from course_supporter.billing.journal import lock_account
from course_supporter.billing.kinds import (
    AccountKind,
    AccountStatus,
    ActionKind,
    AuditAction,
    Benefit,
    RefundKind,
    RefundState,
    RuleScope,
)
from course_supporter.billing.payer import paid_as
from course_supporter.billing.rules import end_rule
from course_supporter.storage.orm import (
    BillingAccount,
    BillingAuthorSettings,
    BillingConsent,
    BillingPaymentRule,
    BillingRefund,
    CourseNode,
    Student,
    Tenant,
)

# ── Views ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class AuthorSettingsView:
    """The settings of an author account; the defaults when none were set."""

    account_id: uuid.UUID | None
    """None while the tenant has no author account yet (the defaults apply)."""
    benefit: Benefit
    monthly_limit_units: int | None
    benefit_started_at: datetime | None
    credit_allowed: bool
    updated_at: datetime | None
    """None while the defaults were never changed."""
    partner_share_bps: int | None = None
    """The school's share in the partner's report, hundredths of a per cent;
    None — no rate (Б-3)."""


@dataclass(frozen=True)
class AccountView:
    """One account with what hangs on it."""

    account: BillingAccount
    settings: AuthorSettingsView | None
    """Author accounts only."""
    rules_paid: list[BillingPaymentRule]
    """Active rules this account pays under."""
    consents: list[BillingConsent]


def _settings_view(
    account_id: uuid.UUID | None, row: BillingAuthorSettings | None
) -> AuthorSettingsView:
    if row is None:
        return AuthorSettingsView(
            account_id=account_id,
            benefit=Benefit.NONE,
            monthly_limit_units=None,
            benefit_started_at=None,
            credit_allowed=False,
            updated_at=None,
        )
    return AuthorSettingsView(
        account_id=account_id,
        benefit=Benefit(row.benefit),
        monthly_limit_units=row.monthly_limit_units,
        benefit_started_at=row.benefit_started_at,
        credit_allowed=row.credit_allowed,
        updated_at=row.updated_at,
        partner_share_bps=row.partner_share_bps,
    )


# ── Lookups ────────────────────────────────────────────────────────────


async def _live_tenant(session: AsyncSession, tenant_id: uuid.UUID) -> Tenant:
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None or tenant.deleted_at is not None:
        raise BillingNotFoundError(f"tenant {tenant_id} not found")
    return tenant


async def _active_rules_paid_by(
    session: AsyncSession, account_id: uuid.UUID
) -> list[BillingPaymentRule]:
    rows = await session.execute(
        select(BillingPaymentRule)
        .where(
            BillingPaymentRule.payer_account_id == account_id,
            BillingPaymentRule.active.is_(True),
        )
        .order_by(BillingPaymentRule.created_at)
    )
    return list(rows.scalars())


# ── Accounts (read) ────────────────────────────────────────────────────


async def read_account(session: AsyncSession, account_id: uuid.UUID) -> AccountView:
    """The account, its author settings, the rules it pays under, its consents."""
    account = await session.get(BillingAccount, account_id)
    if account is None:
        raise BillingNotFoundError(f"account {account_id} not found")
    settings = None
    if account.kind == AccountKind.AUTHOR.value:
        row = await session.get(BillingAuthorSettings, account.id)
        settings = _settings_view(account.id, row)
    consents = await session.execute(
        select(BillingConsent)
        .where(BillingConsent.account_id == account.id)
        .order_by(BillingConsent.consented_at)
    )
    return AccountView(
        account=account,
        settings=settings,
        rules_paid=await _active_rules_paid_by(session, account.id),
        consents=list(consents.scalars()),
    )


async def find_accounts(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    student_id: uuid.UUID | None = None,
) -> list[BillingAccount]:
    """The owner's accounts, active or closed, oldest first.

    With ``student_id`` — the student's accounts in the tenant; without it —
    the author's account(s) of the tenant. Anonymized accounts have no owner
    and are found by id only.
    """
    stmt = select(BillingAccount).where(BillingAccount.tenant_id == tenant_id)
    if student_id is None:
        stmt = stmt.where(BillingAccount.kind == AccountKind.AUTHOR.value)
    else:
        stmt = stmt.where(
            BillingAccount.kind == AccountKind.STUDENT.value,
            BillingAccount.student_id == student_id,
        )
    rows = await session.execute(stmt.order_by(BillingAccount.created_at))
    return list(rows.scalars())


async def owner_account(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    student_id: uuid.UUID | None = None,
    create: bool,
    actor: str | None = None,
) -> BillingAccount | None:
    """The live owner's active account: the author's, or the student's in the
    tenant. With ``create`` (a change) it is created on first need, audited
    by ``actor`` (``account.create``); without (a read), None when there is
    none yet.

    Raises:
        BillingNotFoundError: no such live tenant, or no such live student in it.
        BillingInvalidError: ``create`` without an actor.
    """
    creator = audit.require_actor(actor or "") if create else None
    await _live_tenant(session, tenant_id)
    if student_id is not None:
        student = await session.get(Student, student_id)
        if (
            student is None
            or student.deleted_at is not None
            or student.tenant_id != tenant_id
        ):
            raise BillingNotFoundError(
                f"student {student_id} not found in tenant {tenant_id}"
            )
        if creator is not None:
            return await get_or_create_student_account(
                session, tenant_id=tenant_id, student_id=student_id, actor=creator
            )
        return await find_active_account(
            session,
            kind=AccountKind.STUDENT,
            tenant_id=tenant_id,
            student_id=student_id,
        )
    if creator is not None:
        return await get_or_create_author_account(
            session, tenant_id=tenant_id, actor=creator
        )
    return await find_active_account(
        session, kind=AccountKind.AUTHOR, tenant_id=tenant_id
    )


# ── Test purchases ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class MarkForTestPurchase:
    """The owner's account and its mark after :func:`set_test_purchase`."""

    account: BillingAccount
    changed: bool
    """False when the account was already so: nothing was written."""


async def set_test_purchase(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    student_id: uuid.UUID | None = None,
    allowed: bool,
    actor: str,
) -> MarkForTestPurchase:
    """Mark (``allowed``) or unmark the owner's account for test purchases:
    the author's (the tenant's), or the student's in the tenant. Created on
    first need; audited (``account.test_purchase``); a no-op writes nothing.

    Raises:
        BillingInvalidError: no actor.
        BillingNotFoundError: no such live tenant, or no such live student in it.
    """
    actor = audit.require_actor(actor)
    found = await owner_account(
        session, tenant_id=tenant_id, student_id=student_id, create=True, actor=actor
    )
    assert found is not None  # created on first need
    account = await lock_account(session, found.id, active=True)
    if account.test_purchase_allowed is allowed:
        return MarkForTestPurchase(account, changed=False)
    before = audit.account_snapshot(account)
    account.test_purchase_allowed = allowed
    await session.flush()
    await audit.record(
        session,
        actor=actor,
        action=AuditAction.ACCOUNT_TEST_PURCHASE,
        entity="account",
        entity_id=account.id,
        before=before,
        after=audit.account_snapshot(account),
    )
    return MarkForTestPurchase(account, changed=True)


# ── Author settings ────────────────────────────────────────────────────


async def get_author_settings(
    session: AsyncSession, tenant_id: uuid.UUID
) -> AuthorSettingsView:
    """The settings of the tenant's author account; a read, it creates none:
    without an account, the defaults with ``account_id`` None (BIL-E3)."""
    await _live_tenant(session, tenant_id)
    account = await find_active_account(
        session, kind=AccountKind.AUTHOR, tenant_id=tenant_id
    )
    if account is None:
        return _settings_view(None, None)
    row = await session.get(BillingAuthorSettings, account.id)
    return _settings_view(account.id, row)


def _next_limit(
    benefit: Benefit, current: BillingAuthorSettings, requested: int | None
) -> int | None:
    if benefit is not Benefit.MONTHLY_LIMIT:
        if requested is not None:
            raise BillingInvalidError(
                "monthly_limit_units goes with the monthly_limit benefit only"
            )
        return None
    limit = requested if requested is not None else current.monthly_limit_units
    if limit is None or limit <= 0:
        raise BillingInvalidError(
            "the monthly_limit benefit needs monthly_limit_units > 0"
        )
    return limit


class _Keep(Enum):
    KEEP = "keep"


KEEP: Final = _Keep.KEEP
"""Leave the share rate as it is (None is a value: no rate)."""

MAX_SHARE_BPS: Final = 10_000
"""100 %, in hundredths of a per cent."""


async def update_author_settings(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    actor: str,
    benefit: Benefit | None = None,
    monthly_limit_units: int | None = None,
    credit_allowed: bool | None = None,
    partner_share_bps: int | None | Literal[_Keep.KEEP] = KEEP,
    now: datetime | None = None,
) -> AuthorSettingsView:
    """Change what is given; leave the rest. Audited; a no-op writes nothing
    but the account it may have created (``account.create``).

    ``partner_share_bps`` — the school's share rate (module docstring); None
    removes it, :data:`KEEP` leaves it.

    Raises:
        BillingNotFoundError: no such live tenant.
        BillingInvalidError: a limit without the monthly_limit benefit,
            monthly_limit without a positive limit, or a share rate outside
            0-10000.
    """
    actor = audit.require_actor(actor)
    if isinstance(partner_share_bps, int) and not (
        0 <= partner_share_bps <= MAX_SHARE_BPS
    ):
        raise BillingInvalidError(
            "the partner's share is 0 to 100 % (0 to 10000 hundredths)"
        )
    await _live_tenant(session, tenant_id)
    account = await get_or_create_author_account(
        session, tenant_id=tenant_id, actor=actor
    )
    row = await session.get(BillingAuthorSettings, account.id)
    before = audit.settings_snapshot(row) if row is not None else None
    draft = row if row is not None else _default_settings(account.id)
    baseline = audit.settings_snapshot(draft)

    current = Benefit(draft.benefit)
    next_benefit = benefit if benefit is not None else current
    draft.monthly_limit_units = _next_limit(next_benefit, draft, monthly_limit_units)
    if next_benefit is not current:
        draft.benefit_started_at = (
            None if next_benefit is Benefit.NONE else (now or datetime.now(UTC))
        )
    draft.benefit = next_benefit.value
    if credit_allowed is not None:
        draft.credit_allowed = credit_allowed
    if partner_share_bps is not KEEP:
        draft.partner_share_bps = partner_share_bps

    after = audit.settings_snapshot(draft)
    if after == baseline:
        return _settings_view(account.id, row)
    if row is None:
        session.add(draft)
    await session.flush()
    await session.refresh(draft)
    await audit.record(
        session,
        actor=actor,
        action=AuditAction.AUTHOR_SETTINGS_UPDATE,
        entity="author_settings",
        entity_id=account.id,
        before=before,
        after=after,
    )
    return _settings_view(account.id, draft)


def _default_settings(account_id: uuid.UUID) -> BillingAuthorSettings:
    """A new, unsaved row with the defaults (no benefit, no credit)."""
    return BillingAuthorSettings(
        account_id=account_id,
        benefit=Benefit.NONE.value,
        monthly_limit_units=None,
        benefit_started_at=None,
        credit_allowed=False,
        partner_share_bps=None,
    )


# ── Payment rules ──────────────────────────────────────────────────────


async def list_payment_rules(
    session: AsyncSession, tenant_id: uuid.UUID, *, include_ended: bool = False
) -> list[BillingPaymentRule]:
    """The tenant's rules, oldest first; active ones only unless asked."""
    stmt = select(BillingPaymentRule).where(BillingPaymentRule.tenant_id == tenant_id)
    if not include_ended:
        stmt = stmt.where(BillingPaymentRule.active.is_(True))
    rows = await session.execute(stmt.order_by(BillingPaymentRule.created_at))
    return list(rows.scalars())


async def _check_target(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    scope: RuleScope,
    course_node_id: uuid.UUID | None,
    student_id: uuid.UUID | None,
) -> None:
    if scope is RuleScope.COURSE:
        if course_node_id is None or student_id is not None:
            raise BillingInvalidError("a course rule names a course and no student")
        node = await session.get(CourseNode, course_node_id)
        if (
            node is None
            or node.deleted_at is not None
            or node.tenant_id != tenant_id
            or node.parent_id is not None
        ):
            raise BillingNotFoundError(
                f"course {course_node_id} not found in tenant {tenant_id} "
                "(a course is a root node)"
            )
        return
    if student_id is None or course_node_id is not None:
        raise BillingInvalidError("a student rule names a student and no course")
    student = await session.get(Student, student_id)
    if (
        student is None
        or student.deleted_at is not None
        or (student.tenant_id != tenant_id)
    ):
        raise BillingNotFoundError(
            f"student {student_id} not found in tenant {tenant_id}"
        )


async def _rule_payer(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    payer_account_id: uuid.UUID | None,
    *,
    actor: str,
) -> BillingAccount:
    if payer_account_id is None:
        return await get_or_create_author_account(
            session, tenant_id=tenant_id, actor=actor
        )
    payer = await session.get(BillingAccount, payer_account_id)
    if (
        payer is None
        or payer.kind != AccountKind.AUTHOR.value
        or payer.status != AccountStatus.ACTIVE.value
        or payer.tenant_id != tenant_id
    ):
        raise BillingInvalidError(
            "a rule's payer must be the active author account of the same "
            "tenant (a student never pays for another student)"
        )
    return payer


async def create_payment_rule(
    session: AsyncSession,
    *,
    actor: str,
    tenant_id: uuid.UUID,
    scope: RuleScope,
    action_kind: ActionKind,
    course_node_id: uuid.UUID | None = None,
    student_id: uuid.UUID | None = None,
    payer_account_id: uuid.UUID | None = None,
) -> BillingPaymentRule:
    """Set a rule; the payer defaults to the tenant's author account. Audited.

    Raises:
        BillingNotFoundError: no such live tenant, course (root) or student
            in the tenant.
        BillingInvalidError: the target does not match the scope, or the payer
            is not the author account of the tenant; or the kind follows another
            kind's rule (an answer to a reply: the review's).
        BillingConflictError: an active rule for this target and kind exists.
    """
    if paid_as(action_kind) is not action_kind:
        raise BillingInvalidError(
            f"{action_kind.value} is paid by the {paid_as(action_kind).value} rule"
        )
    actor = audit.require_actor(actor)
    await _live_tenant(session, tenant_id)
    await _check_target(
        session,
        tenant_id=tenant_id,
        scope=scope,
        course_node_id=course_node_id,
        student_id=student_id,
    )
    payer = await _rule_payer(session, tenant_id, payer_account_id, actor=actor)
    target = (
        BillingPaymentRule.course_node_id == course_node_id
        if scope is RuleScope.COURSE
        else BillingPaymentRule.student_id == student_id
    )
    existing = await session.execute(
        select(BillingPaymentRule.id).where(
            BillingPaymentRule.active.is_(True),
            BillingPaymentRule.scope == scope.value,
            BillingPaymentRule.action_kind == action_kind.value,
            target,
        )
    )
    found = existing.scalar_one_or_none()
    if found is not None:
        raise BillingConflictError(
            f"an active {action_kind.value} rule for this {scope.value} exists "
            f"({found}); end it first"
        )
    rule = BillingPaymentRule(
        scope=scope.value,
        action_kind=action_kind.value,
        tenant_id=tenant_id,
        course_node_id=course_node_id,
        student_id=student_id,
        payer_account_id=payer.id,
        active=True,
        created_by=actor,
    )
    session.add(rule)
    await session.flush()
    await audit.record(
        session,
        actor=actor,
        action=AuditAction.PAYMENT_RULE_CREATE,
        entity="payment_rule",
        entity_id=rule.id,
        before=None,
        after=audit.rule_snapshot(rule),
    )
    return rule


async def end_payment_rule(
    session: AsyncSession,
    rule_id: uuid.UUID,
    *,
    actor: str,
    now: datetime | None = None,
) -> BillingPaymentRule:
    """End an active rule; from then on the default (or a course rule) applies.

    Raises:
        BillingNotFoundError: no such rule.
        BillingConflictError: the rule is already ended.
    """
    actor = audit.require_actor(actor)
    rule = await session.get(BillingPaymentRule, rule_id, with_for_update=True)
    if rule is None:
        raise BillingNotFoundError(f"rule {rule_id} not found")
    if not rule.active:
        raise BillingConflictError(f"rule {rule_id} is already ended")
    await end_rule(session, rule, actor=actor, now=now or datetime.now(UTC))
    return rule


# ── Disputes (BIL-PAY) ─────────────────────────────────────────────────


async def find_dispute(
    session: AsyncSession, *, dispute_id: str, provider: str | None
) -> BillingRefund:
    """The hold of a dispute by its id, of one provider or of any.

    Raises:
        BillingNotFoundError: nothing was held for it (no such dispute, or
            nothing was free when it opened).
        BillingInvalidError: the id is several providers' — name one.
    """
    stmt = select(BillingRefund).where(
        BillingRefund.kind == RefundKind.DISPUTE.value,
        BillingRefund.provider_adjustment_id == dispute_id,
    )
    if provider is not None:
        stmt = stmt.where(BillingRefund.provider == provider)
    found = list((await session.execute(stmt)).scalars())
    if not found:
        raise BillingNotFoundError(
            f"nothing was held for dispute {dispute_id}: no such dispute, or "
            "its units were spent before it (the platform's loss)"
        )
    if len(found) > 1:
        names = sorted(r.provider for r in found)
        raise BillingInvalidError(
            f"dispute {dispute_id} is known to {names}: name the provider"
        )
    return found[0]


async def end_dispute(
    session: AsyncSession,
    *,
    dispute_id: str,
    provider: str | None,
    lost: bool,
    actor: str,
    now: datetime | None = None,
) -> tuple[BillingRefund, bool]:
    """End a dispute: lost — the held units leave the batch; won — they are
    free again. Audited; return the hold and whether it changed now.

    Ending it again the same way changes nothing and writes nothing.

    Raises:
        BillingNotFoundError / BillingInvalidError: :func:`find_dispute`.
        BillingConflictError: it already ended the other way.
    """
    actor = audit.require_actor(actor)
    found = await find_dispute(session, dispute_id=dispute_id, provider=provider)
    before = audit.refund_snapshot(found)
    decide = refunds.dispute_lost if lost else refunds.dispute_won
    refund = await decide(
        session, provider=found.provider, dispute_id=dispute_id, now=now
    )
    if before["state"] != RefundState.HELD.value:
        return refund, False
    await audit.record(
        session,
        actor=actor,
        action=AuditAction.DISPUTE_LOST if lost else AuditAction.DISPUTE_WON,
        entity="refund",
        entity_id=refund.id,
        before=before,
        after=audit.refund_snapshot(refund),
    )
    return refund, True


# ── A refund the user asked for: hold by order (BIL-E) ────────────────


async def hold_refund_by_order(
    session: AsyncSession,
    *,
    provider: str,
    order_id: str,
    units: int,
    reason: str,
    actor: str,
    now: datetime | None = None,
) -> tuple[BillingRefund, bool]:
    """Hold units of the order's purchase before refunding it at the provider.

    The administrator then refunds the money in the provider's dashboard; its
    ``refund.created`` takes the held units (:func:`.refunds.refund_at_provider`).
    Audited as ``refund.order_hold`` with the reason. The same hold asked again
    changes nothing and writes nothing.

    Raises:
        BillingInvalidError: no actor, no reason; see :func:`.refunds.order_hold`.
        BillingNotFoundError / BillingConflictError: :func:`.refunds.order_hold`.
    """
    actor = audit.require_actor(actor)
    reason = reason.strip()
    if not reason:
        raise BillingInvalidError("a refund hold needs a reason")
    refund, created = await refunds.order_hold(
        session, provider=provider, order_id=order_id, units=units, now=now
    )
    if created:
        await audit.record(
            session,
            actor=actor,
            action=AuditAction.REFUND_ORDER_HOLD,
            entity="refund",
            entity_id=refund.id,
            before=None,
            after=audit.refund_snapshot(refund) | {"reason": reason},
        )
    return refund, created


async def release_refund_by_order(
    session: AsyncSession,
    *,
    provider: str,
    order_id: str,
    actor: str,
    now: datetime | None = None,
) -> BillingRefund:
    """The refund did not happen: free the order's held units. Audited.

    Raises:
        BillingInvalidError: no actor.
        BillingNotFoundError: nothing is held for the order.
    """
    actor = audit.require_actor(actor)
    held = await refunds.order_release(
        session, provider=provider, order_id=order_id, now=now
    )
    before = audit.refund_snapshot(held) | {
        "state": RefundState.HELD.value,
        "decided_at": None,
    }
    await audit.record(
        session,
        actor=actor,
        action=AuditAction.REFUND_ORDER_RELEASE,
        entity="refund",
        entity_id=held.id,
        before=before,
        after=audit.refund_snapshot(held),
    )
    return held
