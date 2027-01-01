"""Б-2: delete a student's account on request — the locks (а)–(є).

A committed world: a student of author A with a login, a confirmed e-mail,
recovery tokens, self-enrollment requests, an enrollment, three submissions
(a file whose name carries the student's surname, a project archive with its
snapshot, a test's answers) stored in the S3-compatible storage, a verdict
quoting the file by name, the student's reply and the Mentor's answer, a
feedback text, billing (two purchases at different prices — one partly spent
— a gift and a test purchase, a student rule) and two rate-limit counters in
Redis. The student's surname is planted in every personal place; the work's
content carries none, so the probe (ґ) can demand zero after the deletion.

Requires ``docker compose up -d``; run with ``--run-db --run-redis``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
import structlog
from arq.connections import ArqRedis
from botocore.exceptions import ClientError, EndpointConnectionError
from scripts import student_admin
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.auth.rate_limits import KEY_PREFIX, RedisRateLimiter, counter_key
from course_supporter.auth.student_passwords import hash_password
from course_supporter.billing import accounts as billing_accounts
from course_supporter.billing import admin as billing_admin
from course_supporter.billing import ledger, testmark
from course_supporter.billing.kinds import (
    ActionKind,
    MarkOrigin,
    MovementKind,
    PayerSource,
    ReservationState,
    RuleScope,
)
from course_supporter.billing.payments.catalog import Catalog, Package
from course_supporter.billing.payments.checkout import (
    PaymentUnavailableError,
    start_checkout,
)
from course_supporter.billing.payments.fake import FakeProvider
from course_supporter.billing.payments.port import Checkout, CheckoutRequest
from course_supporter.billing.payments.registry import ProviderRegistry
from course_supporter.config import RateLimit, get_settings
from course_supporter.homework.path_continuation import start_continuation_job
from course_supporter.homework.review_assembler import assemble_review
from course_supporter.jobs.job_type import JobType
from course_supporter.models.review_structure import Reply, ReviewStructureV1
from course_supporter.remark_kinds import COMMENT_MAX_CHARS
from course_supporter.storage.orm import (
    AuthoredDocument,
    BillingAccount,
    BillingCheckout,
    BillingMovement,
    BillingPaymentRule,
    BillingReservation,
    ExternalServiceCall,
    HomeworkSubmission,
    Job,
    MaterialOpening,
    PortalSignup,
    RemarkComment,
    Student,
    StudentCredential,
    StudentCredentialToken,
    StudentEnrollment,
    StudentFeedback,
    SubmissionCriterionVerdict,
)
from course_supporter.storage.s3 import S3Client
from course_supporter.storage.student_credential_repository import (
    StudentCredentialRepository,
)
from course_supporter.storage.student_credential_token_repository import (
    StudentCredentialTokenRepository,
)
from course_supporter.student_deletion import (
    DELETED_TEXT,
    DeletionRefusedError,
    DeletionReport,
    StorageCleanup,
    delete_student,
    finish_storage,
    service,
)
from tests._helpers.billing_cleanup import drop_billing_of_tenant
from tests._helpers.open_courses import (
    PASSWORD,
    FakeArq,
    World,
    app_client,
    auth,
    drop_world,
    make_world,
)

pytestmark = [pytest.mark.requires_db, pytest.mark.requires_redis]

ACTOR = "kostiantyn"
VERDICT = {"passed": True, "correctness": 0.9}
REVIEW_TEXT = "Good work: the function sums the list."
REMARK = "An empty list must return zero."
ARCHIVE_MEMBER = "src/main.py"
REASON = "ticket 4242"
_TEXT_TYPES = ("text", "character varying", "jsonb", "json", "ARRAY")


# ── The world ─────────────────────────────────────────────────────────────


@dataclass
class Seeded:
    world: World
    surname: str
    email: str
    login: str
    student_id: uuid.UUID
    account_id: uuid.UUID
    file_sub: uuid.UUID
    project_sub: uuid.UUID
    test_sub: uuid.UUID
    old_keys: dict[uuid.UUID, str]
    """The stored file's key of each submission, before the deletion."""
    contents: dict[uuid.UUID, bytes]
    snapshot_key: str
    batches: dict[str, uuid.UUID]
    stranger_signup: uuid.UUID
    """A pending signup of another person in the same tenant: must survive."""
    job_id: uuid.UUID
    call_id: uuid.UUID
    accounts: list[uuid.UUID] = field(default_factory=list)

    @property
    def needles(self) -> tuple[str, ...]:
        return (self.surname, self.email, self.login)


@pytest.fixture()
async def s3_client() -> AsyncIterator[S3Client]:
    s = get_settings()
    client = S3Client(
        endpoint_url=s.s3_endpoint,
        access_key=s.s3_access_key,
        secret_key=s.s3_secret_key.get_secret_value(),
        bucket=s.s3_bucket,
    )
    await client.open()
    try:
        await client.ensure_bucket()
        yield client
    finally:
        await client.close()


@pytest.fixture(autouse=True)
def _no_retry_pauses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service, "RETRY_DELAYS_S", (0.0,))


async def _upload(s3: S3Client, key: str, data: bytes) -> None:
    await s3.upload_file(key, data, "application/octet-stream")


async def _seed(
    session_factory: async_sessionmaker[AsyncSession],
    s3: S3Client,
    redis: ArqRedis,
) -> Seeded:
    world = await make_world(session_factory)
    tag = uuid.uuid4().hex[:8]
    surname = f"Ivanenko{tag}"
    email = f"ivanenko{tag}@example.org"
    login = f"ivanenko{tag}"
    now = datetime.now(UTC)
    a = world.tenant_a

    file_key = f"homework/{a}/{uuid.uuid4()}/{surname}_dz3.py"
    project_dir = f"homework/{a}/{uuid.uuid4()}"
    project_key = f"{project_dir}/{surname}_project.tar.gz"
    snapshot_key = f"{project_dir}/snapshot.zip"
    test_key = f"homework/{a}/{uuid.uuid4()}/answers.json"
    file_bytes = b"def total(items):\n    return sum(items)\n"
    project_bytes = hashlib.sha256(tag.encode()).digest() * 64
    test_bytes = b'{"answers": {"q1": ["a"]}}'
    for key, data in (
        (file_key, file_bytes),
        (project_key, project_bytes),
        (snapshot_key, b"snapshot"),
        (test_key, test_bytes),
    ):
        await _upload(s3, key, data)

    async with session_factory() as session:
        student = Student(
            tenant_id=a,
            external_id=f"{login}@school.example",
            display_name=f"Petro {surname}",
            metadata_={"full_name": f"Petro {surname}", "group": "3A"},
            mentor_preferences=f"Call me {surname}, short answers please",
            preferred_language="ukr",
        )
        session.add(student)
        await session.flush()
        credential = StudentCredential(
            student_id=student.id,
            tenant_id=a,
            login=login,
            password_hash=hash_password(PASSWORD),
            recovery_email=email,
            recovery_email_confirmed_at=now,
        )
        session.add(credential)
        await session.flush()
        for purpose in ("password_reset", "email_confirm"):
            session.add(
                StudentCredentialToken(
                    credential_id=credential.id,
                    purpose=purpose,
                    token_hash=uuid.uuid4().hex + uuid.uuid4().hex,
                    expires_at=now,
                )
            )
        signup_common: dict[str, Any] = {
            "tenant_id": a,
            "course_node_id": world.course,
            "password_hash": "x",
            "adult_confirmed_at": now,
            "terms_version": "1.2",
            "text_sha256": "a" * 64,
            "expires_at": now,
        }
        session.add_all(
            [
                PortalSignup(  # confirmed: became this student
                    login=login,
                    email=email,
                    display_name=f"Petro {surname}",
                    token_hash=uuid.uuid4().hex + uuid.uuid4().hex,
                    confirmed_at=now,
                    student_id=student.id,
                    **signup_common,
                ),
                PortalSignup(  # pending, with the student's address
                    login=f"{login}-again",
                    email=email,
                    token_hash=uuid.uuid4().hex + uuid.uuid4().hex,
                    **signup_common,
                ),
            ]
        )
        stranger = PortalSignup(
            login=f"stranger-{tag}",
            email=f"stranger-{tag}@example.org",
            token_hash=uuid.uuid4().hex + uuid.uuid4().hex,
            **signup_common,
        )
        session.add(stranger)
        session.add(
            StudentEnrollment(student_id=student.id, course_node_id=world.course)
        )
        doc = AuthoredDocument(
            course_node_id=world.child,
            course_root_id=world.course,
            source_type="text",
            source_url=f"https://example.com/{tag}",
            task_type="task",
            language="ukr",
            content_hash="v1",
        )
        session.add(doc)
        await session.flush()

        def submission(key: str, name: str, data: bytes, **extra: Any) -> Any:
            extra.setdefault("status", "completed")
            extra.setdefault("review_markdown", REVIEW_TEXT)
            extra.setdefault("review_result", {"verdict": VERDICT})
            return HomeworkSubmission(
                tenant_id=a,
                student_id=student.id,
                course_node_id=world.course,
                node_id=world.child,
                authored_document_id=doc.id,
                file_url=s3.get_object_url(key),
                file_type="text/plain",
                original_filename=name,
                file_hash=hashlib.sha256(data).hexdigest(),
                score=90,
                **extra,
            )

        file_sub = submission(
            file_key,
            f"{surname}_dz3.py",
            file_bytes,
            student_note=f"{surname}: please check the edge cases",
            task_version="v1",
            # The remark's place, as text_result._place_of and
            # review_assembler._position_line write it.
            review_result={
                "verdict": VERDICT,
                "remarks": {
                    "c2": {"position": {"kind": "file", "value": f"{surname}_dz3.py:1"}}
                },
            },
            review_markdown=f"{REVIEW_TEXT}\n\n*файл {surname}_dz3.py:1*\n{REMARK}",
        )
        project_sub = submission(
            project_key,
            f"{surname}_project.tar.gz",
            project_bytes,
            snapshot_key=snapshot_key,
            status="delivered",
            # A path inside the archive is the work's: it stays as it is.
            snapshot_manifest={"included": [{"path": ARCHIVE_MEMBER}]},
            review_result={
                "verdict": VERDICT,
                "remarks": {
                    "c1": {"position": {"kind": "file", "value": f"{ARCHIVE_MEMBER}:3"}}
                },
            },
        )
        test_sub = submission(test_key, "answers.json", test_bytes)
        session.add_all([file_sub, project_sub, test_sub])
        await session.flush()
        job = Job(
            tenant_id=a,
            job_type=JobType.HOMEWORK_PROCESSING.value,
            subject_type="homework_submission",
            subject_id=file_sub.id,
            input_params={"submission_id": str(file_sub.id)},
        )
        session.add(job)
        await session.flush()
        file_sub.job_id = job.id
        call = ExternalServiceCall(
            job_id=job.id,
            action="criteria_evaluation",
            strategy="default",
            input_text=f"=== {surname}_dz3.py ===\n{file_bytes.decode()}",
            output_text=json.dumps(
                {
                    "items": [
                        {
                            "id": "c2",
                            "verdict": "not_met",
                            "quote_file": f"{surname}_dz3.py",
                            "quote_lines": [1, 1],
                        }
                    ]
                }
            ),
        )
        session.add(call)
        await session.flush()
        session.add(
            SubmissionCriterionVerdict(
                tenant_id=a,
                submission_id=file_sub.id,
                criteria_layer="model",
                criteria_source_id=uuid.uuid4(),
                item_id="c1",
                item_kind="criterion",
                weight="must",
                verdict="met",
                model_verdict="met",
                quote="def total(items):",
                quote_file=f"{surname}_dz3.py",
                quote_line_start=1,
                quote_line_end=1,
            )
        )
        question = RemarkComment(
            tenant_id=a,
            student_id=student.id,
            authored_document_id=doc.id,
            task_version="v1",
            submission_id=file_sub.id,
            item_id="c1",
            author="student",
            kind="question",
            body=f"Why is this wrong? — {surname}",
        )
        session.add(question)
        await session.flush()
        session.add(
            RemarkComment(
                tenant_id=a,
                student_id=student.id,
                authored_document_id=doc.id,
                task_version="v1",
                submission_id=file_sub.id,
                item_id="c1",
                parent_id=question.id,
                author="mentor",
                kind="answer",
                body="An empty list must return zero.",
            )
        )
        session.add(
            StudentFeedback(
                tenant_id=a,
                student_id=student.id,
                target_kind="review",
                target_id=file_sub.id,
                kind="touch",
                value="helped",
                text=f"thanks, {surname}",
            )
        )
        # Billing: two purchases at different prices (the first partly spent),
        # a gift, a test purchase; a student rule paid by the author.
        account = await billing_accounts.get_or_create_student_account(
            session, tenant_id=a, student_id=student.id, actor=ACTOR
        )
        cheap = await ledger.credit_purchase(
            session,
            account_id=account.id,
            units=100,
            amount_paid_minor=500,
            currency="EUR",
            provider="creem",
            provider_transaction_id=f"ord_a_{tag}",
            provider_line_id=f"line_a_{tag}",
            now=now,
        )
        dear = await ledger.credit_purchase(
            session,
            account_id=account.id,
            units=300,
            amount_paid_minor=2000,
            currency="EUR",
            provider="creem",
            provider_transaction_id=f"ord_b_{tag}",
            provider_line_id=f"line_b_{tag}",
            now=now,
        )
        gift = await ledger.credit_admin(
            session, account_id=account.id, units=50, reason="pilot", actor=ACTOR
        )
        test = await ledger.credit_purchase(
            session,
            account_id=account.id,
            units=20,
            amount_paid_minor=100,
            currency="EUR",
            provider="creem",
            provider_transaction_id=f"ord_t_{tag}",
            provider_line_id=f"line_t_{tag}",
            now=now,
        )
        await testmark.mark(
            session, batch_id=test.batch.id, origin=MarkOrigin.CREDIT, now=now
        )
        await ledger.reserve(
            session,
            action_kind=ActionKind.REVIEW,
            action_key=str(file_sub.id),
            account_id=account.id,
            units=40,
            now=now,
        )
        await ledger.settle(
            session,
            action_kind=ActionKind.REVIEW,
            action_key=str(file_sub.id),
            fact_units=40,
            beneficiary_account_id=account.id,
            payer_source=PayerSource.DEFAULT,
            now=now,
        )
        await billing_admin.create_payment_rule(
            session,
            actor=ACTOR,
            tenant_id=a,
            scope=RuleScope.STUDENT,
            action_kind=ActionKind.REVIEW,
            student_id=student.id,
        )
        await session.commit()

    limiter = RedisRateLimiter(redis)
    rule = RateLimit(limit=100, window_s=600)
    await limiter.hit("login_by_email_email", email, rule)
    await limiter.hit("join_course_student", str(student.id), rule)

    return Seeded(
        world=world,
        surname=surname,
        email=email,
        login=login,
        student_id=student.id,
        account_id=account.id,
        file_sub=file_sub.id,
        project_sub=project_sub.id,
        test_sub=test_sub.id,
        old_keys={
            file_sub.id: file_key,
            project_sub.id: project_key,
            test_sub.id: test_key,
        },
        contents={
            file_sub.id: file_bytes,
            project_sub.id: project_bytes,
            test_sub.id: test_bytes,
        },
        snapshot_key=snapshot_key,
        batches={
            "cheap": cheap.batch.id,
            "dear": dear.batch.id,
            "gift": gift.batch.id,
            "test": test.batch.id,
        },
        stranger_signup=stranger.id,
        job_id=job.id,
        call_id=call.id,
        accounts=[account.id],
    )


