"""FastAPI application with lifespan management."""

import asyncio
import pathlib
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import structlog
from arq import create_pool
from arq.connections import RedisSettings
from botocore.exceptions import ClientError
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from course_supporter import boot
from course_supporter.api.middleware import RequestLoggingMiddleware
from course_supporter.api.routes.author_settings import (
    router as author_settings_router,
)
from course_supporter.api.routes.billing import router as billing_router
from course_supporter.api.routes.billing_estimates import (
    router as billing_estimates_router,
)
from course_supporter.api.routes.billing_outlook import (
    router as billing_outlook_router,
)
from course_supporter.api.routes.config import router as config_router
from course_supporter.api.routes.cost import router as cost_router
from course_supporter.api.routes.course_homework import (
    router as course_homework_router,
)
from course_supporter.api.routes.criteria import router as criteria_router
from course_supporter.api.routes.documents import router as documents_router
from course_supporter.api.routes.enrollment_links import (
    router as enrollment_links_router,
)
from course_supporter.api.routes.feedback import router as feedback_router
from course_supporter.api.routes.homework import router as homework_router
from course_supporter.api.routes.jobs import router as jobs_router
from course_supporter.api.routes.node_summaries import router as node_summaries_router
from course_supporter.api.routes.nodes import router as nodes_router
from course_supporter.api.routes.portal_auth import router as portal_auth_router
from course_supporter.api.routes.portal_billing import (
    router as portal_billing_router,
)
from course_supporter.api.routes.portal_config import (
    router as portal_config_router,
)
from course_supporter.api.routes.portal_courses import (
    router as portal_courses_router,
)
from course_supporter.api.routes.portal_join import router as portal_join_router
from course_supporter.api.routes.portal_materials import (
    router as portal_materials_router,
)
from course_supporter.api.routes.portal_recovery import (
    router as portal_recovery_router,
)
from course_supporter.api.routes.portal_submissions import (
    router as portal_submissions_router,
)
from course_supporter.api.routes.public_numbers import (
    router as public_numbers_router,
)
from course_supporter.api.routes.references import router as references_router
from course_supporter.api.routes.storage import router as storage_router
from course_supporter.api.routes.student_submissions import (
    router as student_submissions_router,
)
from course_supporter.api.routes.students import router as students_router
from course_supporter.api.routes.test_objects import router as test_objects_router
from course_supporter.auth.rate_limiter import InMemoryRateLimiter
from course_supporter.auth.scopes import rate_limiter
from course_supporter.billing.payments.registry import payment_registry
from course_supporter.billing.public_numbers import (
    PublicNumbersStore,
    compute_with,
    start_key,
)
from course_supporter.config import Settings, settings
from course_supporter.logging_config import configure_logging
from course_supporter.storage.database import async_session, engine
from course_supporter.storage.s3 import S3Client

logger = structlog.get_logger()

CLEANUP_INTERVAL_SECONDS = 300


