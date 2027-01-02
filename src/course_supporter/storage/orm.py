"""SQLAlchemy ORM models for all project entities."""

import uuid
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, ClassVar

import uuid_utils as uuid7_lib
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    ColumnElement,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    and_,
    case,
    cast,
    func,
    inspect,
    literal,
    not_,
    or_,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from course_supporter.call_outcome import (
    CallOutcome,
    FundsDecision,
    RequestKind,
    SkipReason,
)
from course_supporter.cost_kinds import CostKind, TariffWindow
from course_supporter.criteria_kinds import (
    CRITERION_ID_PATTERN,
    POINT_ID_PATTERN,
    CriteriaLayer,
    RepeatReason,
    VerdictItemKind,
    VerdictValue,
    WeightCategory,
)
from course_supporter.criteria_list_state import CriteriaListState
from course_supporter.feedback_kinds import (
    FeedbackKind,
    FeedbackTargetKind,
    FeedbackValue,
)
from course_supporter.llm.finish_reason import FinishReason
from course_supporter.models.source import MaterialPurpose, MaterialState
from course_supporter.reference_kinds import ReferenceKind, ReferenceState
from course_supporter.remark_kinds import (
    COMMENT_MAX_CHARS,
    CommentAuthor,
    CommentKind,
    CommentTopic,
    RemarkState,
)
from course_supporter.storage.cascade import (
    ScrubCallable,
    scrub_authored_document,
    scrub_course_node,
    scrub_node_summary_final,
    scrub_node_summary_final_previous_snapshot,
    scrub_node_summary_raw,
)
from course_supporter.storage.processing_phase import (
    derive_processing_phase,
    is_awaiting_author,
)


class PendingJobNotLoadedError(RuntimeError):
    """Raised when ``AuthoredDocument.processing_phase`` is read without
    ``pending_job`` eager-loaded (Рат.6, L3).

    The property must never lazy-load ``pending_job``: under the async session
    that surfaces as a cryptic ``MissingGreenlet`` deep in the greenlet trace.
    This guard fails fast with the actual contract instead — every serialisation
    path MUST eager-load ``pending_job`` (selectinload / refresh /
    set_committed_value). The positive-control test proves all three mark the
    relationship loaded, so the guard cannot false-positive on a correct path.
    """


def _uuid7() -> uuid.UUID:
    """Generate a UUIDv7 (time-ordered) for use as default PK value."""
    return uuid.UUID(bytes=uuid7_lib.uuid7().bytes)


def _nullable_in(column: str, values: type[StrEnum]) -> str:
    """``CHECK`` body admitting NULL or one of an enum's values.

    Built from the enum so the ORM cannot drift from the Python vocabulary;
    the migration spells the same list out literally (a migration must not
    change when the code later does), and the DB test writes every member.
    """
    listed = ", ".join(f"'{member.value}'" for member in values)
    return f"{column} IS NULL OR {column} IN ({listed})"


def _one_of(column: str, values: type[StrEnum]) -> str:
    """``CHECK`` body admitting exactly one of an enum's values.

    The NOT NULL twin of :func:`_nullable_in`, with the same contract: built
    from the enum so the ORM cannot drift from the Python vocabulary, while
    the migration spells the same list out literally.
    """
    listed = ", ".join(f"'{member.value}'" for member in values)
    return f"{column} IN ({listed})"


class Base(DeclarativeBase):
    """Base class for all ORM models."""

    # ``eager_defaults=True`` makes SQLAlchemy populate server-generated
    # column values (``server_default``, ``onupdate``) on the in-memory
    # ORM instance at flush time via ``RETURNING`` — required for
    # async + Pydantic ``from_attributes`` serialization. Without it,
    # post-commit ``model_validate(orm_instance)`` triggers a sync
    # lazy-load on expired server-default columns (e.g. ``updated_at``)
    # outside the greenlet context → ``MissingGreenlet``.
    __mapper_args__ = {"eager_defaults": True}


class SoftDeleteMixin:
    """Universal soft-delete pattern (vision §3 KD3, KD12).

    Adds a nullable ``deleted_at`` timestamp to a mapped model. ``NULL``
    means the row is active; a non-null timestamp means soft-deleted.

    Cascade descendants are declared via ``__cascades_soft_delete_to__``
    — a list of model classes that ``CascadeDeleteService`` should also
    soft-delete when this entity is deleted. The skeleton is delivered
    in task 0.1 with empty lists; concrete cascades are wired
    per-entity in later phase tasks (1.x, 3.x, 4.x).

    Author-content scrubbing on delete is the responsibility of each
    entity's own deletion handler — vision KD3 lists per-entity scrub
    rules. This mixin only provides the ``deleted_at`` column and the
    cascade declaration hook.

    The accompanying Alembic migration adds:
      - ``deleted_at TIMESTAMPTZ NULL`` column on every soft-deletable table.
      - ``ix_<table>_active`` partial index on ``deleted_at IS NULL`` for
        cheap "active-only" queries.
      - ``BEFORE UPDATE`` trigger that blocks any UPDATE on already
        soft-deleted rows except ones that change *only* ``deleted_at``
        itself (allowing un-delete and idempotent re-delete via raw
        SQL). Repository-level idempotency is enforced earlier in
        ``SoftDeleteRepository.soft_delete``, so the trigger is a
        safety net for direct DB writes.
    """

    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        default=None,
        comment="Soft-delete timestamp (vision KD3). "
        "NULL = active; NOT NULL = soft-deleted.",
    )

    __cascades_soft_delete_to__: ClassVar[list[type]] = []
    """Descendant model classes that cascade-delete from this entity.

    Populated per-entity in subsequent phase tasks.
    """

    __scrub_callable__: ClassVar[ScrubCallable | None] = None
    """Per-class scrub callable for KD3 content-field clearing on cascade
    soft-delete (models-fix-3 — corrects Choice 1's root-only assertion).

    ``None`` (default) means this class contributes no scrub on cascade
    — appropriate for identification-only models (``APIKey``, ``Job``,
    ``Tenant``) and for entities whose scrub is wired Phase 2.x+
    (``DocumentSummary``, ``DocumentSegment`` — pipeline does not run
    in Phase 1, tables stay empty, cascade traversal through them is
    no-op anyway). Concrete scrub callables for ``CourseNode`` and
    ``AuthoredDocument`` are runtime-assigned at module bottom (same
    pattern as ``__cascades_soft_delete_to__``).

    :class:`CascadeDeleteService` reads this attribute via
    ``getattr(type(victim), "__scrub_callable__", None)`` for every
    victim in the cascade BFS — see :data:`ScrubCallable` for the
    dispatch semantics including the per-call override path.
    """


# ──────────────────────────────────────────────
# Multi-Tenant Auth
# ──────────────────────────────────────────────


class Tenant(SoftDeleteMixin, Base):
    __tablename__ = "tenants"
    __table_args__ = (
        Index(
            "ix_tenants_active",
            "deleted_at",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        CheckConstraint(
            "promotion_path IN ('own_course', 'school', 'author')",
            name="ck_tenants_promotion_path",
        ),
        {"comment": "Multi-tenant organizations"},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    name: Mapped[str] = mapped_column(String(200), unique=True)
    is_active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    webhook_url: Mapped[str | None] = mapped_column(
        String(2000),
        comment="Default webhook URL for homework submission results",
    )
    interface_language: Mapped[str | None] = mapped_column(
        String(10),
        comment="мова сторінок панелі автора, обрана автором; ISO 639-3, "
        "нормалізована на вході; NULL — ще не обирав",
    )
    promotion_path: Mapped[str | None] = mapped_column(
        String(20),
        comment="Promotion path the tenant belongs to (Б-4): own_course — the "
        "platform's own courses, school — a partner school (a legal person), "
        "author — an author who is a natural person. NULL = not set. Set by "
        "scripts/billing_admin.py set-promotion-path; read by the funnel. "
        "CHECK-guarded.",
    )

    # Relationships
    api_keys: Mapped[list["APIKey"]] = relationship(
        # KD-alpha: stripped ``delete-orphan`` so ORM-level ``session.delete``
        # cannot bypass the soft-delete cascade. Soft-deletion flows
        # exclusively through ``CascadeDeleteService`` per vision §3 KD3.
        back_populates="tenant",
        cascade="save-update, merge",
    )


class APIKey(SoftDeleteMixin, Base):
    __tablename__ = "api_keys"
    __table_args__ = (
        Index(
            "ix_api_keys_active",
            "deleted_at",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        {"comment": "Authentication keys with scope-based access control"},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE")
    )
    key_hash: Mapped[str] = mapped_column(
        String(64),
        unique=True,
        index=True,
        comment="SHA-256 hash of the API key. Raw key is never stored",
    )
    key_prefix: Mapped[str] = mapped_column(
        String(16),
        comment="First 8 chars of the key for identification in logs",
    )
    label: Mapped[str] = mapped_column(
        String(100),
        default="default",
        comment="Human-readable label to distinguish keys in UI and logs",
    )
    scopes: Mapped[list[Any]] = mapped_column(
        JSONB,
        default=list,
        comment="JSON array of granted scopes. "
        "Defined in config/auth.yaml, validated by AuthScope enum",
    )
    plan_id: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        server_default="basic",
        comment="Name of plan from config/auth.yaml — "
        "resolves to per-scope rate limits at runtime.",
    )
    is_active: Mapped[bool] = mapped_column(default=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    # Relationships
    tenant: Mapped["Tenant"] = relationship(back_populates="api_keys")


# ──────────────────────────────────────────────
# Course Tree (vision §2.2)
# ──────────────────────────────────────────────


class CourseNode(SoftDeleteMixin, Base):
    """Node in the course tree (recursive adjacency list).

    Root nodes (parent_id IS NULL) serve as "courses" — top-level
    entities owned by a tenant. Child nodes form an arbitrary-depth
    hierarchy for organising authored documents.
    """

    __tablename__ = "course_nodes"
    __table_args__ = (
        Index(
            "ix_course_nodes_active",
            "deleted_at",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index("uq_course_nodes_enroll_key", "enroll_key", unique=True),
        CheckConstraint(
            "enroll_key IS NULL OR parent_id IS NULL",
            name="ck_course_nodes_enroll_key_root",
        ),
        {
            "comment": (
                "Hierarchical course tree (vision §2.2). "
                "Root node (parent IS NULL) = course"
            ),
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True
    )
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("course_nodes.id", ondelete="CASCADE"),
        index=True,
        comment="Self-referential FK. NULL = root node (course level)",
    )
    title: Mapped[str] = mapped_column(String(500))
    description: Mapped[str | None] = mapped_column(Text)
    default_language: Mapped[str | None] = mapped_column(
        String(10),
        comment="Default language for materials under this subtree: ISO 639-3, "
        "normalized on entry. Usually set on the root (course) node; "
        "inherited by children and their materials unless overridden on "
        "the material itself.",
    )
    order: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        comment="Sibling sort key within parent. NULL = no preferred order, "
        "sorted last by created_at. Sort: ORDER BY order ASC NULLS LAST, "
        "created_at ASC.",
    )
    # Python type is ``str | None`` for compatibility with the
    # ``HashableEntity`` Protocol invariance (the Protocol declares
    # ``content_hash: str | None`` and all sibling hash-bearing models
    # use the same nullable Python type). DB layer is ``NOT NULL +
    # server_default`` so a runtime NULL is impossible — Phase 3.1 Q-G.
    content_hash: Mapped[str | None] = mapped_column(
        String(64),
        nullable=False,
        server_default=text(
            "'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855'"
        ),
        comment="Materialised content_hash (vision §3 KD9, SHA-256 hex). "
        "server_default = EMPTY_NODE_CONTENT_HASH (= compute_content_hash(b'', [])). "
        "Phase 3.1 commit 4 fixed the KD9 NULL-at-INSERT regression: "
        "empty CourseNodes now carry a defined empty-hash, not NULL. "
        "Recomputed at INSERT/UPDATE via ContentHashService.invalidate_up.",
    )
    enroll_key: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="Key of the course's self-enrollment link (O-1): a random "
        "URL-safe secret of at least 128 bits in "
        "{portal_base_url}/{tenant_id}/join/{key}. Root nodes only (CHECK); "
        "unique. NULL = self-enrollment closed. The author opens, rotates and "
        "closes it; enrollments already made are not affected.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    # Relationships
    tenant: Mapped["Tenant"] = relationship()
    parent: Mapped["CourseNode | None"] = relationship(
        back_populates="children",
        remote_side="CourseNode.id",
    )
    children: Mapped[list["CourseNode"]] = relationship(
        # KD-alpha: stripped ``delete-orphan`` (self-ref tree). Subtree
        # soft-deletion flows through ``CascadeDeleteService`` per
        # ``__cascades_soft_delete_to__ = [CourseNode, ...]``.
        back_populates="parent",
        cascade="save-update, merge",
    )
    documents: Mapped[list["AuthoredDocument"]] = relationship(
        # KD-alpha: stripped ``delete-orphan``. Document soft-deletion is
        # routed through ``delete_document`` → ``CascadeDeleteService``
        # so ``s3_cleanup`` enqueue and KD-β scrub stay in the loop.
        back_populates="node",
        cascade="save-update, merge",
        foreign_keys="AuthoredDocument.course_node_id",
        # The order every reader of a node's materials keeps, as
        # ``AuthoredDocumentRepository.get_for_node`` does: the author's
        # ``order``, then the older one, then the id.
        order_by="(AuthoredDocument.order, AuthoredDocument.created_at, "
        "AuthoredDocument.id)",
    )


class AuthoredDocument(SoftDeleteMixin, Base):
    """A single material attached to a node in the material tree.

    Separates raw (uploaded) and processed (ingested) layers with a
    pending "receipt" that tracks whether an ingestion job is in flight.
    State is derived via the ``state`` property — see ``MaterialState``.
    """

    __tablename__ = "authored_documents"
    __table_args__ = (
        Index(
            "ix_authored_documents_active",
            "deleted_at",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index(
            "ix_authored_documents_raw_hash",
            "raw_hash",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        CheckConstraint(
            _nullable_in("purpose", MaterialPurpose),
            name="ck_authored_documents_purpose",
        ),
        {
            "comment": "Authored documents (vision §1.2): "
            "raw uploads of video / audio / presentation / text / web sources",
        },
    )

    # Cascade engine FK disambiguation. AuthoredDocument carries two
    # FKs to ``course_nodes``: ``course_node_id`` (parent FK — the
    # tree edge) and ``course_root_id`` (KD-delta denormalized root
    # FK). Without this declaration ``cascade._resolve_cascade_columns``
    # cannot pick which to use when CourseNode → AuthoredDocument
    # cascades fire. Parent FK is the cascade-relevant one.
    __cascade_fk_from__: ClassVar[dict[str, str]] = {"CourseNode": "course_node_id"}

    def __repr__(self) -> str:
        return (
            f"<AuthoredDocument(id={self.id}, "
            f"source_type='{self.source_type}', "
            f"course_node_id={self.course_node_id})>"
        )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    course_node_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("course_nodes.id", ondelete="CASCADE"),
        index=True,
        comment="FK to parent CourseNode in the tree",
    )
    course_root_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("course_nodes.id", ondelete="CASCADE"),
        index=True,
        comment="Denormalised root CourseNode id (KD-delta). Computed via "
        "parent walk to root at INSERT/move; defensive default in "
        "AuthoredDocumentRepository.create() if caller omits.",
    )
    source_type: Mapped[str] = mapped_column(
        Enum(
            "video",
            "presentation",
            "text",
            "web",
            "audio",
            "code",
            "test_object",
            "data",
            name="source_type_enum",
            create_type=False,
        )
    )
    material_role: Mapped[str] = mapped_column(
        Enum(
            "educational",
            "methodological",
            name="material_role_enum",
            create_type=False,
        ),
        default="educational",
        server_default="educational",
        comment="Role: educational (content) or methodological (intent)",
    )
    task_type: Mapped[str | None] = mapped_column(
        Enum(
            "test",
            "short_task",
            "task",
            "project",
            name="task_type_enum",
            create_type=False,
        ),
        nullable=True,
        default=None,
        comment="Assignment type when material is a concrete task "
        "(test/short_task/task/project). NULL for regular materials.",
    )
    purpose: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        default=None,
        comment="What the material is for in its section, in its author's word "
        "(MaterialPurpose). NULL: the author has not said, and the portal names "
        "the step by the kind of the material. Not compared with source_type or "
        "task_type. NOT in content_hash. CHECK-guarded.",
    )
    author_mentor_notes: Mapped[str | None] = mapped_column(
        Text,
        comment="D6: author notes that focus Mentor assessment at the task "
        "level (free text); shifts emphasis on the node/course criteria "
        "layers during review.",
    )
    order: Mapped[int] = mapped_column(Integer, default=0)

    # ── Raw layer ──
    source_url: Mapped[str] = mapped_column(
        String(2000),
        comment="External URL or S3 object path for the raw material",
    )
    filename: Mapped[str | None] = mapped_column(String(500))
    # The author's word only. A NULL title is labelled by the active summary
    # first (``material_label``); the column comment below is the database's and
    # still names only the file — correcting it takes a migration.
    title: Mapped[str | None] = mapped_column(
        String(200),
        comment="The name both trees show (task 07b). NULL — a material with no "
        "name of its own: its label is the file name.",
    )
    raw_hash: Mapped[str | None] = mapped_column(
        String(64),
        comment="SHA-256 of uploaded raw file for integrity detection",
    )
    raw_size_bytes: Mapped[int | None] = mapped_column(Integer)

    # ── Language ──
    language: Mapped[str | None] = mapped_column(
        String(10),
        comment="Language of the material: ISO 639-3, normalized on entry. "
        "NULL = inherit from course (root CourseNode.default_language) or "
        "auto-detect at STT time. Auto-detected language is cached back to "
        "this column on first success.",
    )

    # ── Processed layer ──
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # ── Content hash (KD9) ──
    content_hash: Mapped[str | None] = mapped_column(
        String(64),
        comment="Materialised content_hash (vision §3 KD9, SHA-256 hex). "
        "NULL = never computed / stale. Populated at INSERT/UPDATE; "
        "per-entity formula wired in Phase 2.",
    )

    # ── Persisted slide renders (Phase 6 T3, KD17) ──
    slide_keys: Mapped[list[str] | None] = mapped_column(
        JSONB,
        nullable=True,
        default=None,
        comment="Phase 6 T3 (KD17): ordered S3 object keys of the persisted "
        "per-slide WebP renders (index = slide_number - 1). NULL for "
        "non-presentation sources and presentations ingested before T3; a "
        "populated list means the slides are addressable via the portal media "
        "endpoint. Written on the arq_ingest_material seam after Pass 2b, "
        "overwritten in place on re-ingest. Gathered into the delete-cleanup "
        "key set so the WebP objects are scrubbed with the document. NOT in "
        "content_hash (derived render artifact, re-produced on reprocess).",
    )

    # ── UTF-8 copy of a text in an old encoding ──
    text_copy_key: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        default=None,
        comment="S3 object key of the UTF-8 copy of a text material, shown by "
        "the portal instead of the original. NULL: the original is already "
        "UTF-8, or the material is not a text. Written on the "
        "arq_ingest_material seam before the first paid step, and again on "
        "re-ingest: under the same key while the document stays in its node. "
        "The object is cleaned up when the document is deleted. NOT in "
        "content_hash.",
    )

    # ── Pending "receipt" ──
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL"),
        index=True,
        comment="FK to in-flight ingestion Job. NULL when idle",
    )
    pending_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # ── Errors ──
    error_message: Mapped[str | None] = mapped_column(Text)
    error_category: Mapped[str | None] = mapped_column(
        String(50),
        comment="Structural async-error code (task-code-materials F4 / "
        "DD-2.3-AH): security ErrorCategory .value as a plain string — "
        "no PG enum (avoids both the non-droppable-enum trap and a "
        "cross-layer ORM import; the repo has TWO ErrorCategory classes, "
        "this stores security/exceptions.py's). Validated at the write "
        "site. NULL = uncategorised / legacy failure.",
    )

    # ── Stage 2 safety verdict (KD-2.1-P) ──
    safety_result: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
        comment="Stage 2 LLM safety verdict persisted regardless of "
        "is_safe outcome. JSON shape per security.schemas.SafetyResult "
        "(source='stage2'; is_safe, violations, confidence, reasoning). "
        "NULL when Stage 2 hasn't run yet (legacy rows pre-Phase-2.1 C6).",
    )

    # ── Author file-role markup (№21, KD20) ──
    file_roles: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
        comment="№21 author file-role markup (KD20 proposal/decision "
        "separation). Two independent top-level keys: 'proposal' (system "
        "suggestion — {files: {<path>: {role, reason}}, tree_digest, "
        "computed_at, removed: {count}}, written ONLY by the "
        "DOCUMENT_PREPARATION job) and "
        "'decision' (author's confirmation — {files: {<path>: <role>}, "
        "tree_digest, decided_at}, written ONLY by the confirm endpoint) or "
        "absent. Roles: 'full' | 'auxiliary' | 'structure_only'. Writing "
        "'decision' NEVER mutates 'proposal' (invariant I1 / KD20): separate "
        "keys, so the proposal-vs-decision delta survives as labelled data. "
        "NULL until the prep job has run.",
    )

    # ── Derived state ──

    @hybrid_property
    def state(self) -> MaterialState:
        """Derive current state. Phase 2.x will refine after Pass 2 pipeline.

        Priority: ERROR > PENDING > READY. RAW / INTEGRITY_BROKEN states are
        deferred to Phase 2.x semantics after Pass 2 pipeline introduction.

        A hybrid (task 10): on a loaded document this body runs; on the class
        (``AuthoredDocument.state``) :meth:`_state_expression` gives the same
        derivation in SQL, so a reader filtering in a query reads the state
        the portal reads off the instance.
        """
        if self.error_message:
            return MaterialState.ERROR
        if self.job_id is not None:
            return MaterialState.PENDING
        return MaterialState.READY

    @state.inplace.expression
    @classmethod
    def _state_expression(cls) -> ColumnElement[MaterialState]:
        """The :attr:`state` derivation in SQL, branch for branch.

        An empty ``error_message`` is no error here either (the Python body
        tests truthiness). The two forms are locked together by
        ``test_document_state_in_sql_is_the_portal_state``.
        """
        return case(
            (func.coalesce(cls.error_message, "") != "", MaterialState.ERROR.value),
            (cls.job_id.is_not(None), MaterialState.PENDING.value),
            else_=MaterialState.READY.value,
        )

    @hybrid_property
    def awaiting_author(self) -> bool:
        """Whether a file-role proposal waits for the author's decision (№21).

        The signal alone, apart from :attr:`state`: such a document reads
        ``ready`` there. A hybrid like it (xg5): on a loaded document
        ``is_awaiting_author`` answers, on the class
        :meth:`_awaiting_author_expression` does in SQL.
        """
        return is_awaiting_author(self.file_roles)

    @awaiting_author.inplace.expression
    @classmethod
    def _awaiting_author_expression(cls) -> ColumnElement[bool]:
        """``is_awaiting_author`` in SQL, branch for branch; never NULL.

        A block is present when it is a non-empty JSON object; a missing key, a
        JSON null and a value of any other kind are "absent". Digests compare as
        JSON values, like Python's ``!=``; a missing one and a JSON null are both
        ``None`` there, so both are NULL here. The two forms are locked together
        by ``test_visibility_in_sql_is_the_python_rule``.
        """
        proposal = cls.file_roles["proposal"]
        decision = cls.file_roles["decision"]

        def present(block: ColumnElement[Any]) -> ColumnElement[bool]:
            return and_(
                func.coalesce(func.jsonb_typeof(block), "null") == "object",
                func.coalesce(cast(block, Text), "{}") != "{}",
            )

        def digest(block: ColumnElement[Any]) -> ColumnElement[Any]:
            return func.nullif(block["tree_digest"], literal(JSONB.NULL, JSONB))

        return and_(
            present(proposal),
            or_(
                not_(present(decision)),
                digest(decision).is_distinct_from(digest(proposal)),
            ),
        )

    @property
    def processing_phase(self) -> str:
        """L3 external phase — the queued/processing split ``state`` collapses.

        A NEW sibling of :attr:`state` (Рат.3), never a mutation of it: the
        terminal values (``ready`` / ``error``) mirror ``state`` verbatim while
        the in-flight ``pending`` case splits into ``queued`` (worker has not
        taken the job) vs ``processing`` (worker took it), read from the
        in-flight ``Job.status`` via :attr:`pending_job`. №21 adds
        ``awaiting_author`` (:attr:`awaiting_author`, derived from
        :attr:`file_roles`) between the in-flight split and ``ready`` — an
        uncovered prep proposal outranks a stale ``ready``.

        ``pending_job`` MUST be eager-loaded on every path that serialises this
        object (Рат.6) — this property never triggers a lazy load, which under
        the async session would be a ``MissingGreenlet``. A forgotten eager-load
        instead raises :exc:`PendingJobNotLoadedError` (a fail-fast guard that
        names the actual contract). A ``None`` ``job_id`` short-circuits without
        touching the relationship at all.
        """
        if self.job_id is not None and "pending_job" in inspect(self).unloaded:
            raise PendingJobNotLoadedError(
                "Рат.6 (L3): eager-load of pending_job required before reading "
                "processing_phase (selectinload / refresh / set_committed_value)."
            )
        job = self.pending_job if self.job_id is not None else None
        return derive_processing_phase(
            self.error_message,
            job.status if job is not None else None,
            awaiting_author=self.awaiting_author,
        )

    # ── Timestamps ──
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    # Relationships
    node: Mapped["CourseNode"] = relationship(
        back_populates="documents",
        foreign_keys="AuthoredDocument.course_node_id",
    )
    pending_job: Mapped["Job | None"] = relationship(
        back_populates="authored_documents"
    )
    summary: Mapped["DocumentSummary | None"] = relationship(
        # KD-alpha: stripped ``delete-orphan`` from the 1:1 summary (uselist=
        # False since commit (b)). DocumentSummary soft-deletion routes
        # through ``CascadeDeleteService`` per ``AuthoredDocument
        # .__cascades_soft_delete_to__ = [DocumentSummary]``.
        back_populates="authored_document",
        cascade="save-update, merge",
        uselist=False,
    )


