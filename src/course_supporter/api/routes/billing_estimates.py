"""Prices before an action (BIL-E, part B): the estimate routes.

Routes
------
- ``POST /portal/tasks/{authored_document_id}/estimate`` — a student's
  session: the price of a review of this task, without a file (``typical``)
  or with the file about to be sent (``file``; read by the doors, never
  stored, no submission is made).
- ``POST /nodes/{node_id}/documents/estimate`` — an author (the tenant's key,
  scope ``prep``): the price of processing a material of the node, from its
  features as the client knows them (kind, duration, slides, text size).
- ``POST /nodes/{node_id}/summary/estimate`` — an author (scope ``prep``,
  their own node): the price of regenerating the section descriptions of the
  node's subtree (the Methodist, ``POST /nodes/{node_id}/summary/generate``) —
  the author's processing, priced on the job's own factors by the function
  the job reserves on; the same body as the generate route. Every summary
  fresh: ``price_units`` 0, ``unpriced_reason`` ``nothing_to_do``.
- ``POST /documents/{document_id}/reference/estimate`` — an author (scope
  ``prep``): the price of the explanations of a test's key.

They are reads: nothing is stored and no account is created (BIL-E3) — a
payer without one reads as an empty account.

Each answers with the price in units, what is available, whether it is
enough and how much is missing, and whether charging is on
(:mod:`course_supporter.billing.quotes`). An author's action that cannot be
priced (BIL-E3) answers ``price_units`` and ``missing_units`` null, ``enough``
true, and why: ``unpriced_reason`` ``missing_features`` — the body lacks a
feature the kind of material needs (``missing_features`` names the fields) —
or ``estimate_failed``. The action is not refused in advance: its start checks
the threshold on its real features. Two actions have a price of 0 for a reason,
``price_units`` 0 and ``unpriced_reason`` ``nothing_to_do``: a regeneration of
node summaries that would call no model, and adding a data file, which is never
processed. The refusal of a
submission for want of units is 402 ``{"detail": {"code":
"insufficient_units", "details": {price_units, available_units,
missing_units}}}``
(:func:`course_supporter.billing.quotes.require_enough`); of one whose price
has grown since it was shown — 409 ``price_changed``
(:func:`course_supporter.billing.quotes.accepted_price`).

A student's review the author pays for under a rule carries no numbers
(``price_units``, ``available_units``, ``missing_units`` null, ``enough``
true). A review whose price could not be estimated answers 200 with
``basis: "ceiling"`` and ``price_units`` = N, the most it can cost (BIL-E2,
4a); only a file the doors refuse is 422.
"""

from __future__ import annotations

import asyncio
import gc
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Annotated, Any, BinaryIO, Final, Literal

import structlog
from fastapi import APIRouter, Depends, File, Form, HTTPException, Path, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from course_supporter.api.deps import get_current_student, get_session
from course_supporter.api.routes._portal_shared import portal_not_opened
from course_supporter.api.routes.portal_submissions import _answerable_task
from course_supporter.api.schemas import (
    NodeSummaryGenerateRequest,
    OptionalLanguageForm,
)
from course_supporter.auth.context import StudentContext, TenantContext
from course_supporter.auth.scopes import require_scope
from course_supporter.billing import charging
from course_supporter.billing.estimates import (
    key_explanation_task_chars,
    node_summary_e_usd,
    preparation_e_usd,
    processing_e_usd,
)
from course_supporter.billing.kinds import ActionKind
from course_supporter.billing.quotes import (
    Quote,
    SentArchive,
    author_price_quote,
    author_quote,
    review_quote,
)
from course_supporter.cost_estimate.actions import REQUIRED_FACTORS, MaterialFactors
from course_supporter.cost_estimate.node_summary import read_node_summary_factors
from course_supporter.homework.reference_key import AnswerKey
from course_supporter.homework.reference_service import ReadOnlyQueue
from course_supporter.homework.submission_core import (
    max_upload_bytes_for,
    validate_homework_file,
)
from course_supporter.homework.task_context import load_task_source_text
from course_supporter.homework.test_object import (
    DraftBody,
    published_form,
    render_for_prompt,
)
from course_supporter.homework.test_object_service import TestObjectService
from course_supporter.models.source import AssignmentType, SourceType
from course_supporter.reference_kinds import ReferenceKind
from course_supporter.security.stage1 import archive_kind_for_filename
from course_supporter.storage.orm import (
    AuthoredDocument,
    CourseNode,
    HomeworkSubmission,
    ProjectBase,
)
from course_supporter.storage.project_base_repository import ProjectBaseRepository
from course_supporter.storage.task_reference_repository import TaskReferenceRepository
from course_supporter.storage.test_object_repository import TestObjectRepository

