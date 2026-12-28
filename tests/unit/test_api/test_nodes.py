"""Tests for material tree node API endpoints."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from course_supporter.api.app import app
from course_supporter.api.deps import get_arq_redis, get_current_tenant, get_s3_client
from course_supporter.auth.context import TenantContext
from course_supporter.jobs.cancellation_service import JobCancellationService
from course_supporter.storage.course_node_repository import CourseNodeRepository
from course_supporter.storage.database import get_session
from course_supporter.storage.project_base_repository import ProjectBaseRepository

STUB_TENANT = TenantContext(
    tenant_id=uuid.uuid4(),
    tenant_name="test-tenant",
    scopes=["prep", "check"],
    plan_id="basic",
    key_prefix="cs_test",
)


def _mock_node(
    *,
    node_id: uuid.UUID | None = None,
    tenant_id: uuid.UUID | None = None,
    parent_id: uuid.UUID | None = None,
    title: str = "Test Node",
    description: str | None = None,
    order: int = 0,
    children: list[object] | None = None,
) -> MagicMock:
    """Create a mock CourseNode with ORM-compatible attributes."""
    node = MagicMock()
    node.id = node_id or uuid.uuid4()
    node.tenant_id = tenant_id or STUB_TENANT.tenant_id
    node.parent_id = parent_id
    node.title = title
    node.description = description
    node.order = order
    node.content_hash = None
    node.default_language = None
    node.children = children or []
    node.created_at = datetime.now(UTC)
    node.updated_at = datetime.now(UTC)
    return node


@pytest.fixture()
def mock_session() -> AsyncMock:
    session = AsyncMock()
    session.add = MagicMock()
    return session


@pytest.fixture()
def mock_s3() -> AsyncMock:
    s3 = AsyncMock()
    s3.extract_key = MagicMock(return_value=None)
    return s3


@pytest.fixture()
def mock_arq() -> AsyncMock:
    """Mock ARQ Redis: ``enqueue_job`` returns a stub with a job_id.

    Used by the ``delete_node`` route after Phase 1 KD3 adoption — the
    handler hands off to ``enqueue_s3_cleanup`` which invokes ARQ.
    Tests patch the helper directly when they need to assert call
    shape; this fixture exists so the FastAPI dep injection succeeds
    when the helper is NOT patched (e.g. tests where the handler
    short-circuits before reaching the helper).
    """
    arq = AsyncMock()
    arq.enqueue_job = AsyncMock(return_value=MagicMock(job_id="arq-test-id"))
    return arq


@pytest.fixture()
async def client(
    mock_session: AsyncMock, mock_s3: AsyncMock, mock_arq: AsyncMock
) -> AsyncClient:
    app.dependency_overrides[get_session] = lambda: mock_session
    app.dependency_overrides[get_current_tenant] = lambda: STUB_TENANT
    app.dependency_overrides[get_s3_client] = lambda: mock_s3
    app.dependency_overrides[get_arq_redis] = lambda: mock_arq
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as ac:
        yield ac  # type: ignore[misc]
    app.dependency_overrides.clear()


class TestCreateRootNode:
    """POST /api/v1/nodes — Task 2.4.13 makes ``default_language`` required."""

    async def test_returns_201(self, client: AsyncClient) -> None:
        """Successful root node creation returns 201."""
        node = _mock_node()
        with patch.object(CourseNodeRepository, "create", return_value=node):
            resp = await client.post(
                "/api/v1/nodes",
                json={"title": "Module 1", "default_language": "uk"},
            )
        assert resp.status_code == 201

    async def test_returns_node_fields(self, client: AsyncClient) -> None:
        """Response contains all expected node fields."""
        node = _mock_node(title="Module 1")
        with patch.object(CourseNodeRepository, "create", return_value=node):
            resp = await client.post(
                "/api/v1/nodes",
                json={"title": "Module 1", "default_language": "uk"},
            )
        data = resp.json()
        assert data["id"] == str(node.id)
        assert data["title"] == "Module 1"
        assert data["parent_id"] is None
        assert data["tenant_id"] == str(STUB_TENANT.tenant_id)
        assert "created_at" in data
        assert "updated_at" in data

    async def test_with_description(self, client: AsyncClient) -> None:
        """Root node accepts optional description."""
        node = _mock_node(description="Details")
        with patch.object(CourseNodeRepository, "create", return_value=node):
            resp = await client.post(
                "/api/v1/nodes",
                json={
                    "title": "Mod",
                    "description": "Details",
                    "default_language": "uk",
                },
            )
        assert resp.status_code == 201
        assert resp.json()["description"] == "Details"

    async def test_empty_title_returns_422(self, client: AsyncClient) -> None:
        """Empty title is rejected with 422."""
        resp = await client.post(
            "/api/v1/nodes", json={"title": "", "default_language": "uk"}
        )
        assert resp.status_code == 422

    async def test_missing_title_returns_422(self, client: AsyncClient) -> None:
        """Missing title is rejected with 422."""
        resp = await client.post("/api/v1/nodes", json={"default_language": "uk"})
        assert resp.status_code == 422

    async def test_missing_default_language_returns_422(
        self, client: AsyncClient
    ) -> None:
        """Root creation without ``default_language`` is rejected (Task 2.4.13)."""
        resp = await client.post("/api/v1/nodes", json={"title": "Module 1"})
        assert resp.status_code == 422
        # Field-error must mention default_language somewhere.
        body = resp.json()
        assert any(
            "default_language" in str(loc)
            for err in body.get("detail", [])
            for loc in err.get("loc", [])
        )

    async def test_invalid_default_language_returns_422(
        self, client: AsyncClient
    ) -> None:
        """Unknown ISO code is rejected with 422."""
        resp = await client.post(
            "/api/v1/nodes",
            json={"title": "Module 1", "default_language": "xyz"},
        )
        assert resp.status_code == 422

    async def test_valid_iso_not_in_whitelist_returns_422(
        self, client: AsyncClient
    ) -> None:
        """Valid ISO but not whitelisted (e.g. Latin ``lat``) returns 422."""
        resp = await client.post(
            "/api/v1/nodes",
            json={"title": "Module 1", "default_language": "lat"},
        )
        assert resp.status_code == 422

    async def test_normalizes_language_to_iso_639_3(self, client: AsyncClient) -> None:
        """Helper converts 639-1 / English-name input to canonical 639-3."""
        node = _mock_node()
        captured: dict[str, str] = {}

        async def fake_create(self: object, **kwargs: object) -> MagicMock:
            captured.update({k: str(v) for k, v in kwargs.items()})
            return node

        with patch.object(CourseNodeRepository, "create", new=fake_create):
            resp = await client.post(
                "/api/v1/nodes",
                json={"title": "Module 1", "default_language": "Ukrainian"},
            )
        assert resp.status_code == 201
        assert captured["default_language"] == "ukr"


class TestCreateChildNode:
    """POST /api/v1/nodes/{nid}/children"""

    async def test_returns_201(self, client: AsyncClient) -> None:
        """Successful child creation returns 201."""
        parent = _mock_node(title="Parent")
        child = _mock_node(parent_id=parent.id, title="Child")
        with (
            patch.object(CourseNodeRepository, "get_by_id", return_value=parent),
            patch.object(CourseNodeRepository, "create", return_value=child),
        ):
            resp = await client.post(
                f"/api/v1/nodes/{parent.id}/children", json={"title": "Child"}
            )
        assert resp.status_code == 201
        assert resp.json()["parent_id"] == str(parent.id)

    async def test_parent_not_found_returns_404(self, client: AsyncClient) -> None:
        """Non-existent parent returns 404."""
        with patch.object(CourseNodeRepository, "get_by_id", return_value=None):
            resp = await client.post(
                f"/api/v1/nodes/{uuid.uuid4()}/children", json={"title": "Child"}
            )
        assert resp.status_code == 404
        assert "Node not found" in resp.json()["detail"]

    async def test_parent_wrong_tenant_returns_404(self, client: AsyncClient) -> None:
        """Parent belonging to a different tenant returns 404."""
        parent = _mock_node(tenant_id=uuid.uuid4(), title="Wrong tenant parent")
        with patch.object(CourseNodeRepository, "get_by_id", return_value=parent):
            resp = await client.post(
                f"/api/v1/nodes/{parent.id}/children", json={"title": "Child"}
            )
        assert resp.status_code == 404


class TestGetTree:
    """GET /api/v1/nodes/{nid}/tree"""

    async def test_returns_empty_list(self, client: AsyncClient) -> None:
        """Node with no children returns empty list."""
        root = _mock_node(title="Root")
        with (
            patch.object(CourseNodeRepository, "get_by_id", return_value=root),
            patch.object(CourseNodeRepository, "get_subtree", return_value=[]),
        ):
            resp = await client.get(f"/api/v1/nodes/{root.id}/tree")
        assert resp.status_code == 200
        assert resp.json() == []

    async def test_returns_nested_tree(self, client: AsyncClient) -> None:
        """Tree with parent-child structure returned nested."""
        root = _mock_node(title="Root")
        child = _mock_node(title="Child")
        tree_root = _mock_node(title="Root", children=[child])
        with (
            patch.object(CourseNodeRepository, "get_by_id", return_value=root),
            patch.object(CourseNodeRepository, "get_subtree", return_value=[tree_root]),
        ):
            resp = await client.get(f"/api/v1/nodes/{root.id}/tree")
        data = resp.json()
        assert len(data) == 1
        assert data[0]["title"] == "Root"
        assert len(data[0]["children"]) == 1
        assert data[0]["children"][0]["title"] == "Child"

    async def test_node_not_found_returns_404(self, client: AsyncClient) -> None:
        """Non-existent node returns 404."""
        with patch.object(CourseNodeRepository, "get_by_id", return_value=None):
            resp = await client.get(f"/api/v1/nodes/{uuid.uuid4()}/tree")
        assert resp.status_code == 404


class TestGetNode:
    """GET /api/v1/nodes/{nid}"""

    async def test_returns_node(self, client: AsyncClient) -> None:
        """Existing node returned with correct fields."""
        node = _mock_node(title="Node 1", order=2)
        with patch.object(CourseNodeRepository, "get_by_id", return_value=node):
            resp = await client.get(f"/api/v1/nodes/{node.id}")
        assert resp.status_code == 200
        assert resp.json()["title"] == "Node 1"
        assert resp.json()["order"] == 2

    async def test_not_found_returns_404(self, client: AsyncClient) -> None:
        """Non-existent node returns 404."""
        with patch.object(CourseNodeRepository, "get_by_id", return_value=None):
            resp = await client.get(f"/api/v1/nodes/{uuid.uuid4()}")
        assert resp.status_code == 404


class TestUpdateNode:
    """PATCH /api/v1/nodes/{nid}"""

    async def test_update_title(self, client: AsyncClient) -> None:
        """Title updated when provided."""
        node = _mock_node(title="Old")
        updated = _mock_node(title="New Title")
        with (
            patch.object(CourseNodeRepository, "get_by_id", return_value=node),
            patch.object(CourseNodeRepository, "update", return_value=updated),
        ):
            resp = await client.patch(
                f"/api/v1/nodes/{node.id}", json={"title": "New Title"}
            )
        assert resp.status_code == 200
        assert resp.json()["title"] == "New Title"

    async def test_clear_description(self, client: AsyncClient) -> None:
        """Description cleared when set to null."""
        node = _mock_node(description="Old desc")
        updated = _mock_node(description=None)
        with (
            patch.object(CourseNodeRepository, "get_by_id", return_value=node),
            patch.object(CourseNodeRepository, "update", return_value=updated),
        ):
            resp = await client.patch(
                f"/api/v1/nodes/{node.id}", json={"description": None}
            )
        assert resp.status_code == 200
        assert resp.json()["description"] is None

    async def test_empty_body_is_valid(self, client: AsyncClient) -> None:
        """Empty body (no fields to update) is accepted."""
        node = _mock_node()
        with (
            patch.object(CourseNodeRepository, "get_by_id", return_value=node),
            patch.object(CourseNodeRepository, "update", return_value=node),
        ):
            resp = await client.patch(f"/api/v1/nodes/{node.id}", json={})
        assert resp.status_code == 200

    async def test_not_found_returns_404(self, client: AsyncClient) -> None:
        """Non-existent node returns 404."""
        with patch.object(CourseNodeRepository, "get_by_id", return_value=None):
            resp = await client.patch(
                f"/api/v1/nodes/{uuid.uuid4()}", json={"title": "New"}
            )
        assert resp.status_code == 404

    async def test_root_set_language_null_returns_422(
        self, client: AsyncClient
    ) -> None:
        """Clearing ``default_language`` on a root node is rejected (Task 2.4.13)."""
        root = _mock_node(parent_id=None)
        with patch.object(CourseNodeRepository, "get_by_id", return_value=root):
            resp = await client.patch(
                f"/api/v1/nodes/{root.id}", json={"default_language": None}
            )
        assert resp.status_code == 422
        assert "root" in resp.json()["detail"].lower()

    async def test_child_set_language_null_returns_200(
        self, client: AsyncClient
    ) -> None:
        """Clearing ``default_language`` on a child node is allowed."""
        child = _mock_node(parent_id=uuid.uuid4())
        updated = _mock_node(parent_id=child.parent_id)
        with (
            patch.object(CourseNodeRepository, "get_by_id", return_value=child),
            patch.object(CourseNodeRepository, "update", return_value=updated),
        ):
            resp = await client.patch(
                f"/api/v1/nodes/{child.id}", json={"default_language": None}
            )
        assert resp.status_code == 200

    async def test_update_language_invalid_returns_422(
        self, client: AsyncClient
    ) -> None:
        """Membership validator rejects unknown codes on update."""
        node = _mock_node()
        with patch.object(CourseNodeRepository, "get_by_id", return_value=node):
            resp = await client.patch(
                f"/api/v1/nodes/{node.id}", json={"default_language": "xyz"}
            )
        assert resp.status_code == 422

    async def test_update_language_normalized(self, client: AsyncClient) -> None:
        """Updating with a 639-1 code persists the 639-3 form."""
        node = _mock_node(parent_id=uuid.uuid4())  # child — null allowed/needed-no
        updated = _mock_node()
        captured: dict[str, object] = {}

        async def fake_update(
            self: object, _nid: uuid.UUID, **kwargs: object
        ) -> MagicMock:
            captured.update(kwargs)
            return updated

        with (
            patch.object(CourseNodeRepository, "get_by_id", return_value=node),
            patch.object(CourseNodeRepository, "update", new=fake_update),
        ):
            resp = await client.patch(
                f"/api/v1/nodes/{node.id}", json={"default_language": "en"}
            )
        assert resp.status_code == 200
        assert captured["default_language"] == "eng"


class TestMoveNode:
    """POST /api/v1/nodes/{nid}/move"""

    async def test_move_to_new_parent(self, client: AsyncClient) -> None:
        """Node moved to a new parent within the same course."""
        root = _mock_node(title="Course")
        node = _mock_node(title="Movable", parent_id=root.id)
        target = _mock_node(title="Target", parent_id=root.id)
        moved = _mock_node(parent_id=target.id)

        def fake_get(nid: uuid.UUID) -> MagicMock | None:
            lookup = {node.id: node, target.id: target}
            return lookup.get(nid)

        def fake_get_root(
            nid: uuid.UUID, *, tenant_id: uuid.UUID | None = None
        ) -> MagicMock | None:
            return {node.id: root, target.id: root}.get(nid)

        with (
            patch.object(CourseNodeRepository, "get_by_id", side_effect=fake_get),
            patch.object(
                CourseNodeRepository, "get_root_for", side_effect=fake_get_root
            ),
            patch.object(CourseNodeRepository, "move", return_value=moved) as mock_move,
        ):
            resp = await client.post(
                f"/api/v1/nodes/{node.id}/move",
                json={"parent_id": str(target.id)},
            )
        assert resp.status_code == 200
        assert resp.json()["parent_id"] == str(target.id)
        mock_move.assert_awaited_once_with(node.id, target.id)

    async def test_move_to_root(self, client: AsyncClient) -> None:
        """Moving a node to root (parent_id=null) is rejected with 422."""
        node = _mock_node(parent_id=uuid.uuid4())
        with (
            patch.object(CourseNodeRepository, "get_by_id", return_value=node),
            patch.object(CourseNodeRepository, "move") as mock_move,
        ):
            resp = await client.post(
                f"/api/v1/nodes/{node.id}/move", json={"parent_id": None}
            )
        assert resp.status_code == 422
        mock_move.assert_not_called()

    async def test_move_root_node_returns_422(self, client: AsyncClient) -> None:
        """Moving a course root node under another node returns 422."""
        root = _mock_node(title="Course", parent_id=None)
        target = _mock_node(title="Target", parent_id=uuid.uuid4())

        def fake_get(nid: uuid.UUID) -> MagicMock | None:
            return {root.id: root, target.id: target}.get(nid)

        with (
            patch.object(CourseNodeRepository, "get_by_id", side_effect=fake_get),
            patch.object(CourseNodeRepository, "move") as mock_move,
        ):
            resp = await client.post(
                f"/api/v1/nodes/{root.id}/move",
                json={"parent_id": str(target.id)},
            )
        assert resp.status_code == 422
        mock_move.assert_not_called()

    async def test_cycle_returns_422(self, client: AsyncClient) -> None:
        """Cycle detection error returns 422."""
        root = _mock_node(title="Course")
        node = _mock_node(parent_id=root.id)
        target = _mock_node(parent_id=root.id)

        def fake_get(nid: uuid.UUID) -> MagicMock | None:
            lookup = {node.id: node, target.id: target}
            return lookup.get(nid)

        def fake_get_root(
            nid: uuid.UUID, *, tenant_id: uuid.UUID | None = None
        ) -> MagicMock | None:
            return {node.id: root, target.id: root}.get(nid)

        with (
            patch.object(CourseNodeRepository, "get_by_id", side_effect=fake_get),
            patch.object(
                CourseNodeRepository, "get_root_for", side_effect=fake_get_root
            ),
            patch.object(
                CourseNodeRepository,
                "move",
                side_effect=ValueError("would create a cycle"),
            ),
        ):
            resp = await client.post(
                f"/api/v1/nodes/{node.id}/move",
                json={"parent_id": str(target.id)},
            )
        assert resp.status_code == 422
        assert "cycle" in resp.json()["detail"]

    async def test_target_wrong_tenant_returns_404(self, client: AsyncClient) -> None:
        """Target parent in different tenant returns 404."""
        node = _mock_node()
        target = _mock_node(tenant_id=uuid.uuid4())

        def fake_get(nid: uuid.UUID) -> MagicMock | None:
            lookup = {node.id: node, target.id: target}
            return lookup.get(nid)

        with patch.object(CourseNodeRepository, "get_by_id", side_effect=fake_get):
            resp = await client.post(
                f"/api/v1/nodes/{node.id}/move",
                json={"parent_id": str(target.id)},
            )
        assert resp.status_code == 404

    async def test_move_to_different_course_returns_422(
        self, client: AsyncClient
    ) -> None:
        """Moving a node under a parent in a different course returns 422."""
        root_a = _mock_node(title="Course A")
        root_b = _mock_node(title="Course B")
        node = _mock_node(title="Movable", parent_id=root_a.id)
        target = _mock_node(title="Target", parent_id=root_b.id)
        moved = _mock_node(parent_id=target.id)

        def fake_get(nid: uuid.UUID) -> MagicMock | None:
            return {node.id: node, target.id: target}.get(nid)

        def fake_get_root(
            nid: uuid.UUID, *, tenant_id: uuid.UUID | None = None
        ) -> MagicMock | None:
            return {node.id: root_a, target.id: root_b}.get(nid)

        with (
            patch.object(CourseNodeRepository, "get_by_id", side_effect=fake_get),
            patch.object(
                CourseNodeRepository, "get_root_for", side_effect=fake_get_root
            ),
            patch.object(CourseNodeRepository, "move", return_value=moved) as mock_move,
        ):
            resp = await client.post(
                f"/api/v1/nodes/{node.id}/move",
                json={"parent_id": str(target.id)},
            )
        assert resp.status_code == 422
        mock_move.assert_not_called()


class TestReorderNode:
    """POST /api/v1/nodes/{nid}/reorder"""

    async def test_reorder_success(self, client: AsyncClient) -> None:
        """Successful reorder returns updated node."""
        node = _mock_node(order=0)
        reordered = _mock_node(order=2)
        with (
            patch.object(CourseNodeRepository, "get_by_id", return_value=node),
            patch.object(CourseNodeRepository, "reorder", return_value=reordered),
        ):
            resp = await client.post(
                f"/api/v1/nodes/{node.id}/reorder", json={"order": 2}
            )
        assert resp.status_code == 200
        assert resp.json()["order"] == 2

    async def test_negative_order_returns_422(self, client: AsyncClient) -> None:
        """Negative order is rejected with 422."""
        resp = await client.post(
            f"/api/v1/nodes/{uuid.uuid4()}/reorder", json={"order": -1}
        )
        assert resp.status_code == 422


class TestDeleteNode:
    """DELETE /api/v1/nodes/{nid} — Phase 1 commit (k) KD3 cascade
    soft-delete + s3_cleanup orchestration.

    The handler now: (1) collects S3 keys from descendant
    AuthoredDocuments BEFORE cascade fires (cascade scrub clears
    ``source_url`` to ``""``), (2) issues
    ``CascadeDeleteService.soft_delete_with_cascade`` which
    auto-dispatches ``__scrub_callable__`` per victim type
    (CourseNode + AuthoredDocument), and (3) hands off to
    ``enqueue_s3_cleanup`` which owns the QQ5 commit boundary.
    """

    async def test_returns_204(self, client: AsyncClient) -> None:
        """Empty subtree (no descendants, no documents) — 204."""
        node = _mock_node()
        tree_node = _mock_node(node_id=node.id)
        tree_node.documents = []
        with (
            patch.object(CourseNodeRepository, "get_by_id", return_value=node),
            patch.object(
                CourseNodeRepository,
                "get_subtree_with_active_documents",
                return_value=[tree_node],
            ),
            patch(
                "course_supporter.storage.cascade.CascadeDeleteService."
                "soft_delete_with_cascade",
                AsyncMock(),
            ),
        ):
            resp = await client.delete(f"/api/v1/nodes/{node.id}")
        assert resp.status_code == 204

    async def test_not_found_returns_404(self, client: AsyncClient) -> None:
        """Non-existent node returns 404."""
        with patch.object(CourseNodeRepository, "get_by_id", return_value=None):
            resp = await client.delete(f"/api/v1/nodes/{uuid.uuid4()}")
        assert resp.status_code == 404

    async def test_wrong_tenant_returns_404(self, client: AsyncClient) -> None:
        """Node belonging to different tenant returns 404."""
        node = _mock_node(tenant_id=uuid.uuid4())
        with patch.object(CourseNodeRepository, "get_by_id", return_value=node):
            resp = await client.delete(f"/api/v1/nodes/{node.id}")
        assert resp.status_code == 404

    async def test_collects_keys_before_cascade_and_enqueues_cleanup(
        self, client: AsyncClient, mock_s3: AsyncMock
    ) -> None:
        """File keys extracted from ``node.documents`` and forwarded to
        ``enqueue_s3_cleanup`` along with tenant/course_node anchors.
        Locks the QQ5 ordering (collect → cascade → enqueue) at the
        unit level — the cascade engine integration test in
        ``tests/storage/test_cascade_invalidation.py`` locks the
        scrub-then-collect-impossible failure mode.
        """
        doc = MagicMock()
        doc.source_url = "http://localhost:9000/bucket/tenants/t/file.pdf"
        doc.slide_keys = None
        doc.text_copy_key = None
        node = _mock_node()
        tree_node = _mock_node(node_id=node.id)
        tree_node.documents = [doc]
        tree_node.children = []
        mock_s3.extract_key = MagicMock(return_value="tenants/t/file.pdf")
        cascade_mock = AsyncMock()
        enqueue_mock = AsyncMock()
        with (
            patch.object(CourseNodeRepository, "get_by_id", return_value=node),
            patch.object(
                CourseNodeRepository,
                "get_subtree_with_active_documents",
                return_value=[tree_node],
            ),
            patch(
                "course_supporter.storage.cascade.CascadeDeleteService."
                "soft_delete_with_cascade",
                cascade_mock,
            ),
            patch(
                "course_supporter.api.routes.nodes.enqueue_s3_cleanup",
                enqueue_mock,
            ),
        ):
            resp = await client.delete(f"/api/v1/nodes/{node.id}")
        assert resp.status_code == 204
        cascade_mock.assert_awaited_once()
        enqueue_mock.assert_awaited_once()
        kwargs = enqueue_mock.call_args.kwargs
        assert kwargs["file_keys"] == ["tenants/t/file.pdf"]
        assert kwargs["course_node_id"] == node.id
        assert kwargs["tenant_id"] == STUB_TENANT.tenant_id

    async def test_subtree_presentation_slide_keys_included_in_s3_cleanup(
        self, client: AsyncClient, mock_s3: AsyncMock
    ) -> None:
        """DD-6-R: Subtree delete collects presentation slide_keys into cleanup
        (mirrors single-doc).
        """
        doc = MagicMock()
        doc.source_url = "http://localhost:9000/bucket/tenants/t/deck.pptx"
        doc.text_copy_key = None
        doc.slide_keys = [
            "tenants/t/nodes/n/slides/d/0001.webp",
            "tenants/t/nodes/n/slides/d/0002.webp",
        ]
        node = _mock_node()
        tree_node = _mock_node(node_id=node.id)
        tree_node.documents = [doc]
        tree_node.children = []
        mock_s3.extract_key = MagicMock(return_value="tenants/t/deck.pptx")
        cascade_mock = AsyncMock()
        enqueue_mock = AsyncMock()
        with (
            patch.object(CourseNodeRepository, "get_by_id", return_value=node),
            patch.object(
                CourseNodeRepository,
                "get_subtree_with_active_documents",
                return_value=[tree_node],
            ),
            patch(
                "course_supporter.storage.cascade.CascadeDeleteService."
                "soft_delete_with_cascade",
                cascade_mock,
            ),
            patch(
                "course_supporter.api.routes.nodes.enqueue_s3_cleanup",
                enqueue_mock,
            ),
        ):
            resp = await client.delete(f"/api/v1/nodes/{node.id}")
        assert resp.status_code == 204
        cascade_mock.assert_awaited_once()
        enqueue_mock.assert_awaited_once()
        assert enqueue_mock.call_args.kwargs["file_keys"] == [
            "tenants/t/deck.pptx",
            "tenants/t/nodes/n/slides/d/0001.webp",
            "tenants/t/nodes/n/slides/d/0002.webp",
        ]

    async def test_subtree_project_base_keys_included_in_s3_cleanup(
        self, client: AsyncClient, mock_s3: AsyncMock
    ) -> None:
        """Subtree delete collects project base archive_key and snapshot_key
        alongside regular document source_url keys without duplicates.
        """
        project_doc = MagicMock()
        project_doc.id = uuid.uuid4()
        project_doc.task_type = "project"
        project_doc.source_url = "https://example.com/project"
        project_doc.slide_keys = None
        project_doc.text_copy_key = None

        regular_doc = MagicMock()
        regular_doc.id = uuid.uuid4()
        regular_doc.task_type = None
        regular_doc.source_url = "http://localhost:9000/bucket/tenants/t/doc.pdf"
        regular_doc.slide_keys = None
        regular_doc.text_copy_key = None

        base = MagicMock()
        base.archive_key = "tenants/t/bases/d/v1/original.zip"
        base.snapshot_key = "tenants/t/bases/d/v1/snapshot.zip"

        node = _mock_node()
        tree_node = _mock_node(node_id=node.id)
        tree_node.documents = [project_doc, regular_doc]
        tree_node.children = []

        mock_s3.extract_key = MagicMock(
            side_effect=lambda url: (
                "tenants/t/doc.pdf" if url == regular_doc.source_url else None
            )
        )
        list_bases_mock = AsyncMock(return_value=[base])
        cascade_mock = AsyncMock()
        enqueue_mock = AsyncMock()
        with (
            patch.object(CourseNodeRepository, "get_by_id", return_value=node),
            patch.object(
                CourseNodeRepository,
                "get_subtree_with_active_documents",
                return_value=[tree_node],
            ),
            patch.object(
                ProjectBaseRepository,
                "list_for_documents",
                new=list_bases_mock,
            ),
            patch(
                "course_supporter.storage.cascade.CascadeDeleteService."
                "soft_delete_with_cascade",
                cascade_mock,
            ),
            patch(
                "course_supporter.api.routes.nodes.enqueue_s3_cleanup",
                enqueue_mock,
            ),
        ):
            resp = await client.delete(f"/api/v1/nodes/{node.id}")
        assert resp.status_code == 204
        list_bases_mock.assert_awaited_once_with([project_doc.id])
        cascade_mock.assert_awaited_once()
        enqueue_mock.assert_awaited_once()
        assert enqueue_mock.call_args.kwargs["file_keys"] == [
            "tenants/t/doc.pdf",
            "tenants/t/bases/d/v1/original.zip",
            "tenants/t/bases/d/v1/snapshot.zip",
        ]

    async def test_no_enqueue_when_no_s3_keys(
        self, client: AsyncClient, mock_s3: AsyncMock
    ) -> None:
        """External URLs (extract_key returns None) yield empty
        ``file_keys`` — handler skips ``enqueue_s3_cleanup`` and
        commits the cascade directly. Avoids creating a wasteful
        Job row + ARQ task with empty payload.
        """
        doc = MagicMock()
        doc.source_url = "https://example.com/video.mp4"
        doc.slide_keys = None
        doc.text_copy_key = None
        node = _mock_node()
        tree_node = _mock_node(node_id=node.id)
        tree_node.documents = [doc]
        tree_node.children = []
        mock_s3.extract_key = MagicMock(return_value=None)
        cascade_mock = AsyncMock()
        enqueue_mock = AsyncMock()
        with (
            patch.object(CourseNodeRepository, "get_by_id", return_value=node),
            patch.object(
                CourseNodeRepository,
                "get_subtree_with_active_documents",
                return_value=[tree_node],
            ),
            patch(
                "course_supporter.storage.cascade.CascadeDeleteService."
                "soft_delete_with_cascade",
                cascade_mock,
            ),
            patch(
                "course_supporter.api.routes.nodes.enqueue_s3_cleanup",
                enqueue_mock,
            ),
        ):
            resp = await client.delete(f"/api/v1/nodes/{node.id}")
        assert resp.status_code == 204
        cascade_mock.assert_awaited_once()
        enqueue_mock.assert_not_awaited()

    async def test_passes_on_cancel_jobs_and_on_invalidate_hashes(
        self, client: AsyncClient
    ) -> None:
        """Hotfix-5 contract — handler wires BOTH ``on_cancel_jobs``
        (vision §KD13 cancel signals) AND ``on_invalidate_hashes``
        (Gap 3 hook) into the cascade call. ``on_cancel_jobs`` is
        the bound :meth:`JobCancellationService.cancel_jobs_for_entities`
        method directly — subtree victim ids are course_node_id-keyed
        so no closure augmentation is needed (the augmentation pattern
        is reserved for ``delete_document`` + ``delete_file`` Mode A
        where victim ids are document-keyed).
        """
        node = _mock_node()
        tree_node = _mock_node(node_id=node.id)
        tree_node.documents = []
        tree_node.children = []
        cascade_mock = AsyncMock()
        with (
            patch.object(CourseNodeRepository, "get_by_id", return_value=node),
            patch.object(
                CourseNodeRepository,
                "get_subtree_with_active_documents",
                return_value=[tree_node],
            ),
            patch(
                "course_supporter.storage.cascade.CascadeDeleteService."
                "soft_delete_with_cascade",
                cascade_mock,
            ),
        ):
            resp = await client.delete(f"/api/v1/nodes/{node.id}")
        assert resp.status_code == 204
        cascade_mock.assert_awaited_once()
        kwargs = cascade_mock.call_args.kwargs
        on_cancel_jobs = kwargs.get("on_cancel_jobs")
        on_invalidate_hashes = kwargs.get("on_invalidate_hashes")
        assert on_cancel_jobs is not None, "on_cancel_jobs missing — KD13 gap"
        assert on_invalidate_hashes is not None, (
            "on_invalidate_hashes missing — Gap 3 regression"
        )
        # Direct-bind to JCS bound method (no closure) — locks the
        # nodes.py-vs-documents.py wiring distinction.
        assert on_cancel_jobs.__func__ is (
            JobCancellationService.cancel_jobs_for_entities
        )
