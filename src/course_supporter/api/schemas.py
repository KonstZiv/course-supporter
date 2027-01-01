"""Request/response schemas for the API layer."""

from __future__ import annotations

import unicodedata
import uuid
from collections.abc import Iterable
from datetime import date, datetime
from typing import Annotated, Any, Final, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    computed_field,
    field_validator,
    model_validator,
)

from course_supporter.auth.student_passwords import MAX_PASSWORD_LENGTH
from course_supporter.billing.statement import StatementLineKind
from course_supporter.criteria_kinds import CriteriaLayer
from course_supporter.email_address import single_email_address
from course_supporter.feedback_kinds import FeedbackKind, FeedbackValue
from course_supporter.homework.criteria_edit_service import (
    CriteriaReasonCode,
    CriteriaStatus,
    SkipReason,
)
from course_supporter.homework.criteria_form import (
    MAX_CONCEPTS,
    MAX_CRITERIA,
    MAX_POINT_CHARS,
    MAX_POINTS,
    MAX_TEXT_CHARS,
    Criterion,
    CriterionEdit,
    MandatoryPoint,
    whole_work_sign,
)
from course_supporter.homework.test_completeness import IncompleteCode
from course_supporter.homework.test_explanations import ExplanationStatus
from course_supporter.homework.test_object import PublicationState
from course_supporter.homework.test_object_service import DraftCheckState
from course_supporter.homework.test_yaml import MAX_TITLE_CHARS
from course_supporter.language import (
    InvalidLanguageError,
    LanguageEntry,
    LanguageNotAllowedError,
    normalize_and_validate,
)
from course_supporter.models.review_structure import ReplyKind, ReviewStructureV1
from course_supporter.models.source import (
    AssignmentType,
    MaterialPurpose,
    MaterialRole,
    SourceType,
)
from course_supporter.normalizer import Manifest
from course_supporter.open_courses.source_tag import (
    SOURCE_TAG_PATTERN,
    parse_source_tag,
)
from course_supporter.remark_kinds import CommentAuthor, CommentKind
from course_supporter.storage.course_node_repository import SummaryStatus

# --- Material Tree Nodes ---


def _validate_language(raw: str) -> str:
    """Pydantic-compatible wrapper around ``normalize_and_validate``.

    Turns the helper's typed exceptions into ``ValueError`` so FastAPI
    renders them as 422 with the helper's message.
    """
    try:
        return normalize_and_validate(raw)
    except (InvalidLanguageError, LanguageNotAllowedError) as exc:
        raise ValueError(str(exc)) from exc


def _validate_optional_language(raw: str | None) -> str | None:
    """Same validation for an optional form field; blank means "not given".

    A submission form sends an empty string when the field is left alone,
    and an empty string is not a bad language -- it is no language.
    """
    if raw is None or not raw.strip():
        return None
    return _validate_language(raw)


#: An optional language on a form: validated at the door and stored as
#: 639-3, so a typo is answered with 422 instead of travelling into a
#: prompt verbatim and letting the model decide what ``xx`` means.
OptionalLanguageForm = Annotated[
    str | None, AfterValidator(_validate_optional_language)
]


class RootNodeCreateRequest(BaseModel):
    """Request body for creating a root node (= course).

    ``default_language`` is **required** for root nodes (Task 2.4.13:
    course language is the entry-gate for Pass 2a language pinning).
    Accepts any standard language description — 639-1 (``"uk"``), 639-3
    (``"ukr"``), or English name (``"Ukrainian"``) — and stores it as
    canonical 639-3 after validation against ``config/languages.yaml``.

    Example::

        {
            "title": "Python for Beginners",
            "description": "Foundational Python course",
            "default_language": "uk"
        }
    """

    title: str = Field(
        ...,
        min_length=1,
        max_length=500,
        description="Node title displayed in the material tree.",
        examples=["Python for Beginners"],
    )
    description: str | None = Field(
        default=None,
        max_length=5000,
        description="Optional detailed description of the node's purpose.",
        examples=["Foundational Python course."],
    )
    default_language: str = Field(
        ...,
        description=(
            "Required language of instruction. Accepts ISO 639-1 / 639-3 / "
            "English name; stored as canonical ISO 639-3. Must be in the "
            "whitelist served by ``GET /api/v1/config/languages``."
        ),
        examples=["uk", "ukr", "Ukrainian"],
    )

    @field_validator("default_language")
    @classmethod
    def _check_language(cls, raw: str) -> str:
        return _validate_language(raw)


class ChildNodeCreateRequest(BaseModel):
    """Request body for creating a non-root (child) node.

    ``default_language`` is optional on children — language inheritance
    is resolved at ingestion time against the root, and any value set on
    a child is currently unused by the pipeline (KD-2.4-13 §1). Kept
    here for forward-compat in case cascade overrides land later.

    Example::

        {"title": "Module 1: Intro"}
    """

    title: str = Field(
        ...,
        min_length=1,
        max_length=500,
        description="Node title displayed in the material tree.",
        examples=["Module 1: Introduction"],
    )
    description: str | None = Field(
        default=None,
        max_length=5000,
        description="Optional detailed description of the node's purpose.",
        examples=["Overview of the foundational concepts covered in this module."],
    )
    default_language: str | None = Field(
        default=None,
        description=(
            "Optional language override for this subtree. Stored as canonical "
            "ISO 639-3 when set. Pipeline currently reads only the root "
            "language; child overrides are forward-compat metadata."
        ),
        examples=["uk", "ukr"],
    )

    @field_validator("default_language")
    @classmethod
    def _check_language(cls, raw: str | None) -> str | None:
        if raw is None:
            return None
        return _validate_language(raw)


class NodeUpdateRequest(BaseModel):
    """Request body for updating a material tree node.

    All fields are optional — only provided fields are updated.
    To clear the description, send ``"description": null`` explicitly.

    ``default_language`` membership against ``config/languages.yaml`` is
    enforced here when present; the route additionally rejects
    set-to-null on a *root* node (HTTP 422) so the CHECK constraint
    ``course_nodes_root_language_required`` never has to fire as a 500.

    Example::

        {"title": "Updated Title"}
    """

    title: str | None = Field(
        default=None,
        min_length=1,
        max_length=500,
        description="New title for the node. Omit to keep unchanged.",
        examples=["Updated Module Title"],
    )
    description: str | None = Field(
        default=None,
        max_length=5000,
        description=(
            "New description. Send ``null`` to clear, omit to keep unchanged. "
            "Note: distinguishing 'omit' from ``null`` requires checking "
            "``model_fields_set``."
        ),
    )
    default_language: str | None = Field(
        default=None,
        description=(
            "New default language for this subtree (any standard form; stored "
            "as canonical ISO 639-3). Send ``null`` to clear (children only — "
            "root rejects null with 422). Setting it is a pure DB write; does "
            "NOT trigger re-ingestion of existing materials."
        ),
        examples=["uk", "ukr"],
    )

    @field_validator("default_language")
    @classmethod
    def _check_language(cls, raw: str | None) -> str | None:
        if raw is None:
            return None
        return _validate_language(raw)


class AllowedLanguagesResponse(BaseModel):
    """Response shape for ``GET /api/v1/config/languages``.

    Returns the project-wide course-language whitelist (canonical ISO 639-3
    codes enriched with English names from ``iso639`` and native names from
    ``config/language_names.yaml``). UI consumes this as the single source of
    truth for the language selector — no hardcoded list on the client.
    """

    items: list[LanguageEntry] = Field(
        description="Allowed languages — canonical 639-3 + display names."
    )
    total: int = Field(
        description="Convenience count of ``items`` (always equals ``len(items)``)."
    )


class SubmissionPolicyEntry(BaseModel):
    """What the submission door accepts for one kind of assignment.

    Three facts, one per gate the server actually runs, in the order a
    submission meets them: the extension allowlist
    (``validate_homework_file``), the size cap the route resolves from the
    task kind, and — for a project — the archive-only rule that
    ``project_preflight`` enforces afterwards.

    ``accept`` is the same list for every kind because the extension check
    IS task-agnostic on the server; a project narrows it further through
    ``archive_only`` rather than through a shorter list. Two fields for two
    gates keeps the client's picture identical to the server's, instead of
    pre-baking one gate into the other and hiding which door refused.
    """

    max_bytes: int = Field(
        description="Upload cap in bytes, exactly as the server checks it "
        "(no rounding to MB — the door compares bytes)."
    )
    accept: list[str] = Field(
        description="Allowed extensions, dot-prefixed and sorted — the form "
        "of the HTML ``accept`` attribute."
    )
    archive_only: bool = Field(
        description="Whether a submission must be an archive of the whole "
        "project; a loose file is refused with ``ARCHIVE_ONLY``."
    )
    max_member_bytes: int = Field(
        description="Cap in bytes of one file inside an archive, unpacked: an "
        "archive with a larger one is refused whole. Files the server passes "
        "over (in ``node_modules``, ``.venv`` and the like) are not measured."
    )


class SubmissionPolicyResponse(BaseModel):
    """Response shape for ``GET /api/v1/portal/submission-policy``.

    One entry per value of :class:`AssignmentType` — all four, not the two
    the server branches on. The server's own rule is binary (project vs
    everything else), but the portal holds the raw ``task_type`` of the
    document it is rendering, so a table keyed on the two it happens to
    branch on would leave a ``test`` or ``short_task`` assignment without a
    row and push a "not project → task" rule back onto the client. That
    rule is a copy of server logic on the far side of the repository
    boundary, which is the whole of ``DD-SP-V``.

    The three non-project kinds therefore carry identical numbers on
    purpose: the duplication is in the wire format, where it costs nothing,
    instead of in a client that has to know why.
    """

    policies: dict[AssignmentType, SubmissionPolicyEntry] = Field(
        description="Submission policy by assignment kind; every value of "
        "``AssignmentType`` is present."
    )


class NodeMoveRequest(BaseModel):
    """Request body for moving a node within its course tree.

    Move a node to a new parent within the same course. Moving to
    the tree root (``parent_id: null``) and moving a course root are
    rejected with 422. Cycle detection is enforced server-side.

    Example::

        {"parent_id": "019c707f-73b8-7b53-ba02-0e7be1c89189"}
    """

    parent_id: uuid.UUID | None = Field(
        ...,
        description=(
            "Target parent node ID within the same course. "
            "``null`` is rejected with 422 (moving to root is not allowed)."
        ),
    )


class NodeReorderRequest(BaseModel):
    """Request body for reordering a node among its siblings.

    Siblings are automatically renumbered (0-based) after the operation.

    Example::

        {"order": 2}
    """

    order: int = Field(
        ...,
        ge=0,
        description=(
            "Desired 0-based position among siblings. "
            "Values exceeding the maximum are clamped automatically."
        ),
        examples=[0, 2],
    )


class DocumentReorderRequest(BaseModel):
    """Request body for reordering a material among those of its node.

    The node's materials are renumbered (0-based) after the operation.
    """

    order: int = Field(
        ge=0,
        description=(
            "Desired 0-based position among the node's materials that are not "
            "deleted, whatever their role or state. A value past the end means "
            "the last position."
        ),
        examples=[0, 2],
    )


class NodeResponse(BaseModel):
    """Response schema for a single material tree node.

    Returned by create, update, move, and reorder operations.
    Does not include nested children — use ``NodeTreeResponse``
    for the full tree.
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID = Field(description="Unique node identifier (UUIDv7).")
    tenant_id: uuid.UUID = Field(description="Tenant this node belongs to.")
    parent_id: uuid.UUID | None = Field(
        default=None,
        description="Parent node ID, or ``null`` for root nodes.",
        validation_alias="parent_id",
    )
    title: str = Field(description="Node title.")
    description: str | None = Field(description="Optional node description.")
    default_language: str | None = Field(
        default=None,
        description=(
            "Canonical ISO 639-3 language for materials under this subtree. "
            "Root nodes (``parent_id`` is null) are guaranteed non-null by "
            "the ``course_nodes_root_language_required`` CHECK constraint; "
            "child nodes may be null (inheritance is resolved at ingestion "
            "from the root, not stored)."
        ),
    )
    order: int = Field(description="0-based position among siblings.")
    content_hash: str | None = Field(
        description="Merkle hash of this node's content. ``null`` if not computed."
    )
    children_count: int = Field(
        default=0,
        description="Number of direct child nodes.",
    )
    authored_documents_count: int = Field(
        default=0,
        description="Number of authored documents attached to this node.",
    )
    created_at: datetime = Field(description="When this node was created.")
    updated_at: datetime = Field(description="When this node was last modified.")


class NodeTreeResponse(BaseModel):
    """Recursive tree node with nested children.

    Returned by ``GET /nodes/{node_id}/tree``. Each node
    contains its children, forming a full tree structure.
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID = Field(description="Unique node identifier (UUIDv7).")
    tenant_id: uuid.UUID = Field(description="Tenant this node belongs to.")
    parent_id: uuid.UUID | None = Field(
        description="Parent node ID, or ``null`` for root nodes."
    )
    title: str = Field(description="Node title.")
    description: str | None = Field(description="Optional node description.")
    order: int = Field(description="0-based position among siblings.")
    content_hash: str | None = Field(
        description="Merkle hash of this node's content. ``null`` if not computed."
    )
    children: list[NodeTreeResponse] = Field(
        default_factory=list,
        description="Child nodes, recursively nested. Empty list for leaf nodes.",
    )
    created_at: datetime = Field(description="When this node was created.")
    updated_at: datetime = Field(description="When this node was last modified.")


class NodeListResponse(BaseModel):
    """Paginated list of root nodes (courses).

    Root nodes (parent_id IS NULL) serve as top-level entities.
    """

    items: list[NodeResponse] = Field(description="Root nodes for the current page.")
    total: int = Field(description="Total number of root nodes (across all pages).")
    limit: int = Field(description="Maximum items per page (as requested).")
    offset: int = Field(description="Number of items skipped (as requested).")


# --- Authored Documents ---


class AuthoredDocumentSummaryResponse(BaseModel):
    """Compact authored document within the tree detail.

    A lighter version of ``AuthoredDocumentResponse`` omitting
    ``job_id`` and ``updated_at`` to keep the tree
    payload concise. Includes the derived ``state`` field.
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID = Field(description="Unique entry identifier (UUIDv7).")
    source_type: str = Field(
        description="Material type: ``video``, ``presentation``, ``text``, or ``web``."
    )
    material_role: str = Field(
        description="Role: ``educational`` or ``methodological``."
    )
    task_type: AssignmentType | None = Field(
        default=None,
        description=(
            "Assignment type if this material is a concrete task. "
            "``null`` for regular (non-task) materials."
        ),
    )
    purpose: MaterialPurpose | None = Field(
        default=None,
        description="What the material is for in its section, as its author set it; "
        "``null`` when they did not say.",
    )
    source_url: str = Field(description="URL or S3 path to the raw material.")
    filename: str | None = Field(description="Original filename, if available.")
    title: str | None = Field(
        default=None,
        description="The name the author gave the material; ``null`` when they "
        "gave none, and it is called by ``summary_title``, else its filename.",
    )
    summary_title: str | None = Field(
        default=None,
        description="The automatic name: the title of the active summary; "
        "``null`` without one.",
    )
    summary_description: str | None = Field(
        default=None,
        description="The active summary's description; ``null`` without one.",
    )
    order: int = Field(description="0-based position among sibling materials.")
    state: str = Field(
        description=("Derived lifecycle state: ``pending``, ``ready``, or ``error``."),
    )
    processing_phase: str = Field(
        description=(
            "External processing phase (L3, root cause #2): ``queued`` "
            "(standing in the queue, no worker has taken it), ``processing`` "
            "(a worker is processing it), ``awaiting_author`` (№21: prep "
            "produced a file-role proposal the author has not yet confirmed), "
            "``ready``, or ``error``. Splits the in-flight ``pending`` state "
            "into ``queued`` vs ``processing``; the terminal values "
            "(``ready`` / ``error``) mirror ``state`` verbatim. Never null/empty."
        ),
    )
    error_message: str | None = Field(
        description="Error from the last failed processing attempt, if any."
    )
    error_category: str | None = Field(
        default=None,
        description="Structural async-error code (F4), if categorised.",
    )
    test_state: PublicationState | None = Field(
        default=None,
        description=(
            "Publication state of a test written in the system "
            "(``source_type`` ``test_object``): ``draft`` (never published), "
            "``published`` (the draft equals the latest version), ``changed`` "
            "(published, and the draft differs from the latest version — by "
            "the full digest, so a pass-mark edit alone counts; the rule of "
            "the draft's ``unpublished_changes``). ``null`` for any other "
            "document. Computed for the whole tree in one batch query."
        ),
    )
    created_at: datetime = Field(description="When this entry was created.")


class NodeWithDocumentsResponse(BaseModel):
    """Recursive tree node with attached materials.

    Used in tree detail to provide the full hierarchical view
    including materials at each level.
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID = Field(description="Unique node identifier (UUIDv7).")
    title: str = Field(description="Node title.")
    description: str | None = Field(description="Optional node description.")
    default_language: str | None = Field(
        default=None,
        description=(
            "Canonical ISO 639-3 language for materials under this subtree. "
            "Root nodes (``parent_id`` is null) are guaranteed non-null by "
            "the ``course_nodes_root_language_required`` CHECK constraint; "
            "child nodes may be null (inheritance is resolved at ingestion "
            "from the root, not stored)."
        ),
    )
    order: int = Field(description="0-based position among siblings.")
    content_hash: str | None = Field(
        description="Merkle hash of this node's content. ``null`` if not computed."
    )
    summary_status: SummaryStatus = Field(
        default="none",
        description=(
            "Methodist summary badge state (Task 3.2.5b): ``none`` (no "
            "summary generated), ``draft`` (generated, not yet approved), "
            "``approved`` (author-approved). Computed per-node in the "
            "tree-feed — orthogonal to ``materials_changed``."
        ),
    )
    materials_changed: bool = Field(
        default=False,
        description=(
            "Axis-1 staleness ONLY: the node's materials changed after the "
            "summary was generated (``Raw.source_content_hash`` differs from "
            "the live ``CourseNode.content_hash``). NOT the generate-route's "
            'two-axis ``uncovered_stale`` — the label is "materials changed", '
            'not "needs regeneration". Independent of ``summary_status`` (an '
            "approved node can still be ``materials_changed``)."
        ),
    )
    authored_documents: list[AuthoredDocumentSummaryResponse] = Field(
        default_factory=list,
        description="Authored documents attached directly to this node.",
        validation_alias="documents",
    )
    children: list[NodeWithDocumentsResponse] = Field(
        default_factory=list,
        description="Child nodes, recursively nested.",
    )
    created_at: datetime = Field(description="When this node was created.")
    updated_at: datetime = Field(description="When this node was last modified.")


