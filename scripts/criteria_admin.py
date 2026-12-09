"""Criteria administration CLI (task 13b, steps 1 and 3): the stored lists' scopes.

Form 3 of a criteria list puts ``scope`` — ``place`` (one place of the work
shows it) or ``work`` (only the whole work does) — on every item that gets a
verdict. New lists are composed with it; the lists stored before are marked by
this command, one model call per list, through the router's stage
``criteria_scope_marking``. What it reads, asks and writes:
``src/course_supporter/homework/criteria_scope_marking.py``.

Usage::

    docker exec -it course-supporter-app python -m scripts.criteria_admin <command> ...
    uv run python -m scripts.criteria_admin <command> ...              # locally

On production ALWAYS first ``--dry-run`` (counts and the price only); the real
run is a separate decision of the administrator:

    mark-scope [--tenant <id|name>] [--limit N] [--remark] [--dry-run]
    normalize-scope [--dry-run]

Without ``--remark`` only the items without a mark are asked about and written,
so a second run calls nothing. ``--remark`` asks about every item that gets a
verdict again, marked or not, and replaces its mark (addendum 3, 2026-12-07:
the marks of the first run on prod) — but for a mark the author set
(``scope_by_author``, step 3), which it neither asks about nor replaces; the
same conditional write, the same check of the whole answer. Every mark is
written through the net (step 3): a ``place`` on a text with a sign of the
whole work is written as ``work``. With ``--dry-run`` it counts and prices what it
would ask. The price is the first rung's, its output at the rung's ceiling: a
reasoning rung bills its reasoning as output.

``normalize-scope`` (step 3) calls no model: in the live lists of the model and
the live edits of the authors it writes ``work`` where a stored ``place`` is
read as ``work`` by the net, on items without ``scope_by_author``, by the same
conditional write into the same row. ``--dry-run`` counts the lists and items
it would change and writes nothing; a second run changes nothing.

Every call writes its register row under a ``criteria_scope_marking`` job; no
movement of the billing journal is written — the spend is the platform's. The
output carries ids, counts and prices only, never a criterion's text.

Exit status: 0 every list found was marked or aligned (or a dry run); 1
refused (the message says why; nothing written); 2 usage error; 4 a list was
skipped (its line says why; the next run asks again).
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from course_supporter.config import get_settings
from course_supporter.homework.criteria_scope_marking import (
    STAGE_NAME,
    NormalizeReport,
    Outcome,
    RunReport,
    mark_scope,
    normalize_scope,
)
from course_supporter.llm.factory import create_stage_router
from course_supporter.llm.ladder_config import (
    load_ladder_config,
    validate_ladders_against_registry,
)
from course_supporter.llm.registry import load_registry
from course_supporter.storage.orm import Tenant

EXIT_REFUSED = 1
EXIT_SKIPPED = 4


class RefusedError(Exception):
    """The command cannot run as asked; nothing was written."""


# ── Output ─────────────────────────────────────────────────────────────


def _usd(value: Decimal | float | None) -> str:
    return "n/a" if value is None else f"${value:.6f}"


def render(report: RunReport) -> str:
    """The report as the administrator reads it: ids, counts and prices only."""
    if report.dry_run:
        return "\n".join(
            (
                "dry run: nothing sent, nothing written",
                f"lists to mark: {report.found_lists}",
                f"items to mark: {report.found_items}",
                f"estimate (stage {STAGE_NAME}, first rung, output at its "
                f"ceiling): {_usd(report.estimate_usd)}",
            )
        )
    lines = [f"lists found: {report.found_lists}  items: {report.found_items}"]
    total = Decimal(0)
    for entry in report.lists:
        call = entry.call_id or "-"
        if entry.outcome is Outcome.MARKED:
            lines.append(
                f"  {entry.layer.value:<6} {entry.list_id}  marked  "
                f"place {entry.place}  work {entry.work}  "
                f"call {call}  {_usd(entry.cost_usd)}"
            )
        else:
            lines.append(
                f"  {entry.layer.value:<6} {entry.list_id}  SKIPPED "
                f"{entry.outcome.value}: {entry.reason}  "
                f"call {call}  {_usd(entry.cost_usd)}"
            )
        total += entry.cost_usd or 0
    marked = sum(entry.outcome is Outcome.MARKED for entry in report.lists)
    lines.append(
        f"marked {marked}  skipped {len(report.lists) - marked}  total {_usd(total)}"
    )
    return "\n".join(lines)


def render_normalize(report: NormalizeReport) -> str:
    """``normalize-scope``'s report: counts and ids only."""
    if report.dry_run:
        return "\n".join(
            (
                "dry run: nothing written",
                f"lists to align: {report.lists}",
                f"items to align: {report.items}",
            )
        )
    lines = [f"lists aligned: {report.lists}  items: {report.items}"]
    lines.extend(
        f"  SKIPPED {list_id}: the list changed while it was being aligned"
        for list_id in report.changed_meanwhile
    )
    return "\n".join(lines)


