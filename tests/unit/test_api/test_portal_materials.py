"""Unit tests for the portal media route (Phase 6 T3, KD17).

``get_current_student`` is overridden to a fixed StudentContext; the gate
(material / tenant / enrollment) and S3 presigning are mocked. The live
presigned-GET (real S3 206) + real WebP addressing are covered by the
integration / live acceptance.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from course_supporter.api.app import app
from course_supporter.api.deps import (
    get_current_student,
    get_s3_client,
    get_session,
)
from course_supporter.api.routes._attachment import attachment_disposition
from course_supporter.auth.context import StudentContext
from course_supporter.models.source import MaterialRole, MaterialState
from course_supporter.storage.authored_document_repository import (
    AuthoredDocumentRepository,
)
from course_supporter.storage.course_node_repository import CourseNodeRepository
from course_supporter.storage.orm import AuthoredDocument
from course_supporter.storage.student_enrollment_repository import (
    StudentEnrollmentRepository,
)

STUB_TENANT_ID = uuid.uuid4()
STUB_STUDENT_ID = uuid.uuid4()
STUB_STUDENT = StudentContext(
    student_id=STUB_STUDENT_ID,
    tenant_id=STUB_TENANT_ID,
    login="alice",
    display_name="Alice",
)


def _mock_material(
    *,
    source_type: str,
    source_url: str = "https://example.com/x",
    slide_keys: list[str] | None = None,
    course_root_id: uuid.UUID | None = None,
    deleted_at: object | None = None,
    material_role: str = MaterialRole.EDUCATIONAL.value,
) -> MagicMock:
    material = MagicMock()
    material.source_type = source_type
    material.source_url = source_url
    material.slide_keys = slide_keys
    material.text_copy_key = None
    material.course_root_id = course_root_id or uuid.uuid4()
    material.deleted_at = deleted_at
    material.material_role = material_role
    # What the visibility rule reads beside the role: a processed document
    # with nothing waiting for its author. Real ones: ``_code_document``.
    material.state = MaterialState.READY
    material.awaiting_author = False
    return material


def _mock_root_node(tenant_id: uuid.UUID) -> MagicMock:
    node = MagicMock()
    node.id = uuid.uuid4()
    node.tenant_id = tenant_id
    return node


@pytest.fixture()
def mock_session() -> AsyncMock:
    session = AsyncMock()
    session.add = MagicMock()
    return session


@pytest.fixture()
def mock_s3() -> AsyncMock:
    s3 = AsyncMock()
    s3.generate_presigned_get_url = AsyncMock(
        side_effect=lambda key, **_: f"https://signed/{key}"
    )
    s3.extract_key = MagicMock(return_value=None)
    return s3


@pytest.fixture()
async def client(mock_session: AsyncMock, mock_s3: AsyncMock) -> AsyncClient:
    app.dependency_overrides[get_session] = lambda: mock_session
    app.dependency_overrides[get_current_student] = lambda: STUB_STUDENT
    app.dependency_overrides[get_s3_client] = lambda: mock_s3
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as ac:
        yield ac  # type: ignore[misc]
    app.dependency_overrides.clear()


def _url(material_id: uuid.UUID) -> str:
    return f"/api/v1/portal/materials/{material_id}"


def _enrolled_material(material: MagicMock) -> tuple[Any, Any, Any]:
    """Context patching the gate to resolve `material` for an enrolled student."""
    return (
        patch.object(AuthoredDocumentRepository, "get_by_id", return_value=material),
        patch.object(
            CourseNodeRepository,
            "get_by_id",
            return_value=_mock_root_node(STUB_TENANT_ID),
        ),
        patch.object(StudentEnrollmentRepository, "is_enrolled", return_value=True),
    )


class TestPortalMediaDescriptor:
    async def test_external_returns_link(
        self, client: AsyncClient, mock_s3: AsyncMock
    ) -> None:
        """YouTube/web (non-S3 source_url) → kind=external + the link, no S3."""
        material = _mock_material(
            source_type="web", source_url="https://youtu.be/abc123"
        )
        mock_s3.extract_key = MagicMock(return_value=None)
        with (
            patch.object(
                AuthoredDocumentRepository, "get_by_id", return_value=material
            ),
            patch.object(
                CourseNodeRepository,
                "get_by_id",
                return_value=_mock_root_node(STUB_TENANT_ID),
            ),
            patch.object(StudentEnrollmentRepository, "is_enrolled", return_value=True),
        ):
            resp = await client.get(_url(uuid.uuid4()))
        assert resp.status_code == 200
        body = resp.json()
        assert body == {
            "kind": "external",
            "url": "https://youtu.be/abc123",
            "slide_urls": None,
        }
        mock_s3.generate_presigned_get_url.assert_not_called()

    async def test_file_returns_presigned(
        self, client: AsyncClient, mock_s3: AsyncMock
    ) -> None:
        """Uploaded media (S3 source_url) → kind=file + a presigned-GET URL."""
        material = _mock_material(
            source_type="video",
            source_url="http://localhost:9000/bucket/tenants/t/v.mp4",
        )
        mock_s3.extract_key = MagicMock(return_value="tenants/t/v.mp4")
        get_by_id, node_by_id, enrolled = _enrolled_material(material)
        with get_by_id, node_by_id, enrolled:
            resp = await client.get(_url(uuid.uuid4()))
        assert resp.status_code == 200
        body = resp.json()
        assert body["kind"] == "file"
        assert body["url"] == "https://signed/tenants/t/v.mp4"
        assert body["slide_urls"] is None

    async def test_code_returns_attachment_disposition(
        self, client: AsyncClient, mock_s3: AsyncMock
    ) -> None:
        """R3/R7 (task-code-materials): code media is signed download-only."""
        material = _mock_material(
            source_type="code",
            source_url="http://localhost:9000/bucket/tenants/t/script.py",
        )
        material.filename = "script.py"
        mock_s3.extract_key = MagicMock(return_value="tenants/t/script.py")
        get_by_id, node_by_id, enrolled = _enrolled_material(material)
        with get_by_id, node_by_id, enrolled:
            resp = await client.get(_url(uuid.uuid4()))
        assert resp.status_code == 200
        body = resp.json()
        assert body["kind"] == "file"
        call = mock_s3.generate_presigned_get_url.await_args
        assert call.kwargs["content_disposition"] == (
            "attachment; filename=\"script.py\"; filename*=UTF-8''script.py"
        )

    async def test_code_with_a_cyrillic_name_has_an_encoded_filename(
        self, client: AsyncClient, mock_s3: AsyncMock
    ) -> None:
        """A Cyrillic name rides percent-encoded, beside its ASCII fallback."""
        material = _mock_material(
            source_type="code",
            source_url="http://localhost:9000/bucket/tenants/t/script.py",
        )
        material.filename = "завдання.py"
        mock_s3.extract_key = MagicMock(return_value="tenants/t/script.py")
        get_by_id, node_by_id, enrolled = _enrolled_material(material)
        with get_by_id, node_by_id, enrolled:
            resp = await client.get(_url(uuid.uuid4()))
        assert resp.status_code == 200
        call = mock_s3.generate_presigned_get_url.await_args
        disposition = call.kwargs["content_disposition"]
        assert (
            "filename*=UTF-8''%D0%B7%D0%B0%D0%B2%D0%B4%D0%B0%D0%BD%D0%BD%D1%8F.py"
            in disposition
        )
        assert 'filename="________.py"' in disposition

    async def test_presentation_returns_slide_urls(
        self, client: AsyncClient, mock_s3: AsyncMock
    ) -> None:
        """Presentation → kind=slides + ordered presigned-GET URLs per WebP."""
        material = _mock_material(
            source_type="presentation",
            slide_keys=["t/n/slides/d/0001.webp", "t/n/slides/d/0002.webp"],
        )
        get_by_id, node_by_id, enrolled = _enrolled_material(material)
        with get_by_id, node_by_id, enrolled:
            resp = await client.get(_url(uuid.uuid4()))
        assert resp.status_code == 200
        body = resp.json()
        assert body["kind"] == "slides"
        assert body["slide_urls"] == [
            "https://signed/t/n/slides/d/0001.webp",
            "https://signed/t/n/slides/d/0002.webp",
        ]
        assert body["url"] is None

    async def test_presentation_pre_t3_empty_slides_no_500(
        self, client: AsyncClient, mock_s3: AsyncMock
    ) -> None:
        """A presentation ingested before T3 (slide_keys NULL) → empty list."""
        material = _mock_material(source_type="presentation", slide_keys=None)
        get_by_id, node_by_id, enrolled = _enrolled_material(material)
        with get_by_id, node_by_id, enrolled:
            resp = await client.get(_url(uuid.uuid4()))
        assert resp.status_code == 200
        body = resp.json()
        assert body == {"kind": "slides", "url": None, "slide_urls": []}
        mock_s3.generate_presigned_get_url.assert_not_called()


class TestAttachmentDisposition:
    """The one download header, shared with the author's submission link."""

    @pytest.mark.parametrize(
        ("filename", "expected"),
        [
            (
                "код.py",
                'attachment; filename="___.py"; '
                "filename*=UTF-8''%D0%BA%D0%BE%D0%B4.py",
            ),
            (
                'a"b;c.py',
                "attachment; filename=\"abc.py\"; filename*=UTF-8''abc.py",
            ),
            ("", "attachment; filename=\"work\"; filename*=UTF-8''work"),
        ],
        ids=["cyrillic", "quote-and-semicolon", "empty"],
    )
    def test_the_header_of_a_name(self, filename: str, expected: str) -> None:
        assert attachment_disposition(filename, fallback="work") == expected


