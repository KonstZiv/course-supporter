"""UTF-8 copy of a text material in an old encoding: where it lies.

Revision ID: authored_text_copy_key
Revises: student_session_version
Create Date: 2026-12-28

Adds ``authored_documents.text_copy_key`` — text, NULL, no default. Processing
stores a UTF-8 copy of a text the author saved in an old encoding (cp1251,
KOI8-U …) next to the original, and the portal links to the copy. NULL means
the original is shown: it is already UTF-8, or the material is not a text.

No backfill: a material processed before this revision gets its copy when its
author processes it again. A nullable column without a default is added without
rewriting the table; the lock timeout comes from ``migrations/env.py``. A
process that still runs the code below this revision never names the column.

The column comment is copied from the ORM (``storage.orm``). Hand-written;
``--autogenerate`` is not used on this database (``DD-L4-A``).

Downgrade drops the column: the copies stay in storage with nothing pointing at
them, and the portal shows the originals again.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "authored_text_copy_key"
down_revision: str | Sequence[str] | None = "student_session_version"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TEXT_COPY_KEY = (
    "S3 object key of the UTF-8 copy of a text material, shown by "
    "the portal instead of the original. NULL: the original is already "
    "UTF-8, or the material is not a text. Written on the "
    "arq_ingest_material seam before the first paid step, and again on "
    "re-ingest: under the same key while the document stays in its node. "
    "The object is cleaned up when the document is deleted. NOT in "
    "content_hash."
)


def upgrade() -> None:
    op.add_column(
        "authored_documents",
        sa.Column("text_copy_key", sa.Text(), nullable=True, comment=_TEXT_COPY_KEY),
    )


def downgrade() -> None:
    op.drop_column("authored_documents", "text_copy_key")
