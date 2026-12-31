"""Project-submission processing for the homework worker (KD18 P3).

Runs inside ``arq_process_homework`` for a ``task_type='project'`` submission,
BEFORE the safety stage, and REPLACES the single-file path's
``extract_submission_content`` + ``run_stage1`` for that submission (which would
fail-close on a real project's non-allowlisted files — the same wall P2's base
worker hit, 1A). Deterministic, zero LLM. It:

1. normalizes the raw submission archive via the shared ``normalize_archive``
   (classify) with ``_PROJECT_NORMALIZE_LIMITS`` — a content/structural rejection
   fails the submission CLOSED (persisted like the stage-1 rejection) — and,
   against its base, takes off the one folder it was packed in
   (:func:`~course_supporter.normalizer.align_to_base`), so every step after
   sees the base's paths;
2. reads every text file of the snapshot -- docx and pdf included -- through
   the same text screen a single file meets (task 11, decision 4): the
   encoding recovered, the signal screen run, the result in NFC; a docx
   first through the structural guard a docx submitted on its own meets. A
   file that cannot be read is named in ``not_opened`` instead of reaching
   the model as replacement characters; a file whose name says it may hold
   a secret never reached the snapshot at all (the normalizer excluded it)
   and is named here too, as is a docx the guard refuses; a direction
   override refuses the submission -- unless the file is the author's,
   handed back unchanged, which is named in ``not_opened`` instead;
3. stores the canonical snapshot in S3 (a sibling of the raw key) + the three
   snapshot columns;
4. computes the base-vs-submission delta (derived on read from the two
   persisted manifests, not persisted here) and LOGS its counts;
5. builds the rich Mentor delta-context ``submission_text`` for safety →
   sanity → review via the pure :func:`build_mentor_context` (P4);
6. hands the evaluation stage the student's files -- new and changed against
   the base, as the screen read them (project chain K1) -- and, when the
   caller asks for it, the text of every file of the base, read as the
   student's files are, so a quote of the author's code can be told apart
   from the student's (chain K3); and names the changed files the context
   shows as a diff, which the new path's safety check reads by the student's
   lines alone (chain K6); and names the new and changed files it could not
   read (binary, an encoding not established, a document not opened), so the
   new path can tell a project changed without a file it could read from one
   without a change (``no_readable_changes``). Today's Mentor reads none of
   it: the text, the safety text and its review are what they were.

The context is the H2-budgeted trusted/untrusted delta assembly: a
system-computed trusted block (base tree + two-level delta + F2 metrics +
staleness) followed by priority-ordered untrusted file bodies / diffs. The
pure builder does the assembly; this worker supplies only the I/O — the base
snapshot zip, the texts the screen read, and a ``read_text`` closure over them.
"""

from __future__ import annotations

import io
import uuid
import zipfile
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, BinaryIO, Final

import structlog

from course_supporter.config import get_settings
from course_supporter.homework.doors import (
    DoorReading,
    not_opened_block,
    persist_door_refusal,
)
from course_supporter.homework.mentor_context import (
    H_C_WHOLE_MAX_BYTES,
    ReadText,
    Side,
    build_mentor_context,
    context_chars,
)
from course_supporter.homework.text_budget import project_context_budget_chars
from course_supporter.normalizer import (
    _PROJECT_NORMALIZE_LIMITS,
    DefaultTextExtractor,
    Manifest,
    ManifestEntry,
    NormalizerError,
    align_to_base,
    compute_delta,
    list_zip,
    manifest_from_jsonb,
    manifest_to_jsonb,
    normalize_archive,
)
from course_supporter.normalizer.models import EntryClass, ExcludedReason
from course_supporter.security.exceptions import (
    ErrorCategory,
    SecurityRejectedError,
)
from course_supporter.security.policies import HOMEWORK_POLICY
from course_supporter.security.schemas import NotOpenedEntry, ScreenFlag
from course_supporter.security.stage1 import (
    archive_kind_for_filename,
    screen_document_structure,
)
from course_supporter.security.text_screen import (
    read_as_screened,
    screen_member_name,
    screen_text,
)
from course_supporter.storage.project_base_repository import ProjectBaseRepository

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from course_supporter.homework.criteria_verdicts import WorkFile
    from course_supporter.normalizer import Delta
    from course_supporter.storage.homework_repository import HomeworkRepository
    from course_supporter.storage.orm import HomeworkSubmission, ProjectBase
    from course_supporter.storage.s3 import S3Client

