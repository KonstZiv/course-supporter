"""The submission doors — what can be read at all, before any model is called.

Purpose:
    Every submission passes free, synchronous checks before a single paid call
    is made: what the file is, whether it can be read, and whether what was
    read fits the reading models. These helpers were private to the ARQ task
    module and therefore reachable only from today's Mentor body; the new path
    walks through the same doors (mentor-rebuild task 03), so they live where
    both bodies can reach them, unchanged.

Interface:
    * :func:`extract_document_text` — Stage 1's document seam: the bytes of one
      document in, its text out, ``None`` when the extractor declines.
    * :func:`assemble_submission_text` — a finished Stage 1 result in, the text
      the Mentor reads plus the entries it will not see out. Raises
      ``SecurityRejectedError`` when nothing survives the reading budget.
      :func:`assemble_submission_work` is the same for the new path, with the
      text file by file beside it (task 09b); today's Mentor keeps calling the
      first, unchanged.
    * :class:`DoorReading` — what the doors read, as both bodies carry it on:
      the text, what was not opened, how the file was read, and what the
      signal screen noticed (task 11); for the evaluation stage, the files
      (task 09b) and, for a project on the new path, the text of every file
      of its base (project chain K3). :func:`carry_door_reading` puts what was not
      opened, the encoding and the flags onto the Stage 2 verdict, where the
      read path finds them.
      :attr:`DoorReading.safety_text` is the one place the safety check's
      input is cut from the text: the student's files, without the lines the
      doors add for the models that review the work.
      :attr:`DoorReading.student_files_text` is its twin for a project on the
      new path (chain K4): the student's files alone, without the delta
      context's trusted block and the author's files -- a large changed file
      by the lines the student added or changed (chain K6).
    * :func:`screen_student_note` — the comment through the one text screen,
      for its flags (task 11, decision 10).
    * :func:`persist_door_refusal` — the one shape a refusal at the doors is
      stored in, for a refusal found after Stage 1's own ``try``.

    None but the last takes a session, touches the network, or knows which
    body called it. :func:`extract_document_text` is pure;
    :func:`assemble_submission_text` is pure apart from reading the ladder
    configuration and the model registry for the text budget
    (``submission_text_budget_chars``, cached per process).

Extending:
    A new shape coming out of Stage 1 is a branch in
    :func:`assemble_submission_text`; a new reason a file went unread is a
    member of the Stage 1 vocabulary and needs nothing here.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from course_supporter.security.schemas import NotOpenedEntry, ScreenFlag

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from course_supporter.homework.criteria_verdicts import WorkFile
    from course_supporter.security.exceptions import SecurityRejectedError
    from course_supporter.security.schemas import SafetyResult
    from course_supporter.security.stage1 import Stage1Result
    from course_supporter.storage.homework_repository import HomeworkRepository

STUDENT_NOTE_SOURCE = "student_note"
"""The ``source`` of a flag found in the student's comment."""