_TITLE_INPUT_CHARS: Final = 4 * MAX_TITLE_CHARS
"""How long a title may arrive: no letter decomposes into more than four characters.

Only keeps an oversized text from being normalized; the limit of the name
itself is ``MAX_TITLE_CHARS``, once in NFC.
"""

_INVISIBLE_CATEGORIES: Final = frozenset({"Cf", "Zs", "Zl", "Zp"})
"""Unicode categories without a glyph: format characters and the separators."""


def _a_name_to_read(title: str) -> str:
    """Refuse a title with nothing to see in it, or too long once in NFC.

    The title is stored in NFC (the route's text screen returns it so), where a
    name typed in decomposed letters is shorter, and a few characters longer.
    """
    if all(unicodedata.category(char) in _INVISIBLE_CATEGORIES for char in title):
        msg = "title has no visible character"
        raise ValueError(msg)
    stored = len(unicodedata.normalize("NFC", title))
    if stored > MAX_TITLE_CHARS:
        msg = f"title has {stored} characters; at most {MAX_TITLE_CHARS}"
        raise ValueError(msg)
    return title


class AuthoredDocumentUpdateRequest(BaseModel):
    """Request body for PATCH /documents/{document_id}.

    All fields are optional — only fields present in the request body
    are updated. Field presence is detected via ``model_fields_set``.
    Passing ``task_type: null`` explicitly clears the task flag, passing
    ``title: null`` drops the author's name, passing ``purpose: null`` takes
    the purpose off.
    """

    material_role: MaterialRole | None = Field(
        default=None,
        description="New role: ``educational`` or ``methodological``.",
    )
    task_type: AssignmentType | None = Field(
        default=None,
        description=(
            "Assignment taxonomy tier. Pass ``null`` to clear. "
            "Omit the field to keep the current value."
        ),
    )
    title: (
        Annotated[
            str,
            # A name is one line, and Postgres holds no NUL in a text.
            StringConstraints(
                strip_whitespace=True,
                min_length=1,
                max_length=_TITLE_INPUT_CHARS,
                pattern=r"^[^\x00\n\r\u2028\u2029]*$",
            ),
            AfterValidator(_a_name_to_read),
        ]
        | None
    ) = Field(
        default=None,
        description=(
            "The author's name for the material: one line of 1-200 characters "
            "once the edges are trimmed and the text is in NFC, a visible one "
            "among them. Pass ``null`` to go back to the automatic name "
            "(``summary_title``). Omit the field to keep the current value."
        ),
    )
    purpose: MaterialPurpose | None = Field(
        default=None,
        description=(
            "What the material is for in its section: a code the portal puts "
            "into words. Any material takes any code. Pass ``null`` to take it "
            "off. Omit the field to keep the current value."
        ),
    )


FileRoleToken = Literal["full", "auxiliary", "structure_only"]


class FileRolesDecisionRequest(BaseModel):
    """№21 confirm-screen payload — the author's per-file role decision.

    ``files`` must assign a role to EVERY proposal file and no others (the UI
    expands folder gestures to per-file states; decision 3 / decision 4). Role
    tokens are the three of decision 2 — ``auxiliary`` is legal (author-chosen).
    """

    files: dict[str, FileRoleToken] = Field(
        description=(
            "Per-file role decision. Keys MUST exactly cover the current "
            "``proposal.files`` — a missing or extra path is a 422. Values: "
            "``full`` | ``auxiliary`` | ``structure_only``."
        ),
    )
    tree_digest: str = Field(
        description=(
            "The ``proposal.tree_digest`` being confirmed against. Must equal "
            "the current proposal's digest, else the file tree changed and the "
            "confirmation is stale (409 ``file_roles_stale``)."
        ),
    )


class AuthoredDocumentResponse(BaseModel):
    """Response schema for a single authored document."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID = Field(description="Unique entry identifier (UUIDv7).")
    course_node_id: uuid.UUID = Field(
        description="Parent node this material belongs to."
    )
    course_root_id: uuid.UUID = Field(
        description=(
            "Root CourseNode of the course this document's node belongs to "
            "(KD-delta denormalised root). Projection of the already-stored "
            "``AuthoredDocument.course_root_id`` — a NOT NULL column resolved by "
            "a parent walk at creation, so this is always present (never null); "
            "no migration, no read-time resolution. Equals ``course_node_id`` "
            "when the document sits on a root node."
        ),
    )
    source_type: str = Field(
        description="Material type: ``video``, ``presentation``, ``text``, or ``web``."
    )
    material_role: str = Field(
        description="Role: ``educational`` or ``methodological``."
    )
    task_type: AssignmentType | None = Field(
        default=None,
        description=(
            "Assignment type if this material is a concrete task, else ``null``."
        ),
    )
    purpose: MaterialPurpose | None = Field(
        default=None,
        description="What the material is for in its section, as its author set it; "
        "``null`` when they did not say.",
    )
    source_url: str = Field(description="URL or S3 path to the raw material.")
    filename: str | None = Field(description="Original filename, if available.")
    title: str | None = Field(
        default=None,
        description="The name the author gave the material; ``null`` when they "
        "gave none, and it is called by ``summary_title``, else its filename.",
    )
    summary_title: str | None = Field(
        default=None,
        description="The automatic name: the title of the active summary; "
        "``null`` without one.",
    )
    summary_description: str | None = Field(
        default=None,
        description="The active summary's description; ``null`` without one.",
    )
    language: str | None = Field(
        default=None,
        description=(
            "Canonical ISO 639-3 language. ``null`` when unset and not yet "
            "auto-detected."
        ),
    )
    order: int = Field(description="0-based position among sibling materials.")
    state: str = Field(
        description=("Derived lifecycle state: ``pending``, ``ready``, or ``error``."),
    )
    processing_phase: str = Field(
        description=(
            "External processing phase (L3, root cause #2): ``queued`` "
            "(standing in the queue, no worker has taken it), ``processing`` "
            "(a worker is processing it), ``awaiting_author`` (№21: prep "
            "produced a file-role proposal the author has not yet confirmed), "
            "``ready``, or ``error``. Splits the in-flight ``pending`` state "
            "into ``queued`` vs ``processing``; the terminal values "
            "(``ready`` / ``error``) mirror ``state`` verbatim. Never null/empty."
        ),
    )
    error_message: str | None = Field(
        description="Error message from the last failed processing attempt, if any."
    )
    error_category: str | None = Field(
        default=None,
        description="Structural async-error code (F4), if categorised.",
    )
    job_id: uuid.UUID | None = Field(
        description="Job ID currently processing this material, or ``null``."
    )
    file_roles: dict[str, Any] | None = Field(
        default=None,
        description=(
            "№21 author file-role markup — the full ``{proposal, decision}`` "
            "JSONB (proposal written by the DOCUMENT_PREPARATION job; decision "
            "by the confirm endpoint). ``null`` until prep has run. The confirm "
            "screen reads this whole object."
        ),
    )
    created_at: datetime = Field(description="When this entry was created.")
    updated_at: datetime = Field(description="When this entry was last modified.")


class DocumentStructureEntry(BaseModel):
    """One file of a code material that did not reach the model whole.

    ``reason`` is the bare ``CodeStructureReason`` token — the key the
    interface phrases from. ``detail`` is the half the token cannot carry
    (which directory, which pattern, which lockfile), and it is usually the
    part the author actually recognises: ``vendored_dir`` says little,
    ``vendored_dir`` + ``node_modules`` says everything.

    ``entries`` is how many raw files the row stands for. A denylist
    directory is collapsed to one row, so ``__MACOSX/`` with five files in
    it would otherwise read as a single skipped file. ``None`` where the
    concept does not apply — a description-only row is always one file.
    """

    path: str = Field(description="Path inside the archive.")
    size: int = Field(description="Size in bytes, as the archive declared it.")
    reason: str = Field(
        description="Bare ``CodeStructureReason`` token (``vendored_dir``, "
        "``lockfile``, ``charset_violation``, …)."
    )
    detail: str | None = Field(
        default=None,
        description="What the token cannot say by itself — the matched "
        "directory, pattern or filename. Null when the path already carries it.",
    )
    entries: int | None = Field(
        default=None,
        description="Raw files this row stands for (a collapsed denylist "
        "directory counts them all). Null when the row is one file.",
    )


class DocumentStructureResponse(BaseModel):
    """What a code material's processing left out, and why (step Г2 §1.3).

    Two lists, because they are two different events and the author acts on
    them differently: ``excluded`` was not read at all, ``description_only``
    was named to the model as structure but its contents were not sent.

    Files that WERE read are deliberately absent: this surface answers "what
    did I lose", and the per-file role markup the author confirmed is already
    served by ``file_roles`` on the document itself. Roles are absent for the
    same reason — an excluded row has none (nothing can be restored from it).

    Both lists empty is a real answer: the whole project was read.
    """

    excluded: list[DocumentStructureEntry] = Field(
        default_factory=list,
        description="Files whose contents never reached the model.",
    )
    description_only: list[DocumentStructureEntry] = Field(
        default_factory=list,
        description="Files named to the model as structure, contents not sent.",
    )


class ProcessingEstimate(BaseModel):
    """Informational ingestion queue-wait hint (DD-3.3c-I-B).

    Returned on successful intake so the client can set expectations: the
    single serial worker drains the queue slowly on modest hardware. Both
    values are operator-tuned settings (``intake_hint_*``). The UI localizes
    the surrounding copy; this carries only the numbers.
    """

    max_hours: float = Field(
        description="Upper-bound processing time before the document is ready, hours."
    )
    check_after_hours: float = Field(
        description="Suggested delay before re-checking job status, hours."
    )


class AuthoredDocumentCreateResponse(BaseModel):
    """Response for authored document creation.

    Extends the base response with ``job_id`` — the ID of the
    ingestion job that was auto-enqueued.
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID = Field(description="Unique entry identifier (UUIDv7).")
    course_node_id: uuid.UUID = Field(
        description="Parent node this material belongs to."
    )
    source_type: str = Field(
        description="Material type: ``video``, ``presentation``, ``text``, or ``web``."
    )
    material_role: str = Field(
        description="Role: ``educational`` or ``methodological``."
    )
    task_type: AssignmentType | None = Field(
        default=None,
        description=(
            "Assignment type if this material is a concrete task, else ``null``."
        ),
    )
    purpose: MaterialPurpose | None = Field(
        default=None,
        description="What the material is for in its section, as its author set it; "
        "``null`` when they did not say.",
    )
    source_url: str = Field(description="URL or S3 path to the raw material.")
    filename: str | None = Field(description="Original filename, if available.")
    title: str | None = Field(
        default=None,
        description="The name the author gave the material; ``null`` when they "
        "gave none.",
    )
    language: str | None = Field(
        default=None,
        description=(
            "Canonical ISO 639-3 language. ``null`` when unset and not yet "
            "auto-detected."
        ),
    )
    order: int = Field(description="0-based position among sibling materials.")
    state: str = Field(description="Derived lifecycle state (will be ``pending``).")
    processing_phase: str = Field(
        default="queued",
        description=(
            "External processing phase (L3, root cause #2): on create/confirm/"
            "retry this is ``queued`` (the ingestion job was just enqueued and "
            "no worker has taken it). Full vocabulary elsewhere: ``queued`` | "
            "``processing`` | ``awaiting_author`` | ``ready`` | ``error``. "
            "Never null/empty."
        ),
    )
    job_id: uuid.UUID | None = Field(
        default=None,
        description="ID of the auto-enqueued ingestion job for progress tracking.",
    )
    warnings: list[str] = Field(
        default_factory=list,
        description="Non-fatal warnings (e.g. unverified platform).",
    )
    processing_estimate: ProcessingEstimate | None = Field(
        default=None,
        description=(
            "Informational queue-wait hint (DD-3.3c-I-B); ``null`` until the "
            "route attaches it on successful intake."
        ),
    )
    created_at: datetime = Field(description="When this entry was created.")


# --- Homework ---


class HomeworkSubmitResponse(BaseModel):
    """Response for POST /homework/submit and POST /homework/submit-test (202)."""

    submission_id: uuid.UUID = Field(
        description="Unique ID of the created homework submission."
    )
    student_id: uuid.UUID = Field(
        description="Student record ID (created or existing)."
    )
    status: str = Field(description="Initial status: ``received``.")
    job_id: uuid.UUID | None = Field(
        default=None,
        description="Background job ID for tracking processing progress. For a "
        "cached duplicate, the job of the submission returned.",
    )
    duplicate: bool = Field(
        default=False,
        description="True if this is a cached result from a "
        "prior identical submission.",
    )


class TenantWebhookResponse(BaseModel):
    """Response for PATCH /tenant/webhook."""

    webhook_url: str | None = Field(
        description="Current default webhook URL for the tenant. None if cleared.",
    )


# --- Jobs ---