logger = structlog.get_logger(__name__)

router = APIRouter(tags=["billing"])

SessionDep = Annotated[AsyncSession, Depends(get_session)]
StudentDep = Annotated[StudentContext, Depends(get_current_student)]
PrepDep = Annotated[TenantContext, Depends(require_scope("prep"))]

_NOT_FOUND = "Not found."

UnpricedReason = Literal["missing_features", "estimate_failed", "nothing_to_do"]


class AuthorEstimateResponse(BaseModel):
    """The price of an author's action and whether it may start now."""

    price_units: int | None = Field(
        description="P: the price shown, in units; null when it cannot be "
        "priced (unpriced_reason says why)."
    )
    available_units: int | None = Field(
        description="What the paying account can spend now."
    )
    enough: bool = Field(
        description="May the action start now: available >= P, or no threshold "
        "applies (credit allowed), or charging is off. True when there is no "
        "price: the start checks the threshold on the material's real features."
    )
    missing_units: int | None = Field(
        description="P - available when not enough; null when there is no price."
    )
    charging_enabled: bool = Field(
        description="Charging applies to the payer of the action (every payer, "
        "or a marked one): while false nothing is refused."
    )
    unpriced_reason: UnpricedReason | None = Field(
        default=None,
        description="Why there is no price: missing_features — the body lacks a "
        "feature this kind of material needs (listed in missing_features); "
        "estimate_failed — the estimate itself failed. Or why the price is 0: "
        "nothing_to_do — the action would call no model (every node summary "
        "of the scope is fresh, or the material is a data file), nothing is "
        "reserved or charged. Null when priced.",
    )
    missing_features: list[str] | None = Field(
        default=None,
        description="The body's fields the kind needs and lacks, by their names "
        "in the request (duration_sec, slides, text_chars, files); null unless "
        "unpriced_reason is missing_features.",
    )


class ReviewEstimateResponse(BaseModel):
    """The price of a student's review; the author's numbers never shown."""

    price_units: int | None = Field(
        description="P: the price shown, in units; at basis ceiling, N — the "
        "most the review can cost (the fact is charged). Null when the author "
        "pays."
    )
    available_units: int | None = Field(
        description="The student's available units; null when the author pays."
    )
    enough: bool = Field(
        description="May the submission be sent now: available >= P (N at the "
        "ceiling), or the author pays (always — whether the review starts is "
        "decided when it runs), or charging is off."
    )
    missing_units: int | None = Field(
        description="P - available when not enough; null when the author pays."
    )
    charging_enabled: bool = Field(
        description="Charging applies to the review's payer (every payer, or a "
        "marked one) AND the task's path is not in its test mode."
    )
    basis: Literal["typical", "file", "ceiling"] = Field(
        description="typical: this task's usual size; file: the file sent; "
        "ceiling: the price could not be estimated — price_units is the most "
        "the review can cost."
    )
    paid_by: Literal["self", "author"] = Field(
        description="self: the student; author: the author under a payment rule."
    )


class ProcessingEstimateRequest(BaseModel):
    """What the client knows of a material before it is processed.

    The features a kind needs to be priced: audio and video — ``duration_sec``;
    presentation — ``slides`` and ``text_chars``; text and web —
    ``text_chars``; code — ``files`` and ``text_chars``
    (``cost_estimate.actions.REQUIRED_FACTORS``). A data file (``data``) is not
    processed and needs none: its price is 0.
    """

    kind: Literal["text", "web", "code", "audio", "video", "presentation", "data"]
    duration_sec: float | None = Field(default=None, ge=0)
    slides: int | None = Field(default=None, ge=0)
    text_chars: int | None = Field(default=None, ge=0)
    files: int | None = Field(default=None, ge=0)


