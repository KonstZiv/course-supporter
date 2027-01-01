"""Which text is the author's guide of a task's section (M-66).

``homework/author_guide.py`` against a live database: the role, the type, the
state, the section, the tenant, the order, the names and the limit of the one
selection the composition, the explanation and the price all take.

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

from course_supporter.homework import author_guide
from course_supporter.homework.author_guide import (
    MAX_GUIDE_CHARS,
    AuthorGuide,
    load_author_guide,
)
from course_supporter.storage.cascade import CascadeDeleteService, build_cascade_map
from course_supporter.storage.orm import (
    AuthoredDocument,
    CourseNode,
    Job,
    Tenant,
)
from tests._helpers.author_guide import GUIDE_MARK, GUIDE_TEXT, add_material
from tests._helpers.course_node_factory import make_root_course_node

pytestmark = pytest.mark.requires_db


@pytest.fixture()
async def section(db_session: AsyncSession, seed_root_node: CourseNode) -> CourseNode:
    """A section under the course root — the one the task stands in."""
    return await _child(db_session, seed_root_node, "Розділ")


@pytest.fixture()
async def task(db_session: AsyncSession, section: CourseNode) -> AuthoredDocument:
    document = AuthoredDocument(
        course_node_id=section.id,
        course_root_id=section.parent_id,
        source_type="text",
        source_url="https://example.com/task",
        task_type="task",
    )
    db_session.add(document)
    await db_session.flush()
    return document


async def _child(session: AsyncSession, parent: CourseNode, title: str) -> CourseNode:
    node = CourseNode(
        tenant_id=parent.tenant_id, title=title, order=0, parent_id=parent.id
    )
    session.add(node)
    await session.flush()
    return node


async def _add(session: AsyncSession, node: CourseNode, **fields: Any) -> uuid.UUID:
    document = await add_material(
        session, node_id=node.id, root_id=node.parent_id or node.id, **fields
    )
    return document.id


async def _guide(session: AsyncSession, task: AuthoredDocument) -> AuthorGuide:
    tenant_id = await session.scalar(
        select(CourseNode.tenant_id).where(CourseNode.id == task.course_node_id)
    )
    assert tenant_id is not None
    return await load_author_guide(session, task.id, tenant_id=tenant_id)


class TestWhatIsTaken:
    async def test_a_methodological_text_of_the_section_under_its_name(
        self, db_session: AsyncSession, section: CourseNode, task: AuthoredDocument
    ) -> None:
        await _add(db_session, section)

        guide = await _guide(db_session, task)

        assert guide == AuthorGuide(f"Методичка\n\n{GUIDE_TEXT}")
        assert guide.chars == len(guide.text)

    async def test_a_page_of_the_web_joined_from_its_slices(
        self, db_session: AsyncSession, section: CourseNode, task: AuthoredDocument
    ) -> None:
        await _add(db_session, section, source_type="web", text=["Перша ча", "стина."])

        assert (await _guide(db_session, task)).text == "Методичка\n\nПерша частина."

    @pytest.mark.parametrize(
        "source_type", ["code", "video", "audio", "presentation", "test_object"]
    )
    async def test_no_other_source_type(
        self,
        db_session: AsyncSession,
        section: CourseNode,
        task: AuthoredDocument,
        source_type: str,
    ) -> None:
        await _add(db_session, section, source_type=source_type)

        assert await _guide(db_session, task) == AuthorGuide()

    async def test_no_educational_material(
        self, db_session: AsyncSession, section: CourseNode, task: AuthoredDocument
    ) -> None:
        await _add(db_session, section, role="educational")

        assert await _guide(db_session, task) == AuthorGuide()

    async def test_no_task_even_one_with_the_role(
        self, db_session: AsyncSession, section: CourseNode, task: AuthoredDocument
    ) -> None:
        await _add(db_session, section, task_type="task")

        assert await _guide(db_session, task) == AuthorGuide()

    @pytest.mark.parametrize("state", ["failed", "in work", "deleted"])
    async def test_no_material_that_is_not_ready_or_is_deleted(
        self,
        db_session: AsyncSession,
        seed_tenant: Tenant,
        section: CourseNode,
        task: AuthoredDocument,
        state: str,
    ) -> None:
        job = Job(
            tenant_id=seed_tenant.id, job_type="document_processing", status="queued"
        )
        db_session.add(job)
        await db_session.flush()
        columns: dict[str, dict[str, Any]] = {
            "failed": {"error_message": "boom"},
            "in work": {"job_id": job.id},
            "deleted": {"deleted": True},
        }
        await _add(db_session, section, **columns[state])

        assert await _guide(db_session, task) == AuthorGuide()

    async def test_no_guide_of_the_course_a_neighbour_or_a_child(
        self,
        db_session: AsyncSession,
        seed_root_node: CourseNode,
        section: CourseNode,
        task: AuthoredDocument,
    ) -> None:
        neighbour = await _child(db_session, seed_root_node, "Сусідній")
        below = await _child(db_session, section, "Підрозділ")
        for node in (seed_root_node, neighbour, below):
            await add_material(db_session, node_id=node.id, root_id=seed_root_node.id)

        assert await _guide(db_session, task) == AuthorGuide()

    async def test_no_guide_of_another_course_of_the_tenant(
        self,
        db_session: AsyncSession,
        seed_tenant: Tenant,
        section: CourseNode,
        task: AuthoredDocument,
    ) -> None:
        other = make_root_course_node(
            tenant_id=seed_tenant.id, title="Інший курс", order=1
        )
        db_session.add(other)
        await db_session.flush()
        for node in (other, await _child(db_session, other, section.title)):
            await add_material(db_session, node_id=node.id, root_id=other.id)

        assert await _guide(db_session, task) == AuthorGuide()

    async def test_no_guide_of_a_deleted_section(
        self, db_session: AsyncSession, section: CourseNode, task: AuthoredDocument
    ) -> None:
        """Deleted as the author's route deletes it: with its materials."""
        await _add(db_session, section)
        assert (await _guide(db_session, task)).chars > 0

        await CascadeDeleteService(db_session).soft_delete_with_cascade(
            section, build_cascade_map(CourseNode)
        )

        assert await _guide(db_session, task) == AuthorGuide()

    async def test_no_guide_for_another_tenant(
        self, db_session: AsyncSession, section: CourseNode, task: AuthoredDocument
    ) -> None:
        await _add(db_session, section)
        stranger = Tenant(name=f"stranger-{uuid.uuid4().hex[:8]}")
        db_session.add(stranger)
        await db_session.flush()

        guide = await load_author_guide(db_session, task.id, tenant_id=stranger.id)

        assert guide == AuthorGuide()
        assert (await _guide(db_session, task)).chars > 0

    async def test_no_guide_is_empty_without_a_warning(
        self, db_session: AsyncSession, task: AuthoredDocument
    ) -> None:
        with capture_logs() as logs:
            assert await _guide(db_session, task) == AuthorGuide()

        assert logs == []


