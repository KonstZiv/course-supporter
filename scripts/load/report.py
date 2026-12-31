"""The numbers of a run: steps, services, connections, the queue, the money.

    python /load/report.py q8 --group qc --scale 20

Reads the journal of ``load.py``, the samples of ``collect.py`` and — given a
``--group`` of students — their submissions, jobs and accounts in the database.
``--scale`` multiplies the queue's times back when the models ran compressed.
Exits with 1 when the money does not add up.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import psycopg

from course_supporter.config import get_settings

RESULTS = Path("/results")

QUEUE = """
SELECT extract(epoch FROM j.started_at - s.created_at)::float,
       extract(epoch FROM j.completed_at - s.created_at)::float,
       extract(epoch FROM j.completed_at - j.started_at)::float,
       s.status, s.id
FROM homework_submissions s
JOIN students st ON st.id = s.student_id
JOIN authored_documents d ON d.id = s.authored_document_id
LEFT JOIN jobs j ON j.id = s.job_id
WHERE st.external_id LIKE %(group)s AND (d.task_type = 'test') = %(tests)s
ORDER BY s.created_at
"""

# One row per student: the journal's sum by the meaning of each movement, what
# is still held, and what the works were charged against what was shown.
ACCOUNTS = """
WITH who AS (
    SELECT a.id, st.id AS student_id, st.external_id FROM billing_accounts a
    JOIN students st ON st.id = a.student_id WHERE st.external_id LIKE %(group)s
)
SELECT who.external_id,
  (SELECT coalesce(sum(units), 0) FROM billing_batches WHERE account_id = who.id),
  (SELECT coalesce(sum(units) FILTER (WHERE kind = 'credit'), 0)
        - coalesce(sum(units) FILTER (WHERE kind = 'debit'), 0)
   FROM billing_movements WHERE account_id = who.id),
  (SELECT coalesce(sum(units) FILTER (WHERE kind = 'reserve'), 0)
        - coalesce(sum(units) FILTER (WHERE kind = 'reserve_release'), 0)
        - coalesce(sum(units) FILTER (WHERE kind = 'debit'), 0)
   FROM billing_movements WHERE account_id = who.id),
  (SELECT count(*) FROM billing_reservations
   WHERE account_id = who.id AND state = 'active'),
  (SELECT coalesce(sum(fact_units), 0) FROM billing_reservations
   WHERE account_id = who.id AND state = 'settled'),
  (SELECT count(*) FROM billing_differences WHERE account_id = who.id)
FROM who ORDER BY 1
"""

REVIEWS = """
SELECT s.id::text, s.status,
  (SELECT count(*) FROM billing_reservations r
   WHERE r.action_key = s.id::text AND r.state = 'settled'),
  (SELECT sum(units) FROM billing_movements m
   WHERE m.action_key = s.id::text AND m.kind = 'debit'),
  (SELECT max(p_units) FROM action_cost_estimates e
   WHERE e.action_key = s.id::text),
  (SELECT count(*) FROM external_service_calls c WHERE c.job_id = s.job_id
   AND c.action = 'review_explanation' AND c.success),
  (SELECT count(*) FROM external_service_calls c WHERE c.job_id = s.job_id
   AND c.action = 'criteria_evaluation' AND c.success)