class TestPortalMediaGate:
    async def test_unknown_material_returns_404(self, client: AsyncClient) -> None:
        """Missing material → generic 404."""
        with patch.object(AuthoredDocumentRepository, "get_by_id", return_value=None):
            resp = await client.get(_url(uuid.uuid4()))
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Material not found."

    async def test_soft_deleted_returns_404(self, client: AsyncClient) -> None:
        """Soft-deleted material → generic 404."""
        from datetime import UTC, datetime

        material = _mock_material(source_type="video", deleted_at=datetime.now(UTC))
        with patch.object(
            AuthoredDocumentRepository, "get_by_id", return_value=material
        ):
            resp = await client.get(_url(uuid.uuid4()))
        assert resp.status_code == 404

    async def test_foreign_tenant_returns_404(self, client: AsyncClient) -> None:
        """Material in another tenant → generic 404 (no existence leak)."""
        material = _mock_material(source_type="video")
        with (
            patch.object(
                AuthoredDocumentRepository, "get_by_id", return_value=material
            ),
            patch.object(
                CourseNodeRepository,
                "get_by_id",
                return_value=_mock_root_node(uuid.uuid4()),  # other tenant
            ),
        ):
            resp = await client.get(_url(uuid.uuid4()))
        assert resp.status_code == 404

    async def test_not_enrolled_returns_404(self, client: AsyncClient) -> None:
        """Not enrolled in the material's course → generic 404."""
        material = _mock_material(source_type="video")
        with (
            patch.object(
                AuthoredDocumentRepository, "get_by_id", return_value=material
            ),
            patch.object(
                CourseNodeRepository,
                "get_by_id",
                return_value=_mock_root_node(STUB_TENANT_ID),
            ),
            patch.object(
                StudentEnrollmentRepository, "is_enrolled", return_value=False
            ),
        ):
            resp = await client.get(_url(uuid.uuid4()))
        assert resp.status_code == 404


