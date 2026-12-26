"""Cascade soft-delete service (vision §3 KD3, KD12).

Engine for recursive soft-delete across declared FK relationships.
Concrete ``cascade_map`` definitions land per-entity in subsequent
phase tasks; this module ships only the engine, consumed either via
an explicit dict or via :func:`build_cascade_map` walking each model's
``__cascades_soft_delete_to__`` declaration.

Performance properties (relevant once concrete cascades are wired in
phases 1, 3, 4):

* **Breadth-first traversal.** The engine walks the cascade tree level
  by level rather than depth-first. At each level it groups newly-
  discovered entities by type and emits **one** batched ``SELECT ...
  WHERE fk_col IN (parent_ids)`` per ``(parent_type, child_type)``
  pair. This collapses what would otherwise be O(N) per-parent
  queries into O(L * T) where L = depth of the cascade and
  T = number of distinct (parent_type → child_type) pairs at each
  level. For a typical course tree (Tenant → CourseNode tree →
  AuthoredDocument → DocumentSummary → DocumentSegment) this is a
  small constant number of round-trips regardless of fan-out.
* **Cached FK resolution.** Mapper inspection runs once per
  ``(parent_cls, child_cls)`` pair across the process via
  :func:`functools.cache`; cascade traversals re-use the resolved
  columns without re-walking SQLAlchemy metadata.

Both optimisations preserve the original observable behaviour
(idempotent root, single pre-write hook with the full id list,
cycle-safe via a ``visited`` set, all-or-nothing write semantics).
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from functools import cache
from typing import Any, Protocol, cast

from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapper


class SoftDeletableEntity(Protocol):
    """Structural type for any model that participates in cascade delete.

    Concrete soft-deletable models (mixed with ``SoftDeleteMixin``) all
    expose these two attributes — ``id`` is declared on each model and
    ``deleted_at`` is contributed by the mixin.
    """

    id: uuid.UUID
    deleted_at: datetime | None


OnCancelJobs = Callable[[list[uuid.UUID]], Awaitable[None]]
"""Hook invoked once per cascade with all entity ids about to be deleted.

Concrete Job-cancellation logic lives outside this engine — wired by
the caller in task 0.3 and in per-entity tasks in later phases.
"""


OnInvalidateHashes = Callable[[list[uuid.UUID], set[uuid.UUID]], Awaitable[None]]
"""Hook invoked once per cascade with the full id list whose ``content_hash``
chains must be recomputed up to the root (vision §3 KD9 + KD12).

Single-shot pre-write semantics — invoked exactly once before any
``deleted_at`` write, so victims are still ``deleted_at IS NULL`` at
hook time.

The second argument is the **set of cascade victim ids** — the same
ids the hook just received as the first argument, repackaged as a
set for membership-test efficiency. Hook implementations forward
this set through to :meth:`ContentHashService.invalidate_subtree`'s
kw-only ``exclude_ids`` parameter (already present from task 0.2),
which treats the victims as "already gone" when recomputing
ancestor hashes. Without this signal the parent walk would issue
UPDATE statements on the victims themselves, and the soft-delete
protection trigger would trip the *next* mutation in the same
flush — by then the row carries the just-set ``deleted_at`` and
the trigger sees an UPDATE happen on a soft-deleted row. Passing
``exclude_ids = victim_ids`` short-circuits the UPDATE on victims
while still walking past them so their (surviving) parents
recompute as if the victims were already deleted.

Concrete implementations are wired in Phase 1 commit (k)/(l)/(m)
KD3-adoption handlers; the cascade-side signature extension here
is the Gap 3 fix.
"""


ScrubCallable = Callable[[Any], Awaitable[None]]
"""Hook applied per-victim to perform per-type field scrubbing
(vision §3 KD3 / KD-β) atomically with the cascade ``deleted_at`` write.

Two dispatch paths (models-fix-3 — Choice 1 correction):

* **Class-level** ``__scrub_callable__: ClassVar[ScrubCallable | None]``
  declared on each soft-deletable class with content scrub fields.
  :class:`CascadeDeleteService` dispatches per-victim during BFS —
  every descendant in the cascade fires its declared scrub callable
  before the ``deleted_at`` write. This is the primary path for KD3
  adoption: each entity self-describes its scrub list, so a cascade
  rooted at any level automatically scrubs all victim types
  (e.g. ``delete_node`` cascade fires ``scrub_course_node`` on the
  root and every descendant CourseNode AND ``scrub_authored_document``
  on every descendant AuthoredDocument). Mirrors the existing
  ``__cascades_soft_delete_to__`` and ``__cascade_fk_from__``
  declarative patterns.