logger = structlog.get_logger(__name__)

# A project is the student's text: the mode their policy names (task 11).
_MODE: Final = HOMEWORK_POLICY.text_screen_mode

# An empty base manifest — the "no base attached" case. compute_delta against it
# yields every submission path as "new" (KD18: base absent → delta "all new").
_EMPTY_MANIFEST: Final[Manifest] = Manifest(
    schema=1,
    aggregate_hash="",
    included=(),
    excluded=(),
    total_files=0,
    total_bytes=0,
)


def _submission_snapshot_key(raw_key: str) -> str:
    """Sibling snapshot key: ``homework/{t}/{sid}/x.zip`` → ``.../snapshot.zip``.

    Mirrors the base worker's ``_snapshot_key_for`` — the normalized snapshot is
    the second key of the submission (raw + snapshot).
    """
    return str(PurePosixPath(raw_key).parent / "snapshot.zip")


def _project_failure_reason(exc: NormalizerError | SecurityRejectedError) -> str:
    """Human-readable rejection reason (mirror of the base worker's helper).

    A ``SecurityRejectedError`` is prefixed with its security ``category``; a
    ``NormalizerError`` (no category) carries its class name + message.
    """
    if isinstance(exc, SecurityRejectedError):
        return f"{exc.category.value}: {exc.detail}"
    return f"{type(exc).__name__}: {exc}"