class TestPortalMediaRoleGate:
    """Role allowlist at the detail gate (step A «чисте дерево», P1): a
    methodological material collapses into the SAME generic 404 as a material
    that does not exist — indistinguishable, no new refusal text (rule #12)."""

    async def test_methodological_returns_404_identical_to_unknown(
        self, client: AsyncClient
    ) -> None:
        """Methodological → 404 with a body byte-identical to the unknown-id 404."""
        with patch.object(AuthoredDocumentRepository, "get_by_id", return_value=None):
            unknown = await client.get(_url(uuid.uuid4()))
        assert unknown.status_code == 404

        # A methodological material that otherwise passes every gate (exists,
        # not deleted, in-tenant, enrolled) still resolves to the same 404.
        material = _mock_material(
            source_type="text", material_role=MaterialRole.METHODOLOGICAL.value
        )
        get_by_id, node_by_id, enrolled = _enrolled_material(material)
        with get_by_id, node_by_id, enrolled:
            methodological = await client.get(_url(uuid.uuid4()))
        assert methodological.status_code == 404
        assert methodological.json() == unknown.json()

    async def test_educational_control_returns_200(
        self, client: AsyncClient, mock_s3: AsyncMock
    ) -> None:
        """Control: an educational material passes the gate (200)."""
        material = _mock_material(
            source_type="web",
            source_url="https://youtu.be/abc123",
            material_role=MaterialRole.EDUCATIONAL.value,
        )
        mock_s3.extract_key = MagicMock(return_value=None)
        get_by_id, node_by_id, enrolled = _enrolled_material(material)
        with get_by_id, node_by_id, enrolled:
            resp = await client.get(_url(uuid.uuid4()))
        assert resp.status_code == 200


