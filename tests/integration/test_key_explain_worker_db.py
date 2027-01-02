"""The generation job, end to end below the model (task 06, block G2).

Everything here is the real thing except the model: the ARQ task runs through
the L2 seam, the Job row is real, the version and the author's layer are real
rows, the register is the real table, and the funds port is either the shipped
implementation or a double that refuses. The ROUTER is the one double, because
the alternative is a paid call — and it writes the register row a real call
would have written, so the cost the body reads back is a real sum over real
rows.

Four of the five tests are about NOT spending: a key that moved, a port that
refuses, a model that answers badly. The fifth is the one that costs money, and
it checks that what the port is told afterwards equals what the register says.

Task 07 adds what a version keeps besides its explanations — the doubted
questions and the prompt that wrote them — and what the model reads: the
test's source text, not the stitched one. Those tests run the REAL router over
the real ladder and the real prompt, with a provider double in place of the
model, because the claims are about that chain: the ladder names prompt v2,
the router renders it and records it, the work stores it.

Task 07b adds a test written in the system. The model reads its published
version, rendered with that version's own letters, and its key is the
options the version marks — never an author's layer, which a written test
cannot have.

Task 07c adds a draft checked before it is published: when no publication
has the row's axes, the model reads the draft, lettered in the course's
language, while the draft still has those axes in that very language. A draft
changed since, a course whose language changed since, and axes that nothing
has all fail the row as a key that moved, without a call; a hidden test's work
ends obsolete at the seam, before the body runs.

Requires ``docker compose up -d``; run with ``--run-db``.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.agents.key_explainer import STAGE_NAME
from course_supporter.billing import charging, funds, ledger
from course_supporter.billing.accounts import get_or_create_author_account
from course_supporter.billing.kinds import MovementKind
from course_supporter.call_outcome import CallOutcome, FundsDecision, RequestKind
from course_supporter.cost_kinds import TariffWindow
from course_supporter.funds_port import (
    FUNDS_PORT_ACTION,
    FundsAnswer,
    FundsRefusalReason,
    SubmissionContext,
    SubmissionOutcome,
    VersionWorkContext,
)
from course_supporter.homework.reference_key import answers_digest
from course_supporter.homework.reference_service import (
    failure_code_of,
    funds_refused_reason,
)
from course_supporter.homework.task_text import stitch_task_text
from course_supporter.homework.test_object import (
    DraftBody,
    DraftOption,
    DraftQuestion,
    published_form,
    version_digests,
)
from course_supporter.jobs import JOB_SUBJECT_TYPE, JobType
from course_supporter.llm.error_categories import LadderExhaustedError
from course_supporter.llm.finish_reason import FinishReason
from course_supporter.llm.ladder_config import load_ladder_config
from course_supporter.llm.providers.base import LLMProvider
from course_supporter.llm.registry import load_registry
from course_supporter.llm.schemas import LLMRequest, LLMResponse
from course_supporter.llm.stage_router import StageRouter
from course_supporter.reference_kinds import ReferenceKind, ReferenceState
from course_supporter.service_logging import get_current_job_id
from course_supporter.storage.content_hash import compute_content_hash
from course_supporter.storage.orm import (
    AuthoredDocument,
    BillingMovement,
    DocumentSegment,
    DocumentSummary,
    ExternalServiceCall,
    Job,
    Tenant,
    TestVersion,
)
from course_supporter.storage.task_reference_repository import TaskReferenceRepository
from course_supporter.storage.test_object_repository import TestObjectRepository
from course_supporter.workers.key_explain import arq_explain_key
from tests._helpers.billing_cleanup import drop_billing_of_tenant
from tests._helpers.course_node_factory import make_root_course_node
from tests._helpers.priced import priced_exact

pytestmark = pytest.mark.requires_db

_KEY: dict[str, list[str]] = {"1": ["б"], "2": ["в"]}
_TEXT = "1. Перше?\nа) так\nб) ні\n\n2. Друге?\nв) так\nг) ні"
_HASH = "e" * 64
_GOOD = (
    '{"explanations": {"1": "Бо так, і ось чому.", "2": "Бо саме так."}, '
    '"doubts": {"1": false, "2": true}}'
)
_BAD = '{"explanations": {"1": "Лише перше."}}'
_PROMPT_V2 = "prompts/key_explanation/v2.md"
_COST = 0.0231


class _RouterDouble:
    """Runs the validator over canned content and writes the register row.

    The row is what makes the cost real: the body sums the register for its own
    job, so a double that only returned a string would let every cost assertion
    pass over an empty table.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        content: str,
        cost_usd: float = _COST,
        window: TariffWindow = TariffWindow.FLAT,
    ) -> None:
        self._session_factory = session_factory
        self._content = content
        self._priced = priced_exact(cost_usd, window)
        self.calls = 0
        self.raise_instead: Exception | None = None

    async def execute_for_stage(
        self,
        stage_name: str,
        *,
        response_validator: Any = None,
        expects_json: bool = False,
        **render_context: Any,
    ) -> Any:
        del expects_json, render_context
        self.calls += 1
        from course_supporter.service_logging import _persist

        await _persist(
            self._session_factory,
            action=stage_name,
            strategy="default",
            provider="deepseek_thinking",
            model_id="deepseek-v4-pro",
            success=True,
            priced=self._priced,
            unit_type="tokens",
            unit_in=1200,
            unit_out=400,
        )
        if self.raise_instead is not None:
            raise self.raise_instead
        if response_validator is not None:
            response_validator(self._content)
        return None