class DocumentSummary(SoftDeleteMixin, Base):
    """1:1 summary of an AuthoredDocument (vision §1.3).

    One ACTIVE row per AuthoredDocument (PARTIAL unique on
    authored_document_id WHERE deleted_at IS NULL, KD-theta.2). Produced by
    Pass 2a of the ingestion pipeline — LLM call for
    video/audio/presentation or deterministic ladder for text/web.
    Regeneration soft-deletes the prior active summary (cascading its
    segments) and inserts a fresh one; soft-deleted history coexists with
    the single active row (Task 3.2.6 Finding 2).
    """

    __tablename__ = "document_summaries"
    __table_args__ = (
        Index(
            "ix_document_summaries_unready",
            "status",
            postgresql_where=text("status != 'ready'"),
        ),
        Index(
            "ix_document_summaries_active",
            "deleted_at",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        # Active-only 1:1 invariant (Task 3.2.6): at most one summary per
        # AuthoredDocument among non-soft-deleted rows. Replaces the former
        # full column-level unique so reprocess (soft-delete old + insert
        # new) does not collide. Distinct from ix_document_summaries_active
        # (that one is a non-unique deleted_at index).
        Index(
            "uq_document_summaries_authored_document_id_active",
            "authored_document_id",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        {
            "comment": (
                "1:1 summary entity per AuthoredDocument "
                "(Pass 2a output of the ingestion pipeline)"
            ),
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    authored_document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("authored_documents.id", ondelete="CASCADE"),
        index=True,
        comment="FK to parent AuthoredDocument (active-only 1:1 invariant per "
        "KD-theta.2 — enforced by partial unique index "
        "uq_document_summaries_authored_document_id_active)",
    )
    course_root_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("course_nodes.id", ondelete="CASCADE"),
        index=True,
        comment="Denormalised root CourseNode id (KD-delta). Inherited from "
        "authored_documents.course_root_id at INSERT.",
    )
    title: Mapped[str] = mapped_column(
        String(128),
        comment="Self-contained summary title (≤128 per vision §2.2)",
    )
    description: Mapped[str | None] = mapped_column(
        Text,
        comment="Optional brief description; ≤512 is a MODEL instruction "
        "(vision §2.2), enforced where the draft schema carries max_length -- "
        "not by the column, which would truncate-or-500 instead of validating",
    )
    main_concepts: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'[]'::jsonb"),
        comment="List of concept strings taught in depth (KD-gamma jsonb).",
    )
    secondary_concepts: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'[]'::jsonb"),
        comment="List of concept strings mentioned but not taught in depth.",
    )
    content_char_count: Mapped[int | None] = mapped_column(
        Integer,
        comment="Total char count over child DocumentSegment.content "
        "(size-metric for weighting per vision §2.2 line 240).",
    )
    status: Mapped[str] = mapped_column(
        Enum(
            "pending",
            "ready",
            "failed",
            name="material_macro_section_status_enum",
            create_type=False,
        ),
        server_default="pending",
        comment="Lifecycle status: pending → ready | failed. "
        "DB enum type identifier preserved per Phase 1 C2 lock.",
    )
    error_message: Mapped[str | None] = mapped_column(Text)
    structure: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
        default=None,
        comment="Code-material project tree (task-code-materials, "
        "operator-ratified structure-in-Summary): entries with path / "
        "cls / size, exclusion reason for typical files. Populated by "
        "code from the extraction manifest — source → representation; "
        "the KD18 manifest artifact stays canonical in its own contour. "
        "NULL for every non-code source_type, which makes the column its "
        "own discriminator: GET /documents/{id}/structure serves the "
        "excluded / description-only rows to the author and answers 404 "
        "exactly when this is NULL.",
    )
    llm_call_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("external_service_calls.id", ondelete="SET NULL"),
        comment="FK to ExternalServiceCall that produced this summary. "
        "NULL for deterministic (text/web) summaries",
    )
    content_hash: Mapped[str | None] = mapped_column(
        String(64),
        comment="Materialised content_hash (vision §3 KD9, SHA-256 hex). "
        "NULL = never computed / stale. Populated at INSERT/UPDATE; "
        "Phase 1.3 formula extends over title + description + concepts.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    # Relationships
    authored_document: Mapped["AuthoredDocument"] = relationship(
        back_populates="summary"
    )
    segments: Mapped[list["DocumentSegment"]] = relationship(
        # KD-alpha: stripped ``delete-orphan``. Segment soft-deletion routes
        # through ``CascadeDeleteService`` per ``DocumentSummary
        # .__cascades_soft_delete_to__ = [DocumentSegment]``.
        back_populates="document_summary",
        cascade="save-update, merge",
    )
    llm_call: Mapped["ExternalServiceCall | None"] = relationship()


class DocumentSegment(SoftDeleteMixin, Base):
    """Cleaned/sliced content unit inside a DocumentSummary (vision §1.4).

    Produced by Pass 2b of the ingestion pipeline. For
    video/audio/presentation this is LLM-cleaned narrative; for text/web
    this is a deterministic slice of the upstream document content.

    Concept-search source-of-truth: GIN-indexed jsonb concept columns
    (KD-gamma) — `main_concepts` and `secondary_concepts` are queried via
    JSONB containment (`@>`) for "where in the course is concept X
    explained?" navigation per vision §2.2 lines 273-277.

    Positional invariants (enforced at write time, not by DB):
    - segment.start_pos >= 0 (CHECK)
    - segment.end_pos > segment.start_pos (CHECK)
    """

    __tablename__ = "document_segments"
    __table_args__ = (
        Index(
            "ix_document_segments_summary_order",
            "document_summary_id",
            "order",
        ),
        Index(
            "ix_document_segments_summary_start_pos",
            "document_summary_id",
            "start_pos",
        ),
        Index(
            "ix_document_segments_active",
            "deleted_at",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        # KD-gamma concept-search indexes (Phase 3.3b). Declared here to
        # match the DB created by raw SQL in the phase-1 baseline migration
        # (a1b2c3d4e5f6) -- closes the autogenerate drift where the model
        # did not describe these GIN indexes. ``jsonb_path_ops`` accelerates
        # the ``@>`` containment used by search_by_concepts (NOT key
        # existence ?|/?&).
        Index(
            "ix_document_segments_main_concepts_gin",
            "main_concepts",
            postgresql_using="gin",
            postgresql_ops={"main_concepts": "jsonb_path_ops"},
        ),
        Index(
            "ix_document_segments_secondary_concepts_gin",
            "secondary_concepts",
            postgresql_using="gin",
            postgresql_ops={"secondary_concepts": "jsonb_path_ops"},
        ),
        CheckConstraint("start_pos >= 0", name="ck_segment_start_pos_nonneg"),
        CheckConstraint("end_pos > start_pos", name="ck_segment_end_pos_gt_start"),
        {
            "comment": (
                "Cleaned / sliced content segments inside a "
                "DocumentSummary (Pass 2b output)"
            ),
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    document_summary_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("document_summaries.id", ondelete="CASCADE"),
        index=True,
        comment="FK to parent DocumentSummary",
    )
    course_root_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("course_nodes.id", ondelete="CASCADE"),
        index=True,
        comment="Denormalised root CourseNode id (KD-delta). Inherited from "
        "document_summaries.course_root_id at INSERT.",
    )
    order: Mapped[int] = mapped_column(
        Integer,
        comment="0-indexed position within the parent summary",
    )
    start_pos: Mapped[int] = mapped_column(
        Integer,
        comment="Absolute start in the source unit (not relative to the summary)",
    )
    end_pos: Mapped[int] = mapped_column(
        Integer,
        comment="Absolute end in the source unit",
    )
    title: Mapped[str | None] = mapped_column(
        String(128),
        comment="Optional short heading (Pass 2a LLM emits per segment for "
        "text/web; NULL for audio/video where title is synthesised later). "
        "NOT in content_hash formula -- DD-2.1-W defers to Phase 1.3/1.4.",
    )
    description: Mapped[str | None] = mapped_column(
        Text,
        comment="1-2 sentence segment description (Pass 2a LLM emits per "
        "segment; populated for text/web at C7, NULL for media pre-Pass-2c). "
        "NOT in content_hash formula -- DD-2.1-W defers to Phase 1.3/1.4.",
    )
    content: Mapped[str] = mapped_column(
        Text,
        comment="Cleaned (LLM) or sliced (text/web) content of this segment",
    )
    main_concepts: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'[]'::jsonb"),
        comment="List of concept strings taught in this segment (KD-gamma "
        "jsonb; GIN-indexed with jsonb_path_ops opclass for @> containment).",
    )
    secondary_concepts: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'[]'::jsonb"),
        comment="List of concept strings mentioned but not taught (KD-gamma).",
    )
    is_auxiliary: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
        comment="№21 (decision 5): the file-role role of this code segment — "
        "True = auxiliary (its concepts merge into the material's secondary "
        "only), False = the central/main role (concepts routed as-is). "
        "server_default false so legacy segments read honestly as main. Written "
        "from the SAME author decision as the structure-tree role in one moment "
        "(invariant, test-locked).",
    )
    visual_content: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'[]'::jsonb"),
        comment="Time-anchored visual descriptions for video segments (task "
        "2.4.6): JSONB array of VisualSceneRef dicts "
        "(position_ms / description / kind / scene_id), kept in temporal "
        "(frame) order. Empty [] for non-video and visual-less segments. "
        "Mirrors the main_concepts JSONB+server_default mechanics; included "
        "in content_hash (KD-2.1-F) only when non-empty (task 2.4.6 D1).",
    )
    # ─── Positional anchors (Phase 3.3a; 4th kind task-code-materials) ──
    # Raw machine anchors for concept-navigation (vision §4) — the
    # source-type-specific position the pipeline already computes. Each
    # row fills exactly ONE anchor per source_type (three start/end pairs
    # + the single-column ``file_path`` for code); the rest stay NULL.
    # Deliberately NOT in content_hash (compute_local_hash allowlist):
    # navigational metadata, not content identity — including them would
    # spuriously trigger NodeSummary cascade regeneration.
    start_time_sec: Mapped[float | None] = mapped_column(
        Float,
        comment="Audio/video segment start, seconds (KD-2.2-F). NULL for "
        "text/web/presentation. Transient transcript timecode — not in "
        "content_hash; no backfill (forward-only, re-derived on reprocess).",
    )
    end_time_sec: Mapped[float | None] = mapped_column(
        Float,
        comment="Audio/video segment end, seconds (KD-2.2-F). NULL for "
        "text/web/presentation.",
    )
    start_slide: Mapped[int | None] = mapped_column(
        Integer,
        comment="Presentation segment first slide number (KD-2.3-Q). NULL "
        "for text/web/audio/video.",
    )
    end_slide: Mapped[int | None] = mapped_column(
        Integer,
        comment="Presentation segment last slide number (KD-2.3-Q). NULL "
        "for text/web/audio/video.",
    )
    start_paragraph: Mapped[int | None] = mapped_column(
        Integer,
        comment="Text/web segment first paragraph ordinal (Phase 3.3a; "
        "counts only PARAGRAPH/WEB_CONTENT chunks, headings excluded). NULL "
        "for audio/video/presentation.",
    )
    end_paragraph: Mapped[int | None] = mapped_column(
        Integer,
        comment="Text/web segment last paragraph ordinal (Phase 3.3a). NULL "
        "for audio/video/presentation.",
    )
    file_path: Mapped[str | None] = mapped_column(
        Text,
        comment="Code segment source-file path, canonical POSIX relative "
        "(task-code-materials; one included file = one segment, so a single "
        "column — not a start/end pair). NULL for every non-code "
        "source_type. Deliberately NOT in content_hash (see anchor block "
        "note above).",
    )
    content_char_count: Mapped[int | None] = mapped_column(
        Integer,
        comment="Char count of content (size-metric for weighting per vision "
        "§2.2 lines 236-238; backfilled from length(content) at INSERT).",
    )
    llm_call_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("external_service_calls.id", ondelete="SET NULL"),
        comment="FK to ExternalServiceCall that produced this segment. "
        "NULL for deterministic (text/web) slices",
    )
    content_hash: Mapped[str | None] = mapped_column(
        String(64),
        comment="Materialised content_hash (vision §3 KD9, SHA-256 hex). "
        "NULL = never computed / stale. Populated at INSERT/UPDATE; "
        "Phase 1.4 formula extends over content + concepts.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    # Relationships
    document_summary: Mapped["DocumentSummary"] = relationship(
        back_populates="segments"
    )
    llm_call: Mapped["ExternalServiceCall | None"] = relationship()


# ──────────────────────────────────────────────
# Structure Snapshots
# ──────────────────────────────────────────────


NIL_UUID = uuid.UUID("00000000-0000-0000-0000-000000000000")
"""Sentinel UUID used in COALESCE expressions for nullable columns."""

# ──────────────────────────────────────────────
# Job Tracking
# ──────────────────────────────────────────────


class Job(SoftDeleteMixin, Base):
    __tablename__ = "jobs"
    __table_args__ = (
        Index(
            "ix_jobs_active",
            "deleted_at",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        # Vocabulary CHECKs (L1a) — mirror of the migration constraints so
        # ORM and DB agree. Canonical KD13 sets; the state machine lives in
        # ``storage.job_repository`` (JobType / JOB_TRANSITIONS).
        CheckConstraint(
            "job_type IN ('document_processing', 'node_summary_regeneration', "
            "'homework_processing', 's3_cleanup', 'base_normalize', "
            "'document_preparation', 'key_explanation', "
            "'criteria_composition', 'criteria_scope_marking')",
            name="ck_jobs_job_type",
        ),
        CheckConstraint(
            "status IN ('queued', 'active', 'complete', 'failed', "
            "'cancelled', 'obsolete')",
            name="ck_jobs_status",
        ),
        # ── L1b: typed job subject (KD13 idempotency invariant) ──────────────
        # Pair consistency + legal job_type↔subject_type set. Mirror of the
        # frozen SQL in migration ``l1b_job_subject``; the whitelist below is
        # the SQL twin of ``jobs.job_type.JOB_SUBJECT_TYPE_PAIRS`` (test-lock in
        # test_l1b_invariants asserts the two agree — contract R3/R4).
        CheckConstraint(
            "(subject_type IS NULL) = (subject_id IS NULL)",
            name="ck_jobs_subject_pair",
        ),
        CheckConstraint(
            "(job_type = 'document_processing' "
            "AND subject_type = 'authored_document') "
            "OR (job_type = 'document_preparation' "
            "AND subject_type = 'authored_document') "
            "OR (job_type = 'homework_processing' "
            "AND subject_type = 'homework_submission') "
            "OR (job_type = 'node_summary_regeneration' "
            "AND subject_type = 'course_node') "
            "OR (job_type = 'base_normalize' "
            "AND subject_type = 'project_base') "
            "OR (job_type = 'key_explanation' "
            "AND subject_type = 'authored_document') "
            "OR (job_type = 'criteria_composition' "
            "AND subject_type = 'authored_document') "
            "OR (job_type = 'criteria_scope_marking' "
            "AND subject_type = 'authored_document') "
            "OR subject_type IS NULL",
            name="ck_jobs_subject_type_legal",
        ),
        # Idempotency: at most one in-flight job per subject. Partial-unique
        # mirror of migration ``l1b_job_subject`` (frozen ``sa.text``; Alembic
        # does not round-trip a partial WHERE — GIN 3.3b lesson — so the
        # migration is hand-authored and this is the model-honesty twin). The
        # status list duplicates ``IN_FLIGHT_STATUSES`` (job_repository); a
        # derive-or-verify test-lock keeps them in step (contract R4). NO
        # ``postgresql_nulls_not_distinct``: NULL subjects (s3_cleanup /
        # unrecoverable historical rows) MUST NOT conflict — Postgres default
        # NULL-distinct behaviour is load-bearing here, not incidental.
        Index(
            "uq_jobs_subject_in_flight",
            "subject_type",
            "subject_id",
            unique=True,
            postgresql_where=text(
                "status IN ('queued', 'active') AND deleted_at IS NULL"
            ),
        ),
        {"comment": "Background task queue entries (ingestion, generation)"},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tenants.id", ondelete="SET NULL"), index=True
    )
    course_node_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("course_nodes.id", ondelete="SET NULL"),
        index=True,
        comment="FK to target CourseNode (legacy table name course_nodes "
        "until Phase 1.1 rename). NULL for orphaned jobs. L1b: no longer the "
        "cancellation target (that is subject_id) — context/attribution only. "
        "Live readers: cost attribution (cost summary). No planned drop.",
    )
    subject_type: Mapped[str | None] = mapped_column(
        String(50),
        comment="L1b typed job subject — the entity kind this job is about: "
        "authored_document / homework_submission / course_node / project_base. "
        "NULL for s3_cleanup (no natural subject, R2) and unrecoverable "
        "historical rows. Source dictionary: jobs.job_type.JOB_SUBJECT_TYPE; "
        "legal pairs enforced by ck_jobs_subject_type_legal.",
    )
    subject_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid,
        comment="L1b typed job subject id — polymorphic reference, NO FK "
        "(orphans are legal by construction, KD12 Path 3). The cancellation "
        "target (subject_id IN victim_ids) and the idempotency key "
        "(uq_jobs_subject_in_flight). Paired with subject_type via "
        "ck_jobs_subject_pair (both NULL or both set).",
    )
    job_type: Mapped[str] = mapped_column(String(50))
    priority: Mapped[str] = mapped_column(String(20), default="normal")
    status: Mapped[str] = mapped_column(
        String(20),
        default="queued",
        index=True,
        comment="Lifecycle: queued → active → complete/failed; "
        "also queued → cancelled, failed → queued (retry)",
    )
    arq_job_id: Mapped[str | None] = mapped_column(String(100))
    input_params: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB, comment="JSONB of task-specific parameters"
    )
    duration_sec: Mapped[float | None] = mapped_column(
        Float,
        comment="Source video duration in seconds, probed at intake "
        "(ffprobe for upload/presigned, yt-dlp metadata for URL) BEFORE "
        "enqueue, for the DD-3.3c-I-B admission gate. Summed over "
        "status IN ('queued','active') to cap pending video-hours in the "
        "queue. NULL for non-video ingests and pre-DD-3.3c-I-B rows "
        "(ignored by SUM). Gate-only — step_1_ingest re-probes "
        "independently for codec/resolution.",
    )
    current_stage: Mapped[str | None] = mapped_column(
        String(50),
        comment="Internal pipeline stage marker per vision §3 KD13. "
        "Free-form per job_type. "
        "Generic guidance per job_type (legacy taxonomy, retained as "
        "reference per Phase 2.1 D7): "
        "pass_1/pass_2a/pass_2b/pass_2c for document_processing; "
        "bottomup/topdown for node_summary_regeneration; "
        "safety/sanity/review/delivery for homework_processing; "
        "unused for s3_cleanup. "
        "Text/web ingestion taxonomy per KD-2.1-B (Phase 2.1): "
        "'extracting_structure' (Pass 2a premium LLM mapping → "
        "DocumentSummary; ESC.action 'pass_2a_mapping'), "
        "'checking_safety' (Stage 2 LLM safety check; ESC.action "
        "'safety_check'), 'creating_segments' (Pass 2b algorithmic "
        "slice → DocumentSegments; no ESC entry — no LLM call). "
        "Validation lives at the worker level per pipeline.",
    )
    stage_progress: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        comment="Per-job-type checkpoint state for resume after retry "
        "(KD4a in-flight resume + KD13 reactivate). Schema is "
        "per-pipeline and intentionally not enforced at the DB level.",
    )
    result_data: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        comment="JSONB result payload — the task body's return dict, "
        "persisted by the execution seam via store_result. Concretely: "
        "s3_cleanup → {deleted: [key…], errors: [{key, error}…]}. "
        "NULL when the body returns nothing.",
    )
    error_message: Mapped[str | None] = mapped_column(Text)
    error_category: Mapped[str | None] = mapped_column(
        String(50),
        comment="Structural async-error code (task-code-materials F4): "
        "security ErrorCategory .value as a plain string; validated at "
        "the write site. NULL = uncategorised / legacy failure.",
    )
    queued_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Relationships
    tenant: Mapped["Tenant | None"] = relationship()
    authored_documents: Mapped[list["AuthoredDocument"]] = relationship(
        back_populates="pending_job"
    )


# ──────────────────────────────────────────────
# Observability
# ──────────────────────────────────────────────


_FUNDS_ROW_COMMENT = (
    " Funds-port row only (mentor-rebuild task 02; KD5, rows without a model "
    "call): provider, model_id, success and cost_usd stay NULL on it, and cost "
    "sums skip it."
)