# A file-role proposal (№21), and an author's decision that covers it or not.
_PROPOSAL = {
    "files": {"app.py": {"role": "full", "reason": "source"}},
    "tree_digest": "d1",
    "removed": {"count": 0},
}
_COVERING_DECISION = {"files": {"app.py": "full"}, "tree_digest": "d1"}


def _code_document(**fields: Any) -> AuthoredDocument:
    """A REAL code material (not a mock): state and phase are derived on it."""
    return AuthoredDocument(
        id=uuid.uuid4(),
        course_node_id=uuid.uuid4(),
        course_root_id=uuid.uuid4(),
        source_type="code",
        source_url="http://localhost:9000/bucket/tenants/t/project.zip",
        filename="project.zip",
        material_role=MaterialRole.EDUCATIONAL.value,
        **fields,
    )


class TestPortalMediaVisibilityGate:
    """A material the course tree does not show is not handed out by its id.

    Everything but the document's own processing is in order — tenant and
    enrollment pass — so only the visibility rule can answer 404.
    """

    @pytest.mark.parametrize(
        "fields",
        [
            pytest.param({"job_id": uuid.uuid4()}, id="pending"),
            pytest.param({"error_message": "boom"}, id="error"),
            pytest.param({"file_roles": {"proposal": _PROPOSAL}}, id="awaiting_author"),
        ],
    )
    async def test_a_document_not_shown_is_404_identical_to_unknown(
        self, client: AsyncClient, mock_s3: AsyncMock, fields: dict[str, Any]
    ) -> None:
        mock_s3.extract_key = MagicMock(return_value="tenants/t/project.zip")
        get_by_id, node_by_id, enrolled = _enrolled_material(_code_document(**fields))
        with get_by_id, node_by_id, enrolled:
            resp = await client.get(_url(uuid.uuid4()))
        with patch.object(AuthoredDocumentRepository, "get_by_id", return_value=None):
            unknown = await client.get(_url(uuid.uuid4()))
        assert resp.status_code == 404
        assert resp.json() == unknown.json()
        mock_s3.generate_presigned_get_url.assert_not_called()

    async def test_an_archive_the_author_confirmed_is_handed_out(
        self, client: AsyncClient, mock_s3: AsyncMock
    ) -> None:
        """A decision that covers the proposal: the archive is downloadable."""
        mock_s3.extract_key = MagicMock(return_value="tenants/t/project.zip")
        document = _code_document(
            file_roles={"proposal": _PROPOSAL, "decision": _COVERING_DECISION}
        )
        get_by_id, node_by_id, enrolled = _enrolled_material(document)
        with get_by_id, node_by_id, enrolled:
            resp = await client.get(_url(uuid.uuid4()))
        assert resp.status_code == 200
        assert resp.json()["url"] == "https://signed/tenants/t/project.zip"