class JobResponse(BaseModel):
    """Response for GET /jobs/{job_id}."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    job_type: str
    priority: str
    status: str
    tenant_id: uuid.UUID | None
    course_node_id: uuid.UUID | None
    arq_job_id: str | None
    current_stage: str | None = None
    stage_progress: dict[str, Any] | None = None
    result_data: dict[str, Any] | None = None
    error_message: str | None
    error_category: str | None = None
    queued_at: datetime
    started_at: datetime | None
    completed_at: datetime | None


# --- Author work-list (step A) ---


class JobListItemResponse(BaseModel):
    """One row of the author work-list (door 1); also the ``last_job`` of a
    history row (door 2). Fields resolve server-side over one query (step A §4)."""

    id: uuid.UUID
    job_type: str
    job_state: str = Field(
        description=(
            "Work-state token (step A §3): ``queued`` | ``processing`` | "
            "``ready`` | ``error`` | ``cancelled`` | ``obsolete``. Derived purely "
            "from Job.status — NOT the material phase (a job row never carries "
            "``awaiting_author``)."
        )
    )
    queued_at: datetime
    started_at: datetime | None = Field(
        description=(
            "Worker-pickup time; NULL for work terminated straight from the "
            "queue (never ran)."
        )
    )
    completed_at: datetime | None
    subject_type: str | None
    subject_id: uuid.UUID | None
    material_id: uuid.UUID | None = Field(
        description="Resolved material anchor; NULL for node-summary work."
    )
    display_name: str | None = Field(
        description=(
            "Material label as stored — a scrubbed marker for a deleted source; "
            "the server neither invents nor hides it."
        )
    )
    display_deleted: bool = Field(
        description="Whether the label's source material is soft-deleted."
    )
    display_deleted_at: datetime | None = Field(
        description=(
            "Machine deletion moment from the source's ``deleted_at``; NULL when live."
        )
    )
    material_source_type: str | None = Field(
        description="Source type (document work only), for the deleted marker."
    )
    base_version: int | None = Field(
        description="Base-archive version (base-normalize work only)."
    )
    current_stage: str | None = None
    stage_progress: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Per-job-type progress checkpoint as stored; shape not normalised "
            "here (a later step consumes it)."
        ),
    )


class JobListResponse(BaseModel):
    """Door 1 — a flat page of author work."""

    items: list[JobListItemResponse]
    total: int
    limit: int
    offset: int


class MaterialHistoryItemResponse(BaseModel):
    """Door 2 — one material with its work history (grouped server-side)."""

    material_id: uuid.UUID
    display_name: str | None
    material_deleted: bool
    material_deleted_at: datetime | None
    material_source_type: str | None
    processing_phase: str | None = Field(
        description=(
            "The material's real processing phase; NULL when the material is "
            "deleted (a deleted material is a marker, not a phase)."
        )
    )
    last_job: JobListItemResponse
    jobs_count: int = Field(
        description=(
            "Count of work over this material (from the same list — no separate "
            "computed number)."
        )
    )


class MaterialHistoryResponse(BaseModel):
    """Door 2 — a page of materials with their history."""

    items: list[MaterialHistoryItemResponse]
    total: int
    limit: int
    offset: int


# --- Presigned Upload ---


class PresignedUrlRequest(BaseModel):
    """Request body for POST /nodes/{node_id}/documents/upload-url."""

    filename: str = Field(
        min_length=1,
        max_length=500,
        description="Original filename (used for S3 key and extension validation).",
    )
    content_type: str = Field(
        min_length=1,
        max_length=200,
        description="MIME type of the file to upload.",
    )
    source_type: SourceType = Field(
        description="Material type (video, presentation, text, web, audio, code, "
        "data).",
    )
    size_bytes: int | None = Field(
        default=None,
        ge=1,
        description="File size in bytes (optional, for pre-validation).",
    )


class PresignedUrlResponse(BaseModel):
    """Response for POST /nodes/{node_id}/documents/upload-url."""

    upload_url: str = Field(description="Presigned PUT URL for direct S3 upload.")
    key: str = Field(description="S3 object key to use in confirm-upload.")
    expires_in: int = Field(description="URL validity in seconds.")


class ReferenceKeyUpdateRequest(BaseModel):
    """Body of PUT /documents/{id}/reference/override (mentor-rebuild task 06).

    The author's key, whole. There is no partial form on purpose (ratified
    2026-09-19): a key is answered as a set, and a patch would leave states
    where half the questions answer an older version of the test.
    """

    model_config = ConfigDict(extra="forbid")

    answers: dict[str, list[str]] = Field(
        min_length=1,
        description=(
            "The author's answers: question number → the option labels that "
            "are right. A set of labels, not one label — how a multi-label "
            "question scores is task 07's business, but the shape must not "
            "need a migration then."
        ),
    )
    author_explanations: dict[str, str] | None = Field(
        default=None,
        description=(
            "The author's own explanations for individual questions. Outside "
            "the generation key: editing one does not buy a fresh generation."
        ),
    )
    pass_threshold: int | None = Field(
        default=None,
        ge=1,
        le=100,
        description=(
            "The pass mark: the percentage of questions a student must answer "
            "right for the test to count as passed (task 07). Replaced with the "
            "rest of the key, so a request without it clears it — and a review "
            "then states the score and no verdict. Outside the generation key: "
            "changing it buys no generation."
        ),
    )

    @field_validator("answers")
    @classmethod
    def _labels_are_present(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        """Every question carries at least one non-blank label.

        A question mapped to ``[]`` or to ``[""]`` passes the type and answers
        nothing; the database CHECK only refuses a wholly empty key, so this is
        the guard for the per-question case.
        """
        for number, labels in value.items():
            if not labels or any(not label.strip() for label in labels):
                msg = f"question {number} has no answer"
                raise ValueError(msg)
        return value


class ReferenceViewResponse(BaseModel):
    """What the author sees about a task's reference (mentor-rebuild task 06).

    Returned by all three routes, so the author always reads the same shape —
    after writing a key, after clearing one, and when merely looking.
    """

    model_config = ConfigDict(from_attributes=True)

    status: str = Field(
        description=(
            "How far the CURRENT version got: ``awaiting_key`` (no usable key), "
            "``generating``, ``ready`` or ``failed``."
        )
    )
    version: int | None = Field(
        default=None, description="1-based version number, or null when none exists."
    )
    answers: dict[str, list[str]] = Field(
        default_factory=dict, description="The author's answers, as stored."
    )
    explanations: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "One explanation per question — the author's own where they wrote "
            "one, the generated one otherwise. The author's own are here at "
            "once; the generated ones only from ``ready``."
        ),
    )
    carried_over: bool = Field(
        default=False,
        description=(
            "True when these answers reached the current task version "
            "automatically because its question numbers were unchanged."
        ),
    )
    language: str | None = Field(
        default=None, description="Language the explanations are written in."
    )
    failure_reason: str | None = Field(
        default=None, description="Why generation gave up, when ``failed``."
    )
    failure_code: Literal["insufficient_units"] | None = Field(
        default=None,
        description=(
            "The code of the failure the screen reacts to: ``insufficient_units`` "
            "when the version was closed because the author's units could not "
            "cover it (the funds port refused); null for any other failure and "
            "when not ``failed``."
        ),
    )
    pass_threshold: int | None = Field(
        default=None,
        description=(
            "The pass mark the author set, 1-100 (task 07); null when there is none."
        ),
    )
    doubts: dict[str, bool] = Field(
        default_factory=dict,
        description=(
            "Questions on which the model doubts the author's answer, "
            "``{question: true}`` (task 07). Students are not shown the "
            "generated explanation of a doubted question; the author's own "
            "explanation of it they are. Empty when the model doubts nothing, "
            "until ``ready``, and for explanations written before doubts existed."
        ),
    )


class CriteriaOverrideRequest(BaseModel):
    """Body of PUT /documents/{id}/criteria/override (mentor-rebuild task 08).

    The author's criteria list, whole: a criterion left out is out of the edit,
    and there is no partial form — a review uses the list as one. A criterion
    or a mandatory point sent with its ``id`` keeps it; one sent without is new
    and gets its id from the code.
    """

    model_config = ConfigDict(extra="forbid")

    criteria: list[CriterionEdit] = Field(
        min_length=1,
        max_length=MAX_CRITERIA,
        description=(
            "Every criterion of the edit, in order. Each has ``id`` (omitted for "
            f"a new criterion), ``text`` and ``evidence`` (up to {MAX_TEXT_CHARS} "
            "characters each), ``weight`` (``must``, ``should`` or ``may``), "
            "``check_method`` (``model_verdict``, ``mandatory_points``, or "
            "``code_test`` for a project), ``concepts`` (up to "
            f"{MAX_CONCEPTS}, from the reading's ``concepts``) and "
            f"``mandatory_points`` (up to {MAX_POINTS}, each an ``id`` — omitted "
            f"for a new point — and a ``text`` of up to {MAX_POINT_CHARS} "
            "characters; there exactly when ``check_method`` is "
            "``mandatory_points``) and, for a ``must``, ``must_by_author`` — "
            "``true`` makes it mandatory for the pass, ``false`` leaves it to "
            "weigh in the score; omitted, a ``must`` of the edit this one "
            "replaces keeps its value there, one raised to ``must`` and a new one "
            "are mandatory, and a ``must`` of the model's list is not. "
            "``scope`` — what the verdict of an item depends on, ``place`` (one "
            "place of the work) or ``work`` (the whole work) — goes on a "
            "criterion without mandatory points and on each mandatory point; a "
            "criterion with points that sends its own is refused. Omitted, an "
            "item kept by its ``id`` keeps its mark in the list being edited, and "
            "a new one has none. ``soft_descent``, ``scope_by_author`` and "
            "``whole_work_sign`` are the reading's: an edit may carry them back, "
            "and they are ignored. Any other field is refused."
        ),
    )

    @field_validator("criteria")
    @classmethod
    def _ids_do_not_repeat(cls, value: list[CriterionEdit]) -> list[CriterionEdit]:
        """A kept criterion is sent once: two with one id claim one criterion."""
        ids = [criterion.id for criterion in value if criterion.id is not None]
        repeated = sorted({i for i in ids if ids.count(i) > 1})
        if repeated:
            msg = f"criterion ids repeat: {repeated}"
            raise ValueError(msg)
        return value


_WHOLE_WORK_SIGN_DESCRIPTION: Final = (
    "On an item that gets a verdict (a criterion without mandatory points, or "
    "a mandatory point): the first sign of the whole work found in its text "
    "(``each``, ``кожн``, ``at least``, ``no`` — the net's list, a word's "
    "beginning), or null when the text has none; always null on a criterion "
    "with points. Computed on reading, never stored; ignored in an edit. For "
    "the editor: a ``place`` the author sets, or leaves, on an item that "
    "carries a sign is kept as set (``scope_by_author``), and the editor warns "
    "that the text reads as the whole work; a model's ``place`` there is read "
    "as ``work``."
)


class MandatoryPointView(MandatoryPoint):
    """A mandatory point as the author's criteria screen reads it (task 13b, step 3)."""

    @computed_field(description=_WHOLE_WORK_SIGN_DESCRIPTION)  # type: ignore[prop-decorator]
    @property
    def whole_work_sign(self) -> str | None:
        """The first sign of the whole work in the point's text."""
        return whole_work_sign(self.text)


class CriterionView(Criterion):
    """A criterion as the author's criteria screen reads it (task 13b, step 3).

    The stored form and, on each item that gets a verdict, ``whole_work_sign``
    — the data of the editor's warning; computed, never stored.
    """

    mandatory_points: Annotated[
        tuple[MandatoryPointView, ...], Field(max_length=MAX_POINTS)
    ]

    @computed_field(description=_WHOLE_WORK_SIGN_DESCRIPTION)  # type: ignore[prop-decorator]
    @property
    def whole_work_sign(self) -> str | None:
        """The first sign of the whole work in the text; null with points."""
        return None if self.mandatory_points else whole_work_sign(self.text)

    @classmethod
    def of(cls, criterion: Criterion) -> CriterionView:
        """The stored criterion, as the screen reads it."""
        return cls.model_validate(criterion.model_dump())


def criteria_views(criteria: Iterable[Criterion]) -> list[CriterionView]:
    """Each criterion of a list as the author's criteria screen reads it."""
    return [CriterionView.of(criterion) for criterion in criteria]


class CriteriaInForceResponse(BaseModel):
    """The list a review of the task's current version uses, and whose it is."""

    layer: CriteriaLayer = Field(
        description="``author`` — the author's edit; ``model`` — the model's list."
    )
    criteria: list[CriterionView]


class CriteriaViewResponse(BaseModel):
    """What the author sees about a task's criteria (mentor-rebuild task 08).

    Returned by every route of one task, as the key's routes do, so the author
    reads one shape — after an edit, after a reset, and when merely looking.
    """

    status: CriteriaStatus = Field(
        description=(
            "``ready`` — a list is in force; ``awaiting_first_submission`` — none "
            "yet, and no student's work waits for one: it is composed after the "
            "first submission; ``composing`` — one is being composed now; "
            "``not_composed`` — none, though works wait for one or the last "
            "attempt failed: ``reason_code`` says why."
        )
    )
    reason_code: CriteriaReasonCode | None = Field(
        default=None,
        description=(
            "Why no list is composed — the key a surface picks its advice by; "
            "null unless ``status`` is ``not_composed``."
        ),
    )
    waiting_submissions: int = Field(
        default=0,
        ge=0,
        description=(
            "How many students' works of this task wait for a criteria list "
            "before they can be reviewed."
        ),
    )
    message: str | None = Field(
        default=None,
        description=(
            "While no list is in force, the state and what the author can do — "
            "in Ukrainian; null otherwise."
        ),
    )
    model: list[CriterionView] | None = Field(
        default=None,
        description=(
            "The model's list for the current version of the task; null while "
            "none is composed."
        ),
    )
    author: list[CriterionView] | None = Field(
        default=None,
        description=(
            "The author's edit for the current version; null when there is none. "
            "An edit of an earlier version is not shown: it is not carried to a "
            "new one. Each criterion carries ``must_by_author``: which ``must`` "
            "criteria the author made mandatory for the pass; an item whose "
            "``scope`` the author set carries ``scope_by_author``."
        ),
    )
    in_force: CriteriaInForceResponse | None = Field(
        default=None,
        description=(
            "The list a review uses: the author's edit when there is one, else "
            "the model's list; null while neither is."
        ),
    )
    contradictions: list[str] = Field(
        default_factory=list,
        description=(
            "Where the task contradicts the description of its node, as found "
            "when the model's list was composed — for the author only, never a "
            "criterion or a score."
        ),
    )
    concepts: list[str] = Field(
        default_factory=list,
        description=(
            "The concepts a criterion of this task may name: the main concepts "
            "of its node and course, then any the list in force or the model's "
            "list names beyond them."
        ),
    )
    input_changed: bool | None = Field(
        description=(
            "``true`` — the model's list was composed from another guide or "
            "another description of the section (its description, objectives, "
            "success criteria, common mistakes) than the present ones; ``false`` "
            "— from the same; null — there is no model's list."
        )
    )
    previous_criteria: bool = Field(
        description=(
            "``true`` — the present text of the task has no criteria, but an "
            "earlier one had, and they can be kept: ``POST …/criteria/keep``."
        )
    )
    reviewed_submissions: int = Field(
        ge=0,
        description="How many live submissions the list in force has reviewed.",
    )
    compose_price_units: int | None = Field(
        description=(
            "The price of composing the list, in units: the threshold of the "
            "button and the most that is charged for a list asked for now "
            "(an author with credit is charged the fact) — priced also while "
            "the author's account is not charged; null when it cannot be "
            "priced."
        )
    )
    charging_enabled: bool = Field(
        description=(
            "Will that price be charged to the author's account; while false "
            "nothing is refused."
        )
    )
    submissions_closed: bool = Field(
        description="Is the task closed to students because it has no criteria."
    )
    composing_again: bool = Field(
        description=(
            "``true`` — a new list is being composed; the one in force stays "
            "until it is stored, and stays if it is not."
        )
    )
    again_reason_code: CriteriaReasonCode | None = Field(
        description=(
            "Why the last request for a new list (``again=true``) brought none — "
            "``models_unavailable``, ``limit_reached`` or ``composition_error``; "
            "the list in force stayed. Null when it succeeded, was never made, "
            "is under way now, or the task's text has changed since."
        )
    )
    author_guide_cut: bool = Field(
        description=(
            "``true`` — the section's guide is longer than 30 000 characters: "
            "the Mentor reads only its beginning."
        )
    )


class SectionTaskCriteria(BaseModel):
    """One task of a section: what the author's list of criteria shows of it (M-67).

    Each field is the one of :class:`CriteriaViewResponse` by the same name.
    """

    document_id: uuid.UUID
    node_id: uuid.UUID
    title: str
    task_type: str
    status: CriteriaStatus
    reason_code: CriteriaReasonCode | None
    input_changed: bool | None
    previous_criteria: bool
    author_edit: bool = Field(description="The author's edit is in force.")
    composing_again: bool
    again_reason_code: CriteriaReasonCode | None
    submissions_closed: bool
    compose_price_units: int | None


class SectionCompositions(BaseModel):
    """What one of the section's two buttons would compose now, and its price."""

    count: int = Field(ge=0)
    price_units: int | None = Field(
        description=(
            "The sum of the tasks' prices: the threshold of the button and the "
            "most that is charged for the lists asked for now; null when one "
            "of them cannot be priced."
        )
    )


class SectionCriteriaResponse(BaseModel):
    """The criteria of every text task of a section and of all nested in it."""

    tasks: list[SectionTaskCriteria]
    missing: SectionCompositions = Field(
        description="Tasks without criteria that can be composed now."
    )
    changed: SectionCompositions = Field(
        description=(
            "Tasks whose criteria were composed from another guide or section's "
            "description (``input_changed``), without the author's edit, that "
            "can be composed now."
        )
    )
    composing: int = Field(ge=0, description="Lists being composed now.")
    charging_enabled: bool
    available_units: int | None = Field(
        description="What the author has; null while the account is not charged."
    )


class SkippedComposition(BaseModel):
    """A task of the scope that was not queued, and why."""

    document_id: uuid.UUID
    reason: SkipReason


class SectionComposeResponse(BaseModel):
    """What a section's button queued."""

    queued: list[uuid.UUID]
    skipped: list[SkippedComposition]
    price_units: int | None = Field(
        description="The sum of the prices of the queued compositions."
    )


class ProjectBaseAttachResponse(BaseModel):
    """Response for POST /documents/{document_id}/base (KD18 P2).

    Returned with 202 — the base archive is stored and the deterministic
    normalization is enqueued; the version starts ``pending`` and flips to
    ``ready`` | ``failed`` in the background.
    """

    model_config = ConfigDict(from_attributes=True)

    base_version_id: uuid.UUID = Field(
        description="The created ProjectBase version id."
    )
    version: int = Field(description="1-based version number for this document.")
    state: str = Field(description="Normalization state (``pending`` on attach).")


class ProjectBaseDescriptorResponse(BaseModel):
    """Response for GET /homework/tasks/{id}/base (KD18 P2, mode-1 API-key).

    The active base — the latest ``ready`` version — or, if none is ready yet,
    the latest version with its ``state`` (``snapshot_hash`` is ``null`` until
    ready). ``snapshot_hash`` is exposed by design: the P3 submit path echoes
    it as ``base_snapshot_hash``. ``original_url`` is a presigned GET of the
    author's original archive.
    """

    model_config = ConfigDict(from_attributes=True)

    base_version_id: uuid.UUID = Field(description="The ProjectBase version id.")
    version: int = Field(description="1-based version number.")
    snapshot_hash: str | None = Field(
        default=None,
        description="Aggregate snapshot hash (echo-match key); null until ready.",
    )
    state: str = Field(description="Normalization state: pending | ready | failed.")
    original_url: str = Field(
        description="Presigned GET URL of the original base archive."
    )


class ProjectBaseStateResponse(BaseModel):
    """Response for GET /documents/{document_id}/base (KD18 P6, author).

    The author-monitoring read-surface: the LATEST base version REGARDLESS of
    state (``get_latest``), deliberately NOT the mode-1 student descriptor's
    latest-ready-else-latest. After a re-upload the author must see the fresh
    version's ``pending`` / ``failed`` progress, not an older READY version
    masking it — the opposite goal of ``GET /homework/tasks/{id}/base``, which
    needs a *usable* READY base for the student. ``failure_reason`` is non-null
    only for ``failed``; ``snapshot_hash`` is null until ``ready``.
    """

    model_config = ConfigDict(from_attributes=True)

    version: int = Field(description="1-based version number for this document.")
    state: str = Field(description="Normalization state: pending | ready | failed.")
    failure_reason: str | None = Field(
        default=None,
        description="Human-readable reason; non-null only when state='failed'.",
    )
    snapshot_hash: str | None = Field(
        default=None,
        description="Aggregate snapshot hash; null until state='ready'.",
    )


# KD18 P6 (DD-6-V): the base-manifest response IS the P1 ``Manifest`` dataclass —
# a single source of truth, not a hand-maintained Pydantic duplicate (Rule 1).
# FastAPI serializes the frozen dataclass byte-identically to the stored JSONB
# (its StrEnum members render as their string value); the route reconstructs the
# dataclass from JSONB via the P1 reviver so the return is a typed ``Manifest``,
# not an opaque ``dict[str, Any]``.
type ProjectBaseManifestResponse = Manifest


class ConfirmUploadRequest(BaseModel):
    """Request body for POST /nodes/{node_id}/documents/confirm-upload."""

    key: str = Field(
        min_length=1,
        max_length=2000,
        description="S3 object key returned by upload-url endpoint.",
    )
    source_type: SourceType = Field(
        description="Material type (video, presentation, text, web, audio, code, "
        "data).",
    )
    material_role: MaterialRole = Field(
        default=MaterialRole.EDUCATIONAL,
        description=(
            "Role: ``educational`` (delivers content) "
            "or ``methodological`` (declares course intent)."
        ),
    )
    task_type: AssignmentType | None = Field(
        default=None,
        description=(
            "Mark the material as a concrete task of the given taxonomy tier. "
            "``null`` for regular materials."
        ),
    )
    filename: str | None = Field(
        default=None,
        max_length=500,
        description="Override filename (defaults to key basename).",
    )
    language: str | None = Field(
        default=None,
        description=(
            "Optional language override. Accepts ISO 639-1 / 639-3 / English "
            "name; stored as canonical ISO 639-3. When absent, the course "
            "default is used, and STT auto-detection is the final fallback."
        ),
        examples=["uk", "ukr"],
    )

    @field_validator("language")
    @classmethod
    def _check_language(cls, raw: str | None) -> str | None:
        if raw is None:
            return None
        return _validate_language(raw)


