"""The one text screen, for every text on both roads (task 11, decision 1).

Purpose:
    Every text that reaches a model through the platform is screened here --
    a file, an archive member, the text pulled out of a document, a file's
    name, a student's comment, an author's material -- by one function in one
    of two modes (:data:`~course_supporter.security.policies.ScreenMode`):

    * ``strict`` refuses on the first hit. The author's material, exactly as
      it always was, with one correction: a U+200D joining two emoji is not a
      hit in any mode (``unicode_check.is_emoji_joiner``).
    * ``signal`` refuses only what no legitimate text carries -- direction
      overrides, tag characters, control characters -- and turns the rest
      into :class:`~course_supporter.security.schemas.ScreenFlag` records:
      zero-width characters, and the phrases of the regex layer. A course
      about agents is full of "ignore previous instructions" in test files
      and agent prompts; refusing it at the door refuses the work, while a
      paraphrase walks past the regex anyway. The flags go to Stage 2 as a
      hint, and only Stage 2 refuses on an actual attack (decision 2).

Interface:
    :func:`screen_text` -- bytes or text in, :class:`ScreenedText` out, or
    :class:`~course_supporter.security.exceptions.SecurityRejectedError`.
    :func:`read_as_screened` -- the text :func:`screen_text` reads, for a
    text that is searched and never reaches a model, without the screen.
    :func:`trail_flags` and :func:`render_flags_for_stage2` are the two
    shapes a submission's flags take afterwards: the trace (capped at
    :data:`FLAG_TRAIL_LIMIT`) and the hint Stage 2 reads (capped at
    :data:`FLAG_STAGE2_LIMIT`). Both take the phrases first, so zero-width
    characters never crowd one out of the cap.

Pipeline order (cheap-fail-fast, the order Stage 1 has always used):
    1. recovery of the encoding, for bytes (``charset_recovery``);
    2. NFKC for security, one leading BOM dropped (DD-SP-E);
    3. unicode: hard classes refuse in both modes; zero-width refuses in
       ``strict`` and is flagged in ``signal``;
    4. zero-width characters are cut out, then every regex match is found --
       an invisible space inside a trigger phrase does not hide it;
    5. NFC of the text as read, for storage and for the model.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Final, Literal

import structlog

from course_supporter.security.charset_recovery import recover_text
from course_supporter.security.exceptions import ErrorCategory, SecurityRejectedError
from course_supporter.security.file_type import detect_charset
from course_supporter.security.normalization import nfc_for_storage, nfkc_for_security
from course_supporter.security.policies import ScreenMode
from course_supporter.security.regex_patterns import find_all, match_text
from course_supporter.security.schemas import NotOpenedEntry, ScreenFlag
from course_supporter.security.unicode_check import (
    ZERO_WIDTH,
    iter_suspicious,
    suspicious_unicode_error,
)

logger = structlog.get_logger(__name__)

FLAG_TRAIL_LIMIT: Final[int] = 200
"""Flags kept in a submission's trace (``safety_result.flags``)."""

FLAG_STAGE2_LIMIT: Final[int] = 50
"""Flags shown to Stage 2; the rest is one ``… N more`` line."""

SHOWN_SOURCE_LIMIT: Final[int] = 120
"""Characters of a name :func:`shown_source` shows; a longer one loses its middle."""


@dataclass(frozen=True, slots=True)
class ScreenedText:
    """A text that passed the screen.

    Attributes:
        text: The text as read, in NFC -- what is stored and what a model
            reads. Never the security view (NFKC, zero-width cut out): that
            one exists only to be searched.
        flags: What the signal screen noticed, in text order. Always empty
            in ``strict`` mode, where a hit refuses instead.
        encoding: How bytes were read -- ``"utf-8"`` or the recovered
            encoding; ``None`` when the input was already text.
    """

    text: str
    flags: tuple[ScreenFlag, ...]
    encoding: str | None


def screen_text(
    content: bytes | str,
    *,
    name: str,
    mode: ScreenMode,
    languages: Sequence[str] = (),
    where: Literal["content", "name"] = "content",
    phrases: bool = True,
    context: Literal["authored", "homework"] | None = None,
) -> ScreenedText:
    """Screen one text; refuse it, or return it with what was noticed.

    Args:
        content: Bytes of a file (the encoding is recovered first) or text
            already decoded -- a document's extracted text, a file's name, a
            comment.
        name: What the text is -- a path, a filename, ``student_note``. The
            flag's ``source`` and the refusal's detail name it.
        mode: ``strict`` or ``signal`` (module docstring).
        languages: ISO 639-3 codes the text is expected to be written in;
            used only to verify a recovered encoding, and fail-closed (see
            ``charset_recovery.recover_text``). Ignored for text input.
        where: ``name`` when ``content`` is a file's name: its flags carry no
            line, and a character that refuses it is a refusal of the name
            (``SUSPICIOUS_FILE_NAME``).
        phrases: ``False`` leaves the injection phrases out: the encoding and
            the characters are checked alone.
        context: Set by a caller that screens text which is not a file -- a
            test's fields, a comment: a refusal is then logged as
            ``run_stage1`` logs one (``stage1.rejected``). ``run_stage1``
            itself leaves it unset and logs at its own boundary, once.

    Raises:
        SecurityRejectedError: ``CHARSET_VIOLATION`` (bytes that cannot be
            read in ``languages``), ``SUSPICIOUS_UNICODE`` (in a name,
            ``SUSPICIOUS_FILE_NAME``) or, in ``strict`` mode only,
            ``PROMPT_INJECTION``.
    """
    try:
        return _screen(
            content,
            name=name,
            mode=mode,
            languages=languages,
            where=where,
            phrases=phrases,
        )
    except SecurityRejectedError as exc:
        if context is not None:
            logger.warning(
                "stage1.rejected",
                category=exc.category.value,
                filename=shown_source(name),
                context=context,
                detail=exc.detail,
            )
        raise