class _RefusingPort:
    """A port that refuses the work; the submission operations must not be used."""

    def __init__(self) -> None:
        self.accounted: list[float] = []
        self.outcomes: list[SubmissionOutcome] = []

    async def check_and_reserve(
        self, context: SubmissionContext, ceiling_estimate_usd: float
    ) -> FundsAnswer:
        raise AssertionError("a generation is not a submission")

    async def account_stage_cost(
        self, context: SubmissionContext, stage_cost_usd: float
    ) -> None:
        raise AssertionError("a generation is not a submission")

    async def release_remainder(
        self, context: SubmissionContext, outcome: SubmissionOutcome
    ) -> None:
        raise AssertionError("a generation is not a submission")

    async def check_and_reserve_for_version(
        self, context: VersionWorkContext, ceiling_estimate_usd: float
    ) -> FundsAnswer:
        return FundsAnswer.refused(FundsRefusalReason.INSUFFICIENT_FUNDS)

    async def account_version_work_cost(
        self,
        context: VersionWorkContext,
        actual_usd: float,
        outcome: SubmissionOutcome = SubmissionOutcome.COMPLETED,
    ) -> None:
        self.accounted.append(actual_usd)
        self.outcomes.append(outcome)


class _CountingPort(_RefusingPort):
    """Allows, and records what it was told the work actually cost."""

    async def check_and_reserve_for_version(
        self, context: VersionWorkContext, ceiling_estimate_usd: float
    ) -> FundsAnswer:
        self.estimate = ceiling_estimate_usd
        return FundsAnswer.allowed()