# ── Running ────────────────────────────────────────────────────────────


async def resolve_tenant(session: AsyncSession, value: str) -> uuid.UUID:
    """The tenant's id from its id or its name."""
    try:
        return uuid.UUID(value)
    except ValueError:
        pass
    tenant_id = (
        await session.execute(select(Tenant.id).where(Tenant.name == value))
    ).scalar_one_or_none()
    if tenant_id is None:
        raise RefusedError(f"tenant {value!r} not found")
    return tenant_id


async def run_mark_scope(
    session_factory: async_sessionmaker[AsyncSession], args: argparse.Namespace
) -> RunReport:
    """``mark-scope`` on the given database; the router is built for a real run.

    A dry run loads only the stage and the registry, for the price: no router
    exists in it, so nothing can be sent.
    """
    settings = get_settings()
    tenant_id = None
    if args.tenant is not None:
        async with session_factory() as session:
            tenant_id = await resolve_tenant(session, args.tenant)
    registry = load_registry(settings.external_services_path)
    ladder_config = load_ladder_config(settings.ladders_dir)
    if args.dry_run:
        return await mark_scope(
            session_factory,
            None,
            tenant_id=tenant_id,
            limit=args.limit,
            dry_run=True,
            remark=args.remark,
            stage=ladder_config.get_stage(STAGE_NAME),
            registry=registry,
        )
    validate_ladders_against_registry(ladder_config, registry)
    router = create_stage_router(
        settings,
        ladder_config=ladder_config,
        registry=registry,
        session_factory=session_factory,
    )
    return await mark_scope(
        session_factory,
        router,
        tenant_id=tenant_id,
        limit=args.limit,
        dry_run=False,
        remark=args.remark,
    )


async def run(args: argparse.Namespace) -> tuple[str, int]:
    """Run one command; its output and exit status."""
    engine = create_async_engine(get_settings().database_url)
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        if args.command == "normalize-scope":
            aligned = await normalize_scope(factory, dry_run=args.dry_run)
            code = EXIT_SKIPPED if aligned.changed_meanwhile else 0
            return render_normalize(aligned), code
        report = await run_mark_scope(factory, args)
    finally:
        await engine.dispose()
    skipped = any(entry.outcome is not Outcome.MARKED for entry in report.lists)
    return render(report), EXIT_SKIPPED if skipped else 0


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return number


def build_parser() -> argparse.ArgumentParser:
    """The command line (module docstring)."""
    parser = argparse.ArgumentParser(description="Criteria administration CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser(
        "mark-scope",
        help="mark 'place' / 'work' on the stored lists' items without a mark",
    )
    p.add_argument("--tenant", help="tenant id or name; all tenants when omitted")
    p.add_argument("--limit", type=_positive, help="at most this many lists")
    p.add_argument(
        "--remark",
        action="store_true",
        help=(
            "ask about the items that have a mark too, and replace their marks "
            "(never a mark the author set)"
        ),
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="count the lists and items and estimate the price; send and write nothing",
    )

    n = sub.add_parser(
        "normalize-scope",
        help=(
            "write 'work' where a stored model's 'place' is read as 'work' by "
            "the net; no model call"
        ),
    )
    n.add_argument(
        "--dry-run",
        action="store_true",
        help="count the lists and items that would change; write nothing",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Entry point: run the command, print its result."""
    args = build_parser().parse_args(argv)
    try:
        out, code = asyncio.run(run(args))
    except RefusedError as exc:
        sys.stderr.write(f"refused: {exc}\n")
        return EXIT_REFUSED
    sys.stdout.write(out + "\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