def _review_response(quote: Quote) -> ReviewEstimateResponse:
    assert quote.basis is not None and quote.paid_by is not None
    return ReviewEstimateResponse(
        price_units=quote.price_units,
        available_units=quote.available_units,
        enough=quote.enough,
        missing_units=quote.missing_units,
        basis=quote.basis,
        paid_by=quote.paid_by,
        charging_enabled=quote.charging_enabled,
    )


def _author_response(
    quote: Quote, missing: list[str] | None = None, *, nothing_to_do: bool = False
) -> AuthorEstimateResponse:
    """The answer; without a price, why — the missing features, else a failure;
    at a price of 0 for want of work, ``nothing_to_do``."""
    reason: UnpricedReason | None = None
    if nothing_to_do:
        reason = "nothing_to_do"
    elif quote.price_units is None:
        reason = "missing_features" if missing else "estimate_failed"
    return AuthorEstimateResponse(
        price_units=quote.price_units,
        available_units=quote.available_units,
        enough=quote.enough,
        missing_units=quote.missing_units,
        charging_enabled=quote.charging_enabled,
        unpriced_reason=reason,
        missing_features=missing if reason == "missing_features" else None,
    )


def _missing_features(body: ProcessingEstimateRequest) -> list[str]:
    """The body's fields the kind of material needs and lacks, in its names."""
    return [name for name in REQUIRED_FACTORS[body.kind] if getattr(body, name) is None]


async def read_for_quote(
    session: AsyncSession,
    task: AuthoredDocument,
    student_id: uuid.UUID,
    *,
    filename: str,
    data: bytes,
    response_language: str | None = None,
) -> Any:
    """The doors' reading of a file about to be sent, as the path will read it.

    In the languages the path will read it in, the one the form names among
    them (``response_language``): a text in an old encoding is read only in its
    own language, and a price read without it refused a work the path takes.

    Only a file-answered type that is not a project is read (a test is answered
    with its answers; a project is priced by its table of contents, never
    unpacked — :func:`_project_for_quote`). Raises
    :class:`~course_supporter.security.exceptions.SecurityRejectedError` when
    the doors would refuse the file.
    """
    from course_supporter.homework.path_runner import door_languages, read_text_work

    if task.task_type in (AssignmentType.TEST.value, AssignmentType.PROJECT.value):
        return None
    probe = HomeworkSubmission(
        student_id=student_id,
        authored_document_id=task.id,
        response_language=response_language,
    )
    languages = await door_languages(session, probe)
    # On the loop, not in a thread: a PDF is read by PyMuPDF, which must not run
    # in two threads at once, and the slide cap in ``documents.py`` runs it here.
    return read_text_work(
        filename=filename, file_bytes=data, languages=languages.verify, note_flags=()
    )


@dataclass(frozen=True, slots=True)
class FileForQuote:
    """A file about to be sent, as the price reads it."""

    reading: Any | None
    """The doors' reading (:func:`read_for_quote`); ``None`` — not read."""
    error: str | None = None
    """The class of the error that broke the reading: the price falls to the
    ceiling (BIL-E2, 4a)."""
    archive: SentArchive | None = None
    """A project, never unpacked (:func:`_project_for_quote`)."""


_LISTING_SWITCH_SECONDS: Final = 0.0005
"""How long the thread of a listing keeps the interpreter before it offers it.

Python's own 5 ms is what the event loop waits after every read of a socket, and
twenty uploads are thousands of reads.
"""

_listing_executor = ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="project-listing"
)
"""One archive is listed at a time in a process; the rest wait their turn.

A listing is Python code from end to end and never leaves the interpreter to
others: several at once finish no sooner, and the event loop, with every other
route on it, waits for seconds.
"""


def _listed_chars(file: BinaryIO, base: ProjectBase | None) -> int:
    """``listed_project_chars`` in the thread of :data:`_listing_executor`.

    Garbage collection waits meanwhile: an object for every entry brings on a
    full one, a third of a second in which nothing else runs, and a listing
    leaves no garbage for it. Both settings are the process's: this one thread
    sets them and puts them back.
    """
    from course_supporter.homework.project_submission import listed_project_chars

    usual = sys.getswitchinterval()
    sys.setswitchinterval(_LISTING_SWITCH_SECONDS)
    gc.disable()
    try:
        return listed_project_chars(
            file,
            base_manifest=None if base is None else base.manifest,
            base_version=None if base is None else base.version,
        )
    finally:
        gc.enable()
        sys.setswitchinterval(usual)