@pytest.fixture()
async def seeded(
    session_factory: async_sessionmaker[AsyncSession],
    s3_client: S3Client,
    arq_redis: ArqRedis,
) -> AsyncIterator[Seeded]:
    made = await _seed(session_factory, s3_client, arq_redis)
    yield made
    async with session_factory() as session:
        # Jobs outlive their tenant (SET NULL); the register rows point at them.
        await session.execute(
            delete(ExternalServiceCall).where(ExternalServiceCall.job_id == made.job_id)
        )
        await session.execute(
            update(HomeworkSubmission)
            .where(HomeworkSubmission.job_id == made.job_id)
            .values(job_id=None)
        )
        await session.execute(delete(Job).where(Job.id == made.job_id))
        await session.commit()
    for obj in await s3_client.list_objects(f"homework/{made.world.tenant_a}/"):
        await s3_client.delete_object(obj["key"])
    await drop_billing_of_tenant(
        session_factory, made.world.tenant_a, also_accounts=made.accounts
    )
    await drop_world(session_factory, made.world)


async def _run(
    session_factory: async_sessionmaker[AsyncSession],
    s3: S3Client,
    redis: ArqRedis,
    seeded: Seeded,
    *,
    dry_run: bool = False,
    tenant: str | None = None,
) -> DeletionReport:
    return await delete_student(
        session_factory,
        s3,
        redis,
        tenant=tenant or str(seeded.world.tenant_a),
        student_id=seeded.student_id,
        actor=ACTOR,
        reason=REASON,
        dry_run=dry_run,
    )


# ── Probes ────────────────────────────────────────────────────────────────


async def _table_counts(
    session_factory: async_sessionmaker[AsyncSession],
) -> dict[str, int]:
    async with session_factory() as session:
        tables = (
            await session.execute(
                text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
                )
            )
        ).scalars()
        return {
            t: int(
                (
                    # The names come from the catalog, not from input.
                    await session.execute(text(f'SELECT count(*) FROM "{t}"'))  # noqa: S608
                ).scalar_one()
            )
            for t in sorted(tables)
        }


async def _db_hits(
    session_factory: async_sessionmaker[AsyncSession], needles: tuple[str, ...]
) -> dict[str, int]:
    """Every text-like column of every table that holds one of ``needles``."""
    hits: dict[str, int] = {}
    async with session_factory() as session:
        columns = (
            await session.execute(
                text(
                    "SELECT c.table_name, c.column_name "
                    "FROM information_schema.columns c "
                    "JOIN information_schema.tables t "
                    "ON t.table_name = c.table_name "
                    "AND t.table_schema = c.table_schema "
                    "WHERE c.table_schema = 'public' AND t.table_type = 'BASE TABLE' "
                    "AND c.data_type = ANY(:types)"
                ),
                {"types": list(_TEXT_TYPES)},
            )
        ).tuples()
        for table, column in columns:
            # Table and column names come from the catalog, not from input.
            probe = text(
                f'SELECT count(*) FROM "{table}" WHERE "{column}"::text ILIKE :p'  # noqa: S608
            )
            for needle in needles:
                found = int(
                    (await session.execute(probe, {"p": f"%{needle}%"})).scalar_one()
                )
                if found:
                    key = f"{table}.{column}"
                    hits[key] = hits.get(key, 0) + found
    return hits


async def _storage_hits(s3: S3Client, seeded: Seeded) -> list[str]:
    keys = [
        o["key"] for o in await s3.list_objects(f"homework/{seeded.world.tenant_a}/")
    ]
    return [k for k in keys if seeded.surname.lower() in k.lower()]


async def _redis_hits(redis: ArqRedis, seeded: Seeded) -> list[str]:
    personal = {
        counter_key("login_by_email_email", seeded.email),
        counter_key("join_course_student", str(seeded.student_id)),
    }
    stored = {k.decode() for k in await redis.keys(f"{KEY_PREFIX}*")}
    raw = [k for k in stored if any(n.lower() in k.lower() for n in seeded.needles)]
    return sorted((stored & personal) | set(raw))


# ── (а) the dry run ───────────────────────────────────────────────────────


async def test_a_dry_run_writes_nothing_and_shows_refunds(
    session_factory: async_sessionmaker[AsyncSession],
    s3_client: S3Client,
    arq_redis: ArqRedis,
    seeded: Seeded,
) -> None:
    tables = await _table_counts(session_factory)
    stored = await s3_client.list_objects(f"homework/{seeded.world.tenant_a}/")
    redis_keys = sorted(await arq_redis.keys("*"))

    report = await _run(session_factory, s3_client, arq_redis, seeded, dry_run=True)

    assert await _table_counts(session_factory) == tables
    assert await s3_client.list_objects(f"homework/{seeded.world.tenant_a}/") == stored
    assert sorted(await arq_redis.keys("*")) == redis_keys
    async with session_factory() as session:
        student = await session.get(Student, seeded.student_id)
        assert student is not None and student.deleted_at is None

    refunds = {b.batch_id: (b.kind, b.unused, b.refund_minor) for b in report.batches}
    assert refunds == {
        # 100 units for 500, 40 spent: 500 x 60 / 100.
        seeded.batches["cheap"]: ("purchase", 60, 300),
        seeded.batches["dear"]: ("purchase", 300, 2000),
        seeded.batches["gift"]: ("gift", 50, 0),
        seeded.batches["test"]: ("test", 20, 0),
    }
    assert report.rows("student_credential_tokens") == 2
    assert report.rows("portal_signups") == 2
    assert report.rows("storage") == 2  # the file and the archive; not answers.json
    assert {
        (p.place, p.fields.split(":")[0]): p.rows
        for p in report.places
        if p.unit == "occurrence(s)"
    } == {
        ("homework_submissions", "review_result"): 1,
        ("homework_submissions", "review_markdown"): 1,
        ("submission_criterion_verdicts", "quote_file"): 1,
    }
    assert report.rows("external_service_calls") == 1
    assert report.rows("redis") == 2
    assert report.rows("billing_accounts") == 1
    assert report.rows("billing_payment_rules") == 1
    assert (report.unfinished_submissions, report.active_reserves) == (0, 0)

    out = student_admin.render(report)
    assert "dry run: nothing written" in out
    assert "refund 300 EUR" in out and "refund 2000 EUR" in out
    assert "total refund 2300 EUR" in out
    assert not any(n.lower() in out.lower() for n in seeded.needles)