# --- Storage Management ---


class StorageFileResponse(BaseModel):
    """Single file in tenant's S3 storage."""

    key: str = Field(description="Full S3 object key.")
    size_bytes: int = Field(description="File size in bytes.")
    last_modified: datetime = Field(description="Last modification timestamp.")


class StorageUsageResponse(BaseModel):
    """Tenant storage usage summary."""

    total_bytes: int = Field(description="Total storage used in bytes.")
    file_count: int = Field(description="Number of files in storage.")


# --- NodeSummaryFinal — methodist layer HTTP surface (Phase 3.2.4 c2) ---


class NodeSummaryGenerateRequest(BaseModel):
    """Request body for ``POST /api/v1/nodes/{node_id}/summary/generate``.

    Triggers the two-pass methodist run via ARQ (orchestrator runs in
    the worker; the route returns immediately with the queued Job).

    ``force`` widens scope only for the API's 422 decision on
    ``uncovered_stale_node_ids`` — memo-skip on both axes is
    unconditional inside the orchestrator (K1 ratify, Phase 3.2.2).
    """

    force: bool = Field(
        default=False,
        description=(
            "When true, the run proceeds even if scope-validation flags "
            "ancestors as uncovered_stale. Memo-skip on both hash axes "
            "is unconditional; force only widens what the API accepts."
        ),
    )


class NodeSummaryFinalResponse(BaseModel):
    """Response shape for ``GET /api/v1/nodes/{node_id}/summary`` (P6, 200 branch).

    Full ``NodeSummaryFinal`` contract per KD11 §1043-1071. Read-only
    on enclosing_context (refreshed by the third channel — top-down,
    NOT author-editable). The approval pair (``approved_at``,
    ``enclosing_context_updated_at``) is two timestamps, not one
    derived field — downstream MUST NOT assume the whole Final was
    approved in a single moment (KD11 line 1069).
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID = Field(description="Unique NodeSummaryFinal identifier (UUIDv7).")
    course_node_id: uuid.UUID = Field(
        description="The CourseNode this Final summarises (1:1, UNIQUE)."
    )

    # Editable family (KD11 §1043-1054).
    title: str | None = Field(description="Methodist-canonical title.")
    description: str | None = Field(description="Methodist-canonical description.")
    learning_objectives: list[str] = Field(
        default_factory=list,
        description="Bloom-taxonomy outcome statements (3-7 typical).",
    )
    knowledge: list[dict[str, str]] = Field(
        default_factory=list,
        description=(
            "LearningOutcomeItem[]: {name, description} — what student will know."
        ),
    )
    skills: list[dict[str, str]] = Field(
        default_factory=list,
        description=(
            "LearningOutcomeItem[]: {name, description} — what student will do."
        ),
    )
    success_criteria: list[str] = Field(default_factory=list)
    assessment_approach: str | None = Field(default=None)
    teaching_approach: str | None = Field(default=None)
    key_activities: list[str] = Field(default_factory=list)
    common_mistakes: list[str] = Field(default_factory=list)

    # Read-only — copied from Raw (KD11).
    main_concepts: list[str] = Field(default_factory=list)
    secondary_concepts: list[str] = Field(default_factory=list)
    enclosing_context: str | None = Field(
        default=None,
        description=(
            "Read-only on Final. Top-down refresh updates it WITHOUT "
            "resetting approved_at (KD11 §1066 third channel)."
        ),
    )

    # Empty-leaf author flow placeholder (Phase 3.1 MVP).
    is_manual: bool = Field(
        description=(
            "Forward-compat marker for the empty-leaf author-create flow. "
            "In Phase 3.2.4 no HTTP API sets this — always ``false`` for "
            "Finals created by the channel-1 automatic overwrite."
        ),
    )
    manual_description: str | None = Field(default=None)

    # Size metrics.
    own_documents_count: int = Field(default=0)
    own_chars_count: int = Field(default=0)
    cumulative_documents_count: int = Field(default=0)
    cumulative_chars_count: int = Field(default=0)

    # Hash + approval pair (KD11).
    content_hash: str | None = Field(
        description=(
            "Materialised SHA-256 hex over content fields EXCEPT "
            "``enclosing_context`` (KD9 line 729 invariant)."
        ),
    )
    approved_at: datetime | None = Field(
        default=None,
        description=(
            "NULL after every automatic Raw-overwrite; set by explicit "
            "approve. The third channel (top-down) does NOT reset this."
        ),
    )
    enclosing_context_updated_at: datetime | None = Field(
        default=None,
        description=(
            "When top-down last refreshed ``enclosing_context``. NULL on "
            "root (top-down skipped) and until the first top-down lands."
        ),
    )

    created_at: datetime
    updated_at: datetime


class NodeSummaryFinalUpdateRequest(BaseModel):
    """Request body for ``PATCH /api/v1/node-summaries/{node_id}/final``.

    Editable family per KD11 §1043-1054 (Identity + Learning outcomes
    + Assessment + Methodology). Pydantic rejects unknown keys via
    ``extra='forbid'`` — concepts / ``enclosing_context`` / hash /
    timestamps / ``is_manual`` / ``manual_description`` all 422 at the
    request-parsing boundary. The repository's deep ``ValueError`` gate
    is the defence-in-depth fallback.

    All fields are optional — only present keys land on the row.
    ``approved_at`` is NOT touched by PATCH (KD11: author edit does
    not auto-invalidate a prior approval; explicit approve is a
    separate action).
    """

    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=500)
    description: str | None = Field(default=None, max_length=10_000)
    learning_objectives: list[str] | None = Field(default=None)
    knowledge: list[dict[str, str]] | None = Field(default=None)
    skills: list[dict[str, str]] | None = Field(default=None)
    success_criteria: list[str] | None = Field(default=None)
    assessment_approach: str | None = Field(default=None, max_length=10_000)
    teaching_approach: str | None = Field(default=None, max_length=10_000)
    key_activities: list[str] | None = Field(default=None)
    common_mistakes: list[str] | None = Field(default=None)


class NodeSummaryEditViewResponse(BaseModel):
    """Response shape for ``GET /api/v1/node-summaries/{node_id}/edit-view``.

    Combined view per KD11 §1086-1101: editable Final + Raw's
    ``methodist_observations`` (renamed to ``raw_observations`` at the
    API boundary per operator-ratified Phase 3.2.4 pre-flight question
    (в) — ORM column name unchanged) + the optional single-version
    snapshot.
    """

    model_config = ConfigDict(from_attributes=True)

    final: NodeSummaryFinalResponse
    raw_observations: list[str] = Field(
        default_factory=list,
        description=(
            "Methodist observations from both passes (API-side alias "
            "for ``NodeSummaryRaw.methodist_observations``). Shown to "
            "the author before approve."
        ),
    )
    previous_snapshot: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Snapshot of the prior Final state captured at the last "
            "automatic overwrite. ``null`` when no overwrite has "
            "occurred yet (the very first run produced the current "
            "Final via INSERT)."
        ),
    )


# --- Student portal (Phase 6 T1, KD17) ---


class PortalLoginRequest(BaseModel):
    """Request body for POST /portal/login.

    The portal is tenant-scoped and the login lookup happens before the
    student is known, so the tenant is resolved explicitly from ``tenant_id``
    (KD17 ratify Q2) rather than guessed.
    """

    tenant_id: uuid.UUID = Field(description="Tenant the student belongs to.")
    login: str = Field(min_length=1, max_length=200, description="Student login.")
    password: str = Field(
        min_length=1,
        max_length=MAX_PASSWORD_LENGTH,
        description="Student password (plaintext).",
    )


class PortalLoginResponse(BaseModel):
    """Response for a successful POST /portal/login."""

    access_token: str = Field(description="HS256 bearer session token.")
    token_type: str = Field(default="bearer", description="Always ``bearer``.")
    student_id: uuid.UUID = Field(description="Authenticated student ID.")
    display_name: str | None = Field(
        default=None, description="Student's portal display name, if set."
    )
    interface_language: str | None = Field(
        default=None,
        description="Canonical ISO 639-3 language of the portal pages the "
        "student picked, as stored at login, or null if they never picked one. "
        "Returned here so the portal switches its pages right after login.",
    )


class PortalMeResponse(BaseModel):
    """Response for GET /portal/me (the authenticated student's identity).

    The recovery-email status is folded in (Phase 6 R2) rather than exposed on
    a separate GET: ``recovery_email`` is the current address (or None), and
    ``recovery_email_confirmed`` reflects whether it has been verified. A
    forgot-password link is only ever sent to a confirmed address.
    """

    student_id: uuid.UUID
    tenant_id: uuid.UUID
    login: str
    display_name: str | None = None
    recovery_email: str | None = None
    recovery_email_confirmed: bool = False
    preferred_language: str | None = Field(
        default=None,
        description="Canonical ISO 639-3 language the student last asked a "
        "review in, or null if they never asked. The submission form opens on "
        "it, so a standing preference is visible instead of only remembered.",
    )
    interface_language: str | None = Field(
        default=None,
        description="Canonical ISO 639-3 language of the portal pages the "
        "student picked, or null if they never picked one. Kept apart from "
        "the review language: it changes the pages only.",
    )


class InterfaceLanguageRequest(BaseModel):
    """Request body for PUT /portal/me/interface-language (M-3).

    Validated as the review-language fields are (``_validate_language``):
    ISO 639-1, 639-3 or an English name is accepted, the canonical 639-3
    code is what is stored, and a language outside ``config/languages.yaml``
    is a 422. There is no null: the route sets a choice, never clears it.
    """

    language: str = Field(
        description="Language of the portal pages; ISO 639-1 or 639-3 "
        "accepted, stored as 639-3.",
        examples=["en", "ukr"],
    )

    @field_validator("language")
    @classmethod
    def _check_language(cls, raw: str) -> str:
        return _validate_language(raw)


class InterfaceLanguageResponse(BaseModel):
    """Response for PUT /portal/me/interface-language (M-3)."""

    interface_language: str = Field(
        description="The stored portal pages' language, canonical ISO 639-3."
    )


class AuthorInterfaceLanguageRequest(BaseModel):
    """Request body for PUT /author/interface-language (V1).

    Validated as the student's counterpart (M-3) is (``_validate_language``):
    ISO 639-1, 639-3 or an English name is accepted, the canonical 639-3
    code is what is stored, and a language outside ``config/languages.yaml``
    is a 422. There is no null: the route sets a choice, never clears it.
    """

    language: str = Field(
        description="Language of the author panel pages; ISO 639-1 or 639-3 "
        "accepted, stored as 639-3.",
        examples=["en", "ukr"],
    )

    @field_validator("language")
    @classmethod
    def _check_language(cls, raw: str) -> str:
        return _validate_language(raw)


class AuthorInterfaceLanguageResponse(BaseModel):
    """Response for GET and PUT /author/interface-language (V1)."""

    interface_language: str | None = Field(
        description="Canonical ISO 639-3 language of the author panel pages "
        "the author picked, or null if they never picked one (PUT always "
        "answers with the stored code)."
    )


class RecoveryEmailRequest(BaseModel):
    """Request body for POST /portal/recovery-email (set/change; protected).

    The email is validated only minimally — exactly one address: a single
    ``@`` with a non-empty local part and domain, and none of the characters
    that would make it a list, a display name or a header injection
    (:func:`single_email_address`). Deliverability is proven by the confirm flow
    (the mail must arrive and its token be redeemed), not a strict RFC
    validator, so no ``email-validator`` dependency is pulled in. The case is
    kept as typed. ``max_length`` mirrors the ``String(320)`` column so an
    overflow is a 422, not a DB error.
    """

    email: str = Field(
        min_length=3,
        max_length=320,
        description="Student-owned recovery email to set or change.",
    )
    current_password: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_PASSWORD_LENGTH,
        description="The student's current password (plaintext). Needed when "
        "``email`` differs from the stored address or none is stored; without "
        "it — 403 ``current_password_required``. Not needed to mail the "
        "confirm link to the stored address again.",
    )

    @field_validator("email")
    @classmethod
    def _validate_email_shape(cls, v: str) -> str:
        return single_email_address(v)


class RecoveryEmailResponse(BaseModel):
    """Response for POST /portal/recovery-email.

    After a change of the address every session of the student is over, the
    one that asked included: the portal signs in again.
    """

    recovery_email: str = Field(description="The address now on file.")
    recovery_email_confirmed: bool = Field(
        description="False right after a change — a confirm mail was sent. True "
        "only when the address asked for is the stored one, already confirmed."
    )


class ConfirmRecoveryEmailRequest(BaseModel):
    """Request body for POST /portal/recovery-email/confirm (public)."""

    token: str = Field(min_length=1, description="The email-confirm token.")


class ForgotPasswordRequest(BaseModel):
    """Request body for POST /portal/password/forgot (public).

    Identifies the credential by ``(tenant_id, login)`` — the stable portal
    identifier — not by email (recovery emails are optional and not unique).
    The route always returns a generic 202 regardless of existence
    (anti-enumeration); a reset link is only sent to a confirmed recovery email.
    """

    tenant_id: uuid.UUID = Field(description="Tenant the student belongs to.")
    login: str = Field(min_length=1, max_length=200, description="Student login.")


class ResetPasswordRequest(BaseModel):
    """Request body for POST /portal/password/reset (public).

    The schema bounds ``password`` from above; the minimum-length policy is
    checked by the route, before the token, mapping a weak password to 422 as
    provisioning does.
    """

    token: str = Field(min_length=1, description="The password-reset token.")
    password: str = Field(
        min_length=1,
        max_length=MAX_PASSWORD_LENGTH,
        description="New password (plaintext).",
    )


class ProvisionStudentRequest(BaseModel):
    """Request body for POST /students (tenant-admin provisioning, scope PREP).

    ``external_id`` has three modes (KD17 ratify Q2 refinement B):

    * ``generate`` — the system mints a fresh ``external_id`` (omit the field);
    * ``manual``   — caller supplies ``external_id`` (must be new in the tenant);
    * ``existing`` — caller supplies ``student_id`` of an existing student; the
      credential is attached to it (the integration-mode student gains a portal
      login and its prior history). No new student row is created.
    """

    mode: Literal["generate", "manual", "existing"] = Field(
        description="external_id resolution mode."
    )
    external_id: str | None = Field(
        default=None,
        max_length=200,
        description="Required for mode='manual'; must be omitted for "
        "mode='generate'; ignored for mode='existing'.",
    )
    student_id: uuid.UUID | None = Field(
        default=None,
        description="Required for mode='existing' — the existing student to "
        "attach the credential to.",
    )
    login: str = Field(min_length=1, max_length=200, description="Portal login.")
    password: str = Field(
        min_length=1,
        max_length=MAX_PASSWORD_LENGTH,
        description="Portal password (plaintext; only the argon2id hash is "
        "stored). Must meet the minimum-length policy.",
    )
    display_name: str | None = Field(
        default=None, max_length=200, description="Portal display name."
    )

    @model_validator(mode="after")
    def _check_mode_fields(self) -> Self:
        if self.mode == "manual" and not self.external_id:
            raise ValueError("external_id is required when mode='manual'")
        if self.mode == "existing" and self.student_id is None:
            raise ValueError("student_id is required when mode='existing'")
        if self.mode == "generate" and self.external_id is not None:
            raise ValueError("external_id must be omitted when mode='generate'")
        return self


class ProvisionStudentResponse(BaseModel):
    """Response for a successful POST /students (201)."""

    student_id: uuid.UUID
    external_id: str
    login: str


class SetStudentPasswordRequest(BaseModel):
    """Request body for POST /students/{id}/password (DD-6-J, scope PREP).

    Author-side password reset — the fallback path when a student has no
    confirmed recovery email. The schema bounds the length from above; the
    minimum-length policy is enforced at hash time (argon2id, mapping a weak
    password to 422), exactly as provisioning does.
    """

    password: str = Field(
        min_length=1,
        max_length=MAX_PASSWORD_LENGTH,
        description="New portal password (plaintext).",
    )


#: Who made an enrollment (O-1): ``student_enrollments.source``.
EnrollmentSource = Literal["author", "self"]


class EnrollmentRequest(BaseModel):
    """Request body for POST /students/enrollments (bind student↔course)."""

    student_id: uuid.UUID = Field(description="Student to enroll.")
    course_node_id: uuid.UUID = Field(
        description="Root CourseNode (the course) to grant access to."
    )


class StudentRosterItem(BaseModel):
    """One row of the tenant-admin student roster (GET /students, T5).

    Projects ``Student`` LEFT JOIN ``StudentCredential``: ``login`` and
    ``is_active`` are null for integration-mode students that never got a
    portal credential — they are still listed so the admin can attach one
    via the ``existing`` provisioning mode. ``is_active`` mirrors the
    revoke state (deferred hard-delete, DD-6-A): null = no credential,
    true = active, false = access revoked.
    """

    student_id: uuid.UUID = Field(description="Student primary key.")
    external_id: str = Field(description="Caller-system student identifier.")
    login: str | None = Field(
        default=None,
        description="Portal login, or null if no credential provisioned.",
    )
    display_name: str | None = Field(
        default=None, description="Portal display name (nullable)."
    )
    is_active: bool | None = Field(
        default=None,
        description="Credential state: null = no credential, true = active, "
        "false = access revoked. Mirrors the revoke/restore toggle.",
    )
    enrollment_count: int = Field(
        description="Number of course enrollments (correlated count)."
    )
    source: EnrollmentSource = Field(
        default="author",
        description="How the student came (O-1): the source of their first "
        "enrollment — 'self' when they enrolled by a course link, 'author' "
        "when the author enrolled them; 'author' with no enrollment.",
    )


class StudentRosterResponse(BaseModel):
    """Paginated tenant-admin student roster (GET /students, T5)."""

    tenant_id: uuid.UUID = Field(
        description="The tenant these students belong to (DD-6-M). Lets the "
        "author UI build the shared portal link ${PORTAL_ORIGIN}/${tenant_id}/"
        "login without exposing the UUID elsewhere; present even at 0 courses."
    )
    items: list[StudentRosterItem] = Field(
        description="Students for the current page (newest-first)."
    )
    total: int = Field(description="Total non-deleted students for the tenant.")
    limit: int = Field(description="Maximum items per page (as requested).")
    offset: int = Field(description="Number of items skipped (as requested).")


class StudentEnrollmentItem(BaseModel):
    """One enrollment of a student (GET /students/{id}/enrollments, T5).

    Only ``course_node_id`` + ``enrolled_at`` — the title is resolved
    client-side from the roots the admin UI already holds. Enrollments to
    a since-soft-deleted course are preserved here (unlike the portal
    listing) so the admin can see and unbind them.
    """

    course_node_id: uuid.UUID = Field(description="Enrolled root CourseNode id.")
    enrolled_at: datetime = Field(description="When the grant was created.")
    source: EnrollmentSource = Field(
        description="Who made the grant (O-1): 'author' — the author; 'self' — "
        "the student by the course link."
    )


class StudentEnrollmentsResponse(BaseModel):
    """A student's enrollments (GET /students/{id}/enrollments, T5)."""

    student_id: uuid.UUID = Field(description="The student these grants belong to.")
    items: list[StudentEnrollmentItem] = Field(
        description="Enrollments, oldest-first (mirrors bind order)."
    )


# --- Open courses (O-1): enrollment by a course link ---


def _email_shape(raw: str) -> str:
    """One plain address (:func:`single_email_address`), lower-cased, as stored."""
    return single_email_address(raw).lower()


def _must_be_adult(value: bool) -> bool:
    if value is not True:
        raise ValueError("adult must be true: enrollment is for people aged 18+")
    return value


#: An email of the open-course routes: shape-checked and lower-cased.
JoinEmail = Annotated[
    str,
    Field(min_length=3, max_length=320, description="Email address."),
    AfterValidator(_email_shape),
]
#: The "I am 18 or older" mark: required, and only ``true`` is accepted.
AdultMark = Annotated[
    bool,
    Field(description='The "I am 18 or older" mark; must be true (422 otherwise).'),
    AfterValidator(_must_be_adult),
]
#: The terms revision and fingerprint, as in ``BillingConsentRequest``.
TermsVersion = Annotated[
    str,
    Field(
        max_length=32,
        description="The billing terms revision shown; must be the one in "
        "force (409 terms_changed otherwise).",
    ),
]
TermsTextSha256 = Annotated[
    str,
    Field(
        pattern=r"^[0-9a-f]{64}$",
        description="SHA-256 (lowercase hex) of the terms text shown.",
    ),
]
#: The join link's campaign tag (``?src=``, Б-4). Never a 422: a value that
#: breaks the rule is kept as null (``open_courses/source_tag.py``).
SourceTag = Annotated[
    Annotated[str, Field(max_length=40, pattern=SOURCE_TAG_PATTERN)] | None,
    BeforeValidator(parse_source_tag),
    Field(
        description="Campaign tag of the join link (its src parameter): "
        "a-z, 0-9, '-', '_', 1-40 characters. Optional; a value that breaks "
        "the rule does not refuse the request — it is stored as null.",
        examples=["fb-dec-ads"],
    ),
]


class EnrollmentLinkResponse(BaseModel):
    """GET/POST /nodes/{course_id}/enrollment-link[/open|/rotate|/close]."""

    open: bool = Field(description="True while the course's link works.")
    key: str | None = Field(
        description="The course key; null while the link is closed."
    )
    url: str | None = Field(
        description="The link to give out: {portal_base_url}/{tenant_id}/join/"
        "{key}; null while closed."
    )


class JoinCourseCardResponse(BaseModel):
    """GET /portal/join/{tenant_id}/{key}: the course the link leads to."""

    course_id: uuid.UUID = Field(description="The course (root node) id.")
    course_title: str = Field(description="The course title.")
    author_name: str = Field(description="The author's (tenant's) name.")
    languages: list[str] = Field(
        description="ISO 639-3 languages of the course: its own language "
        "first, then the other languages of its materials."
    )
    terms_version: str = Field(
        description="Revision of the billing terms in force: the date it took "
        "effect, YYYY-MM-DD. Signup sends it back as ``terms_version``."
    )


class JoinSignupRequest(BaseModel):
    """POST /portal/join/{tenant_id}/{key}/signup."""

    login: str = Field(min_length=1, max_length=200, description="Portal login.")
    password: str = Field(
        min_length=1,
        max_length=MAX_PASSWORD_LENGTH,
        description="Portal password (plaintext; only the argon2id hash is "
        "kept). Must meet the minimum-length policy (422 otherwise).",
    )
    email: JoinEmail
    display_name: str | None = Field(
        default=None, max_length=200, description="Portal display name."
    )
    interface_language: str | None = Field(
        default=None,
        description="Language of the portal pages and of the confirm email; "
        "ISO 639-1 or 639-3 accepted, stored as 639-3. Null: Ukrainian.",
        examples=["en", "ukr"],
    )
    adult: AdultMark
    terms_version: TermsVersion
    text_sha256: TermsTextSha256
    source_tag: SourceTag = None

    @field_validator("interface_language")
    @classmethod
    def _check_language(cls, raw: str | None) -> str | None:
        return None if raw is None else _validate_language(raw)


class JoinSignupResponse(BaseModel):
    """202 of signup and resend: the request waits for the email."""

    signup_id: uuid.UUID = Field(description="The request; resend names it.")
    email_masked: str = Field(description="The email, masked: a***@d***.com.")
    expires_at: datetime = Field(
        description="Confirm before this, or the request is void (7 days)."
    )


class JoinResendRequest(BaseModel):
    """POST /portal/join/resend."""

    signup_id: uuid.UUID = Field(description="The pending request.")


class JoinConfirmRequest(BaseModel):
    """POST /portal/join/confirm."""

    token: str = Field(min_length=1, description="The token of the mailed link.")


class JoinChangeLoginRequest(BaseModel):
    """POST /portal/join/{signup_id}/login: another login for a request whose
    login was taken before it was confirmed."""

    login: str = Field(min_length=1, max_length=200, description="The new login.")
    token: str = Field(min_length=1, description="The token of the mailed link.")


class JoinConfirmResponse(PortalLoginResponse):
    """200 of confirm: a session, as POST /portal/login gives, and the course."""

    tenant_id: uuid.UUID = Field(description="The student's tenant.")
    course_id: uuid.UUID = Field(description="The course enrolled in.")


class PortalCourseJoinRequest(BaseModel):
    """POST /portal/courses/join: a student with a login joins by a link."""

    tenant_id: uuid.UUID = Field(description="The tenant of the link.")
    key: str = Field(min_length=1, max_length=200, description="The course key.")
    adult: AdultMark
    terms_version: TermsVersion
    text_sha256: TermsTextSha256
    source_tag: SourceTag = None


class PortalCourseJoinResponse(BaseModel):
    """201 enrolled / 200 already_enrolled."""

    status: Literal["enrolled", "already_enrolled"] = Field(
        description="enrolled (201) or already_enrolled (200)."
    )
    course_id: uuid.UUID = Field(description="The course.")


class PortalEmailLoginRequest(BaseModel):
    """POST /portal/login-by-email (variant A)."""

    email: JoinEmail
    password: str = Field(
        min_length=1,
        max_length=MAX_PASSWORD_LENGTH,
        description="Password (plaintext).",
    )
    tenant_id: uuid.UUID | None = Field(
        default=None, description="The tenant chosen from ``choose``."
    )
    login: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description="The login chosen from ``choose``.",
    )


