"""Register rows of a model with a time-of-day tariff, for the billing tests.

The DeepSeek models are the catalog's only ones with such a tariff: peak
01:00-04:00 and 06:00-10:00 UTC, Monday to Friday, at twice the off-peak price;
the Chinese public holidays are off-peak whole. A row is priced here by the
production pricer at the instant it was sent, or a row a double wrote is moved
to a window.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Final

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.call_outcome import CallOutcome, RequestKind
from course_supporter.cost_estimate.shadow import load_catalog
from course_supporter.cost_kinds import TariffWindow
from course_supporter.llm.pricing import TokenUsage, price_token_call
from course_supporter.service_logging import _persist, job_scope
from course_supporter.storage.orm import ExternalServiceCall

DEEPSEEK: Final = "deepseek-v4-pro"

MOMENTS: Final = {
    "midnight": datetime(2026, 11, 3, 0, 0, tzinfo=UTC),
    "peak_morning": datetime(2026, 11, 3, 7, 0, tzinfo=UTC),
    "saturday": datetime(2026, 11, 7, 7, 0, tzinfo=UTC),
    "chinese_holiday": datetime(2027, 1, 1, 7, 0, tzinfo=UTC),
}
"""The same action at these four: the payer pays the same."""


async def sent_at(
    session_factory: async_sessionmaker[AsyncSession],
    job_id: uuid.UUID,
    at: datetime,
    *,
    action: str,
    model_id: str = DEEPSEEK,
    tokens_in: int = 10_000,
    tokens_out: int = 5_000,
) -> Decimal:
    """One paid call of the job sent at ``at``, priced as the router prices it.

    Returns the row's ``cost_usd`` — what the provider bills for that hour.
    """
    catalog = load_catalog()
    model = catalog.models[model_id]
    priced = price_token_call(
        model,
        catalog_version=catalog.version,
        started_at=at,
        usage=TokenUsage(
            tokens_in=tokens_in, tokens_in_cached=0, tokens_out=tokens_out
        ),
        failure=None,
        input_estimate=None,
        output_estimate=None,
    )
    assert priced.cost_usd is not None
    with job_scope(job_id):
        written = await _persist(
            session_factory,
            action=action,
            strategy="default",
            provider=model.provider,
            model_id=model_id,
            unit_type="tokens",
            unit_in=tokens_in,
            unit_in_cached=0,
            unit_out=tokens_out,
            priced=priced,
            outcome=CallOutcome.SUCCESS,
            request_kind=RequestKind.FIRST,
        )
    assert written is not None
    return priced.cost_usd


async def move_to_window(
    session_factory: async_sessionmaker[AsyncSession],
    job_id: uuid.UUID,
    window: TariffWindow | None,
    *,
    model_id: str = DEEPSEEK,
) -> None:
    """The job's paid rows become calls of ``model_id`` priced in ``window``;
    their sums stay."""
    async with session_factory() as session:
        await session.execute(
            update(ExternalServiceCall)
            .where(
                ExternalServiceCall.job_id == job_id,
                ExternalServiceCall.unit_type.is_not(None),
            )
            .values(
                model_id=model_id,
                tariff_window=None if window is None else window.value,
            )
        )
        await session.commit()