async def _project_for_quote(
    session: AsyncSession, file: UploadFile, base_id: uuid.UUID | None
) -> SentArchive:
    """A project as its price knows it: its bytes, its base, its size.

    ``base_id`` — the version of the base it is sent on. The hash and the
    table of contents are read in a thread, by pieces: an archive may hold
    100 MB. The callers have only read so far: their transaction ends before
    that, so archives being read or waiting hold no database connections.

    Whatever stops the listing leaves the size unknown, with one WARNING
    ``billing_quote_project_not_listed`` that names the kind of the archive and
    the class of the error, never a file. The price is then made of the worst
    that may be (the owner, 2026-12-31): the project counts as all a review can
    read, and the student is charged what theirs has cost. A tar.gz always ends
    so: only a zip has its names and sizes in one place. The kind is the one
    the run opens it as, by the name: a zip hidden in a tar.gz is not listed.
    """
    from course_supporter.homework.text_budget import project_context_budget_chars

    repo = ProjectBaseRepository(session)
    base = None if base_id is None else await repo.get_by_id(base_id)
    await session.commit()  # frees the connection for the reading below
    file_hash = await asyncio.to_thread(SentArchive.hash_of, file.file)
    kind = archive_kind_for_filename(file.filename or "")
    chars = project_context_budget_chars()
    try:
        if kind != "zip":
            raise ValueError("no table of contents")
        chars = await asyncio.get_running_loop().run_in_executor(
            _listing_executor, _listed_chars, file.file, base
        )
    except Exception as exc:
        logger.warning(
            "billing_quote_project_not_listed", kind=kind, error=type(exc).__name__
        )
    return SentArchive(file_hash, kind, base_id, chars)


async def file_for_quote(
    session: AsyncSession,
    task: AuthoredDocument,
    student_id: uuid.UUID,
    file: UploadFile,
    *,
    base_id: uuid.UUID | None = None,
    response_language: str | None = None,
) -> FileForQuote:
    """:func:`read_for_quote`, any failure but the doors' own kept as an error.

    ``file`` is left at its beginning, for the submission that reads it next.
    A project is not read whole: :func:`_project_for_quote`, on ``base_id``;
    there only the archive's own failure makes a price, the database's is raised.

    Raises :class:`~course_supporter.security.exceptions.SecurityRejectedError`
    when the doors refuse the file — the file's problem, not the price's. The
    reads run in a savepoint, so a failed one leaves the session usable.
    """
    from course_supporter.security.exceptions import SecurityRejectedError

    if task.task_type == AssignmentType.PROJECT.value:
        archive = await _project_for_quote(session, file, base_id)
        await file.seek(0)
        return FileForQuote(None, archive=archive)
    data = await file.read()
    await file.seek(0)
    try:
        async with session.begin_nested():
            reading = await read_for_quote(
                session,
                task,
                student_id,
                filename=file.filename or "work",
                data=data,
                response_language=response_language,
            )
    except SecurityRejectedError:
        raise
    except Exception as exc:
        return FileForQuote(None, type(exc).__name__)
    return FileForQuote(reading)


