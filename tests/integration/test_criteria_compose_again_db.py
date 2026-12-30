"""The author decides when a list is composed again (M-67), against a live database.

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable

import pytest
from httpx import AsyncClient
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.auth.context import TenantContext
from course_supporter.homework.criteria_list_service import CriteriaListService
from course_supporter.storage.orm import NodeSummaryFinal
from tests._helpers.author_guide import add_material
from tests.integration import test_criteria_routes_db as routes

pytestmark = pytest.mark.requires_db

world = routes.world
client = routes.client
queue = routes.queue

Client = tuple[AsyncClient, Callable[[TenantContext], None]]
Factory = async_sessionmaker[AsyncSession]
World = dict[str, uuid.UUID]


async def _composed(
    session_factory: Factory, task_id: uuid.UUID, composer: routes._Composer
) -> None:
    """A processed task and its list, composed by the service itself."""
    await routes._processed(session_factory, task_id)
    await CriteriaListService(session_factory, composer).get_or_compose(task_id)


async def _add_guide(session_factory: Factory, world: World) -> None:
    async with session_factory() as session:
        await add_material(session, node_id=world["node"], root_id=world["root"])
        await session.commit()


class TestOnMain:
    """What the author cannot do, and what is done without them (M-67)."""

    @pytest.mark.xfail(strict=True, reason="M-67: the author is told nothing")
    async def test_a_changed_guide_is_shown_to_the_author(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        await _composed(session_factory, world["text_task"], routes._Composer())
        ac, _ = client

        await _add_guide(session_factory, world)

        body = (await ac.get(routes._read(world["text_task"]))).json()
        assert body["input_changed"] is True

    @pytest.mark.xfail(strict=True, reason="M-67: there is no `again`")
    async def test_the_author_may_ask_for_a_new_list(
        self, client: Client, world: World, session_factory: Factory
    ) -> None:
        await _composed(session_factory, world["text_task"], routes._Composer())
        ac, _ = client

        resp = await ac.post(
            routes._compose_path(world["text_task"]), params={"again": "true"}
        )

        assert resp.status_code == 202, resp.text

    @pytest.mark.xfail(strict=True, reason="M-67: a paid composition nobody asked for")
    async def test_a_new_summary_of_the_section_starts_no_composition(
        self, world: World, session_factory: Factory
    ) -> None:
        async with session_factory() as session:
            await session.execute(
                delete(NodeSummaryFinal).where(
                    NodeSummaryFinal.course_node_id.in_([world["node"], world["root"]])
                )
            )
            await session.commit()
        composer = routes._Composer()
        await _composed(session_factory, world["text_task"], composer)
        async with session_factory() as session:
            session.add(
                NodeSummaryFinal(
                    course_node_id=world["node"], main_concepts=["Recursion"]
                )
            )
            await session.commit()

        # The next student's submission asks for the list in force.
        await CriteriaListService(session_factory, composer).get_or_compose(
            world["text_task"]
        )

        assert composer.calls == 1