async def process_project_submission(
    *,
    session: AsyncSession,
    s3: S3Client,
    hw_repo: HomeworkRepository,
    submission: HomeworkSubmission,
    sid: uuid.UUID,
    jid: uuid.UUID,
    file_bytes: bytes,
    raw_key: str,
    languages: Sequence[str] = (),
    base_corpus: bool = False,
) -> DoorReading | None:
    """Normalize a project submission, screen its texts, persist its snapshot,
    log the delta, and return what the doors read — the rich Mentor
    delta-context as ``text``, with ``not_opened`` and the screen's flags — or
    ``None`` on a fail-closed rejection (already persisted; the caller returns).

    ``languages`` verifies a recovered encoding, exactly as for a single file.

    ``base_corpus`` asks for the text of every file of the base in
    :attr:`DoorReading.base_files` -- the new path's evaluation, which tells a
    quote of the author's code from the student's (project chain K3). Read
    once, from the base snapshot the delta context was built from, and only
    for a submission that passed the size check. Today's Mentor does not ask:
    its reading is what it was.

    Fail-closed on a content/structural rejection (a malformed / bomb archive):
    persist a ``{"source": "normalizer", "reason": ...}`` safety result, set the
    submission ``rejected``, commit, and return ``None`` — the caller returns and
    the L2 execution seam writes the Job ``complete`` (no ARQ retry, no crash).
    """
    log = logger.bind(submission_id=str(sid), job_id=str(jid))

    archive_kind = archive_kind_for_filename(submission.original_filename or "")
    if archive_kind is None:
        # The preflight guarantees an archive filename; treat an unresolvable
        # kind here as a clean rejection rather than a crash.
        reason = "unsupported_archive: cannot resolve archive kind"
        await _persist_rejection(session, hw_repo, sid, reason)
        log.warning("project_submission.unsupported_kind")
        return None

    try:
        snapshot = normalize_archive(
            file_bytes, archive_kind=archive_kind, limits=_PROJECT_NORMALIZE_LIMITS
        )
    except (NormalizerError, SecurityRejectedError) as exc:
        reason = _project_failure_reason(exc)
        await _persist_rejection(session, hw_repo, sid, reason)
        log.warning("project_submission.rejected", reason=reason)
        return None

    # The base before the screen: the screen tells the author's files from the
    # student's, and the snapshot is lined up with the base's paths before it
    # is screened, stored or compared. Its manifest drives the delta (derived
    # on read, never persisted) and its version the staleness line. base_id
    # is set (preflight) only for a matched READY base, so its snapshot_key /
    # manifest / version are all populated; base absent → empty manifest →
    # "all new", and nothing taken off.
    resolved = await _resolve_base(session, submission, latest=True)
    base, base_manifest = resolved.row, resolved.manifest
    snapshot = align_to_base(snapshot, base_manifest)

    # Screen before anything is stored: a refused project leaves no snapshot.
    extractor = DefaultTextExtractor()
    try:
        screen = _screen_snapshot(
            snapshot.canonical_zip, snapshot.manifest, languages, base_manifest
        )
    except SecurityRejectedError as exc:
        await persist_door_refusal(session, hw_repo, sid, exc)
        log.warning("project_submission.screen_refused", category=exc.category.value)
        return None

    # Persist the canonical snapshot (S3 sibling of the raw key) + the columns.
    snapshot_key = _submission_snapshot_key(raw_key)
    await s3.upload_file(snapshot_key, snapshot.canonical_zip, "application/zip")
    await hw_repo.store_snapshot(
        sid,
        snapshot_key=snapshot_key,
        snapshot_hash=snapshot.snapshot_hash,
        snapshot_manifest=manifest_to_jsonb(snapshot.manifest),
    )
    await session.commit()

    delta = compute_delta(base_manifest, snapshot.manifest)
    log.info(
        "project_submission.delta",
        changed=len(delta.changed),
        new=len(delta.new),
        deleted=len(delta.deleted),
        hygiene_new_excluded=len(delta.hygiene_new_excluded),
        base_id=str(submission.base_id) if submission.base_id else None,
        snapshot_hash=snapshot.snapshot_hash,
    )

    # Assemble the rich context inside a resource-scoped block. The submission's
    # texts were read by the screen above; only the base snapshot is fetched
    # from S3, and only when a base is attached. It closes once the pure builder
    # has read every body it needs (it reads lazily during assembly, entirely
    # within this ``with``).
    base_bytes: bytes | None = None
    set_aside = {entry.arcname for entry in screen.not_opened}
    with ExitStack() as stack:
        base_zf: zipfile.ZipFile | None = None
        if base is not None and base.snapshot_key is not None:
            base_bytes = await s3.get_object(base.snapshot_key)
            base_zf = stack.enter_context(zipfile.ZipFile(io.BytesIO(base_bytes)))

        def read_text(side: Side, entry: ManifestEntry) -> str | None:
            if side == "sub":
                # Only what the screen read: a file it set aside is None here,
                # exactly as a binary one is.
                return screen.texts.get(entry.path)
            # A file the screen set aside is not read from the base either: an
            # author's file handed back unchanged would otherwise reach the
            # model as a neighbour, unscreened (code review of this change).
            if base_zf is None or entry.path in set_aside:
                return None
            raw = base_zf.read(entry.path)
            if entry.cls is EntryClass.DOCUMENT:
                return _base_document_text(raw)
            return extractor.extract(entry.cls, raw)

        context = build_mentor_context(
            base_manifest=base_manifest,
            sub_manifest=snapshot.manifest,
            delta=delta,
            read_text=read_text,
            base_version=base.version if base is not None else None,
            latest_version=resolved.latest_version,
        )
        # After the context, and by the same reader: the text above is the one
        # it always was.
        files = _student_work(delta, snapshot.manifest, read_text)

    # Oversize guard (step E) -- the ONE size limit on this branch. The
    # assembled context is measured against the budget derived from the FIRST
    # rung of every stage the submission reaches (homework/text_budget.py).
    # Over it, the submission is refused HERE, before safety: the E run showed
    # the alternative, where the gate's first rung is called anyway, refuses,
    # and the ladder descends, so the student pays for a refusal that was
    # knowable from the character count. The assembly used to carry a second,
    # larger cap of its own; it could never fire before this one for any
    # alphabet, and step E removed it rather than keep a dead branch.
    # What was not read is said to the Mentor the way it is for an archive:
    # one block, after the work, so no review rests on a partial reading
    # unknowingly. Counted against the budget like everything else. Kept last:
    # the safety check reads the context without it (DoorReading.safety_text).
    context += not_opened_block(screen.not_opened)

    budget_chars = project_context_budget_chars()
    if len(context) > budget_chars:
        log.warning(
            "project_submission.over_budget",
            context_chars=len(context),
            budget_chars=budget_chars,
        )
        await _persist_rejection(
            session,
            hw_repo,
            sid,
            f"over_budget: assembled context is {len(context)} characters "
            f"against a budget of {budget_chars}",
            category=ErrorCategory.OVER_BUDGET.value,
            details=f"{_grouped(len(context))} / {_grouped(budget_chars)}",
        )
        return None

    # The author's base, for the evaluation's quotes (K3): only now, so a
    # submission refused for its size never pays for reading it, and from the
    # snapshot already fetched, so S3 is asked for it once.
    base_files: tuple[WorkFile, ...] = ()
    if base_corpus and base_bytes is not None:
        base_files = _read_base_corpus(base_bytes, base_manifest, languages, log=log)

    return DoorReading(
        text=context,
        not_opened=screen.not_opened,
        flags=screen.flags,
        files=files,
        base_files=base_files,
        shown_as_diff=_shown_as_diff(delta, snapshot.manifest),
        unread_changes=_unread_changes(delta, snapshot.manifest, screen.not_opened),
    )