FROM homework_submissions s
JOIN students st ON st.id = s.student_id
JOIN authored_documents d ON d.id = s.authored_document_id
WHERE st.external_id LIKE %(group)s AND d.task_type <> 'test'
"""


def quantile(values: Sequence[float], share: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(share * len(ordered)))]


def _lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def steps(run: str) -> None:
    by_step: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for line in _lines(RESULTS / f"{run}.jsonl"):
        by_step[line["step"]].append(line)
    print(f"\n{'step':24}{'n':>6}{'median':>9}{'95%':>9}{'worst':>9}  statuses")
    for step, lines in sorted(by_step.items()):
        spent = [line["s"] for line in lines]
        statuses = dict(Counter(line["status"] for line in lines))
        print(
            f"{step:24}{len(lines):6}{quantile(spent, 0.5):9.3f}"
            f"{quantile(spent, 0.95):9.3f}{max(spent):9.3f}  {statuses}"
        )
    refused = [x for lines in by_step.values() for x in lines if x.get("body")]
    for line in refused[:3]:
        print(
            "refused:", {k: line[k] for k in ("at", "person", "step", "status", "body")}
        )


def services(run: str) -> None:
    path = RESULTS / f"{run}.samples.jsonl"
    if not path.exists():
        return
    samples = _lines(path)
    names = sorted({name for sample in samples for name in sample["memory"]})
    print(f"\n{'service':18}{'cores avg':>10}{'95%':>7}{'max':>7}{'MiB max':>9}")
    for name in names:
        cores = [s["cpu"][name] for s in samples if name in s["cpu"]]
        memory = max(s["memory"].get(name, 0) for s in samples)
        average = sum(cores) / len(cores)
        print(
            f"{name:18}{average:10.2f}{quantile(cores, 0.95):7.2f}"
            f"{max(cores):7.2f}{memory:9}"
        )
    total = [sum(s["cpu"].values()) for s in samples if s["cpu"]]
    print(
        f"{'all':18}{sum(total) / len(total):10.2f}{quantile(total, 0.95):7.2f}"
        f"{max(total):7.2f}{max(sum(s['memory'].values()) for s in samples):9}"
    )
    peak: Counter[str] = Counter()
    for sample in samples:
        now: Counter[str] = Counter()
        for row in sample["connections"]:
            for key in ("all", row["service"], f"{row['service']}: {row['state']}"):
                now[key] += row["count"]
            now["lock waits"] += row["lock_waits"]
        for key, count in now.items():
            peak[key] = max(peak[key], count)
    print("connections, peak:", dict(sorted(peak.items())))
    print("deadlocks:", samples[-1]["deadlocks"] - samples[0]["deadlocks"])
    longest = {
        name: max(sample["queues"][name] for sample in samples)
        for name in samples[0]["queues"]
    }
    print(
        "queues, longest:", longest, "| redis MiB:", max(s["redis_mb"] for s in samples)
    )


def queue(database: psycopg.Connection[Any], group: str, scale: float) -> None:
    for tests in (False, True):
        rows = database.execute(
            QUEUE, {"group": f"{group}-%", "tests": tests}
        ).fetchall()
        if not rows:
            continue
        print(
            f"\n{'tests' if tests else 'reviews'}: {len(rows)}, "
            f"{dict(Counter(row[3] for row in rows))}"
        )
        done = [row for row in rows if row[1] is not None]
        print(f"not finished yet: {len(rows) - len(done)}")
        if not done:
            continue
        print("minutes till the start / till the review, by the order of sending:")
        for place in (1, 10, 50, 100, 150, 200):
            if place <= len(rows) and rows[place - 1][1] is not None:
                start, ready, *_ = rows[place - 1]
                print(
                    f"  {place:4}  {start * scale / 60:7.1f} {ready * scale / 60:7.1f}"
                )
        waits = [row[1] * scale / 60 for row in done]
        work = [row[2] * scale for row in done]
        print(
            f"  till the review, minutes: median {quantile(waits, 0.5):.1f}, "
            f"95% {quantile(waits, 0.95):.1f}, worst {max(waits):.1f}; "
            f"one takes, seconds: median {quantile(work, 0.5):.0f}, "
            f"90% {quantile(work, 0.9):.0f}, worst {max(work):.0f}"
        )


def money(database: psycopg.Connection[Any], group: str) -> bool:
    """Whether every account adds up and every work was paid for once."""
    wanted = {"group": f"{group}-%"}
    wrong: list[str] = []
    accounts = database.execute(ACCOUNTS, wanted).fetchall()
    for name, credited, balance, held, active, charged, differences in accounts:
        if credited - charged != balance:
            wrong.append(f"{name}: journal {balance}, batches {credited} - {charged}")
        if held or active:
            wrong.append(f"{name}: {held} units held, {active} active reserves")
        if differences:
            wrong.append(f"{name}: {differences} differences")
    works = database.execute(REVIEWS, wanted).fetchall()
    for work, status, settled, debit, shown, explained, evaluated in works:
        if status != "completed":
            wrong.append(f"{work}: {status}")
        elif settled != 1 or debit is None or shown is None or debit > shown:
            wrong.append(f"{work}: settled {settled}, charged {debit}, shown {shown}")
        if explained > 1 or evaluated > 1:
            wrong.append(f"{work}: evaluated {evaluated}, explained {explained} times")
    charged = sum(row[3] or 0 for row in works)
    shown = sum(row[4] or 0 for row in works)
    print(
        f"\nmoney: {len(accounts)} accounts, {len(works)} works, "
        f"charged {charged} of {shown} shown, {len(wrong)} wrong"
    )
    for line in wrong[:10]:
        print("  ", line)
    return not wrong


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run")
    parser.add_argument("--group", help="the students whose works and money to read")
    parser.add_argument("--scale", type=float, default=1.0)
    args = parser.parse_args()
    steps(args.run)
    services(args.run)
    if args.group:
        dsn = get_settings().database_url.replace("+psycopg", "")
        with psycopg.connect(dsn) as database:
            queue(database, args.group, args.scale)
            if not money(database, args.group):
                sys.exit(1)


if __name__ == "__main__":
    main()
