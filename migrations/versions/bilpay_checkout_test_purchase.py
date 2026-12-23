"""BIL-PAY: a checkout carries its test mark (sales stopped apart from events).

Revision ID: bilpay_checkout_test_purchase
Revises: criteria_scope_marking_jobtype
Create Date: 2026-12-21

* ``billing_checkouts.test_purchase`` — new, false by default. Whether the
  purchase is a test purchase is taken when the checkout opens (the provider
  in its test mode, or ``BILLING_PURCHASE_MARKED_ONLY`` on: code review
  2026-12-17, zone 2 No. 5) and kept here; the purchase's webhook marks the
  batch by it, no longer by the setting as it is when the provider reports
  the payment. Existing rows stay false: nothing is recomputed (the setting
  at their opening is not known); their purchase is still marked when the
  provider that signs it is in its test mode.
* ``billing_checkouts_link_once`` — the trigger's function now also refuses
  a change of ``test_purchase``: the link to its batch stays the one change a
  checkout takes.

``BILLING_SALES_OPEN`` (No. 6, operator 2026-12-18, "A") is a setting only;
it needs no schema.

Column comments are copied from the ORM (``storage.orm``). Hand-written;
``--autogenerate`` is not used on this database (``DD-L4-A``). A NOT NULL
column with a constant default is added without rewriting the table; the lock
timeout makes the migration fail fast instead of queueing every checkout and
webhook behind a long transaction of a running process.

Downgrade: the function is restored, then the column dropped — the marks of
checkouts not yet paid are lost, and the code below this revision marks by
the setting at the webhook again.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "bilpay_checkout_test_purchase"
down_revision: str | Sequence[str] | None = "criteria_scope_marking_jobtype"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT = "SET LOCAL lock_timeout = '10s'"

_TEST_PURCHASE = (
    "True: a test purchase when the checkout opened (the provider in its test "
    "mode, or BILLING_PURCHASE_MARKED_ONLY on); its batch is marked when "
    "credited, whatever the setting is by then."
)

# The trigger's function: the columns a link must leave as they are. Frozen
# SQL, no interpolation from application code.
_FUNCTION = """
CREATE OR REPLACE FUNCTION billing_checkouts_link_once() RETURNS TRIGGER AS $$
BEGIN
    IF OLD.batch_id IS NOT NULL
        OR NEW.batch_id IS NULL
        OR ({new})
           IS DISTINCT FROM
           ({old})
    THEN
        RAISE EXCEPTION '%.%: only batch_id may be set, and once',
            TG_TABLE_SCHEMA, TG_TABLE_NAME;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""
_KEPT_BEFORE = (
    "id",
    "account_id",
    "package_id",
    "provider",
    "provider_checkout_id",
    "created_at",
)
_KEPT_AFTER = (*_KEPT_BEFORE, "test_purchase")


def _link_once(kept: tuple[str, ...]) -> None:
    op.execute(
        _FUNCTION.format(
            new=", ".join(f"NEW.{c}" for c in kept),
            old=", ".join(f"OLD.{c}" for c in kept),
        )
    )


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.add_column(
        "billing_checkouts",
        sa.Column(
            "test_purchase",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
            comment=_TEST_PURCHASE,
        ),
    )
    _link_once(_KEPT_AFTER)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    _link_once(_KEPT_BEFORE)
    op.drop_column("billing_checkouts", "test_purchase")