class TestPortalTextCharsetOverride:
    """Text materials are presigned with a charset-bearing Content-Type so the
    browser reads UTF-8, not a single-byte guess (mojibake). Extension-keyed,
    gated on source_type == 'text'; every other kind stays byte-identical
    (fix(storage): charset override on presigned GET for text materials)."""

    @pytest.mark.parametrize(
        ("filename", "expected"),
        [
            ("notes.txt", "text/plain; charset=utf-8"),
            ("konspekt.md", "text/plain; charset=utf-8"),
            ("readme.markdown", "text/plain; charset=utf-8"),
            ("page.html", "text/html; charset=utf-8"),
            ("page.HTM", "text/html; charset=utf-8"),
        ],
    )
    async def test_text_material_signs_charset(
        self,
        client: AsyncClient,
        mock_s3: AsyncMock,
        filename: str,
        expected: str,
    ) -> None:
        """txt/md/markdown → text/plain; html/htm → text/html (case-insensitive)."""
        material = _mock_material(
            source_type="text",
            source_url=f"http://localhost:9000/bucket/t/{filename}",
        )
        material.filename = filename
        mock_s3.extract_key = MagicMock(return_value=f"t/{filename}")
        get_by_id, node_by_id, enrolled = _enrolled_material(material)
        with get_by_id, node_by_id, enrolled:
            resp = await client.get(_url(uuid.uuid4()))
        assert resp.status_code == 200
        call = mock_s3.generate_presigned_get_url.await_args
        assert call.kwargs["response_content_type"] == expected

    async def test_text_unknown_extension_no_override(
        self, client: AsyncClient, mock_s3: AsyncMock
    ) -> None:
        """A text material with a non-mapped extension (e.g. .pdf) → no override."""
        material = _mock_material(
            source_type="text",
            source_url="http://localhost:9000/bucket/t/report.pdf",
        )
        material.filename = "report.pdf"
        mock_s3.extract_key = MagicMock(return_value="t/report.pdf")
        get_by_id, node_by_id, enrolled = _enrolled_material(material)
        with get_by_id, node_by_id, enrolled:
            resp = await client.get(_url(uuid.uuid4()))
        assert resp.status_code == 200
        call = mock_s3.generate_presigned_get_url.await_args
        assert call.kwargs["response_content_type"] is None

    async def test_text_filename_none_key_without_ext_no_override(
        self, client: AsyncClient, mock_s3: AsyncMock
    ) -> None:
        """Ratified extra case: filename=None + key without extension → None
        (the empty-extension map branch, explicitly covered)."""
        material = _mock_material(
            source_type="text",
            source_url="http://localhost:9000/bucket/t/plainname",
        )
        material.filename = None
        mock_s3.extract_key = MagicMock(return_value="t/plainname")
        get_by_id, node_by_id, enrolled = _enrolled_material(material)
        with get_by_id, node_by_id, enrolled:
            resp = await client.get(_url(uuid.uuid4()))
        assert resp.status_code == 200
        call = mock_s3.generate_presigned_get_url.await_args
        assert call.kwargs["response_content_type"] is None

    async def test_video_file_no_override(
        self, client: AsyncClient, mock_s3: AsyncMock
    ) -> None:
        """Byte-immutability: a non-text file (video) → response_content_type None."""
        material = _mock_material(
            source_type="video",
            source_url="http://localhost:9000/bucket/t/v.mp4",
        )
        material.filename = "v.mp4"
        mock_s3.extract_key = MagicMock(return_value="t/v.mp4")
        get_by_id, node_by_id, enrolled = _enrolled_material(material)
        with get_by_id, node_by_id, enrolled:
            resp = await client.get(_url(uuid.uuid4()))
        assert resp.status_code == 200
        call = mock_s3.generate_presigned_get_url.await_args
        assert call.kwargs["response_content_type"] is None

    async def test_code_no_response_content_type_kwarg(
        self, client: AsyncClient, mock_s3: AsyncMock
    ) -> None:
        """Byte-immutability: code keeps its attachment path, no charset kwarg."""
        material = _mock_material(
            source_type="code",
            source_url="http://localhost:9000/bucket/t/script.py",
        )
        material.filename = "script.py"
        mock_s3.extract_key = MagicMock(return_value="t/script.py")
        get_by_id, node_by_id, enrolled = _enrolled_material(material)
        with get_by_id, node_by_id, enrolled:
            resp = await client.get(_url(uuid.uuid4()))
        assert resp.status_code == 200
        call = mock_s3.generate_presigned_get_url.await_args
        assert "response_content_type" not in call.kwargs

    async def test_slides_no_response_content_type_kwarg(
        self, client: AsyncClient, mock_s3: AsyncMock
    ) -> None:
        """Byte-immutability: slide WebP URLs are signed with no charset kwarg."""
        material = _mock_material(
            source_type="presentation",
            slide_keys=["t/n/slides/d/0001.webp"],
        )
        get_by_id, node_by_id, enrolled = _enrolled_material(material)
        with get_by_id, node_by_id, enrolled:
            resp = await client.get(_url(uuid.uuid4()))
        assert resp.status_code == 200
        call = mock_s3.generate_presigned_get_url.await_args
        assert "response_content_type" not in call.kwargs
