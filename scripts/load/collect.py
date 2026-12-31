"""What the server is doing while a run goes: a sample every few seconds.

    python /load/collect.py --run q8          # until interrupted

Processor and memory of every service (from Docker), the database's connections
by service and state, its lock waits and deadlocks, the length of the queues.
One JSON line per sample in ``/results/<run>.samples.jsonl``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import time
from pathlib import Path
from typing import Any

import aiohttp
import psycopg
from redis.asyncio import Redis

from course_supporter.config import get_settings

RESULTS = Path("/results")
PROJECT = "cs-load"
MEASURED = {
    "app",
    "worker",
    "homework-worker",
    "mail-worker",
    "postgres",
    "redis",
    "seaweedfs",
}
QUEUES = {"materials": "arq:queue", "reviews": "homework", "mail": "mail"}
CONNECTIONS = """
SELECT host(client_addr), state,
       coalesce(max(extract(epoch FROM now() - state_change)), 0)::float, count(*),
       count(*) FILTER (WHERE wait_event_type = 'Lock')
FROM pg_stat_activity
WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()
GROUP BY 1, 2
"""
DEADLOCKS = "SELECT deadlocks FROM pg_stat_database WHERE datname = current_database()"


async def _containers(docker: aiohttp.ClientSession) -> dict[str, tuple[str, str]]:
    """The measured services: container id → its name and its address."""
    label = json.dumps({"label": [f"com.docker.compose.project={PROJECT}"]})
    async with docker.get("/containers/json", params={"filters": label}) as response:
        found = await response.json()
    services = {}
    for container in found:
        service = container["Labels"]["com.docker.compose.service"]
        networks = container["NetworkSettings"]["Networks"].values()
        address = next(iter(networks))["IPAddress"]
        if service in MEASURED:
            number = container["Labels"]["com.docker.compose.container-number"]
            name = service if number == "1" else f"{service} {number}"
            services[container["Id"]] = (name, address)
    return services


async def _usage(docker: aiohttp.ClientSession, container: str) -> tuple[float, float]:
    """Processor seconds spent so far, and the memory in use in MiB."""
    path = f"/containers/{container}/stats?stream=false&one-shot=true"
    async with docker.get(path) as response:
        stats = await response.json()
    memory = stats["memory_stats"]
    details = memory.get("stats", {})
    cache = details.get("total_inactive_file", details.get("inactive_file", 0))
    spent = stats["cpu_stats"]["cpu_usage"]["total_usage"] / 1e9
    return spent, (memory.get("usage", 0) - cache) / 2**20


async def collect(run: str, every: float) -> None:
    settings = get_settings()
    dsn = settings.database_url.replace("+psycopg", "")
    redis = Redis.from_url(settings.redis_url)
    base = "http://docker"
    connector = aiohttp.UnixConnector("/var/run/docker.sock")
    async with (
        aiohttp.ClientSession(base, connector=connector) as docker,
        await psycopg.AsyncConnection.connect(dsn, autocommit=True) as database,
    ):
        services = await _containers(docker)
        names = {address: service for service, address in services.values()}
        before: dict[str, tuple[float, float]] = {}
        with (RESULTS / f"{run}.samples.jsonl").open("w") as out:
            while True:
                sample: dict[str, Any] = {"at": time.time(), "cpu": {}, "memory": {}}
                usages = await asyncio.gather(
                    *(_usage(docker, container) for container in services),
                    return_exceptions=True,
                )
                for (service, _), usage in zip(services.values(), usages, strict=True):
                    if isinstance(usage, BaseException):
                        continue  # the container is being restarted
                    now, (spent, memory) = time.time(), usage
                    if service in before:
                        then, had = before[service]
                        cores = max(0.0, (spent - had) / (now - then))
                        sample["cpu"][service] = round(cores, 3)
                    before[service] = (now, spent)
                    sample["memory"][service] = round(memory)
                rows = await (await database.execute(CONNECTIONS)).fetchall()
                sample["connections"] = [
                    {
                        "service": names.get(address, "other"),
                        "state": state,
                        "longest_s": round(longest, 1),
                        "count": count,
                        "lock_waits": waits,
                    }
                    for address, state, longest, count, waits in rows
                ]
                row = await (await database.execute(DEADLOCKS)).fetchone()
                sample["deadlocks"] = row[0] if row else None
                sample["queues"] = {
                    name: await redis.zcard(key) for name, key in QUEUES.items()
                }
                sample["redis_mb"] = round(
                    (await redis.info("memory"))["used_memory"] / 2**20, 1
                )
                out.write(json.dumps(sample) + "\n")
                out.flush()
                await asyncio.sleep(every)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", required=True)
    parser.add_argument("--every", type=float, default=3.0)
    args = parser.parse_args()
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(collect(args.run, args.every))


if __name__ == "__main__":
    main()