def listed_project_chars(
    file: BinaryIO, *, base_manifest: dict[str, Any] | None, base_version: int | None
) -> int:
    """How much of a zipped project its review will read, before it is sent.

    The size its price is made of: the characters of the delta context
    :func:`process_project_submission` would build, from the archive's table of
    contents and the base's stored manifest alone
    (:func:`~course_supporter.normalizer.list_zip`, then
    :func:`~course_supporter.homework.mentor_context.context_chars` -- each
    names what it cannot tell). At most the budget past which that door refuses
    the project for free, so no price is above that of the largest review.

    Reads the file: call it off the event loop. ``base_manifest`` and
    ``base_version`` are of the base the project is sent on, ``None`` without
    one.

    Raises:
        Exception: a file that is no readable zip, or one too large to list; no
            type is promised, the archive is the student's.
    """
    base = _EMPTY_MANIFEST
    if base_manifest is not None:
        base = manifest_from_jsonb(base_manifest)
    listed = list_zip(file, base, max_files=get_settings().safety_archive_max_files)
    chars = context_chars(
        base_manifest=base,
        sub_manifest=listed,
        delta=compute_delta(base, listed),
        base_version=base_version,
    )
    return min(chars, project_context_budget_chars())


async def read_project_work(
    session: AsyncSession,
    submission: HomeworkSubmission,
    *,
    file_bytes: bytes,
    languages: Sequence[str],
) -> DoorReading:
    """The student's files of a project, as its door read them: reads only.

    For a reader of an earlier submission -- the safeguard's origin (task 13b,
    step 2), whose blocks must be cut from the very files the door handed the
    evaluation then. The door's own steps of :func:`process_project_submission`,
    by the same functions and in the same order: the archive normalized with
    the same limits and lined up with the submission's own base -- its
    manifest, read from the base's row -- every text through the same screen
    (:func:`_screen_snapshot`), the delta against that base and the
    student's files new and changed against it (:func:`_student_work`).
    Nothing that door writes: no snapshot, no column, no refusal. The delta
    context is not built: it reads the base's snapshot from S3, and no
    reader of an earlier project needs it -- ``text`` is empty; ``files``,
    ``not_opened``, ``flags`` and ``unread_changes`` are the door's.

    Raises:
        ValueError: The file's name names no archive.
        NormalizerError: The archive does not normalize.
        SecurityRejectedError: The screen refuses a text.
    """
    archive_kind = archive_kind_for_filename(submission.original_filename or "")
    if archive_kind is None:
        msg = "the project's file names no archive"
        raise ValueError(msg)
    snapshot = normalize_archive(
        file_bytes, archive_kind=archive_kind, limits=_PROJECT_NORMALIZE_LIMITS
    )
    base_manifest = (await _resolve_base(session, submission, latest=False)).manifest
    snapshot = align_to_base(snapshot, base_manifest)
    screen = _screen_snapshot(
        snapshot.canonical_zip, snapshot.manifest, languages, base_manifest
    )
    delta = compute_delta(base_manifest, snapshot.manifest)

    def read_text(side: Side, entry: ManifestEntry) -> str | None:
        return screen.texts.get(entry.path) if side == "sub" else None

    return DoorReading(
        text="",
        not_opened=screen.not_opened,
        flags=screen.flags,
        files=_student_work(delta, snapshot.manifest, read_text),
        unread_changes=_unread_changes(delta, snapshot.manifest, screen.not_opened),
    )