@dataclass(frozen=True, slots=True)
class DoorReading:
    """What the doors read out of one submission, for every stage after them.

    Attributes:
        text: What the models that review the work read -- the reviewer, the
            attempt classifier, the evaluation of criteria. Never carries a
            flag. Stage 2 reads :attr:`safety_text`, not this.
        not_opened: What was named and not read, with the reason.
        recovered_encoding: How a single text file was read; ``None`` when the
            question does not apply (archive, document, project, test).
        flags: What the signal screen noticed -- in the files, their names and
            the comment. For Stage 2 and the trace only (task 11, decision 2).
        files: The student's files as the doors read them, for the quotes of
            the evaluation stage (task 09b): ``text`` file by file for a file
            or an archive; for a project, each file new or changed against
            the author's base, by path (project chain K1) -- the unchanged
            files of the base are the author's, not the student's. Empty for
            a test.
        base_files: Every text file of a project's base -- the author's
            code -- file by file as :attr:`files` are, read as they are (the
            encoding recovered, NFC; a document without lines), so the same
            search that finds a quote in the work can tell it apart from the
            author's (project chain K3). Every file, not only the
            changed ones: the author's code moved or renamed sits in a "new"
            file of the work. Read only for the new path and only after the
            size check; empty for today's Mentor, a project without a base
            and every other type.
        shown_as_diff: The paths of a project's changed files the delta
            context shows as a unified diff rather than whole -- larger on
            the student's side than
            :data:`~course_supporter.homework.mentor_context.H_C_WHOLE_MAX_BYTES`,
            the context's own threshold (project chain K6). Read by
            :attr:`student_files_text` alone; empty for every other type.
        unread_changes: A project's new and changed files against the base
            that the doors did not read, each with its reason -- a file the
            screen set aside (as in :attr:`not_opened`) and every binary file
            (``forbidden_type``), by path. Says why :attr:`files` is empty
            when the student did change something: the new path refuses such
            a project with its own code (``no_readable_changes``) rather than
            as one without a change. Filled by the project door alone; today's
            Mentor does not read it; empty for every other type.
    """

    text: str
    not_opened: tuple[NotOpenedEntry, ...] = ()
    recovered_encoding: str | None = None
    flags: tuple[ScreenFlag, ...] = ()
    files: tuple[WorkFile, ...] = ()
    base_files: tuple[WorkFile, ...] = ()
    shown_as_diff: frozenset[str] = frozenset()
    unread_changes: tuple[NotOpenedEntry, ...] = ()

    @property
    def safety_text(self) -> str:
        """What Stage 2 reads: the student's files, and no line of ours.

        ``text`` ends with the block naming what was not opened, written for
        the models that review the work so that none rests a review on a
        partial reading unknowingly. It is the platform's, not the student's,
        and its reason keys read like verdicts to a classifier: on 04.11 a
        lesson's ``sales.csv`` left in an archive (``forbidden_type``) got a
        clean submission refused as a policy violation. Stage 2 judges only
        what the student wrote, so the block is taken off here -- by the very
        renderer that put it on, so the two cannot drift. With nothing left
        unopened there is no block, and the text comes back byte for byte.
        """
        return self.text.removesuffix(not_opened_block(self.not_opened))

    @property
    def student_files_text(self) -> str:
        """What Stage 2 reads of a project on the new path: its student's files.

        A project's :attr:`text` is the delta context the reviewing models
        read (``homework/mentor_context.py``): it opens with the platform's
        trusted block -- the base's tree, the summary of changes, the metrics
        -- and carries the author's unchanged files that a changed one names,
        beside the student's own. None of that is the student's, and on an
        agents course the author's code may well hold the very phrases the
        check looks for. So the check reads :attr:`files` alone -- the
        student's new and changed files (project chain K1) -- each under the
        frame an archive's member has, ``--- path ---``: no trusted block, no
        neighbour, no block naming what was not opened (chain K4, as
        :attr:`safety_text` for that block). Today's Mentor does not read it:
        its door carries no files.

        A changed file the context shows as a diff (:attr:`shown_as_diff`)
        comes under its frame with the lines the student added or changed
        alone -- the ``+`` lines of its diff with the base's version, without
        the diff's frames and without a line of the author's
        (:func:`~course_supporter.homework.mentor_context.students_lines`;
        chain K6): the check reads the student's code and nothing else, and a
        large file kept whole could not fit its input. With no text of the
        base's version (:attr:`base_files`) the file comes whole. A new file
        and a changed file under the threshold come whole, byte for byte.
        """
        from course_supporter.homework.mentor_context import students_lines
        from course_supporter.homework.text_budget import ENTRY_FRAME

        base = {file.name: file.text for file in self.base_files}

        def body(file: WorkFile) -> str:
            if file.name in self.shown_as_diff and file.name in base:
                return students_lines(base[file.name], file.text)
            return file.text

        return "\n".join(
            ENTRY_FRAME.format(name=file.name) + body(file) for file in self.files
        )


def carry_door_reading(verdict: SafetyResult, reading: DoorReading) -> None:
    """Put what the doors know onto the Stage 2 verdict before it is stored.

    The verdict's column is what the read path reads, so a submission that
    PASSES must still carry which files were skipped, how its file was read,
    and -- for the author and support, never the student -- what the screen
    noticed, capped in a stable order.
    """
    from course_supporter.security.text_screen import trail_flags

    verdict.not_opened = list(reading.not_opened)
    verdict.recovered_encoding = reading.recovered_encoding
    verdict.flags, verdict.flags_omitted = trail_flags(reading.flags)


def screen_student_note(note: str | None) -> tuple[ScreenFlag, ...]:
    """The comment's flags, from the same screen and mode as the files.

    The door already screened the comment and stored it in NFC
    (``submission_core.check_student_note``), and stored nothing else: the door
    is synchronous in the API and the flags are wanted in the worker. The
    screen is deterministic and free, so it simply runs again here.

    Raises:
        SecurityRejectedError: ``SUSPICIOUS_UNICODE`` for a comment stored
            before the door screened comments -- the characters that refuse a
            file refuse the submission too.
    """
    from course_supporter.security.policies import HOMEWORK_POLICY
    from course_supporter.security.text_screen import screen_text

    if not note:
        return ()
    return screen_text(
        note, name=STUDENT_NOTE_SOURCE, mode=HOMEWORK_POLICY.text_screen_mode
    ).flags


async def persist_door_refusal(
    session: AsyncSession,
    hw_repo: HomeworkRepository,
    submission_id: uuid.UUID,
    exc: SecurityRejectedError,
) -> None:
    """Store a refusal at the doors, whichever door it was.

    As a :class:`~course_supporter.security.schemas.Stage1RejectionResult`:
    ``source='stage1'`` tells it from a Stage 2 verdict in the same column.
    """
    from course_supporter.security.schemas import Stage1RejectionResult

    rejection = Stage1RejectionResult(
        category=exc.category, detail=exc.detail, not_opened=list(exc.not_opened)
    )
    await hw_repo.store_safety_result(submission_id, rejection.model_dump(mode="json"))
    await hw_repo.update_status(submission_id, "rejected", error_message=exc.detail)
    await session.commit()


