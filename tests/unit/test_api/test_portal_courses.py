"""Unit tests for the portal course-listing route (Phase 6 T4a c1, KD17).

``get_current_student`` is overridden to a fixed StudentContext; the
enrollment JOIN is mocked at the repository. Visibility (publish-gate A) and
the active-only / oldest-first ordering are exercised at the repository level
by the live acceptance + integration; here we pin the route contract: bare
id+title, empty list for no enrollments, no extra fields.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from course_supporter.api.app import app
from course_supporter.api.deps import get_current_student, get_session
from course_supporter.api.routes import _portal_steps
from course_supporter.api.routes._portal_shared import material_label
from course_supporter.api.routes.portal_courses import _base_block
from course_supporter.auth.context import StudentContext
from course_supporter.models.source import MaterialRole, MaterialState
from course_supporter.storage.course_node_repository import CourseNodeRepository
from course_supporter.storage.document_summary_repository import (
    DocumentSummaryRepository,
)
from course_supporter.storage.homework_repository import HomeworkRepository
from course_supporter.storage.job_repository import JobRepository
from course_supporter.storage.orm import AuthoredDocument
from course_supporter.storage.project_base_repository import ProjectBaseRepository
from course_supporter.storage.student_enrollment_repository import (
    StudentEnrollmentRepository,
)
from course_supporter.storage.task_criteria_override_repository import (
    TaskCriteriaOverrideRepository,
)

STUB_TENANT_ID = uuid.uuid4()
STUB_STUDENT_ID = uuid.uuid4()
STUB_STUDENT = StudentContext(
    student_id=STUB_STUDENT_ID,
    tenant_id=STUB_TENANT_ID,
    login="alice",
    display_name="Alice",
)

_COURSES_URL = "/api/v1/portal/courses"


def _mock_course(title: str) -> MagicMock:
    course = MagicMock()
    course.id = uuid.uuid4()
    course.title = title
    return course


@pytest.fixture(autouse=True)
def no_summaries() -> Iterator[None]:
    """The names query of the routes: here no document has a summary.

    The mocked session cannot answer it; what a summary adds is read from a
    live database in ``tests/integration/test_material_names_db.py``.
    """
    with patch.object(DocumentSummaryRepository, "active_names", return_value={}):
        yield


@pytest.fixture(autouse=True)
def no_step_facts() -> Iterator[None]:
    """The queries of what a step is: here nothing is recorded of any document.

    The mocked session cannot answer them; what they add is read from a live
    database in ``tests/integration/test_portal_tree_fields_db.py``.
    """
    with (
        patch.object(_portal_steps, "load_task_openings", return_value={}),
        patch.object(TaskCriteriaOverrideRepository, "live_among", return_value={}),
        patch.object(JobRepository, "latest_ingest_durations", return_value={}),
    ):
        yield


@pytest.fixture()
def mock_session() -> AsyncMock:
    return AsyncMock()


@pytest.fixture()
async def client(mock_session: AsyncMock) -> AsyncClient:
    app.dependency_overrides[get_session] = lambda: mock_session
    app.dependency_overrides[get_current_student] = lambda: STUB_STUDENT
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as ac:
        yield ac  # type: ignore[misc]
    app.dependency_overrides.clear()


class TestPortalCourseListing:
    async def test_lists_enrolled_courses_bare(self, client: AsyncClient) -> None:
        """Enrolled courses → list of {id, title} in repository order."""
        courses = [_mock_course("Python 101"), _mock_course("Algorithms")]
        with patch.object(
            StudentEnrollmentRepository,
            "list_enrolled_courses",
            return_value=courses,
        ):
            resp = await client.get(_COURSES_URL)
        assert resp.status_code == 200
        body = resp.json()
        assert body == [
            {"id": str(courses[0].id), "title": "Python 101"},
            {"id": str(courses[1].id), "title": "Algorithms"},
        ]

    async def test_empty_when_no_enrollments(self, client: AsyncClient) -> None:
        """No enrollments → empty list, never an error (nothing to leak)."""
        with patch.object(
            StudentEnrollmentRepository,
            "list_enrolled_courses",
            return_value=[],
        ):
            resp = await client.get(_COURSES_URL)
        assert resp.status_code == 200
        assert resp.json() == []

    async def test_no_extra_fields_leaked(self, client: AsyncClient) -> None:
        """The card is bare — no counts, no tree, no tenant on the wire."""
        course = _mock_course("Solo")
        with patch.object(
            StudentEnrollmentRepository,
            "list_enrolled_courses",
            return_value=[course],
        ):
            resp = await client.get(_COURSES_URL)
        assert resp.status_code == 200
        assert set(resp.json()[0].keys()) == {"id", "title"}


# --- Endpoint 2: GET /portal/courses/{root_id}/materials (c2) ---


def _doc(
    *,
    task_type: str | None = None,
    filename: str | None = "f.pdf",
    title: str | None = None,
    source_type: str = "text",
    order: int = 0,
    state: MaterialState = MaterialState.READY,
    deleted_at: object | None = None,
    doc_id: uuid.UUID | None = None,
    material_role: str = MaterialRole.EDUCATIONAL.value,
) -> MagicMock:
    doc = MagicMock()
    doc.id = doc_id or uuid.uuid4()
    doc.task_type = task_type
    doc.filename = filename
    # Real columns; a bare MagicMock would hand out a mock.
    doc.title = title
    doc.purpose = None
    doc.source_type = source_type
    doc.order = order
    doc.state = state
    doc.deleted_at = deleted_at
    doc.created_at = datetime.now(UTC)
    doc.material_role = material_role
    # The visibility rule reads it; a bare MagicMock would hand out a mock.
    doc.awaiting_author = False
    return doc


def _node(
    *,
    title: str = "Root",
    order: int = 0,
    parent_id: uuid.UUID | None = None,
    tenant_id: uuid.UUID = STUB_TENANT_ID,
    deleted_at: object | None = None,
    documents: list[MagicMock] | list[AuthoredDocument] | None = None,
    children: list[MagicMock] | None = None,
    node_id: uuid.UUID | None = None,
    default_language: str | None = "ukr",
) -> MagicMock:
    node = MagicMock()
    node.id = node_id or uuid.uuid4()
    node.title = title
    node.order = order
    node.parent_id = parent_id
    node.tenant_id = tenant_id
    node.deleted_at = deleted_at
    node.documents = documents or []
    node.children = children or []
    # Required on a root by CHECK (task 2.4.13); nullable dead data on a child.
    node.default_language = default_language
    return node


def _sub(
    *,
    authored_document_id: uuid.UUID,
    status: str,
    score: int | None = None,
    review_result: dict[str, object] | None = None,
) -> MagicMock:
    sub = MagicMock()
    sub.authored_document_id = authored_document_id
    sub.status = status
    sub.score = score
    sub.review_result = review_result
    sub.created_at = datetime.now(UTC)
    # The overlay now also carries what to SAY about the latest attempt
    # (mentor-rebuild task 03), and that reads the curated reason — which needs
    # real values, not the auto-attributes a bare MagicMock hands out.
    sub.original_filename = "attempt.py"
    sub.safety_result = None
    return sub


def _base(
    *,
    authored_document_id: uuid.UUID,
    version: int,
    state: str,
    snapshot_hash: str | None = None,
) -> MagicMock:
    """A ProjectBase row for the grouped descriptor query (KD18 P5)."""
    base = MagicMock()
    base.authored_document_id = authored_document_id
    base.version = version
    base.state = state
    base.snapshot_hash = snapshot_hash
    return base


def _materials_url(root_id: uuid.UUID) -> str:
    return f"/api/v1/portal/courses/{root_id}/materials"


def _gate_ok(
    root: MagicMock,
    subtree: list[MagicMock],
    submissions: list[MagicMock],
    base_rows: list[MagicMock] | None = None,
):
    """Patch the gate + sources to resolve root/subtree/submissions/bases.

    ``base_rows`` seeds ``ProjectBaseRepository.list_for_documents`` (KD18 P5,
    the grouped base query); default empty = no base attached to any task.
    """
    return (
        patch.object(CourseNodeRepository, "get_by_id", return_value=root),
        patch.object(StudentEnrollmentRepository, "is_enrolled", return_value=True),
        patch.object(CourseNodeRepository, "get_subtree", return_value=subtree),
        patch.object(
            HomeworkRepository,
            "list_active_submissions_in_course",
            return_value=submissions,
        ),
        patch.object(
            ProjectBaseRepository,
            "list_for_documents",
            return_value=base_rows or [],
        ),
    )


class TestPortalCourseLanguageOnTheTree:
    """Step Д: the course language rides on the tree root, and only there.

    The submission form lives on this tree; its "course language" option sent
    nothing, so the server fell back to the student's stored preference and
    answered in the language of their LAST review under a label promising the
    course's. Naming the language is what lets the form send it explicitly.
    """

    async def test_root_carries_the_course_language(self, client: AsyncClient) -> None:
        root = _node(default_language="ukr")
        p1, p2, p3, p4, p5 = _gate_ok(root, [root], [])
        with p1, p2, p3, p4, p5:
            resp = await client.get(_materials_url(root.id))
        assert resp.status_code == 200
        assert resp.json()["default_language"] == "ukr"

    async def test_value_is_the_roots_own_column(self, client: AsyncClient) -> None:
        """Not a constant: a course in another language says so."""
        root = _node(default_language="spa")
        p1, p2, p3, p4, p5 = _gate_ok(root, [root], [])
        with p1, p2, p3, p4, p5:
            resp = await client.get(_materials_url(root.id))
        assert resp.json()["default_language"] == "spa"

    async def test_children_carry_null_even_when_their_column_is_set(
        self, client: AsyncClient
    ) -> None:
        """A child's own column is dead data — inheritance is a rule, not a value.

        Projecting it per node would hand the reader a mostly-null field and
        invite reading a child's null as "this section has no language"
        instead of "ask the root". So the child is null even here, where the
        row deliberately carries a different code.
        """
        child = _node(title="01", order=0, default_language="eng")
        root = _node(default_language="ukr", children=[child])
        p1, p2, p3, p4, p5 = _gate_ok(root, [root], [])
        with p1, p2, p3, p4, p5:
            resp = await client.get(_materials_url(root.id))
        body = resp.json()
        assert body["default_language"] == "ukr"
        assert body["children"][0]["default_language"] is None

    async def test_course_card_does_not_carry_it(self, client: AsyncClient) -> None:
        """The landing list stays bare — the value is read where it is used."""
        course = _mock_course("Solo")
        with patch.object(
            StudentEnrollmentRepository,
            "list_enrolled_courses",
            return_value=[course],
        ):
            resp = await client.get(_COURSES_URL)
        assert set(resp.json()[0].keys()) == {"id", "title"}


class TestPortalMaterialsTree:
    async def test_material_and_task_with_overlay(self, client: AsyncClient) -> None:
        """Tree carries materials (no overlay) and tasks (with overlay)."""
        task = _doc(task_type="task", filename="hw1.py", source_type="text", order=1)
        material = _doc(task_type=None, filename="intro.pdf", order=0)
        root = _node(documents=[material, task])
        sub = _sub(
            authored_document_id=task.id,
            status="completed",
            score=80,
            review_result={"verdict": {"passed": True, "correctness": "correct"}},
        )
        get_by_id, enrolled, subtree, subs, bases = _gate_ok(root, [root], [sub])
        with get_by_id, enrolled, subtree, subs, bases:
            resp = await client.get(_materials_url(root.id))
        assert resp.status_code == 200
        body = resp.json()
        assert body["title"] == "Root"
        docs = body["documents"]
        assert [d["kind"] for d in docs] == ["material", "task"]
        assert docs[0]["label"] == "intro.pdf"
        assert docs[0]["overlay"] is None
        task_item = docs[1]
        assert task_item["label"] == "hw1.py"
        assert task_item["overlay"]["submission_status"] == "reviewed"
        assert task_item["overlay"]["last"] == {
            "score": 80,
            "verdict": {
                "passed": True,
                "correctness": "correct",
                "pass_rule": None,
            },
        }
        assert task_item["overlay"]["best"]["score"] == 80

    async def test_task_no_attempts_status_none(self, client: AsyncClient) -> None:
        """A task with no submissions → status none, last/best absent."""
        task = _doc(task_type="project", filename="proj.zip")
        root = _node(documents=[task])
        get_by_id, enrolled, subtree, subs, bases = _gate_ok(root, [root], [])
        with get_by_id, enrolled, subtree, subs, bases:
            resp = await client.get(_materials_url(root.id))
        assert resp.status_code == 200
        overlay = resp.json()["documents"][0]["overlay"]
        assert overlay == {
            "submission_status": "none",
            # No attempts, so there is nothing to say about one either
            # (mentor-rebuild task 03).
            "presentation": None,
            "last": None,
            "best": None,
        }

    async def test_best_is_max_reviewed_score(self, client: AsyncClient) -> None:
        """best = max(score) among reviewed; latest pending drives status."""
        task = _doc(task_type="task")
        root = _node(documents=[task])
        # Newest-first (as the repo returns): latest is an in-flight retry.
        latest = _sub(authored_document_id=task.id, status="reviewing")
        high = _sub(authored_document_id=task.id, status="completed", score=90)
        low = _sub(authored_document_id=task.id, status="delivered", score=55)
        get_by_id, enrolled, subtree, subs, bases = _gate_ok(
            root, [root], [latest, high, low]
        )
        with get_by_id, enrolled, subtree, subs, bases:
            resp = await client.get(_materials_url(root.id))
        overlay = resp.json()["documents"][0]["overlay"]
        assert overlay["submission_status"] == "pending"  # latest is reviewing
        assert overlay["last"] == {"score": None, "verdict": None}
        assert overlay["best"]["score"] == 90  # max reviewed score

    async def test_all_null_scores_best_absent(self, client: AsyncClient) -> None:
        """No reviewed/non-null score → best absent, last still present."""
        task = _doc(task_type="task")
        root = _node(documents=[task])
        failed = _sub(authored_document_id=task.id, status="failed")
        get_by_id, enrolled, subtree, subs, bases = _gate_ok(root, [root], [failed])
        with get_by_id, enrolled, subtree, subs, bases:
            resp = await client.get(_materials_url(root.id))
        overlay = resp.json()["documents"][0]["overlay"]
        # Error terminal surfaces as "error" (DD-6-D de-collapse); a failed
        # attempt has no usable score, so best is absent.
        assert overlay["submission_status"] == "error"
        assert overlay["last"] == {"score": None, "verdict": None}
        assert overlay["best"] is None

    @pytest.mark.parametrize("terminal", ["rejected", "mismatch", "failed"])
    async def test_error_terminals_surface_as_error(
        self, client: AsyncClient, terminal: str
    ) -> None:
        """Each error terminal → submission_status 'error' (DD-6-D de-collapse).

        The coarse overlay carries one 'error' bucket; the precise terminal
        (rejected / mismatch / failed) lives in the read-path detail. The
        internal trace never reaches the overlay — last is the curated shell
        (score / verdict only), best absent (no usable score).
        """
        task = _doc(task_type="task")
        root = _node(documents=[task])
        attempt = _sub(authored_document_id=task.id, status=terminal)
        get_by_id, enrolled, subtree, subs, bases = _gate_ok(root, [root], [attempt])
        with get_by_id, enrolled, subtree, subs, bases:
            resp = await client.get(_materials_url(root.id))
        overlay = resp.json()["documents"][0]["overlay"]
        assert overlay["submission_status"] == "error"
        assert overlay["last"] == {"score": None, "verdict": None}
        assert overlay["best"] is None

    @pytest.mark.parametrize(
        ("status", "by_author", "state", "reason_code"),
        [
            ("rejected", False, "not_opened", None),
            ("failed", False, "not_opened", "processing_failed"),
            ("mismatch", False, "not_an_attempt", "mismatch"),
            ("awaiting_funds", False, "awaiting_funds", "awaiting_funds"),
            ("awaiting_funds", True, "awaiting_funds", "awaiting_author_funds"),
            ("reviewing", False, "in_progress", None),
            ("delivered", False, "reviewed", None),
        ],
    )
    async def test_the_tree_carries_the_servers_own_presentation(
        self,
        client: AsyncClient,
        status: str,
        by_author: bool,
        state: str,
        reason_code: str | None,
    ) -> None:
        """One source, three responses (mentor-rebuild task 03).

        The tree used to know only the coarse bucket, which is why "not an
        attempt" reached the student as "error". It now carries the same answer
        the attempts list carries for that very attempt — beside the old bucket,
        which is untouched (``DD-SP-AS``). A held attempt the author pays for
        waits for the author's units (BIL-E2): billing says which.
        """
        task = _doc(task_type="task")
        root = _node(documents=[task])
        attempt = _sub(authored_document_id=task.id, status=status)
        held = frozenset({attempt.id}) if by_author else frozenset()
        get_by_id, enrolled, subtree, subs, bases = _gate_ok(root, [root], [attempt])
        waiting = patch(
            "course_supporter.billing.held.waiting_for_author",
            AsyncMock(return_value=held),
        )
        with get_by_id, enrolled, subtree, subs, bases, waiting:
            resp = await client.get(_materials_url(root.id))

        overlay = resp.json()["documents"][0]["overlay"]
        assert overlay["presentation"] == {
            "state": state,
            "reason_code": reason_code,
        }
        # The old bucket is still there and still says what it always said.
        assert "submission_status" in overlay


class TestPortalMaterialsRoleFilter:
    """Role allowlist (step A «чисте дерево», P1/P4): the student tree shows
    only educational documents; methodological ones are dropped, but a node left
    empty by the filter is kept, not pruned."""

    async def test_methodological_hidden_educational_shown(
        self, client: AsyncClient
    ) -> None:
        """A methodological document in the same node as an educational one is
        absent from the tree; the educational one is present (composition)."""
        educational = _doc(
            filename="intro.pdf", material_role=MaterialRole.EDUCATIONAL.value
        )
        methodological = _doc(
            filename="mentor-check.pdf",
            material_role=MaterialRole.METHODOLOGICAL.value,
        )
        root = _node(documents=[educational, methodological])
        get_by_id, enrolled, subtree, subs, bases = _gate_ok(root, [root], [])
        with get_by_id, enrolled, subtree, subs, bases:
            resp = await client.get(_materials_url(root.id))
        assert resp.status_code == 200
        assert [d["label"] for d in resp.json()["documents"]] == ["intro.pdf"]

    async def test_node_with_only_methodological_kept_empty(
        self, client: AsyncClient
    ) -> None:
        """P4: a node whose only document is methodological stays in the tree as
        an empty node (existence is not content; pruning would also hide
        legitimately-empty sections under construction)."""
        methodological = _doc(
            filename="mentor-check.pdf",
            material_role=MaterialRole.METHODOLOGICAL.value,
        )
        child = _node(title="Section", documents=[methodological])
        root = _node(title="Root", children=[child])
        get_by_id, enrolled, subtree, subs, bases = _gate_ok(root, [root], [])
        with get_by_id, enrolled, subtree, subs, bases:
            resp = await client.get(_materials_url(root.id))
        assert resp.status_code == 200
        body = resp.json()
        assert body["documents"] == []
        assert len(body["children"]) == 1
        section = body["children"][0]
        assert section["title"] == "Section"
        assert section["documents"] == []

    async def test_error_terminal_does_not_win_best(self, client: AsyncClient) -> None:
        """An error terminal never competes for best; a prior reviewed score does.

        Latest is an error terminal (status 'error', no score); an earlier
        reviewed attempt holds the best score. The error attempt must not
        suppress or win best — best stays the reviewed max.
        """
        task = _doc(task_type="task")
        root = _node(documents=[task])
        # Newest-first: latest is a terminal error, earlier one was reviewed.
        latest = _sub(authored_document_id=task.id, status="rejected")
        reviewed = _sub(
            authored_document_id=task.id,
            status="completed",
            score=70,
            review_result={"verdict": {"passed": True, "correctness": "correct"}},
        )
        get_by_id, enrolled, subtree, subs, bases = _gate_ok(
            root, [root], [latest, reviewed]
        )
        with get_by_id, enrolled, subtree, subs, bases:
            resp = await client.get(_materials_url(root.id))
        overlay = resp.json()["documents"][0]["overlay"]
        assert overlay["submission_status"] == "error"  # latest drives status
        assert overlay["last"] == {"score": None, "verdict": None}
        assert overlay["best"]["score"] == 70  # reviewed attempt still wins best

    async def test_soft_deleted_and_non_ready_filtered(
        self, client: AsyncClient
    ) -> None:
        """Soft-deleted + non-READY documents are dropped; child nested."""
        visible = _doc(task_type=None, filename="ok.pdf", order=0)
        gone = _doc(task_type=None, filename="gone.pdf", order=1, deleted_at=object())
        pending_doc = _doc(
            task_type=None,
            filename="ingesting.pdf",
            order=2,
            state=MaterialState.PENDING,
        )
        child = _node(title="Section 1", order=0, parent_id=uuid.uuid4())
        root = _node(documents=[visible, gone, pending_doc], children=[child])
        get_by_id, enrolled, subtree, subs, bases = _gate_ok(root, [root], [])
        with get_by_id, enrolled, subtree, subs, bases:
            resp = await client.get(_materials_url(root.id))
        body = resp.json()
        labels = [d["label"] for d in body["documents"]]
        assert labels == ["ok.pdf"]
        assert [c["title"] for c in body["children"]] == ["Section 1"]

    async def test_an_archive_awaiting_its_author_is_not_shown(
        self, client: AsyncClient
    ) -> None:
        """A code archive appears once the author confirmed its file split.

        Real documents, not mocks: all three are ``ready`` by ``state``, and
        what tells them apart is derived from ``file_roles``.
        """
        proposal = {"files": {}, "tree_digest": "d1"}
        root = _node(
            documents=[
                AuthoredDocument(
                    id=uuid.uuid4(),
                    source_type="code",
                    filename=filename,
                    order=order,
                    created_at=datetime.now(UTC),
                    material_role=MaterialRole.EDUCATIONAL.value,
                    file_roles=file_roles,
                )
                for order, (filename, file_roles) in enumerate(
                    {
                        "unconfirmed.zip": {"proposal": proposal},
                        "changed.zip": {
                            "proposal": proposal,
                            "decision": {"files": {}, "tree_digest": "d0"},
                        },
                        "confirmed.zip": {
                            "proposal": proposal,
                            "decision": {"files": {}, "tree_digest": "d1"},
                        },
                    }.items()
                )
            ]
        )
        get_by_id, enrolled, subtree, subs, bases = _gate_ok(root, [root], [])
        with get_by_id, enrolled, subtree, subs, bases:
            resp = await client.get(_materials_url(root.id))
        assert resp.status_code == 200
        assert [d["label"] for d in resp.json()["documents"]] == ["confirmed.zip"]

    async def test_derived_label_fallback(self, client: AsyncClient) -> None:
        """A document with no filename → '{source_type} #{order}'."""
        doc = _doc(task_type=None, filename=None, source_type="web", order=3)
        root = _node(documents=[doc])
        get_by_id, enrolled, subtree, subs, bases = _gate_ok(root, [root], [])
        with get_by_id, enrolled, subtree, subs, bases:
            resp = await client.get(_materials_url(root.id))
        assert resp.json()["documents"][0]["label"] == "web #3"

    async def test_no_internal_trace_leaked(self, client: AsyncClient) -> None:
        """review_result (beyond verdict) / safety / sanity never serialized."""
        task = _doc(task_type="task")
        root = _node(documents=[task])
        sub = _sub(
            authored_document_id=task.id,
            status="completed",
            score=70,
            review_result={
                "verdict": {"passed": True, "correctness": "correct"},
                "layers": ["SECRET INTERNAL TRACE"],
                "denoised_score": 70,
            },
        )
        get_by_id, enrolled, subtree, subs, bases = _gate_ok(root, [root], [sub])
        with get_by_id, enrolled, subtree, subs, bases:
            resp = await client.get(_materials_url(root.id))
        assert "SECRET INTERNAL TRACE" not in resp.text
        assert "denoised_score" not in resp.text
        assert "safety_result" not in resp.text
        assert "sanity_result" not in resp.text


class TestPortalMaterialsGate:
    async def test_unknown_root_404(self, client: AsyncClient) -> None:
        with patch.object(CourseNodeRepository, "get_by_id", return_value=None):
            resp = await client.get(_materials_url(uuid.uuid4()))
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Course not found."

    async def test_non_root_id_404(self, client: AsyncClient) -> None:
        """A non-root node id (parent_id set) → 404."""
        node = _node(parent_id=uuid.uuid4())
        with patch.object(CourseNodeRepository, "get_by_id", return_value=node):
            resp = await client.get(_materials_url(node.id))
        assert resp.status_code == 404

    async def test_foreign_tenant_404(self, client: AsyncClient) -> None:
        node = _node(tenant_id=uuid.uuid4())
        with patch.object(CourseNodeRepository, "get_by_id", return_value=node):
            resp = await client.get(_materials_url(node.id))
        assert resp.status_code == 404

    async def test_soft_deleted_root_404(self, client: AsyncClient) -> None:
        node = _node(deleted_at=object())
        with patch.object(CourseNodeRepository, "get_by_id", return_value=node):
            resp = await client.get(_materials_url(node.id))
        assert resp.status_code == 404

    async def test_not_enrolled_404(self, client: AsyncClient) -> None:
        node = _node()
        with (
            patch.object(CourseNodeRepository, "get_by_id", return_value=node),
            patch.object(
                StudentEnrollmentRepository, "is_enrolled", return_value=False
            ),
        ):
            resp = await client.get(_materials_url(node.id))
        assert resp.status_code == 404


class TestPortalTaskBaseDescriptor:
    """KD18 P5: a project task carries task_type + its active base descriptor.

    ``base = null`` (no base attached) and ``base.state != 'ready'`` (a base
    exists but is not usable) are DISTINCT states, never collapsed.
    """

    async def test_ready_base_carries_hash_and_version(
        self, client: AsyncClient
    ) -> None:
        """A READY base → state ready, snapshot_hash set (the auto-echo source)."""
        task = _doc(task_type="project", filename="proj.zip")
        root = _node(documents=[task])
        rows = [
            _base(
                authored_document_id=task.id,
                version=1,
                state="ready",
                snapshot_hash="h1",
            )
        ]
        get_by_id, enrolled, subtree, subs, bases = _gate_ok(
            root, [root], [], base_rows=rows
        )
        with get_by_id, enrolled, subtree, subs, bases:
            resp = await client.get(_materials_url(root.id))
        item = resp.json()["documents"][0]
        assert item["task_type"] == "project"
        assert item["base"] == {"version": 1, "snapshot_hash": "h1", "state": "ready"}

    async def test_active_base_is_latest_ready_over_newer_pending(
        self, client: AsyncClient
    ) -> None:
        """A newer pending v2 does not shadow the active READY v1 (echo source)."""
        task = _doc(task_type="project", filename="proj.zip")
        root = _node(documents=[task])
        rows = [
            _base(
                authored_document_id=task.id,
                version=1,
                state="ready",
                snapshot_hash="h1",
            ),
            _base(authored_document_id=task.id, version=2, state="pending"),
        ]
        get_by_id, enrolled, subtree, subs, bases = _gate_ok(
            root, [root], [], base_rows=rows
        )
        with get_by_id, enrolled, subtree, subs, bases:
            resp = await client.get(_materials_url(root.id))
        assert resp.json()["documents"][0]["base"] == {
            "version": 1,
            "snapshot_hash": "h1",
            "state": "ready",
        }

    @pytest.mark.parametrize("state", ["pending", "failed"])
    async def test_not_ready_base_blocks_with_null_hash(
        self, client: AsyncClient, state: str
    ) -> None:
        """A base with no READY version → latest state, snapshot_hash null."""
        task = _doc(task_type="project", filename="proj.zip")
        root = _node(documents=[task])
        rows = [_base(authored_document_id=task.id, version=3, state=state)]
        get_by_id, enrolled, subtree, subs, bases = _gate_ok(
            root, [root], [], base_rows=rows
        )
        with get_by_id, enrolled, subtree, subs, bases:
            resp = await client.get(_materials_url(root.id))
        assert resp.json()["documents"][0]["base"] == {
            "version": 3,
            "snapshot_hash": None,
            "state": state,
        }

    async def test_no_base_attached_is_null_not_a_state(
        self, client: AsyncClient
    ) -> None:
        """A project task with no base → base null (distinct from non-ready)."""
        task = _doc(task_type="project", filename="proj.zip")
        root = _node(documents=[task])
        get_by_id, enrolled, subtree, subs, bases = _gate_ok(root, [root], [])
        with get_by_id, enrolled, subtree, subs, bases:
            resp = await client.get(_materials_url(root.id))
        item = resp.json()["documents"][0]
        assert item["task_type"] == "project"
        assert item["base"] is None

    async def test_material_carries_null_task_type_and_base(
        self, client: AsyncClient
    ) -> None:
        """A reading material → task_type null, base null (never a base)."""
        material = _doc(task_type=None, filename="intro.pdf")
        root = _node(documents=[material])
        get_by_id, enrolled, subtree, subs, bases = _gate_ok(root, [root], [])
        with get_by_id, enrolled, subtree, subs, bases:
            resp = await client.get(_materials_url(root.id))
        item = resp.json()["documents"][0]
        assert item["task_type"] is None
        assert item["base"] is None


class TestBaseBlockHelper:
    """The pure ``_base_block`` recipe (KD18 P5), in isolation."""

    def test_no_versions_is_none(self) -> None:
        assert _base_block([]) is None

    def test_ready_only(self) -> None:
        doc_id = uuid.uuid4()
        block = _base_block(
            [
                _base(
                    authored_document_id=doc_id,
                    version=1,
                    state="ready",
                    snapshot_hash="h1",
                )
            ]
        )
        assert block is not None
        assert (block.version, block.snapshot_hash, block.state) == (1, "h1", "ready")

    def test_latest_ready_wins_over_newer_pending(self) -> None:
        doc_id = uuid.uuid4()
        block = _base_block(
            [
                _base(
                    authored_document_id=doc_id,
                    version=1,
                    state="ready",
                    snapshot_hash="h1",
                ),
                _base(authored_document_id=doc_id, version=2, state="pending"),
            ]
        )
        assert block is not None
        assert (block.version, block.snapshot_hash, block.state) == (1, "h1", "ready")

    @pytest.mark.parametrize("state", ["pending", "failed"])
    def test_non_ready_latest(self, state: str) -> None:
        doc_id = uuid.uuid4()
        block = _base_block(
            [_base(authored_document_id=doc_id, version=5, state=state)]
        )
        assert block is not None
        assert (block.version, block.snapshot_hash, block.state) == (5, None, state)


class TestMaterialLabel:
    """The author's name, the summary's, the file's, the derived one — in order."""

    @pytest.mark.parametrize(
        ("title", "summary_title", "filename", "expected"),
        [
            ("Тест до лекції 3", None, None, "Тест до лекції 3"),
            ("Моя назва", "Вступ до функцій", "lecture.pdf", "Моя назва"),
            (None, "Вступ до функцій", "lecture.pdf", "Вступ до функцій"),
            (None, " \n", "lecture.pdf", "lecture.pdf"),
            (None, None, "lecture.pdf", "lecture.pdf"),
            (None, None, None, "web #4"),
        ],
        ids=[
            "title",
            "title-over-the-rest",
            "summary-over-filename",
            "blank-summary-is-none",
            "filename",
            "derived",
        ],
    )
    def test_the_first_name_there_is(
        self,
        title: str | None,
        summary_title: str | None,
        filename: str | None,
        expected: str,
    ) -> None:
        label = material_label(
            title=title,
            summary_title=summary_title,
            filename=filename,
            source_type="web",
            order=4,
        )
        assert label == expected