class PortalEmailLoginResponse(PortalLoginResponse):
    """200, one match: a session, as POST /portal/login gives."""

    tenant_id: uuid.UUID = Field(description="The tenant signed in to.")


class PortalEmailLoginChoice(BaseModel):
    """A login the password matched; the portal asks which one."""

    tenant_id: uuid.UUID
    tenant_name: str = Field(description="The author's (tenant's) name.")
    login: str


class PortalEmailLoginChoiceResponse(BaseModel):
    """200, several matches: no session; send again with tenant_id + login."""

    choose: list[PortalEmailLoginChoice] = Field(
        description="Only the logins whose password matched."
    )


class PortalSubmitResponse(BaseModel):
    """Response for a portal session submission (Phase 6 T2, mode-2 in_app).

    The student tracks progress + reads the review via the read-path (status on
    the same endpoint), so the response is minimal: no caller-facing job_id, no
    student_id (it is the session's own student).
    """

    submission_id: uuid.UUID = Field(
        description="The created (or duplicate) submission."
    )
    status: str = Field(
        description="Submission status ('received' for a fresh "
        "submission; the existing status when a duplicate was returned)."
    )
    duplicate: bool = Field(
        default=False,
        description="True when an identical file for this task was already "
        "submitted — the existing submission is returned, no new review runs.",
    )


# ── A test answered with its answers (mentor-rebuild task 07) ─────────────

_MAX_TEST_QUESTIONS = 500
_MAX_LABELS_PER_QUESTION = 26
_MAX_ANSWER_TOKEN = 32


def _bounded_answers(value: dict[str, list[str]]) -> dict[str, list[str]]:
    """Answers the size of a test, not of a payload built to be expensive.

    The doors check every question and option against the test itself; these
    bounds only keep that check from being handed a million keys first.
    """
    if len(value) > _MAX_TEST_QUESTIONS:
        msg = f"at most {_MAX_TEST_QUESTIONS} questions can be answered"
        raise ValueError(msg)
    for number, labels in value.items():
        if len(number) > _MAX_ANSWER_TOKEN or len(labels) > _MAX_LABELS_PER_QUESTION:
            msg = f"question {number[:_MAX_ANSWER_TOKEN]!r} is not a question's answer"
            raise ValueError(msg)
        if any(len(label) > _MAX_ANSWER_TOKEN for label in labels):
            msg = f"question {number!r} names an option that is not a label"
            raise ValueError(msg)
    return value


_ANSWERS_DESCRIPTION = (
    "The answers: question number → the labels of the options chosen, as the "
    'test\'s structure prints them (``{"1": ["b"], "2": ["a", "c"]}``). Each '
    "label is matched to an option of its question: case, spaces and a trailing "
    "``)`` or ``.`` do not matter; a letter of another alphabet that only looks "
    "the same (a Latin ``B`` in a test with Cyrillic labels) is no option of it, "
    "and the answers are refused with ``ANSWERS_DO_NOT_MATCH_TEST``, which names "
    "the test's labels. A question left out is not refused: it counts as "
    "answered wrong."
)
_TEST_VERSION_DESCRIPTION = (
    "The ``version`` of the test these answers were given to, as the structure "
    "route returned it. When it is not the test's current version the answers "
    "are refused with ``TEST_VERSION_CHANGED``; when omitted, the current "
    "version is assumed."
)
# Not a ``max_length``: the door counts after line breaks are brought to one
# character each (``submission_core.check_student_note``) and refuses with its
# own code, where a schema limit would count CRLF twice and answer otherwise.
_STUDENT_NOTE_DESCRIPTION = (
    "The student's comment on this attempt: up to 2000 characters, a line break "
    "counted as one and the edges trimmed. A longer comment is refused with "
    "``STUDENT_NOTE_TOO_LONG``, one a text screen refuses (direction-changing, "
    "tag or control characters) with "
    "``STUDENT_NOTE_REJECTED`` — both 422, before anything is stored."
)


class TestStructureOption(BaseModel):
    """One option of a question, as the test prints it."""

    label: str = Field(description="The option's label as the test prints it.")
    text: str = Field(description="The option's text.")


class TestStructureQuestion(BaseModel):
    """One question of a test, with its options in the order the test lists them."""

    number: str = Field(description="The question's number as the test prints it.")
    text: str = Field(description="The question's text.")
    options: list[TestStructureOption] = Field(
        description="The options, in the order the test lists them."
    )


class TestStructureResponse(BaseModel):
    """A test as it is answered: its version, whether answers are taken, questions.

    Returned by ``GET /portal/tasks/{id}/test`` and ``GET /homework/tasks/{id}/test``.
    Nothing of the key crosses here — not the right options, not how many of
    them a question has, not the explanations, the doubts or the pass mark
    (task 07, invariant 5 and decision 22).
    """

    version: str = Field(
        description="The test's current version. Send it back as ``test_version`` "
        "with the answers."
    )
    accepting_answers: bool = Field(
        description="True when answers are taken now: tests are answered on the "
        "new path. A published version always carries its key, so nothing else "
        "holds answers back. While false, answers are refused "
        "(``TEST_FORM_UNAVAILABLE``)."
    )
    questions: list[TestStructureQuestion] = Field(
        description="Every question of the test, in the order it asks them."
    )


class PortalTestSubmitRequest(BaseModel):
    """Body of POST /portal/tasks/{id}/test-submissions (task 07)."""

    model_config = ConfigDict(extra="forbid")

    answers: dict[str, list[str]] = Field(description=_ANSWERS_DESCRIPTION)
    test_version: str | None = Field(
        default=None, max_length=64, description=_TEST_VERSION_DESCRIPTION
    )
    response_language: OptionalLanguageForm = Field(
        default=None,
        description="Language of the review; ISO 639-1 or 639-3 accepted, stored "
        "as 639-3. If omitted: the student's stored preference, then the course "
        "language.",
    )
    student_note: str | None = Field(
        default=None, description=_STUDENT_NOTE_DESCRIPTION
    )

    _bounded = field_validator("answers")(_bounded_answers)


class HomeworkTestSubmitRequest(BaseModel):
    """Body of POST /homework/submit-test (task 07): a test answered by a channel."""

    model_config = ConfigDict(extra="forbid")

    student_external_id: str = Field(
        description="Student identifier from the caller's system."
    )
    course_node_id: uuid.UUID = Field(
        description="Root CourseNode UUID representing the course."
    )
    node_id: uuid.UUID = Field(
        description="Specific course node the submission targets."
    )
    authored_document_id: uuid.UUID = Field(
        description="The test (an AuthoredDocument of task_type ``test``) the "
        "answers are given to; it must belong to this course."
    )
    answers: dict[str, list[str]] = Field(description=_ANSWERS_DESCRIPTION)
    test_version: str | None = Field(
        default=None, max_length=64, description=_TEST_VERSION_DESCRIPTION
    )
    webhook_url: str | None = Field(
        default=None,
        description="Per-submission webhook URL override (falls back to tenant "
        "default).",
    )
    response_language: OptionalLanguageForm = Field(
        default=None,
        description="Language of the review; ISO 639-1 or 639-3 accepted, stored "
        "as 639-3. If omitted: the student's stored preference, then the course "
        "language.",
    )
    student_note: str | None = Field(
        default=None, description=_STUDENT_NOTE_DESCRIPTION
    )

    _bounded = field_validator("answers")(_bounded_answers)


# ── A test written in the system: the author's routes (task 07b) ─────────


class WrittenTestOption(BaseModel):
    """An option of a draft as its author sees it, with the letter it would get."""

    label: str = Field(
        description="The letter a publication gives this option now: its place "
        "in the question, in the course's alphabet."
    )
    text: str = Field(description="The option's text.")
    correct: bool = Field(description="Whether the author marked it right.")


class WrittenTestQuestion(BaseModel):
    """A question of a draft as its author sees it, numbered as it would be."""

    number: str = Field(description="Its place in the test, from 1.")
    text: str = Field(description="The question's text.")
    options: list[WrittenTestOption] = Field(description="Its options, in order.")
    explanation: str | None = Field(
        description="The author's own explanation, when written."
    )


class WrittenTestDraft(BaseModel):
    """The draft of a test written in the system, marks and all."""

    pass_threshold: int | None = Field(description="The pass mark, 1 to 100, if set.")
    questions: list[WrittenTestQuestion] = Field(
        description="Every question, in order."
    )


class WrittenTestIncompletePlace(BaseModel):
    """A place where a draft is not finished yet (task 07c).

    A draft is saved unfinished; a check or a publication of one is refused,
    and the draft's reading lists every such place — the same entries as the
    refusal's ``incomplete``.
    """

    code: IncompleteCode = Field(
        description="What is unfinished: no questions, an empty text, fewer than "
        "two options, or no option marked right."
    )
    question: int | None = Field(
        description="The question's place, from 1; null for a test with no questions."
    )
    option: int | None = Field(
        description="The option's place, from 1, for an option's own empty text; "
        "null otherwise."
    )


class WrittenTestVersion(BaseModel):
    """A published version of a test written in the system."""

    number: int = Field(description="The version's number, from 1.")
    version: str = Field(
        description="Its visible digest — the ``version`` the structure routes "
        "show a student."
    )
    published_at: datetime = Field(description="When it was published.")


class WrittenTestCheck(BaseModel):
    """What the check of a draft found, and how far it got (task 07c).

    Returned by ``POST /tests/{id}/check`` and carried by every reading of the
    draft, for the draft as it stands. The explanations and doubts are the
    model's alone; the author's own explanations are the draft's.
    """

    state: DraftCheckState = Field(
        description="not_checked — nothing asked for the draft as it stands: "
        "never checked, changed since, or unfinished; in_progress — being "
        "written; ready — the explanations and doubts are here; failed — the "
        "writing gave up, and a check asks for it again."
    )
    explanations: dict[str, str] = Field(
        description="The model's explanation of each question, by its number; "
        "empty until ready."
    )
    doubts: dict[str, bool] = Field(
        description="Questions on which the model doubts the author's answer, "
        "by number. A student is not shown the model's explanation of a "
        "doubted question; the author's own explanation of it they are. Empty "
        "until ready."
    )