@router.post(
    "/portal/tasks/{authored_document_id}/estimate",
    response_model=ReviewEstimateResponse,
)
async def estimate_portal_review(
    student: StudentDep,
    session: SessionDep,
    authored_document_id: Annotated[
        uuid.UUID, Path(description="The task (AuthoredDocument) to be answered.")
    ],
    file: Annotated[
        UploadFile | None,
        File(description="The file about to be sent; omitted — the typical price."),
    ] = None,
    response_language: Annotated[
        OptionalLanguageForm,
        Form(
            description="Language of the review the student is about to ask for, "
            "as on the submission: ISO 639-1 or 639-3. The same work again is "
            "free only in the language of its earlier review (V-6), so the price "
            "depends on it. If omitted: the student's stored preference, then "
            "the course language — as for the submission.",
        ),
    ] = None,
) -> ReviewEstimateResponse:
    """The price of a review of this task before it is sent; nothing is stored.

    The access gates of a submission (one 404), then readiness: a task being
    processed or failed is 409, as a submission to it is. A file of a forbidden
    extension or above the size cap of the task's type is the submission's own
    422 (``validate_homework_file``), its content never read. A file the doors
    refuse is 422 with the doors' reason, as the submission would be, and with
    the files the refusal is about (``not_opened``), as the stored attempt
    names them. The price is the one the submission's gate asks for, with the
    language of the form (``response_language``) the same way; a project is
    priced on the active version of its base, the one the page hands out.
    """
    from course_supporter.security.exceptions import SecurityRejectedError

    task = await _answerable_task(session, student, authored_document_id)
    sent = FileForQuote(None)
    if file is not None:
        # The gate of the submission, before the file is in memory: nginx lets
        # through far more than either cap.
        validate_homework_file(
            file, max_upload_bytes=max_upload_bytes_for(task.task_type)
        )
        base = (
            await ProjectBaseRepository(session).get_latest_ready(task.id)
            if task.task_type == AssignmentType.PROJECT.value
            else None
        )
        try:
            sent = await file_for_quote(
                session,
                task,
                student.student_id,
                file,
                base_id=base.id if base is not None else None,
                response_language=response_language,
            )
        except SecurityRejectedError as exc:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": exc.category.value,
                    "details": str(exc),
                    "not_opened": [
                        shown.model_dump()
                        for shown in portal_not_opened(
                            [entry.model_dump(mode="json") for entry in exc.not_opened]
                        )
                    ],
                },
            ) from exc
    quote = await review_quote(
        session,
        task=task,
        tenant_id=student.tenant_id,
        student_id=student.student_id,
        reading=sent.reading,
        archive=sent.archive,
        read_error=sent.error,
        response_language=response_language,
    )
    if file is not None and quote.basis == "typical":
        # A file the price does not read (a test's answers): it was still sent,
        # so the basis says so.
        quote = replace(quote, basis="file")
    return _review_response(quote)


async def _course_root_of_node(
    session: AsyncSession, tenant_id: uuid.UUID, node_id: uuid.UUID
) -> uuid.UUID:
    node = await session.get(CourseNode, node_id)
    if node is None or node.tenant_id != tenant_id or node.deleted_at is not None:
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    from course_supporter.storage.course_node_repository import CourseNodeRepository

    root = await CourseNodeRepository(session).get_root_for(node_id)
    return root.id if root is not None else node_id


@router.post(
    "/nodes/{node_id}/documents/estimate",
    response_model=AuthorEstimateResponse,
)
async def estimate_processing(
    tenant: PrepDep,
    session: SessionDep,
    node_id: uuid.UUID,
    body: ProcessingEstimateRequest,
) -> AuthorEstimateResponse:
    """The price of processing a material of this node, from its features.

    Priced by the estimate's own function (``estimate_processing``) on what the
    client sends; the real price is fixed in the worker, when the material is
    read. A body without a feature the kind needs is not priced:
    ``unpriced_reason`` ``missing_features`` names the fields (BIL-E3). A data
    file is not processed: price 0, ``unpriced_reason`` ``nothing_to_do``.
    """
    root_id = await _course_root_of_node(session, tenant.tenant_id, node_id)
    if body.kind == "data":
        free = await author_quote(
            session,
            action_kind=ActionKind.PROCESSING,
            tenant_id=tenant.tenant_id,
            course_node_id=root_id,
            e_usd=Decimal(0),
        )
        return _author_response(free, nothing_to_do=True)
    missing = _missing_features(body)
    factors = MaterialFactors(
        duration_sec=body.duration_sec,
        slides=body.slides,
        files=body.files,
        text_chars=body.text_chars,
        safety_chars=body.text_chars,
    )
    quote = await author_quote(
        session,
        action_kind=ActionKind.PROCESSING,
        tenant_id=tenant.tenant_id,
        course_node_id=root_id,
        e_usd=None if missing else processing_e_usd(kind=body.kind, factors=factors),
    )
    return _author_response(quote, missing)