def extract_document_text(raw: bytes) -> str | None:
    """Stage 1's document seam, backed by the normalizer's extractor.

    Supplied from here rather than imported inside ``security`` so the two
    packages keep their one-way dependency: the normalizer already reads the
    security policies, and importing it back would tie them together. The same
    extractor serves the project-submission path (``homework/
    project_submission.py``), so a docx cannot mean one thing there and
    another here.
    """
    from course_supporter.normalizer.extract import DefaultTextExtractor
    from course_supporter.normalizer.models import EntryClass

    return DefaultTextExtractor().extract(EntryClass.DOCUMENT, raw)


def assemble_submission_text(
    result: Stage1Result, *, file_bytes: bytes, filename: str
) -> tuple[str, tuple[NotOpenedEntry, ...]]:
    """Build the text the Mentor reads, and the list of what it will not see.

    Three shapes come out of Stage 1: an archive yields the members that were
    read, a text or document input yields screened text, and anything else
    falls back to a best-effort decode. All three are then bounded by what the
    reading models can hold -- an archive by dropping the files that do not
    fit, a single input by being refused outright, never by truncation. A
    review of half a solution, presented as a review of the solution, is worse
    than no review.

    The block naming everything left out is appended last and covers both
    reasons a file went unread: the checker could not open it, or it did not
    fit.
    """
    text, not_opened, _files = _assemble(
        result, file_bytes=file_bytes, filename=filename
    )
    return text, not_opened


def assemble_submission_work(
    result: Stage1Result, *, file_bytes: bytes, filename: str
) -> tuple[str, tuple[NotOpenedEntry, ...], tuple[WorkFile, ...]]:
    """:func:`assemble_submission_text`, with the same text file by file.

    The new path's door (task 09b, ``PRE-FLIGHT.md`` 9.3): the text and what
    was not opened are exactly what :func:`assemble_submission_text` returns,
    and beside them is each file the text carries — its name and its own text,
    without the frame — so the evaluation stage looks for a quote inside one
    file and can say where it stands. A document (docx, pdf) has no lines a
    student would recognise, so its quotes are placed by the file alone.
    """
    from course_supporter.homework.criteria_verdicts import WorkFile

    text, not_opened, files = _assemble(
        result, file_bytes=file_bytes, filename=filename
    )
    return (
        text,
        not_opened,
        tuple(WorkFile(name, body, _has_lines(name)) for name, body in files),
    )


def _has_lines(filename: str) -> bool:
    """Whether a file's lines are the student's: not for an extracted document."""
    from course_supporter.security.file_type import extension_of
    from course_supporter.security.policies import HOMEWORK_CONVEYORS

    return HOMEWORK_CONVEYORS.get(extension_of(filename)) != "document"


def _assemble(
    result: Stage1Result, *, file_bytes: bytes, filename: str
) -> tuple[str, tuple[NotOpenedEntry, ...], tuple[tuple[str, str], ...]]:
    """The text, what was not opened, and each read file's name and text."""
    from course_supporter.homework.text_budget import (
        ensure_single_file_fits,
        fit_archive_entries,
        submission_text_budget_chars,
    )
    from course_supporter.security.exceptions import (
        ErrorCategory,
        SecurityRejectedError,
    )

    budget = submission_text_budget_chars()

    if result.archive_entries is not None:
        # ``archive_entries`` carries only what was read, so nothing set aside
        # is decoded into the prompt here.
        fitted = fit_archive_entries(result.archive_entries, budget_chars=budget)
        body = fitted.text
        not_opened = result.not_opened + fitted.over_budget
        if not body:
            # Everything the checker could read was then too large to read.
            raise SecurityRejectedError(
                ErrorCategory.OVER_BUDGET,
                f"no file in {filename!r} fits the {budget}-character review",
            )
        files = fitted.files
    else:
        body = (
            result.nfc_text
            if result.nfc_text is not None
            else file_bytes.decode("utf-8", errors="replace")
        )
        ensure_single_file_fits(body, filename=filename, budget_chars=budget)
        not_opened = result.not_opened
        files = ((filename, body),)

    return body + not_opened_block(not_opened), not_opened, files


def not_opened_block(entries: Sequence[NotOpenedEntry]) -> str:
    """Render the tail block naming the archive members that were not read.

    Appended to ``submission_text`` so the Mentor cannot rest a review on a
    partial reading without knowing it did. Deliberately shaped UNLIKE the
    ``--- name ---`` file separator: a different frame, one block, and no body
    after each name, so the model cannot mistake the list for more work to
    grade. Reasons stay service keys — the Mentor is a black box here and its
    prompts are not touched; the human wording lives on the portal. A name is
    the student's to choose, so it is shown as Stage 2's hint shows one
    (``security/text_screen.py::shown_source``) and adds no line to the block.

    For the models that review the work only: the safety check never reads it
    (:attr:`DoorReading.safety_text`), and it stays the LAST thing in the text
    so that one ``removesuffix`` takes it off again.
    """
    from course_supporter.security.text_screen import shown_source

    if not entries:
        return ""
    lines = "\n".join(
        f"{shown_source(e.arcname)} · {e.reason.value} · {e.size}" for e in entries
    )
    return f"\n\n=== NOT OPENED ({len(entries)}) ===\n{lines}\n"