async def _cleanup_loop(limiter: InMemoryRateLimiter) -> None:
    """Periodic cleanup of expired rate limit entries."""
    while True:
        await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)
        try:
            cleaned = await asyncio.to_thread(limiter.cleanup)
            if cleaned:
                logger.debug("rate_limiter_cleanup", keys_removed=cleaned)
        except Exception:
            logger.exception("rate_limiter_cleanup_error")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    """Manage application startup and shutdown.

    Startup:
        - Create StageRouter (KD16) with ladder config + providers.
        - Compute (or read) the public numbers of this start.
        - Start rate limiter cleanup task.
    Shutdown:
        - Cancel cleanup task.
        - Dispose database engine (close connection pool).
    """
    configure_logging(
        environment=str(settings.environment),
        log_level=settings.log_level,
    )
    # Registry, ladders, the seven boot checks and the StageRouter: the same
    # function every worker runs at its startup (``boot``).
    app.state.stage_router = boot.build_checked_stage_router(
        settings, session_factory=async_session
    )
    # The payment providers switched on (BILLING_PROVIDERS): a name without
    # an adapter stops the startup here, not at the first checkout.
    payment_registry()

    # ARQ Redis pool for job enqueue. expires_extra_ms overrides ARQ's 24h
    # default pending-job TTL so an admitted queue tail is not silently failed
    # ("job expired") before this single worker reaches it (DD-3.3c-I). This
    # is the critical pool — the entire ingestion backlog is enqueued through
    # it; WorkerSettings wires the worker-side pool symmetrically.
    arq_redis = await create_pool(
        RedisSettings.from_dsn(settings.redis_url),
        expires_extra_ms=settings.intake_job_expires_ms,
    )
    app.state.arq_redis = arq_redis

    # The public numbers of this start (billing.public_numbers): computed by
    # the first process, read by the rest. A failure stops nothing — the
    # public address answers 503 and tries again on its next request.
    app.state.public_numbers = PublicNumbersStore(
        arq_redis,
        start_key(),
        compute_with(
            async_session,
            window_days=settings.public_numbers_window_days,
            min_sample=settings.public_numbers_min_sample,
        ),
    )
    await app.state.public_numbers.get()

    # Start rate limiter cleanup loop
    cleanup_task = asyncio.create_task(_cleanup_loop(rate_limiter))

    s3 = S3Client(
        endpoint_url=settings.s3_endpoint,
        access_key=settings.s3_access_key,
        secret_key=settings.s3_secret_key.get_secret_value(),
        bucket=settings.s3_bucket,
    )
    async with s3:
        await s3.ensure_bucket()
        app.state.s3_client = s3

        logger.info("app_started", environment=str(settings.environment))
        yield

    cleanup_task.cancel()
    await arq_redis.aclose()
    await engine.dispose()
    logger.info("app_stopped")


def docs_enabled(settings: Settings) -> bool:
    """Determine whether interactive documentation (/docs and /redoc) is enabled.

    Disabled in production (decision 2026-11-04) to prevent public access
    on https://api.pythoncourse.me. Enabled in development, testing, and staging.
    """
    return not settings.is_prod


app = FastAPI(
    title="Course Supporter",
    description="AI-powered course structuring from learning materials",
    version="0.1.0",
    lifespan=lifespan,
    debug=settings.is_dev,
    docs_url=None,
    redoc_url="/redoc" if docs_enabled(settings) else None,
)

app.mount(
    "/static",
    StaticFiles(
        directory=str(pathlib.Path(__file__).parent / "static"),
    ),
    name="static",
)


if docs_enabled(settings):

    @app.get("/docs", include_in_schema=False)
    async def custom_swagger_ui() -> HTMLResponse:
        """Swagger UI with branded CSS overlay."""
        html = get_swagger_ui_html(
            openapi_url=app.openapi_url or "/openapi.json",
            title=f"{app.title} — API Docs",
            swagger_ui_parameters={
                "docExpansion": "list",
                "defaultModelsExpandDepth": 0,
                "syntaxHighlight.theme": "monokai",
            },
        )
        # Inject custom CSS after the default Swagger CSS
        custom_link = '<link rel="stylesheet" href="/static/swagger.css">'
        body = html.body
        content = body.decode() if isinstance(body, bytes) else str(body)
        patched = content.replace("</head>", f"{custom_link}</head>")
        return HTMLResponse(patched)


app.add_middleware(RequestLoggingMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_allowed_origins,
    allow_credentials=settings.cors_allow_credentials,
    allow_methods=settings.cors_allowed_methods,
    allow_headers=settings.cors_allowed_headers,
    # A browser hides every other header from the page's script: without this
    # the portal cannot read how long a refusal by a rate limit lasts.
    expose_headers=["Retry-After"],
)


HEALTH_CHECK_TIMEOUT = 5.0