@dataclass(frozen=True, slots=True)
class _ResolvedBase:
    """The submission's base: its row, its manifest, the latest READY version."""

    row: ProjectBase | None
    manifest: Manifest
    latest_version: int | None


async def _resolve_base(
    session: AsyncSession, submission: HomeworkSubmission, *, latest: bool
) -> _ResolvedBase:
    """The base the submission was matched to, read once; only reads.

    No base, or a row without a manifest: the empty manifest ("all new").
    ``latest`` also reads the task's latest READY version, for the
    staleness line of the delta context.
    """
    if submission.base_id is None:
        return _ResolvedBase(row=None, manifest=_EMPTY_MANIFEST, latest_version=None)
    repo = ProjectBaseRepository(session)
    row = await repo.get_by_id(submission.base_id)
    manifest = _EMPTY_MANIFEST
    if row is not None and row.manifest is not None:
        manifest = manifest_from_jsonb(row.manifest)
    latest_version = None
    if latest:
        newest = await repo.get_latest_ready(submission.authored_document_id)
        latest_version = newest.version if newest is not None else None
    return _ResolvedBase(row=row, manifest=manifest, latest_version=latest_version)


def _student_work(
    delta: Delta, sub_manifest: Manifest, read_text: ReadText
) -> tuple[WorkFile, ...]:
    """The student's files (K1): each new or changed against the base.

    An unchanged file is the author's, a deleted one is not in the work, and
    an excluded one never reached the snapshot. Each carries the text the
    screen read for the models, so a binary file and a file the screen set
    aside (named in ``not_opened``) have none and are left out. A document's
    lines are an artefact of extraction, as on the text path, so it has none.
    In order of path; without a base every file is new.
    """
    from course_supporter.homework.criteria_verdicts import WorkFile

    sub_by = {entry.path: entry for entry in sub_manifest.included}
    files: list[WorkFile] = []
    for path in sorted((*delta.changed, *delta.new)):
        entry = sub_by[path]
        text = read_text("sub", entry)
        if text is not None:
            files.append(WorkFile(path, text, entry.cls is not EntryClass.DOCUMENT))
    return tuple(files)


def _unread_changes(
    delta: Delta, sub_manifest: Manifest, not_opened: Sequence[NotOpenedEntry]
) -> tuple[NotOpenedEntry, ...]:
    """The student's new and changed files the doors did not read, and why.

    The other half of :func:`_student_work`: a file new or changed against
    the base that has no text -- one the screen set aside (named in
    ``not_opened`` with its reason) or a binary file, which the screen never
    opens and names nowhere; it is named here with ``forbidden_type``, the
    reason an archive's member of a type not read is named for. Size from the
    manifest. A file excluded from the snapshot is not in the delta, so it is
    not here either. In order of path.
    """
    changes = {*delta.changed, *delta.new}
    unread = [entry for entry in not_opened if entry.arcname in changes]
    unread.extend(
        NotOpenedEntry(
            arcname=entry.path, reason=ErrorCategory.FORBIDDEN_TYPE, size=entry.size
        )
        for entry in sub_manifest.included
        if entry.path in changes and entry.cls is EntryClass.BINARY
    )
    return tuple(sorted(unread, key=lambda entry: entry.arcname))


def _shown_as_diff(delta: Delta, sub_manifest: Manifest) -> frozenset[str]:
    """The changed files the delta context shows as a diff (chain K6).

    The rule the context is built by (``mentor_context._changed_block``): a
    changed file larger than :data:`H_C_WHOLE_MAX_BYTES` on the submission's
    side, by its manifest's size, is a diff; at or under it, whole. On the
    same number, so the safety check reads by the student's lines exactly
    the files the reviewing models read as a diff
    (:attr:`DoorReading.student_files_text`).
    """
    sub_by = {entry.path: entry for entry in sub_manifest.included}
    return frozenset(
        path
        for path in delta.changed
        if path in sub_by and sub_by[path].size > H_C_WHOLE_MAX_BYTES
    )