* **Per-call** ``scrub_callable=`` parameter on
  :meth:`CascadeDeleteService.soft_delete_with_cascade` overrides the
  class-level dispatch for the **ROOT** entity only. Used for route-
  specific scrubs that don't belong on the class itself (e.g.
  ``Tenant→KD-β`` where the ``webhook_url`` scrub is policy attached
  to the cascade rooted at Tenant, not a class attribute, so Tenant
  has no class-level declaration). Descendants always use class-level
  declarations even when the per-call parameter is set.

The original Choice 1 docstring (commit (c)) asserted "single-callable-
per-cascade — root only" based on a misread §1.3 audit summary; the
audit actually lists ``title`` + ``description`` scrub fields on
CourseNode and ``filename`` + ``source_url`` on AuthoredDocument,
both of which appear as DESCENDANTS in the most common cascade
(``delete_node``: CourseNode root → CourseNode subtree →
AuthoredDocument descendants). Choice 1 has been corrected via the
class-level dispatch path; the per-call override remains as the
named-route escape hatch for KD-β.

All scrub callables fire AFTER ``on_cancel_jobs`` and
``on_invalidate_hashes`` hooks and BEFORE the ``deleted_at`` write —
same flush boundary, so scrub mutations and the soft-delete mark
land atomically. Observers cannot see a soft-deleted row that still
carries the un-scrubbed values.
"""


async def scrub_tenant_webhook_url(tenant: Any) -> None:
    """KD-β scrub: null out ``Tenant.webhook_url`` on soft-delete.

    ``Tenant`` is otherwise an identification-only model (per PHASE.md
    §1.3 audit) but carries an externally-configured webhook destination
    that must not survive soft-delete — vision-side decided KD-β with
    Option C ("null-out webhook_url"). Invoked by ``CascadeDeleteService``
    once on the root ``Tenant`` instance before the ``deleted_at`` write,
    so the NULL and the soft-delete mark land in the same flush.

    Different contract from author-content scrub callables below: KD-β
    is "erase the value" (NULL), whereas KD3 author-content scrub is
    "replace with marker" (per :func:`_format_deleted_marker`). Tenant
    is unaffected by the marker contract.
    """
    tenant.webhook_url = None


def _format_deleted_marker(now: datetime | None = None) -> str:
    """Return the KD3 author-content scrub marker (vision §3 KD3).

    Replaces author-content fields on soft-delete with a visible
    "автор видалив" signal — distinguishes a row whose author actively
    deleted the content from a row whose author never filled the field
    (NULL). The latter is preserved as NULL by other code paths;
    KD3 explicitly overrides nullability semantics for the scrub case
    so observers can read intent without a JOIN against ``deleted_at``.

    Format (per vision §3 KD3 verbatim):
        ``інформація видалена автором DD-MM-YYYY HH:MM:SS``

    Localization: hardcoded Ukrainian per vision contract — the marker
    is a data artifact persisted to the DB, not UI text, so it does
    NOT participate in runtime i18n. Helper is English-named per
    project convention; the emitted string is Ukrainian.

    Timestamp source: defaults to ``datetime.now(UTC)`` when ``now``
    is omitted. Cascade engine writes ``deleted_at`` AFTER scrub fires
    per the locked hook ordering (state.md §4: cancel → invalidate →
    scrub → write deleted_at → flush) — scrub callables do not have
    access to the eventual ``deleted_at`` value at the time they run,
    so each computes its own timestamp. Sub-second drift between the
    marker and ``deleted_at`` is invisible at second-level resolution.
    The optional ``now`` parameter exists for tests to pin a known
    timestamp; production code paths leave it default.

    Records vision-implementer contract gap closure per Amendment 23
    (PHASE.md §1.3 enumerated scrub COLUMNS but never propagated the
    marker FORMAT) + Amendment 24 (hotfix-4 disposition).
    """
    if now is None:
        now = datetime.now(UTC)
    return f"інформація видалена автором {now.strftime('%d-%m-%Y %H:%M:%S')}"


async def scrub_course_node(node: Any) -> None:
    """KD3 scrub: stamp ``title`` + ``description`` with the deletion
    marker on CourseNode soft-delete.

    Per vision §3 KD3, both author-content fields receive the
    formatted marker (:func:`_format_deleted_marker`) regardless of
    nullability. ``description`` is nullable but the contract still
    emits the marker — NULL means "автор не заповнив", which has
    different semantics from "автор видалив" and conflicts with KD3
    intent (vision-side ruling per Amendment 24).

    Wired as the class-level ``__scrub_callable__`` on ``CourseNode``
    (per models-fix-3); fires on the root and every CourseNode
    descendant in the cascade victim set (e.g. course-level
    ``delete_node`` cascading the entire tree).

    Both columns share the same marker instance — single
    ``datetime.now(UTC)`` call per scrub invocation so the timestamp
    is identical across columns of the same row.
    """
    marker = _format_deleted_marker()
    node.title = marker
    node.description = marker


async def scrub_authored_document(document: Any) -> None:
    """KD3 scrub: stamp ``filename`` + ``title`` + ``source_url`` with the
    deletion marker on AuthoredDocument soft-delete.

    Per vision §3 KD3, all three author-content fields receive the
    formatted marker (:func:`_format_deleted_marker`) regardless of
    nullability. ``filename`` and ``title`` are nullable but the contract
    still emits the marker per Amendment 24 ruling — NULL would conflate
    "author never named the file" with "author deleted the file". ``title``
    is the name the author gave the material, or a test written in the
    system: left behind, it would label the deleted row wherever its costs
    still count.

    On soft-delete the underlying S3 object is asynchronously
    hard-deleted via the ``s3_cleanup`` ARQ task (Phase 1 KD3
    adoption); the persisted ``source_url`` has zero post-deletion
    operational value but the marker provides positive evidence
    that the row was scrubbed by the author rather than NULL by
    happenstance.

    Wired as the class-level ``__scrub_callable__`` on
    ``AuthoredDocument`` (per models-fix-3); fires on the root and
    every AuthoredDocument descendant in the cascade victim set
    (e.g. course-level ``delete_node`` cascading from CourseNode →
    AuthoredDocument descendants in the subtree). Scrub mutations
    and the soft-delete mark land in the same flush — observers
    cannot see a soft-deleted row that still carries the un-scrubbed
    values.

    The columns share the same marker instance — single
    ``datetime.now(UTC)`` call per scrub invocation so the timestamp
    is identical across columns of the same row.
    """
    marker = _format_deleted_marker()
    document.filename = marker
    document.title = marker
    document.source_url = marker


async def scrub_node_summary_raw(summary: Any) -> None:
    """KD3 scrub: clear NodeSummaryRaw author-content fields on soft-delete.

    Per vision §3 KD3 + Phase 3.1 Q-D ratify, all author-meaningful
    content fields are emptied: top-level string fields receive the
    formatted marker (:func:`_format_deleted_marker`); list fields
    (concept sets, learning items, methodist observations) reset to
    ``[]`` rather than carrying synthetic marker elements.

    Excluded (not author content): ``content_hash``,
    ``enclosing_context_source_hash`` (top-down memoization key —
    Phase 3.2), size metrics, FK, timestamps.

    Wired as the class-level ``__scrub_callable__`` on
    ``NodeSummaryRaw``; fires on every Raw descendant in a cascade
    (e.g. ``CourseNode`` soft-delete cascading to its Raw).
    """
    marker = _format_deleted_marker()
    summary.title = marker
    summary.description = marker
    summary.assessment_approach = marker
    summary.teaching_approach = marker
    summary.compressed_summary = marker
    summary.enclosing_context = marker
    summary.learning_objectives = []
    summary.knowledge = []
    summary.skills = []
    summary.success_criteria = []
    summary.key_activities = []
    summary.common_mistakes = []
    summary.main_concepts = []
    summary.secondary_concepts = []
    summary.methodist_observations = []


async def scrub_node_summary_final(summary: Any) -> None:
    """KD3 scrub: clear NodeSummaryFinal author-content fields on soft-delete.

    Mirrors :func:`scrub_node_summary_raw` for the Final shape: same
    Q-D ratify (markers for str, ``[]`` for lists). ``manual_description``
    receives the marker — it is author-provided content for empty-leaf
    authoring. ``is_manual`` is NOT scrubbed (author-state flag, not
    content). ``approved_at`` and ``enclosing_context_updated_at`` are
    timestamps, not author content — excluded.

    Wired as the class-level ``__scrub_callable__`` on
    ``NodeSummaryFinal``.
    """
    marker = _format_deleted_marker()
    summary.title = marker
    summary.description = marker
    summary.assessment_approach = marker
    summary.teaching_approach = marker
    summary.enclosing_context = marker
    summary.manual_description = marker
    summary.learning_objectives = []
    summary.knowledge = []
    summary.skills = []
    summary.success_criteria = []
    summary.key_activities = []
    summary.common_mistakes = []
    summary.main_concepts = []
    summary.secondary_concepts = []


async def scrub_node_summary_final_previous_snapshot(snapshot: Any) -> None:
    """KD3 scrub: clear PreviousSnapshot JSONB on soft-delete.

    The ``snapshot`` JSONB column is a bitwise copy of a prior Final
    version's content fields. Per Phase 3.1 Q-B ratify (vision-side
    fix to the KD3 scrub table — PreviousSnapshot row was previously
    missing), the cascade soft-delete path resets it to ``{}``
    rather than the marker string (the column is a structured
    payload, not text — emitting a marker would invalidate the
    document shape).

    Wired as the class-level ``__scrub_callable__`` on
    ``NodeSummaryFinalPreviousSnapshot``.
    """
    snapshot.snapshot = {}


def build_cascade_map(root: type) -> dict[type, list[type]]:
    """Build a cascade_map from ``__cascades_soft_delete_to__`` declarations.

    Walks the transitive closure starting from ``root``: every visited
    type contributes its ``__cascades_soft_delete_to__`` list as the
    map entry, and each direct descendant is then recursed into.

    Returns ``{type: [direct descendant types]}`` suitable for
    :meth:`CascadeDeleteService.soft_delete_with_cascade`.
    """
    cascade_map: dict[type, list[type]] = {}
    pending: list[type] = [root]
    while pending:
        cls = pending.pop()
        if cls in cascade_map:
            continue
        descendants: list[type] = list(getattr(cls, "__cascades_soft_delete_to__", []))
        cascade_map[cls] = descendants
        pending.extend(descendants)
    return cascade_map


@cache
def _resolve_cascade_columns(parent_cls: type, child_cls: type) -> tuple[Any, Any]:
    """Resolve the cascade query columns on ``child_cls``.

    Returns ``(fk_col, deleted_at_col)`` where ``fk_col`` is the column
    on ``child_cls`` that references ``parent_cls``'s mapped table and
    ``deleted_at_col`` is the soft-delete column on the same child
    table. Pure mapper inspection — does not touch the DB.

    Cached via ``functools.cache``: SQLAlchemy mapper metadata is
    fixed at import time, so each ``(parent_cls, child_cls)`` pair is
    inspected at most once per process. The cache key is the pair of
    classes themselves (both hashable).

    **Multi-FK disambiguation.** When ``child_cls`` has more than one
    FK to ``parent_cls``'s table (e.g. :class:`AuthoredDocument` carries
    both ``course_node_id`` parent FK and ``course_root_id`` denormalized
    root FK to ``course_nodes`` per KD-δ), the entity must declare
    ``__cascade_fk_from__: ClassVar[dict[str, str]]`` on the child class
    mapping ``parent_cls.__name__`` to the FK-column name to use for
    cascade resolution. String keys (rather than type objects) avoid
    forward-reference issues at module-load time and match SQLAlchemy's
    own ``relationship("ClassName", ...)`` convention. Without the
    declaration the call raises ``ValueError`` with a remediation hint
    naming the exact entry to add.

    Raises:
        ValueError: when ``child_cls`` has no foreign key to
            ``parent_cls`` (cascade misconfigured), or when it has
            more than one and no ``__cascade_fk_from__`` entry is
            declared (the message names the entry to add), or when
            ``__cascade_fk_from__`` declares a column name that does
            not match any of the FK columns found.
    """
    parent_mapper = cast(Mapper[Any], inspect(parent_cls))
    child_mapper = cast(Mapper[Any], inspect(child_cls))
    parent_table = parent_mapper.local_table

    fk_cols = [
        col
        for col in child_mapper.local_table.columns
        for fk in col.foreign_keys
        if fk.column.table is parent_table
    ]
    if not fk_cols:
        raise ValueError(
            f"No foreign key from {child_cls.__name__} to {parent_cls.__name__}"
        )
    if len(fk_cols) > 1:
        disambig = getattr(child_cls, "__cascade_fk_from__", {})
        parent_name = parent_cls.__name__
        if parent_name in disambig:
            target_name = disambig[parent_name]
            matching = [c for c in fk_cols if c.name == target_name]
            if not matching:
                raise ValueError(
                    f"__cascade_fk_from__[{parent_name!r}] = {target_name!r} "
                    f"on {child_cls.__name__} does not match any FK column. "
                    f"Available FKs to {parent_name}: "
                    f"{[c.name for c in fk_cols]}."
                )
            fk_cols = matching
        else:
            raise ValueError(
                f"Ambiguous foreign keys from {child_cls.__name__} "
                f"to {parent_cls.__name__}: {[c.name for c in fk_cols]}. "
                f'Add {{"{parent_cls.__name__}": "<fk_col_name>"}} entry '
                f"to {child_cls.__name__}.__cascade_fk_from__."
            )

    fk_col = fk_cols[0]
    deleted_at_col = child_mapper.local_table.c.deleted_at
    return fk_col, deleted_at_col


class CascadeDeleteService:
    """Recursive soft-delete engine (vision §3 KD3, KD12).

    Walks the ``cascade_map`` breadth-first from the root entity,
    collecting every reachable active descendant via batched queries,
    then writes ``deleted_at`` on all of them in the same DB session.
    The caller controls the transaction boundary — ``commit`` is not
    invoked here, so a failure mid-traversal rolls back the whole
    cascade with the surrounding transaction.

    See module docstring for the BFS + caching rationale. Concrete
    cascade maps land per-entity in subsequent phase tasks;
    :func:`build_cascade_map` constructs the map at runtime from each
    model's ``__cascades_soft_delete_to__`` declaration.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def soft_delete_with_cascade(
        self,
        entity: SoftDeletableEntity,
        cascade_map: dict[type, list[type]],
        *,
        on_cancel_jobs: OnCancelJobs | None = None,
        on_invalidate_hashes: OnInvalidateHashes | None = None,
        scrub_callable: ScrubCallable | None = None,
        now: datetime | None = None,
    ) -> None:
        """Soft-delete ``entity`` and every active descendant.

        Idempotent: returns immediately if ``entity`` is already
        soft-deleted (no UPDATE, no hook call, no scrub). Cycle-safe
        via a ``visited`` set keyed by ``(type, id)`` so cascade_map
        cycles cannot trigger infinite recursion.

        Pre-write phases are invoked exactly once before any
        ``deleted_at`` write, in declared parameter order:
        ``on_cancel_jobs`` first (stop in-flight work), then
        ``on_invalidate_hashes`` (recompute upstream Merkle hashes per
        vision §3 KD9 + KD12), then per-victim scrub dispatch (vision
        §3 KD3 / KD-β field scrubbing). A failure in any phase aborts
        the cascade cleanly: no rows are mutated and no flush happens.

        Scrub dispatch (models-fix-3): for each collected victim, the
        cascade engine resolves the scrub callable as follows. For the
        ROOT entity, the per-call ``scrub_callable=`` parameter (when
        supplied) takes precedence — used for route-specific scrubs
        like ``Tenant→KD-β``. For all other victims (and the root when
        no per-call override is given), the engine reads the class-
        level ``__scrub_callable__`` declaration on ``type(victim)``
        and invokes it on the victim. Classes without a declaration
        contribute no scrub — silently no-op, supporting the Phase 1
        deferral of DocumentSummary/DocumentSegment scrub callables
        to Phase 2.x first writes. See :data:`ScrubCallable` for the
        full dispatch semantics.

        Scrub mutations and the ``deleted_at`` write share the single
        terminal flush so the scrubs and the soft-delete mark land
        atomically — observers cannot see a soft-deleted row that
        still carries un-scrubbed values.

        ``now`` overrides the timestamp applied to all rows
        (defaults to ``datetime.now(UTC)``); useful for deterministic
        tests.
        """
        if entity.deleted_at is not None:
            return

        ts = now if now is not None else datetime.now(UTC)
        to_delete = await self._collect_all(entity, cascade_map)
        ids = [e.id for e in to_delete]

        if on_cancel_jobs is not None:
            await on_cancel_jobs(ids)
        if on_invalidate_hashes is not None:
            # Gap 3: pass the victim id-set as ``exclude_ids`` so the
            # parent-hash walk treats victims as "already gone" and
            # avoids issuing UPDATE on a row that is about to flip to
            # ``deleted_at IS NOT NULL`` in the same flush. See the
            # ``OnInvalidateHashes`` docstring for the trigger-trip
            # rationale.
            await on_invalidate_hashes(ids, set(ids))

        # Per-victim scrub dispatch (models-fix-3).
        # Per-call ``scrub_callable=`` overrides class-level for the
        # ROOT entity only — used for route-specific scrubs that
        # don't belong on the class itself (e.g. Tenant→KD-β where
        # webhook_url scrub is policy attached to the cascade-rooted-
        # at-Tenant route, not a class attribute). Descendants always
        # use class-level ``__scrub_callable__`` declarations.
        for victim in to_delete:
            cb: ScrubCallable | None
            if victim is entity and scrub_callable is not None:
                cb = scrub_callable
            else:
                cb = getattr(type(victim), "__scrub_callable__", None)
            if cb is not None:
                await cb(victim)

        for row in to_delete:
            row.deleted_at = ts

        await self._session.flush()

    async def _collect_all(
        self,
        root: SoftDeletableEntity,
        cascade_map: dict[type, list[type]],
    ) -> list[SoftDeletableEntity]:
        """BFS across cascade levels with batched fetch per pair.

        At each level, newly-discovered entities are grouped by their
        concrete type. For every ``(parent_type, child_type)`` pair
        present in ``cascade_map``, a single ``SELECT ... WHERE fk IN
        (parent_ids) AND deleted_at IS NULL`` query collects the next
        level's children — independent of how many parents are at this
        level. The ``visited`` set deduplicates entities that are
        reachable through multiple paths (DAG cascades) and terminates
        cycles.
        """
        visited: set[tuple[type, uuid.UUID]] = set()
        to_delete: list[SoftDeletableEntity] = []
        frontier: list[SoftDeletableEntity] = [root]

        while frontier:
            current: list[SoftDeletableEntity] = []
            for entity in frontier:
                cls = type(entity)
                key = (cls, entity.id)
                if key in visited:
                    continue
                visited.add(key)
                if entity.deleted_at is not None:
                    continue
                to_delete.append(entity)
                current.append(entity)

            by_parent_type: dict[type, list[SoftDeletableEntity]] = defaultdict(list)
            for entity in current:
                by_parent_type[type(entity)].append(entity)

            next_frontier: list[SoftDeletableEntity] = []
            for parent_cls, parents in by_parent_type.items():
                child_classes = cascade_map.get(parent_cls, [])
                if not child_classes:
                    continue
                parent_ids = [p.id for p in parents]
                for child_cls in child_classes:
                    children = await self._fetch_active_children_batch(
                        parent_cls, parent_ids, child_cls
                    )
                    next_frontier.extend(children)

            frontier = next_frontier

        return to_delete

    async def _fetch_active_children_batch(
        self,
        parent_cls: type,
        parent_ids: list[uuid.UUID],
        child_cls: type,
    ) -> list[SoftDeletableEntity]:
        """Batched fetch of active ``child_cls`` rows whose FK ∈ ``parent_ids``.

        Issues a single ``SELECT ... WHERE fk_col IN (parent_ids) AND
        deleted_at IS NULL`` query. Returns ``[]`` immediately on an
        empty ``parent_ids`` (avoids constructing an invalid empty-IN
        SQL). FK resolution is delegated to the cached
        :func:`_resolve_cascade_columns`, so the per-call cost is just
        query construction + execution.
        """
        if not parent_ids:
            return []

        fk_col, deleted_at_col = _resolve_cascade_columns(parent_cls, child_cls)
        stmt: Any = (
            select(child_cls)
            .where(fk_col.in_(parent_ids))
            .where(deleted_at_col.is_(None))
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())
