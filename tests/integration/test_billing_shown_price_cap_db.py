"""The price the doors took a work at bounds everything after it, on a database.

The student is promised: a review costs no more than the price shown. The price
is counted three times — by the form, by the doors, by the run — and minutes or
days pass between them. Here the doors are the real route, the journal is the
real one, and the run is the ARQ task with the router doubled; between the
steps the price grows: the author writes a guide, the model's peak hour comes.

* the doors: 409 ``price_changed`` when the price is above the one shown, and
  the price they took the work at, C, kept with the submission;
* the run: its threshold, its reserve and its charge are each at most C;
* a review held for units: the same C decides when it goes on;
* C = 0, the same work again: nothing is charged, whatever the run finds;
* no C — the author pays, a test, charging off, the partner's API — and
  everything is as it was.

The same project sent again: ``test_billing_same_project_db.py``.

Run with ``--run-db --run-redis``.
"""

from __future__ import annotations

import io
import uuid
import zipfile
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from alembic import command
from alembic.config import Config
from httpx import Response
from sqlalchemy import create_engine, inspect, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from course_supporter.api.app import app
from course_supporter.api.deps import get_arq_redis, get_s3_client
from course_supporter.billing import charging, estimates, funds, ledger, quotes
from course_supporter.billing.held import price_of_held
from course_supporter.billing.kinds import ActionKind, MovementKind, PayerSource
from course_supporter.billing.resume_funded import resume_funded
from course_supporter.call_outcome import FundsDecision
from course_supporter.config import get_settings
from course_supporter.cost_estimate import hooks, shadow
from course_supporter.criteria_kinds import CriteriaLayer
from course_supporter.funds_port import SubmissionContext, SubmissionOutcome
from course_supporter.homework.criteria_form import criteria_to_document
from course_supporter.homework.criteria_list_service import CriteriaInForce
from course_supporter.homework.path_config import (
    PathKey,
    SubmissionState,
    get_path_config,
    model_stages,
)
from course_supporter.homework.path_stages import (
    CRITERIA_EVALUATION,
    CRITERIA_EVALUATION_WITH_REPLIES,
)
from course_supporter.models.source import AssignmentType
from course_supporter.storage.orm import (
    ActionCostEstimate,
    AuthoredDocument,
    HomeworkSubmission,
    Job,
)
from course_supporter.storage.task_criteria_list_repository import (
    TaskCriteriaListRepository,
)
from tests._helpers.remark_comments import a_stored_comment
from tests.integration import test_text_review_e2e_db as text_walk
from tests.integration.test_billing_charging_db import (
    balance,
    call,
    reservations,
    sums,
    usd_of,
)
from tests.integration.test_billing_quotes_routes_db import (
    World,
    _add_guide,
    _charging_on,  # noqa: F401 - the fixture: charging on, test mode off
    _client,
    _n_of,
    buy,
    course_rule,
    signed_in,  # noqa: F401 - the fixture: the student's and the author's session
    world,  # noqa: F401 - the fixture: a course, its tasks and a student
)
from tests.integration.test_text_review_e2e_db import (
    _CRITERIA,
    _WORK,
    _ListSource,
    _RouterDouble,
    _run,
    _webhook,
)

pytestmark = pytest.mark.requires_db

Sessions = async_sessionmaker[AsyncSession]

WORK = _WORK.encode()
DEAR_USD = 0.4
"""One stage's cost that makes the fact of a review (360 units and more) higher
than any price of this module but the ceiling."""
REVISION = "submission_price_cap"
BELOW = "material_purpose_and_opened"
TABLE = "homework_submissions"
FREE_BY_CAP = "billing_review_free_by_cap"
CAP_FROM_RESERVE = "billing_review_cap_from_reserve"


# ── The world, the doors, the run ─────────────────────────────────────


@pytest.fixture(autouse=True)
def _run_out_of_test_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(funds, "in_test_mode", lambda *a, **k: False)


@pytest.fixture()
def storage(
    signed_in: None,  # noqa: F811
) -> Iterator[AsyncMock]:
    """The storage and the queue behind the doors; the storage is the answer."""
    s3 = AsyncMock()

    async def stored(*, stream: AsyncIterator[bytes], **_: Any) -> tuple[str, int]:
        """Read to its end, so the hash of the file is the file's."""
        size = sum([len(chunk) async for chunk in stream])
        return "s3://bucket/homework/work.py", size

    s3.upload_smart = AsyncMock(side_effect=stored)
    arq = AsyncMock()
    arq.enqueue_job = AsyncMock(return_value=MagicMock(job_id="arq:hw:cap"))
    app.dependency_overrides[get_s3_client] = lambda: s3
    app.dependency_overrides[get_arq_redis] = lambda: arq
    yield s3


async def _shown(world: World, data: bytes = WORK, name: str = "work.py") -> int:  # noqa: F811
    """The price the form shows for ``data``."""
    async with _client() as client:
        response = await client.post(
            f"/api/v1/portal/tasks/{world.task_id}/estimate",
            files={"file": (name, data, "text/x-python")},
        )
    assert response.status_code == 200, response.text
    price: int = response.json()["price_units"]
    return price


