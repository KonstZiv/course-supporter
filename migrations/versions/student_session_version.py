"""Student sessions end when the password, the address or the access changes.

Revision ID: student_session_version
Revises: bilpay_checkout_test_purchase
Create Date: 2026-12-25

Adds ``student_credentials.session_version`` — int, NOT NULL, 0 by default.
A portal session token carries the number it was issued under and is accepted
only while the two are equal; a change of the password, of the recovery
address or of the access adds one, so every token issued before it stops
working (code review 2026-12-17, zone 1 No. 1).

A NOT NULL column with a constant default is added without rewriting the
table; the lock timeout comes from ``migrations/env.py``. A process that still
runs the code below this revision inserts logins without the column and gets
the default.

The column comment is copied from the ORM (``storage.orm``). Hand-written;
``--autogenerate`` is not used on this database (``DD-L4-A``).

Downgrade drops the column: the numbers are lost, and the code below this
revision accepts every unexpired token again.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "student_session_version"
down_revision: str | Sequence[str] | None = "bilpay_checkout_test_purchase"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SESSION_VERSION = (
    "Number the portal session tokens are issued under (their sv claim). A "
    "token with another number is refused, so adding one ends every session: "
    "done on a change of password_hash, recovery_email or is_active."
)


def upgrade() -> None:
    op.add_column(
        "student_credentials",
        sa.Column(
            "session_version",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
            comment=_SESSION_VERSION,
        ),
    )


def downgrade() -> None:
    op.drop_column("student_credentials", "session_version")