class WrittenTestResponse(BaseModel):
    """A test written in the system as its author reads it (task 07b).

    Returned by ``POST /nodes/{node_id}/tests`` and by the ``/tests/{id}/draft``
    routes. The draft carries the marks the author set and the letters a
    publication would give its options now; ``published`` is the version in
    force, or ``null`` before the first publication. From task 07c:
    ``incomplete`` is what is left to finish before the draft can be checked
    or published, ``unpublished_changes`` whether a publication now would give
    a new version, and ``check`` what the draft's check found — read, never
    asked for.
    """

    id: uuid.UUID = Field(description="The test's document id.")
    course_node_id: uuid.UUID = Field(description="The node the test is in.")
    title: str | None = Field(description="The name both trees show.")
    language: str = Field(
        description="The course language the letters are in (ISO 639-3)."
    )
    draft: WrittenTestDraft = Field(
        description="The draft, as a publication would read it now."
    )
    published: WrittenTestVersion | None = Field(
        description="The version in force, or null before the first publication."
    )
    course_root_id: uuid.UUID = Field(
        description="The root of the course the test is in."
    )
    unpublished_changes: bool = Field(
        description="Whether the draft differs from the version in force — in a "
        "question, an option, a mark, the pass mark, an explanation of the "
        "author's own or the course language; true before the first "
        "publication. A new title is no change: no version carries it."
    )
    incomplete: list[WrittenTestIncompletePlace] = Field(
        description="Every place the draft is not finished at, in reading order; "
        "empty for a finished draft. A check or a publication of an unfinished "
        "draft is refused with the same list."
    )
    check: WrittenTestCheck = Field(
        description="What the check of the draft as it stands found."
    )


class WrittenTestLanguageExplanations(BaseModel):
    """The model's explanations of a published test in one language."""

    language: str = Field(description="ISO 639-3.")
    course_language: bool = Field(
        description="Whether it is the language the version was published in."
    )
    status: ExplanationStatus = Field(
        description="none — never ordered for these questions, options and marks; "
        "in_progress — being written; ready — written; failed — not written and "
        "nothing is writing them: order them again."
    )
    failure_code: Literal["insufficient_units"] | None = Field(
        description="``insufficient_units`` when the work stopped for want of "
        "units; null for any other failure and any other status."
    )
    price_units: int | None = Field(
        description="The price of ordering them now, in units: the threshold of "
        "the button and the most that is charged (an author with credit is "
        "charged the fact) — priced also while the author's account is not "
        "charged. Null when they are written or being written, when the author "
        "explained every question, or when it cannot be priced."
    )


class WrittenTestExplanationsResponse(BaseModel):
    """What ``/tests/{id}/explanations`` answers, for the version in force."""

    version: int | None = Field(
        description="The version's number; null before the first publication."
    )
    explained_by_author: bool = Field(
        description="Whether the author explained every question: students read "
        "those words, and there is nothing to order."
    )
    languages: list[WrittenTestLanguageExplanations] = Field(
        description="The version's own language first, then the other languages "
        "that can be ordered; empty before the first publication."
    )
    charging_enabled: bool = Field(
        description="Will that price be charged to the author's account; while "
        "false nothing is refused."
    )
    available_units: int | None = Field(
        description="What the author has; null while the account is not charged."
    )


class WrittenTestPublicationResponse(BaseModel):
    """What ``POST /tests/{id}/publish`` did: a new version, or the same one."""

    created: bool = Field(
        description="True for a new version (201); false when the draft equals "
        "the version in force (200)."
    )
    published: WrittenTestVersion = Field(
        description="The version in force after the publication."
    )


class PortalPassRule(BaseModel):
    """The rule that decided a verdict, as the review recorded it.

    A work scored above ``threshold`` may still not pass: ``required_unmet``
    says that is because of a mandatory criterion, not the score.
    """

    threshold: int = Field(description="The score the work needed, whole percent.")
    required_unmet: bool = Field(
        description="True when the work did not pass because a criterion the "
        "author made mandatory is not met."
    )


class PortalVerdict(BaseModel):
    """Caller-facing verdict shown to the student (Phase 6 T2 read-path).

    For a pre-rebuild review, derived from ``review_result['verdict']``; None
    until a review has written it. Its layered ``review_result`` is an internal
    trace and never leaves the service — the ``verdict`` block is the one thing
    curated out of it. A version-1 review stores a review structure in that
    same column rather than a trace (see ``PortalSubmissionDetail.structure``);
    its verdict is the structure's own, true when it has none, and its
    correctness comes from the score (task 07, decision 14).
    """

    passed: bool = Field(description="Whether the submission meets the bar.")
    correctness: str = Field(
        description="Coarse correctness (correct / partially_correct / incorrect)."
    )
    pass_rule: PortalPassRule | None = Field(
        default=None,
        description="The pass rule of the task's criteria, as it decided this "
        "verdict; null for a test and for a review written before the rule was "
        "recorded.",
    )


class PortalNotOpened(BaseModel):
    """One file from the submission the checker did not read, and why.

    Shown to the student on both a passing and a refused attempt: a review
    that quietly rested on part of the work is the thing this exists to
    prevent. ``reason`` is the same code vocabulary as
    :class:`PortalRejection`, so the interface keeps one dictionary.
    """

    path: str = Field(
        description="Name of the file inside the archive, or of the file sent alone."
    )
    reason: str = Field(description="Why it was not read (ErrorCategory value).")
    size: int = Field(description="Size in bytes, as declared by the archive.")


class PortalRejection(BaseModel):
    """Why an attempt was refused, in terms the interface can phrase.

    Carries the CODE, never the internal message. ``DD-6-D`` forbade exposing
    the trace and that stands: ``error_message`` is a developer string with
    library vocabulary in it, and it is not serialized here or anywhere on the
    portal. The review of that ban (ratified 2026-09-02) was narrow — the
    prohibition is on technical detail, not on telling the student what
    happened, and a stable code is what lets the interface say it in their
    language.

    ``details`` is only the short curated fact the phrase cannot know by
    itself, such as which file it was.
    """

    code: str = Field(description="Reason code (ErrorCategory value or status).")
    details: str | None = Field(
        default=None, description="Curated short specifics — never the trace."
    )


class PortalPresentation(BaseModel):
    """What to SAY about an attempt: one of five states, and why (task 03).

    The server's single answer, so the tree, the attempts list and the detail
    view cannot disagree about the same attempt — and so the interface keeps no
    second copy of the rule.

    Five states, because that is how many different things a student can be
    told: it was not opened, it did not look like an attempt, it is waiting for
    the account to be funded, it is being checked, it has been reviewed. The
    eleven stored lifecycle statuses map onto them; which one it was is an
    internal fact and stays one (language-rules).

    ``reason_code`` is a service key, not a sentence: the surface picks its own
    words for it, and the same code may be phrased differently to a student and
    to an author. ``None`` where the state says everything there is to say.
    """

    state: Literal[
        "not_opened",
        "not_an_attempt",
        "awaiting_funds",
        "in_progress",
        "reviewed",
    ] = Field(description="What to tell the student about this attempt.")
    reason_code: str | None = Field(
        default=None,
        description="Service key the surface phrases; null when the state is "
        "the whole answer. With the state awaiting_funds: awaiting_funds (the "
        "student's own units) or awaiting_author_funds (the author pays and "
        "the review starts once the author tops up).",
    )


class PortalSubmissionListItem(BaseModel):
    """One attempt in the read-path list (Phase 6 T2). NO review_markdown.

    The list is intentionally light: the heavy ``review_markdown`` is fetched
    only in the detail view, and so is the review structure. The internal trace
    (a pre-rebuild ``review_result``, ``safety_result``, ``sanity_result``) is
    NEVER included — ``not_opened`` and ``recovered_encoding`` are curated
    projections OF that trace, two facts about how the file was read, not the
    trace itself.
    """

    id: uuid.UUID
    status: str = Field(description="Lifecycle milestone (also the progress signal).")
    presentation: PortalPresentation = Field(
        description="What to say about this attempt (mentor-rebuild task 03). "
        "Beside ``status``, never instead of it — the milestone stays on the "
        "wire for whoever already reads it."
    )
    score: int | None = Field(default=None, description="Final 0-100 grade, if any.")
    verdict: PortalVerdict | None = Field(default=None)
    created_at: datetime
    original_filename: str | None = None
    rejection: PortalRejection | None = Field(
        default=None, description="Why the attempt was refused; null if it was not."
    )
    not_opened: list[PortalNotOpened] = Field(
        default_factory=list,
        description="Files skipped during checking — also on a passing attempt.",
    )
    recovered_encoding: str | None = Field(
        default=None,
        description="How the submitted file was read: ``utf-8`` when its "
        "bytes decoded directly, another encoding name when recovery "
        "established one and the review was written from that reading, or "
        "null when the question does not apply (an archive recovers its "
        "members individually; a document arrives already decoded).",
    )
    attempt_no: int | None = Field(
        default=None,
        description=(
            "Which attempt at the task this submission is: 1 for the first "
            "reviewed attempt. Null for a submission made before attempts were "
            "counted."
        ),
    )


class PortalDeltaReceipt(BaseModel):
    """I2 delta counters + staleness for a project submission (KD18 P5).

    Derived on read (KD-P3-B) from the persisted base + submission manifests —
    the DB stores manifests, not counts, and ``compute_delta`` is BE-only. The
    student sees how their submission diverged from the base and whether the
    base has since moved on.

    Null on the parent detail means there is no base to compare against: the
    submission is not a project one, or its task carries no base. Both are a
    DISTINCT state from an all-zero delta, which says a comparison ran and
    found nothing changed.

    The hygiene level (normalizer-excluded new files) is deliberately NOT
    surfaced to the student.
    """

    changed: int = Field(
        description="Files present in both base and submission with different content."
    )
    new: int = Field(description="Files added relative to the base.")
    deleted: int = Field(description="Base files absent from the submission.")
    base_version: int | None = Field(
        default=None,
        description="Version of the base this submission was built on; null when "
        "no base was attached.",
    )
    latest_version: int | None = Field(
        default=None,
        description="Latest READY base version now; null when no base was attached.",
    )
    is_stale: bool = Field(
        description="True when a newer READY base exists than the one built on "
        "(a signal, not a blocker)."
    )


class PortalTouchRequest(BaseModel):
    """What the student says about a review, as it arrives (task 05).

    ``kind`` is spelled out although the vocabulary has one member: the second
    echelon adds members, and a body that names the kind reads the same before
    and after that, while a body that omits it would have to start naming it.
    """

    model_config = ConfigDict(extra="forbid")

    kind: FeedbackKind = Field(description="The kind of feedback. Today: touch.")
    value: FeedbackValue = Field(
        description="The answer: helped or not_helped.",
    )


class ChannelTouchRequest(PortalTouchRequest):
    """The same answer, arriving from the caller's channel (task 05).

    Adds the one thing a tenant key cannot know by itself: WHICH student is
    answering, named by the identifier the caller's own system uses. The touch
    never creates that student — unlike a submission, which does.
    """

    student_external_id: str = Field(
        min_length=1,
        description="Student identifier from the caller's system, as used on "
        "submission. Resolved within the key's tenant; never created here.",
    )


class PortalCommentRequest(BaseModel):
    """A student's reply to a remark of their review, as it arrives (task 12a).

    The words are checked by the core, not here: an empty, too long or
    refused text answers with the reply's own codes (``comment_empty``,
    ``comment_too_long``, ``comment_rejected``), never with a validation
    error of the schema.

    The student need not say what the reply is: the Mentor determines it on
    the next check (M-61).
    """

    model_config = ConfigDict(extra="forbid")

    item_id: str = Field(
        description="The remark: c3 for a criterion, c3.p2 for a point of it.",
    )
    kind: ReplyKind = Field(
        default="comment",
        description="question, objection or comment. Optional: the Mentor "
        "determines the kind on the next check; until then the reply has the "
        "kind sent, or comment when none was.",
    )
    body: str = Field(
        description="What the student writes: up to 2000 characters, line "
        "breaks counted once, edges trimmed.",
    )
    parent_id: uuid.UUID | None = Field(
        default=None,
        description="The comment of the remark's thread this one answers; "
        "null for a reply to the remark itself.",
    )


class ChannelCommentRequest(PortalCommentRequest):
    """The same reply, arriving from the caller's channel (task 12a).

    Adds what a tenant key cannot know by itself: WHICH student writes, named
    by the identifier the caller's own system uses. Never created here.
    """

    student_external_id: str = Field(
        min_length=1,
        description="Student identifier from the caller's system, as used on "
        "submission. Resolved within the key's tenant; never created here.",
    )


class RemarkComment(BaseModel):
    """One comment on a remark, as both doors serve it (task 12a).

    A student's reply or the Mentor's answer to one. What the reply screen
    made of a reply — its topic, its hostility — is the platform's and never
    served.
    """

    id: uuid.UUID
    submission_id: uuid.UUID = Field(
        description="The submission whose review the comment is attached to.",
    )
    item_id: str = Field(description="The remark: c3, or c3.p2 for a point.")
    parent_id: uuid.UUID | None = Field(
        description="The comment of the same thread this one answers.",
    )
    author: CommentAuthor
    kind: CommentKind = Field(
        description="question, objection or comment — a student's reply; "
        "answer — the Mentor's. A reply's kind is determined by the Mentor on "
        "the next check; until then it is the one sent, or comment.",
    )
    body: str
    created_at: datetime
    answered_in_submission_id: uuid.UUID | None = Field(
        description="For a student's reply: the submission whose review "
        "answered it; null while none has.",
    )


class RemarkThread(BaseModel):
    """The comments on one remark, oldest first; nesting is ``parent_id``."""

    item_id: str
    comments: list[RemarkComment]


class RemarkThreads(BaseModel):
    """The threads on the remarks of one review (task 12a).

    Each runs through every attempt of the student at the same version of the
    task; a remark nobody commented on has no thread. ``accepting_replies``
    says whether this review takes a reply now (K3b).
    """

    accepting_replies: bool = Field(
        description="Whether a reply to this review would be taken now: the "
        "task takes replies, and this is the student's latest reviewed "
        "attempt at the version of the task in force. The limit of replies "
        "per remark is not counted in.",
    )
    threads: list[RemarkThread]


class FeedbackTouch(BaseModel):
    """A student's own answer about a review, as it is served back.

    Not ``Portal*``: this is the response of BOTH doors — the portal session
    and the caller's channel — and the shape the submission detail serves on
    the next read. A name that promised one of the two would mislead whoever
    integrates with the other.

    ``updated_at`` is the time of the CURRENT answer: a repeat touch replaces
    the previous one, and the time moves with it.
    """

    kind: FeedbackKind
    value: FeedbackValue
    updated_at: datetime


class PortalBillingNote(BaseModel):
    """Notification 6.3 (BIL-E): the review cost more than was charged.

    The student was charged ``charged_units`` (B, at most the price shown before
    the submission and at most the reserve); the platform took the rest of
    ``cost_units`` (F). The portal shows the words.
    """

    kind: Literal["cost_over_reserve"]
    cost_units: int = Field(description="F: what the review cost, in units.")
    charged_units: int = Field(description="B: what the student was charged.")


class PortalSubmissionDetail(BaseModel):
    """One attempt — the full curated slice (Phase 6 T2 read-path detail).

    The internal trace is NEVER serialized: not ``safety_result``, not
    ``sanity_result``, and not the layered ``review_result`` of a pre-rebuild
    review, which is the Mentor's own working notes. That rule is about the
    trace, not about the column. From schema version 1 the same column holds a
    review structure instead, and a structure is not a trace: every field of it
    is written to be read by the student. It goes out whole, in ``structure``.
    Which of the two a row holds is answered by the version key inside it.

    A project submission also carries the ``delta`` receipt (KD18 P5); it is
    null for a non-project one.
    """

    id: uuid.UUID
    status: str = Field(description="Lifecycle milestone (also the progress signal).")
    presentation: PortalPresentation = Field(
        description="What to say about this attempt (mentor-rebuild task 03), "
        "beside ``status`` and never instead of it."
    )
    score: int | None = Field(default=None, description="Final 0-100 grade, if any.")
    verdict: PortalVerdict | None = Field(default=None)
    structure: ReviewStructureV1 | None = Field(
        default=None,
        description=(
            "The review as data, in the student's language (schema version 1). "
            "Written by the new path's result builders — a test's, and a text "
            "task's once its type is switched; null for a pre-rebuild review, "
            "which has no structure to project."
        ),
    )
    review_markdown: str | None = Field(
        default=None, description="Rendered Markdown review (None until reviewed)."
    )
    created_at: datetime
    original_filename: str | None = None
    delta: PortalDeltaReceipt | None = Field(
        default=None,
        description="I2 delta receipt (KD18 P5) for a project submission — "
        "counters + staleness; null for a non-project submission.",
    )
    own_feedback: FeedbackTouch | None = Field(
        default=None,
        description="This student's own answer about this review (task 05); "
        "null when they have not answered, and on a submission that carries no "
        "review to answer about. Nobody else's answer is ever served here.",
    )
    rejection: PortalRejection | None = Field(
        default=None, description="Why the attempt was refused; null if it was not."
    )
    billing_note: PortalBillingNote | None = Field(
        default=None,
        description="BIL-E: the review cost more than was charged to the "
        "student — more than the units held for it, or than the price shown "
        "before the submission — and the platform took the rest; null "
        "otherwise, and always when the author pays.",
    )
    not_opened: list[PortalNotOpened] = Field(
        default_factory=list,
        description="Files skipped during checking — also on a passing attempt.",
    )
    recovered_encoding: str | None = Field(
        default=None,
        description="How the submitted file was read: ``utf-8`` when its "
        "bytes decoded directly, another encoding name when recovery "
        "established one and the review was written from that reading, or "
        "null when the question does not apply (an archive recovers its "
        "members individually; a document arrives already decoded).",
    )
    attempt_no: int | None = Field(
        default=None,
        description=(
            "Which attempt at the task this submission is: 1 for the first "
            "reviewed attempt. Null for a submission made before attempts were "
            "counted."
        ),
    )


class AuthorSubmissionStudent(BaseModel):
    """The student a submission belongs to, as the author's screen names them."""

    student_id: uuid.UUID = Field(description="Student primary key.")
    display_name: str | None = Field(
        default=None, description="Display name of the student, if one was set."
    )