@router.post(
    "/nodes/{node_id}/summary/estimate",
    response_model=AuthorEstimateResponse,
)
async def estimate_node_summary_regeneration(
    tenant: PrepDep,
    session: SessionDep,
    node_id: uuid.UUID,
    body: NodeSummaryGenerateRequest,
) -> AuthorEstimateResponse:
    """The price of regenerating the section descriptions under this node.

    The author's processing (the Methodist's job,
    ``POST /nodes/{node_id}/summary/generate``): priced on the job's own
    factors — the scope and the freshness read by
    :func:`~course_supporter.cost_estimate.node_summary.read_node_summary_factors`
    — by the function the job reserves on
    (:func:`~course_supporter.billing.estimates.node_summary_e_usd`), so the
    price shown is the E reserved. The body is the generate route's; ``force``
    does not change the price (the run's scope is the node's subtree either
    way) and this route never answers its 422. Every summary fresh: price 0,
    ``unpriced_reason`` ``nothing_to_do``. Writes nothing.
    """
    del body  # the generate route's body; ``force`` is no factor of the price
    root_id = await _course_root_of_node(session, tenant.tenant_id, node_id)
    factors = await read_node_summary_factors(session, node_id)
    quote = await author_quote(
        session,
        action_kind=ActionKind.PROCESSING,
        tenant_id=tenant.tenant_id,
        course_node_id=root_id,
        e_usd=node_summary_e_usd(factors),
    )
    return _author_response(quote, nothing_to_do=not factors.calls_model)


@router.post(
    "/documents/{document_id}/reference/estimate",
    response_model=AuthorEstimateResponse,
)
async def estimate_key_explanation(
    tenant: PrepDep,
    session: SessionDep,
    document_id: uuid.UUID,
) -> AuthorEstimateResponse:
    """The price of the explanations of this test's key, asked by the author.

    Priced on what the worker will show the model for the version the author
    asks for now (:func:`_key_explanation_input`), by the worker's own rule
    (:func:`~course_supporter.billing.estimates.key_explanation_task_chars`):
    the E of the price is the E the worker reserves for. The price is no more
    than can be charged (:func:`~.charging.key_explanation_price`), and the
    start needs the same.
    """
    task = await session.get(AuthoredDocument, document_id)
    if task is None or task.deleted_at is not None:
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    root_id = await _course_root_of_node(session, tenant.tenant_id, task.course_node_id)
    text, answers = await _key_explanation_input(session, task)
    e_usd = preparation_e_usd(
        kind="key_explanation",
        task_chars=key_explanation_task_chars(text, answers),
    )
    quote = await author_price_quote(
        session,
        action_kind=ActionKind.TASK_PREPARATION,
        tenant_id=tenant.tenant_id,
        course_node_id=root_id,
        price_units=None if e_usd is None else charging.key_explanation_price(e_usd),
    )
    return _author_response(quote)


async def _key_explanation_input(
    session: AsyncSession, task: AuthoredDocument
) -> tuple[str, AnswerKey]:
    """The text and the key the explanations asked for now would be written from.

    As the worker reads them (``workers/key_explain.py``, steps 2 and 4):

    * a test written in the system — its draft, lettered in the course's
      language. A check and a publication both ask by the axes of exactly that
      (``TestObjectService.check`` / ``publish``), and every body the worker
      finds by those axes has the same text and the same key.
    * any other test — its source text and the author's key in force; without
      a key yet, the text alone (an empty key).
    """
    if task.source_type == SourceType.TEST_OBJECT.value:
        draft = await TestObjectRepository(session).get_draft(task.id)
        if draft is None:
            msg = f"test {task.id} has no draft; a test is created with one"
            raise RuntimeError(msg)
        language = await TestObjectService(session, ReadOnlyQueue()).course_language(
            task.course_root_id
        )
        body = published_form(DraftBody.from_jsonb(draft.body), language)
        return render_for_prompt(body), body.answer_key()
    override = await TaskReferenceRepository(session).get_override(
        task.id, ReferenceKind.TEST_KEY
    )
    answers: AnswerKey = override.answers if override is not None else {}
    return await load_task_source_text(session, task.id), answers