async def test_a_dry_run_lists_the_same_confirmed_email_elsewhere(
    session_factory: async_sessionmaker[AsyncSession],
    s3_client: S3Client,
    arq_redis: ArqRedis,
    seeded: Seeded,
) -> None:
    async with session_factory() as session:
        twin = Student(tenant_id=seeded.world.tenant_b, external_id="twin")
        session.add(twin)
        await session.flush()
        session.add(
            StudentCredential(
                student_id=twin.id,
                tenant_id=seeded.world.tenant_b,
                login="twin",
                password_hash="x",
                recovery_email=seeded.email.upper(),
                recovery_email_confirmed_at=datetime.now(UTC),
            )
        )
        await session.commit()

    report = await _run(session_factory, s3_client, arq_redis, seeded, dry_run=True)

    assert report.same_email_elsewhere == [(twin.id, seeded.world.tenant_b)]


# ── (б) no way in ─────────────────────────────────────────────────────────


async def test_b_no_sign_in_after_the_deletion(
    session_factory: async_sessionmaker[AsyncSession],
    s3_client: S3Client,
    arq_redis: ArqRedis,
    seeded: Seeded,
) -> None:
    by_login = {
        "tenant_id": str(seeded.world.tenant_a),
        "login": seeded.login,
        "password": PASSWORD,
    }
    by_email = {"email": seeded.email, "password": PASSWORD}
    async with app_client(seeded.world, session_factory, FakeArq()) as client:
        before = await client.post("/api/v1/portal/login", json=by_login)
        assert before.status_code == 200, before.text
        token = before.json()["access_token"]
        assert (
            await client.get("/api/v1/portal/me", headers=auth(token))
        ).status_code == 200
        assert (
            await client.post("/api/v1/portal/login-by-email", json=by_email)
        ).status_code == 200

        await _run(session_factory, s3_client, arq_redis, seeded)

        assert (
            await client.post("/api/v1/portal/login", json=by_login)
        ).status_code == 401
        assert (
            await client.post("/api/v1/portal/login-by-email", json=by_email)
        ).status_code == 401
        assert (
            await client.get("/api/v1/portal/me", headers=auth(token))
        ).status_code == 401

    async with session_factory() as session:
        signups = list(
            (
                await session.execute(
                    select(PortalSignup.id).where(
                        PortalSignup.tenant_id == seeded.world.tenant_a
                    )
                )
            ).scalars()
        )
        tokens = await session.execute(
            select(func.count())
            .select_from(StudentCredentialToken)
            .join(StudentCredential)
            .where(StudentCredential.student_id == seeded.student_id)
        )
    assert signups == [seeded.stranger_signup]
    assert tokens.scalar_one() == 0


async def test_b_a_recovery_link_used_meanwhile_does_not_deadlock(
    session_factory: async_sessionmaker[AsyncSession],
    s3_client: S3Client,
    arq_redis: ArqRedis,
    seeded: Seeded,
) -> None:
    """Both take the login first, then its tokens: the deletion waits for the
    recovery route and goes through."""
    waiting = text(
        "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
        "AND datname = current_database()"
    )
    async with session_factory() as route, session_factory() as probe:
        credential = await StudentCredentialRepository(route).get_by_student_id(
            seeded.student_id, for_update=True
        )
        assert credential is not None
        deletion = asyncio.create_task(
            _run(session_factory, s3_client, arq_redis, seeded)
        )
        for _ in range(500):
            if deletion.done() or await probe.scalar(waiting):
                break
            await probe.rollback()  # a fresh pg_stat_activity snapshot
            await asyncio.sleep(0.02)
        assert not deletion.done()
        await StudentCredentialTokenRepository(route).burn_unused(credential.id)
        await route.commit()
    report = await asyncio.wait_for(deletion, timeout=30)
    assert report.rows("student_credential_tokens") == 2


# ── (в) the marker row ────────────────────────────────────────────────────


async def test_c_the_student_row_is_a_marker_and_enrollments_are_gone(
    session_factory: async_sessionmaker[AsyncSession],
    s3_client: S3Client,
    arq_redis: ArqRedis,
    seeded: Seeded,
) -> None:
    report = await _run(session_factory, s3_client, arq_redis, seeded)

    marker = f"deleted-{seeded.student_id}"
    async with session_factory() as session:
        student = await session.get(Student, seeded.student_id)
        credential = (
            await session.execute(
                select(StudentCredential).where(
                    StudentCredential.student_id == seeded.student_id
                )
            )
        ).scalar_one()
        enrollments = (
            await session.execute(
                select(func.count()).where(
                    StudentEnrollment.student_id == seeded.student_id
                )
            )
        ).scalar_one()
    assert student is not None and student.deleted_at is not None
    assert (
        student.external_id,
        student.display_name,
        student.metadata_,
        student.mentor_preferences,
    ) == (marker, None, None, None)
    assert (credential.login, credential.is_active, credential.recovery_email) == (
        marker,
        False,
        None,
    )
    assert credential.recovery_email_confirmed_at is None
    assert enrollments == 0
    assert report.rows("student_enrollments") == 1
    assert report.failed_steps == []


async def test_c_the_openings_go_and_another_students_stay(
    session_factory: async_sessionmaker[AsyncSession],
    s3_client: S3Client,
    arq_redis: ArqRedis,
    seeded: Seeded,
) -> None:
    """Which materials the student opened: counted by the dry run, then gone."""
    course = seeded.world.course
    async with session_factory() as session:
        materials = [
            AuthoredDocument(
                course_node_id=course,
                course_root_id=course,
                source_type="text",
                source_url=f"https://example.test/{name}",
            )
            for name in ("one", "two")
        ]
        classmate = Student(tenant_id=seeded.world.tenant_a, external_id="classmate")
        session.add_all([*materials, classmate])
        await session.flush()
        opened = [material.id for material in materials]
        session.add_all(
            MaterialOpening(student_id=student, authored_document_id=document)
            for student in (seeded.student_id, classmate.id)
            for document in opened
        )
        await session.commit()

    async def left() -> dict[uuid.UUID, int]:
        async with session_factory() as session:
            rows = await session.execute(
                select(MaterialOpening.student_id, func.count())
                .where(MaterialOpening.authored_document_id.in_(opened))
                .group_by(MaterialOpening.student_id)
            )
            return {student: count for student, count in rows.tuples()}

    dry = await _run(session_factory, s3_client, arq_redis, seeded, dry_run=True)
    assert dry.rows("material_openings") == 2
    assert "material_openings" in student_admin.render(dry)
    assert await left() == {seeded.student_id: 2, classmate.id: 2}

    report = await _run(session_factory, s3_client, arq_redis, seeded)
    assert report.rows("material_openings") == 2
    assert await left() == {classmate.id: 2}


# ── (г) the work stays ────────────────────────────────────────────────────


async def test_d_what_the_doors_decided_of_a_work_stays(
    session_factory: async_sessionmaker[AsyncSession],
    s3_client: S3Client,
    arq_redis: ArqRedis,
    seeded: Seeded,
) -> None:
    """A copy taken at 0 names the earlier work with no foreign key: the
    deletion goes its usual way, and the two rows still tell of each other."""
    kept = (0, seeded.file_sub)
    async with session_factory() as session:
        await session.execute(
            update(HomeworkSubmission)
            .where(HomeworkSubmission.id == seeded.project_sub)
            .values(price_cap_units=kept[0], copy_of_submission_id=kept[1])
        )
        await session.commit()

    report = await _run(session_factory, s3_client, arq_redis, seeded)

    assert not report.dry_run
    async with session_factory() as session:
        copy = await session.get(HomeworkSubmission, seeded.project_sub)
        student = await session.get(Student, seeded.student_id)
        assert await session.get(HomeworkSubmission, seeded.file_sub) is not None
    assert copy is not None
    assert (copy.price_cap_units, copy.copy_of_submission_id) == kept
    assert student is not None
    assert student.deleted_at is not None