class AuthorStudentHeader(AuthorSubmissionStudent):
    """The student at the head of the author's submissions list."""

    login: str | None = Field(
        default=None,
        description="Portal login of the student; null when no portal "
        "credential was provisioned. Same source as GET /students.",
    )


class AuthorStudentEnrollment(BaseModel):
    """A course the student is enrolled in, for the head of the list."""

    course_id: uuid.UUID = Field(description="Root CourseNode id of the course.")
    course_title: str = Field(description="Title of the course.")
    enrolled_at: datetime = Field(description="When the student was enrolled.")


class AuthorSubmissionBase(BaseModel):
    """The fields a submission row and a submission detail have in common.

    Never serialised on its own: the two author responses extend it. The
    investigation trace (``safety_result``, ``sanity_result``, the raw
    ``review_result``), the job, the storage key and every cost figure are
    deliberately absent from both responses.
    """

    id: uuid.UUID = Field(description="Submission id.")
    attempt_no: int | None = Field(
        default=None,
        description="Which attempt at the task this submission is (1 for the "
        "first reviewed one); null for a submission made before attempts were "
        "counted or one that took no number (refused, off-task, failed).",
    )
    previous_submission_id: uuid.UUID | None = Field(
        default=None,
        description="The student's latest earlier reviewed attempt at the same "
        "task; null for the first.",
    )
    created_at: datetime = Field(description="When the work was submitted.")
    reviewed_at: datetime | None = Field(
        default=None,
        description="When the review was written: the completion time of the "
        "processing job that wrote it. Null while there is no review, and "
        "when the job is not known to have finished.",
    )
    course_id: uuid.UUID = Field(description="Root CourseNode id of the course.")
    course_title: str = Field(description="Title of the course.")
    task_document_id: uuid.UUID = Field(
        description="AuthoredDocument id of the task the work answers."
    )
    task_title: str = Field(
        description="Label of the task: the name its author gave it, else its "
        "summary's title, else its file name, else a derived "
        "'<source type> #<order>'."
    )
    task_type: str | None = Field(
        default=None,
        description="Kind of the task (short_task, task, project, test).",
    )
    status: str = Field(description="Lifecycle milestone of the submission.")
    presentation: PortalPresentation = Field(
        description="What to say about this attempt: the very answer the "
        "student's portal shows, with 'awaiting_author_funds' when the review "
        "waits for the author's units."
    )
    score: int | None = Field(default=None, description="Final 0-100 grade, if any.")
    rejection: PortalRejection | None = Field(
        default=None, description="Why the attempt was refused; null if it was not."
    )
    not_opened: list[PortalNotOpened] = Field(
        default_factory=list,
        description="Files skipped during checking, also on a passing attempt.",
    )
    recovered_encoding: str | None = Field(
        default=None,
        description="Encoding the submitted file was read as: 'utf-8' when read "
        "directly, another name when recovered, null when it does not apply.",
    )
    is_repeat_copy: bool = Field(
        description="True when this review is a copy of the earlier review of "
        "the very same work (the work did not change), not a new evaluation."
    )
    review_language: str | None = Field(
        default=None,
        description="Language of the review, three-letter code as stored: the "
        "review's own, else the language requested for the submission.",
    )
    original_filename: str | None = Field(
        default=None, description="Name of the submitted file."
    )


class AuthorSubmissionListItem(AuthorSubmissionBase):
    """One submission in the author's list of a student's work."""

    passed: bool | None = Field(
        default=None,
        description="Whether the work was accepted, as the student's portal "
        "reads it; null while there is no verdict.",
    )


class AuthorStudentSubmissions(BaseModel):
    """GET /students/{student_id}/submissions: a student's work, newest first."""

    student: AuthorStudentHeader = Field(description="The student.")
    enrollments: list[AuthorStudentEnrollment] = Field(
        description="Courses the student is enrolled in, oldest enrollment first."
    )
    items: list[AuthorSubmissionListItem] = Field(
        description="The page of submissions, newest first."
    )
    total: int = Field(description="Submissions matching the filter, all pages.")
    limit: int = Field(description="Page size that was applied.")
    offset: int = Field(description="Submissions skipped before this page.")


class AuthorPassRule(BaseModel):
    """The pass rule that decided a criteria-judged review, as it was recorded."""

    basis: str = Field(
        description="Branch of the rule that decided: author_musts_met, "
        "author_musts_unmet, author_musts_below_threshold, "
        "no_author_musts_passed or no_author_musts_failed."
    )
    threshold: int = Field(
        description="Pass threshold of that branch, whole percent (70 or 80)."
    )
    required_musts: int | None = Field(
        default=None,
        description="How many criteria the author made mandatory for the pass "
        "(must_by_author) in the list the work was judged against; 0 for a "
        "branch without them; null when the list cannot be read.",
    )


class AuthorCriterionVerdict(BaseModel):
    """The verdict on one criterion or mandatory point of the judged list."""

    item_id: str = Field(description="Identifier within the list: 'c3' or 'c3.p2'.")
    item_kind: Literal["criterion", "point"] = Field(
        description="Whether the item is a criterion or a mandatory point of one."
    )
    text: str = Field(description="The criterion's or point's text, as judged.")
    weight: Literal["must", "should", "may"] | None = Field(
        default=None, description="Weight category; null for a point."
    )
    must_by_author: bool = Field(
        description="True when the author made this 'must' mandatory for the "
        "pass themselves; false for everything else, a point included."
    )
    verdict: Literal["met", "not_met", "unconfirmed"] = Field(
        description="'met'; 'not_met'; or 'unconfirmed': the model said met "
        "and no line of the work bore it out, which counts as met for the "
        "score and the pass."
    )
    quote: str | None = Field(
        default=None, description="The evidence quoted from the work, if any."
    )
    quote_line_start: int | None = Field(
        default=None,
        description="First line of the quote in the file, from 1; null for a "
        "document, or without a quote.",
    )
    missing: str | None = Field(
        default=None, description="What is missing, for a 'not_met'."
    )
    remark_state: Literal["new", "open", "fixed", "broken"] | None = Field(
        default=None,
        description="State of the remark against the student's previous "
        "attempt: new, open (still not credited), fixed, broken (credited "
        "before, not now); null when credited now and before or without "
        "comparison.",
    )


class AuthorSubmissionDetail(AuthorSubmissionBase):
    """GET /students/{student_id}/submissions/{submission_id}: one work, whole."""

    student: AuthorSubmissionStudent = Field(description="The student.")
    verdict: PortalVerdict | None = Field(
        default=None, description="Verdict as the student's portal reads it."
    )
    structure: ReviewStructureV1 | None = Field(
        default=None,
        description="The review as data, in the student's language (schema "
        "version 1); null for a review written before the rebuild.",
    )
    review_markdown: str | None = Field(
        default=None, description="Rendered Markdown review, once reviewed."
    )
    delta: PortalDeltaReceipt | None = Field(
        default=None,
        description="Comparison with the project's base, for a project "
        "submission built on one; null otherwise.",
    )
    own_feedback: FeedbackTouch | None = Field(
        default=None,
        description="The student's own answer about this review; null when "
        "they have not answered.",
    )
    pass_rule: AuthorPassRule | None = Field(
        default=None,
        description="The pass rule that decided the verdict; null for a test "
        "and for a review written before the rule was recorded.",
    )
    criteria: list[AuthorCriterionVerdict] = Field(
        description="Verdict on each criterion and mandatory point, in the "
        "order of the list the work was judged against; empty when the review "
        "has none (old review, test, refused work)."
    )


class AuthorSubmissionFileLink(BaseModel):
    """A short-lived link to download the submitted file."""

    url: str = Field(description="Temporary download link; do not store it.")
    expires_at: datetime = Field(description="When the link stops working.")


# ── The author's overview of a course's homework (M-10) ─────────────────────


class CourseHomeworkTaskRef(BaseModel):
    """A task of the course as the author sees it in the panel."""

    task_id: uuid.UUID = Field(description="The task (the authored document).")
    title: str = Field(
        description="The task's name, as the student's course tree shows it."
    )
    task_type: Literal["test", "short_task", "task", "project"] = Field(
        description="What kind of work is expected."
    )
    node_id: uuid.UUID = Field(description="The course node the task hangs on.")
    node_title: str = Field(description="That node's name.")


class CourseHomeworkCriterion(BaseModel):
    """One criterion of the list in force that students most often miss."""

    criterion_id: str = Field(description="The criterion's id within its list.")
    text: str = Field(description="The criterion as the list words it.")
    weight: Literal["must", "should"] = Field(
        description="Its weight; a 'may' is never listed."
    )
    not_met_students: int = Field(
        description="Students whose LAST attempt did not meet it."
    )
    judged_students: int = Field(
        description="Students whose last attempt was judged against this list "
        "(the base of the share): an attempt judged against an earlier list, "
        "and an attempt a test or an old review left without verdicts, is not "
        "among them."
    )
    share: float = Field(
        description="not_met_students / judged_students, 0..1, two decimals."
    )


class CourseHomeworkAttemptsToPass(BaseModel):
    """The number of the first passed attempt, over the students who passed."""

    median: float = Field(description="Median, e.g. 2 or 2.5.")
    mean: float = Field(description="Mean, two decimals.")


class CourseHomeworkTaskSummary(CourseHomeworkTaskRef):
    """Results of the course's students on one task."""

    students_submitted: int = Field(
        description="Students with at least one attempt (a submission that got a "
        "review)."
    )
    submissions: int = Field(description="Attempts of all those students.")
    pass_share: float | None = Field(
        description="Share of those students who have a passed attempt, 0..1, "
        "two decimals; null when nobody submitted."
    )
    average_score: float | None = Field(
        description="Mean of each student's best score, two decimals; null when "
        "no attempt has a score."
    )
    attempts_to_pass: CourseHomeworkAttemptsToPass | None = Field(
        description="Median and mean of the number of the first passed attempt; "
        "null when nobody passed."
    )
    hardest_criteria: list[CourseHomeworkCriterion] = Field(
        description="Up to three 'must' and 'should' criteria of the list in "
        "force that students most often miss in their last attempt, the most "
        "missed first; empty for a test, for a task with no list in force and "
        "when nothing is missed."
    )


class CourseHomeworkSummary(BaseModel):
    """GET /nodes/{course_id}/homework/summary: the course's results by task."""

    course_id: uuid.UUID = Field(description="The course (its root node).")
    course_title: str = Field(description="The course's name.")
    include_test_students: bool = Field(
        description="Whether service students are counted (the request's flag)."
    )
    excluded_test_students: int = Field(
        description="Service students with an attempt in the course who are left "
        "out of these numbers; 0 when they are included."
    )
    tasks: list[CourseHomeworkTaskSummary] = Field(
        description="Every task of the course where a work is expected, in the "
        "course's order."
    )


class CourseHomeworkStudent(BaseModel):
    """A row of the table: the identity the student roster shows."""

    student_id: uuid.UUID = Field(description="The student.")
    display_name: str | None = Field(description="Display name, if any.")
    login: str | None = Field(description="Portal login, null without a credential.")


class CourseHomeworkCell(BaseModel):
    """One student's standing on one task."""

    state: Literal["not_submitted", "in_review", "passed", "not_passed"] = Field(
        description="passed — a passed attempt exists; else in_review — a "
        "submission is in the work (held ones too); else not_passed — attempts "
        "and none passed; else not_submitted."
    )
    best_score: int | None = Field(
        description="The best score of the student's attempts; null without one."
    )
    attempts: int = Field(description="Attempts of the student at the task.")
    last_submitted_at: datetime | None = Field(
        description="When the student last submitted the task (an attempt or a "
        "submission in the work); null when never."
    )


class CourseHomeworkStudentRow(CourseHomeworkStudent):
    """A student and their cell on every task of the course."""

    cells: dict[uuid.UUID, CourseHomeworkCell] = Field(
        description="Cells keyed by task_id; every task of the response's "
        "`tasks` has one."
    )


class CourseHomeworkTable(BaseModel):
    """GET /nodes/{course_id}/homework/students: students by tasks."""

    course_id: uuid.UUID = Field(description="The course (its root node).")
    course_title: str = Field(description="The course's name.")
    include_test_students: bool = Field(
        description="Whether service students are rows (the request's flag)."
    )
    excluded_test_students: int = Field(
        description="Service students who would be rows and are left out; 0 when "
        "they are included."
    )
    tasks: list[CourseHomeworkTaskRef] = Field(
        description="The columns: the same tasks, in the same order, as the summary."
    )
    students: list[CourseHomeworkStudentRow] = Field(
        description="The page of rows: students enrolled in the course and those "
        "who submitted without enrolling, by name."
    )
    total: int = Field(description="Rows of the table, all pages.")
    limit: int = Field(description="Page size that was applied.")
    offset: int = Field(description="Rows skipped before this page.")


class PortalBaseDownload(BaseModel):
    """Presigned download of a project task's active base ORIGINAL (KD18 P5).

    The student downloads the AUTHOR's original base archive (not the normalized
    snapshot, KD17) to build their submission. Served on demand by the portal
    base route so the tree descriptor stays cheap — no presigned URL is baked
    into every task node. The active base is the latest READY version.
    """

    original_url: str = Field(
        description="Fresh presigned GET of the active (latest READY) base "
        "original archive."
    )


class PortalMediaResponse(BaseModel):
    """How to render a material to the student (Phase 6 T3).

    A single descriptor the portal SPA branches on (KD17). ``kind``:

    - ``external`` — YouTube/web: ``url`` is the original external link
      (never proxied through S3).
    - ``file`` — an uploaded file: ``url`` is a fresh presigned-GET on the
      object (flat 300-min TTL, KD17). A text saved in an old encoding is given
      by its UTF-8 copy, anything else by the original.
    - ``slides`` — presentation: ``slide_urls`` is the ordered list of fresh
      presigned-GET URLs for the persisted WebP renders (empty for a
      presentation ingested before T3 — never an error).

    Deliberately minimal and forward-extensible (T4 informs the final shape).
    """

    kind: Literal["external", "file", "slides"] = Field(
        description="Render mode the portal branches on."
    )
    url: str | None = Field(
        default=None,
        description="External link (kind=external) or presigned-GET URL "
        "(kind=file). None for kind=slides.",
    )
    slide_urls: list[str] | None = Field(
        default=None,
        description="Ordered presigned-GET URLs for the slide WebPs "
        "(kind=slides only; empty list for a pre-T3 presentation). None "
        "otherwise.",
    )


# --- Portal materials-listing (Phase 6 T4a, KD17) ---


class PortalCourseListItem(BaseModel):
    """One enrolled course on the portal landing list (Phase 6 T4a c1).

    Bare by design — no counts, no peeking into the tree: the first screen is
    cheap, and the material tree is a separate per-course call. Enrollment IS
    the visibility gate (publish-gate A, KD17): the list is exactly the
    student's active enrollments.

    The course language is NOT here even though this is the course card: it is
    read where it is used, and the submission form that needs it lives on the
    material tree, so ``PortalMaterialTreeNode.default_language`` carries it
    (step Д) rather than a second screen holding a value for the first one.
    """

    id: uuid.UUID
    title: str = Field(description="Course (root CourseNode) title.")


class PortalAttemptResult(BaseModel):
    """A single attempt's curated outcome (Phase 6 T4a c2 overlay).

    Carried by ``last`` and ``best`` in the task overlay. Only the score and
    the curated verdict: the internal trace is never here, and neither is the
    review structure — an overlay is a summary, and the structure is the whole
    review, which belongs in the detail view.
    """

    score: int | None = Field(
        default=None, description="Final 0-100 grade, if reviewed."
    )
    verdict: PortalVerdict | None = Field(default=None)


class PortalSubmissionOverlay(BaseModel):
    """Per-task submission overlay for the materials tree (Phase 6 T4a c2).

    Computed from the student's OWN active (non-deleted) submissions on the
    task — one query per course, grouped in Python (no N+1).
    """

    presentation: PortalPresentation | None = Field(
        default=None,
        description="What to say about the LATEST attempt (mentor-rebuild task "
        "03) — the same answer the attempts list carries for it. Null when "
        "there are no attempts.",
    )
    last: PortalAttemptResult | None = Field(
        default=None,
        description="The latest attempt's curated result (present iff ≥1 attempt).",
    )
    best: PortalAttemptResult | None = Field(
        default=None,
        description="The highest-scored REVIEWED attempt with a non-null score "
        "(pending / null-score attempts never compete). Absent when no attempt "
        "has a usable score yet; equals ``last`` when there is exactly one.",
    )


class PortalTaskBase(BaseModel):
    """Active base-archive descriptor for a project task (KD18 P5).

    Attached to a project ``PortalMaterialItem`` when a base version exists.
    ``state == 'ready'`` describes the active (latest READY) version: the
    student may submit and ``snapshot_hash`` is the auto-echo source the portal
    sends back on submit. ``pending`` / ``failed`` describes the latest version
    when none is READY yet — submit is blocked and ``snapshot_hash`` is null.

    A project task with NO base attached carries ``base = null`` on the item —
    a DISTINCT state (submit allowed, everything is new), never collapsed into
    a non-ready ``state``.
    """

    version: int = Field(description="1-based version of the described base.")
    snapshot_hash: str | None = Field(
        default=None,
        description="Echo-match hash of the active READY base (the portal sends "
        "it back automatically on submit); null unless ``state`` is ``ready``.",
    )
    state: Literal["pending", "ready", "failed"] = Field(
        description="Lifecycle of the described base version."
    )


class PortalMaterialFile(BaseModel):
    """A data file of a task: what the student's program reads."""

    id: uuid.UUID = Field(
        description="Give it to GET /portal/materials/{id} for a download link."
    )
    label: str = Field(
        description="The name its author gave the file, else its filename."
    )
    filename: str | None = Field(description="The name it is downloaded under.")