def _read_base_corpus(
    base_zip: bytes, manifest: Manifest, languages: Sequence[str], *, log: Any
) -> tuple[WorkFile, ...]:
    """Every text file of the author's base, as the work's files are (K3).

    Every file, not only the ones the student changed: the author's code a
    student moved or renamed is in a "new" file of the work, and the delta
    cannot tell it from the student's own. Each is read as the student's
    files are -- the encoding recovered in ``languages``, a document's text
    extracted, NFC (:func:`read_as_screened`) -- so a quote reads the same
    on both sides. Not screened: the base never reaches a model from here.

    A binary file has no text, and a text whose encoding cannot be
    established is left out, as the student's would be. A base document the
    extractor cannot open, or a docx the structural guard refuses (never
    handed to python-docx, review of 17.12, A), is no reason to fail the
    student's submission: it is logged and left out. A document has no
    lines, as in the work.
    """
    from course_supporter.homework.criteria_verdicts import WorkFile

    corpus: list[WorkFile] = []
    with zipfile.ZipFile(io.BytesIO(base_zip)) as zf:
        for entry in manifest.included:
            if entry.cls is EntryClass.BINARY:
                continue
            raw = zf.read(entry.path)
            content: bytes | str = raw
            if entry.cls is EntryClass.DOCUMENT:
                document = _base_document_text(raw)
                if document is None:
                    log.warning(
                        "project_submission.base_document_unread", path=entry.path
                    )
                    continue
                content = document
            try:
                text = read_as_screened(content, name=entry.path, languages=languages)
            except SecurityRejectedError:
                continue
            corpus.append(
                WorkFile(entry.path, text, entry.cls is not EntryClass.DOCUMENT)
            )
    return tuple(corpus)


class _SnapshotScreen:
    """What the screen read out of a snapshot, and what it set aside."""

    def __init__(self) -> None:
        self.texts: dict[str, str] = {}
        self.not_opened: tuple[NotOpenedEntry, ...] = ()
        self.flags: tuple[ScreenFlag, ...] = ()


def _screen_snapshot(
    canonical_zip: bytes,
    manifest: Manifest,
    languages: Sequence[str],
    base: Manifest,
) -> _SnapshotScreen:
    """Every text file of the snapshot through the one text screen (task 11).

    Eager and whole: every TEXT and DOCUMENT entry is read here, not only the
    ones the delta will show, so a direction override in any file refuses the
    submission and the flags describe the whole project. Every name is
    screened too -- the names reach the model in the tree and the file frames.
    A document that does not open -- a docx the structural guard refuses
    included (:func:`_document_text`) -- is named in ``not_opened`` with its
    reason, whoever wrote it: never a refusal of the work.

    A file of the author's -- the same bytes at the same path in ``base`` --
    is not the student's to answer for (review of 17.12, B): what would
    refuse the work sets it aside instead, named in ``not_opened`` with the
    category the screen raised, its text read by no model. ``base`` is the
    empty manifest when there is no base: every file is the student's.

    Raises:
        SecurityRejectedError: ``SUSPICIOUS_FILE_NAME`` from a name,
            ``SUSPICIOUS_UNICODE`` from a text of the student's.
    """
    result = _SnapshotScreen()
    not_opened: list[NotOpenedEntry] = []
    flags: list[ScreenFlag] = []
    authors = {entry.path: entry.hash for entry in base.included}
    with zipfile.ZipFile(io.BytesIO(canonical_zip)) as zf:
        for entry in manifest.included:
            flags.extend(_name_flags(entry.path, entry.size))
            if entry.cls is EntryClass.BINARY:
                continue
            raw = zf.read(entry.path)
            content = _document_text(raw) if entry.cls is EntryClass.DOCUMENT else raw
            if isinstance(content, ErrorCategory):
                # A document that did not open is one file set aside, never a
                # refusal of the whole project: a real report with screenshots
                # unfolds past the guard's bound as surely as a bomb does.
                not_opened.append(
                    NotOpenedEntry(arcname=entry.path, reason=content, size=entry.size)
                )
                continue
            try:
                screened = screen_text(
                    content, name=entry.path, mode=_MODE, languages=languages
                )
            except SecurityRejectedError as exc:
                authors_file = authors.get(entry.path) == entry.hash
                if exc.category is not ErrorCategory.CHARSET_VIOLATION:
                    if not authors_file:
                        raise
                    logger.warning(
                        "project_submission.authors_file_not_opened",
                        path=entry.path,
                        category=exc.category.value,
                    )
                not_opened.append(
                    NotOpenedEntry(
                        arcname=entry.path, reason=exc.category, size=entry.size
                    )
                )
                continue
            result.texts[entry.path] = screened.text
            flags.extend(screened.flags)
    for excluded in manifest.excluded:
        if excluded.reason is ExcludedReason.DENYLIST_DIR:
            continue
        flags.extend(_name_flags(excluded.path, excluded.size))
        if excluded.reason is ExcludedReason.MAY_CONTAIN_SECRETS:
            not_opened.append(
                NotOpenedEntry(
                    arcname=excluded.path,
                    reason=ErrorCategory.MAY_CONTAIN_SECRETS,
                    size=excluded.size,
                )
            )
    result.not_opened = tuple(sorted(not_opened, key=lambda e: e.arcname))
    result.flags = tuple(flags)
    return result


