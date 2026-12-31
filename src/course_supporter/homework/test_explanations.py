"""The explanations of a published test, language by language, for its author.

The model writes them at the author's expense, so only the author orders them,
seeing the price (the owner, 30.12); a student's submission orders none. A
check and a publication write the course language's
(:mod:`course_supporter.homework.test_object_service`); the other languages of
the portal are ordered here, and so is a course language that failed, without a
new publication.

:meth:`TestExplanations.read` tells the state of every language of the version
in force and the price of an order. :meth:`TestExplanations.order` orders one.
The money is the rule of the criteria button (M-67), by the same functions: the
threshold is the price read, a price above the one shown starts nothing, and no
more than the price of the press is charged, whenever the work starts — the job
carries it (``enqueue_key_explanation``).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

import structlog
from arq.connections import ArqRedis
from sqlalchemy.ext.asyncio import AsyncSession

from course_supporter.billing import charging
from course_supporter.billing.estimates import (
    key_explanation_task_chars,
    preparation_e_usd,
)
from course_supporter.billing.kinds import ActionKind
from course_supporter.billing.quotes import (
    Quote,
    author_price_quote,
    require_enough,
)
from course_supporter.homework.criteria_edit_service import _require_price_shown
from course_supporter.homework.explanation_queue import ArqExplanationQueue
from course_supporter.homework.reference_service import (
    FailureCode,
    GenerationInProgressError,
    ReadOnlyQueue,
    ReferenceService,
    failure_code_of,
)
from course_supporter.homework.test_object import PublishedBody, render_for_prompt
from course_supporter.homework.test_scoring import explanation_present
from course_supporter.jobs.job_type import JOB_SUBJECT_TYPE, JobType
from course_supporter.reference_kinds import ReferenceState
from course_supporter.storage.job_repository import JobRepository
from course_supporter.storage.orm import AuthoredDocument, TaskReference, TestVersion
from course_supporter.storage.test_object_repository import TestObjectRepository

logger = structlog.get_logger(__name__)

EXPLANATION_LANGUAGES: Final = ("ukr", "eng")
"""The languages an author may order explanations in, beside the version's own.

