"""Student administration CLI (Б-2): delete a student's account on request.

Terms and privacy policy 1.2 (in force from 2026-12-09): a student asks
support to delete their account; within 30 days the platform deletes the
login, the name and the e-mail, and keeps the work and its reviews without a
link to the person. The request arrives by e-mail; the administrator runs
this command in the application container. What it erases and what it keeps:
``src/course_supporter/student_deletion/README.md``.

Usage::

    docker exec -it course-supporter-app python -m scripts.student_admin <command> ...
    uv run python -m scripts.student_admin <command> ...              # locally

``delete`` writes nothing unless ``--execute`` is given: without it the command
is a dry run (counts and sums only), and ``--dry-run`` says the same. On
production ALWAYS first the dry run; the real run is a separate decision of the
administrator:

    delete --tenant <id|name> --student <id> --actor <who> \\
        --reason "<ground, no personal data>" [--execute | --dry-run]

    finish-storage --tenant <id|name> --student <id> --actor <who>
        # after a delete whose storage step failed or never ran (exit 3, or
        # "already deleted ... run finish-storage"): removes the old objects
        # left in the student's submission folders

No money is returned here, and no file's content changes: before the deletion
support offers the student a refund of the unused units through the payment
provider; the dry run prints, batch by batch, the unused units and the sum.

Exit status:

* 0 — success;
* 1 — refused: the message says why, and nothing is written;
* 2 — usage error (``--dry-run`` together with ``--execute`` is one);
* 3 — the deletion IS committed but a later step failed (storage or Redis after
  the retries, or an unexpected error); for ``finish-storage`` — some objects
  are left. See the ERROR line and run ``finish-storage``;
* 4 — an unexpected error (the database, the storage, a defect), and the
  deletion is not known to be committed: run ``delete`` again without
  ``--execute``, which says whether the student is deleted.

Of an error only the type is printed: its text can hold personal data.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from course_supporter.config import get_settings
from course_supporter.storage.s3 import S3Client
from course_supporter.student_deletion import (
    DeletionRefusedError,
    DeletionReport,
    RunProgress,
    delete_student,
    finish_storage,
)

EXIT_REFUSED = 1
EXIT_AFTER_COMMIT_FAILED = 3
EXIT_UNEXPECTED = 4

HOW_TO_EXECUTE = (
    "to delete, run the same command with --execute (and without --dry-run)"
)
"""The last line of a dry run's report."""


# ── Output ─────────────────────────────────────────────────────────────


def render(report: DeletionReport) -> str:
    """The report as the administrator reads it: ids, counts and sums only."""
    head = "dry run: nothing written" if report.dry_run else "deleted"
    lines = [f"student {report.student_id}  tenant {report.tenant_id}  {head}"]
    lines.append("would change:" if report.dry_run else "changed:")
    for p in report.places:
        lines.append(f"  {p.place:<30} {p.rows:>5} {p.unit}  [{p.fields}]")
    if not report.redis_checked:
        lines.append("  (redis not reachable: its counters were not checked)")
    if report.dry_run:
        if report.held_submissions:
            lines.append(
                f"{report.held_submissions} held submission(s) to be cancelled "
                "(status rejected), their reserves released, nothing charged"
            )
        if report.stuck_submissions:
            lines.append(
                f"{report.stuck_submissions} stuck submission(s) to be cancelled the "
                "same way: no job goes on with them, no change for an hour"
            )
        lines.append(
            f"in progress: {report.unfinished_submissions} unfinished "
            f"submission(s), {report.active_reserves} active reserve(s)"
            + (
                "  -> the real run refuses until they finish"
                if report.unfinished_submissions or report.active_reserves
                else ""
            )
        )
        lines.append(_checkouts(report))
        lines.append(
            "signup requests under an unconfirmed address, left as they are: "
            f"{report.unconfirmed_signups}"
        )
    lines.append(
        "units (refund = amount paid x unused / batch units, rounded down; "
        "through the payment provider, by support):"
    )
    if not report.batches:
        lines.append("  no valid batch")
    for b in report.batches:
        if b.kind == "purchase":
            money = (
                f"paid {b.amount_paid_minor} {b.currency}  "
                f"refund {b.refund_minor} {b.currency} (minor units)"
            )
        else:
            label = "gift (administrator's credit)" if b.kind == "gift" else "test"
            money = f"{label}  refund 0"
        held = f"  held {b.held}" if b.held else ""
        lines.append(
            f"  batch {b.batch_id}  {b.kind:<8} unused {b.unused}/{b.units}"
            f"{held}  {money}"
        )
    totals: dict[str, int] = {}
    for b in report.batches:
        if b.kind == "purchase" and b.currency:
            totals[b.currency] = totals.get(b.currency, 0) + b.refund_minor
    for currency, total in sorted(totals.items()):
        lines.append(f"  total refund {total} {currency} (minor units)")
    if report.same_email_elsewhere:
        lines.append("same confirmed e-mail in other tenants (support decides):")
        lines.extend(
            f"  student {sid}  tenant {tid}" for sid, tid in report.same_email_elsewhere
        )
    else:
        lines.append("same confirmed e-mail in other tenants: none")
    lines.extend(
        f"submission file not found: {str(submission_id)[:8]}"
        for submission_id in report.missing_files
    )
    if report.failed_steps:
        lines.append(
            "FAILED after the commit: "
            + ", ".join(report.failed_steps)
            + " (see the ERROR line; storage: run finish-storage)"
        )
    if report.dry_run:
        lines.append(HOW_TO_EXECUTE)
    return "\n".join(lines)


