"""Centralized application configuration via environment variables."""

import zoneinfo
from datetime import time
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, Self

from pydantic import (
    BaseModel,
    Field,
    PrivateAttr,
    SecretStr,
    computed_field,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from course_supporter.key_pool import KeyPool
from course_supporter.periodic.schedule import parse_cron


class Environment(StrEnum):
    DEVELOPMENT = "development"
    STAGING = "staging"
    PRODUCTION = "production"
    TESTING = "testing"


HOMEWORK_FAILURE_MARGIN_S = 120
"""What a submission's run leaves of its ARQ job's term, in seconds.

Time to write the failure down: the status, the ``failed`` webhook with its
retries, the reserve given back. ARQ cancels the job when its own term ends,
and nothing of this would run then.
"""

_LLM_PROVIDER_KEYS = (
    "gemini",
    "gemini_decisions",
    "anthropic",
    "openai",
    "deepseek",
    "deepseek_thinking",
    "mistral",
    "dashscope",
)
_STT_PROVIDER_KEYS = ("elevenlabs",)
_ALL_PROVIDER_KEYS = _LLM_PROVIDER_KEYS + _STT_PROVIDER_KEYS

# Dev-only default for the portal session signing secret. A production
# deployment MUST override it (PORTAL_SESSION_SECRET) — booting prod with this
# known value would let anyone forge a student's session token. Enforced by
# ``_validate_portal_session_secret`` below.
_DEFAULT_PORTAL_SESSION_SECRET = "dev-portal-session-secret-change-me"  # noqa: S105


class RateLimit(BaseModel):
    """One rate limit: at most ``limit`` requests per ``window_s`` seconds.

    Set from the environment as JSON, e.g.
    ``RATE_LIMIT_JOIN_SIGNUP_IP='{"limit": 100, "window_s": 3600}'``.
    """

    limit: int = Field(ge=1)
    window_s: int = Field(ge=1)


class Settings(BaseSettings):
    """Application settings loaded from environment variables.

    All LLM API keys use SecretStr to prevent accidental logging.
    Keys may contain multiple comma/whitespace-separated values
    for round-robin rotation across provider quotas.

    Database URL is assembled from individual components to match
    the official PostgreSQL Docker image environment variables.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    # --- App ---
    environment: Environment = Environment.DEVELOPMENT
    log_level: str = "DEBUG"
    # --- CORS ---
    cors_allowed_origins: list[str] = []
    cors_allow_credentials: bool = False
    # Every method a route uses must be listed: the browser's CORS preflight
    # refuses a missing one before the request is sent, and the SPA sees only
    # "CORS error" (PATCH on 2026-08-28, PUT on 2026-09-30).
    # tests/unit/test_cors_config.py compares this list with the route table.
    # CORS_ALLOWED_METHODS in the environment (e.g. .env.prod) replaces the
    # list whole, so an override has to carry every method too.
    cors_allowed_methods: list[str] = ["GET", "POST", "PUT", "DELETE", "PATCH"]
    cors_allowed_headers: list[str] = ["Content-Type", "X-API-Key", "Authorization"]

    # --- Student portal session (Phase 6 T1, KD17) ---
    # HS256-signed stateless bearer token (header, not cookie — deploy is
    # cross-origin). The secret signs/verifies portal session tokens; set a
    # strong value in prod via PORTAL_SESSION_SECRET. Revocation is immediate
    # regardless of TTL — get_current_student re-checks the credential's
    # is_active and session_version on every request (mirror of the API-key
    # path).
    portal_session_secret: SecretStr = SecretStr(_DEFAULT_PORTAL_SESSION_SECRET)
    portal_session_ttl_hours: int = 12
    # Base URL of the student-portal SPA, used to build the links embedded in
    # password-recovery emails (reset / confirm). The recovery routes append the
    # tenant segment + route: ``{portal_base_url}/{tenant_id}/reset-password?
    # token=...`` (mirror of DD-6-M's ``${origin}/${tenantId}/login``). The dev
    # default targets the portal SPA dev server; the deployed portal origin is
    # supplied via PORTAL_BASE_URL in ``.env.prod`` (Phase 6 password-recovery).
    portal_base_url: str = "http://localhost:5173"

    # --- Rate limits of the public portal routes: open courses (O-1) and the
    # password reset ---
    # Counted in Redis, so every API process shares them (auth.rate_limits);
    # fixed windows. Over a limit: 429 rate_limited with Retry-After. Redis
    # unavailable: the request passes and a WARNING is logged.
    #
    # Sized for an evening when 150-300 people enroll. Per address (ip): a
    # school, a hall or a mobile operator gives many people one address, so
    # these stop a program, not a class. Per link (key): 500 a day is a ceiling
    # for a program that submits fake requests, not for the server; 500 letters
    # every day are under a third of the mail plan's month (50 000 letters).
    # Letters per mailbox (letters_email): the only limit that protects someone
    # else's mailbox from our confirm letters, whatever the course, the author
    # or the sender's address; signup and resend share it. A signup counts
    # before its form is checked, so one refused after that (a taken login)
    # counts too. A person who enrolls in ten courses in a day stays well under.
    rate_limit_join_signup_ip: RateLimit = RateLimit(limit=100, window_s=3600)
    rate_limit_join_signup_key: RateLimit = RateLimit(limit=500, window_s=86400)
    rate_limit_join_letters_email: RateLimit = RateLimit(limit=20, window_s=86400)
    rate_limit_join_resend_signup: RateLimit = RateLimit(limit=1, window_s=60)
    rate_limit_join_resend_ip: RateLimit = RateLimit(limit=100, window_s=3600)
    rate_limit_login_by_email_email: RateLimit = RateLimit(limit=10, window_s=900)
    rate_limit_login_by_email_ip: RateLimit = RateLimit(limit=60, window_s=900)
    rate_limit_join_course_student: RateLimit = RateLimit(limit=10, window_s=3600)
    rate_limit_password_reset_ip: RateLimit = RateLimit(limit=30, window_s=900)

    # --- Billing (BIL-A) ---
    # The revision of the billing terms in force: the date it took effect,
    # YYYY-MM-DD (the site's terms page states it). A student whose account
    # has no consent to this revision is asked to agree in the portal; raising
    # it asks everyone again. Set BILLING_TERMS_VERSION when the terms change.
    billing_terms_version: str = Field(
        default="2026-11-13", pattern=r"^\d{4}-\d{2}-\d{2}$"
    )
    # Billing upkeep (BIL-B part 2), read by the periodic tasks below.
    # An active reserve older than this is released as hanging: it must exceed
    # the longest an action may run (worker_job_timeout x worker_max_tries;
    # a submission, by homework_worker_job_timeout, is far below it).
    billing_stale_reserve_hours: int = Field(default=24, ge=1)
    # The records of an account are destroyed this many years after its
    # owner's anonymization (operator's rule: five).
    billing_retention_years: int = Field(default=5, ge=1)
    # Accounts destroyed per transaction.
    billing_purge_batch_size: int = Field(default=50, ge=1)
    # Charging (BIL-E): off — every action runs as before, nothing is written
    # to the journal of units and nothing is refused for want of units. On —
    # an action reserves at its start, is charged its fact at its end and is
    # refused when its payer is short (billing.charging). Switched on in prod
    # by the operator's decision, together with the purchase screens.
    billing_charging_enabled: bool = False
    # Charging for marked accounts only (operator 2026-11-17, "1b"): while
    # billing_charging_enabled is off, an action is charged as above only when
    # its payer's account has test_purchase_allowed (the shop's reviewer, our
    # own tests); every other payer runs as with charging off, and no account
    # is created for it. Nothing more while billing_charging_enabled is on.
    billing_charging_marked: bool = False
    # Reminders (BIL-E part C): a student is warned when fewer than this many
    # reviews are left ("low"; "next_may_fail" below one).
    billing_reminder_low_reviews: int = Field(default=2, ge=1)
    # An author's pace is their charges over this many days, per day.
    billing_reminder_pace_days: int = Field(default=7, ge=1)
    # An author is warned when the units last fewer than this many days.
    billing_reminder_author_days: int = Field(default=3, ge=1)
    # Units of a batch that expires within this many days are announced.
    billing_expiry_notice_days: int = Field(default=14, ge=1)
    # Public numbers (BIL-PUBLIC-NUMBERS, billing.public_numbers): the sample
    # of what a review costs is the finished reviews submitted within this many
    # days before the app's start, over every tenant.
    public_numbers_window_days: int = Field(
        default=90,
        ge=1,
        description="Days of finished reviews the public numbers are computed from.",
    )
    # A group with fewer finished reviews with a fact than this is shown
    # without numbers: in a small sample a single review entering or leaving
    # the window shifts the typical cost by tens of percent.
    public_numbers_min_sample: int = Field(
        default=10,
        ge=1,
        description=(
            "Fewest finished reviews with a fact a group needs for its numbers "
            "to be shown."
        ),
    )

    # --- Payments (BIL-PAY) ---
    # The payment providers a checkout may use, by adapter name, as a JSON list
    # (BILLING_PROVIDERS=["creem"]); the first is the default. Empty — the
    # default — means payment is unavailable: a checkout answers 503 and every
    # provider's webhook 404. A name no adapter answers to stops the API's
    # startup (billing.payments.registry); the test adapter "fake" answers in
    # development and testing only.
    billing_providers: list[str] = []
    # Purchases for marked accounts only (operator 2026-11-18): while on, only
    # an account with test_purchase_allowed may buy, whatever the provider's
    # mode, and every checkout opened meanwhile is a test purchase: its mark
    # is taken when the checkout opens (billing_checkouts.test_purchase), and
    # its batch is marked when credited, whatever this setting is by then
    # (billing.payments.checkout.is_test_purchase). For the provider's live
    # mode before it approves the shop; switched off when purchase opens to
    # everyone.
    billing_purchase_marked_only: bool = False
    # Sales open (operator 2026-12-18, "A"): off — no new checkout is opened,
    # for an author or a student (payment_unavailable), and the packages block
    # shows the purchase closed; the webhooks of the providers in
    # BILLING_PROVIDERS still answer, so a purchase already paid for is
    # credited and refunds and disputes are followed. Stop selling here, never
    # by taking a provider out of BILLING_PROVIDERS: its webhooks then answer
    # 404 and the events in flight are lost.
    billing_sales_open: bool = True
    # The packages on sale and each provider's id of them.
    billing_packages_path: Path = Path("config/billing_packages.yaml")
    # Base URL of the author SPA: an author's checkout returns to
    # {author_app_base_url}/billing/checkouts/{checkout_ref} (a student's to
    # {portal_base_url}/{tenant_id}/billing/checkouts/{checkout_ref}); a
    # cancelled one to .../billing?checkout=cancelled. Set AUTHOR_APP_BASE_URL
    # in prod.
    author_app_base_url: str = "http://localhost:5173"
    # Creem (billing.payments.creem), read when BILLING_PROVIDERS names "creem";
    # without the key and the secret that name stops the startup. The key goes
    # in the x-api-key header; the secret checks the creem-signature of a
    # webhook. Never logged. The API's host: the test mode's by default — the
    # live one only by its explicit value (the two modes' keys do not mix:
    # https://docs.creem.io/api-reference/introduction).
    creem_api_key: SecretStr | None = None
    creem_webhook_secret: SecretStr | None = None
    creem_api_base: Literal[
        "https://test-api.creem.io/v1", "https://api.creem.io/v1"
    ] = "https://test-api.creem.io/v1"

    # --- Periodic tasks (course_supporter.periodic) ---
    # ARQ cron jobs of WorkerSettings. Each task: a switch and a schedule of
    # five cron fields, UTC ("minute hour day month weekday"). A task switched
    # off is not scheduled; scripts/billing_admin.py run-periodic still runs it.
    periodic_billing_expire_enabled: bool = True
    periodic_billing_expire_cron: str = "5 * * * *"
    periodic_billing_annul_enabled: bool = True
    periodic_billing_annul_cron: str = "10 * * * *"
    periodic_billing_stale_reserves_enabled: bool = True
    periodic_billing_stale_reserves_cron: str = "*/15 * * * *"
    periodic_billing_purge_enabled: bool = True
    periodic_billing_purge_cron: str = "30 3 * * *"
    # Submissions held for funds continued once their payer can pay (BIL-E;
    # runs only while billing_charging_enabled or billing_charging_marked is on).
    periodic_billing_resume_funded_enabled: bool = True
    periodic_billing_resume_funded_cron: str = "*/5 * * * *"
    # Self-enrollment requests (O-1): unconfirmed ones past their 7 days and
    # confirmed ones older than 30 days are deleted. Daily.
    periodic_portal_signups_cleanup_enabled: bool = True
    periodic_portal_signups_cleanup_cron: str = "40 3 * * *"

    # --- PostgreSQL ---
    postgres_user: str = "course_supporter"
    postgres_password: SecretStr = SecretStr("secret")
    postgres_db: str = "course_supporter"
    postgres_host: str = "localhost"
    postgres_port: int = 5432

    @computed_field  # type: ignore[prop-decorator]
    @property
    def database_url(self) -> str:
        """Assemble database URL from components.

        Uses psycopg v3 driver which supports both sync (create_engine)
        and async (create_async_engine) modes natively.
        """
        password = self.postgres_password.get_secret_value()
        return (
            f"postgresql+psycopg://{self.postgres_user}:{password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    # --- Redis ---
    redis_url: str = "redis://localhost:6379/0"

    # --- Worker ---
    # The materials' worker (``worker.WorkerSettings``): one heavy job at a time.
    worker_max_jobs: int = 1
    worker_job_timeout: int = 21600
    # The homework worker (``worker.HomeworkWorkerSettings``): how many
    # submissions are processed at once. A review mostly waits for a model, so
    # eight cost little more than one. At most 10: a review keeps a database
    # connection of the worker's pool (5 + 10 overflow, ``worker.startup``) for
    # as long as it runs and takes a second one for moments — at 16 the pool
    # runs out and submissions fail. A number outside stops the start.
    homework_worker_max_jobs: int = Field(default=8, ge=1, le=10)
    # ARQ's term of one submission, in seconds: also how long a submission
    # whose worker was killed waits to be run again. The review's own term
    # (``homework_review_term_s``) ends HOMEWORK_FAILURE_MARGIN_S before it, so
    # there must be something left of it.
    homework_worker_job_timeout: int = Field(default=3600, gt=HOMEWORK_FAILURE_MARGIN_S)
    # Shared by both workers.
    worker_max_tries: int = 3
    # How many times the rebuilt Mentor's path re-queues a submission whose
    # stage ran out of rungs for reasons that may pass (mentor-rebuild task 03).
    # Its own number, not ``worker_max_tries``: that budget is shared with every
    # job in the system and with the seam's missing-job policy, so a path that
    # wants a limit of its own has to keep its own count — in the run's
    # checkpoint, where a continuation can read it.
    submission_path_max_retries: int = 2
    # Seconds before a re-queued submission is picked up again. Long enough for
    # a provider's bad minute to pass, short enough that a student is not left
    # watching a spinner.
    submission_path_retry_defer_s: int = 60
    worker_heavy_window_start: time = time(2, 0)
    worker_heavy_window_end: time = time(6, 30)
    worker_heavy_window_enabled: bool = False
    worker_heavy_window_tz: str = "UTC"
    worker_immediate_override: bool = True

    # --- Call register ---
    # Write the full rendered input of every LLM attempt to
    # ``external_service_calls.input_text``. The input carries the student's
    # submission, so this is a development-only switch: production refuses to
    # boot with it raised (``_validate_full_input_not_in_prod``). The input
    # hash is written regardless.
    call_register_full_input: bool = False

    # --- Webhook delivery ---
    webhook_timeout_seconds: int = 30
    webhook_max_retries: int = 3

    # --- SMTP ---
    # Transactional email transport (student portal password-recovery, R1).
    # Inline defaults target the local-dev aiosmtpd capture (``localhost:1025``,
    # no auth, no TLS) so a dev checkout sends into a local sink out of the box.
    # Production (Resend: real host, 587, STARTTLS, credentials) is supplied via
    # ``.env.prod`` per the env-only-deploy-specifics rule — the code carries no
    # provider coupling. ``smtp_start_tls`` selects STARTTLS (port 587); implicit
    # TLS (port 465) is a later config extension, out of R1 scope.
    smtp_host: str = "localhost"
    smtp_port: int = 1025
    smtp_user: str = ""
    smtp_password: SecretStr = SecretStr("")
    smtp_from: str = "no-reply@localhost"
    smtp_start_tls: bool = False

    # --- Intake admission / queue lifetime (DD-3.3c-I) ---
    # These five knobs parametrize the slow-hardware intake policy so a
    # capacity upgrade is a config change, not a code change. Defaults are
    # tuned for the current 2-vCPU profile (worker_max_jobs=1, serial drain
    # at ~1.4x video wall-clock). The admission/hint knobs are *consumed* by
    # the separate admission-gate task; here they exist only so the
    # expires-vs-tail invariant below can be enforced as a unit.
    intake_admission_max_pending_video_hours: float = 60.0
    intake_drain_coefficient: float = 1.4
    # ARQ pending-job TTL we set on both pools (api/app.py + WorkerSettings),
    # overriding ARQ's 24h default so an admitted queue tail is not silently
    # failed ("job expired") before this single worker reaches it.
    intake_job_expires_hours: float = 96.0
    intake_hint_max_hours: float = 84.0
    intake_hint_check_after_hours: float = 12.0

    # Processing-capability duration cap (single source of truth, closes
    # DD-2.4-A). NOT a per-context security policy: the limit is identical for
    # authored and homework material because it is bound to speech-recognition
    # cost and worker runtime, not to trust. It therefore lives next to the
    # video queue-depth knobs above, not next to the size limits (which
    # genuinely differ by context). Read by three consumers: the audio worker,
    # the video worker (converted to ms at the use site), and the intake
    # route's duration gate.
    max_media_duration_sec: int = 150 * 60

    @property
    def homework_review_term_s(self) -> int:
        """How long a submission's run may last before it is failed, in seconds.

        Counted from the start of its ARQ job, the wait for the student's turn
        included; the margin left of ``homework_worker_job_timeout`` is for
        writing the failure down before ARQ cancels the job.
        """
        return self.homework_worker_job_timeout - HOMEWORK_FAILURE_MARGIN_S

    @computed_field  # type: ignore[prop-decorator]
    @property
    def intake_job_expires_ms(self) -> int:
        """ARQ ``expires_extra_ms`` (milliseconds) for the pending-job TTL.

        Single source for the hours->ms conversion consumed by both enqueue
        pools (``api/app.py`` and ``WorkerSettings``). See
        ``_validate_intake_expires_covers_tail`` for the safety invariant the
        underlying ``intake_job_expires_hours`` must satisfy.
        """
        return int(self.intake_job_expires_hours * 3_600_000)

    @field_validator(
        "periodic_billing_expire_cron",
        "periodic_billing_annul_cron",
        "periodic_billing_stale_reserves_cron",
        "periodic_billing_purge_cron",
        "periodic_billing_resume_funded_cron",
        "periodic_portal_signups_cleanup_cron",
    )
    @classmethod
    def _validate_cron(cls, v: str) -> str:
        parse_cron(v)  # raises ValueError: a bad schedule stops the boot
        return v

    @field_validator("worker_heavy_window_tz")
    @classmethod
    def _validate_timezone(cls, v: str) -> str:
        try:
            zoneinfo.ZoneInfo(v)
        except (zoneinfo.ZoneInfoNotFoundError, KeyError) as err:
            msg = f"Invalid timezone: {v!r}"
            raise ValueError(msg) from err
        return v

    @model_validator(mode="after")
    def _validate_intake_expires_covers_tail(self) -> Self:
        """Ensure the pending-job TTL outlives the worst-case admitted tail.

        DD-3.3c-I invariant: a job admitted when the queue sits at the
        admission ceiling waits ``intake_admission_max_pending_video_hours x
        intake_drain_coefficient`` hours before the single worker reaches it.
        ``intake_job_expires_hours`` (the ARQ ``expires_extra_ms`` we set on
        both pools) MUST be at least that long, or the tail's payload key
        expires before pickup and ARQ silently fails it as "job expired" --
        the exact DD-3.3c-I regression this wiring guards against. Enforced at
        settings-load time (fail-fast, mirrors ``_validate_timezone`` and the
        ladder-registry startup check) so retuning one knob without the other
        surfaces at boot, not as a vanished job days later.
        """
        worst_case_tail_hours = (
            self.intake_admission_max_pending_video_hours
            * self.intake_drain_coefficient
        )
        if self.intake_job_expires_hours < worst_case_tail_hours:
            msg = (
                f"intake_job_expires_hours ({self.intake_job_expires_hours}) "
                f"must be >= intake_admission_max_pending_video_hours "
                f"({self.intake_admission_max_pending_video_hours}) x "
                f"intake_drain_coefficient ({self.intake_drain_coefficient}) = "
                f"{worst_case_tail_hours}; otherwise a queue tail admitted at "
                f"the ceiling expires before the worker reaches it "
                f'(DD-3.3c-I "job expired").'
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _validate_portal_session_secret(self) -> Self:
        """Refuse to boot prod with the dev portal-session secret (Phase 6 T1).

        The HS256 portal token is signed with ``portal_session_secret``; if
        production silently fell back to the known dev default, anyone could
        forge a student's session token. Fail fast at settings load (mirrors
        the timezone and intake-expiry validators) so a missing
        ``PORTAL_SESSION_SECRET`` surfaces at boot, not as an account takeover.
        """
        if (
            self.environment == Environment.PRODUCTION
            and self.portal_session_secret.get_secret_value()
            == _DEFAULT_PORTAL_SESSION_SECRET
        ):
            msg = (
                "portal_session_secret must be overridden in production "
                "(set PORTAL_SESSION_SECRET) — the dev default would let anyone "
                "forge student session tokens."
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _validate_smtp_configured_in_prod(self) -> Self:
        """Refuse to boot prod with the dev SMTP defaults (password-recovery R2).

        Transactional recovery mail (reset / confirm) is undeliverable if
        production silently kept the local-dev aiosmtpd defaults. Fail fast at
        settings load (mirrors ``_validate_portal_session_secret``) so a missing
        SMTP_HOST / SMTP_FROM surfaces at boot, not as silently-dropped recovery
        mail. Credentials are intentionally NOT in the predicate: the channel is
        provider-agnostic (Q1) and some relays accept no AUTH — empty creds
        against a real relay fail loudly at send time (an ERROR per letter), not at
        boot, so gating on them would false-positive on AUTH-less relays.
        """
        if self.environment == Environment.PRODUCTION and (
            self.smtp_host == "localhost" or self.smtp_from == "no-reply@localhost"
        ):
            msg = (
                "SMTP must be configured in production (set SMTP_HOST and "
                "SMTP_FROM) — the local-dev defaults (localhost / "
                "no-reply@localhost) would make password-recovery email "
                "undeliverable."
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _validate_full_input_not_in_prod(self) -> Self:
        """Refuse to boot prod with the full-input register switch raised.

        The full rendered input of a Mentor call contains the student's
        submission. Keeping it out of the production register is a data rule,
        and a rule a deploy variable can quietly break is a convention, not a
        rule — so the switch is a boot failure in production, like the other
        production guards above (mentor-rebuild task 01).
        """
        if self.environment == Environment.PRODUCTION and self.call_register_full_input:
            msg = (
                "call_register_full_input must stay false in production (unset "
                "CALL_REGISTER_FULL_INPUT) — the full input of a review call "
                "carries the student's submission."
            )
            raise ValueError(msg)
        return self

    # --- Safety Checker ---
    # Ceiling on archive MEMBER COUNT, read by
    # ``security.archive.extract_archive_safely``. The sibling knobs for
    # uncompressed size and nesting depth were dropped with the legacy
    # submission extractor (DD-6-S): the canonical extractor takes both from
    # ``ContextPolicy`` instead, so leaving them here claimed a control that
    # did not exist -- ``safety_archive_max_nesting: int = 1`` in particular
    # read as "nesting is capped at one" while homework actually allows three.
    safety_archive_max_files: int = 1000

    # --- S3 / MinIO ---
    s3_endpoint: str = "http://localhost:9000"
    s3_access_key: str = "minioadmin"
    s3_secret_key: SecretStr = SecretStr("minioadmin")
    s3_bucket: str = "course-materials"

    # --- LLM API Keys ---
    # Raw fields hold the original env value (may be comma-separated).
    # Access via @property (e.g. settings.gemini_api_key) for a single
    # rotated key, or via key_pool_for("gemini") for the full pool.
    gemini_api_key_raw: SecretStr | None = Field(
        None, validation_alias="gemini_api_key"
    )
    # Same ENV var (GEMINI_API_KEY) powers the decision models of the native
    # endpoint: their own provider, the operator's single Gemini key pool (the
    # ``deepseek_thinking`` precedent below).
    gemini_decisions_api_key_raw: SecretStr | None = Field(
        None, validation_alias="gemini_api_key"
    )
    anthropic_api_key_raw: SecretStr | None = Field(
        None, validation_alias="anthropic_api_key"
    )
    openai_api_key_raw: SecretStr | None = Field(
        None, validation_alias="openai_api_key"
    )
    deepseek_api_key_raw: SecretStr | None = Field(
        None, validation_alias="deepseek_api_key"
    )
    # Same ENV var (DEEPSEEK_API_KEY) powers both DeepSeek providers — the
    # thinking-on sibling lives in its own key pool so factory.create_providers
    # instantiates a distinct provider class while sharing the operator's
    # single DeepSeek quota. Precedent: alibaba_api_key drives both the
    # DashScope-native pool and (if added) any sibling. (KD-2.4-T wiring.)
    deepseek_thinking_api_key_raw: SecretStr | None = Field(
        None, validation_alias="deepseek_api_key"
    )
    mistral_api_key_raw: SecretStr | None = Field(
        None, validation_alias="mistral_api_key"
    )
    # Internal field name uses provider naming (dashscope) while the
    # env var keeps the operator-facing brand name (ALIBABA_API_KEY).
    dashscope_api_key_raw: SecretStr | None = Field(
        None, validation_alias="alibaba_api_key"
    )
    elevenlabs_api_key_raw: SecretStr | None = Field(
        None, validation_alias="elevenlabs_api_key"
    )

    _key_pools: dict[str, KeyPool] = PrivateAttr(default_factory=dict)

    def model_post_init(self, __context: Any) -> None:
        for name in _ALL_PROVIDER_KEYS:
            secret: SecretStr | None = getattr(self, f"{name}_api_key_raw")
            if secret is not None:
                self._key_pools[name] = KeyPool(secret.get_secret_value())

    # --- Backward-compatible @property accessors ---
    # Each call returns the next key from the round-robin pool.

    @property
    def gemini_api_key(self) -> SecretStr | None:
        pool = self._key_pools.get("gemini")
        return pool.next_key() if pool else None

    @property
    def anthropic_api_key(self) -> SecretStr | None:
        pool = self._key_pools.get("anthropic")
        return pool.next_key() if pool else None

    @property
    def openai_api_key(self) -> SecretStr | None:
        pool = self._key_pools.get("openai")
        return pool.next_key() if pool else None

    @property
    def deepseek_api_key(self) -> SecretStr | None:
        pool = self._key_pools.get("deepseek")
        return pool.next_key() if pool else None

    @property
    def deepseek_thinking_api_key(self) -> SecretStr | None:
        pool = self._key_pools.get("deepseek_thinking")
        return pool.next_key() if pool else None

    @property
    def mistral_api_key(self) -> SecretStr | None:
        pool = self._key_pools.get("mistral")
        return pool.next_key() if pool else None

    @property
    def dashscope_api_key(self) -> SecretStr | None:
        pool = self._key_pools.get("dashscope")
        return pool.next_key() if pool else None

    @property
    def elevenlabs_api_key(self) -> SecretStr | None:
        pool = self._key_pools.get("elevenlabs")
        return pool.next_key() if pool else None

    def key_pool_for(self, provider: str) -> KeyPool | None:
        """Return the full key pool for a provider, or None."""
        return self._key_pools.get(provider)

    # --- LLM Default Models ---
    # Configurable per environment via env vars.
    # Defaults can be overridden via external_services.yaml registry.
    gemini_default_model: str = "gemini-3.5-flash-lite"
    # StageRouter always sets the model per rung; the decision model measured
    # on 2026-11-17 and 2026-11-26 (task 12a, K3).
    gemini_decisions_default_model: str = "gemini-decision-1"
    anthropic_default_model: str = "claude-sonnet-5-5"
    openai_default_model: str = "gpt-4o-mini"
    deepseek_default_model: str = "deepseek-flash"
    # Thinking-on sibling defaults to V4 Pro (reasoning-tier flagship; the only
    # current consumer is video Pass 2a rung 1 per KD-2.4-T).
    deepseek_thinking_default_model: str = "deepseek-v4-pro"
    mistral_default_model: str = "mistral-large-2512"
    # TASK-4 (2026-07-31): aligned with the vision-ladder rung-1 primary
    # (calibration 2026-07-29); the previous default qwen3-vl-32b-instruct
    # retires 2026-10-10. Rarely-hit fallback — StageRouter always sets
    # the model explicitly per rung.
    dashscope_default_model: str = "qwen3.5-flash"

    # --- STT Default Models ---
    elevenlabs_default_model: str = "scribe_v1"
    openai_stt_default_model: str = "gpt-4o-mini-transcribe"

    # --- DeepSeek ---
    # DeepSeek uses OpenAI-compatible API via OpenAI SDK with custom base_url.
    # Other providers have their own SDKs with built-in endpoints.
    # Both ``deepseek`` and ``deepseek_thinking`` providers share this single
    # field — the thinking-on sibling differs only in the omitted thinking-
    # disable hook (provider-side), not the endpoint. Factory wires both
    # providers from ``s.deepseek_base_url``; collapsing to one field removes
    # the drift-via-ENV-override risk that ReviewBot flagged on PR #458.
    deepseek_base_url: str = "https://api.deepseek.com"

    # --- Mistral ---
    # Mistral uses OpenAI-compatible API via OpenAI SDK with custom base_url.
    mistral_base_url: str = "https://api.mistral.ai/v1"

    # --- Alibaba DashScope ---
    # SDK uses module-level globals for base URL; DashScopeProvider sets
    # `dashscope.base_http_api_url` at init time. Default points to the
    # Singapore International endpoint; operators using MaaS workspaces
    # (eu-central-1, etc.) override DASHSCOPE_BASE_URL in their env.
    dashscope_base_url: str = "https://dashscope-intl.aliyuncs.com/api/v1"

    # --- Registries ---
    external_services_path: Path = Path("config/external_services.yaml")
    auth_registry_path: Path = Path("config/auth.yaml")
    platform_registry_path: Path = Path("config/platforms.yaml")
    language_registry_path: Path = Path("config/languages.yaml")
    # What each language calls itself, from CLDR: iso639 carries no native
    # names at all (mentor-rebuild task 04, DD-2.4-L).
    language_names_path: Path = Path("config/language_names.yaml")
    ladders_dir: Path = Path("config")
    mentor_review_config_path: Path = Path("config/mentor_review.yaml")
    sanity_config_path: Path = Path("config/sanity.yaml")
    submission_paths_config_path: Path = Path("config/submission_paths.yaml")
    # Shadow price estimates (BIL-D): margin, units per dollar, typical lengths.
    cost_estimate_config_path: Path = Path("config/cost_estimate.yaml")
    # One file per language, named by its ISO 639-3 code: the phrases a review
    # is assembled from (mentor-rebuild task 04).
    phrasebook_dir: Path = Path("config/phrasebook")

    # --- Convenience properties ---
    @property
    def is_dev(self) -> bool:
        return self.environment == Environment.DEVELOPMENT

    @property
    def is_prod(self) -> bool:
        return self.environment == Environment.PRODUCTION

    @property
    def is_testing(self) -> bool:
        return self.environment == Environment.TESTING


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Cached settings singleton.

    Usage::

        from course_supporter.config import get_settings
        settings = get_settings()

    Or for dependency injection in FastAPI::

        @app.get("/")
        def root(settings: Settings = Depends(get_settings)):
            ...
    """
    return Settings()


settings = get_settings()