async def _send(
    world: World,  # noqa: F811
    *,
    shown: int | None = None,
    data: bytes = WORK,
    name: str = "work.py",
) -> Response:
    """The submission itself; ``shown`` — the price the form names, if any."""
    async with _client() as client:
        return await client.post(
            f"/api/v1/portal/tasks/{world.task_id}/submissions",
            files={"file": (name, data, "text/x-python")},
            data={} if shown is None else {"shown_price_units": str(shown)},
        )


async def _taken(world: World, **sent: Any) -> uuid.UUID:  # noqa: F811
    """A submission the doors took: its id."""
    response = await _send(world, **sent)
    assert response.status_code == 202, response.text
    return uuid.UUID(response.json()["submission_id"])


async def _stored(session_factory: Sessions, submission_id: uuid.UUID) -> Any:
    async with session_factory() as session:
        found = await session.get(HomeworkSubmission, submission_id)
    assert found is not None
    return found


async def _count(session_factory: Sessions, world: World) -> int:  # noqa: F811
    async with session_factory() as session:
        return len(
            (
                await session.scalars(
                    select(HomeworkSubmission.id).where(
                        HomeworkSubmission.tenant_id == world.tenant_id
                    )
                )
            ).all()
        )


async def _list_in_force(session_factory: Sessions, world: World) -> CriteriaInForce:  # noqa: F811
    """The task's criteria list, as the preparation leaves it."""
    async with session_factory() as session:
        task = await session.get(AuthoredDocument, world.task_id)
        assert task is not None
        assert task.content_hash is not None
        lists = TaskCriteriaListRepository(session)
        claimed = await lists.claim(
            authored_document_id=task.id,
            source_content_hash=task.content_hash,
            source_task_type="task",
            form_version=2,
        )
        assert claimed is not None
        assert await lists.mark_ready(
            claimed.id,
            claimed_at=claimed.claimed_at,
            criteria=criteria_to_document(_CRITERIA),
            contradictions=[],
            concepts_in_input=False,
            dropped_concept_count=0,
            input_fingerprint="f" * 64,
        )
        await session.commit()
        return CriteriaInForce(
            criteria=_CRITERIA, layer=CriteriaLayer.MODEL, source_id=claimed.id
        )


async def _walk(
    session_factory: Sessions,
    in_force: CriteriaInForce,
    tmp_path: Path,
    submission_id: uuid.UUID,
    *,
    router: _RouterDouble | None = None,
) -> Any:
    """The submission's latest job run whole on the journal; what it left."""
    async with session_factory() as session:
        job_id = await session.scalar(
            select(Job.id)
            .where(Job.subject_id == submission_id)
            .order_by(Job.queued_at.desc(), Job.id.desc())
            .limit(1)
        )
    assert job_id is not None
    await _run(
        session_factory,
        router or _RouterDouble(session_factory),
        _ListSource(in_force),
        _webhook(),
        tmp_path,
        submission_id=submission_id,
        job_id=job_id,
        port=funds.LedgerFundsPort(session_factory),  # type: ignore[arg-type]
    )
    return await _stored(session_factory, submission_id)


async def _row_price(session_factory: Sessions, submission_id: uuid.UUID) -> int:
    """P of the run's own estimate row — the calibration's number."""
    async with session_factory() as session:
        price = await session.scalar(
            select(ActionCostEstimate.p_units).where(
                ActionCostEstimate.action_key == str(submission_id)
            )
        )
    assert price is not None
    return price


async def _spend(session_factory: Sessions, account: uuid.UUID, units: int) -> None:
    """Another action of the account takes ``units`` of it."""
    key = f"other-{uuid.uuid4().hex}"
    async with session_factory() as session:
        await ledger.reserve(
            session,
            action_kind=ActionKind.REVIEW,
            action_key=key,
            account_id=account,
            units=units,
        )
        await ledger.settle(
            session,
            action_kind=ActionKind.REVIEW,
            action_key=key,
            fact_units=units,
            beneficiary_account_id=account,
            payer_source=PayerSource.DEFAULT,
            rule_id=None,
            excess_to_platform=True,
        )
        await session.commit()


@pytest.fixture()
def dear(monkeypatch: pytest.MonkeyPatch) -> None:
    """The evaluation costs more than any price shown: the cap is what holds."""
    for stage in (CRITERIA_EVALUATION, CRITERIA_EVALUATION_WITH_REPLIES):
        monkeypatch.setitem(text_walk._PRICE, stage, DEAR_USD)


def _in_the_peak_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    """The evaluation's model gets a peak tariff, and the hour is a peak one.

    No model of the shipped path has a tariff today; the estimate reads it for
    any model that has one, as DeepSeek's do.
    """
    peak = datetime(2026, 11, 18, 2, tzinfo=UTC)  # a working Wednesday, 10:00
    catalog = shadow.load_catalog()
    tariff = next(m.tariff for m in catalog.models.values() if m.tariff is not None)
    rung = model_stages(get_path_config())[CRITERIA_EVALUATION].ladder[0]
    dearer = replace(
        catalog,
        models={
            **catalog.models,
            rung.model: catalog.models[rung.model].model_copy(
                update={"tariff": tariff}
            ),
        },
    )
    monkeypatch.setattr(estimates, "load_catalog", lambda: dearer)
    monkeypatch.setattr(hooks, "load_catalog", lambda: dearer)
    monkeypatch.setattr(estimates, "_now", lambda at: at or peak)