async def test_d_the_work_stays_and_the_personal_texts_go(
    session_factory: async_sessionmaker[AsyncSession],
    s3_client: S3Client,
    arq_redis: ArqRedis,
    seeded: Seeded,
) -> None:
    tables = await _table_counts(session_factory)

    await _run(session_factory, s3_client, arq_redis, seeded)

    after = await _table_counts(session_factory)
    for table in (
        "homework_submissions",
        "submission_criterion_verdicts",
        "submission_explanations",
        "remark_comments",
        "student_feedback",
        "billing_movements",
        "billing_batches",
        "billing_consents",
    ):
        assert after[table] == tables[table], table
    async with session_factory() as session:
        subs = {
            s.id: s
            for s in (
                await session.execute(
                    select(HomeworkSubmission).where(
                        HomeworkSubmission.student_id == seeded.student_id
                    )
                )
            ).scalars()
        }
        verdict = (
            await session.execute(
                select(SubmissionCriterionVerdict).where(
                    SubmissionCriterionVerdict.submission_id == seeded.file_sub
                )
            )
        ).scalar_one()
        comments = {
            c.author: c.body
            for c in (
                await session.execute(
                    select(RemarkComment).where(
                        RemarkComment.student_id == seeded.student_id
                    )
                )
            ).scalars()
        }
        feedback = (
            await session.execute(
                select(StudentFeedback).where(
                    StudentFeedback.student_id == seeded.student_id
                )
            )
        ).scalar_one()

    file_sub, project, test = (
        subs[seeded.file_sub],
        subs[seeded.project_sub],
        subs[seeded.test_sub],
    )
    assert (file_sub.original_filename, file_sub.student_note) == (
        "submission.py",
        None,
    )
    assert project.original_filename == "submission.tar.gz"
    assert test.original_filename == "answers.json"  # the platform's own name
    assert s3_client.extract_key(test.file_url) == seeded.old_keys[seeded.test_sub]
    assert project.snapshot_key == seeded.snapshot_key
    assert file_sub.review_markdown == (
        f"{REVIEW_TEXT}\n\n*файл submission.py:1*\n{REMARK}"
    )
    assert file_sub.review_result == {
        "verdict": VERDICT,
        "remarks": {"c2": {"position": {"kind": "file", "value": "submission.py:1"}}},
    }
    # The archive's own paths are the work: untouched.
    assert project.snapshot_manifest == {"included": [{"path": ARCHIVE_MEMBER}]}
    assert project.review_result is not None
    assert project.review_result["remarks"]["c1"]["position"]["value"] == (
        f"{ARCHIVE_MEMBER}:3"
    )
    async with session_factory() as session:
        call = await session.get(ExternalServiceCall, seeded.call_id)
    assert call is not None
    assert (call.input_text, call.output_text) == (DELETED_TEXT, DELETED_TEXT)
    assert (file_sub.score, file_sub.status, project.status) == (
        90,
        "completed",
        "delivered",
    )
    assert (verdict.quote, verdict.quote_file) == ("def total(items):", "submission.py")
    assert comments == {
        "student": DELETED_TEXT,
        "mentor": "An empty list must return zero.",
    }
    assert (feedback.text, feedback.value) == (None, "helped")

    # The renamed objects hold the very same bytes.
    for sub_id in (seeded.file_sub, seeded.project_sub, seeded.test_sub):
        key = s3_client.extract_key(subs[sub_id].file_url)
        assert key is not None
        body = await s3_client.get_object(key)
        assert (
            hashlib.sha256(body).hexdigest()
            == hashlib.sha256(seeded.contents[sub_id]).hexdigest()
        )
        assert subs[sub_id].file_hash == hashlib.sha256(body).hexdigest()
    assert await s3_client.get_object(seeded.snapshot_key) == b"snapshot"


# ── (ґ) nothing left anywhere ─────────────────────────────────────────────


async def test_e_nothing_personal_is_left_anywhere(
    session_factory: async_sessionmaker[AsyncSession],
    s3_client: S3Client,
    arq_redis: ArqRedis,
    seeded: Seeded,
) -> None:
    # The probe sees what it looks for: before, every class of place answers.
    before = await _db_hits(session_factory, seeded.needles)
    for place in (
        "students.external_id",
        "students.display_name",
        "students.metadata",
        "students.mentor_preferences",
        "student_credentials.login",
        "student_credentials.recovery_email",
        "portal_signups.email",
        "homework_submissions.original_filename",
        "homework_submissions.file_url",
        "homework_submissions.student_note",
        "submission_criterion_verdicts.quote_file",
        "homework_submissions.review_result",
        "homework_submissions.review_markdown",
        "external_service_calls.input_text",
        "external_service_calls.output_text",
        "remark_comments.body",
        "student_feedback.text",
    ):
        assert before.get(place, 0) > 0, place
    assert len(await _storage_hits(s3_client, seeded)) == 2
    assert len(await _redis_hits(arq_redis, seeded)) == 2

    await _run(session_factory, s3_client, arq_redis, seeded)

    assert await _db_hits(session_factory, seeded.needles) == {}
    assert await _storage_hits(s3_client, seeded) == []
    assert await _redis_hits(arq_redis, seeded) == []
    keys = sorted(
        o["key"]
        for o in await s3_client.list_objects(f"homework/{seeded.world.tenant_a}/")
    )
    assert sorted(k.rsplit("/", 1)[1] for k in keys) == [
        "answers.json",
        "snapshot.zip",
        "submission.py",
        "submission.tar.gz",
    ]


# ── (д) billing ───────────────────────────────────────────────────────────


async def test_f_billing_is_closed_and_a_second_run_is_refused(
    session_factory: async_sessionmaker[AsyncSession],
    s3_client: S3Client,
    arq_redis: ArqRedis,
    seeded: Seeded,
) -> None:
    await _run(session_factory, s3_client, arq_redis, seeded)

    async with session_factory() as session:
        account = await session.get(BillingAccount, seeded.account_id)
        rule = (
            await session.execute(
                select(BillingPaymentRule).where(
                    BillingPaymentRule.student_id == seeded.student_id
                )
            )
        ).scalar_one()
    assert account is not None
    assert (account.status, account.tenant_id, account.student_id) == (
        "closed",
        None,
        None,
    )
    assert account.anonymized_at is not None
    assert rule.active is False

    tables = await _table_counts(session_factory)
    stored = await s3_client.list_objects(f"homework/{seeded.world.tenant_a}/")
    with pytest.raises(DeletionRefusedError, match="already deleted at"):
        await _run(session_factory, s3_client, arq_redis, seeded)
    assert await _table_counts(session_factory) == tables
    assert await s3_client.list_objects(f"homework/{seeded.world.tenant_a}/") == stored


# ── (е) the author's screen ───────────────────────────────────────────────


async def test_g_the_author_screen_answers_404(
    session_factory: async_sessionmaker[AsyncSession],
    s3_client: S3Client,
    arq_redis: ArqRedis,
    seeded: Seeded,
) -> None:
    path = f"/api/v1/students/{seeded.student_id}/submissions"
    async with app_client(seeded.world, session_factory, FakeArq()) as client:
        assert (await client.get(path)).status_code == 200
        await _run(session_factory, s3_client, arq_redis, seeded)
        assert (await client.get(path)).status_code == 404


# ── (є) refusals ──────────────────────────────────────────────────────────


def _cli(*args: str) -> list[str]:
    return ["delete", *args, "--actor", ACTOR]


async def _main(argv: list[str]) -> int:
    """The script as an operator runs it: its own event loop and engine."""
    return await asyncio.to_thread(student_admin.main, argv)


def _delete_line(seeded: Seeded) -> list[str]:
    """The operator's ``delete`` line for the seeded student, with no mode flag."""
    a, sid = str(seeded.world.tenant_a), str(seeded.student_id)
    return _cli("--tenant", a, "--student", sid, "--reason", REASON)


@pytest.mark.parametrize("short", ["--e", "--exec"])
def test_delete_takes_no_abbreviation_of_execute(short: str) -> None:
    argv = _cli("--tenant", "t", "--student", str(uuid.uuid4()), "--reason", REASON)
    with pytest.raises(SystemExit) as stopped:
        student_admin.build_parser().parse_args([*argv, short])
    assert stopped.value.code == 2


@pytest.mark.parametrize("flags", [[], ["--dry-run"]], ids=["no-flag", "dry-run"])
async def test_delete_without_execute_is_a_dry_run(
    session_factory: async_sessionmaker[AsyncSession],
    s3_client: S3Client,
    arq_redis: ArqRedis,
    seeded: Seeded,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
) -> None:
    tables = await _table_counts(session_factory)
    before = await _untouched(session_factory, s3_client, seeded)

    assert await _main(_delete_line(seeded) + flags) == 0

    out = capsys.readouterr().out
    assert "dry run: nothing written" in out
    assert out.splitlines()[-1] == student_admin.HOW_TO_EXECUTE
    assert await _table_counts(session_factory) == tables
    assert await _untouched(session_factory, s3_client, seeded) == before


