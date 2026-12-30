"""Repository for the materials a student has opened in the portal."""

from __future__ import annotations

import uuid
from collections.abc import Collection

from sqlalchemy import Uuid, literal, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from course_supporter.storage.orm import MaterialOpening, Student


class MaterialOpeningRepository:
    """Records that a student opened a material, and tells which they opened."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def record(
        self, *, student_id: uuid.UUID, authored_document_id: uuid.UUID
    ) -> None:
        """Record the student's first opening of a material.

        One statement; a later opening, or one at the same moment, changes
        nothing.

        Locks. The row's references take ``FOR KEY SHARE`` on the student and on
        the material, which stands beside the ``FOR NO KEY UPDATE`` of a reorder
        and of the material's processing: none waits for another. Only the
        deletion of the student's account holds their row ``FOR UPDATE``, for as
        long as it copies their files. The student is read past such a lock, and
        only while not deleted: the request does not wait for the deletion, and
        no row is left behind it.
        """
        student = (
            select(Student.id, literal(authored_document_id, Uuid))
            .where(Student.id == student_id, Student.deleted_at.is_(None))
            .with_for_update(read=True, key_share=True, skip_locked=True)
        )
        await self._session.execute(
            insert(MaterialOpening)
            .from_select(["student_id", "authored_document_id"], student)
            .on_conflict_do_nothing()
        )

    async def opened(
        self, student_id: uuid.UUID, document_ids: Collection[uuid.UUID]
    ) -> set[uuid.UUID]:
        """Those of the documents the student has opened.

        One query for the whole batch, none for an empty one.
        """
        if not document_ids:
            return set()
        found = await self._session.scalars(
            select(MaterialOpening.authored_document_id).where(
                MaterialOpening.student_id == student_id,
                MaterialOpening.authored_document_id.in_(document_ids),
            )
        )
        return set(found)