# ── The doors ─────────────────────────────────────────────────────────


@pytest.mark.usefixtures("storage")
class TestTheDoors:
    async def test_a_price_grown_since_it_was_shown_is_refused_with_the_new_one(
        self,
        session_factory: Sessions,
        world: World,  # noqa: F811
        storage: AsyncMock,
    ) -> None:
        """(3) Nothing is stored, nothing is held; asked again with the new
        price, the work is taken."""
        await buy(session_factory, world.student, 500)
        shown = await _shown(world)
        await _add_guide(session_factory, world, 21_600)

        refused = await _send(world, shown=shown)

        now = await _shown(world)
        assert now > shown
        assert refused.status_code == 409, refused.text
        assert refused.json() == {
            "detail": {
                "code": "price_changed",
                "details": {
                    "price_units": now,
                    "shown_price_units": shown,
                    "available_units": 500,
                },
            }
        }
        storage.upload_smart.assert_not_awaited()
        assert await _count(session_factory, world) == 0
        assert (await balance(session_factory, world.student)).available == 500

        taken = await _taken(world, shown=now)
        assert (await _stored(session_factory, taken)).price_cap_units == now

    async def test_the_same_price_is_taken_and_kept(
        self,
        session_factory: Sessions,
        world: World,  # noqa: F811
    ) -> None:
        await buy(session_factory, world.student, 500)
        shown = await _shown(world)

        taken = await _taken(world, shown=shown)

        assert (await _stored(session_factory, taken)).price_cap_units == shown > 0

    async def test_without_the_field_the_price_is_kept_all_the_same(
        self,
        session_factory: Sessions,
        world: World,  # noqa: F811
    ) -> None:
        """(4)"""
        await buy(session_factory, world.student, 500)

        taken = await _taken(world)

        kept = (await _stored(session_factory, taken)).price_cap_units
        assert kept == await _shown(world, WORK + b"# another work\n") > 0

    async def test_an_empty_field_is_no_field(
        self,
        session_factory: Sessions,
        world: World,  # noqa: F811
    ) -> None:
        """A form sent before any price was shown."""
        await buy(session_factory, world.student, 500)

        async with _client() as client:
            sent = await client.post(
                f"/api/v1/portal/tasks/{world.task_id}/submissions",
                files={"file": ("work.py", WORK, "text/x-python")},
                data={"shown_price_units": ""},
            )

        assert sent.status_code == 202, sent.text

    async def test_the_file_is_read_in_the_language_the_form_names(
        self,
        session_factory: Sessions,
        world: World,  # noqa: F811
    ) -> None:
        """A text in an old encoding is read only in its own language. The run
        reads it in the one the form names, and so must the price: read without
        it, the work was refused by the price, taken by the doors, and reviewed
        with no C and no 402."""
        work = (
            "Die Lösung prüft, ob die Größe der Liste größer als null ist, und "
            "gibt dann die Summe für alle Schüler zurück. Für die Übung habe ich "
            "außerdem die Fälle geprüft, in denen die Liste leer ist.\n" * 4
        ).encode("cp1252")
        form = {"response_language": "deu"}
        file = {"file": ("work.txt", work, "text/plain")}
        task = f"/api/v1/portal/tasks/{world.task_id}"

        async with _client() as client:
            shown = await client.post(f"{task}/estimate", files=file, data=form)
            assert shown.status_code == 200, shown.text
            short = await client.post(f"{task}/submissions", files=file, data=form)
            assert short.status_code == 402, short.text
            await buy(session_factory, world.student, 500)
            taken = await client.post(f"{task}/submissions", files=file, data=form)

        assert taken.status_code == 202, taken.text
        kept = await _stored(session_factory, uuid.UUID(taken.json()["submission_id"]))
        assert kept.price_cap_units == shown.json()["price_units"] > 0

    async def test_a_number_above_the_price_is_not_the_one_kept(
        self,
        session_factory: Sessions,
        world: World,  # noqa: F811
    ) -> None:
        """(5) The form showed more: the student is bound by the lower."""
        await buy(session_factory, world.student, 500)
        price = await _shown(world)

        taken = await _taken(world, shown=price + 40)

        assert (await _stored(session_factory, taken)).price_cap_units == price

    async def test_short_of_units_comes_before_the_price(
        self,
        session_factory: Sessions,
        world: World,  # noqa: F811
    ) -> None:
        """Both are true — the price grew and it is not covered: 402."""
        shown = await _shown(world)
        await _add_guide(session_factory, world, 21_600)

        refused = await _send(world, shown=shown)

        assert refused.status_code == 402, refused.text
        assert refused.json()["detail"]["code"] == "insufficient_units"

    async def test_a_negative_price_is_no_number(
        self,
        world: World,  # noqa: F811
    ) -> None:
        assert (await _send(world, shown=-1)).status_code == 422

    async def test_the_price_is_counted_once(
        self,
        session_factory: Sessions,
        world: World,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The number compared is the number kept: one count at the doors."""
        await buy(session_factory, world.student, 500)
        counted: list[int | None] = []
        count = quotes.review_quote

        async def counting(*args: Any, **kwargs: Any) -> quotes.Quote:
            found = await count(*args, **kwargs)
            counted.append(found.price_units)
            return found

        monkeypatch.setattr(quotes, "review_quote", counting)
        taken = await _taken(world, shown=500)

        assert counted == [(await _stored(session_factory, taken)).price_cap_units]


# ── From the doors to the charge ──────────────────────────────────────


@pytest.mark.usefixtures("storage", "dear")
class TestTheRun:
    async def test_a_guide_written_before_the_start_costs_the_student_nothing(
        self,
        session_factory: Sessions,
        world: World,  # noqa: F811
        tmp_path: Path,
    ) -> None:
        """(1) The reserve and the charge stop at the price shown; the estimate
        row keeps the price of the run, for the calibration."""
        in_force = await _list_in_force(session_factory, world)
        await buy(session_factory, world.student, 500)
        shown = await _shown(world)
        taken = await _taken(world, shown=shown)
        await _add_guide(session_factory, world, 21_600)

        reviewed = await _walk(session_factory, in_force, tmp_path, taken)

        assert reviewed.status == "completed"
        assert await _row_price(session_factory, taken) > shown
        (held,) = await reservations(session_factory, ActionKind.REVIEW, str(taken))
        assert held.units == shown
        moved = await sums(session_factory, ActionKind.REVIEW, str(taken))
        assert held.fact_units is not None
        assert held.fact_units > shown
        assert moved[MovementKind.DEBIT.value] == shown
        assert moved[MovementKind.PLATFORM_COVERED.value] == held.fact_units - shown
        assert (await balance(session_factory, world.student)).available == 500 - shown

    async def test_a_peak_hour_costs_the_student_nothing(
        self,
        session_factory: Sessions,
        world: World,  # noqa: F811
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """(2) The work was taken off the peak and is reviewed in it."""
        in_force = await _list_in_force(session_factory, world)
        shown = await _shown(world)
        await buy(session_factory, world.student, shown)
        taken = await _taken(world, shown=shown)
        _in_the_peak_hour(monkeypatch)
        assert await _shown(world) > shown

        reviewed = await _walk(session_factory, in_force, tmp_path, taken)

        assert reviewed.status == "completed"
        moved = await sums(session_factory, ActionKind.REVIEW, str(taken))
        assert moved[MovementKind.DEBIT.value] <= shown

    async def test_with_exactly_the_price_shown_a_dearer_review_starts(
        self,
        session_factory: Sessions,
        world: World,  # noqa: F811
        tmp_path: Path,
    ) -> None:
        """(6) The threshold is the price shown, and the balance ends at 0."""
        in_force = await _list_in_force(session_factory, world)
        shown = await _shown(world)
        await buy(session_factory, world.student, shown)
        taken = await _taken(world, shown=shown)
        await _add_guide(session_factory, world, 21_600)

        reviewed = await _walk(session_factory, in_force, tmp_path, taken)

        assert reviewed.status == "completed"
        moved = await sums(session_factory, ActionKind.REVIEW, str(taken))
        assert moved[MovementKind.DEBIT.value] == shown
        after = await balance(session_factory, world.student)
        assert (after.balance, after.available) == (0, 0)

    async def test_a_held_review_goes_on_at_the_price_it_was_taken_at(
        self,
        session_factory: Sessions,
        world: World,  # noqa: F811
        tmp_path: Path,
    ) -> None:
        """(7) Taken at C, the units went elsewhere, the guide grew: C units
        continue it, and the run they start is not refused again."""
        in_force = await _list_in_force(session_factory, world)
        shown = await _shown(world)
        await buy(session_factory, world.student, shown)
        taken = await _taken(world, shown=shown)
        await _spend(session_factory, world.student, shown)
        held = await _walk(session_factory, in_force, tmp_path, taken)
        assert held.status == "awaiting_funds"
        await _add_guide(session_factory, world, 21_600)

        async with session_factory() as session:
            task = await session.get(AuthoredDocument, world.task_id)
            assert task is not None
            assert await price_of_held(session, held, task) == shown

        arq = AsyncMock()
        arq.enqueue_job = AsyncMock(return_value=MagicMock(job_id="arq:hw:go-on"))
        await buy(session_factory, world.student, shown - 1)
        async with session_factory() as session:
            short = await resume_funded(session, arq, dry_run=False)
        await buy(session_factory, world.student, 1)
        async with session_factory() as session:
            funded = await resume_funded(session, arq, dry_run=False)
        assert taken not in short.resumed
        assert taken in funded.resumed

        reviewed = await _walk(session_factory, in_force, tmp_path, taken)

        assert reviewed.status == "completed"
        moved = await sums(session_factory, ActionKind.REVIEW, str(taken))
        assert moved[MovementKind.DEBIT.value] == shown
        assert (await balance(session_factory, world.student)).available == 0

    async def test_a_price_at_the_ceiling_is_the_bound_without_an_estimate_row(
        self,
        session_factory: Sessions,
        world: World,  # noqa: F811
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """(8) "No more than N" was shown, and N is what bounds the charge — not
        a price derived from the reserve, and with no WARNING of one."""

        def broken(*_: Any, **__: Any) -> Any:
            raise RuntimeError("estimate broke")

        in_force = await _list_in_force(session_factory, world)
        monkeypatch.setitem(text_walk._PRICE, CRITERIA_EVALUATION, 0.7)
        monkeypatch.setattr(estimates, "estimate_review", broken)
        monkeypatch.setattr(hooks, "estimate_review", broken)
        await buy(session_factory, world.student, 2_000)
        shown = await _shown(world)
        assert shown == _n_of()
        taken = await _taken(world, shown=shown)

        with capture_logs() as logs:
            await _walk(session_factory, in_force, tmp_path, taken)

        assert (await _stored(session_factory, taken)).price_cap_units == shown
        (held,) = await reservations(session_factory, ActionKind.REVIEW, str(taken))
        moved = await sums(session_factory, ActionKind.REVIEW, str(taken))
        assert held.units == shown
        assert held.fact_units is not None
        assert charging.price_from_reserve(shown) < held.fact_units < shown
        assert moved[MovementKind.DEBIT.value] == held.fact_units
        assert CAP_FROM_RESERVE not in {entry["event"] for entry in logs}

    async def test_the_job_run_again_after_a_dead_worker_keeps_the_price(
        self,
        session_factory: Sessions,
        world: World,  # noqa: F811
        tmp_path: Path,
    ) -> None:
        """(12) The first run reserved and died; the guide grew; the second
        holds nothing more and charges the same C."""
        in_force = await _list_in_force(session_factory, world)
        await buy(session_factory, world.student, 500)
        shown = await _shown(world)
        taken = await _taken(world, shown=shown)
        first = await funds.LedgerFundsPort(session_factory).check_and_reserve(
            _context(world, taken, AssignmentType.TASK, Decimal("0.08")), 0.91
        )
        assert first.decision is FundsDecision.ALLOWED
        await _add_guide(session_factory, world, 21_600)

        await _walk(session_factory, in_force, tmp_path, taken)

        assert (await _stored(session_factory, taken)).price_cap_units == shown
        (held,) = await reservations(session_factory, ActionKind.REVIEW, str(taken))
        moved = await sums(session_factory, ActionKind.REVIEW, str(taken))
        assert held.units == moved[MovementKind.RESERVE.value] == shown
        assert moved[MovementKind.DEBIT.value] == shown

    async def test_a_project_larger_than_the_typical_one_costs_the_typical_price(
        self,
        session_factory: Sessions,
        world: World,  # noqa: F811
    ) -> None:
        """(10) The archive is not read for the price: what was shown is the
        task's typical price, and the platform carries the difference."""
        await _make_it_a_project(session_factory, world)
        await buy(session_factory, world.student, 2_000)
        archive = _zip({"main.py": b"print('hi')\n" * 4_000})
        shown = await _shown(world, archive, "project.zip")
        taken = await _taken(world, shown=shown, data=archive, name="project.zip")
        context = _context(world, taken, AssignmentType.PROJECT, Decimal("0.6"))
        port = funds.LedgerFundsPort(session_factory)

        assert (await port.check_and_reserve(context, 0.92)).decision is (
            FundsDecision.ALLOWED
        )
        await call(
            session_factory, await _job_of(session_factory, taken), usd_of(shown * 3)
        )
        await port.release_remainder(context, SubmissionOutcome.COMPLETED)

        moved = await sums(session_factory, ActionKind.REVIEW, str(taken))
        assert moved[MovementKind.RESERVE.value] == shown
        assert moved[MovementKind.DEBIT.value] == shown
        assert moved[MovementKind.PLATFORM_COVERED.value] == shown * 2


@pytest.mark.usefixtures("storage")
async def test_nothing_changed_and_the_student_pays_what_they_did(
    session_factory: Sessions,
    world: World,  # noqa: F811
    tmp_path: Path,
) -> None:
    """(13) The price of the start is the price shown: the fact is charged."""
    in_force = await _list_in_force(session_factory, world)
    await buy(session_factory, world.student, 500)
    shown = await _shown(world)
    taken = await _taken(world, shown=shown)

    reviewed = await _walk(session_factory, in_force, tmp_path, taken)

    assert reviewed.status == "completed"
    assert await _row_price(session_factory, taken) == shown
    fact = charging.fact_of(Decimal(str(sum(_FIRST_PRICES))))
    assert 0 < fact < shown
    moved = await sums(session_factory, ActionKind.REVIEW, str(taken))
    assert moved[MovementKind.DEBIT.value] == fact
    assert MovementKind.PLATFORM_COVERED.value not in moved
    assert (
        moved[MovementKind.RESERVE.value] - moved[MovementKind.RESERVE_RELEASE.value]
        == fact
    )
    after = await balance(session_factory, world.student)
    assert (after.balance, after.available, after.difference) == (
        500 - fact,
        500 - fact,
        0,
    )


@pytest.mark.parametrize("cap", [0, 30, None])
async def test_the_charge_is_bounded_whatever_was_reserved(
    session_factory: Sessions,
    world: World,  # noqa: F811
    cap: int | None,
) -> None:
    """The charge asks for C itself: a reserve above it does not lift the bound."""
    submission_id = await _a_submission(session_factory, world, price_cap_units=None)
    await buy(session_factory, world.student, 500)
    context = _context(world, submission_id, AssignmentType.TASK, Decimal("0.05"))
    port = funds.LedgerFundsPort(session_factory)
    async with session_factory() as session:
        session.add(_estimate_row(world, submission_id, p_units=54))
        await session.commit()
    assert (await port.check_and_reserve(context, 1.0)).decision is (
        FundsDecision.ALLOWED
    )
    async with session_factory() as session:
        await session.execute(
            update(HomeworkSubmission)
            .where(HomeworkSubmission.id == submission_id)
            .values(price_cap_units=cap)
        )
        await session.commit()
    await call(session_factory, await _job_of(session_factory, submission_id), "0.08")
    await port.release_remainder(context, SubmissionOutcome.COMPLETED)

    moved = await sums(session_factory, ActionKind.REVIEW, str(submission_id))
    assert moved.get(MovementKind.DEBIT.value, 0) == (54 if cap is None else cap)


# ── C = 0: the same work again ────────────────────────────────────────


@pytest.mark.usefixtures("storage", "dear")
class TestTheSameWorkAgain:
    async def test_the_copy_costs_nothing(
        self,
        session_factory: Sessions,
        world: World,  # noqa: F811
        tmp_path: Path,
    ) -> None:
        """(9) As it was: no reserve and no line of the journal."""
        in_force = await _list_in_force(session_factory, world)
        await _first_attempt(session_factory, world, in_force, tmp_path)
        before = await balance(session_factory, world.student)
        assert await _shown(world) == 0

        with capture_logs() as logs:
            again = await _taken(world, shown=0)
            reviewed = await _walk(session_factory, in_force, tmp_path, again)

        assert reviewed.status == "completed"
        assert reviewed.price_cap_units == 0
        assert not await reservations(session_factory, ActionKind.REVIEW, str(again))
        assert await balance(session_factory, world.student) == before
        assert FREE_BY_CAP not in {entry["event"] for entry in logs}

    async def test_a_review_the_copy_cannot_read_is_no_free_work(
        self,
        session_factory: Sessions,
        world: World,  # noqa: F811
        tmp_path: Path,
    ) -> None:
        """The run cannot copy such a review and writes a new one: priced so."""
        in_force = await _list_in_force(session_factory, world)
        first = await _first_attempt(session_factory, world, in_force, tmp_path)
        assert await _shown(world) == 0
        async with session_factory() as session:
            await session.execute(
                update(HomeworkSubmission)
                .where(HomeworkSubmission.id == first)
                .values(review_result={"language": "ukr", "schema_version": 99})
            )
            await session.commit()

        assert await _shown(world) > 0

    async def test_a_reply_before_the_start_does_not_make_it_paid(
        self,
        session_factory: Sessions,
        world: World,  # noqa: F811
        tmp_path: Path,
    ) -> None:
        """(9) The doors took it at 0; the run finds a reply and reviews it in
        full: 0 units all the same, one WARNING, and a balance left alone."""
        in_force = await _list_in_force(session_factory, world)
        first = await _first_attempt(session_factory, world, in_force, tmp_path)
        before = await balance(session_factory, world.student)
        again = await _taken(world, shown=0)
        async with session_factory() as session:
            attempt = await session.get(HomeworkSubmission, first)
            assert attempt is not None
            await a_stored_comment(session, attempt)
            await session.commit()
        context = _context(world, again, AssignmentType.TASK, Decimal("0.08"))

        port = funds.LedgerFundsPort(session_factory)
        with capture_logs() as logs:
            started = [await port.check_and_reserve(context, 0.91) for _ in range(2)]
            await call(
                session_factory, await _job_of(session_factory, again), usd_of(40)
            )
            await port.release_remainder(context, SubmissionOutcome.COMPLETED)
            await port.release_remainder(context, SubmissionOutcome.COMPLETED)

        assert {answer.decision for answer in started} == {FundsDecision.ALLOWED}
        moved = await sums(session_factory, ActionKind.REVIEW, str(again))
        assert moved == {MovementKind.PLATFORM_COVERED.value: 40}
        assert await balance(session_factory, world.student) == before
        warned = [entry for entry in logs if entry["event"] == FREE_BY_CAP]
        assert [
            (e["log_level"], e["submission_id"], e["price_units"]) for e in warned
        ] == [("warning", str(again), charging.price_of(Decimal("0.08")))]
        assert "error" not in {entry["log_level"] for entry in logs}


# ── No C: everything as it was ────────────────────────────────────────


class TestNoPriceToKeep:
    async def test_the_author_pays(
        self,
        session_factory: Sessions,
        world: World,  # noqa: F811
        storage: AsyncMock,
    ) -> None:
        """(11) The student was shown no price: a number in the form refuses
        nothing, and the author's reserve is the estimate's own."""
        await course_rule(session_factory, world)
        await buy(session_factory, world.author, 500)

        taken = await _taken(world, shown=0)

        assert (await _stored(session_factory, taken)).price_cap_units is None
        await self._charged_as_before(session_factory, world, taken, world.author)

    async def test_the_author_began_to_pay_after_the_doors(
        self,
        session_factory: Sessions,
        world: World,  # noqa: F811
        storage: AsyncMock,
    ) -> None:
        """The price was the student's: what an author pays is not bound by it —
        neither at the start, nor at the charge, nor while it waits."""
        await buy(session_factory, world.student, 500)
        taken = await _taken(world)
        async with session_factory() as session:
            await session.execute(
                update(HomeworkSubmission)
                .where(HomeworkSubmission.id == taken)
                .values(price_cap_units=5)
            )
            await session.commit()
        await course_rule(session_factory, world)
        await buy(session_factory, world.author, 500)

        async with session_factory() as session:
            task = await session.get(AuthoredDocument, world.task_id)
            submission = await session.get(HomeworkSubmission, taken)
            assert task is not None
            assert submission is not None
            assert await price_of_held(session, submission, task) > 5
        await self._charged_as_before(session_factory, world, taken, world.author)

    async def test_charging_is_off(
        self,
        session_factory: Sessions,
        world: World,  # noqa: F811
        storage: AsyncMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """(11) Nothing is refused and nothing is kept."""
        monkeypatch.setattr(charging, "charging_enabled", lambda settings=None: False)

        taken = await _taken(world, shown=0)

        assert (await _stored(session_factory, taken)).price_cap_units is None

    async def test_the_path_is_in_test_mode(
        self,
        session_factory: Sessions,
        world: World,  # noqa: F811
        storage: AsyncMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(quotes, "in_test_mode", lambda *a, **k: True)

        taken = await _taken(world, shown=0)

        assert (await _stored(session_factory, taken)).price_cap_units is None

    async def test_a_test_has_no_price(
        self,
        session_factory: Sessions,
        world: World,  # noqa: F811
    ) -> None:
        """(11) A file for a test passes the doors' price with nothing to keep."""
        from course_supporter.api.routes.portal_submissions import _require_units
        from course_supporter.auth.context import StudentContext

        async with session_factory() as session:
            test = await session.get(AuthoredDocument, world.test_id)
            assert test is not None
            kept = await _require_units(
                session,
                test,
                StudentContext(
                    student_id=world.student_id,
                    tenant_id=world.tenant_id,
                    login="s",
                    display_name=None,
                ),
                file=None,
                response_language=None,
                shown_price_units=0,
            )
        assert kept is None

    async def test_the_partners_api_is_not_asked(
        self,
        session_factory: Sessions,
        world: World,  # noqa: F811
        storage: AsyncMock,
    ) -> None:
        """(11) ``/homework/submit`` shows no price and keeps none."""
        from course_supporter.api.deps import get_current_tenant
        from course_supporter.auth.context import TenantContext

        app.dependency_overrides[get_current_tenant] = lambda: TenantContext(
            tenant_id=world.tenant_id,
            tenant_name="t",
            scopes=["prep", "check"],
            plan_id="basic",
            key_prefix="cs_test",
        )
        async with _client() as client:
            response = await client.post(
                "/api/v1/homework/submit",
                data={
                    "student_external_id": f"partner-{uuid.uuid4().hex[:8]}",
                    "course_node_id": str(world.course_id),
                    "node_id": str(world.course_id),
                    "authored_document_id": str(world.task_id),
                },
                files={"file": ("work.py", WORK, "text/x-python")},
            )
        assert response.status_code == 202, response.text
        taken = uuid.UUID(response.json()["submission_id"])
        assert (await _stored(session_factory, taken)).price_cap_units is None

    async def _charged_as_before(
        self,
        session_factory: Sessions,
        world: World,  # noqa: F811
        submission_id: uuid.UUID,
        payer: uuid.UUID,
    ) -> None:
        """The reserve 2E, the charge the fact up to the row's P."""
        async with session_factory() as session:
            session.add(_estimate_row(world, submission_id, p_units=54))
            await session.commit()
        context = _context(world, submission_id, AssignmentType.TASK, Decimal("0.05"))
        port = funds.LedgerFundsPort(session_factory)
        assert (await port.check_and_reserve(context, 1.0)).decision is (
            FundsDecision.ALLOWED
        )
        await call(
            session_factory, await _job_of(session_factory, submission_id), "0.08"
        )
        await port.release_remainder(context, SubmissionOutcome.COMPLETED)
        assert await sums(session_factory, ActionKind.REVIEW, str(submission_id)) == {
            MovementKind.RESERVE.value: 90,
            MovementKind.DEBIT.value: 54,
            MovementKind.PLATFORM_COVERED.value: 72 - 54,
            MovementKind.RESERVE_RELEASE.value: 90 - 54,
        }
        assert (await balance(session_factory, payer)).available == 500 - 54


# ── The column ────────────────────────────────────────────────────────


async def test_the_migration_goes_down_and_up_over_a_live_row(
    session_factory: Sessions,
    world: World,  # noqa: F811
) -> None:
    """Up, down and up again: the submission stays, its price is the only loss,
    and the live column is the ORM's."""
    kept = await _a_submission(session_factory, world, price_cap_units=7)
    cfg = Config("alembic.ini")
    engine = create_engine(get_settings().database_url)
    try:
        command.downgrade(cfg, BELOW)
        names = {c["name"] for c in inspect(engine).get_columns(TABLE)}
        assert "price_cap_units" not in names
        command.upgrade(cfg, REVISION)
        [column] = [
            c
            for c in inspect(engine).get_columns(TABLE)
            if c["name"] == "price_cap_units"
        ]
    finally:
        command.upgrade(cfg, "head")
        engine.dispose()

    assert (column["nullable"], column["default"]) == (True, None)
    assert column["comment"] == HomeworkSubmission.__table__.c.price_cap_units.comment
    assert (await _stored(session_factory, kept)).price_cap_units is None


# ── Helpers of single steps ───────────────────────────────────────────

_FIRST_PRICES = [
    text_walk._PRICE[stage]
    for stage in ("safety", "attempt_classifier", CRITERIA_EVALUATION)
] + [text_walk._PRICE["review_explanation"]]
"""What the four paid stages of a first review cost, read before a test."""


def _zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _context(
    world: World,  # noqa: F811
    submission_id: uuid.UUID,
    task_type: AssignmentType,
    e_usd: Decimal,
) -> SubmissionContext:
    return SubmissionContext(
        tenant_id=world.tenant_id,
        student_id=world.student_id,
        submission_id=submission_id,
        path_key=PathKey(task_type, SubmissionState.FIRST),
        expected_usd=e_usd,
    )


def _estimate_row(
    world: World,  # noqa: F811
    submission_id: uuid.UUID,
    *,
    p_units: int,
) -> ActionCostEstimate:
    """The row the first start of a review writes; P the test's own."""
    return ActionCostEstimate(
        action_kind=ActionKind.REVIEW.value,
        action_key=str(submission_id),
        tenant_id=world.tenant_id,
        submission_id=submission_id,
        e_usd=Decimal("0.05"),
        p_units=p_units,
        reserve_units=90,
        margin=Decimal("0.2"),
        units_per_usd=Decimal(900),
        breakdown=[],
        inputs={},
        uncalibrated=True,
    )


async def _job_of(session_factory: Sessions, submission_id: uuid.UUID) -> uuid.UUID:
    async with session_factory() as session:
        job_id = await session.scalar(
            select(Job.id).where(Job.subject_id == submission_id)
        )
    assert job_id is not None
    return job_id


async def _a_submission(
    session_factory: Sessions,
    world: World,  # noqa: F811
    *,
    price_cap_units: int | None,
) -> uuid.UUID:
    """A stored submission with its job, past the doors."""
    async with session_factory() as session:
        submission = HomeworkSubmission(
            tenant_id=world.tenant_id,
            student_id=world.student_id,
            course_node_id=world.course_id,
            node_id=world.course_id,
            authored_document_id=world.task_id,
            file_url="s3://bucket/homework/work.py",
            file_type="text/plain",
            original_filename="work.py",
            status="received",
            price_cap_units=price_cap_units,
        )
        session.add(submission)
        await session.flush()
        session.add(
            Job(
                tenant_id=world.tenant_id,
                course_node_id=world.course_id,
                job_type="homework_processing",
                subject_type="homework_submission",
                subject_id=submission.id,
                status="active",
            )
        )
        await session.commit()
        return submission.id


async def _make_it_a_project(session_factory: Sessions, world: World) -> None:  # noqa: F811
    """The world's task as a project without a base."""
    async with session_factory() as session:
        await session.execute(
            update(AuthoredDocument)
            .where(AuthoredDocument.id == world.task_id)
            .values(task_type="project")
        )
        await session.commit()


async def _first_attempt(
    session_factory: Sessions,
    world: World,  # noqa: F811
    in_force: CriteriaInForce,
    tmp_path: Path,
) -> uuid.UUID:
    """``WORK`` sent and reviewed; a while ago, so the next is the later one."""
    await buy(session_factory, world.student, 500)
    first = await _taken(world)
    reviewed = await _walk(session_factory, in_force, tmp_path, first)
    assert reviewed.status == "completed"
    async with session_factory() as session:
        await session.execute(
            update(HomeworkSubmission)
            .where(HomeworkSubmission.id == first)
            .values(created_at=datetime.now(UTC) - timedelta(hours=1))
        )
        await session.commit()
    return first
