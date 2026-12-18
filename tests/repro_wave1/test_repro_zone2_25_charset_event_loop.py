"""Zone 2 No. 25: a large non-UTF-8 upload blocks the API's event loop.

Two halves. The code half (fast): ``create_document`` and ``confirm_upload``
are ``async def`` routes that call ``run_stage1`` directly -- no thread, no
executor. The measured half (slow): ``recover_text`` and ``run_stage1`` on a
5 and a 20 MiB cp1251 Markdown file, and the gap a concurrent coroutine sees
while the same call runs inline in a coroutine.
"""

from __future__ import annotations

import ast
import asyncio
import random
import time
from pathlib import Path

import pytest

import course_supporter.api.routes.documents as documents_module
from course_supporter.security.charset_recovery import recover_text
from course_supporter.security.stage1 import run_stage1

_OFFLOADERS = {"to_thread", "run_in_threadpool", "run_in_executor", "run_sync"}

_VOCABULARY = (
    "і в на що як не та це до для з за про від але або коли якщо також "
    "студент урок тема курс матеріал завдання програма функція змінна "
    "значення Python код рядок список словник цикл умова приклад результат "
    "пояснення розглянемо наступний перший другий важливо правильно можна "
    "потрібно"
)
_WORDS = _VOCABULARY.split()


def _cp1251_markdown(nbytes: int) -> bytes:
    rnd = random.Random(1)  # noqa: S311 -- reproducible filler text, not a secret
    lines: list[str] = []
    total = 0
    while total < nbytes:
        line = " ".join(rnd.choice(_WORDS) for _ in range(12)) + ".\n"
        lines.append(line)
        total += len(line)
    return "".join(lines).encode("cp1251")


def _direct_run_stage1_calls(route: str) -> list[int]:
    """Line numbers where ``route`` calls ``run_stage1`` outside any offloader."""
    tree = ast.parse(Path(documents_module.__file__).read_text(encoding="utf-8"))
    (fn,) = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == route
    ]
    offloaded: set[int] = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if name in _OFFLOADERS:
                offloaded.update(id(a) for a in ast.walk(node))
    return [
        node.lineno
        for node in ast.walk(fn)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", None) == "run_stage1"
        and id(node) not in offloaded
    ]


@pytest.mark.parametrize("route", ["create_document", "confirm_upload"])
def test_repro_zone2_25_route_runs_stage1_on_event_loop(route: str) -> None:
    lines = _direct_run_stage1_calls(route)
    print(f"\n{route}: run_stage1 called inline at documents.py:{lines}")
    assert lines, "found more than zero: the route calls run_stage1 inline"


@pytest.mark.slow
@pytest.mark.parametrize("mib", [5, 20])
def test_repro_zone2_25_charset_recovery_time(mib: int) -> None:
    raw = _cp1251_markdown(mib * 1024 * 1024)

    t0 = time.perf_counter()
    recovered = recover_text(raw, languages=["ukr"])
    recover_s = time.perf_counter() - t0

    t0 = time.perf_counter()
    result = run_stage1(
        filename="lesson.md", content=raw, context="authored", languages=["ukr"]
    )
    stage1_s = time.perf_counter() - t0

    print(
        f"\n{len(raw)} bytes: recover_text={recover_s:.2f}s "
        f"run_stage1={stage1_s:.2f}s encoding={recovered.encoding}"
    )
    # Found more than zero: the file really took the recovery path.
    assert recovered.verified and recovered.encoding == "cp1251"
    assert result.recovered_encoding == "cp1251"
    # The defect: whole seconds of synchronous CPU per upload.
    assert stage1_s > 1.0


@pytest.mark.slow
async def test_repro_zone2_25_inline_call_stalls_other_coroutines() -> None:
    """What the route's inline call does to everyone else on the loop."""
    raw = _cp1251_markdown(5 * 1024 * 1024)
    gaps: list[float] = []
    stop = asyncio.Event()

    async def ticker() -> None:
        last = time.perf_counter()
        while not stop.is_set():
            await asyncio.sleep(0.01)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now

    async def route_like() -> None:
        await asyncio.sleep(0.05)
        # Exactly what the route does: a plain call inside a coroutine.
        run_stage1(
            filename="lesson.md", content=raw, context="authored", languages=["ukr"]
        )
        stop.set()

    await asyncio.gather(ticker(), route_like())
    print(f"\nlongest loop stall seen by a 10 ms ticker: {max(gaps):.2f}s")
    assert gaps, "found more than zero ticks"
    assert max(gaps) > 1.0
