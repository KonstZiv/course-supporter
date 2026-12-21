"""Probe revision for the lock_timeout test — never part of the main chain.

Lives outside ``migrations/versions``; the test points ``version_locations``
here and runs it through ``migrations/env.py`` in a schema of its own.
``ADD COLUMN`` needs ACCESS EXCLUSIVE on ``probe``, so it queues behind any
lock the test holds on that table.
"""

import sqlalchemy as sa
from alembic import op

revision = "lock_probe_add_column"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("probe", sa.Column("added", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("probe", "added")
