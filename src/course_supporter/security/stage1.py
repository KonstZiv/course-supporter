"""Stage 1 synchronous orchestrator (vision §KD14).

Single entry point for the security layer's pre-LLM gate on a file. Composes
the per-concern modules (size cap, magic detection, whitelist,
archive extraction, document text extraction, charset, unicode
hard-reject, regex pre-screen) behind one call:

    >>> result = run_stage1(filename="hw.txt", content=b"...", context="homework")

Text that is not a file — a test's fields, the body of a request that carries
a test (task 07c), a student's comment — meets the text screens alone, through
:func:`course_supporter.security.text_screen.screen_text`: the file checks
have nothing to judge in it. Every text this orchestrator reads goes through
that same function, in the mode its policy names
(``ContextPolicy.text_screen_mode``, task 11): ``strict`` for the author,
``signal`` for the student, whose hits become :attr:`Stage1Result.flags`.

The orchestrator is **synchronous and pre-ESC**: every rejection
raises before any LLM is invoked, so a malformed upload never
incurs a tenant-billed token. Stage 2 (LLM safety check, commit i)
runs only when ``run_stage1`` returns successfully.

## Pipeline order (cheap-fail-fast)

1. **Extension extraction** -- NFKC-normalized, lowest-suffix only.
2. **Whitelist** -- ``policy.allowed_extensions`` membership.
3. **Size cap** -- ``len(content)`` against the extension-specific
   limit; ``get_max_size_for_extension`` resolves the video,
   presentation and primary-format (archive / document) overrides.
4. **The upload's own name** -- in ``signal`` mode, through the same screen
   as a text: it reaches the models as an archive member's does. A name that
   says the file may hold a secret leaves it unopened, so the submission is
   refused as ``EMPTY_DOCUMENT``, like an archive with nothing readable left.
5. **Magic / extension match** -- ``verify_extension_matches_content``
   (also rejects empty content).
6. **Conveyor dispatch** -- the policy's ``conveyors`` table decides
   which of the three paths below the input takes. A context with no
   table (authored) runs the archive and text paths only.

   * **Archive** -- drain the iterator eagerly. All-or-nothing in a
     strict context; with ``archive_soft_exclude`` an unreadable
     member is instead recorded in ``not_opened`` and the rest is
     read, and an archive with nothing readable left is refused as
     ``EMPTY_DOCUMENT``. Structural guards raise in both modes.
   * **Document** -- extract text through the injected
     ``document_extractor``, then run the content half of the text
     checks on the result. An empty extraction is refused as
     ``EMPTY_DOCUMENT``.
   * **Text** -- charset (when strict), three-tier decode, then the
     content half below.

7. **Text content checks** -- :func:`~course_supporter.security.text_screen.screen_text`
   (NFKC, single leading BOM strip, unicode, regex pre-screen), shared by
   the text, document and archive paths.
8. **Build result** -- NFC text for storage; ``archive_entries`` for
   what an archive yielded, ``not_opened`` for what it did not, ``flags``
   for what the signal screen noticed.

## Acceptance trade-off (vision-blocking)

Stage 2 retry is **not** modeled here. The 0.5 ``StageRouter``
contract is sealed; structural retry belongs to a deferred Phase 1+
extension. Per the 0.6 acceptance, terminal :class:`SafetyValidationError`
replaces the original retry hook -- see
:class:`course_supporter.security.exceptions.SafetyValidationError`.

## Defensive invariant

The orchestrator raises ``FORBIDDEN_TYPE`` if a policy whitelisted
an archive extension but failed to configure
``max_archive_unzipped_bytes`` / ``max_archive_nesting_depth``.
Every shipped policy is consistent (regression-tested in
:class:`tests.unit.security.test_policies.TestPolicyConsistency`),
so this branch is unreachable under normal config. It exists to
short-circuit a runtime KeyError that would otherwise reach the
caller as a generic 500.

## Logging

Each rejection emits a single ``stage1.rejected`` WARNING via
structlog with ``category``, ``filename``, ``context``, and
``detail`` keys. The exception is re-raised after logging; callers
in the HTTP layer translate it to a 400 response. Successful
validation is intentionally silent at this layer -- callers
(Stage 2 / ingestion) emit their own success records.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import Final, Literal

import structlog

from course_supporter.security.archive import (
    ClassifiedEntry,
    EntryVerdict,
    ExtractedFile,
    SkipMatcher,
    extract_archive_safely,
)
from course_supporter.security.exceptions import (
    ErrorCategory,
    SecurityRejectedError,
)
from course_supporter.security.file_type import (
    detect_charset,
    detect_mime_type,
    extension_of,
    verify_extension_matches_content,
)
from course_supporter.security.normalization import (
    nfc_for_storage,
    normalize_filename,
)
from course_supporter.security.policies import (
    _DATA,
    _PROSE,
    CODE_EXTENSIONS,
    ContextPolicy,
    Conveyor,
    ScreenMode,
    get_max_size_for_extension,
    is_secret_file_name,
    is_text_file_name,
    policy_for,
)
from course_supporter.security.schemas import NotOpenedEntry, ScreenFlag
from course_supporter.security.text_screen import ScreenedText, screen_text

# Extensions decoded and run through the text content pipeline (charset,
# unicode hard-reject, prompt-injection pre-screen).
#
# DERIVED, not listed. The 0.6 hand-written set ({txt, md, html, py, ipynb})
# was the third, quietest member of the drift family DD-19-B names: it decides
# not admission but whether an admitted file is SCREENED, so its incompleteness
# failed open -- a .json / .yaml / .ts payload reached the model past the
# unicode reject and past the injection pre-screen, silently. Deriving it from
# the same CODE_EXTENSIONS the policy admits closes that by construction:
# a format the student may send is a format that gets screened.
#
# The union is monotonic in the same one-directional sense as
# ``normalizer/classify.py``'s ``_TEXT_EXTS``: widening CODE_EXTENSIONS widens
# screening; nothing here narrows it. Locked by
# ``TestTextExtensionsDerived`` (empty set difference), which guards the
# CONSTRUCTION rather than the values.
#
# ``markdown`` is the author's alone: the homework policy does not admit it, so
# it is in none of the three sets, and it is markdown all the same.
_TEXT_EXTENSIONS: frozenset[str] = _PROSE | _DATA | CODE_EXTENSIONS | {"markdown"}

# Screened for encoding and characters, not for injection phrases. The patterns
# take an honest lesson for an attack ("You are now a new member of the team",
# No. 13 and No. 28 of the review of 17.12); until they are mended ``markdown``
# is spared the refusal it never met before.
_PHRASES_NOT_SCREENED: Final[frozenset[str]] = frozenset({"markdown"})


logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class Stage1Result:
    """Successful Stage 1 outcome handed to Stage 2 / ingestion.

    Built only when every check passes; rejection is communicated
    via :class:`SecurityRejectedError`. Therefore this class never
    represents partial state -- every field is meaningful.

    Attributes:
        filename: NFC-normalized filename safe for downstream
            storage. The original (pre-NFC) filename is not
            preserved on the result; logs/error messages use the
            input verbatim.
        extension: Lower-cased extension without leading dot, as
            extracted via :func:`extension_of`. Available for
            policy-aware downstream branching without re-parsing.
        detected_mime: libmagic MIME for the input bytes. Echoed
            from :func:`detect_mime_type`; matches the extension
            family per :func:`verify_extension_matches_content`.
        recovered_encoding: How a text input was actually read --
            ``"utf-8"`` when it decoded directly, otherwise the
            encoding recovery established and verified. ``None`` for
            non-text inputs and for archives, whose members are
            recovered individually. Distinct from
            ``detected_charset``, which is the detector's label and
            is never the answer for a non-UTF-8 file.
        detected_charset: libmagic charset label for text inputs;
            ``None`` for binary content, empty input, or archive
            inputs (where charset is meaningful only per entry,
            not at the archive level).
        nfc_text: NFC-normalized text body suitable for storage
            and downstream LLM ingestion. Set only for non-archive
            inputs whose extension is in :data:`_TEXT_EXTENSIONS`;
            ``None`` for binary or archive inputs.
        archive_entries: The archive members that were READ, in
            archive-iteration order. ``None`` for non-archive inputs.
            A strict context yields :class:`ExtractedFile`; a context
            with ``archive_soft_exclude`` yields
            :class:`ClassifiedEntry`. In both cases only members that
            passed every check are here, so a caller may decode the
            content of anything in this tuple without filtering
            further. What was set aside is in :attr:`not_opened`.
        not_opened: Members the checker did not read, each with its
            reason. Always empty in a strict context (there an
            unreadable member raises instead) and for non-archive
            inputs.
        context: Active context discriminator -- echoed for
            downstream callers that compose Stage 1 with later
            stages and want a single object to pass through.
        flags: What the signal screen noticed in the upload's name, in the
            text and, for an archive, in the member names -- location and
            category, never the text. Always empty in a ``strict``
            context, where a hit refuses instead. Stage 2 reads them as a
            hint; the review never does (task 11, decision 2).
    """

    filename: str
    extension: str
    detected_mime: str
    detected_charset: str | None
    nfc_text: str | None
    archive_entries: tuple[ExtractedFile | ClassifiedEntry, ...] | None
    context: Literal["authored", "homework"]
    not_opened: tuple[NotOpenedEntry, ...] = field(default=())
    recovered_encoding: str | None = None
    flags: tuple[ScreenFlag, ...] = field(default=())


def run_stage1(
    *,
    filename: str,
    content: bytes,
    context: Literal["authored", "homework"],
    languages: Sequence[str] = (),
    archive_skip_matcher: SkipMatcher | None = None,
    document_extractor: DocumentTextExtractor | None = None,
) -> Stage1Result:
    """Run the synchronous Stage 1 pipeline; raise on first violation.

    Args:
        filename: User-supplied filename. NFKC normalization is
            applied internally for extension parsing and whitelist
            comparison; the original is surfaced in error detail.
        content: Full upload bytes. Size is bounded by the policy
            cap; libmagic only inspects the first ~2KB.
        context: ``"authored"`` (course author uploads) or
            ``"homework"`` (student submissions). Resolves the
            active :class:`ContextPolicy`.
        languages: ISO 639-3 codes the text is expected to be written
            in -- the course language, plus the reader's language when
            it differs. Used only to verify a recovered encoding, and
            fail-closed: the default empty sequence verifies nothing,
            so a caller that forgets it gets non-UTF-8 text refused
            rather than accepted on trust.
        archive_skip_matcher: Optional denylist skip gate for the
            archive branch (№14): matched entries are silently
            dropped before resource accounting instead of
            fail-closing the whole upload on junk (``__MACOSX/``,
            ``node_modules/`` …). Callers inject the canonical
            normalizer ``denylist_prefix`` — the security layer
            keeps zero upward imports. Ignored for non-archive
            uploads.

    Returns:
        :class:`Stage1Result` populated only when every check
        passes. Stage 2 dispatch (commit i) decides whether to run
        the LLM safety classifier based on
        ``policy.enable_llm_safety_check``.

    Raises:
        SecurityRejectedError: with a category indicating the
            failed check. Each rejection is logged at WARNING
            level before re-raising; see module docstring for the
            log schema.
        ValueError: if ``context`` is not a valid policy
            discriminator (propagated from :func:`policy_for`).
    """
    try:
        policy = policy_for(context)

        ext = extension_of(filename)
        if not ext:
            raise SecurityRejectedError(
                ErrorCategory.FORBIDDEN_TYPE,
                f"missing or unrecognised extension in {filename!r}",
            )

        if ext not in policy.allowed_extensions:
            raise SecurityRejectedError(
                ErrorCategory.FORBIDDEN_TYPE,
                (f"extension {ext!r} not allowed for context {policy.name!r}"),
            )

        max_size = get_max_size_for_extension(ext, policy)
        if len(content) > max_size:
            raise SecurityRejectedError(
                ErrorCategory.SIZE_LIMIT,
                (
                    f"file size {len(content)} bytes exceeds context "
                    f"{policy.name!r} cap {max_size} bytes for extension "
                    f"{ext!r}"
                ),
            )

        # The name of the upload reaches the models as a member's does, so it
        # meets the same screen and the same rule for secrets. The strict side
        # never screened names and does not start here.
        name_flags: tuple[ScreenFlag, ...] = ()
        if policy.text_screen_mode == "signal":
            name_flags = _screen_name(filename, mode=policy.text_screen_mode)
            if is_secret_file_name(filename):
                raise SecurityRejectedError(
                    ErrorCategory.EMPTY_DOCUMENT,
                    f"{filename!r} may hold a secret by its name and was not opened",
                    not_opened=(
                        NotOpenedEntry(
                            arcname=filename,
                            reason=ErrorCategory.MAY_CONTAIN_SECRETS,
                            size=len(content),
                        ),
                    ),
                )

        verify_extension_matches_content(filename, content)
        detected_mime = detect_mime_type(content)

        conveyor = None if policy.conveyors is None else policy.conveyors.get(ext)

        archive_kind = archive_kind_for_filename(filename)
        if archive_kind is not None:
            result = _handle_archive_input(
                languages=languages,
                filename=filename,
                content=content,
                extension=ext,
                detected_mime=detected_mime,
                archive_kind=archive_kind,
                policy=policy,
                context=context,
                skip_matcher=archive_skip_matcher,
            )
            return replace(result, flags=(*name_flags, *result.flags))

        if conveyor == "document":
            result = _handle_document_input(
                filename=filename,
                content=content,
                extension=ext,
                detected_mime=detected_mime,
                policy=policy,
                context=context,
                extractor=document_extractor,
            )
            return replace(result, flags=(*name_flags, *result.flags))

        nfc_text: str | None = None
        recovered_encoding: str | None = None
        flags: tuple[ScreenFlag, ...] = ()
        if _is_text_extension(ext):
            screened = screen_text(
                content,
                name=filename,
                mode=policy.text_screen_mode,
                languages=languages,
                phrases=ext not in _PHRASES_NOT_SCREENED,
            )
            nfc_text, recovered_encoding = screened.text, screened.encoding
            flags = screened.flags

        return Stage1Result(
            filename=nfc_for_storage(filename),
            extension=ext,
            detected_mime=detected_mime,
            detected_charset=detect_charset(content),
            nfc_text=nfc_text,
            archive_entries=None,
            context=context,
            recovered_encoding=recovered_encoding,
            flags=(*name_flags, *flags),
        )
    except SecurityRejectedError as exc:
        logger.warning(
            "stage1.rejected",
            category=exc.category.value,
            filename=filename,
            context=context,
            detail=exc.detail,
        )
        raise


# ── Archive handling ───────────────────────────────────────────────


# Pulls review-facing text out of a document's raw bytes. Injected rather
# than imported: the only implementation lives in the normalizer, which
# already depends on this package, and importing it back would make the two
# mutually dependent. Same seam as ``archive_skip_matcher`` -- the caller
# supplies the normalizer-side collaborator (see ``api/tasks.py``).
DocumentTextExtractor = Callable[[bytes], str | None]


# Extractor verdicts that become a "not opened" record, mapped onto the one
# code vocabulary the rest of the surface already uses. DENYLIST_SKIP is
# absent on purpose (see the loop); INCLUDED never reaches here.
_VERDICT_REASON: Final[dict[EntryVerdict, ErrorCategory]] = {
    EntryVerdict.FORBIDDEN_TYPE: ErrorCategory.FORBIDDEN_TYPE,
    EntryVerdict.MAGIC_MISMATCH: ErrorCategory.MAGIC_MISMATCH,
    EntryVerdict.NESTED_ARCHIVE: ErrorCategory.NESTED_ARCHIVE,
}

# Why a member of an admitted type is still not read, by the pipeline its type
# takes on its own (``policy.conveyors``). Of the three only ``text`` is read
# inside an archive; what this map names never reaches a model.
_CONVEYOR_REASON: Final[dict[Conveyor, ErrorCategory]] = {
    # A document is accepted on its own, not inside an archive. Running the
    # extractor per member would multiply the surface (a bomb in any of N
    # documents, N times the extraction) for a case nobody has actually
    # submitted yet; without extraction its raw bytes decoded into the prompt
    # would be mojibake the Mentor would try to grade. So it is named, with
    # the action the student can take.
    "document": ErrorCategory.FORBIDDEN_TYPE,
    # A single compressed file (``data.csv.gz``). The archive layer calls only
    # ``.zip``, ``.tar.gz`` and ``.tgz`` nested and hands a bare ``.gz`` on as
    # an ordinary admitted file. To the student it is the same case with the
    # same way out: send what is inside unpacked.
    "archive": ErrorCategory.NESTED_ARCHIVE,
}


def _handle_archive_input(
    *,
    languages: Sequence[str],
    filename: str,
    content: bytes,
    extension: str,
    detected_mime: str,
    archive_kind: Literal["zip", "tar.gz"],
    policy: ContextPolicy,
    context: Literal["authored", "homework"],
    skip_matcher: SkipMatcher | None,
) -> Stage1Result:
    """Drain the archive iterator eagerly; raise on first violation.

    Iterating eagerly is intentional: the all-or-nothing contract
    means a partial yield must never reach Stage 2. ``tuple(...)``
    forces every entry through the same byte budget and per-entry
    structural checks before the result is built. With a
    ``skip_matcher`` the strict extractor silently drops denylist
    junk before accounting (№14) — ``archive_entries`` carries only
    the surviving files.
    """
    if (
        policy.max_archive_unzipped_bytes is None
        or policy.max_archive_nesting_depth is None
    ):
        # Defensive invariant: policy whitelisted an archive
        # extension but left the caps unset. Guards against silent
        # KeyError-equivalents from passing None to archive layer.
        raise SecurityRejectedError(
            ErrorCategory.FORBIDDEN_TYPE,
            (
                f"archive uploads not configured for context "
                f"{policy.name!r}; internal policy invariant violation"
            ),
        )

    soft = policy.archive_soft_exclude
    # ``classify`` is typed as a Literal on the overloads (it selects the
    # yielded type), so the branch is explicit rather than a passed-through
    # bool -- that is what keeps the two return types apart under --strict.
    entries: tuple[ExtractedFile | ClassifiedEntry, ...]
    if soft:
        entries = tuple(
            extract_archive_safely(
                content,
                archive_kind=archive_kind,
                max_unzipped_size=policy.max_archive_unzipped_bytes,
                max_nesting_depth=policy.max_archive_nesting_depth,
                allowed_extensions=policy.allowed_extensions,
                classify=True,
                skip_matcher=skip_matcher,
            )
        )
    else:
        entries = tuple(
            extract_archive_safely(
                content,
                archive_kind=archive_kind,
                max_unzipped_size=policy.max_archive_unzipped_bytes,
                max_nesting_depth=policy.max_archive_nesting_depth,
                allowed_extensions=policy.allowed_extensions,
                skip_matcher=skip_matcher,
            )
        )

    read: list[ExtractedFile | ClassifiedEntry] = []
    not_opened: list[NotOpenedEntry] = []
    flags: list[ScreenFlag] = []
    mode = policy.text_screen_mode

    for entry in entries:
        if (
            isinstance(entry, ClassifiedEntry)
            and entry.verdict is EntryVerdict.DENYLIST_SKIP
        ):
            # Packaging noise (__MACOSX/, node_modules/ ...). Dropped rather
            # than reported: naming it would bury the entries the student can
            # actually act on.
            continue

        if soft:
            # A member's name reaches the model -- in the file frame, or in
            # the list of what was not opened -- so it meets the same screen
            # as the member's text (task 11, decision 7): a direction override
            # in a name refuses the submission, a trigger phrase is a flag.
            flags.extend(_screen_name(entry.arcname, mode=mode))
            if is_secret_file_name(entry.arcname):
                # Named, never read (decision 6): whatever else the name or
                # the extension would allow, this file is not opened.
                not_opened.append(
                    NotOpenedEntry(
                        arcname=entry.arcname,
                        reason=ErrorCategory.MAY_CONTAIN_SECRETS,
                        size=entry.declared_size
                        if isinstance(entry, ClassifiedEntry)
                        else len(entry.content),
                    )
                )
                continue

        named_text = (
            soft
            and isinstance(entry, ClassifiedEntry)
            and entry.verdict is EntryVerdict.FORBIDDEN_TYPE
            and is_text_file_name(entry.arcname)
        )
        if named_text and b"\x00" in entry.content:
            # A Makefile that is not text: the name promised what the bytes
            # do not keep, which is the magic gate's question.
            not_opened.append(
                NotOpenedEntry(
                    arcname=entry.arcname,
                    reason=ErrorCategory.MAGIC_MISMATCH,
                    size=len(entry.content),
                )
            )
            continue

        if (
            isinstance(entry, ClassifiedEntry)
            and entry.verdict is not EntryVerdict.INCLUDED
            and not named_text
        ):
            not_opened.append(
                NotOpenedEntry(
                    arcname=entry.arcname,
                    reason=_VERDICT_REASON[entry.verdict],
                    size=entry.declared_size,
                )
            )
            continue

        entry_ext = extension_of(entry.arcname)

        entry_conveyor = (policy.conveyors or {}).get(entry_ext)
        if entry_conveyor in _CONVEYOR_REASON:
            not_opened.append(
                NotOpenedEntry(
                    arcname=entry.arcname,
                    reason=_CONVEYOR_REASON[entry_conveyor],
                    size=len(entry.content),
                )
            )
            continue

        if named_text or _is_text_extension(entry_ext):
            try:
                screened = screen_text(
                    entry.content,
                    name=entry.arcname,
                    mode=mode,
                    languages=languages,
                    phrases=entry_ext not in _PHRASES_NOT_SCREENED,
                )
            except SecurityRejectedError as exc:
                # The split that defines the soft mode: a file saved in the
                # wrong encoding is a formatting mistake, so it is set aside
                # and the rest of the work is still reviewed. A unicode
                # hard-reject is not a mistake, so it propagates and takes the
                # whole submission with it -- "name it and skip it" there would
                # be a ready-made bypass.
                if not (soft and exc.category is ErrorCategory.CHARSET_VIOLATION):
                    raise
                not_opened.append(
                    NotOpenedEntry(
                        arcname=entry.arcname,
                        reason=ErrorCategory.CHARSET_VIOLATION,
                        size=len(entry.content),
                    )
                )
                continue
            flags.extend(screened.flags)
            if screened.encoding != "utf-8":
                # Members travel onward as raw bytes, and the caller decodes
                # them as UTF-8 with replacement (``homework/text_budget.py``).
                # For a member that was only readable after recovery, those raw
                # bytes would decode right back into the noise recovery just
                # undid, so the recovered text replaces them. Members that were
                # already UTF-8 are left byte-for-byte alone: re-encoding them
                # would quietly apply this pass's NFC normalization to content
                # nobody asked us to change.
                entry = replace(entry, content=screened.text.encode("utf-8"))

        read.append(entry)

    if soft and not read:
        # Nothing survived. An empty body would buy a confident review of
        # nothing, at full price; the student is told instead.
        raise SecurityRejectedError(
            ErrorCategory.EMPTY_DOCUMENT,
            (
                f"archive {filename!r} contains no readable file "
                f"({len(not_opened)} set aside)"
            ),
            not_opened=tuple(not_opened),
        )

    return Stage1Result(
        filename=nfc_for_storage(filename),
        extension=extension,
        detected_mime=detected_mime,
        detected_charset=None,
        nfc_text=None,
        archive_entries=tuple(read),
        not_opened=tuple(not_opened),
        context=context,
        flags=tuple(flags),
    )


def _handle_document_input(
    *,
    filename: str,
    content: bytes,
    extension: str,
    detected_mime: str,
    policy: ContextPolicy,
    context: Literal["authored", "homework"],
    extractor: DocumentTextExtractor | None,
) -> Stage1Result:
    """Pull a document's text out and screen it like any other text.

    A student who does not live in a terminal writes their work in Word or
    Google Docs and exports it; refusing that is refusing the work. What the
    Mentor reads, though, must be text that went through the same gates as a
    ``.md`` file -- otherwise a docx becomes the one way to put a
    prompt-injection payload in front of the model unscreened.

    Order matters: structure first, then extraction, then screening. A docx is
    a zip, so it can carry a traversal or a bomb exactly like a submitted
    archive can, and those are hostility signals that must fire before any
    library is pointed at the bytes.
    """
    if extractor is None:
        # A wiring bug, not a bad upload: the policy declares a document
        # conveyor but the caller supplied nothing to run it with. Loud, and
        # never reachable from user input.
        raise ValueError(
            f"context {context!r} routes {extension!r} to the document "
            f"conveyor but no document_extractor was supplied"
        )

    if extension == "docx":
        screen_document_structure(content, policy=policy)

    try:
        text = extractor(content)
    except Exception as exc:
        # The extraction libraries raise their own vocabulary -- BadZipFile
        # from a zip renamed to .docx, KeyError from a zip that is not an
        # OOXML package, FileDataError from PyMuPDF. The family check upstream
        # cannot catch these: a plain zip named .docx satisfies the docx family
        # (which admits application/zip). Left unhandled they would surface as
        # a 500 on a merely mislabelled upload, so they are answered as what
        # they are -- the extension and the content disagree.
        raise SecurityRejectedError(
            ErrorCategory.MAGIC_MISMATCH,
            f"{filename!r} is not a readable {extension}: {type(exc).__name__}",
        ) from exc

    if text is None or not text.strip():
        # An image-only PDF (a phone photo of handwriting, a scan) extracts to
        # page separators and nothing else -- ``'\n\n\n\n'`` for five pages,
        # which is truthy. Testing ``.strip()`` rather than falsiness is the
        # whole difference between refusing it and sending the Mentor an empty
        # body at full price.
        raise SecurityRejectedError(
            ErrorCategory.EMPTY_DOCUMENT,
            f"{filename!r} carries no extractable text",
        )

    screened = screen_text(text, name=filename, mode=policy.text_screen_mode)
    return Stage1Result(
        filename=nfc_for_storage(filename),
        extension=extension,
        detected_mime=detected_mime,
        detected_charset=None,
        nfc_text=screened.text,
        archive_entries=None,
        context=context,
        flags=screened.flags,
    )


def screen_document_structure(content: bytes, *, policy: ContextPolicy) -> None:
    """Run a docx through the archive structural guards, and nothing else.

    Public: a project's door runs every docx of the project through it
    too (``homework/project_submission.py``), so a docx means one thing
    whether it is the work or a file of it.

    Deliberately WITHOUT an entry allowlist: the OOXML parts of a real
    document (``word/_rels/document.xml.rels`` and friends) are not the
    student's files and have no business being judged against the submission
    whitelist -- measured on a real docx, the strict mode dies on ``.rels``
    before reading a word. The annotated mode gives exactly what is wanted
    here: the structural guards (traversal, bomb, symlink, depth) still raise,
    while the content verdicts become annotations this function discards. Only
    the extracted text ever reaches the model, so what the parts are called
    does not matter; what they might do to the extractor does.
    """
    if (
        policy.max_archive_unzipped_bytes is None
        or policy.max_archive_nesting_depth is None
    ):
        # Same defensive invariant as the archive branch: a context that
        # accepts a docx without archive caps configured cannot be checked,
        # and passing it on unchecked is the one thing not on offer.
        raise SecurityRejectedError(
            ErrorCategory.FORBIDDEN_TYPE,
            (
                f"document uploads not configured for context "
                f"{policy.name!r}; internal policy invariant violation"
            ),
        )
    for _ in extract_archive_safely(
        content,
        archive_kind="zip",
        max_unzipped_size=policy.max_archive_unzipped_bytes,
        max_nesting_depth=policy.max_archive_nesting_depth,
        allowed_extensions=frozenset(),
        classify=True,
    ):
        pass


def archive_kind_for_filename(
    filename: str,
) -> Literal["zip", "tar.gz"] | None:
    """Return the archive kind for ``filename`` or ``None``.

    Matches the suffix taxonomy used by
    :mod:`course_supporter.security.archive`. ``.tar.gz`` /
    ``.tgz`` map to ``"tar.gz"``; bare ``.gz`` is also routed to
    ``"tar.gz"`` -- single-file gzip is not a tar and the archive
    layer rejects it as malformed. This is the narrowest behavior
    consistent with the homework allow-list (``.gz`` / ``.tgz``);
    the alternative (silently accept bare gzip) would skip path
    validation and member discovery entirely.

    Public (KD18 P2): reused by the base-attach route and the
    base-normalize worker to resolve ``archive_kind`` from the upload
    filename / S3 key extension, keeping route↔worker consistent.
    """
    norm = normalize_filename(filename).lower()
    if norm.endswith(".tar.gz") or norm.endswith(".tgz"):
        return "tar.gz"
    if norm.endswith(".zip"):
        return "zip"
    if norm.endswith(".gz"):
        return "tar.gz"
    return None


# ── Text content pipeline ──────────────────────────────────────────


def _is_text_extension(extension: str) -> bool:
    """``True`` if ``extension`` requires the text-content pipeline."""
    return extension.lower() in _TEXT_EXTENSIONS


def _screen_name(name: str, *, mode: ScreenMode) -> tuple[ScreenFlag, ...]:
    """A file's name -- the upload's or a member's -- through the text screen."""
    screened: ScreenedText = screen_text(name, name=name, mode=mode, where="name")
    return screened.flags