@app.get("/health")
async def health() -> JSONResponse:
    """Deep health check — verifies DB and S3 connectivity."""
    checks: dict[str, str] = {}
    overall = "ok"

    # DB check
    try:
        async with async_session() as session:
            await asyncio.wait_for(
                session.execute(text("SELECT 1")),
                timeout=HEALTH_CHECK_TIMEOUT,
            )
        checks["db"] = "ok"
    except (TimeoutError, OperationalError, SQLAlchemyError) as e:
        logger.warning("health_check_db_error", error=type(e).__name__)
        checks["db"] = f"error: {type(e).__name__}"
        overall = "degraded"
    except Exception as e:
        logger.error("health_check_db_unexpected", error=str(e), exc_info=True)
        checks["db"] = f"error: {type(e).__name__}"
        overall = "degraded"

    # S3 check
    try:
        s3_client = app.state.s3_client
        await asyncio.wait_for(
            s3_client.check_connectivity(),
            timeout=HEALTH_CHECK_TIMEOUT,
        )
        checks["s3"] = "ok"
    except (TimeoutError, ClientError) as e:
        logger.warning("health_check_s3_error", error=type(e).__name__)
        checks["s3"] = f"error: {type(e).__name__}"
        overall = "degraded"
    except Exception as e:
        logger.error("health_check_s3_unexpected", error=str(e), exc_info=True)
        checks["s3"] = f"error: {type(e).__name__}"
        overall = "degraded"

    # Redis check
    try:
        arq_redis = app.state.arq_redis
        await asyncio.wait_for(
            arq_redis.ping(),
            timeout=HEALTH_CHECK_TIMEOUT,
        )
        checks["redis"] = "ok"
    except (TimeoutError, ConnectionError, OSError) as e:
        logger.warning("health_check_redis_error", error=type(e).__name__)
        checks["redis"] = f"error: {type(e).__name__}"
        overall = "degraded"
    except Exception as e:
        logger.error("health_check_redis_unexpected", error=str(e), exc_info=True)
        checks["redis"] = f"error: {type(e).__name__}"
        overall = "degraded"

    status_code = 200 if overall == "ok" else 503
    return JSONResponse(
        status_code=status_code,
        content={
            "status": overall,
            "checks": checks,
            "timestamp": datetime.now(UTC).isoformat(timespec="seconds"),
        },
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(
    request: Request,
    exc: Exception,
) -> JSONResponse:
    """Catch-all handler for unhandled exceptions."""
    logger.error("unhandled_exception", exc_info=exc, path=request.url.path)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error"},
    )


app.include_router(nodes_router, prefix="/api/v1")
app.include_router(node_summaries_router, prefix="/api/v1")
app.include_router(documents_router, prefix="/api/v1")
app.include_router(references_router, prefix="/api/v1")
app.include_router(criteria_router, prefix="/api/v1")
app.include_router(test_objects_router, prefix="/api/v1")
app.include_router(homework_router, prefix="/api/v1")
app.include_router(jobs_router, prefix="/api/v1")
app.include_router(cost_router, prefix="/api/v1")
app.include_router(feedback_router, prefix="/api/v1")
app.include_router(storage_router, prefix="/api/v1")
app.include_router(config_router, prefix="/api/v1")
app.include_router(portal_auth_router, prefix="/api/v1")
app.include_router(portal_config_router, prefix="/api/v1")
app.include_router(portal_billing_router, prefix="/api/v1")
app.include_router(billing_router, prefix="/api/v1")
app.include_router(billing_estimates_router, prefix="/api/v1")
app.include_router(billing_outlook_router, prefix="/api/v1")
app.include_router(author_settings_router, prefix="/api/v1")
app.include_router(portal_submissions_router, prefix="/api/v1")
app.include_router(portal_materials_router, prefix="/api/v1")
app.include_router(portal_courses_router, prefix="/api/v1")
app.include_router(portal_recovery_router, prefix="/api/v1")
app.include_router(portal_join_router, prefix="/api/v1")
app.include_router(enrollment_links_router, prefix="/api/v1")
app.include_router(students_router, prefix="/api/v1")
app.include_router(student_submissions_router, prefix="/api/v1")
app.include_router(course_homework_router, prefix="/api/v1")
app.include_router(public_numbers_router, prefix="/api/v1")