def screen_member_name(
    name: str, *, mode: ScreenMode, size: int
) -> tuple[ScreenFlag, ...]:
    """The flags of the name of a file inside an archive.

    A refusal names that file in ``not_opened``: the student has to rename it,
    not the archive. Its name is shown escaped, for what refuses it is not seen.
    """
    try:
        return screen_text(name, name=name, mode=mode, where="name").flags
    except SecurityRejectedError as exc:
        entry = NotOpenedEntry(
            arcname=shown_source(name), reason=exc.category, size=size
        )
        raise SecurityRejectedError(
            exc.category, exc.detail, not_opened=(entry,)
        ) from exc


def read_as_screened(
    content: bytes | str, *, name: str, languages: Sequence[str] = ()
) -> str:
    """The text :func:`screen_text` returns for ``content``, without the screen.

    The same recovery of the encoding and the same NFC, and neither the
    screen's refusals nor its flags: for a text that is only searched and
    never reaches a model -- a project's base, where a student's quote is
    looked for (project chain K3) -- so that a text reads the same on both
    sides of the comparison.

    Raises:
        SecurityRejectedError: ``CHARSET_VIOLATION`` -- bytes that cannot be
            read in ``languages``.
    """
    if isinstance(content, bytes):
        content, _encoding = _recover(content, name=name, languages=languages)
    return nfc_for_storage(content)


def _screen(
    content: bytes | str,
    *,
    name: str,
    mode: ScreenMode,
    languages: Sequence[str],
    where: Literal["content", "name"],
    phrases: bool,
) -> ScreenedText:
    if isinstance(content, bytes):
        text, encoding = _recover(content, name=name, languages=languages)
    else:
        text, encoding = content, None

    security_view = nfkc_for_security(text)
    if security_view.startswith("﻿"):
        # DD-SP-E: one leading BOM is an encoding mark (a Google Docs export
        # prepends it), not an obfuscation attempt.
        security_view = security_view[1:]

    flags: list[ScreenFlag] = []
    zero_width_at: list[int] = []
    for index, kind, ch in iter_suspicious(security_view):
        if kind != ZERO_WIDTH or mode == "strict":
            raise suspicious_unicode_error(
                kind,
                ch,
                index,
                ErrorCategory.SUSPICIOUS_FILE_NAME
                if where == "name"
                else ErrorCategory.SUSPICIOUS_UNICODE,
            )
        zero_width_at.append(index)

    searchable = _cut(security_view, zero_width_at) if zero_width_at else security_view
    if mode == "strict" and phrases:
        matched = match_text(searchable)
        if matched is not None:
            raise SecurityRejectedError(
                ErrorCategory.PROMPT_INJECTION,
                f"matched pattern category {matched.category!r} in {name!r}",
            )
    hits = find_all(searchable) if phrases else ()

    # Each view's line breaks are found once, so placing every flag on its
    # line costs a binary search, not a count from the start of the text.
    if zero_width_at:
        view_breaks = _line_breaks(security_view)
        for index in zero_width_at:
            flags.append(_flag(name, where, view_breaks, index, ZERO_WIDTH))
    # Cutting characters out changes no line break, so a match's line in the
    # searchable view is its line in the text.
    if hits:
        searchable_breaks = _line_breaks(searchable)
        for pattern, start in hits:
            flags.append(_flag(name, where, searchable_breaks, start, pattern.category))

    ordered = order_flags(flags)
    for flag in ordered:
        logger.info(
            "text_screen.flagged",
            source=flag.source,
            where=flag.where,
            line=flag.line,
            category=flag.category,
        )
    return ScreenedText(text=nfc_for_storage(text), flags=ordered, encoding=encoding)


def order_flags(flags: Iterable[ScreenFlag]) -> tuple[ScreenFlag, ...]:
    """One flag per (source, line, category), by source and then by line.

    A name's flags (no line) come before the content's of the same source.
    Stable and deterministic, so the trace and the hint read the same way on
    every run of the same submission.
    """
    unique = {(f.source, f.where, f.line, f.category): f for f in flags}
    return tuple(
        sorted(
            unique.values(),
            key=lambda f: (f.source, f.where != "name", f.line or 0, f.category),
        )
    )


