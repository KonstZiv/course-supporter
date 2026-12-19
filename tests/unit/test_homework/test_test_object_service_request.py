"""Unit tests for ``TestObjectService.request_explanations``."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from course_supporter.homework.test_object import (
    PublishedBody,
    PublishedOption,
    PublishedQuestion,
)
from course_supporter.homework.test_object_service import TestObjectService


def _published_body(*explanations: str | None) -> dict[str, object]:
    questions = tuple(
        PublishedQuestion(
            number=str(index),
            text=f"Question {index}?",
            options=(
                PublishedOption(label="a", text="Yes", correct=True),
                PublishedOption(label="b", text="No", correct=False),
            ),
            explanation=explanation,
        )
        for index, explanation in enumerate(explanations, start=1)
    )
    return PublishedBody(questions=questions).to_jsonb()


def _make_service(
    explanations: tuple[str | None, ...],
) -> tuple[TestObjectService, AsyncMock, SimpleNamespace, SimpleNamespace]:
    version_id = uuid.uuid4()
    document_id = uuid.uuid4()
    published = SimpleNamespace(
        id=version_id,
        authored_document_id=document_id,
        content_digest="content-digest",
        answers_digest="answers-digest",
        body=_published_body(*explanations),
    )
    document = SimpleNamespace(id=document_id)

    service = TestObjectService(MagicMock(), MagicMock())
    service._repo = MagicMock()
    service._repo.get_version = AsyncMock(return_value=published)
    references = AsyncMock()
    service._references = references
    service._require_test_object = AsyncMock(return_value=document)  # type: ignore[method-assign]
    return service, references, published, document


async def test_skips_order_explanations_when_author_explained_every_question() -> None:
    service, references, published, _ = _make_service(("First.", "Second."))

    await service.request_explanations(published.id, "eng")

    references.order_explanations.assert_not_called()


async def test_orders_explanations_when_a_question_has_no_explanation() -> None:
    service, references, published, document = _make_service(("First.", None))

    await service.request_explanations(published.id, "eng")

    references.order_explanations.assert_awaited_once_with(
        document,
        content_digest="content-digest",
        answers_digest="answers-digest",
        language="eng",
        retry_failed=False,
    )


async def test_orders_explanations_when_a_question_has_blank_explanation() -> None:
    service, references, published, document = _make_service(("First.", "   \t\n "))

    await service.request_explanations(published.id, "eng")

    references.order_explanations.assert_awaited_once_with(
        document,
        content_digest="content-digest",
        answers_digest="answers-digest",
        language="eng",
        retry_failed=False,
    )


async def test_orders_explanations_when_the_test_has_no_questions() -> None:
    service, references, published, document = _make_service(())

    await service.request_explanations(published.id, "eng")

    references.order_explanations.assert_awaited_once_with(
        document,
        content_digest="content-digest",
        answers_digest="answers-digest",
        language="eng",
        retry_failed=False,
    )