def _document_text(raw: bytes) -> str | ErrorCategory:
    """A project's document as text, or why it was not opened.

    The extractor hands everything that is not a PDF to python-docx, so
    everything that is not a PDF meets the structural guard a docx submitted
    on its own meets, under the same homework policy (Stage 1,
    :func:`~course_supporter.security.stage1.screen_document_structure`):
    the archive's own bounds see only a docx's compressed size, and a docx
    whose parts unfold past the policy never reaches the library (review of
    17.12, A). One the guard refuses is not opened, under the guard's
    category; one that does not open -- no zip at all, a damaged member, no
    OOXML package, a PDF PyMuPDF cannot read -- under ``MAGIC_MISMATCH``, as
    before. It never raises.
    """
    if not raw.startswith(b"%PDF"):
        try:
            zipfile.ZipFile(io.BytesIO(raw)).close()
        except Exception:
            return ErrorCategory.MAGIC_MISMATCH
        try:
            screen_document_structure(raw, policy=HOMEWORK_POLICY)
        except SecurityRejectedError as exc:
            return exc.category
        except Exception:
            # The guard unpacks the members: a damaged one raises what the
            # extractor raised on main (zlib.error, RuntimeError for an
            # encrypted member, BadZipFile) -- a document that does not open,
            # set aside as main set it aside, never a failed job (M-56).
            return ErrorCategory.MAGIC_MISMATCH
    try:
        return DefaultTextExtractor().extract(EntryClass.DOCUMENT, raw) or ""
    except Exception:
        return ErrorCategory.MAGIC_MISMATCH


def _base_document_text(raw: bytes) -> str | None:
    """A document of the author's base as text; ``None`` when it is not read."""
    text = _document_text(raw)
    return None if isinstance(text, ErrorCategory) else text


def _name_flags(path: str, size: int) -> tuple[ScreenFlag, ...]:
    return screen_member_name(path, mode=_MODE, size=size)


NO_CHANGES: Final = "no_changes"
"""The category of a project refused for holding no change of the student's.

Project chain K6: on the new path a project whose reading has no new or
changed text file against the author's base (:attr:`DoorReading.files` empty
-- the student changed nothing or only deleted files) is refused before
anything is paid for. A project whose new or changed files were all left
unread is refused with :data:`NO_READABLE_CHANGES` instead. Stored where the oversize
refusal is (:func:`persist_no_changes`), and read back by the portal as its
reason code (``api/routes/_portal_shared.py::curated_rejection``).
"""


