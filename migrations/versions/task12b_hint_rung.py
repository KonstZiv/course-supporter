"""Task 12b: the rung of the hint on a criterion's verdict row.

Revision ID: task12b_hint_rung
Revises: criteria_composition_jobtype
Create Date: 2026-12-03

The explanation of a ``task`` or a ``short_task`` gets more concrete with each
attempt on which a remark stayed open (the operator's decision of 2026-12-03):
three rungs, never a ready solution. The code counts the rung of each criterion
when the evaluation stage writes its verdict rows
(``homework/criteria_verdicts.py``, ``hint_rungs``) and keeps it on the row, so
the next attempt reads the rung this one reached.

``submission_criterion_verdicts.hint_rung`` — ``SMALLINT``, nullable, with
``ck_submission_criterion_verdicts_hint_rung``: ``hint_rung BETWEEN 1 AND 3``.
NULL passes the CHECK — a credited criterion, a point, a project's row. The
database holds the range alone; which rung a row gets is the code's.

The column comment is copied from the ORM
(``storage.orm.SubmissionCriterionVerdict.hint_rung``); a test compares the live
one with it.

Hand-written; ``--autogenerate`` is not used on this database (``DD-L4-A``).
A nullable column: no row is rewritten, and every verdict row already there
keeps NULL — read as rung 1 by the rule of the next attempt.

Downgrade: drops the CHECK and the column, and every rung written since this
revision with it; that loss is not recoverable, and the next attempt after an
upgrade again reads each earlier row without a rung as rung 1.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "task12b_hint_rung"
down_revision: str | Sequence[str] | None = "criteria_composition_jobtype"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_VERDICTS = "submission_criterion_verdicts"
_COLUMN = "hint_rung"
_CHECK = "ck_submission_criterion_verdicts_hint_rung"

_COMMENT = (
    "How concrete the explanation's remark on this criterion is "
    "(task 12b), on a criterion of a task or a short_task that is not "
    "credited: 1 — what is wrong, why, what to do; 2 — also the exact place "
    "in the work and the name of the construct needed; 3 — also one short "
    "example on another case of this very criterion. Counted by the code "
    "from remark_state, the rungs of the earlier attempts and the "
    "student's replies on the topic. NULL — credited, a 'may' the work "
    "does not have, a point, a project's row, or a row written before "
    "task 12b."
)


def upgrade() -> None:
    """Add ``hint_rung`` with its CHECK of the three rungs."""
    op.add_column(
        _VERDICTS,
        sa.Column(_COLUMN, sa.SmallInteger(), nullable=True, comment=_COMMENT),
    )
    op.create_check_constraint(_CHECK, _VERDICTS, "hint_rung BETWEEN 1 AND 3")


def downgrade() -> None:
    """Drop the CHECK and the column — every rung written since is lost."""
    op.drop_constraint(_CHECK, _VERDICTS, type_="check")
    op.drop_column(_VERDICTS, _COLUMN)
