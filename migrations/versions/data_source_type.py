"""Extend source_type_enum with 'data': a file the student's program reads.

Revision ID: data_source_type
Revises: material_purpose_and_opened
Create Date: 2026-12-30

An author adds to a task the file its solution reads: ``cities.csv``,
``map.geojson``, ``server.log``. It is stored and downloaded as it is and never
processed, and none of the kinds says so: ``data`` is that value.

Enum-only, like ``test_object_source_type``. Rows and tables are not touched.
``ADD VALUE IF NOT EXISTS`` makes a re-run a no-op.

The code below this revision works on the database above it until the first row
of this kind exists. It does not know the value: after that the author's and
the student's tree of that course fail there, whether the row is deleted or not,
and other courses work. To go back to it, give those rows another kind first,
the deleted ones too, which the trigger otherwise protects from any change::

    BEGIN;
    ALTER TABLE authored_documents
        DISABLE TRIGGER trg_authored_documents_block_update_when_deleted;
    UPDATE authored_documents SET source_type = 'text' WHERE source_type = 'data';
    ALTER TABLE authored_documents
        ENABLE TRIGGER trg_authored_documents_block_update_when_deleted;
    COMMIT;

They stay for the student as texts, each a step of its own.

Downgrade changes nothing: PostgreSQL cannot drop a value from an enum without
recreating the type across every column that uses it, and a value no row has
disturbs nobody. A refusal, as in ``test_object_source_type``, would keep the
revisions below, which do go down, from doing so.

Hand-written; ``--autogenerate`` is not used on this database (``DD-L4-A``).
"""

from collections.abc import Sequence

from alembic import op

revision: str = "data_source_type"
down_revision: str | Sequence[str] | None = "material_purpose_and_opened"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add 'data' to source_type_enum (idempotent)."""
    op.execute("ALTER TYPE source_type_enum ADD VALUE IF NOT EXISTS 'data'")


def downgrade() -> None:
    """Nothing: the value stays in the type (see the module docstring)."""