NO_READABLE_CHANGES: Final = "no_readable_changes"
"""The category of a project whose changes the doors could not read at all.

On the new path a project whose reading has no new or changed text file
(:attr:`DoorReading.files` empty) while the student did add or change files
(:attr:`DoorReading.unread_changes` not empty -- binary files, an encoding
not established, a document that would not open; without a base, every file
is new) is refused before anything is paid for, as one without a change is,
but not told it has none. Stored by :func:`persist_no_readable_changes` with
the files and their reasons, and read back by the portal as its reason code
(``api/routes/_portal_shared.py::curated_rejection``) and its list of what
was not opened (``curated_not_opened``).
"""


async def persist_no_changes(
    session: AsyncSession, hw_repo: HomeworkRepository, sid: uuid.UUID
) -> None:
    """Refuse a project without a change of the student's, as an oversize one.

    The same record as the oversize refusal (:func:`_persist_rejection`):
    ``rejected``, the reason in ``error_message``, and in ``safety_result``
    the source ``normalizer`` with the category :data:`NO_CHANGES` -- the code
    the portal phrases. No ``details``: there are no specifics to show.
    Called by the new path's door alone
    (``homework/path_runner.py::_open_the_doors``); today's Mentor never
    refuses a project for it.
    """
    await _persist_rejection(
        session,
        hw_repo,
        sid,
        f"{NO_CHANGES}: no new or changed text file against the base",
        category=NO_CHANGES,
    )


async def persist_no_readable_changes(
    session: AsyncSession,
    hw_repo: HomeworkRepository,
    sid: uuid.UUID,
    unread: Sequence[NotOpenedEntry],
) -> None:
    """Refuse a project whose changes could not be read, naming each file.

    The record of :func:`persist_no_changes` with the category
    :data:`NO_READABLE_CHANGES`, and beside it ``not_opened`` -- the files
    (:attr:`DoorReading.unread_changes`) in the shape Stage 1 stores what it
    did not open, so the portal lists them as it lists any other
    (``curated_not_opened``) and the database keeps why the project was
    refused. No ``details``: the list is the specifics. Called by the new
    path's door alone (``homework/path_runner.py::_open_the_doors``).
    """
    await _persist_rejection(
        session,
        hw_repo,
        sid,
        f"{NO_READABLE_CHANGES}: none of {len(unread)} new or changed "
        "file(s) against the base could be read",
        category=NO_READABLE_CHANGES,
        not_opened=unread,
    )


def _grouped(n: int) -> str:
    """Thousands-separated number for the curated ``details`` string.

    A plain space, not a comma: the portal renders this into a Ukrainian
    sentence and a comma would read as a decimal mark there.
    """
    return f"{n:,}".replace(",", " ")


async def _persist_rejection(
    session: AsyncSession,
    hw_repo: HomeworkRepository,
    sid: uuid.UUID,
    reason: str,
    *,
    category: str | None = None,
    details: str | None = None,
    not_opened: Sequence[NotOpenedEntry] = (),
) -> None:
    """Fail-closed persistence: safety result + submission rejected + commit.

    The Job → complete transition is the execution seam's: the caller returns
    None, the homework body returns, and the seam terminalises the Job.

    ``category`` and ``details`` are the caller-facing pair the portal needs:
    without a category ``curated_rejection`` returns None for this source and
    the interface falls back to the bare status phrase (DD-6-Z). The structural
    rejections above still pass neither -- their reasons carry library
    vocabulary and have no phrase in the portal dictionary yet, so the debt is
    closed only for the categories that do: the oversize refusal and the new
    path's refusals of a project without a change (:data:`NO_CHANGES`) and
    without a change it could read (:data:`NO_READABLE_CHANGES`).

    ``not_opened`` is stored as Stage 1 stores what it did not open, one
    ``{arcname, reason, size}`` per file, and only when there is any.
    """
    safety: dict[str, Any] = {"source": "normalizer", "reason": reason}
    if category is not None:
        safety["category"] = category
    if details is not None:
        safety["details"] = details
    if not_opened:
        safety["not_opened"] = [entry.model_dump(mode="json") for entry in not_opened]
    await hw_repo.store_safety_result(sid, safety)
    await hw_repo.update_status(sid, "rejected", error_message=reason)
    await session.commit()
