"""The price a student's work was taken at, kept with the submission.

Revision ID: submission_price_cap
Revises: material_purpose_and_opened
Create Date: 2026-12-30

Adds ``homework_submissions.price_cap_units`` — integer, NULL, no default: the
price of the review, in units, at the moment the doors took the work. The
review is never charged more (``billing/charging.py``). NULL on every existing
row and wherever no price was the student's: no bound, as before.

A nullable column without a default is added without rewriting the table. The
lock timeout comes from ``migrations/env.py``. A process that still runs the
code below this revision does not name the column.

The comment is copied from the ORM (``storage.orm``). Hand-written;
``--autogenerate`` is not used on this database (``DD-L4-A``).

Downgrade drops the column: the prices kept since this revision are lost, and a
review not yet charged is bounded as before it.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "submission_price_cap"
down_revision: str | Sequence[str] | None = "material_purpose_and_opened"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "homework_submissions"
_COLUMN = "price_cap_units"
_COMMENT = (
    "The price of the review, in units, at which the portal took this work: "
    "the most the student is charged for it. 0 for the same work sent again. "
    "NULL: no such bound — the author pays, a test, charging off, a "
    "submission of the partner's API, a row from before the column."
)


def upgrade() -> None:
    """Add the column."""
    op.add_column(
        _TABLE, sa.Column(_COLUMN, sa.Integer(), nullable=True, comment=_COMMENT)
    )


def downgrade() -> None:
    """Drop the column."""
    op.drop_column(_TABLE, _COLUMN)