The languages of the portal's pages (operator 2026-12-28), in the order they
are read. A new portal language is added here; all languages are debt
DD-BIL-TEST-LANGS.
"""


class ExplanationStatus(StrEnum):
    """How far the explanations in one language got."""

    NONE = "none"
    IN_PROGRESS = "in_progress"
    READY = "ready"
    FAILED = "failed"
    """The writing gave up, or nothing is left to finish it; ordered again."""


class OrderRefusalCode(StrEnum):
    """Why explanations could not be ordered."""

    TEST_NOT_PUBLISHED = "TEST_NOT_PUBLISHED"
    EXPLANATION_LANGUAGE_NOT_OFFERED = "EXPLANATION_LANGUAGE_NOT_OFFERED"
    EXPLANATIONS_NOT_NEEDED = "EXPLANATIONS_NOT_NEEDED"


class OrderRefusedError(Exception):
    """An order that makes no sense for this test (422)."""

    def __init__(self, code: OrderRefusalCode, details: str) -> None:
        super().__init__(f"{code.value}: {details}")
        self.code = code
        self.details = details


@dataclass(frozen=True, slots=True)
class LanguageExplanations:
    """The explanations in one language; ``price_units`` — of ordering them now."""

    language: str
    course_language: bool
    status: ExplanationStatus
    failure_code: FailureCode | None
    price_units: int | None


@dataclass(frozen=True, slots=True)
class ExplanationsReading:
    """What the author reads; ``version`` is None before the first publication."""

    version: int | None
    explained_by_author: bool
    languages: tuple[LanguageExplanations, ...]
    charging_enabled: bool
    available_units: int | None


_ORDERED: Final = frozenset({ExplanationStatus.IN_PROGRESS, ExplanationStatus.READY})
"""The states an order leaves as they are."""


class TestExplanations:
    """Read and order the explanations of one tenant's published tests."""

    __test__ = False  # a service, not a pytest class, whatever its name says

    def __init__(self, session: AsyncSession, tenant_id: uuid.UUID) -> None:
        self._session = session
        self._tenant_id = tenant_id
        self._references = ReferenceService(session, ReadOnlyQueue())

    async def read(self, document: AuthoredDocument) -> ExplanationsReading:
        """Every language of the version in force; writes and orders nothing."""
        published = await self._in_force(document)
        by_author, price = False, None
        languages: list[LanguageExplanations] = []
        if published is not None:
            body = PublishedBody.from_jsonb(published.body)
            by_author = _explained_by_author(body)
            price = None if by_author else _price_units(body)
            for language in _languages(published):
                found = await self._found(document, published, language)
                status = await self._status(found)
                failed = status is ExplanationStatus.FAILED
                reason = found.failure_reason if found and failed else None
                languages.append(
                    LanguageExplanations(
                        language=language,
                        course_language=language == published.language,
                        status=status,
                        failure_code=failure_code_of(reason),
                        price_units=None if status in _ORDERED else price,
                    )
                )
        quote = await self._quote(document, price)
        return ExplanationsReading(
            version=published.version if published else None,
            explained_by_author=by_author,
            languages=tuple(languages),
            charging_enabled=quote.charging_enabled,
            available_units=quote.available_units if quote.charging_enabled else None,
        )

    async def order(
        self,
        document: AuthoredDocument,
        language: str,
        *,
        shown_price_units: int | None,
        redis: ArqRedis,
    ) -> ExplanationStatus:
        """Have the explanations written in ``language``, unless they are already.

        Returns:
            ``READY`` — they are there and nothing was started; ``IN_PROGRESS``
            — they are being written, by this order or an earlier one.

        Raises:
            OrderRefusedError: there is nothing to order.
            GenerationInProgressError: another job of the test is in flight.
            UnitsRefusedError: the author cannot cover the price.
            PriceChangedError: the price is above the one shown, or unknown.

        Every refusal comes before the first write; the order and its job are
        committed together.
        """
        published = await self._in_force(document)
        if published is None:
            raise OrderRefusedError(
                OrderRefusalCode.TEST_NOT_PUBLISHED,
                "explanations are written for the published version; publish the test",
            )
        if language not in (offered := _languages(published)):
            raise OrderRefusedError(
                OrderRefusalCode.EXPLANATION_LANGUAGE_NOT_OFFERED,
                f"explanations of this test are written in: {', '.join(offered)}",
            )
        body = PublishedBody.from_jsonb(published.body)
        if _explained_by_author(body):
            raise OrderRefusedError(
                OrderRefusalCode.EXPLANATIONS_NOT_NEEDED,
                "the author explained every question, and students read those words",
            )
        status = await self._status(await self._found(document, published, language))
        if status in _ORDERED:
            return status
        try:
            await self._start(
                document, published, body, language, shown_price_units, redis
            )
        except GenerationInProgressError:
            # The job in the way may be this very order's, from another tab.
            await self._session.rollback()
            await self._session.refresh(document)
            await self._session.refresh(published)
            found = await self._found(document, published, language)
            if (status := await self._status(found)) in _ORDERED:
                return status
            raise
        return ExplanationStatus.IN_PROGRESS

    async def _start(
        self,
        document: AuthoredDocument,
        published: TestVersion,
        body: PublishedBody,
        language: str,
        shown_price_units: int | None,
        redis: ArqRedis,
    ) -> None:
        price = _price_units(body)
        queue = ArqExplanationQueue(
            redis=redis,
            session=self._session,
            tenant_id=self._tenant_id,
            price_units=price,
        )
        if await queue.in_flight(authored_document_id=document.id):
            raise GenerationInProgressError(document.id)
        quote = await self._quote(document, price)
        require_enough(quote, "the explanations cannot be written")
        _require_price_shown(quote, shown_price_units)
        ordered = await ReferenceService(self._session, queue).order_explanations(
            document,
            content_digest=published.content_digest,
            answers_digest=published.answers_digest,
            language=language,
        )
        if await self._status(ordered) not in _ORDERED:
            # Another job got in after the check above, so a stuck version was
            # taken for one being written and left as it is.
            raise GenerationInProgressError(document.id)
        await self._session.commit()
        logger.info(
            "test_explanations_ordered",
            document_id=str(document.id),
            version=published.version,
            language=language,
            price_units=price,
        )

    async def _in_force(self, document: AuthoredDocument) -> TestVersion | None:
        return await TestObjectRepository(self._session).latest_version(document.id)

    async def _found(
        self, document: AuthoredDocument, published: TestVersion, language: str
    ) -> TaskReference | None:
        return await self._references.explanation_version(
            document,
            content_digest=published.content_digest,
            answers_digest=published.answers_digest,
            language=language,
        )

    async def _status(self, found: TaskReference | None) -> ExplanationStatus:
        """``pending`` is in progress only while its own job is there."""
        if found is None:
            return ExplanationStatus.NONE
        if found.state == ReferenceState.PENDING.value:
            job = await JobRepository(self._session).get_inflight_job_for_subject(
                JOB_SUBJECT_TYPE[JobType.KEY_EXPLANATION], found.authored_document_id
            )
            asked = (job.input_params if job is not None else None) or {}
            if asked.get("reference_id") == str(found.id):
                return ExplanationStatus.IN_PROGRESS
            # The work writes its version before its job ends: look again, so
            # one that ended between the two reads is not taken for a stuck one.
            await self._session.refresh(found)
        if found.state == ReferenceState.READY.value:
            return ExplanationStatus.READY
        return ExplanationStatus.FAILED

    async def _quote(self, document: AuthoredDocument, price: int | None) -> Quote:
        return await author_price_quote(
            self._session,
            action_kind=ActionKind.TASK_PREPARATION,
            tenant_id=self._tenant_id,
            course_node_id=document.course_root_id,
            price_units=price,
        )


def _languages(published: TestVersion) -> tuple[str, ...]:
    """The languages offered for a version: its own first, then the portal's."""
    own = published.language
    return (own, *(code for code in EXPLANATION_LANGUAGES if code != own))


def _price_units(body: PublishedBody) -> int | None:
    """P of one writing, priced on what the work will read; None — not priced."""
    e_usd = preparation_e_usd(
        kind="key_explanation",
        task_chars=key_explanation_task_chars(
            render_for_prompt(body), body.answer_key()
        ),
    )
    return None if e_usd is None else charging.price_of(e_usd)


def _explained_by_author(body: PublishedBody) -> bool:
    """Whether the review will never need the model's words: the author wrote
    every explanation (``test_scoring.choose_explanation``)."""
    return all(explanation_present(one.explanation) for one in body.questions)