class ExternalServiceCall(Base):
    __tablename__ = "external_service_calls"
    __table_args__ = (
        CheckConstraint(_nullable_in("outcome", CallOutcome), name="ck_esc_outcome"),
        CheckConstraint(
            _nullable_in("finish_reason", FinishReason), name="ck_esc_finish_reason"
        ),
        CheckConstraint(
            _nullable_in("skip_reason", SkipReason), name="ck_esc_skip_reason"
        ),
        CheckConstraint(
            _nullable_in("funds_decision", FundsDecision),
            name="ck_esc_funds_decision",
        ),
        # A refusal carries its reason code and nothing else does. Both sides are
        # never NULL, so the CHECK cannot pass by evaluating to NULL.
        CheckConstraint(
            f"(funds_decision IS NOT DISTINCT FROM '{FundsDecision.REFUSED.value}') "
            "= (funds_refusal_reason IS NOT NULL)",
            name="ck_esc_funds_refusal_reason",
        ),
        # ── BIL-C: the price of a paid call ──
        CheckConstraint(_nullable_in("cost_kind", CostKind), name="ck_esc_cost_kind"),
        CheckConstraint(
            _nullable_in("tariff_window", TariffWindow), name="ck_esc_tariff_window"
        ),
        # A sum exactly when the kind is one that has a sum. Both sides are
        # never NULL, so the CHECK cannot pass by evaluating to NULL.
        CheckConstraint(
            "(cost_usd IS NOT NULL) = ("
            f"cost_kind IS NOT DISTINCT FROM '{CostKind.EXACT.value}' "
            f"OR cost_kind IS NOT DISTINCT FROM '{CostKind.ESTIMATED.value}')",
            name="ck_esc_cost_kind_amount",
        ),
        # A row that counts units is a paid call, and a paid call names the
        # kind of its sum.
        CheckConstraint(
            "unit_type IS NULL OR cost_kind IS NOT NULL", name="ck_esc_priced_call"
        ),
        # An exact sum says which catalog and which time-of-day price it is.
        CheckConstraint(
            f"cost_kind IS DISTINCT FROM '{CostKind.EXACT.value}' "
            "OR (catalog_version IS NOT NULL AND tariff_window IS NOT NULL)",
            name="ck_esc_exact_is_priced",
        ),
        CheckConstraint(
            "unit_in_cached IS NULL "
            "OR (unit_in IS NOT NULL AND unit_in_cached BETWEEN 0 AND unit_in)",
            name="ck_esc_cached_within_input",
        ),
        # ── 2026-11-16: the traces that make a cheaper evaluation comparable ──
        CheckConstraint(
            _nullable_in("request_kind", RequestKind), name="ck_esc_request_kind"
        ),
        CheckConstraint(
            "rung_index IS NULL OR rung_index >= 1", name="ck_esc_rung_index"
        ),
        {"comment": "Audit log of all external API calls (LLM, transcription, etc.)"},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("jobs.id", ondelete="NO ACTION"),
        index=True,
        comment="KD5 — only mandatory FK. Tenant + course_node + any other "
        "context resolves through Job and its input_params. NO ACTION "
        "(default) protects against accidental hard-delete of Jobs that "
        "have attached ESCs; soft-delete preserves the FK.",
    )
    action: Mapped[str] = mapped_column(String(100), default="")
    strategy: Mapped[str] = mapped_column(String(50), default="default")
    provider: Mapped[str | None] = mapped_column(
        String(50),
        comment="Provider that was called. NULL = no call was made (the "
        "per-review metrics and funds-port rows).",
    )
    model_id: Mapped[str | None] = mapped_column(
        String(100),
        comment="Model that was called. NULL = no call was made (the "
        "per-review metrics and funds-port rows).",
    )
    # Not String(50): the longest prompt_ref in the ladders is already 51
    # ("prompts/mentor_layered_evaluation_node_course/v1.md"). StageRouter
    # writes it on every attempt and trace row, next to prompt_hash.
    prompt_ref: Mapped[str | None] = mapped_column(Text)
    prompt_hash: Mapped[str | None] = mapped_column(
        String(64),
        comment="SHA-256 of the prompt template's model-facing sections at "
        "render time. prompt_ref names the file; the file is edited in place, "
        "so only this hash says which version was sent.",
    )
    input_hash: Mapped[str | None] = mapped_column(
        String(64),
        comment="SHA-256 of the canonical input of this one attempt: rendered "
        "prompts, attachment digests and the output-affecting parameters. Same "
        "input, same hash — the reproducibility key.",
    )
    input_text: Mapped[str | None] = mapped_column(
        Text,
        comment="Full rendered input. Written only when the full-input setting "
        "is raised, which production refuses to boot with: it carries the "
        "student's submission.",
    )
    output_text: Mapped[str | None] = mapped_column(
        Text,
        comment="Response body as returned. Written only on stages that enable "
        "output recording in their ladder config.",
    )
    unit_type: Mapped[str | None] = mapped_column(String(20))
    unit_in: Mapped[int | None] = mapped_column(Integer)
    unit_in_cached: Mapped[int | None] = mapped_column(
        Integer,
        comment="Input tokens the provider served from its cache, as it reported "
        "them; part of unit_in, priced at price_in_cached_per_1k_usd. NULL = not "
        "reported.",
    )
    unit_in_estimate: Mapped[int | None] = mapped_column(
        Integer,
        comment="Our count of the request's input tokens (characters / 3.5, the "
        "money-ceiling formula), on every LLM attempt without attachments. Stands "
        "in for unit_in when the provider reported none; beside a reported "
        "unit_in it measures the count's error.",
    )
    unit_out: Mapped[int | None] = mapped_column(Integer)
    unit_out_estimate: Mapped[int | None] = mapped_column(
        Integer,
        comment="Our count of the response's output tokens. Set only when a "
        "response came back without the provider's output count, and then part "
        "of the sum.",
    )
    unit_out_reasoning: Mapped[int | None] = mapped_column(
        Integer,
        comment=(
            "Reasoning tokens inside the billed unit_out (STEP-0 P5/P6 "
            "accounting visibility). NULL = provider did not report; 0 = "
            "reported zero. Two provider shapes sit behind the one column. "
            "DashScope and the OpenAI-compatible connectors are billed "
            "reasoning that is already counted inside their output tokens — "
            "DashScope reads the number from the nested "
            "usage.output_tokens_details.reasoning_tokens (there is no flat "
            "key), the OpenAI-compatible ones from "
            "usage.completion_tokens_details.reasoning_tokens (DeepSeek thinking "
            "mode; NULL when absent). Gemini reports reasoning apart from the "
            "answer, so its connector adds it into unit_out and records it here "
            "(hotfix 3). Anthropic leaves it NULL."
        ),
    )
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    cost_usd: Mapped[Decimal | None] = mapped_column(
        Numeric(18, 12),
        comment="What the call cost, in dollars (BIL-C); how it was obtained is "
        "cost_kind. NULL exactly when cost_kind is 'unknown' or the row records "
        "no paid call. Recomputable from the row: tokens — "
        "((coalesce(unit_in, unit_in_estimate) - coalesce(unit_in_cached, 0)) * "
        "price_in_per_1k_usd + coalesce(unit_in_cached, 0) * "
        "coalesce(price_in_cached_per_1k_usd, price_in_per_1k_usd) + "
        "coalesce(unit_out, unit_out_estimate, 0) * price_out_per_1k_usd) / 1000; "
        "seconds — unit_in * price_per_minute_usd / 60; rounded half-even to 12 "
        "places. An exact row of a failed call is the zero of a failure the "
        "provider does not bill.",
    )
    cost_kind: Mapped[str | None] = mapped_column(
        String(16),
        comment="How cost_usd was obtained (CostKind). exact — every usage detail "
        "the provider reported times the prices in force at the call, or the "
        "known zero of a failure the provider does not bill (429, a connection "
        "that failed before sending). estimated — computed under a named "
        "approximation: our input count for a failed call, cached tokens without "
        "a cached price, a price not yet in force, a prompt above the size the "
        "price holds for, speech-to-text without a billing granularity. unknown "
        "— no defensible number; cost_usd is NULL, never a zero. NULL on rows of "
        "no paid call.",
    )
    catalog_version: Mapped[str | None] = mapped_column(
        String(32),
        comment="Version of the price catalog (config/external_services.yaml, "
        "catalog.version) the row was priced under.",
    )
    tariff_window: Mapped[str | None] = mapped_column(
        String(16),
        comment="Which time-of-day price applied (TariffWindow): flat — the model "
        "has no tariff; peak / off_peak — the model's tariff at call_started_at. "
        "NULL when no price applied.",
    )
    call_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        comment="When the attempt was sent. The tariff window and the date a "
        "price is in force from are judged by it.",
    )
    price_in_per_1k_usd: Mapped[Decimal | None] = mapped_column(
        Numeric(18, 12),
        comment="Applied price of 1000 input tokens not served from cache: the "
        "catalog price times the tariff multiplier for tariff_window.",
    )
    price_in_cached_per_1k_usd: Mapped[Decimal | None] = mapped_column(
        Numeric(18, 12),
        comment="Applied price of 1000 input tokens served from cache. NULL when "
        "the catalog names none: cached tokens are then priced at "
        "price_in_per_1k_usd and the row is estimated.",
    )
    price_out_per_1k_usd: Mapped[Decimal | None] = mapped_column(
        Numeric(18, 12),
        comment="Applied price of 1000 output tokens, reasoning included.",
    )
    price_per_minute_usd: Mapped[Decimal | None] = mapped_column(
        Numeric(18, 12),
        comment="Applied price of one minute of audio (speech-to-text rows, "
        "where unit_in is the billed seconds).",
    )
    # No ORM default: a Python-side default fires on an explicit None too, so
    # ``default=True`` turned every no-call row into a "successful call" — the
    # exact lie the nullable column exists to remove. Writers state the value.
    success: Mapped[bool | None] = mapped_column(
        comment="Transport result only: did the call return a response. NULL = "
        "no call was made (ladder trace, per-review metrics and funds-port rows). "
        "Whether the response was usable is outcome.",
    )
    error_message: Mapped[str | None] = mapped_column(Text)
    outcome: Mapped[str | None] = mapped_column(
        String(32),
        comment="What happened to this row (CallOutcome): the result of a call, "
        "or a skipped / abandoned ladder rung. NULL on rows written before the "
        "column existed and on the per-review metrics and funds-port rows.",
    )
    finish_reason: Mapped[str | None] = mapped_column(
        String(16),
        comment="Why generation stopped, normalised by the connector "
        "(FinishReason): output_ceiling / stop / other / unknown.",
    )
    skip_reason: Mapped[str | None] = mapped_column(
        String(32),
        comment="Why a ladder rung was skipped without a call (SkipReason). Set "
        "only on outcome = 'skipped'.",
    )
    authenticity: Mapped[float | None] = mapped_column(
        Float,
        comment="Per-review metric: share of claims supported by a reference. "
        "NULL on call rows and when the review has no claims.",
    )
    completeness: Mapped[float | None] = mapped_column(
        Float,
        comment="Per-review metric: share of claims covered by a verdict. NULL "
        "on call rows and when the review has no claims.",
    )
    # NUMERIC, as cost_usd: the estimate and the actual cost of the path's calls
    # add up without conversion.
    ceiling_estimate_usd: Mapped[Decimal | None] = mapped_column(
        Numeric(18, 12),
        comment="The path's ceiling estimate in dollars: the sum of its "
        "stages' money ceilings, the same type as cost_usd." + _FUNDS_ROW_COMMENT,
    )
    funds_decision: Mapped[str | None] = mapped_column(
        String(16),
        comment="The funds port's answer before the first paid call "
        "(FundsDecision): allowed / refused." + _FUNDS_ROW_COMMENT,
    )
    funds_refusal_reason: Mapped[str | None] = mapped_column(
        String(64),
        comment="Reason code of a refusal; set exactly when funds_decision = "
        "'refused'." + _FUNDS_ROW_COMMENT,
    )
    # No CHECK on the value: the key vocabulary lives in homework/path_config.py,
    # which the storage layer does not import; the writer takes a PathKey.
    path_key: Mapped[str | None] = mapped_column(
        String(64),
        comment="The submission path the estimate belongs to, as "
        "'<task type>/<submission state>' (PathKey text, e.g. 'task/first')."
        + _FUNDS_ROW_COMMENT,
    )
    # 2026-11-16: what an attempt of the ladder router was, as columns. Before,
    # the seed and the temperature reached a log line alone
    # (``stage_router_reproducibility``), and a repeat read like a first call.
    request_kind: Mapped[str | None] = mapped_column(
        String(16),
        comment="Which request of the stage this attempt is (RequestKind): "
        "first / item_repeat / structural_retry / infra_retry. Written by the "
        "ladder router on attempt rows. NULL on trace rows, on rows of no model "
        "call and on rows written before revision esc_request_traces.",
    )
    seed: Mapped[int | None] = mapped_column(
        Integer,
        comment="The seed the request was sent with, as the provider got it. "
        "NULL = no seed was sent, the row is not an attempt of the ladder "
        "router, or it was written before revision esc_request_traces.",
    )
    temperature: Mapped[float | None] = mapped_column(
        Float,
        comment="The temperature the request was sent with. NULL = none was "
        "set, the row is not an attempt of the ladder router, or it was "
        "written before revision esc_request_traces.",
    )
    rung_index: Mapped[int | None] = mapped_column(
        SmallInteger,
        comment="Position of the row's rung on the stage's ladder, from 1; an "
        "item repeat keeps the position of the rung it is sent to. On attempt "
        "and trace rows of the ladder router. NULL = outside a ladder, or "
        "written before revision esc_request_traces.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    # Relationships
    job: Mapped["Job"] = relationship()


# ──────────────────────────────────────────────
# Homework Submissions
# ──────────────────────────────────────────────


class HomeworkStatus(StrEnum):
    """Homework submission lifecycle states (KD15 §1298).

    Milestones reached on the safety → sanity → review → delivery pipeline.
    sprint-mentor T7 reconciled this to the canon vocabulary: the in-progress
    ``safety_check`` became the ``safety_ok`` milestone, and ``sanity_ok`` /
    ``mismatch`` were added for the sanity gate.

    ``awaiting_funds`` is not a milestone on that line: it is a hold. The funds
    port refused before the rebuilt Mentor's path made its first paid call
    (mentor-rebuild task 03, KD19 "a short balance blocks the start"), so
    nothing was spent and nothing was decided. A top-up re-activates the
    submission through ``received``, the way ``failed`` does.

    ``awaiting_criteria`` is the second hold (task 09b, decision 6): the
    evaluation stage found no criteria list in force for the task and asked
    the path to wait for one before it paid for anything. A continuation takes
    the submission back through ``received`` once a list is in force.
    """

    RECEIVED = "received"
    AWAITING_FUNDS = "awaiting_funds"
    AWAITING_CRITERIA = "awaiting_criteria"
    SAFETY_OK = "safety_ok"
    SANITY_OK = "sanity_ok"
    REVIEWING = "reviewing"
    COMPLETED = "completed"
    DELIVERED = "delivered"
    REJECTED = "rejected"
    MISMATCH = "mismatch"
    FAILED = "failed"


class Student(SoftDeleteMixin, Base):
    __tablename__ = "students"
    __table_args__ = (
        Index("uq_student_tenant_external", "tenant_id", "external_id", unique=True),
        Index(
            "ix_students_active",
            "deleted_at",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        {"comment": "External students submitting homework"},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True
    )
    external_id: Mapped[str] = mapped_column(
        String(200),
        comment="Student identifier from the caller's system",
    )
    metadata_: Mapped[dict[str, Any] | None] = mapped_column(
        "metadata",
        JSONB,
        comment="Arbitrary caller-provided metadata about the student",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    preferred_language: Mapped[str | None] = mapped_column(
        String(10),
        comment="Language the student last asked their review in: ISO 639-3, "
        "normalized on entry (e.g. ukr, eng).",
    )
    interface_language: Mapped[str | None] = mapped_column(
        String(10),
        comment="мова сторінок порталу, обрана студентом; ISO 639-3, "
        "нормалізована на вході; NULL — ще не обирав",
    )
    mentor_preferences: Mapped[str | None] = mapped_column(
        Text,
        comment="D7-global: student's standing preferences on review "
        "style/limits (free text).",
    )
    display_name: Mapped[str | None] = mapped_column(
        String(200),
        comment="Portal display name (Phase 6 T1, KD17). Typed column — chosen "
        "over metadata_ — for the student's own-facing name in the portal. "
        "Nullable: integration-mode students (created via get_or_create on "
        "submit) carry none.",
    )
    is_test_student: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
        comment="A service student of the platform (a control, rehearsal or "
        "payment provider reviewer's student): their work is left out of the "
        "calibration of the review cost estimate. The review path does not "
        "read it.",
    )
    adult_confirmed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment='When the student marked "I am 18 or older" (O-1): at '
        "self-enrollment or when joining a course by its link. NULL = never "
        "marked (e.g. a student the author provisioned).",
    )

    # Relationships
    tenant: Mapped["Tenant"] = relationship()
    submissions: Mapped[list["HomeworkSubmission"]] = relationship(
        # KD-alpha: stripped ``delete-orphan``. HomeworkSubmission soft-
        # deletion routes through ``CascadeDeleteService`` per
        # ``Student.__cascades_soft_delete_to__ = [HomeworkSubmission]``.
        back_populates="student",
        cascade="save-update, merge",
    )

    def __repr__(self) -> str:
        return (
            f"Student(id={self.id!r}, tenant_id={self.tenant_id!r}, "
            f"external_id={self.external_id!r})"
        )


class HomeworkSubmission(SoftDeleteMixin, Base):
    __tablename__ = "homework_submissions"
    __table_args__ = (
        Index(
            "ix_homework_submissions_active",
            "deleted_at",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        # The attempts of a student at a task by their work (task 13): the
        # lookup K3's dedup and "a repeat of attempt N" stand on.
        Index(
            "ix_homework_submissions_attempt_fingerprint",
            "student_id",
            "authored_document_id",
            "fingerprint",
            postgresql_where=text("fingerprint IS NOT NULL"),
        ),
        CheckConstraint(
            "score IS NULL OR (score BETWEEN 0 AND 100)",
            name="ck_homework_score_range",
        ),
        CheckConstraint(
            "delivery_mode IN ('webhook', 'in_app')",
            name="ck_homework_delivery_mode",
        ),
        {"comment": "Homework submissions from external systems for Mentor review"},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True
    )
    student_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"), index=True
    )
    course_node_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("course_nodes.id", ondelete="CASCADE"),
        index=True,
        comment="Root CourseNode representing the course",
    )
    node_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("course_nodes.id", ondelete="CASCADE"),
        index=True,
        comment="Specific course node the submission targets",
    )
    authored_document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("authored_documents.id", ondelete="RESTRICT"),
        index=True,
        comment="FK → AuthoredDocument (the task). Single submission↔task "
        "anchor (KD15): tenant, course, and task_type derive through it. "
        "RESTRICT — AuthoredDocument soft-delete does not cascade to "
        "submissions (D3: submissions are student history, not task "
        "derivatives).",
    )

    # File
    file_url: Mapped[str] = mapped_column(
        String(2000), comment="S3/B2 path to the uploaded file"
    )
    file_type: Mapped[str] = mapped_column(
        Text,
        comment="MIME type as declared by the client; not width-bounded -- "
        "the docx type alone is 71 characters",
    )
    original_filename: Mapped[str | None] = mapped_column(String(500))
    file_hash: Mapped[str | None] = mapped_column(
        String(64),
        index=True,
        comment="SHA-256 hex digest for deduplication",
    )

    # Status
    status: Mapped[str] = mapped_column(
        String(30),
        default="received",
        index=True,
        comment="Lifecycle milestone (KD15 §1298): received → safety_ok → "
        "sanity_ok → reviewing → completed → delivered; terminals "
        "rejected (safety) | mismatch (sanity) | failed (error). "
        "awaiting_funds (mentor-rebuild task 03) is a hold, not a milestone: "
        "the funds port refused before the new path's first paid call, so "
        "nothing was spent; a top-up re-activates it through received. "
        "awaiting_criteria (task 09b) is the second hold: no criteria list is "
        "in force for the task, so the review waits for one; a continuation "
        "re-activates it through received.",
    )

    # Results (JSONB)
    safety_result: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB, comment="Safety check result (safe, reason, flags)"
    )
    sanity_result: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        comment="Sanity gate result (sprint-mentor T7, KD15): "
        "{verdict, confidence, reason} — does the submission look like an "
        "attempt at the declared task? A high-confidence mismatch terminates "
        "the pipeline before the (expensive) review graph; match or a "
        "low-confidence mismatch passes through to review unchanged.",
    )
    review_result: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        comment="Layered structured trace of the Mentor review (per-layer "
        "judgments, aggregate + denoised scores, history reconciliation D10). "
        "Exact internal form lands with the review graph in T6; the only key "
        "pinned now is the webhook-facing ``verdict`` {passed, correctness} "
        "read by build_reviewed_payload.",
    )
    review_markdown: Mapped[str | None] = mapped_column(
        Text, comment="Rendered Markdown of the Mentor review"
    )
    score: Mapped[int | None] = mapped_column(
        Integer,
        comment="Final (post-D10 denoising) review score 0-100 — the headline "
        "grade delivered to the caller. D1 lifts it out of the review_result "
        "JSONB into a typed column (KD15); review_result keeps the per-layer "
        "and aggregate scores. Range enforced by ck_homework_score_range.",
    )

    # Webhook
    webhook_url: Mapped[str | None] = mapped_column(
        String(2000),
        comment="Per-submission webhook URL override (falls back to tenant default)",
    )
    webhook_delivered_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    delivery_mode: Mapped[str] = mapped_column(
        String(20),
        default="webhook",
        server_default="webhook",
        comment="Where the review is delivered (Phase 6 T2, KD17). 'webhook' "
        "(mode-1, the default — caller-owned student, review POSTed back; "
        "unchanged) or 'in_app' (mode-2 — portal session submission). For "
        "'in_app' NO webhook fires even when the tenant has a default "
        "webhook_url (resolve_webhook_url returns None), and the submission "
        "terminates at 'completed' for the student to read via the read-path "
        "(it never reaches 'delivered'). Enforced by ck_homework_delivery_mode.",
    )

    # Language
    response_language: Mapped[str | None] = mapped_column(
        String(10),
        comment="Language requested for this review: ISO 639-3, normalized on entry.",
    )
    student_note: Mapped[str | None] = mapped_column(
        Text,
        comment="D7-local: student's comment/question attached to this "
        "submission (free text).",
    )

    # Billing: what the doors decided (billing/charging.py states the rule)
    price_cap_units: Mapped[int | None] = mapped_column(
        Integer,
        comment="The price of the review, in units, at which the portal took "
        "this work: the most the student is charged for it. 0 for the same "
        "work sent again. NULL: no such bound — the author pays, a test, "
        "charging off, a submission of the partner's API, a row from before "
        "the column.",
    )
    copy_of_submission_id: Mapped[uuid.UUID | None] = mapped_column(
        comment="The same work sent again: the student's earlier submission "
        "whose review the portal's doors, taking this work at 0, decided to "
        "give again; the run gives it and decides nothing. No foreign key. "
        "NULL: any other work — the run itself looks for an earlier attempt.",
    )

    # Error & tracking
    error_message: Mapped[str | None] = mapped_column(Text)
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("jobs.id", ondelete="SET NULL"), index=True
    )

    # ── Project base + snapshot (KD18 P2; POPULATED BY P3) ──
    # P2 lands these four nullable carriers; the project delta-submit path
    # (P3) fills them when a project submission is normalized against a base.
    # Nullable with NO server_default — P3 consumes them without a second
    # migration; NULL means "not a project submission".
    base_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("project_bases.id", ondelete="SET NULL"),
        index=True,
        comment="FK → ProjectBase version this project submission was diffed "
        "against (KD18). SET NULL — the submission's own snapshot columns are "
        "self-contained, so dropping a base version only clears the pointer. "
        "NULL for non-project submissions. Populated by P3.",
    )
    snapshot_key: Mapped[str | None] = mapped_column(
        String(2000),
        comment="S3 object key of the submission's normalized snapshot zip "
        "(KD18). Inherits the submission lifecycle. NULL for non-project "
        "submissions. Populated by P3.",
    )
    snapshot_hash: Mapped[str | None] = mapped_column(
        String(64),
        comment="Aggregate SHA-256 (sorted path:hash) of the submission "
        "snapshot (KD18) — the echoed base_snapshot_hash match key. NULL for "
        "non-project submissions. Populated by P3.",
    )
    snapshot_manifest: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        comment="Algorithmic manifest of the submission snapshot (KD18): "
        "schema / aggregate_hash / included / excluded / totals. NULL for "
        "non-project submissions. Populated by P3.",
    )

    # ── Attempt ledger (mentor-rebuild task 13, K2) ──
    # Written once, where the doors first read the work
    # (homework/attempt_ledger.py); NULL on every row from before K2 and on a
    # submission the doors refused. No review stage reads them; the new path's
    # dedup (homework/attempt_dedup.py, K3) matches on fingerprint and
    # task_version before the first stage, and adds ``dedup_of`` to the
    # receipt of a submission whose review it repeated (``paid_elsewhere`` — to
    # that of a continued one whose work was paid for under another).
    attempt_no: Mapped[int | None] = mapped_column(
        Integer,
        comment="Attempt number (task 13): the student's earlier attempts at "
        "this task + 1, counted when the doors first read the work. An "
        "attempt is a live submission that got a review (completed / "
        "delivered); a refused, off-task or failed one takes no number from "
        "the next. NULL before K2 and when the doors refused.",
    )
    previous_submission_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("homework_submissions.id", ondelete="SET NULL"),
        index=True,
        comment="FK → the student's latest earlier attempt at this task (task "
        "13), NULL for the first. SET NULL — a hard delete of that attempt "
        "only clears the pointer.",
    )
    task_version: Mapped[str | None] = mapped_column(
        Text,
        comment="Version of the task this submission was read against (task "
        "13): AuthoredDocument.content_hash for a text or project task, the "
        "TestVersion id the stored answers name for a test. NULL before K2.",
    )
    fingerprint: Mapped[str | None] = mapped_column(
        Text,
        comment="Fingerprint of the work (task 13, K1 AttemptSnapshotter): "
        "SHA-256 hex, equal exactly when the work is the same. NULL before K2.",
    )
    attempt_receipt: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        comment="Receipt of the attempt (task 13): {attempt_no, "
        "previous_submission_id, task_version, task_version_changed, "
        "fingerprint}. NULL before K2.",
    )

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    # Relationships
    tenant: Mapped["Tenant"] = relationship()
    student: Mapped["Student"] = relationship(back_populates="submissions")
    course_node: Mapped["CourseNode"] = relationship(foreign_keys=[course_node_id])
    node: Mapped["CourseNode"] = relationship(foreign_keys=[node_id])
    authored_document: Mapped["AuthoredDocument"] = relationship()
    job: Mapped["Job | None"] = relationship()

    def __repr__(self) -> str:
        return (
            f"HomeworkSubmission(id={self.id!r}, status={self.status!r}, "
            f"student_id={self.student_id!r})"
        )


class ProjectBase(Base):
    """Append-only normalized base-archive version for a project task (KD18 P2).

    A project task (``AuthoredDocument`` with ``task_type='project'``) may
    carry a base archive — the starting project the student builds on. Each
    upload is an immutable version: re-upload creates version ``n+1`` and
    existing submissions keep the reference to the version they were diffed
    against. The active version is the latest ``READY`` one.

    Lifecycle (``state``): ``pending`` on create → the base-normalize ARQ job
    (Job-row, zero LLM) runs the deterministic normalizer and either sets
    ``ready`` (with ``snapshot_key`` / ``snapshot_hash`` / ``manifest``
    populated) or ``failed`` (with ``failure_reason``). The ``snapshot_hash``
    is the aggregate hash of the normalized snapshot — the echo-match key a
    project submission is checked against (P3), so it is indexed for the
    WHERE-match against any version.

    Plain ``Base`` (no ``SoftDeleteMixin``): versions are append-only and
    removed only when the parent document is deleted (FK CASCADE).
    """

    __tablename__ = "project_bases"
    __table_args__ = (
        Index(
            "ix_project_bases_snapshot_hash",
            "snapshot_hash",
        ),
        Index(
            "uq_project_base_document_version",
            "authored_document_id",
            "version",
            unique=True,
        ),
        CheckConstraint(
            "state IN ('pending', 'ready', 'failed')",
            name="ck_project_bases_state",
        ),
        {
            "comment": "Append-only normalized base-archive versions for "
            "project tasks (KD18)",
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    authored_document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("authored_documents.id", ondelete="CASCADE"),
        comment="FK → AuthoredDocument (the project task). CASCADE — deleting "
        "the task removes its base versions. The composite "
        "(authored_document_id, version) unique index covers this FK (leftmost "
        "prefix), so no standalone FK index.",
    )
    version: Mapped[int] = mapped_column(
        Integer,
        comment="Monotonic 1-based version per document. Re-upload = new "
        "version; existing submissions retain their referenced version. "
        "Active version = latest READY. Unique per document.",
    )
    archive_key: Mapped[str] = mapped_column(
        String(2000),
        comment="S3 object key of the raw uploaded base archive (the original "
        "the student downloads).",
    )
    snapshot_key: Mapped[str | None] = mapped_column(
        String(2000),
        nullable=True,
        default=None,
        comment="S3 object key of the normalized canonical zip. NULL until READY.",
    )
    snapshot_hash: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        default=None,
        comment="Aggregate SHA-256 (sorted path:hash) of the normalized "
        "snapshot — the echo-match key (P3 matches submissions against any "
        "version). NULL until READY. Indexed (non-unique) for the WHERE-match.",
    )
    manifest: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB,
        nullable=True,
        default=None,
        comment="Algorithmic manifest (schema / aggregate_hash / included / "
        "excluded / totals) of the normalized snapshot. NULL until READY.",
    )
    state: Mapped[str] = mapped_column(
        String(20),
        default="pending",
        server_default="pending",
        comment="Normalization lifecycle: pending → ready | failed(reason). "
        "Enforced by ck_project_bases_state.",
    )
    failure_reason: Mapped[str | None] = mapped_column(
        Text,
        comment="Human-readable failure reason when state='failed' (the "
        "SecurityRejectedError category / NormalizerError message). NULL "
        "otherwise.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    # Relationships
    authored_document: Mapped["AuthoredDocument"] = relationship()

    def __repr__(self) -> str:
        return (
            f"ProjectBase(id={self.id!r}, "
            f"authored_document_id={self.authored_document_id!r}, "
            f"version={self.version!r}, state={self.state!r})"
        )


# ──────────────────────────────────────────────
# Student portal — identity & access (Phase 6 T1, KD17 §3 + §5)
# ──────────────────────────────────────────────


class StudentCredential(Base):
    """Native portal login credential, 1:1-optional with ``Student`` (KD17).

    The portal overlay gives a ``Student`` its own session-based login on
    top of the integration mode (caller-owned ``external_id`` + webhook),
    which is left untouched. Most integration-mode students carry NO
    credential — the 1:1 is optional, modelled as a separate table rather
    than columns on ``Student`` so the integration record stays pure.

    Lifecycle is ``is_active`` (NOT soft-delete): "revoke access" sets
    ``is_active = False`` while the ``Student`` and its history are kept
    (DD-6-A — full soft-delete of a student does not exist). A plain
    ``Base`` (no ``SoftDeleteMixin``) deliberately keeps this table out of
    the cascade-soft-delete machinery; the ``Student → HomeworkSubmission``
    cascade is untouched by T1.

    ``login`` is unique per tenant (composite unique ``(tenant_id, login)``):
    the portal is tenant-scoped and the login lookup happens BEFORE the
    student is known, so ``tenant_id`` lives here and the login route
    resolves the tenant explicitly rather than guessing.
    """

    __tablename__ = "student_credentials"
    __table_args__ = (
        Index(
            "uq_student_credential_tenant_login",
            "tenant_id",
            "login",
            unique=True,
        ),
        Index(
            "ix_student_credentials_confirmed_email",
            text("lower(recovery_email)"),
            postgresql_where=text("recovery_email_confirmed_at IS NOT NULL"),
        ),
        {"comment": "Native portal login credential, 1:1-optional with Student"},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    student_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"),
        unique=True,
        index=True,
        comment="FK → Student (UNIQUE — 1:1-optional credential per KD17)",
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"),
        index=True,
        comment="Owning tenant. Present here (not derived) because login "
        "lookup is by (tenant_id, login) before the student is known.",
    )
    login: Mapped[str] = mapped_column(
        String(200),
        comment="Student login, unique per tenant (composite unique with tenant_id).",
    )
    password_hash: Mapped[str] = mapped_column(
        Text,
        comment="Argon2id password hash (argon2-cffi). Raw password is never "
        "stored and shown only once at provisioning.",
    )
    is_active: Mapped[bool] = mapped_column(
        default=True,
        comment="False = access revoked (login + existing bearer tokens "
        "rejected at the per-request is_active check). Student and history "
        "are retained (DD-6-A).",
    )
    recovery_email: Mapped[str | None] = mapped_column(
        String(320),
        nullable=True,
        comment="Optional student-owned recovery email (Phase 6 R2). The "
        "student sets and confirms it in the portal; the tenant does not "
        "supply it. NULL = none set. A forgot-password link is only ever "
        "sent to a CONFIRMED address (recovery_email_confirmed_at NOT NULL).",
    )
    recovery_email_confirmed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="When the recovery_email was confirmed (Phase 6 R2). NULL "
        "while pending; changing recovery_email resets this to NULL.",
    )
    session_version: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default=text("0"),
        comment="Number the portal session tokens are issued under (their sv "
        "claim). A token with another number is refused, so adding one ends "
        "every session: done on a change of password_hash, recovery_email or "
        "is_active.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:
        return (
            f"StudentCredential(id={self.id!r}, student_id={self.student_id!r}, "
            f"login={self.login!r}, is_active={self.is_active!r})"
        )