class PortalMaterialItem(BaseModel):
    """One document in the course tree — a reading material or a task.

    ``kind`` discriminates (mirroring the T3 descriptor so the FE consumes one
    flat contract): ``material`` (``task_type`` IS NULL) carries no overlay;
    ``task`` (``task_type`` IS NOT NULL) carries the submission overlay, and its
    ``description`` is its author's words only.
    ``task_type`` and ``base`` (KD18 P5) let the portal render the project
    affordance (base download + echo) without a second call.
    ``pass_threshold``, ``has_required_criteria``, ``duration_sec``,
    ``slide_count`` and ``question_count`` say what the step is before it is
    opened; null means the server does not know, and nothing is to be shown.
    """

    id: uuid.UUID
    kind: Literal["material", "task"] = Field(
        description="``task`` if the document is a submittable assignment "
        "(task_type IS NOT NULL), else ``material``.",
    )
    label: str = Field(
        description="Display label: the name the author gave the document, else "
        "the title of its summary, else the filename, else "
        "``{source_type} #{order}``."
    )
    description: str | None = Field(
        default=None,
        description="What the document is about. A reading material: from its "
        "summary. A task: the paragraph its author started with «Коротко:», as "
        "plain text of at most 600 characters. Null without one.",
    )
    source_type: str = Field(
        description="video / presentation / text / web / audio / code / "
        "test_object / data. A ``data`` step is a data file with no task before it."
    )
    order: int = Field(description="0-based position among sibling documents.")
    task_type: str | None = Field(
        default=None,
        description="Assignment type when ``kind=task`` (e.g. ``project``); null "
        "for a material.",
    )
    purpose: MaterialPurpose | None = Field(
        default=None,
        description="What the step is for, in its author's word: a code to put into "
        "words. Null when the author did not say: name the step by its kind.",
    )
    base: PortalTaskBase | None = Field(
        default=None,
        description="Active base descriptor (KD18 P5) — present only for a "
        "project task WITH a base; null for a base-less project task, a "
        "non-project task, or a material.",
    )
    overlay: PortalSubmissionOverlay | None = Field(
        default=None,
        description="Submission overlay — present iff ``kind=task``, else null.",
    )
    test_form: bool = Field(
        default=False,
        description="True when this task is a test answered with the test form "
        "(task 07): show the questions of GET /portal/tasks/{id}/test instead of "
        "a file upload. False for every other document — and for a test while "
        "tests are still answered with a file.",
    )
    pass_threshold: int | None = Field(
        default=None,
        description="The score that passes this task, whole percent. A test: the "
        "pass mark of its latest published version, null when its author set "
        "none. Null for a material.",
    )
    has_required_criteria: bool = Field(
        default=False,
        description="True when the task has criteria its author made mandatory: "
        "the score alone does not pass it.",
    )
    duration_sec: int | None = Field(
        default=None, description="A video's length in whole seconds."
    )
    slide_count: int | None = Field(
        default=None, description="How many slides a presentation has."
    )
    question_count: int | None = Field(
        default=None,
        description="How many questions the latest published version of a test has.",
    )
    opened: bool = Field(
        default=False,
        description="True once this student has opened the document by GET "
        "/portal/materials/{id}. Always false for a test written in the system: "
        "that route does not give it, and ``overlay`` says where the student "
        "stands with it.",
    )
    files: list[PortalMaterialFile] = Field(
        default_factory=list,
        description="The data files of a task answered with a file, in their "
        "order: those that stand after it, up to the next such task. They are "
        "not steps themselves. Empty for every other document.",
    )


class PortalMaterialTreeNode(BaseModel):
    """Recursive course-tree node, curated for the portal (Phase 6 T4a c2).

    Narrower than the author-facing ``NodeWithDocumentsResponse``: only
    id / title / order + children + documents (no content_hash, summary_status,
    per-node language, timestamps) — with one addition in step Д, the COURSE
    language on the root, because the submission form that needs it lives on
    this tree and nowhere else. Soft-deleted nodes / documents and non-READY
    documents are filtered out before projection (publish-gate A + READY-only).
    """

    id: uuid.UUID
    title: str = Field(description="Node title.")
    order: int = Field(description="0-based position among siblings.")
    default_language: str | None = Field(
        default=None,
        description="Course language (ISO 639-3) — set on the ROOT of the "
        "tree, null on every child.",
    )
    documents: list[PortalMaterialItem] = Field(
        default_factory=list,
        description="READY documents directly on this node (materials + tasks).",
    )
    children: list[PortalMaterialTreeNode] = Field(
        default_factory=list,
        description="Child nodes, recursively nested.",
    )


# ── Billing terms consent (BIL-A) ──────────────────────────────────────


class BillingTermsResponse(BaseModel):
    """GET /portal/billing/terms, GET /billing/terms: the billing terms in force
    and the holder's (the student's, the author's) standing with them."""

    terms_version: str = Field(
        description="Revision of the billing terms in force: the date it took "
        "effect, YYYY-MM-DD."
    )
    consent_required: bool = Field(
        description="True when the holder has not agreed to this revision yet."
    )
    consented_at: datetime | None = Field(
        default=None,
        description="When the holder agreed to this revision; null while not.",
    )


class BillingConsentRequest(BaseModel):
    """POST /portal/billing/consent, POST /billing/consent: the student (the
    author) agrees to the terms shown."""

    terms_version: str = Field(
        max_length=32,
        description="The revision the holder was shown; must be the one in "
        "force (409 otherwise).",
    )
    text_sha256: str = Field(
        pattern=r"^[0-9a-f]{64}$",
        description="SHA-256 (lowercase hex) of the terms text shown to the holder.",
    )


class BillingConsentResponse(BaseModel):
    """The recorded consent (201 when new, 200 when it was given before)."""

    terms_version: str = Field(description="The revision agreed to.")
    consented_at: datetime = Field(description="When the holder agreed.")


# ── Payments (BIL-PAY) ─────────────────────────────────────────────────


class BillingPackageResponse(BaseModel):
    """One package on sale: its units and prices — never a provider's id."""

    id: str = Field(description="The package's id; name it to open a checkout.")
    units: int = Field(description="Units the package brings (a whole number).")
    prices_minor: dict[str, int] = Field(
        description="Price per currency (ISO 4217) in its minor units (cents); "
        "EUR always."
    )
    validity_months: int = Field(
        description="How long the package's units are valid from the day of "
        "purchase, in months."
    )


class BillingPurchaseState(BaseModel):
    """Whether the holder asking may buy now, through the default provider."""

    open: bool = Field(description="True when a checkout would be opened.")
    reason: Literal["payment_unavailable", "purchase_not_open"] | None = Field(
        description="Why it is closed; null when open. payment_unavailable: no "
        "payment provider is switched on, or sales are closed; purchase_not_open: "
        "a test purchase (the provider is in test mode, or purchases are for "
        "marked accounts only) and "
        "the holder's account is not marked (the screen says the purchase is not "
        "open yet)."
    )


class BillingPackagesResponse(BaseModel):
    """GET /portal/billing/packages, GET /billing/packages: the packages on
    sale, and whether the holder asking may buy them now."""

    packages: list[BillingPackageResponse] = Field(
        description="In the catalog's order; empty while nothing is on sale."
    )
    purchase: BillingPurchaseState


class BillingCheckoutRequest(BaseModel):
    """POST /portal/billing/checkout, POST /billing/checkout: open a checkout."""

    model_config = ConfigDict(extra="forbid")

    package_id: str = Field(
        min_length=1, max_length=64, description="A package on sale."
    )
    provider: str | None = Field(
        default=None,
        min_length=1,
        max_length=32,
        description="A payment provider switched on; the default one when omitted.",
    )


class BillingCheckoutResponse(BaseModel):
    """The checkout opened: where the payer goes to pay."""

    provider: str = Field(description="The payment provider of the checkout.")
    checkout_id: str = Field(description="The provider's id of the checkout.")
    checkout_url: str = Field(description="Open it to pay.")
    checkout_ref: uuid.UUID = Field(
        description="The platform's own number of the checkout: the last "
        "segment of the address the payer comes back to "
        "({billing page}/checkouts/{checkout_ref}); ask its state by it."
    )


class BillingNextExpiry(BaseModel):
    """The units that burn first, and the day they do."""

    units: int = Field(description="Free units that burn on that day.")
    expires_on: date = Field(description="The day they burn (UTC).")


class BillingBalanceResponse(BaseModel):
    """GET /billing/balance, GET /portal/billing/balance: where the holder's
    units stand. Units only."""

    balance: int = Field(
        description="Units of valid batches (reserved and held ones included)."
    )
    reserved: int = Field(description="Units reserved for actions under way.")
    held: int = Field(
        description="Units held while a refund is reviewed or a dispute lasts."
    )
    available: int = Field(
        description="balance - reserved - held: what a new action can use."
    )
    difference: int = Field(
        description="Units owed (an author's actions that cost more than was "
        "available); always 0 for a student."
    )
    next_expiry: BillingNextExpiry | None = Field(
        description="The free units that burn first; null when none will."
    )


class BillingStatementAction(BaseModel):
    """The action units moved for."""

    kind: str = Field(description="review | processing | task_preparation.")
    id: str = Field(description="The action's key.")


class BillingStatementItem(BaseModel):
    """One line of the statement."""

    at: datetime = Field(description="When the units moved.")
    kind: StatementLineKind = Field(
        description="What happened: the key the screen translates."
    )
    affects_balance: bool = Field(
        description="True when the line changes the balance: a credit, or "
        "units taken out of a batch (a charge, an expiry, a refund, a dispute "
        "lost, a difference repaid)."
    )
    units: int = Field(
        description="affects_balance: signed by the change, + came in, - went "
        "out. Otherwise a positive amount: held or freed (a refund's or a "
        "dispute's hold and its release), covered (by a benefit, by the "
        "platform), a difference arisen or annulled."
    )
    balance_after: int = Field(
        description="The balance after the line; a line that does not affect "
        "the balance leaves it as it was."
    )
    action: BillingStatementAction | None = Field(
        description="The action the units moved for; null when none."
    )


class BillingStatementResponse(BaseModel):
    """GET /billing/statement, GET /portal/billing/statement: the holder's
    movements of units, the newest first. Reserving and releasing a reserve
    are not lines (the current reserve is in the balance)."""

    items: list[BillingStatementItem]
    next_cursor: str | None = Field(
        description="Pass it as cursor for the next page; null on the last."
    )


class BillingSpendingPeriod(BaseModel):
    """The period of a spending report: inclusive UTC dates."""

    model_config = ConfigDict(populate_by_name=True)

    from_date: date = Field(alias="from", description="The first day, UTC.")
    to_date: date = Field(alias="to", description="The last day, UTC (included).")


class BillingSpendingUnits(BaseModel):
    """Units charged and units borne by someone else, of some actions."""

    billed_units: int = Field(
        description="Charged to the author: debit + difference (a difference "
        "is charged too, repaid later)."
    )
    covered_units: int = Field(
        description="Borne by the author's benefit or by the platform: shown "
        "apart, never charged."
    )


class BillingSpendingTask(BillingSpendingUnits):
    """A homework task: the reviews of its students' work and its preparation."""

    authored_document_id: uuid.UUID
    title: str | None = Field(description="The task's title, else its file name.")
    reviews: int = Field(description="How many reviews were charged or covered.")


class BillingSpendingCourse(BillingSpendingUnits):
    """A course: its actions by kind (of the billed units), and its tasks."""

    course_node_id: uuid.UUID
    title: str | None
    reviews_units: int = Field(description="Billed for students' reviews.")
    processing_units: int = Field(description="Billed for processing materials.")
    preparation_units: int = Field(description="Billed for preparing tasks.")
    tasks: list[BillingSpendingTask] = Field(
        description="The course's homework tasks with reviews or preparations; "
        "processing is the course's, not a task's."
    )


class BillingSpendingResponse(BaseModel):
    """GET /billing/spending: what the author's actions cost them, in units.

    Units only, never dollars. Purchases, refunds, expiry and reserves are not
    spending. A student's review the author pays for under a payment rule is
    under its task.
    """

    period: BillingSpendingPeriod
    charging_enabled: bool = Field(
        description="Charging applies to the author's account (every account, "
        "or a marked one): while false nothing is charged and every number is 0."
    )
    totals: BillingSpendingUnits
    courses: list[BillingSpendingCourse]
    unlinked: BillingSpendingUnits = Field(
        description="Actions that lead to no course (a deleted row): kept, not lost."
    )


class BillingMoneyAmount(BaseModel):
    """Money in one currency, in minor units of it (cents)."""

    currency: str = Field(description="ISO 4217 code of the batch's currency.")
    amount_minor: int = Field(description="Whole minor units, rounded once, half up.")


class BillingMoneyFigures(BaseModel):
    """What students paid for some reviews from their own accounts."""

    reviews: int = Field(description="Different reviews with a debit in the period.")
    units: int = Field(
        description="Units debited from the students' accounts for them: the "
        "units of paid batches and `gift_units` together."
    )
    money: list[BillingMoneyAmount] = Field(
        description="The students' money by the price of the batch each debit "
        "was taken from, per currency (sorted by code); refunds are not "
        "subtracted."
    )
    gift_units: int = Field(
        description="Units taken from batches without money (a gift, or a "
        "marked test purchase): not in `money`."
    )


class BillingMoneyStudent(BillingMoneyFigures):
    """A student of a course: what they paid for reviews of it."""

    student_id: uuid.UUID
    display_name: str | None = Field(
        description="The student's name; null for a deleted student."
    )
    deleted: bool = Field(description="The student has been deleted.")


class BillingMoneyCourse(BillingMoneyFigures):
    """A course: what its students paid for reviews, and each of them."""

    course_node_id: uuid.UUID
    title: str | None
    students: list[BillingMoneyStudent] = Field(
        description="Students with reviews in the period, by units, the biggest first."
    )


class BillingMoneyTotals(BillingMoneyFigures):
    """All the tenant's students' money in the period."""

    excluded_test_reviews: int = Field(
        description="Reviews of service students, left out of everything else."
    )


class BillingStudentsMoneyResponse(BaseModel):
    """GET /billing/students-money: what students paid for reviews, by course.

    Only reviews a student paid from their own account; a review the author
    pays for under a rule is not here. Service students are left out.
    """

    model_config = ConfigDict(populate_by_name=True)

    from_date: date = Field(alias="from", description="The first day, UTC.")
    to_date: date = Field(alias="to", description="The last day, UTC (included).")
    totals: BillingMoneyTotals
    courses: list[BillingMoneyCourse] = Field(
        description="Courses with reviews in the period, by units, the biggest first."
    )
    unlinked: BillingMoneyFigures = Field(
        description="Reviews that lead to no course of the author (a deleted "
        "row): in the totals, in no course, kept not lost."
    )


class BillingCheckoutStateResponse(BaseModel):
    """GET /billing/checkouts/{checkout_ref}, GET /portal/billing/checkouts/
    {checkout_ref}: where a checkout stands. Coming back from the provider
    proves no payment; this does."""

    state: Literal["pending", "credited", "failed"] = Field(
        description="pending: no purchase yet (ask again; it stays pending if "
        "the payer never paid, and also when the purchase is recorded as not "
        "credited, for a person to settle); credited: the package's units "
        "arrived; failed: the provider reported the payment failed (no "
        "provider reports it yet)."
    )
    package_id: str = Field(description="The package of the checkout.")
    units: int | None = Field(
        description="Credited: the units the purchase brought; null otherwise."
    )
    balance_after: int | None = Field(
        description="Credited: the units available now; null otherwise."
    )


# ── Public numbers (BIL-PUBLIC-NUMBERS) ──────────────────────────────


class _PublicShape(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PublicRules(_PublicShape):
    reserve_multiplier: int = Field(
        description="A review's start holds this many times its expected cost."
    )


class PublicPackage(_PublicShape):
    """One package on sale in one currency."""

    id: str = Field(description="The package's id.")
    units: int = Field(description="Units the package brings.")
    price_minor: int = Field(description="Its price in minor units (cents).")
    currency: str = Field(description="ISO 4217; EUR always among the lines.")
    validity_months: int = Field(
        description="How long the units are valid from the day of purchase, in months."
    )
    tax_mode: Literal["inclusive", "exclusive"] | None = Field(
        description="inclusive: the tax is in the price; exclusive: the tax is "
        "added on top (as the product is set up at the merchant of record); "
        "null: not stated."
    )


class PublicActual(_PublicShape):
    """The actual cost of one finished review, in units."""

    min: int | None
    typical: int | None = Field(
        description="The median, rounded as a charged fact is (a half up)."
    )
    max: int | None


class PublicStartThreshold(_PublicShape):
    """The price before a review (what the doors need available), in units."""

    typical: int | None = Field(description="The median, rounded up.")
    max: int | None


class PublicSmallestPackageReviews(_PublicShape):
    """How many reviews in a row the smallest package lets through."""

    low: int | None = Field(description="The least over the tasks of the sample.")
    typical: int | None = Field(description="With the typical price and cost.")
    high: int | None = Field(description="The most over the tasks of the sample.")


class PublicSample(_PublicShape):
    reviews: int = Field(description="Finished reviews with a cost in the sample.")
    window_days: int = Field(description="The sample's days before as_of.")
    includes_internal: bool = Field(
        description="The platform's own (test) students are in the sample."
    )


class PublicReviewGroup(_PublicShape):
    status: Literal["ready", "insufficient_data", "not_charged"] = Field(
        description="ready: the sample has at least the minimum of finished "
        "reviews with a fact; insufficient_data: fewer (numbers null; "
        "sample.reviews says how many); not_charged: this kind of review charges "
        "no units today (numbers null)."
    )
    actual: PublicActual
    start_threshold: PublicStartThreshold
    smallest_package_reviews: PublicSmallestPackageReviews
    sample: PublicSample


class PublicReviewCost(_PublicShape):
    homework: PublicReviewGroup = Field(description="Tasks and short tasks.")
    project: PublicReviewGroup = Field(description="Projects.")


class PublicNumbersResponse(_PublicShape):
    """GET /public/numbers: what a review costs and how far a package goes,
    from the platform's data; the same until the server's next start."""

    contract_version: int = Field(description="The version of this shape: 1.")
    as_of: datetime = Field(description="When the numbers were computed (UTC).")
    rules: PublicRules
    packages: list[PublicPackage] = Field(
        description="Packages on sale, fewest units first; a line per currency."
    )
    review_cost: PublicReviewCost