async def test_delete_with_execute_deletes(
    session_factory: async_sessionmaker[AsyncSession],
    s3_client: S3Client,
    arq_redis: ArqRedis,
    seeded: Seeded,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert await _main([*_delete_line(seeded), "--execute"]) == 0

    out = capsys.readouterr().out
    head = f"student {seeded.student_id}  tenant {seeded.world.tenant_a}  deleted"
    assert head in out.splitlines()
    assert student_admin.HOW_TO_EXECUTE not in out
    async with session_factory() as session:
        student = await session.get(Student, seeded.student_id)
    assert student is not None and student.deleted_at is not None


async def test_delete_with_dry_run_and_execute_is_a_usage_error(
    session_factory: async_sessionmaker[AsyncSession],
    s3_client: S3Client,
    arq_redis: ArqRedis,
    seeded: Seeded,
) -> None:
    tables = await _table_counts(session_factory)
    before = await _untouched(session_factory, s3_client, seeded)

    with pytest.raises(SystemExit) as stopped:
        await _main([*_delete_line(seeded), "--dry-run", "--execute"])

    assert stopped.value.code == 2
    assert await _table_counts(session_factory) == tables
    assert await _untouched(session_factory, s3_client, seeded) == before


async def test_h_refusals_each_say_their_own_reason(
    session_factory: async_sessionmaker[AsyncSession],
    s3_client: S3Client,
    arq_redis: ArqRedis,
    seeded: Seeded,
    capsys: pytest.CaptureFixture[str],
) -> None:
    a, b = str(seeded.world.tenant_a), str(seeded.world.tenant_b)
    sid = str(seeded.student_id)
    tables = await _table_counts(session_factory)
    cases = [
        (
            [
                *_cli(
                    "--tenant", a, "--student", str(uuid.uuid4()), "--reason", REASON
                ),
                "--execute",
            ],
            "not found",
        ),
        (
            [*_cli("--tenant", b, "--student", sid, "--reason", REASON), "--execute"],
            "belongs to another tenant",
        ),
        (
            [
                *_cli("--tenant", a, "--student", sid),
                *("--reason", f"asked by {seeded.email}", "--execute"),
            ],
            "holds '@'",
        ),
        (
            _cli("--tenant", a, "--student", sid, "--reason", "x@y", "--dry-run"),
            "holds '@'",
        ),
    ]
    for argv, said in cases:
        assert await _main(argv) == 1, argv
        err = capsys.readouterr().err
        assert said in err, (argv, err)
        assert not any(n.lower() in err.lower() for n in seeded.needles)
    assert await _table_counts(session_factory) == tables

    await _run(session_factory, s3_client, arq_redis, seeded)
    tables = await _table_counts(session_factory)
    assert await _main([*_delete_line(seeded), "--execute"]) == 1
    assert "already deleted at" in capsys.readouterr().err
    assert await _table_counts(session_factory) == tables


async def test_h_an_unfinished_submission_refuses_the_run(
    session_factory: async_sessionmaker[AsyncSession],
    s3_client: S3Client,
    arq_redis: ArqRedis,
    seeded: Seeded,
) -> None:
    async with session_factory() as session:
        await session.execute(
            update(HomeworkSubmission)
            .where(HomeworkSubmission.id == seeded.project_sub)
            .values(status="reviewing")
        )
        await session.commit()
    dry = await _run(session_factory, s3_client, arq_redis, seeded, dry_run=True)
    assert dry.unfinished_submissions == 1
    tables = await _table_counts(session_factory)

    with pytest.raises(DeletionRefusedError, match="1 unfinished submission"):
        await _run(session_factory, s3_client, arq_redis, seeded)

    assert await _table_counts(session_factory) == tables
    assert len(await _storage_hits(s3_client, seeded)) == 2


async def _untouched(
    session_factory: async_sessionmaker[AsyncSession],
    s3: S3Client,
    seeded: Seeded,
) -> tuple[object, ...]:
    """What a refused run must leave as it was: the student, the sign-in, the
    enrollments, the billing account's status and the stored file names."""
    async with session_factory() as session:
        student = await session.get(Student, seeded.student_id)
        account = await session.get(BillingAccount, seeded.account_id)
        credentials = (
            await session.execute(
                select(func.count()).where(
                    StudentCredential.student_id == seeded.student_id
                )
            )
        ).scalar_one()
        enrollments = (
            await session.execute(
                select(func.count()).where(
                    StudentEnrollment.student_id == seeded.student_id
                )
            )
        ).scalar_one()
    assert student is not None and account is not None
    names = sorted(
        o["key"] for o in await s3.list_objects(f"homework/{seeded.world.tenant_a}/")
    )
    return (
        student.deleted_at,
        student.external_id,
        student.display_name,
        credentials,
        enrollments,
        account.status,
        account.anonymized_at,
        names,
    )


async def test_h_an_active_reserve_refuses_the_run(
    session_factory: async_sessionmaker[AsyncSession],
    s3_client: S3Client,
    arq_redis: ArqRedis,
    seeded: Seeded,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # An action in flight holds units on the student's account: no submission
    # is unfinished, so only the reserve can refuse the run.
    key = str(uuid.uuid4())
    async with session_factory() as session:
        held = await ledger.reserve(
            session,
            action_kind=ActionKind.REVIEW,
            action_key=key,
            account_id=seeded.account_id,
            units=10,
        )
        await session.commit()
    assert held.state == ReservationState.ACTIVE.value
    a, sid = str(seeded.world.tenant_a), str(seeded.student_id)

    dry = await _run(session_factory, s3_client, arq_redis, seeded, dry_run=True)
    assert (dry.active_reserves, dry.unfinished_submissions) == (1, 0)
    assert (
        await _main(
            _cli("--tenant", a, "--student", sid, "--reason", REASON, "--dry-run")
        )
        == 0
    )
    assert "0 unfinished submission(s), 1 active reserve(s)" in capsys.readouterr().out

    tables = await _table_counts(session_factory)
    before = await _untouched(session_factory, s3_client, seeded)
    assert before[0] is None and before[5] == "active"
    assert await _main([*_delete_line(seeded), "--execute"]) == 1
    err = capsys.readouterr().err
    assert "refused:" in err and "1 active reserve(s)" in err
    assert not any(n.lower() in err.lower() for n in seeded.needles)
    with pytest.raises(DeletionRefusedError, match=r"1 active reserve\(s\)"):
        await _run(session_factory, s3_client, arq_redis, seeded)

    assert await _table_counts(session_factory) == tables
    assert await _untouched(session_factory, s3_client, seeded) == before

    # Once the action has ended and its reserve is released, the run goes through.
    async with session_factory() as session:
        await ledger.release(session, action_kind=ActionKind.REVIEW, action_key=key)
        await session.commit()
    report = await _run(session_factory, s3_client, arq_redis, seeded)
    assert not report.dry_run and report.failed_steps == []
    async with session_factory() as session:
        student = await session.get(Student, seeded.student_id)
    assert student is not None and student.deleted_at is not None


def _storage_error(code: str, status: int) -> ClientError:
    response: Any = {
        "Error": {"Code": code},
        "ResponseMetadata": {"HTTPStatusCode": status},
    }
    return ClientError(response, "CopyObject")


@pytest.mark.parametrize(
    "error",
    [
        _storage_error("AccessDenied", 403),
        _storage_error("ServiceUnavailable", 503),
        # Also a 404, but of the whole bucket: a wrong setting, not a lost file.
        _storage_error("NoSuchBucket", 404),
        EndpointConnectionError(endpoint_url="http://storage"),
    ],
    ids=["access", "5xx", "bucket", "network"],
)
async def test_h_a_copy_that_fails_changes_nothing(
    session_factory: async_sessionmaker[AsyncSession],
    s3_client: S3Client,
    arq_redis: ArqRedis,
    seeded: Seeded,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    # The archive's copy fails after the file's succeeded.
    copy_object = s3_client.copy_object

    async def _copy(source_key: str, dest_key: str) -> None:
        if source_key == seeded.old_keys[seeded.project_sub]:
            raise error
        await copy_object(source_key, dest_key)

    monkeypatch.setattr(s3_client, "copy_object", _copy)
    tables = await _table_counts(session_factory)

    with pytest.raises(DeletionRefusedError, match="could not be copied"):
        await _run(session_factory, s3_client, arq_redis, seeded)

    assert await _table_counts(session_factory) == tables
    async with session_factory() as session:
        student = await session.get(Student, seeded.student_id)
        assert student is not None and student.deleted_at is None
    names = [
        o["key"].rsplit("/", 1)[1]
        for o in await s3_client.list_objects(f"homework/{seeded.world.tenant_a}/")
    ]
    assert not any(n.startswith("submission") for n in names)  # copies undone


async def test_finish_storage_removes_an_old_key_left_behind(
    session_factory: async_sessionmaker[AsyncSession],
    s3_client: S3Client,
    arq_redis: ArqRedis,
    seeded: Seeded,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _refuse(*_: object, **__: object) -> None:
        raise OSError("storage down")

    monkeypatch.setattr(s3_client, "delete_object", _refuse)
    report = await _run(session_factory, s3_client, arq_redis, seeded)
    assert report.failed_steps == ["storage"]
    assert len(await _storage_hits(s3_client, seeded)) == 2
    monkeypatch.undo()
    monkeypatch.setattr(service, "RETRY_DELAYS_S", (0.0,))

    done = await finish_storage(
        session_factory,
        s3_client,
        tenant=seeded.world.tenant_a_name,
        student_id=seeded.student_id,
        actor=ACTOR,
    )

    assert (done.removed, done.failed_submission_ids) == (2, [])
    assert await _storage_hits(s3_client, seeded) == []
    assert await s3_client.get_object(seeded.snapshot_key) == b"snapshot"


# ── What stayed after the deletion (completeness, part 1) ─────────────────


@dataclass
class Bench:
    """The seeded world with the few steps the tests below repeat."""

    factory: async_sessionmaker[AsyncSession]
    s3: S3Client
    redis: ArqRedis
    seeded: Seeded

    async def change(self, model: Any, where: Any, **values: Any) -> None:
        async with self.factory() as session:
            await session.execute(update(model).where(where).values(**values))
            await session.commit()

    async def submission(self, submission_id: uuid.UUID, **values: Any) -> Any:
        """The submission as stored, after ``values`` are written to it."""
        if values:
            where = HomeworkSubmission.id == submission_id
            await self.change(HomeworkSubmission, where, **values)
        async with self.factory() as session:
            return await session.get(HomeworkSubmission, submission_id)

    async def run(self, *, dry_run: bool = False) -> DeletionReport:
        return await _run(
            self.factory, self.s3, self.redis, self.seeded, dry_run=dry_run
        )

    async def hits(self) -> dict[str, int]:
        return await _db_hits(self.factory, self.seeded.needles)


@pytest.fixture()
def bench(
    session_factory: async_sessionmaker[AsyncSession],
    s3_client: S3Client,
    arq_redis: ArqRedis,
    seeded: Seeded,
) -> Bench:
    return Bench(session_factory, s3_client, arq_redis, seeded)


async def test_i_the_students_replies_leave_the_later_review(bench: Bench) -> None:
    """The later review repeats an answered reply word for word, twice."""
    surname, later = bench.seeded.surname, bench.seeded.test_sub
    said = f"Why is this wrong? — {surname}\nI ran {surname}_dz3.py"
    review = ReviewStructureV1(
        schema_version="1",
        language="ukr",
        mentor_voice="Good work.",
        replies=[
            Reply(kind="question", said=said, answer="An empty list is allowed."),
            Reply(kind="comment", said="ok", answer="It is ok now."),
            Reply(kind="comment", said="ok", answer="It is ok now."),
        ],
    )
    await bench.submission(
        later,
        review_result=review.model_dump(mode="json"),
        review_markdown=assemble_review(review),
    )

    dry = await bench.run(dry_run=True)
    await bench.run()

    for reply in review.replies:
        reply.said = DELETED_TEXT
    stored = await bench.submission(later)
    assert stored.review_result == review.model_dump(mode="json")
    # Every other word of the review, "ok" in the answers included, stays.
    assert stored.review_markdown == assemble_review(review)
    assert await bench.hits() == {}
    place = "review_result, review_markdown (the student's replies)"
    assert [p.rows for p in dry.places if p.fields == place] == [1]


async def test_i_the_submissions_webhook_address_goes(bench: Bench) -> None:
    """On a submission with no comment, so the comment is not what clears it."""
    url = f"https://school.example/hook?student={bench.seeded.login}"
    await bench.submission(bench.seeded.project_sub, webhook_url=url)

    await bench.run()

    assert (await bench.submission(bench.seeded.project_sub)).webhook_url is None
    assert await bench.hits() == {}


async def test_i_a_common_name_does_not_touch_another_project(bench: Bench) -> None:
    """The student once uploaded ``main.py``; a project of theirs has a file
    of that name inside. The project's rows keep it, and still lose the
    upload names that are not files of the project."""
    seeded = bench.seeded
    key = f"homework/{seeded.world.tenant_a}/{uuid.uuid4()}/main.py"
    await _upload(bench.s3, key, b"print()")
    await bench.submission(
        seeded.test_sub,
        original_filename="main.py",
        file_url=bench.s3.get_object_url(key),
        review_markdown="*файл main.py:3*",
    )
    kept = {
        "snapshot_manifest": {
            "included": [{"path": "main.py"}, {"path": "src/util.py"}],
            "excluded": [{"path": "node_modules/"}],
        },
        "review_result": {"position": {"kind": "file", "value": "main.py:3"}},
    }
    markdown = f"*файл main.py:3*, not {seeded.surname}_dz3.py"
    await bench.submission(seeded.project_sub, review_markdown=markdown, **kept)

    await bench.run()

    project = await bench.submission(seeded.project_sub)
    assert {name: getattr(project, name) for name in kept} == kept
    assert project.review_markdown == "*файл main.py:3*, not submission.py"
    own = await bench.submission(seeded.test_sub)
    assert own.review_markdown == "*файл submission.py:3*"


async def test_i_a_long_mentor_answer_does_not_stop_the_deletion(bench: Bench) -> None:
    mentors = (RemarkComment.student_id == bench.seeded.student_id) & (
        RemarkComment.author == "mentor"
    )
    await bench.submission(bench.seeded.file_sub, original_filename="a.py")
    long = "see a.py ".ljust(COMMENT_MAX_CHARS, "x")
    await bench.change(RemarkComment, mentors, body=long)

    await bench.run()

    async with bench.factory() as session:
        body = await session.scalar(select(RemarkComment.body).where(mentors))
    assert body == "see submission.py ".ljust(COMMENT_MAX_CHARS, "x")


async def test_i_a_generated_key_stays_and_the_name_still_goes(bench: Bench) -> None:
    """A key of today (``upload.py``) carries no name: the object is not
    copied, while ``original_filename`` and the texts lose the name."""
    file_sub = bench.seeded.file_sub
    old_key = bench.seeded.old_keys[file_sub]
    key = f"{old_key.rsplit('/', 1)[0]}/upload.py"
    await bench.s3.copy_object(old_key, key)
    await bench.s3.delete_object(old_key)
    other = {"source": "normalizer", "reason": "upload.py is a file of someone's text"}
    url = bench.s3.get_object_url(key)
    await bench.submission(file_sub, file_url=url, safety_result=other)

    report = await bench.run()

    stored = await bench.submission(file_sub)
    assert (stored.file_url, stored.original_filename) == (url, "submission.py")
    assert stored.safety_result == other
    assert report.rows("storage") == 1  # the project's old key alone
    assert await bench.s3.get_object(key) == bench.seeded.contents[file_sub]
    assert await bench.hits() == {}


# ── No step loses a work, and the run can always end (part 2) ─────────────


def _drop_the_commit(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, *, lands: bool
) -> None:
    """The connection drops during the next COMMIT, which the database has
    (``lands``) or has not carried out."""
    dialect = bench.factory.kw["bind"].sync_engine.dialect
    commit = dialect.do_commit

    def _drop(connection: Any) -> None:
        monkeypatch.setattr(dialect, "do_commit", commit)
        (commit if lands else dialect.do_rollback)(connection)
        raise psycopg.OperationalError("server closed the connection")

    monkeypatch.setattr(dialect, "do_commit", _drop)


async def _names(bench: Bench) -> list[str]:
    """The stored objects of the student's submissions, by bare name."""
    prefix = f"homework/{bench.seeded.world.tenant_a}/"
    stored = await bench.s3.list_objects(prefix)
    return sorted(o["key"].rsplit("/", 1)[1] for o in stored)


async def _works_are_whole(bench: Bench) -> None:
    """Every submission's ``file_url`` names an object with the work's bytes."""
    for submission_id, data in bench.seeded.contents.items():
        key = bench.s3.extract_key((await bench.submission(submission_id)).file_url)
        assert key is not None
        assert await bench.s3.get_object(key) == data


async def _finish(bench: Bench) -> StorageCleanup:
    return await finish_storage(
        bench.factory,
        bench.s3,
        tenant=str(bench.seeded.world.tenant_a),
        student_id=bench.seeded.student_id,
        actor=ACTOR,
    )


async def _deleted(bench: Bench) -> bool:
    async with bench.factory() as session:
        student = await session.get(Student, bench.seeded.student_id)
    assert student is not None
    return student.deleted_at is not None


async def test_j_a_commit_that_landed_keeps_the_new_copies(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    _drop_the_commit(bench, monkeypatch, lands=True)
    report: DeletionReport | None = None
    with contextlib.suppress(DBAPIError):
        report = await bench.run()

    assert await _deleted(bench)
    await _works_are_whole(bench)
    # The deletion is done, so the run goes on to its after-commit steps.
    assert report is not None and report.failed_steps == []
    assert await _storage_hits(bench.s3, bench.seeded) == []


async def test_j_a_commit_that_did_not_land_undoes_the_copies(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = await _names(bench)
    _drop_the_commit(bench, monkeypatch, lands=False)
    with pytest.raises(DBAPIError):
        await bench.run()

    assert not await _deleted(bench)
    assert await _names(bench) == before
    await _works_are_whole(bench)


async def test_j_an_unknown_commit_keeps_both_copies(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The database is gone after the COMMIT: nobody can say which key
    ``file_url`` names, so neither object is deleted."""
    before = await _names(bench)
    _drop_the_commit(bench, monkeypatch, lands=True)
    calls = 0

    def _factory() -> Any:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise OSError("no route to the database")
        return bench.factory()

    seeded = bench.seeded
    with pytest.raises(Exception, match="not known") as caught:
        await delete_student(
            _factory,  # type: ignore[arg-type]
            bench.s3,
            bench.redis,
            tenant=str(seeded.world.tenant_a),
            student_id=seeded.student_id,
            actor=ACTOR,
            reason=REASON,
            dry_run=False,
        )

    assert not isinstance(caught.value, DeletionRefusedError)
    assert await _names(bench) == sorted(
        [*before, "submission.py", "submission.tar.gz"]
    )
    await _works_are_whole(bench)
    assert (await _finish(bench)).removed == 2
    await _works_are_whole(bench)


async def test_j_a_failed_run_leaves_the_copies_of_the_run_that_followed(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first run fails after its copies; a second one deletes the student
    before the first gets to its undo. The copies have the same keys."""
    copy_files = service._copy_files

    async def _fail_after_the_copies(*args: Any) -> None:
        monkeypatch.setattr(service, "_copy_files", copy_files)
        await copy_files(*args)
        raise DeletionRefusedError("the first run fails")

    monkeypatch.setattr(service, "_copy_files", _fail_after_the_copies)
    delete_object = bench.s3.delete_object
    second_ran = False

    async def _second_run() -> None:
        nonlocal second_ran
        if not second_ran:
            second_ran = True
            await bench.run()

    async def _delete(key: str, **kwargs: Any) -> None:
        await _second_run()  # without a lock, the undo starts here
        await delete_object(key, **kwargs)

    calls = 0

    @contextlib.asynccontextmanager
    async def _late() -> AsyncIterator[AsyncSession]:
        await _second_run()
        async with bench.factory() as session:
            yield session

    def _factory() -> Any:
        nonlocal calls
        calls += 1
        return bench.factory() if calls == 1 else _late()

    monkeypatch.setattr(bench.s3, "delete_object", _delete)
    with pytest.raises(DeletionRefusedError, match="the first run fails"):
        await delete_student(
            _factory,  # type: ignore[arg-type]
            bench.s3,
            bench.redis,
            tenant=str(bench.seeded.world.tenant_a),
            student_id=bench.seeded.student_id,
            actor=ACTOR,
            reason=REASON,
            dry_run=False,
        )

    assert await _deleted(bench)
    await _works_are_whole(bench)


async def test_j_finish_storage_keeps_the_original_of_a_missing_file(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def _refuse(*_: object, **__: object) -> None:
        raise OSError("storage down")

    with monkeypatch.context() as patch:
        patch.setattr(bench.s3, "delete_object", _refuse)
        await bench.run()
    seeded = bench.seeded
    stored = await bench.submission(seeded.file_sub)
    kept = bench.s3.extract_key(stored.file_url)
    assert kept is not None
    await bench.s3.delete_object(kept)

    argv = ["finish-storage", "--tenant", str(seeded.world.tenant_a)]
    argv += ["--student", str(seeded.student_id), "--actor", ACTOR]
    assert await _main(argv) == 3

    original = await bench.s3.get_object(seeded.old_keys[seeded.file_sub])
    assert original == seeded.contents[seeded.file_sub]
    out = capsys.readouterr().out
    assert "removed 1 old object(s)" in out  # the project's alone
    assert "put the work back" in out and "run finish-storage again" in out
    assert str(seeded.file_sub) in out and seeded.surname not in out


async def test_j_an_archive_named_snapshot_zip_keeps_the_snapshot(
    bench: Bench,
) -> None:
    """Before #777 such an upload had the very key of its own snapshot."""
    seeded = bench.seeded
    await bench.s3.delete_object(seeded.old_keys[seeded.project_sub])
    await bench.submission(
        seeded.project_sub,
        original_filename="snapshot.zip",
        file_url=bench.s3.get_object_url(seeded.snapshot_key),
    )

    await bench.run()
    await _finish(bench)

    assert await bench.s3.get_object(seeded.snapshot_key) == b"snapshot"
    stored = await bench.submission(seeded.project_sub)
    assert stored.snapshot_key == seeded.snapshot_key
    key = bench.s3.extract_key(stored.file_url)
    assert key is not None and await bench.s3.get_object(key) == b"snapshot"
    assert stored.original_filename == "submission.zip"


async def test_j_a_second_run_points_at_the_files_left_behind(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The process dies right after the commit: the old files are in place."""

    async def _die(*_: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(service, "_delete_old_objects", _die)
        with pytest.raises(KeyboardInterrupt):
            await bench.run()
    assert len(await _storage_hits(bench.s3, bench.seeded)) == 2

    for dry_run in (True, False):
        with pytest.raises(DeletionRefusedError, match="already deleted") as refused:
            await bench.run(dry_run=dry_run)
        said = str(refused.value)
        assert "2 old object(s)" in said and "finish-storage" in said

    assert (await _finish(bench)).removed == 2
    with pytest.raises(DeletionRefusedError, match="already deleted") as refused:
        await bench.run()
    assert "finish-storage" not in str(refused.value)


@pytest.mark.parametrize(
    ("step", "code", "deleted"),
    [("_gather", 4, False), ("_report_places", 3, True)],
)
async def test_j_an_unexpected_error_has_a_code_of_its_own(
    bench: Bench,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    step: str,
    code: int,
    deleted: bool,
) -> None:
    """Before the commit — 4; after it — 3. Only the error's type is printed."""
    seeded = bench.seeded

    def _break(*_: object, **__: object) -> None:
        raise KeyError(seeded.surname)

    monkeypatch.setattr(service, step, _break)
    argv = [*_delete_line(seeded), "--execute"]

    assert await _main(argv) == code
    err = capsys.readouterr().err
    assert "KeyError" in err and seeded.surname not in err
    assert "Traceback" not in err
    assert await _deleted(bench) is deleted


@pytest.mark.parametrize("sign", ["#", "?", ";"])
async def test_j_a_file_name_with_an_address_sign_can_be_deleted(
    bench: Bench, sign: str
) -> None:
    seeded = bench.seeded
    old = seeded.old_keys[seeded.file_sub]
    name = f"{seeded.surname} dz{sign}3.py"
    key = f"{old.rsplit('/', 1)[0]}/{name}"
    await _upload(bench.s3, key, seeded.contents[seeded.file_sub])
    await bench.s3.delete_object(old)
    url = bench.s3.get_object_url(key)
    await bench.submission(seeded.file_sub, original_filename=name, file_url=url)

    await bench.run()

    await _works_are_whole(bench)
    assert await _storage_hits(bench.s3, seeded) == []


async def _hold(bench: Bench, status: str) -> None:
    """The project submission held in ``status``: no job in flight, and its
    review's units still reserved on the student's account."""
    seeded = bench.seeded
    await bench.submission(seeded.project_sub, status=status)
    async with bench.factory() as session:
        await ledger.reserve(
            session,
            action_kind=ActionKind.REVIEW,
            action_key=str(seeded.project_sub),
            account_id=seeded.account_id,
            units=10,
        )
        await session.commit()


@pytest.mark.parametrize("status", ["awaiting_funds", "awaiting_criteria", "received"])
async def test_j_a_held_submission_is_cancelled(bench: Bench, status: str) -> None:
    seeded = bench.seeded
    await _hold(bench, status)
    async with bench.factory() as session:
        spent = select(BillingMovement.id).where(
            BillingMovement.kind == MovementKind.DEBIT.value,
            BillingMovement.account_id == seeded.account_id,
        )
        debits = set((await session.execute(spent)).scalars())

    dry = await bench.run(dry_run=True)
    held = await bench.submission(seeded.project_sub)
    assert (held.status, held.error_message) == (status, None)

    await bench.run()

    assert (dry.held_submissions, dry.unfinished_submissions) == (1, 0)
    assert dry.active_reserves == 0
    assert "1 held submission(s) to be cancelled" in student_admin.render(dry)
    held = await bench.submission(seeded.project_sub)
    assert (held.status, held.error_message) == (
        "rejected",
        "cancelled_account_deleted",
    )
    async with bench.factory() as session:
        reservation = (
            await session.execute(
                select(BillingReservation).where(
                    BillingReservation.action_key == str(seeded.project_sub)
                )
            )
        ).scalar_one()
        assert reservation.state == ReservationState.RELEASED.value
        assert set((await session.execute(spent)).scalars()) == debits
    assert await _deleted(bench)
    await _works_are_whole(bench)


async def test_j_a_cancelled_submission_cannot_be_continued(bench: Bench) -> None:
    """The continuation read the held submissions before the deletion and gets
    to this one after it: the work of a deleted student is not reviewed."""
    seeded = bench.seeded
    await _hold(bench, "awaiting_criteria")
    await bench.run()

    async with bench.factory() as session:
        jobs = select(func.count()).select_from(Job)
        before = (await session.execute(jobs)).scalar_one()
        with pytest.raises(ValueError, match="Invalid homework status transition"):
            await start_continuation_job(
                session,
                bench.redis,
                tenant_id=seeded.world.tenant_a,
                submission_id=seeded.project_sub,
                leave_hold=True,
            )
        await session.rollback()
        assert (await session.execute(jobs)).scalar_one() == before


async def test_j_the_ground_is_logged_even_if_a_later_step_breaks(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _break(*_: object) -> None:
        raise KeyError("a defect")

    monkeypatch.setattr(service, "_delete_old_objects", _break)
    with structlog.testing.capture_logs() as logs, pytest.raises(KeyError):
        await bench.run()

    (line,) = [e for e in logs if e["event"] == "student_deletion_committed"]
    assert (line["actor"], line["reason"]) == (ACTOR, REASON)
    assert line["student_id"] == str(bench.seeded.student_id)


async def test_j_a_held_submission_with_a_job_refuses_the_run(bench: Bench) -> None:
    """The author's list came, or the money did: a job already goes on."""
    seeded = bench.seeded
    await bench.submission(seeded.file_sub, status="awaiting_criteria")
    await bench.change(Job, Job.id == seeded.job_id, status="queued")
    before = await _untouched(bench.factory, bench.s3, seeded)

    dry = await bench.run(dry_run=True)
    assert (dry.unfinished_submissions, dry.held_submissions) == (1, 0)
    with pytest.raises(DeletionRefusedError, match="1 unfinished submission"):
        await bench.run()

    assert await _untouched(bench.factory, bench.s3, seeded) == before
    held = await bench.submission(seeded.file_sub)
    assert held.status == "awaiting_criteria"


async def _stick(bench: Bench, status: str, age: timedelta) -> None:
    """The project submission in an intermediate ``status`` that nothing goes
    on with, its units reserved, last changed ``age`` ago."""
    await _hold(bench, status)
    changed = datetime.now(UTC) - age
    await bench.submission(bench.seeded.project_sub, updated_at=changed)


@pytest.mark.parametrize("status", ["safety_ok", "sanity_ok", "reviewing"])
async def test_k_a_long_stuck_submission_is_cancelled(
    bench: Bench, status: str
) -> None:
    seeded = bench.seeded
    await _stick(bench, status, timedelta(hours=1, minutes=1))

    dry = await bench.run(dry_run=True)
    await bench.run()

    assert (dry.stuck_submissions, dry.held_submissions) == (1, 0)
    assert (dry.unfinished_submissions, dry.active_reserves) == (0, 0)
    assert "1 stuck submission(s) to be cancelled" in student_admin.render(dry)
    stuck = await bench.submission(seeded.project_sub)
    assert (stuck.status, stuck.error_message) == (
        "rejected",
        "cancelled_account_deleted",
    )
    async with bench.factory() as session:
        reserved = BillingReservation.action_key == str(seeded.project_sub)
        states = await session.execute(select(BillingReservation.state).where(reserved))
        moved = await session.execute(
            select(BillingMovement.kind).where(
                BillingMovement.action_key == str(seeded.project_sub)
            )
        )
        assert states.scalar_one() == ReservationState.RELEASED.value
        assert MovementKind.DEBIT.value not in set(moved.scalars())
    assert await _deleted(bench)
    await _works_are_whole(bench)


async def test_k_a_submission_changed_within_the_hour_refuses_the_run(
    bench: Bench,
) -> None:
    await _stick(bench, "reviewing", timedelta(minutes=58))
    before = await _untouched(bench.factory, bench.s3, bench.seeded)

    dry = await bench.run(dry_run=True)
    assert (dry.stuck_submissions, dry.unfinished_submissions) == (0, 1)
    with pytest.raises(DeletionRefusedError, match="1 unfinished submission"):
        await bench.run()

    assert await _untouched(bench.factory, bench.s3, bench.seeded) == before
    fresh = await bench.submission(bench.seeded.project_sub)
    assert fresh.status == "reviewing"


@pytest.mark.parametrize("job_status", ["queued", "active"])
async def test_k_a_stuck_submission_with_a_job_refuses_the_run(
    bench: Bench, job_status: str
) -> None:
    seeded = bench.seeded
    long_ago = datetime.now(UTC) - timedelta(days=2)
    await bench.submission(seeded.file_sub, status="reviewing", updated_at=long_ago)
    await bench.change(Job, Job.id == seeded.job_id, status=job_status)
    before = await _untouched(bench.factory, bench.s3, seeded)

    dry = await bench.run(dry_run=True)
    assert (dry.stuck_submissions, dry.unfinished_submissions) == (0, 1)
    with pytest.raises(DeletionRefusedError, match="1 unfinished submission"):
        await bench.run()

    assert await _untouched(bench.factory, bench.s3, seeded) == before


@pytest.mark.parametrize("bare_404", [False, True], ids=["NoSuchKey", "404"])
async def test_k_a_file_the_storage_does_not_have_stops_nothing(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, bare_404: bool
) -> None:
    """The storage here answers ``NoSuchKey``; another may answer a bare 404."""
    seeded = bench.seeded
    lost = seeded.old_keys[seeded.file_sub]
    await bench.s3.delete_object(lost)
    copy_object = bench.s3.copy_object

    async def _copy(source_key: str, dest_key: str) -> None:
        if bare_404 and source_key == lost:
            raise _storage_error("404", 404)
        await copy_object(source_key, dest_key)

    monkeypatch.setattr(bench.s3, "copy_object", _copy)
    deleted: list[str] = []
    delete_object = bench.s3.delete_object

    async def _delete(key: str, **kwargs: Any) -> None:
        deleted.append(key)
        await delete_object(key, **kwargs)

    monkeypatch.setattr(bench.s3, "delete_object", _delete)
    report = await bench.run()

    assert await _deleted(bench)
    assert report.failed_steps == []
    assert report.missing_files == [seeded.file_sub]
    out = student_admin.render(report)
    assert f"submission file not found: {str(seeded.file_sub)[:8]}\n" in out + "\n"
    assert report.rows("storage") == 1  # the project's archive alone
    stored = await bench.submission(seeded.file_sub)
    folder = lost.rsplit("/", 1)[0]
    assert bench.s3.extract_key(stored.file_url) == f"{folder}/submission.py"
    assert stored.original_filename == "submission.py"
    assert await bench.hits() == {}
    # Nobody deletes the old key: should the object come back, it is the work.
    assert lost not in deleted
    archive = await bench.submission(seeded.project_sub)
    key = bench.s3.extract_key(archive.file_url)
    assert key is not None
    assert await bench.s3.get_object(key) == seeded.contents[seeded.project_sub]


class _AsksFirst(FakeProvider):
    """The fake provider; ``meanwhile`` runs while it is being asked."""

    def __init__(self, meanwhile: Callable[[], Awaitable[object]]) -> None:
        super().__init__()
        self._meanwhile = meanwhile

    async def create_checkout(self, request: CheckoutRequest) -> Checkout:
        await self._meanwhile()
        return await super().create_checkout(request)


async def _buy(bench: Bench, provider: FakeProvider, account: BillingAccount) -> None:
    starter = Package(id="starter", units=10, prices_minor={"EUR": 100}, active=True)
    async with bench.factory() as session:
        await start_checkout(
            session,
            registry=ProviderRegistry([provider]),
            catalog=Catalog(
                packages=(starter,), providers={provider.name: {"starter": "x"}}
            ),
            account=account,
            package_id="starter",
            provider_name=None,
            language="ukr",
            return_page="https://campus.example/billing",
        )
        await session.commit()


async def _account_of(bench: Bench) -> BillingAccount:
    where = BillingAccount.id == bench.seeded.account_id
    await bench.change(BillingAccount, where, test_purchase_allowed=True)
    async with bench.factory() as session:
        account = await session.get(BillingAccount, bench.seeded.account_id)
    assert account is not None
    return account


async def _checkouts_of(bench: Bench) -> int:
    async with bench.factory() as session:
        own = BillingCheckout.account_id == bench.seeded.account_id
        found = await session.execute(select(func.count()).where(own))
    return found.scalar_one()


async def test_k_no_checkout_opens_on_an_account_closed_by_the_deletion(
    bench: Bench,
) -> None:
    await _account_of(bench)
    await bench.run()
    async with bench.factory() as session:
        account = await session.get(BillingAccount, bench.seeded.account_id)
    assert account is not None and account.test_purchase_allowed
    provider = FakeProvider()

    with pytest.raises(PaymentUnavailableError):
        await _buy(bench, provider, account)

    assert provider.checkouts == {}  # the provider was not asked
    assert await _checkouts_of(bench) == 0


async def test_k_an_account_closed_while_the_provider_is_asked_gets_no_checkout(
    bench: Bench,
) -> None:
    """The page's address never reaches the payer, so nothing is paid."""
    account = await _account_of(bench)

    with pytest.raises(PaymentUnavailableError):
        await _buy(bench, _AsksFirst(bench.run), account)

    assert await _deleted(bench)
    assert await _checkouts_of(bench) == 0


async def _open_checkout(bench: Bench, age: timedelta) -> datetime:
    opened = datetime.now(UTC) - age
    async with bench.factory() as session:
        session.add(
            BillingCheckout(
                id=uuid.uuid4(),
                account_id=bench.seeded.account_id,
                package_id="start",
                provider="creem",
                provider_checkout_id=f"ch_{uuid.uuid4().hex}",
                created_at=opened,
            )
        )
        await session.commit()
    return opened


async def test_j_a_fresh_checkout_refuses_the_run(bench: Bench) -> None:
    await _open_checkout(bench, timedelta(hours=23, minutes=50))
    before = await _untouched(bench.factory, bench.s3, bench.seeded)

    with pytest.raises(DeletionRefusedError, match="a payment may be on its way"):
        await bench.run()

    assert await _untouched(bench.factory, bench.s3, bench.seeded) == before
    out = student_admin.render(await bench.run(dry_run=True))
    assert "checkouts without a payment: 1" in out
    assert "the real run refuses: a payment may be on its way" in out


async def test_j_an_old_checkout_is_only_shown(bench: Bench) -> None:
    opened = await _open_checkout(bench, timedelta(hours=24, minutes=10))

    out = student_admin.render(await bench.run(dry_run=True))
    assert f"checkouts without a payment: 1 ({opened:%Y-%m-%d %H:%M} UTC)" in out
    assert "a payment may be on its way" not in out
    await bench.run()
    assert await _deleted(bench)


async def test_j_a_signup_of_an_unconfirmed_address_stays(bench: Bench) -> None:
    """The student typed someone else's address and never confirmed it; the
    pending request under that address is another person's."""
    seeded = bench.seeded
    async with bench.factory() as session:
        stranger = await session.get(PortalSignup, seeded.stranger_signup)
    assert stranger is not None
    await bench.change(
        StudentCredential,
        StudentCredential.student_id == seeded.student_id,
        recovery_email=stranger.email,
        recovery_email_confirmed_at=None,
    )

    dry = await bench.run(dry_run=True)
    await bench.run()

    async with bench.factory() as session:
        assert await session.get(PortalSignup, seeded.stranger_signup) is not None
    # The student's own requests, under the address they confirmed, are gone.
    assert await bench.hits() == {}
    assert dry.rows("portal_signups") == 2
    out = student_admin.render(dry)
    assert "signup requests under an unconfirmed address, left as they are: 1" in out


async def test_j_the_recorded_calls_lose_the_students_words(bench: Bench) -> None:
    """The full-input record repeats the comment and the replies word for word."""
    seeded = bench.seeded
    said = "please look at the loop once more"
    calls = ExternalServiceCall.id == seeded.call_id
    await bench.change(ExternalServiceCall, calls, input_text=said, output_text=said)
    async with bench.factory() as session:
        job = Job(tenant_id=seeded.world.tenant_a, job_type="s3_cleanup")
        session.add(job)
        await session.flush()
        other = ExternalServiceCall(job_id=job.id, input_text=said)
        empty = ExternalServiceCall(job_id=seeded.job_id)
        session.add_all([other, empty])
        await session.commit()

    dry = await bench.run(dry_run=True)
    await bench.run()

    async with bench.factory() as session:
        own = await session.get(ExternalServiceCall, seeded.call_id)
        kept = await session.get(ExternalServiceCall, other.id)
        blank = await session.get(ExternalServiceCall, empty.id)
        assert own is not None and kept is not None and blank is not None
        assert (own.input_text, own.output_text) == (DELETED_TEXT, DELETED_TEXT)
        assert (blank.input_text, blank.output_text) == (None, None)
        assert kept.input_text == said  # a job of nobody's submission
        await session.delete(kept)
        await session.flush()
        await session.execute(delete(Job).where(Job.id == job.id))
        await session.commit()
    assert dry.rows("external_service_calls") == 1


# ── The internal traces and error texts (follow-up of 24.12) ──────────────

_WORDS = "I am Ivan Petrenko"
_ERROR = f"DBAPIError: boom [parameters: {{'body': '{_WORDS}'}}]"


def _safety(source: str) -> dict[str, Any]:
    """A Stage 2 refusal that repeats the comment; ``source`` names a file."""
    return {
        "source": "stage2",
        "is_safe": False,
        "violations": ["off_topic"],
        "confidence": 0.9,
        "reasoning": f"The comment says: {_WORDS}",
        "flags": [
            {"source": source, "where": "name", "line": None, "category": "zero_width"}
        ],
    }


def _sanity() -> dict[str, Any]:
    return {"verdict": "mismatch", "confidence": 0.8, "reason": f"Says {_WORDS}"}


def _rows(report: DeletionReport, place: str, fields: str) -> list[int]:
    return [p.rows for p in report.places if (p.place, p.fields) == (place, fields)]


async def test_l_the_error_text_of_a_submission_goes(bench: Bench) -> None:
    sid = bench.seeded.file_sub
    await bench.submission(sid, status="failed", error_message=_ERROR)

    dry = await bench.run(dry_run=True)
    await bench.run()

    row = await bench.submission(sid)
    assert (row.status, row.error_message) == ("failed", DELETED_TEXT)
    assert (await bench.submission(bench.seeded.project_sub)).error_message is None
    place = ("homework_submissions", "error_message (text blanked)")
    assert _rows(dry, *place) == [1]


async def test_l_the_error_text_of_a_job_goes(bench: Bench) -> None:
    jobs = Job.id == bench.seeded.job_id
    await bench.change(Job, jobs, error_message=_ERROR)

    dry = await bench.run(dry_run=True)
    await bench.run()

    async with bench.factory() as session:
        job = await session.get(Job, bench.seeded.job_id)
    assert job is not None
    assert job.error_message == DELETED_TEXT
    assert job.input_params == {"submission_id": str(bench.seeded.file_sub)}
    assert _rows(dry, "jobs", "error_message (text blanked)") == [1]


async def test_l_the_reasons_of_the_checks_go_and_the_verdicts_stay(
    bench: Bench,
) -> None:
    """The reason is blanked by its key; the rest of the trace stays, but for
    the old file name, which the same rewrite replaces."""
    seeded = bench.seeded
    sid = seeded.file_sub
    name = f"{seeded.surname}_dz3.py"
    await bench.submission(sid, safety_result=_safety(name), sanity_result=_sanity())

    dry = await bench.run(dry_run=True)
    await bench.run()

    row = await bench.submission(sid)
    assert row.safety_result == _safety("submission.py") | {"reasoning": DELETED_TEXT}
    assert row.sanity_result == _sanity() | {"reason": DELETED_TEXT}
    for column in ("safety_result.reasoning", "sanity_result.reason"):
        place = ("homework_submissions", f"{column} (text blanked)")
        assert _rows(dry, *place) == [1]


async def test_l_a_trace_the_platform_wrote_keeps_its_words(bench: Bench) -> None:
    """A normalizer's refusal has a ``reason`` of the platform's own."""
    sid = bench.seeded.file_sub
    refusal = {"source": "normalizer", "reason": "no_changes", "category": "no_changes"}
    await bench.submission(sid, safety_result=refusal)

    await bench.run()

    assert (await bench.submission(sid)).safety_result == refusal


async def test_l_a_cancelled_submission_keeps_the_platforms_reason(
    bench: Bench,
) -> None:
    """The reason the run itself writes is a code, not the student's words."""
    sid = bench.seeded.project_sub
    await _hold(bench, "awaiting_funds")
    await bench.submission(sid, error_message="insufficient_funds")

    dry = await bench.run(dry_run=True)
    await bench.run()

    row = await bench.submission(sid)
    assert row.error_message == "cancelled_account_deleted"
    assert _rows(dry, "homework_submissions", "error_message (text blanked)") == []


async def test_l_another_students_traces_stay(bench: Bench) -> None:
    seeded = bench.seeded
    own = await bench.submission(seeded.file_sub)
    traces: dict[str, Any] = {
        "error_message": _ERROR,
        "safety_result": _safety("main.py"),
        "sanity_result": _sanity(),
    }
    async with bench.factory() as session:
        student = Student(tenant_id=seeded.world.tenant_a, external_id="other")
        session.add(student)
        await session.flush()
        theirs = HomeworkSubmission(
            tenant_id=seeded.world.tenant_a,
            student_id=student.id,
            course_node_id=own.course_node_id,
            node_id=own.node_id,
            authored_document_id=own.authored_document_id,
            file_url=own.file_url,
            file_type="text/plain",
            status="rejected",
            **traces,
        )
        session.add(theirs)
        await session.flush()
        job = Job(
            tenant_id=seeded.world.tenant_a,
            job_type=JobType.HOMEWORK_PROCESSING.value,
            subject_type="homework_submission",
            subject_id=theirs.id,
            error_message=_ERROR,
        )
        session.add(job)
        await session.commit()

    await bench.run()

    async with bench.factory() as session:
        kept = await session.get(HomeworkSubmission, theirs.id)
        its_job = await session.get(Job, job.id)
        assert kept is not None and its_job is not None
        assert {column: getattr(kept, column) for column in traces} == traces
        assert its_job.error_message == _ERROR
        await session.delete(its_job)
        await session.commit()