class StudentCredentialToken(Base):
    """Single-use recovery token for a ``StudentCredential`` (Phase 6 R2).

    Backs both self-service flows keyed by ``purpose``: ``password_reset``
    (forgot-password) and ``email_confirm`` (recovery-email verification).
    The raw token is generated with ``secrets.token_urlsafe`` and emailed;
    only its SHA-256 hash (``hash_api_key``, the fast unsalted API-key hasher,
    NOT the slow argon2 password hasher) is stored here, so a DB read cannot
    reconstruct a live token.

    Single-use is enforced by ``used_at`` (redeeming stamps it). Issuing a new
    token of the same purpose for a credential first burns any unused siblings
    (mass ``used_at`` stamp), so only the latest link works; a change of the
    password or of the recovery address burns the unused tokens of both
    purposes. Redemption also live-checks ``credential.is_active`` at the route
    (mirror of ``get_current_student``): revoking access invalidates
    outstanding tokens without touching this table, and a reset never revives a
    revoked credential.

    A plain ``Base`` (no soft-delete) — tokens are transient; ``ON DELETE
    CASCADE`` from the credential removes them with it.
    """

    __tablename__ = "student_credential_tokens"
    __table_args__ = (
        CheckConstraint(
            "purpose IN ('password_reset', 'email_confirm')",
            name="ck_student_credential_token_purpose",
        ),
        Index(
            "uq_student_credential_token_hash",
            "token_hash",
            unique=True,
        ),
        Index(
            "ix_student_credential_tokens_credential_purpose",
            "credential_id",
            "purpose",
        ),
        {"comment": "Single-use recovery token (password_reset / email_confirm)"},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    credential_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("student_credentials.id", ondelete="CASCADE"),
        comment="FK → StudentCredential the token belongs to. The composite "
        "(credential_id, purpose) index covers both the burn-siblings query "
        "and the FK cascade (leftmost prefix), so no standalone FK index.",
    )
    purpose: Mapped[str] = mapped_column(
        String(32),
        comment="Token flow: 'password_reset' or 'email_confirm' (CHECK-guarded).",
    )
    token_hash: Mapped[str] = mapped_column(
        String(64),
        comment="SHA-256 hex of the raw token (hash_api_key). The redemption "
        "lookup is by hash (unique index); the raw token is never stored.",
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        comment="Expiry (issue time + purpose TTL: reset short, confirm long).",
    )
    used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="When redeemed (single-use). NULL = unused. Issuing a new "
        "token of the same purpose also stamps outstanding siblings.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    def __repr__(self) -> str:
        return (
            f"StudentCredentialToken(id={self.id!r}, "
            f"credential_id={self.credential_id!r}, purpose={self.purpose!r}, "
            f"used_at={self.used_at!r})"
        )


class StudentEnrollment(Base):
    """Student↔course access grant (KD17). Source of truth is our side.

    Binds a ``Student`` to a course (a root ``CourseNode``). The bind route
    validates root-ness (``parent_id IS NULL``) structurally — the FK alone
    cannot enforce it. Unbind is a row DELETE (a grant, not history; the
    student's submissions FK the ``AuthoredDocument``, not the enrollment, so
    there are no orphans). A plain ``Base`` — no soft-delete.

    T1 builds the model + bind/unbind only; enforcement of course
    visibility by enrollment is deferred to the read-path (T2) / portal (T4).
    """

    __tablename__ = "student_enrollments"
    __table_args__ = (
        Index(
            "uq_student_enrollment",
            "student_id",
            "course_node_id",
            unique=True,
        ),
        CheckConstraint(
            "source IN ('author', 'self')",
            name="ck_student_enrollments_source",
        ),
        {"comment": "Student↔course access grant (KD17); unbind = row DELETE"},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    student_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"),
        index=True,
        comment="FK → Student.",
    )
    course_node_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("course_nodes.id", ondelete="CASCADE"),
        index=True,
        comment="FK → root CourseNode (the course). Root-ness "
        "(parent_id IS NULL) is validated at the bind route, not the FK.",
    )
    source: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("'author'"),
        comment="Who made the grant (O-1): 'author' — the author bound the "
        "student (POST /students/enrollments); 'self' — the student enrolled "
        "by the course's link. CHECK-guarded.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    def __repr__(self) -> str:
        return (
            f"StudentEnrollment(id={self.id!r}, student_id={self.student_id!r}, "
            f"course_node_id={self.course_node_id!r})"
        )


class MaterialOpening(Base):
    """A material a student has opened in the portal, and when first.

    A fact with no count and no duration: those are not collected. The student
    alone is told of it — the course tree marks the steps already opened — and
    it goes with their account (:mod:`course_supporter.student_deletion`).
    """

    __tablename__ = "material_openings"
    __table_args__ = (
        {
            "comment": "Which materials a student has opened in the portal: one "
            "row for a student and a material"
        },
    )

    student_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"),
        primary_key=True,
        comment="FK → Student.",
    )
    authored_document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("authored_documents.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
        comment="FK → the AuthoredDocument opened.",
    )
    first_opened_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        comment="When the student first opened the material, by the database's "
        "clock. Opening it again changes nothing.",
    )


class PortalSignup(Base):
    """A self-enrollment request waiting for its email to be confirmed (O-1).

    A visitor with the course's link (``CourseNode.enroll_key``) fills the
    signup form; this row keeps what they gave until they follow the mailed
    confirm link. Until then NOTHING else exists: no ``Student``, no
    ``StudentCredential``, no ``StudentEnrollment``, no billing account — so an
    unconfirmed request is in neither the author's roster nor billing. Confirm
    creates all of them in one transaction and stamps ``confirmed_at`` +
    ``student_id``.

    Only the SHA-256 of the confirm token is stored (``token_hash``, unique);
    resending replaces it, so only the newest link works. ``login`` is held
    while the request is pending: the partial unique index on
    ``(tenant_id, login) WHERE confirmed_at IS NULL`` lets one pending request
    per login exist, and the signup route first drops an expired pending
    request of the same login. Expired requests and confirmed ones older than
    30 days are deleted by the ``portal_signups_cleanup`` periodic task, so the
    password hash is not kept past that. A plain ``Base`` — no soft-delete.
    """

    __tablename__ = "portal_signups"
    __table_args__ = (
        CheckConstraint("email = lower(email)", name="ck_portal_signups_email_lower"),
        CheckConstraint(
            "text_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_portal_signups_text_sha256",
        ),
        CheckConstraint(
            "source_tag ~ '^[a-z0-9_-]{1,40}$'",
            name="ck_portal_signups_source_tag",
        ),
        Index("uq_portal_signups_token_hash", "token_hash", unique=True),
        Index(
            "uq_portal_signups_pending_login",
            "tenant_id",
            "login",
            unique=True,
            postgresql_where=text("confirmed_at IS NULL"),
        ),
        {
            "comment": "Self-enrollment request by a course link, waiting for "
            "email confirmation (O-1)"
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"),
        index=True,
        comment="The tenant (author) whose course is joined.",
    )
    course_node_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("course_nodes.id", ondelete="CASCADE"),
        index=True,
        comment="FK → root CourseNode (the course) whose link was used. The "
        "link was checked at signup; confirm enrolls even if it is closed since.",
    )
    login: Mapped[str] = mapped_column(
        String(200),
        comment="The login asked for; becomes StudentCredential.login at "
        "confirm. Held by one pending request per tenant (partial unique index).",
    )
    password_hash: Mapped[str] = mapped_column(
        Text,
        comment="Argon2id hash of the password given (argon2-cffi); copied to "
        "the credential at confirm. The raw password is never stored.",
    )
    email: Mapped[str] = mapped_column(
        String(320),
        comment="The email given, lower-cased (CHECK). Becomes the confirmed "
        "recovery_email of the credential at confirm.",
    )
    display_name: Mapped[str | None] = mapped_column(
        String(200),
        comment="Portal display name given, if any.",
    )
    interface_language: Mapped[str | None] = mapped_column(
        String(10),
        comment="Language of the portal pages chosen at signup: ISO 639-3, "
        "normalized on entry; picks the email language and becomes "
        "Student.interface_language at confirm. NULL = not chosen (Ukrainian "
        "email).",
    )
    adult_confirmed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        comment='When the visitor marked "I am 18 or older" (required); '
        "becomes Student.adult_confirmed_at at confirm.",
    )
    terms_version: Mapped[str] = mapped_column(
        String(32),
        comment="Revision of the billing terms agreed to at signup (the one "
        "in force then); recorded as the student's consent at confirm.",
    )
    text_sha256: Mapped[str] = mapped_column(
        String(64),
        comment="SHA-256 (hex) of the terms text shown, as the client "
        "reports it; recorded with the consent at confirm.",
    )
    token_hash: Mapped[str] = mapped_column(
        String(64),
        comment="SHA-256 hex of the raw confirm token (hash_api_key); the raw "
        "token lives only in the mailed link. Replaced on resend.",
    )
    source_tag: Mapped[str | None] = mapped_column(
        String(40),
        nullable=True,
        comment="Campaign tag of the page the visitor came from (the src "
        "parameter of the join link, Б-4): a-z, 0-9, '-', '_', 1-40 chars "
        "(CHECK). NULL = none, or an invalid one ignored at signup. Copied to "
        "the enrollment event at confirm.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        comment="created_at + 7 days; an unconfirmed request past it is void "
        "and deleted by the cleanup task. Resend does not extend it.",
    )
    confirmed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="When the email was confirmed and the student created. NULL = pending.",
    )
    student_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("students.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="FK → the Student created at confirm. NULL while pending.",
    )

    def __repr__(self) -> str:
        return (
            f"PortalSignup(id={self.id!r}, tenant_id={self.tenant_id!r}, "
            f"course_node_id={self.course_node_id!r}, "
            f"confirmed_at={self.confirmed_at!r})"
        )


class EnrollmentEvent(Base):
    """A student was enrolled in a course — the fact, kept for the funnel (Б-4).

    Written in the same transaction as the ``StudentEnrollment`` it records
    (``StudentEnrollmentRepository.bind`` is the one door for both), by an
    author's grant and by self-enrollment alike. Unlike the grant it is
    history: unbinding, or deleting the student on request, removes the
    grant and leaves the event. Enrolled again after an unbind — a new event.

    Insert-only (``billing_refuse_update`` trigger refuses UPDATE). No personal
    data: ids, the grant's source and a campaign tag. ``student_id`` has no ON
    DELETE action — a deleted student's row stays as an anonymized marker
    (soft delete), and the event keeps pointing at it.
    """

    __tablename__ = "enrollment_events"
    __table_args__ = (
        CheckConstraint(
            "source IN ('author', 'self')",
            name="ck_enrollment_events_source",
        ),
        CheckConstraint(
            "source_tag ~ '^[a-z0-9_-]{1,40}$'",
            name="ck_enrollment_events_source_tag",
        ),
        {
            "comment": "Enrollment facts for the promotion funnel (Б-4); "
            "insert-only, outlive the grant and the student's deletion"
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"),
        index=True,
        comment="FK → the tenant whose course was joined.",
    )
    course_node_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("course_nodes.id", ondelete="CASCADE"),
        index=True,
        comment="FK → root CourseNode (the course).",
    )
    student_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("students.id"),
        index=True,
        comment="FK → Student, no ON DELETE action: a deleted student stays "
        "as an anonymized row and the event keeps pointing at it.",
    )
    source: Mapped[str] = mapped_column(
        Text,
        comment="Who made the grant, as student_enrollments.source: 'author' "
        "or 'self'. CHECK-guarded.",
    )
    source_tag: Mapped[str | None] = mapped_column(
        String(40),
        nullable=True,
        comment="Campaign tag of a self-enrollment (the join link's src), "
        "same rule as portal_signups.source_tag. NULL = none or an author's "
        "grant.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        index=True,
        comment="When the student was enrolled; the funnel's period reads it.",
    )

    def __repr__(self) -> str:
        return (
            f"EnrollmentEvent(id={self.id!r}, course_node_id={self.course_node_id!r}, "
            f"student_id={self.student_id!r}, source={self.source!r})"
        )


class StudentFeedback(Base):
    """What one student said about one thing they were shown (task 05).

    One row per (target, student): a second touch on the same review REPLACES
    the first, it does not add a row. The database holds that rule
    (``uq_student_feedback_target``), not only the code — the two entry points
    write through one core, but two requests can still race, and a unique index
    is the only thing that decides such a race the same way every time.

    The target is a PAIR — kind + id — and carries no foreign key on purpose
    (ratified 2026-09-18). The second echelon points feedback at a remark and
    at a library link, which live in different tables; a column per kind of
    target would grow with the vocabulary, and a polymorphic FK does not exist.
    What a FK would have bought — "the target is real" — is bought instead by
    the single writer: the core reads the submission, and its review, before it
    writes anything.

    No soft-delete, and no cascade (KD3 is not weakened here): a cascade is
    resolved BY the foreign key the target deliberately does not have
    (``CascadeDeleteService``), and the reads this task ships filter on the
    live submission and the live student anyway. A submission restored from a
    soft-delete brings its touches back with it, without a second restore.

    Counters are NOT stored here: they are counted on read, from these rows
    (``03-BINDING.md`` §2.14, clarification of 2026-09-18). A stored counter
    would be a second source of truth for a number this table already answers.

    Two of the rules above hold for TOUCHES, which is all this table carries
    today, and the member that changes them is known: a reply (second echelon)
    is a record of a conversation branch (§2.14), so several of them can sit on
    one target from one student, and a reply carries text where a touch carries
    an answer. The migration that adds it narrows ``uq_student_feedback_target``
    to touches — a partial unique index — and makes ``value`` nullable. Neither
    is built now: for touches the plain uniqueness is the correct rule, and a
    partial index built for a member that does not exist would be guesswork.
    """

    __tablename__ = "student_feedback"
    __table_args__ = (
        CheckConstraint(
            _one_of("target_kind", FeedbackTargetKind),
            name="ck_student_feedback_target_kind",
        ),
        CheckConstraint(_one_of("kind", FeedbackKind), name="ck_student_feedback_kind"),
        CheckConstraint(
            _one_of("value", FeedbackValue), name="ck_student_feedback_value"
        ),
        Index(
            "uq_student_feedback_target",
            "target_kind",
            "target_id",
            "student_id",
            unique=True,
        ),
        {
            "comment": "One student's feedback on one target (mentor-rebuild "
            "task 05). One row per (target, student): a repeat touch replaces "
            "the previous one. Counters are derived on read, never stored."
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"),
        index=True,
        comment="FK → Tenant. Every read and write of feedback is scoped by it.",
    )
    student_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"),
        index=True,
        comment="FK → Student (the author of the feedback).",
    )
    target_kind: Mapped[str] = mapped_column(
        String(32),
        comment="What the feedback points at (FeedbackTargetKind). Today: "
        "'review'. A second-echelon target is a new member, not a new table.",
    )
    target_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        comment="Identifier of the target — for 'review', the "
        "HomeworkSubmission whose review it is. NO foreign key: the column "
        "addresses different tables per kind; the writing core validates it.",
    )
    kind: Mapped[str] = mapped_column(
        String(32),
        comment="The kind of feedback (FeedbackKind). Today: 'touch'.",
    )
    value: Mapped[str] = mapped_column(
        String(32),
        comment="The answer (FeedbackValue): 'helped' or 'not_helped'.",
    )
    text: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        default=None,
        comment="Optional free text. Always NULL in task 05 — a touch has no "
        "text; the column is here because a reply is the same record.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        comment="When the student first answered about this target.",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        comment="When the answer last changed. On the ON CONFLICT DO UPDATE "
        "path this column is set EXPLICITLY: SQLAlchemy does not apply a "
        "Python-side onupdate to an upsert (dialects/postgresql/dml.py).",
    )

    def __repr__(self) -> str:
        return (
            f"StudentFeedback(id={self.id!r}, target={self.target_kind!r}:"
            f"{self.target_id!r}, student_id={self.student_id!r}, "
            f"value={self.value!r})"
        )


# ──────────────────────────────────────────────
# Verdicts on criteria — mentor-rebuild task 09b
# ──────────────────────────────────────────────

_MET = VerdictValue.MET.value
_NOT_MET = VerdictValue.NOT_MET.value
_CRITERION = VerdictItemKind.CRITERION.value
_POINT = VerdictItemKind.POINT.value


class SubmissionCriterionVerdict(Base):
    """One verdict of a submission's review on one criterion or one point (task 09b).

    A row per (submission, criterion) and per (submission, mandatory point):
    the machine verdict in full, with its evidence — for the author, for tests
    and for a later look; the student never reads it raw (``PRE-PLAN.md``,
    decision 5). The score and "passed" are NOT stored: the code recounts them
    from these rows, so a stored number cannot disagree with its own source.

    **Address.** A verdict names its criterion by the list it was judged
    against — ``criteria_layer`` + ``criteria_source_id`` — together with
    ``item_id``: identifiers are stable within one list, not across the lists
    of one task version (task 08, decision 21). The list id carries no foreign
    key: it points at ``task_criteria_overrides`` or ``task_criteria_lists`` by
    layer, and both keep their old rows as soft-deleted history, so the address
    stays resolvable after an edit.

    **Proposal and decision** (KD20, extended from a person's correction to the
    code's): ``model_verdict`` is what the model said, ``verdict`` what stands.
    They part in two places — a quote the code could not find in the work turns
    "met" into "not met" (``quote_not_found``), and the resubmission safeguard
    keeps a past "met" whose quote is still in the work (``safeguard_fired``,
    ``safeguard_submission_id``). A criterion checked by mandatory points has no
    model verdict of its own: the code derives it from its points.

    **The trace of a repeat.** ``retried`` says the item was asked about once
    more; ``repeat_reason`` says why (:class:`RepeatReason`);
    ``first_model_verdict`` keeps what the model said the first time, so the
    share of repeats that changed a verdict is counted from these rows by
    reason, item and list. ``answered_by_call_id`` names the register row
    (``external_service_calls``) of the call whose answer the verdict stands
    on: its provider, model, seed, temperature and rung, and through its job
    the stage's other rows. What repeats cost is counted in the register
    alone, by ``request_kind`` (``item_repeat``, ``structural_retry``,
    ``infra_retry``), provider and model: one repeated request asks about
    every item that could not stand, so its price belongs to the request, not
    to one item or one reason. All three only on rows written since revision
    esc_request_traces; a reason only on a retried row, and a retried row
    written before revision verdict_repeat_reason has none.

    No soft-delete and no cascade, as on ``student_feedback``: the rows go with
    a hard delete of their submission (``ON DELETE CASCADE``), and the reads
    filter on the live submission. Every read is scoped by ``tenant_id``.

    **The state of the remark** (task 12a): ``remark_state`` says how the
    item's remark stands against the same item in the student's previous
    completed attempt at the same version of the task, or at an earlier one
    whose criteria the author kept (:class:`RemarkState`):
    credited or not, then and now — credited as the score counts it, "met" or
    "not met" with ``quote_not_found`` (unconfirmed). That rule is the code's
    alone (``homework/criteria_verdicts.py``): the database holds the state's
    vocabulary, not its agreement with the row's verdict, so an unconfirmed
    item that was not credited before is "fixed" on a "not met" row.

    **The hint's rung** (task 12b): ``hint_rung`` says how concrete the
    explanation's remark on a criterion of a ``task`` or a ``short_task`` is
    — 1, 2 or 3, the database's one rule; NULL on a credited criterion, on a
    "may" the work does not have, on a point, on a project's row and on every
    row written before the column. How it is counted from the state, the
    earlier attempts' rungs and the student's replies is the code's alone
    (``homework/criteria_verdicts.py``, ``hint_rung`` and ``with_hint_rungs``).
    """

    __tablename__ = "submission_criterion_verdicts"
    __table_args__ = (
        CheckConstraint(
            _one_of("criteria_layer", CriteriaLayer),
            name="ck_submission_criterion_verdicts_criteria_layer",
        ),
        CheckConstraint(
            _one_of("item_kind", VerdictItemKind),
            name="ck_submission_criterion_verdicts_item_kind",
        ),
        # A CHECK whose body is NULL passes (SQL's three-valued logic), so every
        # rule on a nullable column below says IS NOT NULL where it means it.
        # The two per-kind rules are implications, not "kind AND shape": a row
        # of an unknown kind then breaks ck_..._item_kind alone. PostgreSQL
        # tests CHECKs in alphabetical order and names only the first broken
        # one, so a rule that also failed on an unknown kind would mask it.
        CheckConstraint(
            f"(item_kind <> '{_CRITERION}' OR item_id ~ '{CRITERION_ID_PATTERN}') "
            f"AND (item_kind <> '{_POINT}' OR item_id ~ '{POINT_ID_PATTERN}')",
            name="ck_submission_criterion_verdicts_item_id_shape",
        ),
        CheckConstraint(
            f"(item_kind <> '{_CRITERION}' "
            f"OR (weight IS NOT NULL AND {_one_of('weight', WeightCategory)})) "
            f"AND (item_kind <> '{_POINT}' OR weight IS NULL)",
            name="ck_submission_criterion_verdicts_weight_of_criterion",
        ),
        CheckConstraint(
            _one_of("verdict", VerdictValue),
            name="ck_submission_criterion_verdicts_verdict",
        ),
        CheckConstraint(
            _nullable_in("model_verdict", VerdictValue),
            name="ck_submission_criterion_verdicts_model_verdict",
        ),
        CheckConstraint(
            f"item_kind = '{_CRITERION}' OR model_verdict IS NOT NULL",
            name="ck_submission_criterion_verdicts_point_judged_by_model",
        ),
        CheckConstraint(
            f"verdict <> '{_MET}' OR model_verdict IS NULL OR quote IS NOT NULL",
            name="ck_submission_criterion_verdicts_met_has_quote",
        ),
        CheckConstraint(
            "quote_file IS NULL OR quote IS NOT NULL",
            name="ck_submission_criterion_verdicts_place_of_a_quote",
        ),
        CheckConstraint(
            "(quote_line_start IS NULL AND quote_line_end IS NULL) "
            "OR (quote_file IS NOT NULL AND quote_line_start IS NOT NULL "
            "AND quote_line_end IS NOT NULL AND quote_line_start >= 1 "
            "AND quote_line_end >= quote_line_start)",
            name="ck_submission_criterion_verdicts_lines",
        ),
        CheckConstraint(
            "safeguard_fired = (safeguard_submission_id IS NOT NULL)",
            name="ck_submission_criterion_verdicts_safeguard_source",
        ),
        CheckConstraint(
            f"NOT safeguard_fired OR verdict = '{_MET}'",
            name="ck_submission_criterion_verdicts_safeguard_keeps_met",
        ),
        CheckConstraint(
            f"NOT quote_not_found OR verdict = '{_NOT_MET}' OR safeguard_fired",
            name="ck_submission_criterion_verdicts_unfound_quote_not_met",
        ),
        CheckConstraint(
            _nullable_in("remark_state", RemarkState),
            name="ck_submission_criterion_verdicts_remark_state",
        ),
        CheckConstraint(
            "hint_rung BETWEEN 1 AND 3",
            name="ck_submission_criterion_verdicts_hint_rung",
        ),
        # Not the converse: a row retried before the column has no reason.
        CheckConstraint(
            f"({_nullable_in('repeat_reason', RepeatReason)}) "
            "AND (repeat_reason IS NULL OR retried)",
            name="ck_submission_criterion_verdicts_repeat_reason",
        ),
        # A first answer only on a retried row; a retried row written before
        # the column has none, as for repeat_reason.
        CheckConstraint(
            f"({_nullable_in('first_model_verdict', VerdictValue)}) "
            "AND (first_model_verdict IS NULL OR retried)",
            name="ck_submission_criterion_verdicts_first_model_verdict",
        ),
        Index(
            "uq_submission_criterion_verdicts_submission_item",
            "submission_id",
            "item_id",
            unique=True,
        ),
        {
            "comment": "Verdicts of a submission's review on criteria and "
            "mandatory points (mentor-rebuild task 09b). One row per "
            "(submission, item); the score and the pass are recounted from "
            "these rows by the code, never stored."
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"),
        index=True,
        comment="FK → Tenant. Every read and write of verdicts is scoped by it.",
    )
    # No standalone index: uq_submission_criterion_verdicts_submission_item
    # starts with this column and serves every lookup by submission.
    submission_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("homework_submissions.id", ondelete="CASCADE"),
        comment="FK → HomeworkSubmission whose review this verdict is part of.",
    )
    criteria_layer: Mapped[str] = mapped_column(
        String(16),
        comment="Which list the verdict was judged against (CriteriaLayer): "
        "'author' — task_criteria_overrides, 'model' — task_criteria_lists.",
    )
    criteria_source_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        comment="Id of the list's row in the table criteria_layer names. NO "
        "foreign key: it addresses one of two tables, whose old rows stay as "
        "soft-deleted history.",
    )
    item_id: Mapped[str] = mapped_column(
        String(32),
        comment="The criterion ('c3') or the mandatory point ('c3.p2') judged, "
        "as identified within the list.",
    )
    item_kind: Mapped[str] = mapped_column(
        String(16),
        comment="What was judged (VerdictItemKind): 'criterion' or 'point'.",
    )
    weight: Mapped[str | None] = mapped_column(
        String(16),
        nullable=True,
        comment="The criterion's weight category when judged (WeightCategory); "
        "NULL for a point, which has no weight of its own.",
    )
    verdict: Mapped[str] = mapped_column(
        String(16),
        comment="The verdict that stands (VerdictValue): 'met' or 'not_met'.",
    )
    model_verdict: Mapped[str | None] = mapped_column(
        String(16),
        nullable=True,
        comment="What the model said (VerdictValue), kept beside the verdict "
        "that stands; NULL for a criterion derived from its points.",
    )
    quote: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="The evidence: the short quote from the work that a 'met' "
        "stands on, or the model's quote that was not found in the work.",
    )
    quote_file: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="The file the quote was found in: the archive member, or the "
        "submitted file's own name. NULL when there is no quote, or it was not "
        "found in the work.",
    )
    quote_line_start: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        comment="First line of the quote in quote_file, from 1; NULL for a "
        "document (docx, pdf), whose lines are an artefact of extraction.",
    )
    quote_line_end: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        comment="Last line of the quote in quote_file; NULL with quote_line_start.",
    )
    missing: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="One sentence on what is missing, for a 'not_met' the model "
        "gave; in the language of the course.",
    )
    retried: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=text("false"),
        comment="The model was asked once more for this item alone, its first "
        "verdict unable to stand for any reason: a 'met' without a quote, or "
        "with one of several lines, too long, too short or not found in the "
        "work; a 'not_met' without a sentence.",
    )
    repeat_reason: Mapped[str | None] = mapped_column(
        String(32),
        nullable=True,
        comment="Why the item was asked about once more (RepeatReason), as the "
        "repeated request named it: homework/criteria_verdicts.py::"
        "_repeat_reason on the model's first answer. NULL when the item was "
        "not asked again, and on rows written before revision "
        "verdict_repeat_reason even when retried is true.",
    )
    first_model_verdict: Mapped[str | None] = mapped_column(
        String(16),
        nullable=True,
        comment="What the model said about the item in its first answer "
        "(VerdictValue), on a retried row alone; model_verdict is its word "
        "after the repeat. NULL when the item was not asked again, and on rows "
        "written before revision esc_request_traces.",
    )
    # No index: the register's rows are never deleted, and a read goes from
    # the verdict to its call, by the call's primary key.
    answered_by_call_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(
            "external_service_calls.id",
            ondelete="SET NULL",
            name="fk_submission_criterion_verdicts_answered_by_call_id",
        ),
        nullable=True,
        comment="FK → ExternalServiceCall: the attempt whose answer the verdict "
        "stands on — of a retried item, the one homework/criteria_verdicts.py::"
        "_word_to_settle chose. NULL for a criterion derived from its points, "
        "when the call's row was not written, and on rows written before "
        "revision esc_request_traces.",
    )
    quote_not_found: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=text("false"),
        comment="The model said 'met' but its quote was not in the work even "
        "after the repeat — a flag for the author. The item reads 'not_met' "
        "unless the safeguard kept an earlier 'met'.",
    )
    safeguard_fired: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=text("false"),
        comment="The resubmission safeguard kept an earlier 'met' of the same "
        "item of the same list, whose quote is still in the work.",
    )
    safeguard_submission_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid,
        nullable=True,
        comment="The earlier submission whose verdict the safeguard kept. NO "
        "foreign key: a trace that outlives a hard delete of that submission.",
    )
    remark_state: Mapped[str | None] = mapped_column(
        String(16),
        nullable=True,
        comment="State of the item's remark between attempts (RemarkState), "
        "computed and written by task 12a: the item now against the same item "
        "in the previous completed attempt at the same task version. Credited "
        "— as the score counts it: 'met', or 'not_met' with quote_not_found "
        "(unconfirmed). 'new' — not credited now, and there is no such attempt "
        "(the first one, another task version) or the item was not in it; "
        "'open' — not credited then and now; 'fixed' — not credited then, "
        "credited now; 'broken' — credited then, not credited now. NULL — "
        "credited now, and credited then or nothing to compare with; also on "
        "every row written before task 12a computes it.",
    )
    hint_rung: Mapped[int | None] = mapped_column(
        SmallInteger,
        nullable=True,
        comment="How concrete the explanation's remark on this criterion is "
        "(task 12b), on a criterion of a task or a short_task that is not "
        "credited: 1 — what is wrong, why, what to do; 2 — also the exact place "
        "in the work and the name of the construct needed; 3 — also one short "
        "example on another case of this very criterion. Counted by the code "
        "from remark_state, the rungs of the earlier attempts and the "
        "student's replies on the topic. NULL — credited, a 'may' the work "
        "does not have, a point, a project's row, or a row written before "
        "task 12b.",
    )
    quote_from_base: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=text("false"),
        comment="The item fell for a quote of the project's base, the author's "
        "code, not the student's own (project chain K3): 'not_met', never "
        "unconfirmed. Written from homework/criteria_verdicts.py by "
        "storage/submission_verdict_repository.py; read by the explanation "
        "stage. Always false outside the project path.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        comment="When the verdict was written.",
    )

    def __repr__(self) -> str:
        return (
            f"SubmissionCriterionVerdict(submission_id={self.submission_id!r}, "
            f"item_id={self.item_id!r}, verdict={self.verdict!r})"
        )


