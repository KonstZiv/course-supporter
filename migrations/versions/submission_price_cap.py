"""What the doors decided about a student's work, kept with the submission.

Revision ID: submission_price_cap
Revises: material_purpose_and_opened
Create Date: 2026-12-30

Adds two columns to ``homework_submissions``, both NULL and without a default:

* ``price_cap_units`` — integer: the price of the review, in units, at the
  moment the doors took the work. The review is never charged more
  (``billing/charging.py``). NULL on every existing row and wherever no price
  was the student's: no bound, as before;
* ``copy_of_submission_id`` — uuid: for a work taken at 0 as the same work, the
  earlier submission whose review it is given (``homework/attempt_dedup.py``).
  No foreign key: the order a student's data is deleted in stays as it is. NULL
  on every existing row: the run looks for an earlier attempt itself, as before.

A nullable column without a default is added without rewriting the table. The
lock timeout comes from ``migrations/env.py``. A process that still runs the
code below this revision does not name the columns.

The comments are copied from the ORM (``storage.orm``). Hand-written;
``--autogenerate`` is not used on this database (``DD-L4-A``).

Downgrade drops the columns: what was kept since this revision is lost, and a
review not yet given is bounded, and its copy looked for, as before it.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "submission_price_cap"
down_revision: str | Sequence[str] | None = "material_purpose_and_opened"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "homework_submissions"
_PRICE = "price_cap_units"
_PRICE_COMMENT = (
    "The price of the review, in units, at which the portal took this work: "
    "the most the student is charged for it. 0 for the same work sent again. "
    "NULL: no such bound — the author pays, a test, charging off, a "
    "submission of the partner's API, a row from before the column."
)
_COPY_OF = "copy_of_submission_id"
_COPY_OF_COMMENT = (
    "The same work sent again: the student's earlier submission whose review "
    "the portal's doors, taking this work at 0, decided to give again; the run "
    "gives it and decides nothing. No foreign key. NULL: any other work — the "
    "run itself looks for an earlier attempt."
)


def upgrade() -> None:
    """Add the columns."""
    op.add_column(
        _TABLE, sa.Column(_PRICE, sa.Integer(), nullable=True, comment=_PRICE_COMMENT)
    )
    op.add_column(
        _TABLE, sa.Column(_COPY_OF, sa.Uuid(), nullable=True, comment=_COPY_OF_COMMENT)
    )


def downgrade() -> None:
    """Drop the columns."""
    op.drop_column(_TABLE, _COPY_OF)
    op.drop_column(_TABLE, _PRICE)