class TestSeveralMaterials:
    async def test_in_the_authors_order_each_under_its_name(
        self, db_session: AsyncSession, section: CourseNode, task: AuthoredDocument
    ) -> None:
        await _add(db_session, section, order=3, title="Третя", text="три")
        await _add(db_session, section, order=1, title="Перша", text="один")
        await _add(db_session, section, order=2, title=None, text="два")
        await _add(db_session, section, order=0, title="Порожня", text="  \n")

        guide = await _guide(db_session, task)

        assert guide.text == ("Перша\n\nодин\n\nНазва з розбору\n\nдва\n\nТретя\n\nтри")

    async def test_a_material_without_a_title_goes_under_its_files_name(
        self, db_session: AsyncSession, section: CourseNode, task: AuthoredDocument
    ) -> None:
        await _add(
            db_session,
            section,
            title=None,
            summary_title="",
            filename="guide.md",
            text="текст",
        )

        assert (await _guide(db_session, task)).text == "guide.md\n\nтекст"


class TestTheLimit:
    """30 000 characters — of Cyrillic too: characters, not bytes."""

    async def test_exactly_the_limit_goes_whole(
        self, db_session: AsyncSession, section: CourseNode, task: AuthoredDocument
    ) -> None:
        await _add(
            db_session, section, title="М", text="ї" * (MAX_GUIDE_CHARS - len("М\n\n"))
        )

        with capture_logs() as logs:
            guide = await _guide(db_session, task)

        assert (guide.chars, guide.cut) == (30_000, False)
        assert logs == []

    async def test_one_more_is_cut_at_a_paragraph_and_says_so_without_the_text(
        self, db_session: AsyncSession, section: CourseNode, task: AuthoredDocument
    ) -> None:
        first = f"{GUIDE_MARK} " + "а" * 20_000
        last = "б" * (MAX_GUIDE_CHARS + 1 - len("М\n\n" + first + "\n\n"))
        await _add(db_session, section, title="М", text=f"{first}\n\n{last}")

        with capture_logs() as logs:
            guide = await _guide(db_session, task)

        assert guide == AuthorGuide(f"М\n\n{first}", cut=True)
        assert logs == [
            {
                "event": "author_guide_cut",
                "log_level": "warning",
                "authored_document_id": str(task.id),
                "materials": 1,
                "chars": 30_001,
                "kept_chars": guide.chars,
            }
        ]

    async def test_the_limit_is_of_all_the_materials_together(
        self, db_session: AsyncSession, section: CourseNode, task: AuthoredDocument
    ) -> None:
        for order in range(3):
            await _add(
                db_session, section, order=order, title=f"М{order}", text="в" * 12_000
            )

        guide = await _guide(db_session, task)

        assert guide.cut
        assert guide.chars <= MAX_GUIDE_CHARS
        assert guide.text.startswith("М0\n\nв")
        assert guide.text.count("в") == 24_000, "the third is one paragraph: left out"

    @pytest.mark.parametrize(
        ("text_of_it", "chars"),
        [
            ("г" * 40_000, 30_000),  # one endless paragraph: cut at the limit
            ("ґ" * 24_999 + "\n" + "д" * 20_000, 25_002),  # no blank line: a line
        ],
    )
    async def test_a_text_without_a_blank_line_is_not_thrown_away(
        self,
        db_session: AsyncSession,
        section: CourseNode,
        task: AuthoredDocument,
        text_of_it: str,
        chars: int,
    ) -> None:
        await _add(db_session, section, title="М", text=text_of_it)

        guide = await _guide(db_session, task)

        assert (guide.chars, guide.cut) == (chars, True)


class TestAReadThatFails:
    async def test_is_an_empty_guide_one_warning_and_a_session_that_works(
        self,
        db_session: AsyncSession,
        section: CourseNode,
        task: AuthoredDocument,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await _add(db_session, section)

        async def _broken(session: AsyncSession, _sources: Any) -> Any:
            await session.execute(text("SELECT * FROM no_such_table"))

        monkeypatch.setattr(author_guide, "load_full_texts", _broken)

        with capture_logs() as logs:
            guide = await _guide(db_session, task)

        assert guide == AuthorGuide(unread=True)
        assert [(e["event"], e["error"]) for e in logs] == [
            ("author_guide_unreadable", "ProgrammingError")
        ]
        assert GUIDE_MARK not in repr(logs)
        assert await db_session.scalar(select(1)) == 1