class SubmissionExplanation(Base):
    """What the explanation stage wrote for one submission (task 09b).

    The stage that explains the machine verdict to the student runs before the
    builder that assembles the review, and a path's checkpoint keeps no stage
    output (``homework/path_checkpoint.py``) — so the stage's validated answer
    waits here, one row per submission, until the builder reads it. ``body``
    is that answer as the stage's own model dumps it, criterion identifiers
    included; the builder turns it into the review structure.

    A repeat run of the stage replaces the row: one per submission, which the
    unique index on ``submission_id`` holds. No soft-delete and no cascade, as
    on the verdicts.
    """

    __tablename__ = "submission_explanations"
    __table_args__ = (
        CheckConstraint(
            "language ~ '^[a-z]{3}$'",
            name="ck_submission_explanations_language",
        ),
        Index(
            "uq_submission_explanations_submission_id",
            "submission_id",
            unique=True,
        ),
        {
            "comment": "The explanation stage's answer for one submission "
            "(mentor-rebuild task 09b), kept for the builder of the review. "
            "One row per submission; a repeat run replaces it."
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"),
        index=True,
        comment="FK → Tenant. Every read and write of explanations is scoped by it.",
    )
    # No standalone index: uq_submission_explanations_submission_id serves it.
    submission_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("homework_submissions.id", ondelete="CASCADE"),
        comment="FK → HomeworkSubmission the explanation is written for.",
    )
    language: Mapped[str] = mapped_column(
        String(3),
        comment="ISO 639-3 code of the language the explanation is written in.",
    )
    body: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        comment="The stage's validated answer, as its own model dumps it.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        comment="When the explanation was first written.",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        comment="When it was last replaced. On the ON CONFLICT DO UPDATE path "
        "this column is set EXPLICITLY: SQLAlchemy does not apply a "
        "Python-side onupdate to an upsert (dialects/postgresql/dml.py).",
    )

    def __repr__(self) -> str:
        return (
            f"SubmissionExplanation(submission_id={self.submission_id!r}, "
            f"language={self.language!r})"
        )


class SubmissionCourseLinkCandidates(Base):
    """The course links found for one submission's failed criteria (task 10).

    The step that looks for places in the course where a failed criterion's
    topic is explained runs before the stages that choose among them and
    explain them, and a path's checkpoint keeps no stage output
    (``homework/path_checkpoint.py``) — so what it found waits here, one row per
    submission, as :class:`SubmissionExplanation` waits for the builder.
    ``body`` is the candidates as the step's own model dumps them.

    A repeat run of the step replaces the row: one per submission, which the
    unique index on ``submission_id`` holds. No soft-delete; the foreign key's
    ``ON DELETE CASCADE`` takes the row with its submission, as on the
    explanations.
    """

    __tablename__ = "submission_course_link_candidates"
    __table_args__ = (
        Index(
            "uq_submission_course_link_candidates_submission_id",
            "submission_id",
            unique=True,
        ),
        {
            "comment": "Course links found for one submission's failed criteria "
            "(mentor-rebuild task 10), kept for the stages after the search. "
            "One row per submission; a repeat run replaces it."
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"),
        index=True,
        comment="FK → Tenant. Every read and write of candidates is scoped by it.",
    )
    # No standalone index: uq_submission_course_link_candidates_submission_id
    # serves it.
    submission_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("homework_submissions.id", ondelete="CASCADE"),
        comment="FK → HomeworkSubmission the candidates are found for.",
    )
    body: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        comment="The candidates, as the search step's own model dumps them.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        comment="When the candidates were first written.",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        comment="When they were last replaced. On the ON CONFLICT DO UPDATE "
        "path this column is set EXPLICITLY: SQLAlchemy does not apply a "
        "Python-side onupdate to an upsert (dialects/postgresql/dml.py).",
    )

    def __repr__(self) -> str:
        return f"SubmissionCourseLinkCandidates(submission_id={self.submission_id!r})"


# ──────────────────────────────────────────────
# Comments on remarks — mentor-rebuild task 12a
# ──────────────────────────────────────────────

_MENTOR = CommentAuthor.MENTOR.value
_STUDENT = CommentAuthor.STUDENT.value
_ANSWER = CommentKind.ANSWER.value


class RemarkComment(Base):
    """One comment on one remark of a review, the student's or the Mentor's (12a).

    After a review the student may answer a remark — a question, an objection,
    a comment — and the next check answers every reply. Each of them is a row
    here. A comment names the one it replies to (``parent_id``), so a branch is
    a chain of rows from a row without a parent. The remark is addressed by
    the review's submission and the item it is on (``submission_id`` +
    ``item_id``); the student's work at one version of the task by
    ``student_id`` + ``authored_document_id`` + ``task_version``, as on
    ``homework_submissions``. A student's comment the Mentor has answered names
    the attempt whose review holds the answer (``answered_in_submission_id``);
    the mark counts only while that attempt is live and ``completed`` or
    ``delivered`` (``remark_comment_repository``). The comments with no mark
    have an index of their own.

    Not ``student_feedback``: the touches "helped / did not help" stay there,
    unchanged.

    The database holds the rules a row must keep whoever writes it: the
    vocabularies, an "answer" by the Mentor alone, a text that is not empty
    and not longer than :data:`COMMENT_MAX_CHARS` (the student's own, shorter
    limit is the code's), a confidence from 0 to 1, no topic and no answering
    attempt on the Mentor's comment, the shape of the item's identifier.

    No soft-delete and no cascade declaration, as on ``student_feedback`` and
    the verdicts: the rows go with a hard delete of their student or their
    submission (``ON DELETE CASCADE``), a reply with its parent, and the reads
    filter on the live submission and the live student. Every read is scoped
    by ``tenant_id``. Task 12a, K1 lands the table; K3 writes and reads the
    student's replies (``storage/remark_comment_repository.py``).
    """

    __tablename__ = "remark_comments"
    __table_args__ = (
        CheckConstraint(
            _one_of("author", CommentAuthor), name="ck_remark_comments_author"
        ),
        CheckConstraint(_one_of("kind", CommentKind), name="ck_remark_comments_kind"),
        # The rules across columns are implications, as on the verdicts: a row
        # of an unknown author or kind then breaks its vocabulary's rule alone.
        CheckConstraint(
            f"kind <> '{_ANSWER}' OR author = '{_MENTOR}'",
            name="ck_remark_comments_answer_by_mentor",
        ),
        CheckConstraint(
            "body ~ '[^[:space:]]'", name="ck_remark_comments_body_not_empty"
        ),
        CheckConstraint(
            f"char_length(body) <= {COMMENT_MAX_CHARS}",
            name="ck_remark_comments_body_length",
        ),
        CheckConstraint(
            _nullable_in("topic", CommentTopic), name="ck_remark_comments_topic"
        ),
        CheckConstraint(
            "topic_confidence IS NULL OR (topic_confidence BETWEEN 0 AND 1)",
            name="ck_remark_comments_topic_confidence",
        ),
        CheckConstraint(
            f"author <> '{_MENTOR}' OR (topic IS NULL AND topic_confidence IS NULL "
            "AND hostile_category IS NULL)",
            name="ck_remark_comments_topic_of_student",
        ),
        CheckConstraint(
            f"author <> '{_MENTOR}' OR answered_in_submission_id IS NULL",
            name="ck_remark_comments_answered_of_student",
        ),
        CheckConstraint(
            f"item_id ~ '{CRITERION_ID_PATTERN}' OR item_id ~ '{POINT_ID_PATTERN}'",
            name="ck_remark_comments_item_id_shape",
        ),
        # The comments on a review, remark by remark.
        Index("ix_remark_comments_submission_item", "submission_id", "item_id"),
        # The comments of a student's work at one version of a task.
        Index(
            "ix_remark_comments_student_task_version",
            "student_id",
            "authored_document_id",
            "task_version",
        ),
        # The student's comments with no mark yet. A comment whose mark names
        # an attempt that failed waits for an answer too, but is not here: the
        # readers judge the mark by its attempt (``remark_comment_repository``).
        Index(
            "ix_remark_comments_unanswered",
            "student_id",
            "authored_document_id",
            "task_version",
            postgresql_where=text(
                f"author = '{_STUDENT}' AND answered_in_submission_id IS NULL"
            ),
        ),
        {
            "comment": "Comments on the remarks of a review (mentor-rebuild task "
            "12a): the student's replies — a question, an objection, a comment "
            "— and the Mentor's answers to them. One row per comment; a row "
            "without a parent starts a branch. Written by task 12a."
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, default=_uuid7, comment="Identifier of the comment."
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"),
        index=True,
        comment="FK → Tenant. Every read and write of comments is scoped by it.",
    )
    # No standalone index: ix_remark_comments_student_task_version starts with
    # this column.
    student_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("students.id", ondelete="CASCADE"),
        comment="FK → Student whose work the comment is on: the author of a "
        "student's comment, the student a Mentor's comment answers. With "
        "authored_document_id and task_version, the student's work at one "
        "version of a task. Goes with the student (ON DELETE CASCADE).",
    )
    authored_document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("authored_documents.id", ondelete="RESTRICT"),
        comment="FK → AuthoredDocument (the task), as on homework_submissions. "
        "RESTRICT, as there: comments are student history, not a derivative "
        "of the task.",
    )
    task_version: Mapped[str] = mapped_column(
        Text,
        comment="Version of the task the branch lives in: the same value as "
        "homework_submissions.task_version of its submissions.",
    )
    # No standalone index: ix_remark_comments_submission_item starts with it.
    submission_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("homework_submissions.id", ondelete="CASCADE"),
        comment="FK → HomeworkSubmission whose review the comment belongs to: "
        "for a student's comment, the attempt whose review it replies to; for "
        "the Mentor's, the attempt in whose review it is given. Goes with that "
        "submission (ON DELETE CASCADE).",
    )
    item_id: Mapped[str] = mapped_column(
        String(32),
        comment="The criterion ('c3') or the mandatory point ('c3.p2') whose "
        "remark the comment is on: the item_id of the submission's verdict on "
        "it.",
    )
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("remark_comments.id", ondelete="CASCADE"),
        nullable=True,
        comment="FK → the comment this one replies to. NULL — the comment "
        "starts a branch. Goes with its parent (ON DELETE CASCADE).",
    )
    author: Mapped[str] = mapped_column(
        String(16),
        comment="Who wrote it (CommentAuthor): 'student' or 'mentor'.",
    )
    # A student's kind is the topic model's word once the reply is judged
    # (``topic`` is set), and until then the one the request named, or
    # ``comment`` (M-61). A row judged before that keeps the student's choice.
    # Said here and not in the column's comment: that one is a migration's.
    kind: Mapped[str] = mapped_column(
        String(16),
        comment="What it is (CommentKind): 'question', 'objection' or "
        "'comment'; 'answer' — the Mentor's alone.",
    )
    body: Mapped[str] = mapped_column(
        Text,
        comment="The text, as written: not empty, at most 4000 characters (the "
        "student's own, shorter limit is held by the code).",
    )
    topic: Mapped[str | None] = mapped_column(
        String(16),
        nullable=True,
        comment="Whether the student's comment keeps to its remark "
        "(CommentTopic): 'on_topic', 'off_topic' or 'hostile'; written by task "
        "12a once judged. NULL — not judged yet, and always on the Mentor's "
        "comment.",
    )
    topic_confidence: Mapped[float | None] = mapped_column(
        Float,
        nullable=True,
        comment="How sure the judgment of topic is, from 0 to 1; written by "
        "task 12a with topic. NULL — not judged, and always on the Mentor's "
        "comment.",
    )
    hostile_category: Mapped[str | None] = mapped_column(
        String(32),
        nullable=True,
        comment="Short code of the category of a hostile attempt; written by "
        "task 12a, which sets its values (no list is held yet). NULL — no such "
        "attempt or not judged, and always on the Mentor's comment.",
    )
    answered_in_submission_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("homework_submissions.id", ondelete="SET NULL"),
        nullable=True,
        comment="For a student's comment: FK → the attempt in whose review the "
        "Mentor answered it; written by task 12a with the answer. NULL — not "
        "answered yet, and always on the Mentor's comment; becomes NULL when "
        "that submission is deleted (ON DELETE SET NULL).",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        comment="When the comment was written.",
    )

    def __repr__(self) -> str:
        return (
            f"RemarkComment(submission_id={self.submission_id!r}, "
            f"item_id={self.item_id!r}, author={self.author!r}, "
            f"kind={self.kind!r})"
        )


# ──────────────────────────────────────────────
# Methodist layer — NodeSummary models (vision §2.2, KD6, KD9, KD10, KD11, KD12)
# ──────────────────────────────────────────────