def _capped(
    flags: Iterable[ScreenFlag], limit: int
) -> tuple[tuple[ScreenFlag, ...], int]:
    """The flags a cap keeps, and how many it leaves out: the phrases first.

    A zero-width character is common and harmless on its own, and one file
    full of them could fill the whole cap ahead of the one phrase that
    matters. So they take only the places the phrases leave. Within each of
    the two groups the order is :func:`order_flags`.
    """
    ordered = sorted(order_flags(flags), key=lambda f: f.category == ZERO_WIDTH)
    return tuple(ordered[:limit]), max(0, len(ordered) - limit)


def trail_flags(flags: Iterable[ScreenFlag]) -> tuple[list[ScreenFlag], int]:
    """The flags a submission's trace keeps, and how many the cap left out."""
    kept, omitted = _capped(flags, FLAG_TRAIL_LIMIT)
    return list(kept), omitted


def render_flags_for_stage2(flags: Iterable[ScreenFlag]) -> str:
    """The hint Stage 2 reads: one line per flag, then ``… N more``.

    Source, location and category; the text of a file is never quoted. The
    source is the one part a student writes -- a file's name, which may be the
    very thing flagged -- so it is shown as a quoted literal
    (:func:`shown_source`): it adds no line to a block the prompt calls the
    platform's, and it cannot pose as the rest of its own line. Empty when
    there is nothing.
    """
    kept, omitted = _capped(flags, FLAG_STAGE2_LIMIT)
    lines = [_describe(flag) for flag in kept]
    if omitted:
        lines.append(f"… {omitted} more")
    return "\n".join(lines)


def _describe(flag: ScreenFlag) -> str:
    place = "file name" if flag.where == "name" else f"line {flag.line}"
    return f"- {shown_source(flag.source)} · {place} · {flag.category}"


def shown_source(source: str) -> str:
    """A file's name on one bounded line, in quotes it cannot close.

    How a block the platform writes shows a name a student chose: the hint of
    Stage 2 and the list of what was not opened (``homework/doors.py``).

    ``repr`` escapes the quote, the backslash and every character that is not
    printable: line and paragraph separators, zero-width characters. Letters
    of any alphabet, spaces and emoji stay as they are. Cut before it is
    quoted, so the cut never falls inside an escape; both ends are kept,
    because a long path is told by its last part.
    """
    if len(source) > SHOWN_SOURCE_LIMIT:
        half = SHOWN_SOURCE_LIMIT // 2
        source = f"{source[:half]}…{source[-half:]}"
    return repr(source)


def _recover(content: bytes, *, name: str, languages: Sequence[str]) -> tuple[str, str]:
    recovered = recover_text(content, languages=languages)
    if not recovered.verified:
        # Operator language: the reason code is what the interface turns into
        # a phrase for a person, so this string exists for the log and support.
        raise SecurityRejectedError(
            ErrorCategory.CHARSET_VIOLATION,
            (
                f"{name!r} is not UTF-8 and its encoding could not be "
                f"established ({recovered.reason}); detector label "
                f"{detect_charset(content)!r}"
            ),
        )
    if recovered.encoding != "utf-8":
        logger.info(
            "stage1_charset_recovered",
            filename=name,
            encoding=recovered.encoding,
            detector_label=detect_charset(content),
            byte_length=len(content),
            char_length=len(recovered.text),
            languages=list(languages),
        )
    return recovered.text, recovered.encoding


def _cut(text: str, indices: list[int]) -> str:
    drop = set(indices)
    return "".join(ch for i, ch in enumerate(text) if i not in drop)


def _line_breaks(text: str) -> list[int]:
    """Where each line feed of ``text`` stands, found in one pass.

    Input: a text. Output: the offsets of its ``"\\n"`` characters, in
    ascending order -- what :func:`_line_at` searches. Only ``"\\n"`` breaks
    a line: ``"\\r\\n"`` is one break, at its ``"\\n"``, and a lone
    ``"\\r"`` is none.
    """
    breaks: list[int] = []
    at = text.find("\n")
    while at != -1:
        breaks.append(at)
        at = text.find("\n", at + 1)
    return breaks


def _line_at(breaks: Sequence[int], index: int) -> int:
    """The line, counted from 1, that holds ``text[index]``.

    Input: ``_line_breaks(text)`` and an index into the same ``text``.
    Output: one more than the number of line feeds before ``index`` -- the
    same number ``text.count("\\n", 0, index) + 1`` gives, by a binary search
    instead of a count from the start of the text.
    """
    return bisect_left(breaks, index) + 1


def _flag(
    source: str,
    where: Literal["content", "name"],
    breaks: Sequence[int],
    index: int,
    category: str,
) -> ScreenFlag:
    """A flag for what was noticed at ``index`` of a text.

    ``breaks`` is :func:`_line_breaks` of the text ``index`` points into; the
    flag's line comes from it. A name's flag carries no line.
    """
    line = None if where == "name" else _line_at(breaks, index)
    return ScreenFlag(source=source, where=where, line=line, category=category)