@pytest.fixture()
async def seeded(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[dict[str, uuid.UUID]]:
    """A committed test task with a key, a pending version and its Job."""
    async with session_factory() as session:
        tenant = Tenant(name=f"key-tenant-{uuid.uuid4().hex[:8]}")
        session.add(tenant)
        await session.flush()
        node = make_root_course_node(tenant_id=tenant.id, title="Key course", order=0)
        session.add(node)
        await session.flush()
        document = AuthoredDocument(
            course_node_id=node.id,
            course_root_id=node.id,
            source_type="text",
            source_url="file:///tmp/key-test.md",
            task_type="test",
            language="ukr",
            content_hash=_HASH,
        )
        session.add(document)
        await session.flush()
        summary = DocumentSummary(
            authored_document_id=document.id,
            course_root_id=node.id,
            title="Тест",
            status="ready",
        )
        session.add(summary)
        await session.flush()
        session.add(
            DocumentSegment(
                document_summary_id=summary.id,
                course_root_id=node.id,
                order=0,
                content=_TEXT,
                description="the test",
                start_pos=0,
                end_pos=len(_TEXT),
            )
        )
        repo = TaskReferenceRepository(session)
        await repo.replace_override(
            authored_document_id=document.id,
            kind=ReferenceKind.TEST_KEY,
            answers=_KEY,
            source_content_hash=_HASH,
        )
        version, _ = await repo.create_version(
            authored_document_id=document.id,
            kind=ReferenceKind.TEST_KEY,
            source_content_hash=_HASH,
            source_task_type="test",
            answers_hash=answers_digest(_KEY),
            language="ukr",
        )
        job = Job(
            tenant_id=tenant.id,
            course_node_id=node.id,
            job_type=JobType.KEY_EXPLANATION.value,
            subject_type=JOB_SUBJECT_TYPE[JobType.KEY_EXPLANATION],
            subject_id=document.id,
        )
        session.add(job)
        await session.commit()
        ids = {
            "tenant_id": tenant.id,
            "document_id": document.id,
            "version_id": version.id,
            "job_id": job.id,
        }

    yield ids

    async with session_factory() as session:
        await session.execute(
            delete(ExternalServiceCall).where(
                ExternalServiceCall.job_id == ids["job_id"]
            )
        )
        await session.execute(delete(Job).where(Job.id == ids["job_id"]))
        await session.execute(delete(Tenant).where(Tenant.id == ids["tenant_id"]))
        await session.commit()


def _ctx(
    session_factory: async_sessionmaker[AsyncSession],
    router: Any,
    port: Any,
) -> dict[str, Any]:
    return {
        "session_factory": session_factory,
        "stage_router": router,
        "funds_port": port,
        "job_try": 1,
    }


async def _version_state(
    session_factory: async_sessionmaker[AsyncSession], version_id: uuid.UUID
) -> tuple[str, str | None, dict[str, str] | None]:
    async with session_factory() as session:
        version = await TaskReferenceRepository(session).get_by_id(version_id)
        assert version is not None
        return version.state, version.failure_reason, version.explanations


async def _job_status(
    session_factory: async_sessionmaker[AsyncSession], job_id: uuid.UUID
) -> str:
    """The seam's verdict on the job, read from the row it wrote."""
    async with session_factory() as session:
        job = await session.get(Job, job_id)
        assert job is not None
        return str(job.status)


async def _stage_rows(
    session_factory: async_sessionmaker[AsyncSession], job_id: uuid.UUID
) -> list[ExternalServiceCall]:
    async with session_factory() as session:
        result = await session.execute(
            select(ExternalServiceCall).where(
                ExternalServiceCall.job_id == job_id,
                ExternalServiceCall.action == STAGE_NAME,
            )
        )
        return list(result.scalars())


class TestTheWorkThatSucceeds:
    async def test_it_writes_the_explanations_and_pays_once(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: dict[str, uuid.UUID],
    ) -> None:
        """Ready, one register row on this job, and the port told the real sum."""
        router = _RouterDouble(session_factory, content=_GOOD)
        port = _CountingPort()

        await arq_explain_key(
            _ctx(session_factory, router, port),
            str(seeded["job_id"]),
            str(seeded["version_id"]),
        )

        state, reason, explanations = await _version_state(
            session_factory, seeded["version_id"]
        )
        assert state == ReferenceState.READY.value
        assert reason is None
        assert explanations is not None and set(explanations) == {"1", "2"}

        rows = await _stage_rows(session_factory, seeded["job_id"])
        assert len(rows) == 1, "exactly one call of the stage, on this job"
        assert rows[0].job_id == seeded["job_id"]

        assert port.accounted == [pytest.approx(_COST)], (
            "what the port is told must be the register's sum, not the estimate"
        )
        assert port.estimate > _COST, "the estimate is a ceiling, not the price"

    async def test_the_accounted_sum_equals_the_register(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: dict[str, uuid.UUID],
    ) -> None:
        """Measured against the table, not against the constant the double used."""
        router = _RouterDouble(session_factory, content=_GOOD, cost_usd=0.0177)
        port = _CountingPort()

        await arq_explain_key(
            _ctx(session_factory, router, port),
            str(seeded["job_id"]),
            str(seeded["version_id"]),
        )

        async with session_factory() as session:
            registered = await session.scalar(
                select(
                    func.coalesce(func.sum(ExternalServiceCall.cost_usd), 0.0)
                ).where(
                    ExternalServiceCall.job_id == seeded["job_id"],
                    ExternalServiceCall.action == STAGE_NAME,
                )
            )
        assert port.accounted and port.accounted[0] > 0, (
            "the work paid, so its sum is above zero; two zeros agree over no rows"
        )
        assert port.accounted == [pytest.approx(float(registered or 0))]

    async def test_the_port_is_told_the_payers_fact_not_a_retry(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: dict[str, uuid.UUID],
    ) -> None:
        """A structural retry of the stage is the platform's (operator
        2026-11-17): in the register, not in what the port settles."""
        async with session_factory() as session:
            session.add(
                ExternalServiceCall(
                    job_id=seeded["job_id"],
                    action=STAGE_NAME,
                    provider="deepseek_thinking",
                    model_id="deepseek-v4-pro",
                    success=True,
                    outcome=CallOutcome.SUCCESS.value,
                    request_kind=RequestKind.STRUCTURAL_RETRY.value,
                    unit_type="tokens",
                    cost_usd=Decimal("0.05"),
                    cost_kind="estimated",
                )
            )
            await session.commit()
        router = _RouterDouble(session_factory, content=_GOOD)
        port = _CountingPort()

        await arq_explain_key(
            _ctx(session_factory, router, port),
            str(seeded["job_id"]),
            str(seeded["version_id"]),
        )

        assert len(await _stage_rows(session_factory, seeded["job_id"])) == 2
        assert port.accounted == [pytest.approx(_COST)]


class TestTheWorkThatSpendsNothing:
    async def test_a_key_replaced_before_the_run_fails_without_a_call(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: dict[str, uuid.UUID],
    ) -> None:
        """The author moved on; explaining the old answers would be paid waste."""
        async with session_factory() as session:
            await TaskReferenceRepository(session).replace_override(
                authored_document_id=seeded["document_id"],
                kind=ReferenceKind.TEST_KEY,
                answers={"1": ["а"], "2": ["г"]},
                source_content_hash=_HASH,
            )
            await session.commit()

        router = _RouterDouble(session_factory, content=_GOOD)
        port = _CountingPort()

        await arq_explain_key(
            _ctx(session_factory, router, port),
            str(seeded["job_id"]),
            str(seeded["version_id"]),
        )

        state, reason, _ = await _version_state(session_factory, seeded["version_id"])
        assert state == ReferenceState.FAILED.value
        assert reason is not None and "changed" in reason
        assert router.calls == 0, "no model was called"
        assert await _stage_rows(session_factory, seeded["job_id"]) == []
        assert port.accounted == [], "nothing was spent, so nothing is accounted"

    async def test_a_retyped_task_fails_without_a_call(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: dict[str, uuid.UUID],
    ) -> None:
        """The other axis: the text moved while the key stayed."""
        async with session_factory() as session:
            document = await session.get(AuthoredDocument, seeded["document_id"])
            assert document is not None
            document.content_hash = "f" * 64
            await session.commit()

        router = _RouterDouble(session_factory, content=_GOOD)
        port = _CountingPort()

        await arq_explain_key(
            _ctx(session_factory, router, port),
            str(seeded["job_id"]),
            str(seeded["version_id"]),
        )

        state, reason, _ = await _version_state(session_factory, seeded["version_id"])
        assert state == ReferenceState.FAILED.value
        assert reason is not None and "changed" in reason
        assert router.calls == 0

    async def test_a_refused_port_fails_the_version_without_a_call(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: dict[str, uuid.UUID],
    ) -> None:
        """Money is asked before models, so a refusal costs nothing at all."""
        router = _RouterDouble(session_factory, content=_GOOD)
        port = _RefusingPort()

        await arq_explain_key(
            _ctx(session_factory, router, port),
            str(seeded["job_id"]),
            str(seeded["version_id"]),
        )

        state, reason, _ = await _version_state(session_factory, seeded["version_id"])
        assert state == ReferenceState.FAILED.value
        assert reason is not None
        assert FundsDecision.REFUSED.value in reason or "refused" in reason
        # BIL-E3: the reason is the one the route reads its code from.
        assert reason == funds_refused_reason(FundsRefusalReason.INSUFFICIENT_FUNDS)
        assert failure_code_of(reason) == "insufficient_units"
        assert router.calls == 0, "the model was never reached"
        assert await _stage_rows(session_factory, seeded["job_id"]) == []


class TestTheWorkThatFailsLate:
    async def test_an_invalid_answer_fails_the_version_with_a_reason(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: dict[str, uuid.UUID],
    ) -> None:
        """A model that skips a question must not leave the version "writing".

        The double answers badly on every rung and does not pretend to be the
        real router's retry machinery, so what reaches the body is the
        validator's own refusal. The version must still end FAILED with a
        reason — a body that only understood ladder exhaustion would leave it
        ``pending`` forever, which reads to the author as work in progress.
        The re-raise is caught by the SEAM, which is what turns the Job itself
        ``failed``; that is asserted here rather than a propagating exception.
        """
        router = _RouterDouble(session_factory, content=_BAD)
        port = _CountingPort()

        await arq_explain_key(
            _ctx(session_factory, router, port),
            str(seeded["job_id"]),
            str(seeded["version_id"]),
        )

        state, reason, explanations = await _version_state(
            session_factory, seeded["version_id"]
        )
        assert state == ReferenceState.FAILED.value
        assert reason is not None and reason.startswith("generation failed")
        assert not explanations
        assert port.accounted == [pytest.approx(_COST)], (
            "a failed generation that already paid is still accounted"
        )
        assert port.outcomes == [SubmissionOutcome.FAILED], (
            "the port hears it failed: a failure is released, not charged (BIL-E)"
        )
        assert await _job_status(session_factory, seeded["job_id"]) == "failed"

    async def test_ladder_exhaustion_fails_the_version_too(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: dict[str, uuid.UUID],
    ) -> None:
        """The expected member of the same family, named separately."""
        router = _RouterDouble(session_factory, content=_GOOD)
        router.raise_instead = LadderExhaustedError(stage_name=STAGE_NAME, attempts=[])
        port = _CountingPort()

        await arq_explain_key(
            _ctx(session_factory, router, port),
            str(seeded["job_id"]),
            str(seeded["version_id"]),
        )

        state, reason, _ = await _version_state(session_factory, seeded["version_id"])
        assert state == ReferenceState.FAILED.value
        assert reason is not None and reason.startswith("generation failed:")
        assert await _job_status(session_factory, seeded["job_id"]) == "failed"


@pytest.fixture()
async def paying_author(
    session_factory: async_sessionmaker[AsyncSession],
    seeded: dict[str, uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[uuid.UUID]:
    """Charging on, and the task's author with 500 units."""
    monkeypatch.setattr(charging, "charging_enabled", lambda settings=None: True)
    async with session_factory() as session:
        account = await get_or_create_author_account(
            session, tenant_id=seeded["tenant_id"]
        )
        await ledger.credit_purchase(
            session,
            account_id=account.id,
            units=500,
            amount_paid_minor=500,
            currency="EUR",
            provider="fake",
        )
        await session.commit()
        account_id = account.id
    yield account_id
    await drop_billing_of_tenant(session_factory, seeded["tenant_id"])


class TestThePayersFact:
    """The port hears the payer's fact — at the model's highest price — on both
    ends of the work; what the calls really cost is the job's own result."""

    @pytest.mark.parametrize(
        ("window", "times"), [(TariffWindow.OFF_PEAK, 2), (TariffWindow.PEAK, 1)]
    )
    @pytest.mark.parametrize(
        ("content", "outcome"),
        [(_GOOD, SubmissionOutcome.COMPLETED), (_BAD, SubmissionOutcome.FAILED)],
        ids=["written", "failed"],
    )
    async def test_both_ends_tell_the_port_the_same_fact(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: dict[str, uuid.UUID],
        content: str,
        outcome: SubmissionOutcome,
        window: TariffWindow,
        times: int,
    ) -> None:
        router = _RouterDouble(session_factory, content=content, window=window)
        port = _CountingPort()

        await arq_explain_key(
            _ctx(session_factory, router, port),
            str(seeded["job_id"]),
            str(seeded["version_id"]),
        )

        assert port.outcomes == [outcome]
        assert port.accounted == [pytest.approx(_COST * times)]
        (row,) = await _stage_rows(session_factory, seeded["job_id"])
        assert float(row.cost_usd or 0) == pytest.approx(_COST), "the provider's"

    @pytest.mark.parametrize(
        ("content", "units"),
        [
            pytest.param(_GOOD, 42, id="written"),  # 0.0231 x 2 x 900 = 41.58
            pytest.param(_BAD, None, id="failed"),
        ],
    )
    async def test_the_journal_charges_it_and_nothing_for_a_failure(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: dict[str, uuid.UUID],
        paying_author: uuid.UUID,
        content: str,
        units: int | None,
    ) -> None:
        router = _RouterDouble(
            session_factory, content=content, window=TariffWindow.OFF_PEAK
        )

        await arq_explain_key(
            _ctx(session_factory, router, funds.LedgerFundsPort(session_factory)),
            str(seeded["job_id"]),
            str(seeded["version_id"]),
        )

        async with session_factory() as session:
            debited = await session.scalar(
                select(func.sum(BillingMovement.units)).where(
                    BillingMovement.account_id == paying_author,
                    BillingMovement.kind == MovementKind.DEBIT.value,
                )
            )
        assert debited == units


class TestTheWorkThatIsWrittenDown:
    async def test_the_entry_alone_writes_both_rows_under_its_own_job(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: dict[str, uuid.UUID],
    ) -> None:
        """Called as ARQ calls it, the work still reaches the register.

        Production paid for a generation on 2026-09-23 and the register got no
        row of it: nothing on the worker's path put the job in context, and
        every test here supplied it with ``job_scope`` (hotfix 4). So nothing
        wraps the call below, the funds port is the shipped one, and both rows
        the work owes the register are required under THIS job — the port's
        decision and the stage's call.
        """
        assert get_current_job_id() is None, "premise: no job in context yet"
        router = _RouterDouble(session_factory, content=_GOOD)

        await arq_explain_key(
            {"session_factory": session_factory, "stage_router": router, "job_try": 1},
            str(seeded["job_id"]),
            str(seeded["version_id"]),
        )

        async with session_factory() as session:
            result = await session.execute(
                select(ExternalServiceCall.action).where(
                    ExternalServiceCall.job_id == seeded["job_id"]
                )
            )
            actions = sorted(result.scalars())
        assert actions == sorted([FUNDS_PORT_ACTION, STAGE_NAME]), (
            "one funds decision and one stage call, both under this job"
        )


class TestWhatTheVersionKeeps:
    """Task 07: the doubts and the prompt, through the real router and ladder."""

    async def test_the_doubts_and_the_prompt_that_wrote_them_are_kept(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: dict[str, uuid.UUID],
    ) -> None:
        provider = _provider_answering(_GOOD)

        await arq_explain_key(
            _ctx(session_factory, _real_router(session_factory, provider), None),
            str(seeded["job_id"]),
            str(seeded["version_id"]),
        )

        async with session_factory() as session:
            version = await TaskReferenceRepository(session).get_by_id(
                seeded["version_id"]
            )
        assert version is not None
        assert version.state == ReferenceState.READY.value
        assert version.explanations is not None
        assert set(version.explanations) == {"1", "2"}
        assert version.doubts == {"2": True}, "only the doubted question, as true"
        assert version.prompt_ref == _PROMPT_V2

    async def test_the_model_reads_the_source_text_not_the_stitched_one(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: dict[str, uuid.UUID],
    ) -> None:
        """A segment boundary inside question 2 — where processing may put one."""
        head, tail = _TEXT[:25], _TEXT[25:]
        stitched = stitch_task_text([head, tail])
        assert head + tail == _TEXT
        assert stitched != _TEXT, "the premise: the stitch splits the question"
        await _split_the_segment(session_factory, seeded["document_id"], head, tail)
        provider = _provider_answering(_GOOD)

        await arq_explain_key(
            _ctx(session_factory, _real_router(session_factory, provider), None),
            str(seeded["job_id"]),
            str(seeded["version_id"]),
        )

        request: LLMRequest = provider.complete.await_args.args[0]
        assert _TEXT in request.prompt
        assert stitched not in request.prompt


def _provider_answering(content: str) -> AsyncMock:
    """The first rung's provider, answering once, as a model would."""
    provider = AsyncMock(spec=LLMProvider)
    provider.enabled = True
    provider.complete = AsyncMock(
        return_value=LLMResponse(
            content=content,
            provider="deepseek_thinking",
            model_id="deepseek-v4-pro",
            tokens_in=900,
            tokens_out=300,
            finish_reason=FinishReason.STOP,
        )
    )
    return provider


def _real_router(
    session_factory: async_sessionmaker[AsyncSession], provider: AsyncMock
) -> StageRouter:
    """The shipped ladder, registry and prompt; only the model is a double."""
    return StageRouter(
        load_ladder_config(Path("config")),
        {"deepseek_thinking": provider},
        registry=load_registry(Path("config/external_services.yaml")),
        session_factory=session_factory,
    )


async def _split_the_segment(
    session_factory: async_sessionmaker[AsyncSession],
    document_id: uuid.UUID,
    head: str,
    tail: str,
) -> None:
    """Store the test as two segments that meet at ``head``'s last character."""
    async with session_factory() as session:
        segment = await session.scalar(
            select(DocumentSegment)
            .join(DocumentSummary)
            .where(DocumentSummary.authored_document_id == document_id)
        )
        assert segment is not None
        segment.content = head
        session.add(
            DocumentSegment(
                document_summary_id=segment.document_summary_id,
                course_root_id=segment.course_root_id,
                order=1,
                content=tail,
                description="the rest of the test",
                start_pos=len(head),
                end_pos=len(_TEXT),
            )
        )
        await session.commit()


# ── a test written in the system (task 07b) ─────────────────────────────


def _written_draft(right: tuple[int, int]) -> DraftBody:
    """Two questions with the same two options; ``right`` marks one of each."""
    return DraftBody(
        questions=tuple(
            DraftQuestion(
                text=text,
                options=(
                    DraftOption(text="так", correct=mark == 0),
                    DraftOption(text="ні", correct=mark == 1),
                ),
            )
            for text, mark in zip(("Перше?", "Друге?"), right, strict=True)
        )
    )


_WRITTEN = _written_draft((1, 0))
"""Its key, once lettered: question 1 — the second option, question 2 — the first."""

_WRITTEN_SHOWN = "1. Перше?\nа) так\nб) ні\n\n2. Друге?\nа) так\nб) ні"
"""The version as the model must read it — with the version's own letters."""


async def _publish(
    session: AsyncSession, document_id: uuid.UUID, draft: DraftBody
) -> TestVersion:
    """Publish ``draft`` in Ukrainian as the service does: lettered, digested."""
    published = published_form(draft, "ukr")
    digests = version_digests(published, "ukr")
    version, _ = await TestObjectRepository(session).publish(
        document_id,
        language="ukr",
        body=published.to_jsonb(),
        content_digest=digests.content_digest,
        answers_digest=digests.answers_digest,
        publication_digest=digests.publication_digest,
    )
    return version


@pytest.fixture()
async def written(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[dict[str, uuid.UUID]]:
    """A committed written test: a version, its explanations asked for, the Job.

    No author's layer: a written test cannot have one (task 07b refuses it).
    """
    async with session_factory() as session:
        tenant = Tenant(name=f"written-tenant-{uuid.uuid4().hex[:8]}")
        session.add(tenant)
        await session.flush()
        node = make_root_course_node(
            tenant_id=tenant.id, title="Written course", order=0
        )
        session.add(node)
        await session.flush()
        document = AuthoredDocument(
            course_node_id=node.id,
            course_root_id=node.id,
            source_type="test_object",
            source_url="test-object:",
            task_type="test",
            language="ukr",
            content_hash=compute_content_hash(b"", []),
            title="Тест, написаний у системі",
        )
        session.add(document)
        await session.flush()
        published = await _publish(session, document.id, _WRITTEN)
        version, _ = await TaskReferenceRepository(session).create_version(
            authored_document_id=document.id,
            kind=ReferenceKind.TEST_KEY,
            source_content_hash=published.content_digest,
            source_task_type="test",
            answers_hash=published.answers_digest,
            language="ukr",
        )
        job = Job(
            tenant_id=tenant.id,
            course_node_id=node.id,
            job_type=JobType.KEY_EXPLANATION.value,
            subject_type=JOB_SUBJECT_TYPE[JobType.KEY_EXPLANATION],
            subject_id=document.id,
        )
        session.add(job)
        await session.commit()
        ids = {
            "tenant_id": tenant.id,
            "document_id": document.id,
            "version_id": version.id,
            "job_id": job.id,
        }

    yield ids

    async with session_factory() as session:
        await session.execute(
            delete(ExternalServiceCall).where(
                ExternalServiceCall.job_id == ids["job_id"]
            )
        )
        await session.execute(delete(Job).where(Job.id == ids["job_id"]))
        await session.execute(delete(Tenant).where(Tenant.id == ids["tenant_id"]))
        await session.commit()


def _author_answers(prompt: str) -> dict[str, list[str]]:
    """The key as the prompt hands it to the model."""
    found = re.search(
        r"<author_answers>\s*(.*?)\s*</author_answers>", prompt, re.DOTALL
    )
    assert found is not None, "the prompt carries the author's answers"
    answers: dict[str, list[str]] = json.loads(found.group(1))
    return answers


class TestAWrittenTest:
    """Task 07b: the model reads the published version, never an author's layer."""

    async def test_the_model_is_shown_the_version_with_its_own_letters(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        written: dict[str, uuid.UUID],
    ) -> None:
        provider = _provider_answering(_GOOD)

        await arq_explain_key(
            _ctx(session_factory, _real_router(session_factory, provider), None),
            str(written["job_id"]),
            str(written["version_id"]),
        )

        request: LLMRequest = provider.complete.await_args.args[0]
        assert _WRITTEN_SHOWN in request.prompt

    async def test_its_key_is_the_options_its_version_marks(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        written: dict[str, uuid.UUID],
    ) -> None:
        """A worker that looked for an author's layer would find none, take the
        key for moved, and explain nothing."""
        provider = _provider_answering(_GOOD)

        await arq_explain_key(
            _ctx(session_factory, _real_router(session_factory, provider), None),
            str(written["job_id"]),
            str(written["version_id"]),
        )

        state, reason, _ = await _version_state(session_factory, written["version_id"])
        assert (state, reason) == (ReferenceState.READY.value, None)
        request: LLMRequest = provider.complete.await_args.args[0]
        assert _author_answers(request.prompt) == {"1": ["б"], "2": ["а"]}

    async def test_the_version_explained_is_the_one_asked_for_not_the_newest(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        written: dict[str, uuid.UUID],
    ) -> None:
        """A submission bound to an older version is explained by that one."""
        async with session_factory() as session:
            await _publish(session, written["document_id"], _written_draft((0, 1)))
            await session.commit()
        provider = _provider_answering(_GOOD)

        await arq_explain_key(
            _ctx(session_factory, _real_router(session_factory, provider), None),
            str(written["job_id"]),
            str(written["version_id"]),
        )

        request: LLMRequest = provider.complete.await_args.args[0]
        assert _author_answers(request.prompt) == {"1": ["б"], "2": ["а"]}

    async def test_a_draft_checked_before_publication_is_explained(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        check: Callable[..., Awaitable[dict[str, uuid.UUID]]],
    ) -> None:
        """Task 07c: no publication has the axes, the draft does — it is read."""
        checked = await check()
        provider = _provider_answering(_GOOD)

        await arq_explain_key(
            _ctx(session_factory, _real_router(session_factory, provider), None),
            str(checked["job_id"]),
            str(checked["version_id"]),
        )

        state, reason, _ = await _version_state(session_factory, checked["version_id"])
        assert (state, reason) == (ReferenceState.READY.value, None)
        assert provider.complete.await_count == 1
        request: LLMRequest = provider.complete.await_args.args[0]
        assert _WRITTEN_SHOWN in request.prompt
        assert _author_answers(request.prompt) == {"1": ["б"], "2": ["а"]}

    async def test_a_draft_changed_after_the_check_fails_without_a_call(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        check: Callable[..., Awaitable[dict[str, uuid.UUID]]],
    ) -> None:
        """Another key saved while the work waited: nothing current has the axes."""
        checked = await check()
        async with session_factory() as session:
            await TestObjectRepository(session).replace_draft(
                checked["document_id"], _written_draft((0, 1)).to_jsonb()
            )
            await session.commit()

        await _explains_nothing(session_factory, checked)

    async def test_a_draft_checked_in_another_language_fails_without_a_call(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        check: Callable[..., Awaitable[dict[str, uuid.UUID]]],
    ) -> None:
        """Checked in German, the course English now: the same letters, no reader.

        The premise: both languages letter in Latin, so the axes still match —
        only the language tells the explanations would never be read.
        """
        checked = await check(course="eng", asked_in="deu")

        await _explains_nothing(session_factory, checked)

    async def test_axes_of_no_version_and_no_draft_fail_without_a_call(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        written: dict[str, uuid.UUID],
    ) -> None:
        """The same questions with another key: the text matches, the key does not."""
        other = version_digests(published_form(_written_draft((0, 1)), "ukr"), "ukr")
        async with session_factory() as session:
            row, _ = await TaskReferenceRepository(session).create_version(
                authored_document_id=written["document_id"],
                kind=ReferenceKind.TEST_KEY,
                source_content_hash=other.content_digest,
                source_task_type="test",
                answers_hash=other.answers_digest,
                language="ukr",
            )
            await session.commit()

        await _explains_nothing(session_factory, {**written, "version_id": row.id})

    async def test_a_hidden_test_is_not_explained(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        check: Callable[..., Awaitable[dict[str, uuid.UUID]]],
    ) -> None:
        """Its work ends obsolete at the seam: no call, no register row.

        The seam ends a job whose subject is soft-deleted before the body runs
        (KD13), so the row of explanations is left as it was — ``pending`` — and
        the body's own check of a hidden document is never reached this way.
        """
        checked = await check()
        async with session_factory() as session:
            document = await session.get(AuthoredDocument, checked["document_id"])
            assert document is not None
            document.deleted_at = datetime.now(UTC)
            await session.commit()
        provider = _provider_answering(_GOOD)

        await arq_explain_key(
            _ctx(session_factory, _real_router(session_factory, provider), None),
            str(checked["job_id"]),
            str(checked["version_id"]),
        )

        state, reason, _ = await _version_state(session_factory, checked["version_id"])
        assert (state, reason) == (ReferenceState.PENDING.value, None)
        assert await _job_status(session_factory, checked["job_id"]) == "obsolete"
        provider.complete.assert_not_awaited()
        assert await _stage_rows(session_factory, checked["job_id"]) == []


async def _explains_nothing(
    session_factory: async_sessionmaker[AsyncSession], ids: dict[str, uuid.UUID]
) -> None:
    """The row fails as a key that moved, before any call and any register row."""
    provider = _provider_answering(_GOOD)

    await arq_explain_key(
        _ctx(session_factory, _real_router(session_factory, provider), None),
        str(ids["job_id"]),
        str(ids["version_id"]),
    )

    state, reason, _ = await _version_state(session_factory, ids["version_id"])
    assert state == ReferenceState.FAILED.value
    assert reason is not None and "changed" in reason
    provider.complete.assert_not_awaited()
    assert await _stage_rows(session_factory, ids["job_id"]) == []


@pytest.fixture()
async def check(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[Callable[..., Awaitable[dict[str, uuid.UUID]]]]:
    """Seed a written test a check asked explanations for (task 07c), committed.

    A draft and no published version: a row of explanations for the draft's
    axes, lettered in the course's language, and its Job. ``asked_in`` is the
    language the row was asked in — the course's unless a test says otherwise.
    """
    made: list[dict[str, uuid.UUID]] = []

    async def seed(
        *, course: str = "ukr", asked_in: str | None = None
    ) -> dict[str, uuid.UUID]:
        async with session_factory() as session:
            tenant = Tenant(name=f"checked-tenant-{uuid.uuid4().hex[:8]}")
            session.add(tenant)
            await session.flush()
            node = make_root_course_node(
                tenant_id=tenant.id,
                default_language=course,
                title="Checked course",
                order=0,
            )
            session.add(node)
            await session.flush()
            document = AuthoredDocument(
                course_node_id=node.id,
                course_root_id=node.id,
                source_type="test_object",
                source_url="test-object:",
                task_type="test",
                language=course,
                content_hash=compute_content_hash(b"", []),
                title="Тест, перевірений до публікації",
            )
            session.add(document)
            await session.flush()
            await TestObjectRepository(session).replace_draft(
                document.id, _WRITTEN.to_jsonb()
            )
            axes = version_digests(published_form(_WRITTEN, course), course)
            row, _ = await TaskReferenceRepository(session).create_version(
                authored_document_id=document.id,
                kind=ReferenceKind.TEST_KEY,
                source_content_hash=axes.content_digest,
                source_task_type="test",
                answers_hash=axes.answers_digest,
                language=asked_in or course,
            )
            job = Job(
                tenant_id=tenant.id,
                course_node_id=node.id,
                job_type=JobType.KEY_EXPLANATION.value,
                subject_type=JOB_SUBJECT_TYPE[JobType.KEY_EXPLANATION],
                subject_id=document.id,
            )
            session.add(job)
            await session.commit()
            ids = {
                "tenant_id": tenant.id,
                "document_id": document.id,
                "version_id": row.id,
                "job_id": job.id,
            }
        made.append(ids)
        return ids

    yield seed

    async with session_factory() as session:
        for ids in made:
            await session.execute(
                delete(ExternalServiceCall).where(
                    ExternalServiceCall.job_id == ids["job_id"]
                )
            )
            await session.execute(delete(Job).where(Job.id == ids["job_id"]))
            await session.execute(delete(Tenant).where(Tenant.id == ids["tenant_id"]))
        await session.commit()