class NodeSummaryRaw(SoftDeleteMixin, Base):
    """System-generated methodist summary of a CourseNode (vision §3 KD10).

    1:1 with CourseNode (UNIQUE on course_node_id). Produced by the
    two-pass methodist pipeline: bottom-up generates all canonical
    fields + compressed_summary; top-down generates enclosing_context
    + appends methodist_observations. Per vision rule "є вузол, є Raw"
    (v0.20.x) a Raw row exists for every CourseNode, including empty
    leaves — emptiness is null-valued content fields, NOT row absence.

    Per KD9 the ``content_hash`` covers all content fields EXCEPT
    ``enclosing_context`` (which depends on ancestors, not on own
    content). Per probe-resolved Phase 3 pre-review the second axis
    of memoization for top-down — ``enclosing_context_source_hash``
    (hash of parent enclosing_context) — lives on Raw only; the
    walker service that maintains it lands in Phase 3.2.
    """

    __tablename__ = "node_summaries_raw"
    __table_args__ = (
        Index(
            "ix_node_summaries_raw_active",
            "deleted_at",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        {
            "comment": (
                "System-generated methodist summary (vision §3 KD10) — "
                "1:1 with CourseNode; rule «є вузол, є Raw» (v0.20.x)"
            ),
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    course_node_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("course_nodes.id", ondelete="CASCADE"),
        unique=True,
        index=True,
        comment="FK to CourseNode (UNIQUE — 1:1 invariant per KD10 «є вузол, є Raw»)",
    )

    # ─── Identity (KD3 scrub targets — str) ──────
    title: Mapped[str | None] = mapped_column(String(500))
    description: Mapped[str | None] = mapped_column(Text)

    # ─── Learning outcomes ───────────────────────
    learning_objectives: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'[]'::jsonb"),
        comment="Bloom-taxonomy outcome statements (3-7; overflow → observations)",
    )
    knowledge: Mapped[list[dict[str, str]]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'[]'::jsonb"),
        comment="LearningOutcomeItem[]: {name, description} — what student WILL KNOW",
    )
    skills: Mapped[list[dict[str, str]]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'[]'::jsonb"),
        comment="LearningOutcomeItem[]: {name, description} — what student WILL DO",
    )

    # ─── Assessment ──────────────────────────────
    success_criteria: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'[]'::jsonb"),
    )
    assessment_approach: Mapped[str | None] = mapped_column(Text)

    # ─── Methodology ─────────────────────────────
    teaching_approach: Mapped[str | None] = mapped_column(Text)
    key_activities: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'[]'::jsonb"),
    )
    common_mistakes: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'[]'::jsonb"),
        comment="EXPLICIT-only (per KD10) — items mentioned in source documents",
    )

    # ─── Concepts (navigation) ───────────────────
    main_concepts: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'[]'::jsonb"),
    )
    secondary_concepts: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'[]'::jsonb"),
    )

    # ─── Cross-level context ─────────────────────
    compressed_summary: Mapped[str | None] = mapped_column(
        Text,
        comment="1-2k tokens, KD10 bottom-up output — passed to parent on next walk",
    )
    enclosing_context: Mapped[str | None] = mapped_column(
        Text,
        comment="1-2k tokens, KD10 top-down output — NOT included in content_hash "
        "(depends on ancestors, not own content); NULL on root (top-down skipped)",
    )

    # ─── Raw-only ────────────────────────────────
    methodist_observations: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'[]'::jsonb"),
        comment="Methodist annotations from both passes; Raw-only (not in Final)",
    )

    # ─── Size metrics ────────────────────────────
    own_documents_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    own_chars_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    cumulative_documents_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    cumulative_chars_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )

    # ─── Hash axes ───────────────────────────────
    # Python type ``str | None`` for HashableEntity Protocol compat;
    # DB-level NOT NULL + server_default makes runtime NULL impossible.
    content_hash: Mapped[str | None] = mapped_column(
        String(64),
        nullable=False,
        server_default=text(
            "'bcaf467defc6a11d9f437368b2388f310b8538fc2fe21621587f69175766cadd'"
        ),
        comment="Materialised content_hash (vision §3 KD9, SHA-256 hex) — "
        "SHA256 over all content fields EXCEPT enclosing_context. "
        "server_default = EMPTY_NODE_SUMMARY_RAW_CONTENT_HASH (rule "
        "«визначений хеш, ніколи NULL» — Phase 3.1 Q-G).",
    )
    enclosing_context_source_hash: Mapped[str | None] = mapped_column(
        String(64),
        comment="Top-down memoization key (KD10) = hash of parent's "
        "enclosing_context. Raw-only — Final does not carry this key. "
        "NULL until first top-down walk populates it (walker — Phase 3.2).",
    )
    source_content_hash: Mapped[str | None] = mapped_column(
        String(64),
        comment="Bottom-up memoization key (KD10 line 1011) = "
        "CourseNode.content_hash at the time Pass 1 last completed. "
        "Distinct from self ``content_hash`` (which hashes own "
        "generated fields per KD9 line 729). NULL until first Pass 1 "
        "lands; written by the Phase 3.2.2 orchestrator after the LLM "
        "hook commits per-node.",
    )

    # ─── Timestamps ──────────────────────────────
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class NodeSummaryFinal(SoftDeleteMixin, Base):
    """Editable canonical methodist summary for downstream agents (vision §3 KD11).

    1:1 with CourseNode (UNIQUE on course_node_id). Created as a
    bitwise copy of NodeSummaryRaw immediately after Raw generation;
    edited by the author thereafter. Three write channels (KD11):
    (1) automatic overwrite on Raw regeneration (resets approved_at),
    (2) author manual edit, (3) top-down direct refresh of
    ``enclosing_context`` + ``enclosing_context_updated_at`` WITHOUT
    resetting approved_at (third channel — KD11 explicit exception).

    Per KD11 ``enclosing_context`` is read-only on Final (not author-
    editable); ``main_concepts`` / ``secondary_concepts`` are read-only
    copies of Raw (concept-based navigation invariant). ``compressed_summary``
    is NOT stored on Final — downstream gets the full fields, so
    duplicating the bottom-up bridge would be redundant.

    Empty-leaf author flow (Phase 3.1 MVP — operator-ratified question 6):
    ``is_manual`` + ``manual_description`` allow the author to
    populate an empty leaf manually as a future generalisation
    point. ``methodist_observations`` is Raw-only and intentionally
    absent here.
    """

    __tablename__ = "node_summaries_final"
    __table_args__ = (
        Index(
            "ix_node_summaries_final_active",
            "deleted_at",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        {
            "comment": (
                "Editable canonical methodist summary (vision §3 KD11) — "
                "1:1 with CourseNode; downstream source of truth"
            ),
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    course_node_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("course_nodes.id", ondelete="CASCADE"),
        unique=True,
        index=True,
        comment="FK to CourseNode (UNIQUE — 1:1 invariant per KD11)",
    )

    # ─── Editable by author (11 content fields) ──
    title: Mapped[str | None] = mapped_column(String(500))
    description: Mapped[str | None] = mapped_column(Text)
    learning_objectives: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    knowledge: Mapped[list[dict[str, str]]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    skills: Mapped[list[dict[str, str]]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    success_criteria: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    assessment_approach: Mapped[str | None] = mapped_column(Text)
    teaching_approach: Mapped[str | None] = mapped_column(Text)
    key_activities: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    common_mistakes: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )

    # ─── Read-only — copied from Raw (KD11) ──────
    main_concepts: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    secondary_concepts: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    enclosing_context: Mapped[str | None] = mapped_column(
        Text,
        comment="Read-only on Final (KD11). Refreshed via third channel "
        "(top-down direct write) WITHOUT resetting approved_at. "
        "NULL on root (top-down skipped). NOT included in content_hash.",
    )

    # ─── Empty-leaf author flow (probe-resolved question 6, MVP 3.1) ─
    is_manual: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
        comment="True when Final was author-created/edited on an empty "
        "leaf rather than copied from a Raw with content.",
    )
    manual_description: Mapped[str | None] = mapped_column(
        Text,
        comment="Author-provided description for empty-leaf author-flow.",
    )

    # ─── Size metrics ────────────────────────────
    own_documents_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    own_chars_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    cumulative_documents_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    cumulative_chars_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )

    # ─── Hash axis ───────────────────────────────
    # Python type ``str | None`` for HashableEntity Protocol compat;
    # DB-level NOT NULL + server_default makes runtime NULL impossible.
    content_hash: Mapped[str | None] = mapped_column(
        String(64),
        nullable=False,
        server_default=text(
            "'85ef8d5f3881ffae484d1c1b47d18c0984b19c03bc9dd44e6fc1010e9fcdbf03'"
        ),
        comment="Materialised content_hash (vision §3 KD9, SHA-256 hex) — "
        "SHA256 over all content fields EXCEPT enclosing_context. "
        "server_default = EMPTY_NODE_SUMMARY_FINAL_CONTENT_HASH (rule "
        "«визначений хеш, ніколи NULL» — Phase 3.1 Q-G).",
    )

    # ─── Approval pair (read as two dates per KD11) ──────────
    approved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        comment="NULL after automatic Raw-overwrite; set by explicit author "
        "approve. Top-down third channel refresh does NOT reset this.",
    )
    enclosing_context_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        comment="When top-down last refreshed enclosing_context. Paired "
        "with approved_at — content can be approved BEFORE the latest "
        "context refresh. NULL on root (top-down skipped) and until "
        "the first top-down walk lands.",
    )

    # ─── Timestamps ──────────────────────────────
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class NodeSummaryFinalPreviousSnapshot(SoftDeleteMixin, Base):
    """Single-version snapshot of NodeSummaryFinal before last overwrite (KD11).

    1:1 with NodeSummaryFinal (UNIQUE on node_summary_final_id) — at
    most ONE prior version is kept, not a history. Lifecycle (KD11):

    - Created on the FIRST automatic overwrite (Raw regeneration).
    - REPLACED in-place on every subsequent overwrite.
    - HARD-DELETED on explicit author approve (KD12 Path 3 — the
      prior version is irrelevant once the current state is approved).
    - Cascade soft-deleted with scrub on CourseNode soft-delete
      (KD3 + KD12 — operator-ratified Q-B (a) at 3.1 pre-flight:
      both soft-delete-with-scrub and hard-delete-on-approve are
      legitimate, non-conflicting paths).
    """

    __tablename__ = "node_summaries_final_previous_snapshots"
    __table_args__ = (
        Index(
            "ix_node_summaries_final_previous_snapshots_active",
            "deleted_at",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        {
            "comment": (
                "Single prior version of NodeSummaryFinal (vision §3 KD11) — "
                "1:1; replaced on overwrite; hard-deleted on approve"
            ),
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    node_summary_final_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("node_summaries_final.id", ondelete="CASCADE"),
        unique=True,
        index=True,
        comment="FK to NodeSummaryFinal (UNIQUE — single-version invariant)",
    )
    snapshot: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'{}'::jsonb"),
        comment="Bitwise copy of prior NodeSummaryFinal content fields.",
    )
    replaced_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        comment="When the prior version was overwritten by automatic Raw regen.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class TaskCriteria(SoftDeleteMixin, Base):
    """Cached decomposition of a task into checkable criteria (vision §1386, D11).

    **An archive since mentor-rebuild task 08:** no code composes, reads or
    stores criteria in it any more. The criteria list of a task version lives
    in ``TaskCriteriaList`` and the author's edit in ``TaskCriteriaOverride``;
    the rows here stay as the criteria earlier reviews were graded against,
    and the soft-delete cascade still marks them deleted with their task.
    What follows describes the table as it worked until then.

    1:1 (active) with a task ``AuthoredDocument`` — one ACTIVE row per
    task (PARTIAL unique on ``authored_document_id`` WHERE
    ``deleted_at IS NULL``). An LLM decomposition step derives the
    checkable criteria once per task *version*; the Mentor review graph
    (T6) then reuses them read-through so the per-submission review does
    not re-derive them. The cache is a correctness/fairness guarantee,
    NOT an optimisation: the decomposition is non-deterministic, so
    without it two attempts at the same task would be graded against
    different criteria.

    Mirrors the ``NodeSummaryRaw`` cache apparatus (KD11). Two version
    keys gate a reuse hit, BOTH must equal the current document:

    * ``source_content_hash`` — content axis = ``AuthoredDocument
      .content_hash`` at compute time (analogue of
      ``NodeSummaryRaw.source_content_hash``).
    * ``source_task_type`` — type axis = ``AuthoredDocument.task_type``
      at compute time; the decomposition is task_type-aware (a test and
      a project decompose differently), so re-typing the task
      invalidates the cache alongside a content change.

    A mismatch (re-ingest changed the content, or the author re-typed
    the task) releases the old active row and inserts a fresh one — the
    same release-old/insert-new reprocess discipline as
    ``DocumentSummary`` (Task 3.2.6 Finding 2); soft-deleted history
    coexists with the single active row.

    MVP scope (sprint-mentor T4) was compute + cache + reuse only; the
    author-editable slice of D11 arrived with task 08, in its own table
    (``TaskCriteriaOverride``), not as a sibling of this one.

    Like ``NodeSummaryRaw`` / ``NodeSummaryFinal`` this is a LEAF of the
    content_hash graph — derivative of the task, never a Merkle parent —
    so it is excluded from every content_hash formula.
    """

    __tablename__ = "task_criteria"
    __table_args__ = (
        Index(
            "ix_task_criteria_active",
            "deleted_at",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        # Active-only 1:1 invariant: at most one criteria row per task among
        # non-soft-deleted rows. A re-version soft-deletes the old row before
        # inserting the new one (mirrors DocumentSummary, Task 3.2.6), so this
        # partial-active unique holds while soft-deleted history coexists.
        Index(
            "uq_task_criteria_authored_document_id_active",
            "authored_document_id",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        {
            "comment": (
                "Archive since mentor-rebuild task 08: the cached task→criteria "
                "decomposition (vision §1386, D11) reviews read until then — one "
                "ACTIVE row per task version; the column comments describe the "
                "table as it worked then. No code reads or writes it but the "
                "soft-delete cascade, which marks its rows deleted with their "
                "task; criteria lists live in task_criteria_lists."
            ),
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    authored_document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("authored_documents.id", ondelete="CASCADE"),
        index=True,
        comment="FK to the task AuthoredDocument (active-only 1:1 invariant per "
        "uq_task_criteria_authored_document_id_active). Hard-delete cascades "
        "with the document; soft-delete cascades via "
        "AuthoredDocument.__cascades_soft_delete_to__.",
    )
    criteria: Mapped[list[dict[str, str]]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'[]'::jsonb"),
        comment="The decomposition: list of checkable criteria, each "
        "{statement, evidence}. Non-empty for a materialised row "
        "(semantic minimum enforced at compute time).",
    )
    source_content_hash: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        comment="Content-axis version key = AuthoredDocument.content_hash at "
        "compute time (mirrors NodeSummaryRaw.source_content_hash). A reuse "
        "hit requires this to equal the document's current content_hash.",
    )
    source_task_type: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        comment="Type-axis version key = AuthoredDocument.task_type at compute "
        "time. The decomposition is task_type-aware, so re-typing the task "
        "invalidates the cache alongside a content change.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class TaskCriteriaList(SoftDeleteMixin, Base):
    """The criteria list of one task version — the machine layer (task 08).

    The successor of ``TaskCriteria``, which stays as an archive once the review
    reads this table: a list here carries the task-08 criterion form (ids,
    weight categories, check methods, concepts, mandatory items) and a
    lifecycle, so that several workers share one composition (``TASK.md``
    section 9, decision 2).

    Lifecycle (``CriteriaListState``). A composition the author asked for (M-71)
    inserts a ``pending`` row — a claim — and commits it; it calls the model
    holding no lock and no connection, then marks the row ``ready`` in a
    transaction of its own. While the model answers, the claimer renews
    ``claimed_at`` every so often — its heartbeat. A second composition that
    finds the claim waits, re-reading the row, and takes the ready list. A claim
    silent for longer than the service's threshold counts as abandoned: it is
    taken over by a conditional update of ``claimed_at``, so two never hold one
    claim, and a claimer that lost its claim cannot write over the new
    claimer's list. A composition that gives up turns its row into history
    (``failed`` and soft-deleted in one update), so the next one may claim again.

    Version keys, as in ``TaskCriteria``: ``source_content_hash`` and
    ``source_task_type`` must both equal the document's current values for the
    list to be current. Earlier versions are soft-deleted history;
    ``uq_task_criteria_lists_authored_document_id_active`` keeps one live row —
    a claim or a ready list — per task.

    Like ``TaskCriteria``, a LEAF of the content_hash graph: derivative of the
    task, never a Merkle parent, excluded from every content_hash formula.
    """

    __tablename__ = "task_criteria_lists"
    __table_args__ = (
        CheckConstraint(
            _one_of("state", CriteriaListState), name="ck_task_criteria_lists_state"
        ),
        # A ready list is whole: the review and the author read these fields
        # without a second guess about a half-written row.
        CheckConstraint(
            "state <> 'ready' OR (criteria IS NOT NULL "
            "AND contradictions IS NOT NULL AND concepts_in_input IS NOT NULL "
            "AND dropped_concept_count IS NOT NULL "
            "AND input_fingerprint IS NOT NULL)",
            name="ck_task_criteria_lists_ready_complete",
        ),
        # A failed composition is history, never the live row: as the live row
        # it would hold its task's one slot and block the next claim.
        CheckConstraint(
            "state <> 'failed' OR deleted_at IS NOT NULL",
            name="ck_task_criteria_lists_failed_is_history",
        ),
        Index(
            "ix_task_criteria_lists_active",
            "deleted_at",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        # One live row per task — a claim or a ready list. This is what makes
        # "a version is not composed twice at once" a rule of the
        # database rather than of the code.
        Index(
            "uq_task_criteria_lists_authored_document_id_active",
            "authored_document_id",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        {
            "comment": (
                "The criteria list of a task version (mentor-rebuild task 08) — "
                "the machine layer, with a lifecycle (pending → ready | failed) "
                "so that several workers share one composition. One live row — "
                "a claim or a ready list — per task; earlier versions are "
                "soft-deleted history."
            ),
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    authored_document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("authored_documents.id", ondelete="CASCADE"),
        index=True,
        comment="FK → AuthoredDocument (the task). Hard-delete cascades with the "
        "document; soft-delete cascades via "
        "AuthoredDocument.__cascades_soft_delete_to__. One live row per task "
        "(uq_task_criteria_lists_authored_document_id_active).",
    )
    source_content_hash: Mapped[str] = mapped_column(
        String(64),
        comment="Content-axis version key = AuthoredDocument.content_hash when "
        "the composition was claimed (the TaskCriteria axis, same meaning).",
    )
    source_task_type: Mapped[str] = mapped_column(
        String(32),
        comment="Type-axis version key = AuthoredDocument.task_type when the "
        "composition was claimed; re-typing the task makes the list stale.",
    )
    state: Mapped[str] = mapped_column(
        String(20),
        default=CriteriaListState.PENDING.value,
        server_default=CriteriaListState.PENDING.value,
        comment="Composition lifecycle (CriteriaListState): pending (claimed, "
        "the model is being called) → ready | failed(reason). Enforced by "
        "ck_task_criteria_lists_state.",
    )
    claimed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        comment="The current claimer's last sign of life: set when the claim is "
        "made, renewed by the claimer's heartbeat while it composes and by a "
        "takeover. A claim silent for longer than the service's threshold is "
        "abandoned. The renewal, the takeover and the final write compare it, "
        "so a claimer that lost its claim cannot write over the new claimer's "
        "list.",
    )
    form_version: Mapped[int] = mapped_column(
        SmallInteger,
        comment="Version of the criterion form the list is composed in — the "
        "response contract of the decomposition prompt (2: task 08).",
    )
    criteria: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSONB(none_as_null=True),
        nullable=True,
        default=None,
        comment="The criteria of this task version as one document: each "
        "criterion with its id, text, evidence, weight category, check method, "
        "soft-descent mark, main concepts and mandatory items. NULL until "
        "READY.",
    )
    contradictions: Mapped[list[str] | None] = mapped_column(
        JSONB(none_as_null=True),
        nullable=True,
        default=None,
        comment="Contradictions between the task and its node description found "
        "by the same call — for the author only, never in criteria or score. "
        "[] — none found; NULL until READY.",
    )
    concepts_in_input: Mapped[bool | None] = mapped_column(
        Boolean,
        nullable=True,
        default=None,
        comment="Whether a node or root summary — the source of concepts — was "
        "available to the composition. A list composed without one is "
        "recomposed exactly once when one appears; after that the flag stays "
        "true even if the concepts later disappear. NULL until READY.",
    )
    dropped_concept_count: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        default=None,
        comment="Concepts the model named that were not in its input — dropped "
        "by code and counted. NULL until READY.",
    )
    input_fingerprint: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        default=None,
        comment="SHA-256 of the input context (task content hash, node "
        "description, concept lists, prompt hash) — diagnostics only, never a "
        "version key. NULL until READY.",
    )
    failure_reason: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        default=None,
        comment="Why the composition gave up (state='failed'). NULL otherwise.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    # Relationships
    authored_document: Mapped["AuthoredDocument"] = relationship()

    def __repr__(self) -> str:
        return (
            f"TaskCriteriaList(id={self.id!r}, "
            f"authored_document_id={self.authored_document_id!r}, "
            f"state={self.state!r}, deleted_at={self.deleted_at!r})"
        )


class TaskCriteriaOverride(SoftDeleteMixin, Base):
    """The author's edit of a task's criteria list (task 08).

    Replaced whole, like ``TaskReferenceOverride``, but with history: a
    replacement or a reset soft-deletes the previous edit, so every earlier
    state stays as a snapshot (``TASK.md`` section 3.6). The edit is bound to
    the task version it was written for (``source_content_hash`` +
    ``source_task_type``) and is NOT carried to a new version — the deliberate
    difference from a test key: a key is the author's truth, while criteria are
    recomposed by the model for every version.

    Absence is meaningful: no live row means the machine list is the one in
    force. Contradictions are not part of this layer — they belong to the
    composition that found them.
    """

    __tablename__ = "task_criteria_overrides"
    __table_args__ = (
        # An empty edit is not an edit: a reset is a soft delete, not "[]".
        CheckConstraint(
            "criteria <> '[]'::jsonb",
            name="ck_task_criteria_overrides_criteria_present",
        ),
        Index(
            "ix_task_criteria_overrides_active",
            "deleted_at",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        # One live edit per task; replaced and reset edits are history.
        Index(
            "uq_task_criteria_overrides_authored_document_id_active",
            "authored_document_id",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        {
            "comment": (
                "The author's edit of a task's criteria list (mentor-rebuild "
                "task 08) — replaced whole, bound to one task version, "
                "soft-deleted on replacement or reset so every earlier state "
                "stays as a snapshot. One live edit per task."
            ),
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    authored_document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("authored_documents.id", ondelete="CASCADE"),
        index=True,
        comment="FK → AuthoredDocument (the task). Hard-delete cascades with the "
        "document; soft-delete cascades via "
        "AuthoredDocument.__cascades_soft_delete_to__. One live edit per task "
        "(uq_task_criteria_overrides_authored_document_id_active).",
    )
    source_content_hash: Mapped[str] = mapped_column(
        String(64),
        comment="AuthoredDocument.content_hash of the task version this edit "
        "was written for. The edit is in force only while it equals the live "
        "one; it is never carried to a new version.",
    )
    source_task_type: Mapped[str] = mapped_column(
        String(32),
        comment="AuthoredDocument.task_type of the task version this edit was "
        "written for; re-typing the task leaves the edit out of force.",
    )
    criteria: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=False,
        comment="The author's criteria, replaced whole — the criterion form of "
        "task_criteria_lists.criteria; ids of edited criteria are kept, new "
        "criteria get new ones.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    # Relationships
    authored_document: Mapped["AuthoredDocument"] = relationship()

    def __repr__(self) -> str:
        return (
            f"TaskCriteriaOverride(id={self.id!r}, "
            f"authored_document_id={self.authored_document_id!r}, "
            f"deleted_at={self.deleted_at!r})"
        )


class TaskReference(Base):
    """One generated version of what a task is checked against (task 06).

    The machine layer of a reference. Append-only per task, exactly like
    ``ProjectBase``: a new version is version ``n+1``, and no row is ever
    rewritten — a submission graded against version 2 keeps meaning what it
    meant after version 3 arrives.

    Four columns are the version key, and all four gate a reuse hit:

    * ``source_content_hash`` — content axis = ``AuthoredDocument.content_hash``
      at generation time (the ``TaskCriteria`` axis, same meaning);
    * ``source_task_type`` — type axis = ``AuthoredDocument.task_type``;
    * ``answers_hash`` — the author's answers this version explains. Ratified
      2026-09-19: generation depends on the triple "version, answers,
      language", so a changed answer is a different version to generate, while
      an author's own explanation changes nothing here;
    * ``language`` — explanations are stored per language; the first echelon
      fills the course language only.

    ``uq_task_reference_axes_active`` is what makes "the same triple costs zero
    calls" a rule of the DATABASE rather than of the code (``TASK.md``
    invariant 4). It excludes ``failed`` rows on purpose: a version that gave
    up must not block the retry that replaces it.

    Plain ``Base``, no ``SoftDeleteMixin`` — like ``ProjectBase`` and for the
    same reason: versions are append-only and go away only with the task
    (FK CASCADE). It is therefore a LEAF of the content_hash graph, never a
    Merkle parent, and enters no content_hash formula.
    """

    __tablename__ = "task_references"
    __table_args__ = (
        CheckConstraint(_one_of("kind", ReferenceKind), name="ck_task_references_kind"),
        CheckConstraint(
            _one_of("state", ReferenceState), name="ck_task_references_state"
        ),
        Index(
            "uq_task_reference_document_version",
            "authored_document_id",
            "version",
            unique=True,
        ),
        # The zero-calls rule, held by the database (TASK.md invariant 4): one
        # live version per (task, kind, content, type, answers, language).
        # ``failed`` is outside it so a retry is possible at all.
        Index(
            "uq_task_reference_axes_active",
            "authored_document_id",
            "kind",
            "source_content_hash",
            "source_task_type",
            "answers_hash",
            "language",
            unique=True,
            postgresql_where=text("state <> 'failed'"),
        ),
        Index("ix_task_references_document_kind", "authored_document_id", "kind"),
        {
            "comment": "Append-only generated reference versions for a task "
            "(mentor-rebuild task 06) — today the explanations of a test's "
            "answer key. One live version per (task, kind, content, type, "
            "answers, language)."
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    authored_document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("authored_documents.id", ondelete="CASCADE"),
        comment="FK → AuthoredDocument (the task). CASCADE — deleting the task "
        "removes its reference versions. The composite "
        "(authored_document_id, version) unique index covers this FK "
        "(leftmost prefix), so no standalone FK index.",
    )
    version: Mapped[int] = mapped_column(
        Integer,
        comment="Monotonic 1-based version per document. A new generation is a "
        "new version; an existing one is never rewritten. Unique per document.",
    )
    kind: Mapped[str] = mapped_column(
        String(32),
        comment="Which kind of reference this version carries (ReferenceKind). "
        "Today: 'test_key'. A new kind is a new member and a widened CHECK.",
    )
    source_content_hash: Mapped[str] = mapped_column(
        String(64),
        comment="Content-axis version key = AuthoredDocument.content_hash at "
        "generation time (mirrors TaskCriteria.source_content_hash); for a test "
        "object (task 07b), the visible digest of its published version.",
    )
    source_task_type: Mapped[str] = mapped_column(
        String(32),
        comment="Type-axis version key = AuthoredDocument.task_type at "
        "generation time. Re-typing the task invalidates this version.",
    )
    answers_hash: Mapped[str] = mapped_column(
        String(64),
        comment="Answer-axis version key: SHA-256 over the author's answers in "
        "canonical form (sorted question numbers, sorted labels within each). "
        "Canonical because JSONB key order is not guaranteed and an unstable "
        "digest would buy a second paid generation for an unchanged key.",
    )
    language: Mapped[str] = mapped_column(
        String(10),
        comment="Language the explanations are written in, ISO 639-3 — the "
        "course language in the first echelon. Part of the version key: the "
        "same key in another language is another generation.",
    )
    explanations: Mapped[dict[str, str] | None] = mapped_column(
        JSONB,
        nullable=True,
        default=None,
        comment="Generated explanations, {question number: text} — one per "
        "question, why the right answer is right. NULL until READY.",
    )
    # none_as_null: a Python None must land as SQL NULL, not as JSON 'null'.
    # NULL is what every version written before this column existed carries, and
    # "doubts unknown" has to read the same whichever way it arose (task 07).
    doubts: Mapped[dict[str, bool] | None] = mapped_column(
        JSONB(none_as_null=True),
        nullable=True,
        default=None,
        comment="Questions on which the model doubts the author's answer, "
        "{question number: true} (task 07, prompt v2). {} — v2 found none; NULL "
        "— a version generated before v2, read as no doubt. A doubt hides the "
        "model's explanation from the student and never changes the score.",
    )
    prompt_ref: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="The prompt that wrote these explanations, as the ladder names it "
        "(task 07). Outside the version key on purpose: a new prompt does not "
        "regenerate existing versions. NULL — generated before task 07 (v1).",
    )
    state: Mapped[str] = mapped_column(
        String(20),
        default=ReferenceState.PENDING.value,
        server_default=ReferenceState.PENDING.value,
        comment="Generation lifecycle (ReferenceState): pending → ready | "
        "failed(reason). Enforced by ck_task_references_state.",
    )
    failure_reason: Mapped[str | None] = mapped_column(
        Text,
        comment="Human-readable reason when state='failed' (the ladder or "
        "funds-port refusal). NULL otherwise.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    # Relationships
    authored_document: Mapped["AuthoredDocument"] = relationship()

    def __repr__(self) -> str:
        return (
            f"TaskReference(id={self.id!r}, "
            f"authored_document_id={self.authored_document_id!r}, "
            f"version={self.version!r}, kind={self.kind!r}, "
            f"state={self.state!r})"
        )


class TaskReferenceOverride(Base):
    """The author's layer of a reference — the part a model never writes (task 06).

    One row per (task, kind), replaced WHOLE rather than patched field by
    field. That is the deliberate difference from ``NodeSummaryFinal``, whose
    author edits are partial (``PATCH .../final``): ratified 2026-09-19, a
    whole replacement leaves no half-changed state behind. The author's edit
    of a criteria list (task 08) is replaced whole too, but in a table of its
    own, ``TaskCriteriaOverride``, which keeps every replaced edit as a
    snapshot; the row here is overwritten in place.

    There are no versions here. The machine layer accumulates them because each
    generation is a new fact; the author's answers are one current truth, and
    the row carries its own ``source_content_hash`` to say which version of the
    task text they were written against.

    ``carried_over`` records that these answers reached a NEW version of the
    task text automatically, because its question numbers were unchanged
    (``TASK.md`` scope 6). It is the one place a reader can tell "the author
    approved this for this text" from "the system kept it because nothing that
    matters changed", and it is cleared the moment the author replaces the
    layer.

    Absence is meaningful: no row at all IS the state "waiting for a key". No
    bitwise copy of a machine layer is created at the start, unlike
    ``NodeSummaryFinal`` — there is nothing to copy, because the answers are
    exactly what the model may not produce.
    """

    __tablename__ = "task_reference_overrides"
    __table_args__ = (
        CheckConstraint(
            _one_of("kind", ReferenceKind), name="ck_task_reference_overrides_kind"
        ),
        # An empty key is not a key. Without this the route's validation would
        # be the only thing between "the author sent nothing" and a stored row
        # that makes a test look answerable.
        CheckConstraint(
            "answers <> '{}'::jsonb", name="ck_task_reference_overrides_answers_present"
        ),
        # Same units as the score: a percentage of questions answered right.
        # 0 would pass every submission and is not a threshold.
        CheckConstraint(
            "pass_threshold IS NULL OR pass_threshold BETWEEN 1 AND 100",
            name="ck_task_reference_overrides_pass_threshold",
        ),
        Index(
            "uq_task_reference_override_document_kind",
            "authored_document_id",
            "kind",
            unique=True,
        ),
        {
            "comment": "The author's layer of a task reference (mentor-rebuild "
            "task 06) — one row per (task, kind), replaced whole. Its absence "
            "is the 'waiting for a key' state."
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    authored_document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("authored_documents.id", ondelete="CASCADE"),
        comment="FK → AuthoredDocument (the task). CASCADE — deleting the task "
        "removes the author's layer with it. The composite "
        "(authored_document_id, kind) unique index covers this FK (leftmost "
        "prefix), so no standalone FK index.",
    )
    kind: Mapped[str] = mapped_column(
        String(32),
        comment="Which kind of reference this layer belongs to (ReferenceKind), "
        "the same vocabulary as task_references.kind.",
    )
    answers: Mapped[dict[str, list[str]]] = mapped_column(
        JSONB,
        nullable=False,
        comment="The author's answers, {question number: [option labels]}. A "
        "set of labels, not one label: how a multi-label question scores is "
        "task 07's business, but the shape must not need a migration then.",
    )
    author_explanations: Mapped[dict[str, str] | None] = mapped_column(
        JSONB,
        nullable=True,
        default=None,
        comment="The author's own explanations for individual questions, "
        "{question number: text}. Outside the generation key on purpose "
        "(ratified 2026-09-19): editing one must not buy a fresh generation "
        "of the whole set.",
    )
    pass_threshold: Mapped[int | None] = mapped_column(
        SmallInteger,
        nullable=True,
        comment="The author's pass mark, 1-100, in the units of the score: the "
        "percentage of questions answered right (task 07). NULL — no pass mark, "
        "so a review states the score and no verdict. Outside the generation "
        "key: changing it buys no generation. Replaced with the layer, so a "
        "replacement that omits it clears it.",
    )
    source_content_hash: Mapped[str] = mapped_column(
        String(64),
        comment="AuthoredDocument.content_hash of the task text these answers "
        "were written against. Compared with the live one to decide whether "
        "the answers carry over to a new version or the task waits for a key.",
    )
    carried_over: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
        comment="True when these answers reached the current task version "
        "automatically (the question numbers were unchanged) rather than being "
        "sent for it. Cleared when the author replaces the layer.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    # Relationships
    authored_document: Mapped["AuthoredDocument"] = relationship()

    def __repr__(self) -> str:
        return (
            f"TaskReferenceOverride(id={self.id!r}, "
            f"authored_document_id={self.authored_document_id!r}, "
            f"kind={self.kind!r}, carried_over={self.carried_over!r})"
        )


class TestDraft(Base):
    """The draft of a test the author writes in the system (task 07b).

    One row per test, replaced whole; students never read it. What is saved here
    has already passed the checks a publication needs, so publishing never fails
    on the shape of a draft. The body carries no option letters: the system
    sets them at publication, from the course language.

    Plain ``Base``, no ``SoftDeleteMixin``: a draft goes only with its test (FK
    CASCADE), and "hiding" a test is the soft delete of its document.
    """

    __test__ = False  # a model, not a pytest class, whatever its name says

    __tablename__ = "test_drafts"
    __table_args__ = (
        Index("uq_test_draft_document", "authored_document_id", unique=True),
        {
            "comment": "The draft of a test written in the system (mentor-rebuild "
            "task 07b): one row per test, replaced whole, never read by students."
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    authored_document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("authored_documents.id", ondelete="CASCADE"),
        comment="FK → AuthoredDocument (the test). CASCADE. One draft per test "
        "(uq_test_draft_document, which also covers this FK).",
    )
    body: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        comment="The checked draft: pass_threshold, and questions — each with its "
        "text, its options (text and correct) and an optional explanation. No "
        "option letters: those are set at publication.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    # Relationships
    authored_document: Mapped["AuthoredDocument"] = relationship()

    def __repr__(self) -> str:
        return (
            f"TestDraft(id={self.id!r}, "
            f"authored_document_id={self.authored_document_id!r})"
        )


class TestVersion(Base):
    """One published version of a test (task 07b): frozen, append-only.

    What a student is shown and graded against. The body is frozen with its
    option letters; a submission names the version it was accepted against, so
    a review written for version 2 keeps meaning what it meant after version 3
    is published.

    Three digests (``homework.test_object``):

    * ``content_digest`` — what the student sees: numbers, texts, letters. It is
      the ``version`` of the structure route and the content axis of the
      explanations' work (``TaskReference.source_content_hash``);
    * ``answers_digest`` — the key; the answers axis of that work;
    * ``publication_digest`` — everything published, the pass mark and the
      author's own explanations included.

    A publication is compared with the LATEST version only: identical to it —
    no new version; anything else — a new version, current from then on, even
    when it repeats an earlier one (task 07b, decision 6, clarified
    2026-09-25). So ``publication_digest`` is not unique: returning to an
    earlier state must stay possible. Two publications racing for one number
    are settled by ``uq_test_version_document_version``.

    Plain ``Base``, like ``TaskReference``: versions go only with their test
    (FK CASCADE) and enter no ``content_hash`` formula (task 07b, decision 10).
    """

    __test__ = False  # a model, not a pytest class, whatever its name says

    __tablename__ = "test_versions"
    __table_args__ = (
        Index(
            "uq_test_version_document_version",
            "authored_document_id",
            "version",
            unique=True,
        ),
        Index(
            "ix_test_versions_document_content",
            "authored_document_id",
            "content_digest",
        ),
        {
            "comment": "Published versions of a test written in the system "
            "(mentor-rebuild task 07b): frozen, append-only; a new one whenever "
            "a publication differs from the latest."
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    authored_document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("authored_documents.id", ondelete="CASCADE"),
        comment="FK → AuthoredDocument (the test). CASCADE. Covered by the "
        "composite indexes (leftmost prefix), so no standalone index.",
    )
    version: Mapped[int] = mapped_column(
        Integer,
        comment="Monotonic 1-based version per test. A publication that differs "
        "is a new version; an existing one is never rewritten.",
    )
    language: Mapped[str] = mapped_column(
        String(10),
        comment="The language the option letters were set by, ISO 639-3 (the "
        "course language at publication).",
    )
    body: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        comment="The published test, frozen: pass_threshold, and questions — each "
        "with its number, text, options (letter, text, correct) and optional "
        "explanation.",
    )
    content_digest: Mapped[str] = mapped_column(
        String(64),
        comment="SHA-256 of what the student sees: numbers, texts, letters. The "
        "structure route's version; the content axis of the explanations.",
    )
    answers_digest: Mapped[str] = mapped_column(
        String(64),
        comment="SHA-256 of the key in canonical form — the answers axis of the "
        "explanations (reference_key.answers_digest).",
    )
    publication_digest: Mapped[str] = mapped_column(
        String(64),
        comment="SHA-256 of everything published — the pass mark and the "
        "author's own explanations included. Compared with the latest "
        "version's at publication; equal — no new version.",
    )
    published_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    # Relationships
    authored_document: Mapped["AuthoredDocument"] = relationship()

    def __repr__(self) -> str:
        return (
            f"TestVersion(id={self.id!r}, "
            f"authored_document_id={self.authored_document_id!r}, "
            f"version={self.version!r})"
        )


# ──────────────────────────────────────────────
# Cascade soft-delete topology (vision §3 KD3 + KD12)
# ──────────────────────────────────────────────
# Each list enumerates direct cascade descendants whose ``deleted_at``
# must be set when the parent is soft-deleted. ``build_cascade_map``
# (storage/cascade.py) walks transitive closure from these declarations.
# Wiring per Phase 1 PHASE.md §1.2 cascade declaration audit. Self-
# reference on CourseNode supports recursive course-tree traversal.
Tenant.__cascades_soft_delete_to__ = [APIKey, CourseNode, Student, HomeworkSubmission]
CourseNode.__cascades_soft_delete_to__ = [
    CourseNode,
    AuthoredDocument,
    NodeSummaryRaw,
    NodeSummaryFinal,
]
AuthoredDocument.__cascades_soft_delete_to__ = [
    DocumentSummary,
    TaskCriteria,
    TaskCriteriaList,
    TaskCriteriaOverride,
]
DocumentSummary.__cascades_soft_delete_to__ = [DocumentSegment]
# Phase 3.1 Q-C ratify (Option A — two-level): PreviousSnapshot cascades
# from its parent NodeSummaryFinal, mirroring the AuthoredDocument →
# DocumentSummary → DocumentSegment two-level pattern. This preserves
# the 1:1 Final↔PreviousSnapshot invariant on the cascade path.
NodeSummaryFinal.__cascades_soft_delete_to__ = [NodeSummaryFinalPreviousSnapshot]
Student.__cascades_soft_delete_to__ = [HomeworkSubmission]


# ──────────────────────────────────────────────
# Per-class scrub callables (vision §3 KD3 — models-fix-3)
# ──────────────────────────────────────────────
# CascadeDeleteService dispatches these per-victim during BFS so
# every entity in the cascade clears its KD3 content fields before
# the ``deleted_at`` write — see :data:`ScrubCallable` for the
# dispatch semantics. Tenant deliberately has no class-level
# declaration: KD-β ``webhook_url`` scrub is route-specific (per-
# call ``scrub_callable=`` on the Tenant-rooted cascade) rather than
# a class invariant. DocumentSummary + DocumentSegment have NO scrub
# callable BY DESIGN, not by deferral: the pipeline does populate these
# tables, and regeneration (Task 3.2.6) makes their soft-delete an
# active path — the prior summary + its segments are soft-deleted to
# PRESERVE them as audit history (the soft-delete-over-hard-delete
# rationale, KD3), so scrubbing their content fields would defeat the
# purpose. Consequence: soft-deleted rows accumulate on every reprocess
# — retention/cleanup of that history is a separate concern (DD, not
# this fix). KD3 content-scrub on a genuine user-initiated document
# delete stays deferred (pre-existing, out of 3.2.6 scope).
CourseNode.__scrub_callable__ = scrub_course_node
AuthoredDocument.__scrub_callable__ = scrub_authored_document
NodeSummaryRaw.__scrub_callable__ = scrub_node_summary_raw
NodeSummaryFinal.__scrub_callable__ = scrub_node_summary_final
NodeSummaryFinalPreviousSnapshot.__scrub_callable__ = (
    scrub_node_summary_final_previous_snapshot
)


# ── BIL-D: shadow price estimates ──


class ActionCostEstimate(Base):
    """The expected cost of one action, written beside it before it runs (BIL-D).

    The row sets nothing of the price or the reserve; the end of the action reads
    its ``p_units`` as a cap of the charge of a payer without credit, unless the
    caller names the price (``billing.charging._charge_cap``, Б-5). The
    calibration report
    (``scripts/cost_estimate_report.py``) compares it with the action's actual
    cost in ``external_service_calls``.

    One row per action — ``(action_kind, action_key)`` is unique, so a second
    estimate of the same action writes nothing. The row is a record that must
    outlive what it is about, and must never stand in the way of deleting it:
    the ids it names are plain indexed columns WITHOUT foreign keys. Not
    ``ON DELETE SET NULL`` either: one cascading delete (an account) reaches
    the row by several such paths, and Postgres then fails the delete on the
    foreign key of a row a sibling action already updated — the estimate
    would block the account's deletion.
    """

    __tablename__ = "action_cost_estimates"
    __table_args__ = (
        CheckConstraint(
            "action_kind IN ('review', 'processing', 'task_preparation')",
            name="ck_action_cost_estimates_action_kind",
        ),
        CheckConstraint(
            "(p_units IS NULL) = (units_per_usd IS NULL) "
            "AND (reserve_units IS NULL) = (units_per_usd IS NULL)",
            name="ck_action_cost_estimates_units_need_rate",
        ),
        UniqueConstraint(
            "action_kind", "action_key", name="uq_action_cost_estimates_action"
        ),
        {
            "comment": "Shadow price estimate of one action (BIL-D): expected cost "
            "E before the action runs, for calibration against the call register. "
            "One row per action; never deleted with what it is about."
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    action_kind: Mapped[str] = mapped_column(
        String(32),
        comment="review (one submission with all its jobs) | processing (one "
        "job) | task_preparation (one task version and kind of preparation).",
    )
    action_key: Mapped[str] = mapped_column(
        String(200),
        comment="The action's identity as text: the submission id, the job id, "
        "or '<authored_document_id>:<version>:<kind>'. Kept when the rows it "
        "names are deleted.",
    )
    # No foreign keys on purpose (class docstring): kept after any delete,
    # never in its way.
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid,
        index=True,
        comment="Tenant the action belongs to. No FK: survives the tenant.",
    )
    submission_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid,
        index=True,
        comment="HomeworkSubmission of a review. No FK: survives the submission.",
    )
    job_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid,
        index=True,
        comment="Job the estimate was made in. No FK: survives the job.",
    )
    authored_document_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid,
        index=True,
        comment="AuthoredDocument processed or prepared. No FK: survives the document.",
    )
    e_usd: Mapped[Decimal] = mapped_column(
        Numeric(18, 12),
        comment="Expected cost E in USD: the first rung of every step, at the "
        "catalog prices and the tariff window of the estimate's moment.",
    )
    p_units: Mapped[int | None] = mapped_column(
        Integer,
        comment="Price shown: ceil(E * (1 + margin) * units_per_usd). NULL while "
        "units_per_usd is not set.",
    )
    reserve_units: Mapped[int | None] = mapped_column(
        Integer,
        comment="Reserve: ceil(2 * E * units_per_usd). NULL while units_per_usd "
        "is not set.",
    )
    margin: Mapped[Decimal] = mapped_column(
        Numeric(8, 4), comment="The margin the price was computed with."
    )
    units_per_usd: Mapped[Decimal | None] = mapped_column(
        Numeric(18, 6),
        comment="Units per 1 USD of cost (K) at the time; NULL = not set yet.",
    )
    catalog_version: Mapped[str | None] = mapped_column(
        String(32),
        comment="Version of config/external_services.yaml the prices came from.",
    )
    breakdown: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        comment="The steps: step, model, tokens in/out (or billed seconds), "
        "prices, peak or not, cost.",
    )
    inputs: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        comment="What the estimate was computed from: sizes, durations, counts, "
        "the path, the moment.",
    )
    uncalibrated: Mapped[bool] = mapped_column(
        Boolean,
        comment="True when a parameter used is still marked uncalibrated in "
        "config/cost_estimate.yaml, or units_per_usd is not set.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        comment="When the estimate was written.",
    )


# ── BIL-A: payer accounts, payment rules, author settings, consent, audit ──
#
# None of these tables has a foreign key to a table outside billing (tenants,
# students, course_nodes): a billing record outlives the account it belongs to
# and must never stand in the way of deleting it (the lesson of
# ``action_cost_estimates``, BIL-D). The owner ids are plain indexed columns.
# Foreign keys INSIDE billing point at ``billing_accounts`` with no ON DELETE
# action: nothing outside billing deletes an account, so no delete can reach a
# billing row by any path.


class BillingAccount(Base):
    """Who pays: one prepaid account of a student or of an author (BIL-A).

    A student's account is scoped to the tenant the student belongs to; an
    author's account is the tenant's. At most one ACTIVE account per owner
    (two partial unique indexes); it is created lazily, the first time it is
    needed (``billing.accounts.get_or_create_*``).

    When its owner is deleted the account is not: it is closed and anonymized
    (``tenant_id`` / ``student_id`` erased, ``anonymized_at`` set) and keeps
    its opaque id, which the account's consents, rules and audit entries go on
    pointing at. Nothing in the system closes an active account on its own.
    """

    __tablename__ = "billing_accounts"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('student', 'author')", name="ck_billing_accounts_kind"
        ),
        CheckConstraint(
            "status IN ('active', 'closed')", name="ck_billing_accounts_status"
        ),
        CheckConstraint(
            "kind = 'student' OR student_id IS NULL",
            name="ck_billing_accounts_author_has_no_student",
        ),
        CheckConstraint(
            "anonymized_at IS NOT NULL OR (tenant_id IS NOT NULL "
            "AND (kind = 'author' OR student_id IS NOT NULL))",
            name="ck_billing_accounts_owner_until_anonymized",
        ),
        CheckConstraint(
            "anonymized_at IS NULL OR (status = 'closed' "
            "AND tenant_id IS NULL AND student_id IS NULL)",
            name="ck_billing_accounts_anonymized_is_closed",
        ),
        CheckConstraint(
            "(status = 'closed') = (closed_at IS NOT NULL)",
            name="ck_billing_accounts_closed_at",
        ),
        Index(
            "uq_billing_accounts_active_author",
            "tenant_id",
            unique=True,
            postgresql_where=text("kind = 'author' AND status = 'active'"),
        ),
        Index(
            "uq_billing_accounts_active_student",
            "tenant_id",
            "student_id",
            unique=True,
            postgresql_where=text("kind = 'student' AND status = 'active'"),
        ),
        {
            "comment": "Prepaid account of a student (reviews) or an author "
            "(processing, task preparation) (BIL-A). Never deleted with its "
            "owner: closed and anonymized instead."
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    kind: Mapped[str] = mapped_column(
        String(16),
        comment="student (pays for the reviews of its own work) | author (pays "
        "for processing materials and preparing tasks).",
    )
    # No foreign keys on purpose (block comment above): kept after any delete,
    # never in its way.
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid,
        index=True,
        comment="Tenant the account belongs to (the author is the tenant). No FK. "
        "NULL once anonymized.",
    )
    student_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid,
        index=True,
        comment="Student of a student account; NULL on an author account. No FK. "
        "NULL once anonymized.",
    )
    status: Mapped[str] = mapped_column(
        String(16),
        default="active",
        server_default="active",
        comment="active | closed. Closed only when the owner is deleted.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        comment="When the account was created (lazily, on first need).",
    )
    closed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        comment="When the account was closed; NULL while active.",
    )
    anonymized_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        comment="When the owner references were erased after the owner's "
        "deletion; the start of the retention period.",
    )
    test_purchase_allowed: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=text("false"),
        comment="True: the account may buy while the payment provider serving "
        "the purchase is in its test mode (the provider's review of the shop, "
        "our own tests). Set and cleared by the administrator only "
        "(scripts/billing_admin.py test-purchase), audited.",
    )


