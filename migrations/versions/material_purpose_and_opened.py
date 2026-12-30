"""What a material is for, and which materials a student has opened.

Revision ID: material_purpose_and_opened
Revises: authored_text_copy_key
Create Date: 2026-12-29

Adds:

* ``authored_documents.purpose`` — text, NULL, no default: what the material is
  for in its section, set by its author. ``ck_authored_documents_purpose`` —
  one of the codes or NULL. NULL on every existing row: the author has not said.
* ``material_openings`` — one row for a student and a material they opened in
  the portal, with the time of the first opening. The key is the pair; an index
  serves the material's side. Both references cascade on delete.

A nullable column without a default is added without rewriting the table; the
CHECK reads its rows once. The lock timeout comes from ``migrations/env.py``. A
process that still runs the code below this revision names neither.

The codes are spelled out LITERALLY: the ORM builds the CHECK from
``models.source.MaterialPurpose``, and a migration must not change meaning when
the code later does. Comments are copied from the ORM (``storage.orm``).
Hand-written; ``--autogenerate`` is not used on this database (``DD-L4-A``).

Downgrade drops the table and the column: the purposes set and the openings
recorded since this revision are lost.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "material_purpose_and_opened"
down_revision: str | Sequence[str] | None = "authored_text_copy_key"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DOCUMENTS = "authored_documents"
_OPENINGS = "material_openings"
_CHECK = "ck_authored_documents_purpose"

# Spelled out, not derived from the enum: see the module docstring.
_PURPOSES = (
    "'lecture_video', 'short_test', 'slides', 'notes', 'lesson_test', "
    "'homework', 'extra_homework', 'task_data'"
)

_PURPOSE = (
    "What the material is for in its section, in its author's word "
    "(MaterialPurpose). NULL: the author has not said, and the portal names "
    "the step by the kind of the material. Not compared with source_type or "
    "task_type. NOT in content_hash. CHECK-guarded."
)
_TABLE = (
    "Which materials a student has opened in the portal: one row for a student "
    "and a material"
)
_FIRST_OPENED_AT = (
    "When the student first opened the material, by the database's clock. "
    "Opening it again changes nothing."
)


def upgrade() -> None:
    """Add the column with its CHECK, and the table with its index."""
    op.add_column(
        _DOCUMENTS, sa.Column("purpose", sa.Text(), nullable=True, comment=_PURPOSE)
    )
    op.create_check_constraint(
        _CHECK, _DOCUMENTS, f"purpose IS NULL OR purpose IN ({_PURPOSES})"
    )
    op.create_table(
        _OPENINGS,
        sa.Column("student_id", sa.Uuid(), nullable=False, comment="FK → Student."),
        sa.Column(
            "authored_document_id",
            sa.Uuid(),
            nullable=False,
            comment="FK → the AuthoredDocument opened.",
        ),
        sa.Column(
            "first_opened_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
            comment=_FIRST_OPENED_AT,
        ),
        sa.ForeignKeyConstraint(["student_id"], ["students.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["authored_document_id"], ["authored_documents.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("student_id", "authored_document_id"),
        comment=_TABLE,
    )
    op.create_index(
        "ix_material_openings_authored_document_id",
        _OPENINGS,
        ["authored_document_id"],
    )


def downgrade() -> None:
    """Mirror of the upgrade."""
    op.drop_table(_OPENINGS)
    op.drop_constraint(_CHECK, _DOCUMENTS, type_="check")
    op.drop_column(_DOCUMENTS, "purpose")