def _checkouts(report: DeletionReport) -> str:
    line = f"checkouts without a payment: {len(report.checkouts)}"
    if report.checkouts:
        opened = ", ".join(
            f"{at.astimezone(UTC):%Y-%m-%d %H:%M} UTC" for at in report.checkouts
        )
        line += f" ({opened})"
    if report.fresh_checkouts:
        line += (
            "  -> the real run refuses: a payment may be on its way; wait until "
            "it completes or expires"
        )
    return line


# ── Running ────────────────────────────────────────────────────────────


@asynccontextmanager
async def _infrastructure(
    *, with_redis: bool
) -> AsyncIterator[tuple[async_sessionmaker[AsyncSession], S3Client, Redis | None]]:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, hide_parameters=True)
    redis: Redis | None = Redis.from_url(settings.redis_url) if with_redis else None
    try:
        async with S3Client(
            endpoint_url=settings.s3_endpoint,
            access_key=settings.s3_access_key,
            secret_key=settings.s3_secret_key.get_secret_value(),
            bucket=settings.s3_bucket,
        ) as s3:
            yield async_sessionmaker(engine, expire_on_commit=False), s3, redis
    finally:
        if redis is not None:
            await redis.aclose()
        await engine.dispose()


async def run(args: argparse.Namespace, progress: RunProgress) -> tuple[str, int]:
    """Run one command; its output and exit status. ``progress`` tells the
    caller, when this raises, whether a deletion is already committed."""
    if args.command == "delete":
        async with _infrastructure(with_redis=True) as (factory, s3, redis):
            report = await delete_student(
                factory,
                s3,
                redis,
                tenant=args.tenant,
                student_id=args.student,
                actor=args.actor,
                reason=args.reason,
                dry_run=not args.execute,
                progress=progress,
            )
        code = EXIT_AFTER_COMMIT_FAILED if report.failed_steps else 0
        return render(report), code
    async with _infrastructure(with_redis=False) as (factory, s3, _):
        done = await finish_storage(
            factory, s3, tenant=args.tenant, student_id=args.student, actor=args.actor
        )
    out = f"student {args.student}  removed {done.removed} old object(s)"
    if done.failed_submission_ids:
        failed = ", ".join(str(i) for i in done.failed_submission_ids)
        out += f"\nFAILED for submission(s): {failed}"
    if done.missing_submission_ids:
        missing = ", ".join(str(i) for i in done.missing_submission_ids)
        out += (
            "\nNOT TOUCHED, the submission's own file is not in the storage and an "
            f"old object may be the only copy of the work: {missing}\n"
            "Compare the submission's folder with its file_url, put the work back "
            "under that key and run finish-storage again"
        )
    if done.failed_submission_ids or done.missing_submission_ids:
        return out, EXIT_AFTER_COMMIT_FAILED
    return out, 0


def build_parser() -> argparse.ArgumentParser:
    """The command line (module docstring)."""
    parser = argparse.ArgumentParser(description="Student administration CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    # No abbreviations: ``--e`` must not be read as ``--execute``.
    p = sub.add_parser(
        "delete", help="delete a student's account on request", allow_abbrev=False
    )
    p.add_argument("--tenant", required=True, help="tenant id or name")
    p.add_argument("--student", required=True, type=uuid.UUID)
    p.add_argument("--actor", required=True, help="who runs it")
    p.add_argument(
        "--reason",
        required=True,
        help="the ground, e.g. a ticket number; no e-mail address",
    )
    mode = p.add_mutually_exclusive_group()
    mode.add_argument(
        "--execute", action="store_true", help="really delete the account"
    )
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="count and sum only, write nothing (the same as without --execute)",
    )

    p = sub.add_parser(
        "finish-storage", help="remove old objects a failed storage step left"
    )
    p.add_argument("--tenant", required=True, help="tenant id or name")
    p.add_argument("--student", required=True, type=uuid.UUID)
    p.add_argument("--actor", required=True, help="who runs it")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Entry point: run the command, print its result."""
    args = build_parser().parse_args(argv)
    progress = RunProgress()
    try:
        out, code = asyncio.run(run(args, progress))
        sys.stdout.write(out + "\n")
    except DeletionRefusedError as exc:
        sys.stderr.write(f"refused: {exc}\n")
        return EXIT_REFUSED
    except (Exception, KeyboardInterrupt) as exc:
        # Not the text and no traceback: PostgreSQL's DETAIL quotes the row.
        error = type(exc).__name__
        if progress.committed:
            sys.stderr.write(
                f"failed after the commit: {error}; the student IS deleted: "
                "run finish-storage\n"
            )
            return EXIT_AFTER_COMMIT_FAILED
        sys.stderr.write(
            f"failed: {error}; run delete without --execute to see whether the "
            "student is deleted\n"
        )
        return EXIT_UNEXPECTED
    return code


if __name__ == "__main__":
    sys.exit(main())