class BillingPaymentRule(Base):
    """Someone else pays for an action (BIL-A): "reviews on course X: the author".

    A rule is scoped to a course (a root ``CourseNode``) or to a student, and
    to one kind of action. Its payer is the author account of the same tenant
    (a student never pays for another student). Set and ended only by the
    platform administrator, through ``billing.admin``. At most one active rule
    per (target, action kind).
    """

    __tablename__ = "billing_payment_rules"
    __table_args__ = (
        CheckConstraint(
            "scope IN ('course', 'student')", name="ck_billing_payment_rules_scope"
        ),
        CheckConstraint(
            "action_kind IN ('review', 'processing', 'task_preparation')",
            name="ck_billing_payment_rules_action_kind",
        ),
        CheckConstraint(
            "(scope = 'course') = (course_node_id IS NOT NULL) "
            "AND (scope = 'student') = (student_id IS NOT NULL)",
            name="ck_billing_payment_rules_target",
        ),
        CheckConstraint(
            "active = (ended_at IS NULL)", name="ck_billing_payment_rules_active"
        ),
        Index(
            "uq_billing_payment_rules_active_course",
            "course_node_id",
            "action_kind",
            unique=True,
            postgresql_where=text("active AND scope = 'course'"),
        ),
        Index(
            "uq_billing_payment_rules_active_student",
            "student_id",
            "action_kind",
            unique=True,
            postgresql_where=text("active AND scope = 'student'"),
        ),
        {
            "comment": "Who pays for a kind of action on a course or for a "
            "student, instead of the default (BIL-A). Set by the administrator."
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    scope: Mapped[str] = mapped_column(
        String(16), comment="course | student: what the rule is about."
    )
    action_kind: Mapped[str] = mapped_column(
        String(32), comment="review | processing | task_preparation."
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, index=True, comment="Tenant of the course or the student. No FK."
    )
    course_node_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid,
        index=True,
        comment="Root CourseNode (the course) of a course rule. No FK.",
    )
    student_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, index=True, comment="Student of a student rule. No FK."
    )
    payer_account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("billing_accounts.id"),
        index=True,
        comment="The account that pays: the author account of the same tenant.",
    )
    active: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        server_default=text("true"),
        comment="True until the rule is ended.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        comment="When the rule was set.",
    )
    created_by: Mapped[str] = mapped_column(
        String(200), comment="Who set the rule (the administrator's --actor)."
    )
    ended_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), comment="When the rule was ended; NULL while active."
    )


class BillingAuthorSettings(Base):
    """What the administrator granted an author account (BIL-A).

    One row per author account, created on its first change; an account
    without a row has the defaults (no benefit, no credit). A separate table
    rather than columns of ``billing_accounts``: the settings belong to author
    accounts only, so on the accounts table they would be empty on every
    student account. The arithmetic of the limit is not here (BIL-B / BIL-E).
    ``partner_share_bps`` — the school's share in the partner's report (Б-3):
    a figure of a report, read by nothing that charges or pays.
    """

    __tablename__ = "billing_author_settings"
    __table_args__ = (
        CheckConstraint(
            "benefit IN ('none', 'monthly_limit', 'unlimited')",
            name="ck_billing_author_settings_benefit",
        ),
        CheckConstraint(
            "(benefit = 'monthly_limit') = (monthly_limit_units IS NOT NULL)",
            name="ck_billing_author_settings_limit_needs_benefit",
        ),
        CheckConstraint(
            "monthly_limit_units IS NULL OR monthly_limit_units > 0",
            name="ck_billing_author_settings_limit_positive",
        ),
        CheckConstraint(
            "(benefit = 'none') = (benefit_started_at IS NULL)",
            name="ck_billing_author_settings_benefit_started",
        ),
        CheckConstraint(
            "partner_share_bps IS NULL OR partner_share_bps BETWEEN 0 AND 10000",
            name="ck_billing_author_settings_partner_share",
        ),
        {
            "comment": "Benefit and credit of an author account, set by the "
            "administrator (BIL-A). No row = no benefit, no credit."
        },
    )

    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("billing_accounts.id"),
        primary_key=True,
        comment="The author account these settings are of.",
    )
    benefit: Mapped[str] = mapped_column(
        String(16),
        default="none",
        server_default="none",
        comment="none | monthly_limit (free up to monthly_limit_units a month) "
        "| unlimited.",
    )
    monthly_limit_units: Mapped[int | None] = mapped_column(
        Integer, comment="Units a month free of charge; only with monthly_limit."
    )
    benefit_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        comment="When the current kind of benefit was granted; NULL with none.",
    )
    credit_allowed: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=text("false"),
        comment="May the account go below zero.",
    )
    partner_share_bps: Mapped[int | None] = mapped_column(
        Integer,
        comment="The school's share of the net money its students spent on "
        "reviews, in basis points (0-10000 = 0-100 %), for the partner's report "
        "(Б-3); NULL = no rate set. Paid out nowhere by the platform.",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        comment="When the settings last changed.",
    )


class BillingConsent(Base):
    """An account holder agreed to the billing terms of one revision (BIL-A).

    Insert-only: a trigger refuses any UPDATE. One row per (account, terms
    version); agreeing again to the same revision writes nothing.
    """

    __tablename__ = "billing_consents"
    __table_args__ = (
        CheckConstraint(
            "text_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_billing_consents_text_sha256",
        ),
        CheckConstraint(
            "channel IN ('portal', 'api')", name="ck_billing_consents_channel"
        ),
        UniqueConstraint(
            "account_id", "terms_version", name="uq_billing_consents_version"
        ),
        {
            "comment": "Consent to the billing terms, one row per account and "
            "terms revision (BIL-A). Insert-only."
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("billing_accounts.id"),
        index=True,
        comment="The account whose holder agreed.",
    )
    terms_version: Mapped[str] = mapped_column(
        String(32),
        comment="Revision of the terms agreed to (settings.billing_terms_version).",
    )
    consented_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        comment="When the holder agreed.",
    )
    text_sha256: Mapped[str] = mapped_column(
        String(64),
        comment="SHA-256 (hex) of the terms text the holder was shown, as the "
        "client reports it.",
    )
    channel: Mapped[str] = mapped_column(
        String(16),
        comment="Where the holder agreed: portal (a student) | api (an author, "
        "with the tenant's key).",
    )


class BillingAuditEntry(Base):
    """One change made by the platform administrator to billing data (BIL-A).

    Written by ``billing.admin`` / ``billing.accounts`` in the same transaction
    as the change, whatever the entry point (today the script
    ``scripts/billing_admin.py``). Insert-only: a trigger refuses any UPDATE.
    ``entity_id`` names rows of several tables, so it has no foreign key.
    """

    __tablename__ = "billing_audit_log"
    __table_args__ = (
        {
            "comment": "Audit log of administrative changes to billing data "
            "(BIL-A): who, when, what, before and after. Insert-only."
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    actor: Mapped[str] = mapped_column(
        String(200),
        comment="Who made the change: the administrator's --actor, or system for "
        "an account created by a user's or the system's action (account.create).",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        comment="When the change was made.",
    )
    action: Mapped[str] = mapped_column(
        String(64),
        comment="What was done, e.g. author_settings.update, payment_rule.create, "
        "payment_rule.end, account.anonymize, account.test_purchase, "
        "batch.admin_credit, batch.invoice_credit, dispute.lost, dispute.won, "
        "refund.order_hold, refund.order_release, batch.test_void, "
        "account.create, batch.provider_sync.",
    )
    entity: Mapped[str] = mapped_column(
        String(32),
        comment="Kind of row changed: account | author_settings | payment_rule "
        "| batch | refund.",
    )
    entity_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, index=True, comment="Id of the row changed. No FK (several tables)."
    )
    before: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB, comment="The row before the change; NULL when it was created."
    )
    after: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB, comment="The row after the change."
    )


# ── BIL-B: the journal of units — batches, movements, reservations, ──
# ── differences, refunds ──
#
# The same rule as BIL-A: no foreign key to a table outside billing, and the
# foreign keys inside billing have no ON DELETE action. The journal outlives
# the account's owner by five years from the anonymization (its destruction is
# the scheduler's, BIL-B part 2); no delete elsewhere ever reaches it.
#
# The balance is not stored: a batch's remaining units are its ``units`` minus
# the movements that take units out of it (``billing.ledger`` reads them), and
# the reserved and held parts are the active reservations and refund holds.
# ``billing_batches`` and ``billing_movements`` are insert-only (the BIL-A
# trigger refuses UPDATE); reservations, differences and refunds carry a state.

_ACTION_KINDS = "('review', 'processing', 'task_preparation')"
_MOVEMENT_KINDS = (
    "('credit', 'reserve', 'reserve_release', 'debit', 'difference_arisen', "
    "'difference_repaid', 'batch_expired', 'difference_annulled', "
    "'benefit_covered', 'platform_covered', 'refund_hold', 'refund_completed', "
    "'refund_rejected', 'test_voided')"
)
_MOVEMENTS_WITH_BATCH = (
    "('credit', 'reserve', 'reserve_release', 'debit', 'difference_repaid', "
    "'batch_expired', 'refund_hold', 'refund_completed', 'refund_rejected', "
    "'test_voided')"
)
_MOVEMENTS_WITH_DIFFERENCE = (
    "('difference_arisen', 'difference_repaid', 'difference_annulled')"
)
_MOVEMENTS_WITH_REFUND = "('refund_hold', 'refund_completed', 'refund_rejected')"
_MOVEMENTS_OF_AN_ACTION = (
    "('reserve', 'reserve_release', 'debit', 'difference_arisen', "
    "'benefit_covered', 'platform_covered')"
)
_MOVEMENTS_WITH_PAYER = (
    "('debit', 'difference_arisen', 'benefit_covered', 'platform_covered')"
)
# The name of a payment provider's adapter (``billing.payments``), or
# ``invoice`` for a contract invoice: one spelling per provider, so the same
# provider never stands under two names in the keys of idempotency.
_PROVIDER_NAME = "'^[a-z][a-z0-9_]{0,31}$'"


class BillingBatch(Base):
    """A package of units that arrived on an account (BIL-B).

    A purchase — through a payment provider's adapter (``billing.payments``)
    or by a contract invoice (B2B) — or a credit by the administrator. Valid
    six calendar months from its creation (``expires_at``); units are taken
    from the batch that expires first. Insert-only: what is left of it is the
    journal's business (``billing.ledger``), never a column. What the provider
    says of a purchase's money is a table of its own
    (:class:`BillingBatchProviderFigures`).
    """

    __tablename__ = "billing_batches"
    __table_args__ = (
        CheckConstraint(
            "source IN ('purchase', 'admin_credit')",
            name="ck_billing_batches_source",
        ),
        CheckConstraint("units > 0", name="ck_billing_batches_units_positive"),
        CheckConstraint(
            "expires_at > created_at", name="ck_billing_batches_expires_after"
        ),
        CheckConstraint(
            "source <> 'purchase' OR (provider IS NOT NULL "
            "AND amount_paid_minor IS NOT NULL AND currency IS NOT NULL "
            "AND reason IS NULL AND actor IS NULL)",
            name="ck_billing_batches_purchase",
        ),
        CheckConstraint(
            "source <> 'admin_credit' OR (reason IS NOT NULL AND actor IS NOT NULL "
            "AND amount_paid_minor IS NULL AND currency IS NULL "
            "AND provider IS NULL AND provider_transaction_id IS NULL)",
            name="ck_billing_batches_admin_credit",
        ),
        CheckConstraint(
            "amount_paid_minor IS NULL OR amount_paid_minor >= 0",
            name="ck_billing_batches_amount_not_negative",
        ),
        CheckConstraint(
            "currency IS NULL OR currency ~ '^[A-Z]{3}$'",
            name="ck_billing_batches_currency",
        ),
        CheckConstraint(
            f"provider IS NULL OR provider ~ {_PROVIDER_NAME}",
            name="ck_billing_batches_provider",
        ),
        CheckConstraint(
            "(provider_transaction_id IS NULL) = (provider_line_id IS NULL)",
            name="ck_billing_batches_provider_ids",
        ),
        Index(
            "uq_billing_batches_provider_line",
            "provider",
            "provider_line_id",
            unique=True,
            postgresql_where=text("provider_line_id IS NOT NULL"),
        ),
        {
            "comment": "A package of units on an account (BIL-B): a purchase or "
            "an administrator's credit, valid six months. Insert-only."
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("billing_accounts.id"),
        index=True,
        comment="The account the units arrived on.",
    )
    source: Mapped[str] = mapped_column(
        String(16),
        comment="purchase (paid through a payment provider or by a contract "
        "invoice) | admin_credit (granted by the administrator, never refunded).",
    )
    units: Mapped[int] = mapped_column(
        Integer, comment="Units the batch brought; never changes."
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        comment="When the units arrived; the start of the validity.",
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        index=True,
        comment="created_at + 6 calendar months (clamped to the month's last "
        "day). Units still free then burn.",
    )
    amount_paid_minor: Mapped[int | None] = mapped_column(
        BigInteger,
        comment="Purchase: the amount paid, tax included, in minor units of "
        "currency (cents). NULL on an admin credit.",
    )
    currency: Mapped[str | None] = mapped_column(
        String(3), comment="Purchase: ISO 4217 code of the amount paid."
    )
    provider: Mapped[str | None] = mapped_column(
        String(32),
        comment="Purchase: who took the payment, a payment provider's adapter "
        "name (e.g. paddle) or invoice (a contract invoice). NULL on an admin "
        "credit.",
    )
    provider_transaction_id: Mapped[str | None] = mapped_column(
        String(64),
        comment="Purchase: the provider's transaction id (an invoice: its number).",
    )
    provider_line_id: Mapped[str | None] = mapped_column(
        String(64),
        comment="Purchase: the provider's id of the package's line within the "
        "transaction (an invoice: its number); unique per provider.",
    )
    reason: Mapped[str | None] = mapped_column(
        Text, comment="Admin credit: why the units were granted."
    )
    actor: Mapped[str | None] = mapped_column(
        String(200), comment="Admin credit: who granted them (--actor)."
    )


class BillingTestBatch(Base):
    """A batch marked as a test purchase (BIL-TESTMARK).

    A purchase credited while the provider that signed its event was in its
    test mode — a test card paid, yet real units arrived — is marked in the
    same transaction as the credit (``origin = credit``); the migration that
    brought the marks marked every Creem purchase before them (``backfill``).
    A separate table, not a column: a batch is insert-only, and its mark is
    written after it. Insert-only too (the BIL-A trigger refuses UPDATE);
    DELETE only by the five-year destruction, with the batch. The
    administrator takes the free units of marked batches out with one command
    (``scripts/billing_admin.py void-test-batches``, movements
    ``test_voided``).
    """

    __tablename__ = "billing_test_batches"
    __table_args__ = (
        CheckConstraint(
            "marked_by IN ('credit', 'backfill')",
            name="ck_billing_test_batches_marked_by",
        ),
        {
            "comment": "Batches marked as test purchases (BIL-TESTMARK): paid in "
            "a payment provider's test mode. Insert-only."
        },
    )

    batch_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("billing_batches.id"),
        primary_key=True,
        comment="The batch marked; one mark per batch.",
    )
    marked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        comment="When the mark was written: the credit's time, or the migration's.",
    )
    marked_by: Mapped[str] = mapped_column(
        String(16),
        comment="credit (marked with the credit: the provider was in its test "
        "mode) | backfill (a Creem purchase marked by the migration that "
        "brought the marks).",
    )


class BillingBatchProviderFigures(Base):
    """What the payment provider says of a purchase's money (Б-3).

    The tax inside ``amount_paid_minor``, the provider's fee and the part it
    refunded, all in the batch's currency; None — not known. A table of its
    own, not columns of the batch: the batch stays insert-only, its trigger as
    it is (``billing_batches_insert_only``), while these figures arrive after
    the batch and change. One row per batch, upserted by ``batch_id``
    (``billing.provider_figures``): by the purchase's webhook and by
    ``billing_admin creem-sync``. Only a purchase has a row (the code's rule:
    a check could not see the batch). DELETE only by the five-year
    destruction, with the batch.
    """

    __tablename__ = "billing_batch_provider_figures"
    __table_args__ = (
        CheckConstraint(
            "(tax_minor IS NULL OR tax_minor >= 0) "
            "AND (fee_minor IS NULL OR fee_minor >= 0) "
            "AND (refunded_minor IS NULL OR refunded_minor >= 0)",
            name="ck_billing_batch_provider_figures_not_negative",
        ),
        {
            "comment": "What the payment provider says of a purchase's money "
            "(Б-3): tax, fee, refunded part, in the batch's currency. Upserted by "
            "batch_id; billing_batches stays insert-only."
        },
    )

    batch_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("billing_batches.id"),
        primary_key=True,
        comment="The purchase's batch; one row per batch.",
    )
    tax_minor: Mapped[int | None] = mapped_column(
        BigInteger,
        comment="The tax the provider collected (inside the batch's "
        "amount_paid_minor), in minor units of the batch's currency; NULL = not "
        "known yet.",
    )
    fee_minor: Mapped[int | None] = mapped_column(
        BigInteger,
        comment="The provider's fee as its API or event gives it, in minor units "
        "of the batch's currency; NULL = not given (Creem's API gives none: the "
        "partner's report counts it by the tariff).",
    )
    refunded_minor: Mapped[int | None] = mapped_column(
        BigInteger,
        comment="What the provider says it refunded of the payment, in minor "
        "units of the batch's currency, as of synced_at; NULL = not known. The "
        "journal's refunds are billing_refunds.",
    )
    synced_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        comment="When the figures were last written (the purchase's webhook, or "
        "billing_admin creem-sync).",
    )


class BillingRefund(Base):
    """Units of one purchase batch held or gone back: a refund or a dispute.

    A refund through the batch's provider (BIL-B): while the provider reviews
    it the units are held (not spendable); approved, they leave the batch;
    rejected, they return to it. A refund made at the provider (in its
    dashboard) is written approved at once (BIL-PAY). A dispute (chargeback,
    BIL-PAY): the batch's free units are held while it lasts; lost
    (``approved``), they leave the batch; won (``rejected``), they return.
    One row per adjustment (or dispute) of a provider, so a repeated notice
    changes nothing.
    """

    __tablename__ = "billing_refunds"
    __table_args__ = (
        CheckConstraint(
            "state IN ('held', 'approved', 'rejected')",
            name="ck_billing_refunds_state",
        ),
        CheckConstraint(
            "kind IN ('refund', 'dispute')", name="ck_billing_refunds_kind"
        ),
        CheckConstraint("units > 0", name="ck_billing_refunds_units_positive"),
        CheckConstraint(
            "amount_minor >= 0", name="ck_billing_refunds_amount_not_negative"
        ),
        CheckConstraint(
            "(state = 'held') = (decided_at IS NULL)",
            name="ck_billing_refunds_decided_at",
        ),
        CheckConstraint(
            f"provider ~ {_PROVIDER_NAME}", name="ck_billing_refunds_provider"
        ),
        UniqueConstraint(
            "provider",
            "provider_adjustment_id",
            name="uq_billing_refunds_provider_adjustment",
        ),
        CheckConstraint(
            "provider_adjustment_id IS NOT NULL OR provider_order_id IS NOT NULL",
            name="ck_billing_refunds_key",
        ),
        Index(
            "uq_billing_refunds_order_hold",
            "provider",
            "provider_order_id",
            unique=True,
            postgresql_where=text("state = 'held' AND provider_order_id IS NOT NULL"),
        ),
        {
            "comment": "Refund or dispute of unused units of a purchase batch "
            "(BIL-B, BIL-PAY): held while the provider reviews it (or the dispute "
            "lasts), then approved (units gone) or rejected (units back)."
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("billing_accounts.id"),
        index=True,
        comment="The account of the batch.",
    )
    batch_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("billing_batches.id"),
        index=True,
        comment="The purchase batch the units are refunded from.",
    )
    kind: Mapped[str] = mapped_column(
        String(16),
        default="refund",
        server_default="refund",
        comment="refund (asked of the provider, or made at the provider) | "
        "dispute (a chargeback: units held until it ends).",
    )
    units: Mapped[int] = mapped_column(
        Integer, comment="Units refunded: free units of the batch when held."
    )
    amount_minor: Mapped[int] = mapped_column(
        BigInteger,
        comment="Money back, in minor units of the batch's currency: "
        "floor(amount_paid_minor * units / batch units) for a refund asked of "
        "the provider and for a dispute (the worth of the units held); the "
        "provider's own figure for a refund made at the provider.",
    )
    currency: Mapped[str] = mapped_column(
        String(3), comment="The batch's currency (ISO 4217)."
    )
    provider: Mapped[str] = mapped_column(
        String(32),
        comment="The payment provider the refund goes through: the batch's.",
    )
    provider_adjustment_id: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        comment="The provider's adjustment (refund) id, or its dispute id; "
        "unique per provider. NULL for a hold by order (BIL-E) until the "
        "provider's refund.created names the refund.",
    )
    provider_order_id: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        comment="A hold by order (BIL-E): the provider's order (Creem: order.id, "
        "the batch's provider_transaction_id) whose units the administrator "
        "holds before refunding it in the provider's dashboard; one held per "
        "order. NULL for any other refund or dispute.",
    )
    state: Mapped[str] = mapped_column(
        String(16),
        default="held",
        server_default="held",
        comment="held (units blocked while the provider reviews, or while the "
        "dispute lasts) | approved (units gone; a dispute lost) | rejected "
        "(units back in the batch; a dispute won).",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        comment="When the units were held.",
    )
    decided_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        comment="When the provider's decision was recorded; NULL while held.",
    )


class BillingReservation(Base):
    """The units held for one action from its start to its end (BIL-B).

    One row per action — ``(action_kind, action_key)`` is unique, the same key
    as ``action_cost_estimates`` — so a repeated reserve returns the row there
    is, and a settle or release happens once. ``allocation`` says which batches
    the units are held in. An action charged without a reserve gets a row of
    0 units, settled at once: the key stays unique either way.
    """

    __tablename__ = "billing_reservations"
    __table_args__ = (
        CheckConstraint(
            f"action_kind IN {_ACTION_KINDS}",
            name="ck_billing_reservations_action_kind",
        ),
        CheckConstraint(
            "state IN ('active', 'settled', 'released')",
            name="ck_billing_reservations_state",
        ),
        CheckConstraint("units >= 0", name="ck_billing_reservations_units"),
        CheckConstraint(
            "(state = 'active') = (finished_at IS NULL)",
            name="ck_billing_reservations_finished_at",
        ),
        CheckConstraint(
            "(state = 'settled') = (fact_units IS NOT NULL)",
            name="ck_billing_reservations_fact_when_settled",
        ),
        CheckConstraint(
            "fact_units IS NULL OR fact_units >= 0",
            name="ck_billing_reservations_fact_not_negative",
        ),
        UniqueConstraint(
            "action_kind", "action_key", name="uq_billing_reservations_action"
        ),
        {
            "comment": "Units held for one action until it ends (BIL-B); one row "
            "per action, the action's key unique."
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    action_kind: Mapped[str] = mapped_column(
        String(32), comment="review | processing | task_preparation."
    )
    action_key: Mapped[str] = mapped_column(
        String(200),
        comment="The action's identity as action_cost_estimates keeps it: the "
        "submission id, the job id, or '<authored_document_id>:<version>:<kind>'.",
    )
    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("billing_accounts.id"),
        index=True,
        comment="The account that pays (the payer).",
    )
    units: Mapped[int] = mapped_column(
        Integer,
        comment="Units held: the least of what was asked and what was available.",
    )
    allocation: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        comment="The units per batch, earliest expiry first: "
        '[{"batch_id": "<uuid>", "units": n}, ...].',
    )
    state: Mapped[str] = mapped_column(
        String(16),
        default="active",
        server_default="active",
        comment="active (held) | settled (the action ended; charged) | released "
        "(the action failed; nothing charged).",
    )
    fact_units: Mapped[int | None] = mapped_column(
        Integer,
        comment="The action's actual cost in units, as settled; NULL until then.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        comment="When the units were held (the action started).",
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        comment="When the reservation was settled or released; NULL while active.",
    )


class BillingDifference(Base):
    """What an action cost beyond the payer's available units (BIL-B).

    Repaid first from any units that become free on the account — a purchase,
    an admin credit, a reserve released — oldest first, so a difference and
    free units never coexist. Annulled six months after it arose
    (``annul_after``); never for an author account allowed credit.
    """

    __tablename__ = "billing_differences"
    __table_args__ = (
        CheckConstraint(
            f"action_kind IN {_ACTION_KINDS}",
            name="ck_billing_differences_action_kind",
        ),
        CheckConstraint(
            "state IN ('open', 'repaid', 'annulled')",
            name="ck_billing_differences_state",
        ),
        CheckConstraint("units > 0", name="ck_billing_differences_units_positive"),
        CheckConstraint(
            "outstanding_units >= 0 AND outstanding_units <= units",
            name="ck_billing_differences_outstanding",
        ),
        CheckConstraint(
            "(state = 'open') = (outstanding_units > 0)",
            name="ck_billing_differences_open_is_outstanding",
        ),
        CheckConstraint(
            "(state = 'open') = (closed_at IS NULL)",
            name="ck_billing_differences_closed_at",
        ),
        {
            "comment": "Units an action cost beyond what the payer had (BIL-B): "
            "repaid first from units that become free, annulled after 6 months."
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("billing_accounts.id"),
        index=True,
        comment="The payer the difference is recorded against.",
    )
    action_kind: Mapped[str] = mapped_column(
        String(32), comment="review | processing | task_preparation."
    )
    action_key: Mapped[str] = mapped_column(
        String(200), comment="The action whose cost went beyond the available units."
    )
    units: Mapped[int] = mapped_column(
        Integer, comment="The shortfall when the difference arose."
    )
    outstanding_units: Mapped[int] = mapped_column(
        Integer, comment="Units still to repay; 0 once repaid or annulled."
    )
    state: Mapped[str] = mapped_column(
        String(16),
        default="open",
        server_default="open",
        comment="open | repaid | annulled.",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        comment="When the difference arose.",
    )
    annul_after: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        comment="created_at + 6 calendar months; NULL (never) for an author "
        "account allowed credit when the difference arose.",
    )
    closed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        comment="When it was repaid in full or annulled; NULL while open.",
    )


class BillingMovement(Base):
    """One movement of units on an account — the journal (BIL-B).

    Insert-only (a trigger refuses UPDATE). ``units`` is always positive; the
    kind says what it does. Kinds that take units OUT of a batch: debit,
    difference_repaid, batch_expired, refund_completed. A credit brings the
    batch's units; reserve, reserve_release, refund_hold and refund_rejected
    only move units between free and held; difference_arisen,
    difference_annulled, benefit_covered and platform_covered touch no batch.
    """

    __tablename__ = "billing_movements"
    __table_args__ = (
        CheckConstraint(f"kind IN {_MOVEMENT_KINDS}", name="ck_billing_movements_kind"),
        CheckConstraint("units > 0", name="ck_billing_movements_units_positive"),
        CheckConstraint(
            f"(kind IN {_MOVEMENTS_WITH_BATCH}) = (batch_id IS NOT NULL)",
            name="ck_billing_movements_batch",
        ),
        CheckConstraint(
            f"(kind IN {_MOVEMENTS_WITH_DIFFERENCE}) = (difference_id IS NOT NULL)",
            name="ck_billing_movements_difference",
        ),
        CheckConstraint(
            f"(kind IN {_MOVEMENTS_WITH_REFUND}) = (refund_id IS NOT NULL)",
            name="ck_billing_movements_refund",
        ),
        CheckConstraint(
            "(action_kind IS NULL) = (action_key IS NULL)",
            name="ck_billing_movements_action_pair",
        ),
        CheckConstraint(
            f"action_kind IS NULL OR action_kind IN {_ACTION_KINDS}",
            name="ck_billing_movements_action_kind",
        ),
        CheckConstraint(
            f"kind NOT IN {_MOVEMENTS_OF_AN_ACTION} OR action_key IS NOT NULL",
            name="ck_billing_movements_action_needed",
        ),
        CheckConstraint(
            "payer_source IS NULL OR payer_source IN "
            "('default', 'course_rule', 'student_rule', 'benefit', 'platform')",
            name="ck_billing_movements_payer_source",
        ),
        CheckConstraint(
            f"kind NOT IN {_MOVEMENTS_WITH_PAYER} OR (payer_source IS NOT NULL "
            "AND beneficiary_account_id IS NOT NULL)",
            name="ck_billing_movements_payer_needed",
        ),
        Index(
            "ix_billing_movements_account_created",
            "account_id",
            "created_at",
        ),
        Index("ix_billing_movements_action", "action_kind", "action_key"),
        {
            "comment": "Journal of unit movements on billing accounts (BIL-B): "
            "who, what, how many, for which action, for whom. Insert-only."
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("billing_accounts.id"),
        comment="The account whose units moved (the payer of a charge).",
    )
    batch_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("billing_batches.id"),
        index=True,
        comment="The batch the units moved in; NULL for kinds that touch none.",
    )
    difference_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("billing_differences.id"),
        index=True,
        comment="The difference that arose, was repaid or was annulled.",
    )
    refund_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("billing_refunds.id"),
        index=True,
        comment="The refund the units were held, refunded or returned for.",
    )
    kind: Mapped[str] = mapped_column(
        String(32),
        comment="credit | reserve | reserve_release | debit | difference_arisen "
        "| difference_repaid | batch_expired | difference_annulled | "
        "benefit_covered | platform_covered | refund_hold | refund_completed | "
        "refund_rejected | test_voided.",
    )
    units: Mapped[int] = mapped_column(
        Integer, comment="How many units; always positive, the kind says which way."
    )
    action_kind: Mapped[str | None] = mapped_column(
        String(32),
        comment="review | processing | task_preparation; NULL when no action.",
    )
    action_key: Mapped[str | None] = mapped_column(
        String(200),
        comment="The action's key, as in action_cost_estimates and "
        "billing_reservations.",
    )
    beneficiary_account_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("billing_accounts.id"),
        index=True,
        comment='The account the action was for ("за кого").',
    )
    payer_source: Mapped[str | None] = mapped_column(
        String(16),
        comment="Why this account paid: default | course_rule | student_rule | "
        "benefit (the author's benefit covered it) | platform (re-processing "
        "at the platform's initiative).",
    )
    rule_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("billing_payment_rules.id"),
        index=True,
        comment="The payment rule applied (course_rule / student_rule).",
    )
    actor: Mapped[str | None] = mapped_column(
        String(200), comment="Who made an administrative movement (--actor)."
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        comment="When the units moved.",
    )


# ── BIL-PAY: the webhook events of payment providers ──
#
# One row per event a provider sent, keyed by the provider's own event id: a
# repeat is recognised and changes nothing. Only the normalized fields the
# journal needs are kept — never the raw body (its SHA-256 only) and never the
# payer's e-mail, name or address. No foreign key at all: ``account_id`` is the
# account the event NAMES, which may not exist (the event then failed and
# waits for a person). Not insert-only — a failed event is handled again when
# the provider repeats it — but nothing deletes a row: no foreign key, so no
# cascade, reaches the table.

_PROVIDER_EVENT_TYPES = (
    "('purchase_completed', 'refund_approved', 'refund_rejected', 'chargeback', "
    "'unknown')"
)
_PROVIDER_EVENT_STATES = "('processed', 'ignored', 'recorded', 'failed')"


class BillingProviderEvent(Base):
    """One webhook event of a payment provider and how it was handled (BIL-PAY).

    Written by ``billing.payments.webhooks`` in the transaction of the event's
    action, so the row and what the journal did land together; a failure is
    recorded in a transaction of its own after the action is rolled back.
    """

    __tablename__ = "billing_provider_events"
    __table_args__ = (
        CheckConstraint(
            f"provider ~ {_PROVIDER_NAME}",
            name="ck_billing_provider_events_provider",
        ),
        CheckConstraint(
            f"event_type IN {_PROVIDER_EVENT_TYPES}",
            name="ck_billing_provider_events_event_type",
        ),
        CheckConstraint(
            f"state IN {_PROVIDER_EVENT_STATES}",
            name="ck_billing_provider_events_state",
        ),
        CheckConstraint(
            "(state = 'failed') = (error IS NOT NULL)",
            name="ck_billing_provider_events_error",
        ),
        CheckConstraint(
            "body_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_billing_provider_events_body_sha256",
        ),
        CheckConstraint(
            "currency IS NULL OR currency ~ '^[A-Z]{3}$'",
            name="ck_billing_provider_events_currency",
        ),
        UniqueConstraint(
            "provider", "provider_event_id", name="uq_billing_provider_events_event"
        ),
        {
            "comment": "Webhook events of payment providers, one row per event "
            "(BIL-PAY): the normalized fields and how the event was handled; "
            "never the raw body or personal data."
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    provider: Mapped[str] = mapped_column(
        String(32),
        comment="The provider's adapter name (BILLING_PROVIDERS), e.g. paddle.",
    )
    provider_event_id: Mapped[str] = mapped_column(
        String(64),
        comment="The provider's id of the event; unique per provider, so a "
        "repeat is recognised.",
    )
    event_type: Mapped[str] = mapped_column(
        String(32),
        comment="purchase_completed | refund_approved | refund_rejected | "
        "chargeback | unknown: the event as billing reads it.",
    )
    provider_event_type: Mapped[str] = mapped_column(
        String(64), comment="The provider's own name of the event type."
    )
    state: Mapped[str] = mapped_column(
        String(16),
        comment="processed (the journal acted) | ignored (not an event billing "
        "acts on) | recorded (kept, no action: chargebacks before BIL-PAY part "
        "2) | failed (see error; handled again when the provider repeats the "
        "event).",
    )
    error: Mapped[str | None] = mapped_column(
        Text,
        comment="Why the handling failed, without personal data; NULL unless failed.",
    )
    body_sha256: Mapped[str] = mapped_column(
        String(64),
        comment="SHA-256 (hex) of the raw body last handled; the body itself is "
        "not kept.",
    )
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        comment="When the event first arrived.",
    )
    processed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), comment="When the event was last handled."
    )
    occurred_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        comment="When it happened at the provider, by the provider's word.",
    )
    account_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid,
        comment="The account the event's custom data names. No FK: it may name "
        "none, and the event then failed.",
    )
    package_id: Mapped[str | None] = mapped_column(
        String(64),
        comment="Purchase: the package bought (config/billing_packages.yaml).",
    )
    amount_minor: Mapped[int | None] = mapped_column(
        BigInteger,
        comment="Purchase: the amount paid, tax included; refund, chargeback: "
        "the amount. In minor units of currency.",
    )
    currency: Mapped[str | None] = mapped_column(
        String(3), comment="ISO 4217 code of amount_minor."
    )
    provider_transaction_id: Mapped[str | None] = mapped_column(
        String(64), comment="The provider's transaction id."
    )
    provider_line_id: Mapped[str | None] = mapped_column(
        String(64),
        comment="Purchase: the provider's id of the line within the transaction.",
    )
    provider_adjustment_id: Mapped[str | None] = mapped_column(
        String(64),
        comment="Refund: the provider's adjustment id; chargeback: its dispute id.",
    )


# ── BIL-PAY: checkouts, by the platform's own number ──


class BillingCheckout(Base):
    """A checkout a payer opened at a payment provider (BIL-PAY).

    Written when the provider opens it (``billing.payments.checkout``), under
    the platform's own number — ``id``, the ``checkout_ref`` that travels in
    the address the payer comes back to and in the checkout's custom data,
    whatever the provider. The purchase's webhook links the batch it credited
    (``batch_id``); the screen asks the checkout's state by its number, since
    coming back from the provider proves no payment. Whether the purchase is a
    test purchase is taken when the checkout opens (``test_purchase``), not
    when it is paid. The one change a row ever takes is that link, set once:
    a trigger refuses any other UPDATE.
    """

    __tablename__ = "billing_checkouts"
    __table_args__ = (
        CheckConstraint(
            f"provider ~ {_PROVIDER_NAME}", name="ck_billing_checkouts_provider"
        ),
        UniqueConstraint("batch_id", name="uq_billing_checkouts_batch"),
        {
            "comment": "Checkouts opened at payment providers, by the platform's "
            "own number (BIL-PAY): the account, the package, the provider and "
            "its id of the checkout; the batch the purchase credited."
        },
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        primary_key=True,
        comment="The checkout's own number (checkout_ref): in the return address "
        "and in the provider's custom data of the checkout.",
    )
    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("billing_accounts.id"),
        index=True,
        comment="The account the units go to.",
    )
    package_id: Mapped[str] = mapped_column(
        String(64),
        comment="The package bought (config/billing_packages.yaml).",
    )
    provider: Mapped[str] = mapped_column(
        String(32), comment="The provider's adapter name (BILLING_PROVIDERS)."
    )
    provider_checkout_id: Mapped[str] = mapped_column(
        String(64), comment="The provider's id of the checkout."
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        comment="When the checkout was opened.",
    )
    batch_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("billing_batches.id"),
        comment="The batch the purchase credited; NULL until the provider "
        "reports it paid. Set once, by the purchase's webhook.",
    )
    test_purchase: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=text("false"),
        comment="True: a test purchase when the checkout opened (the provider "
        "in its test mode, or BILLING_PURCHASE_MARKED_ONLY on); its batch is "
        "marked when credited, whatever the setting is by then.",
    )
