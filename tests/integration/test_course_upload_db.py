"""``scripts/course_upload.py`` against the real app, in process.

The acceptance locks of task Б-1: a section lands as the list describes it, a
second run writes nothing, a late video takes its own place, a lost answer
stops the next run instead of doubling, nothing is written without
``--execute``, and the author's key never shows.

No network: the app is reached through ``httpx.ASGITransport``, the storage and
the queue are fakes, the video probe is stubbed.

Requires ``docker compose up -d`` (PostgreSQL); run with ``--run-db``.
"""

from __future__ import annotations

import json
import zipfile
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from httpx import ASGITransport, AsyncClient
from pptx import Presentation
from scripts import course_upload
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from course_supporter.api.app import app
from course_supporter.api.deps import (
    get_arq_redis,
    get_current_tenant,
    get_s3_client,
)
from course_supporter.auth import scopes
from course_supporter.auth.context import TenantContext
from course_supporter.ingestion.video_pipeline import media
from course_supporter.storage.database import get_session
from course_supporter.storage.orm import (
    AuthoredDocument,
    CourseNode,
    ProjectBase,
)
from tests._helpers.open_courses import FakeArq, World, drop_world, make_world
from tests._helpers.work_cleanup import drop_work_of_tenant

pytestmark = pytest.mark.requires_db

type Sessions = async_sessionmaker[AsyncSession]
type Fault = Callable[
    [httpx.Request, httpx.AsyncBaseTransport], Awaitable[httpx.Response | None]
]

KEY = "cs_live_the-secret-of-the-author"


# ── The app behind a wire that is watched ──────────────────────────


class FakeS3:
    """Keeps what is uploaded; a URL the app can read its key back from."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    async def upload_smart(
        self, *, stream: AsyncIterator[bytes], key: str, **_: Any
    ) -> tuple[str, int]:
        self.objects[key] = b"".join([chunk async for chunk in stream])
        return f"http://s3.test/{key}", len(self.objects[key])

    async def upload_file(self, key: str, data: bytes, _type: str) -> str:
        self.objects[key] = data
        return f"http://s3.test/{key}"

    async def delete_object(self, key: str) -> None:
        self.objects.pop(key, None)

    def extract_key(self, url: str) -> str | None:
        prefix = "http://s3.test/"
        return url.removeprefix(prefix) if url.startswith(prefix) else None


class Wire(httpx.AsyncBaseTransport):
    """The app's transport, recording each request; ``fault`` may step in."""

    def __init__(self) -> None:
        self.inner = ASGITransport(app=app)
        self.sent: list[tuple[str, str, bytes]] = []
        self.fault: Fault | None = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await request.aread()
        self.sent.append((request.method, request.url.path, request.content))
        if self.fault is not None:
            answer = await self.fault(request, self.inner)
            if answer is not None:
                return answer
        return await self.inner.handle_async_request(request)

    @property
    def writes(self) -> list[tuple[str, str]]:
        """Requests that change something: the price routes are reads."""
        return [
            (method, path)
            for method, path, _ in self.sent
            if method != "GET" and not path.endswith("/estimate")
        ]


@dataclass
class Run:
    code: int
    lines: list[str]

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


@dataclass
class Bench:
    """A world, the app over it, and a course list in a temporary folder."""

    world: World
    sessions: Sessions
    folder: Path
    client: AsyncClient
    wire: Wire = field(default_factory=Wire)
    slept: list[float] = field(default_factory=list)

    @property
    def manifest(self) -> Path:
        return self.folder / "course.yaml"

    @property
    def state(self) -> dict[str, Any]:
        path = self.folder / "course.state.json"
        data: dict[str, Any] = (
            json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        )
        return data

    async def run(self, *argv: str) -> Run:
        lines: list[str] = []

        async def sleep(seconds: float) -> None:
            self.slept.append(seconds)

        code = await course_upload.run(
            [argv[0], str(self.manifest), *argv[1:]],
            say=lines.append,
            transport=self.wire,
            sleep=sleep,
        )
        return Run(code, lines)

    async def upload(self, *argv: str) -> Run:
        return await self.run("upload", "--section", "01", *argv)

    async def create(self) -> Run:
        done = await self.upload("--create-course", "--execute")
        assert done.code == 0, done.text
        return done

    async def section(self, key: str = "01") -> dict[str, Any]:
        """The section as the server shows it to the author."""
        state = self.state
        resp = await self.client.get(f"/api/v1/nodes/{state['course']}/detail")
        assert resp.status_code == 200, resp.text
        [node] = [
            c for c in resp.json()["children"] if c["id"] == state["sections"][key]
        ]
        found: dict[str, Any] = node
        return found

    async def titles(self) -> list[str | None]:
        return [d["title"] for d in (await self.section())["authored_documents"]]

    async def processed(self) -> None:
        """Every material processed: what the worker would have done."""
        async with self.sessions() as session:
            await session.execute(
                update(AuthoredDocument)
                .where(
                    AuthoredDocument.id.in_(
                        [e["id"] for e in self.state["materials"].values()]
                    )
                )
                .values(job_id=None)
            )
            await session.commit()


@asynccontextmanager
async def _app(
    world: World, sessions: Sessions, *, real_auth: bool = False
) -> AsyncIterator[None]:
    async def _session() -> AsyncIterator[AsyncSession]:
        async with sessions() as session:
            yield session

    tenant = TenantContext(
        tenant_id=world.tenant_a,
        tenant_name=world.tenant_a_name,
        scopes=["prep", "check"],
        plan_id="basic",
        key_prefix="cs_test",
    )
    storage, queue = FakeS3(), FakeArq()
    app.dependency_overrides[get_session] = _session
    app.dependency_overrides[get_s3_client] = lambda: storage
    app.dependency_overrides[get_arq_redis] = lambda: queue
    if not real_auth:
        app.dependency_overrides[get_current_tenant] = lambda: tenant
    try:
        yield
    finally:
        app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _quiet_surroundings(monkeypatch: pytest.MonkeyPatch) -> None:
    async def probe(url: str) -> float:
        return 600.0

    monkeypatch.setattr(media, "probe_intake_duration_sec", probe)
    monkeypatch.setattr(scopes.rate_limiter, "check", lambda *_: (True, 0))
    monkeypatch.setenv("COURSE_SUPPORTER_API_KEY", KEY)
    monkeypatch.setenv("COURSE_SUPPORTER_API", "http://localhost")


@pytest.fixture()
async def bench(session_factory: Sessions, tmp_path: Path) -> AsyncIterator[Bench]:
    world = await make_world(session_factory)
    write_course(tmp_path)
    async with (
        _app(world, session_factory),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        yield Bench(world, session_factory, tmp_path, client)
    async with session_factory() as session:
        # Before the jobs: a soft-deleted material refuses their SET NULL.
        nodes = select(CourseNode.id).where(CourseNode.tenant_id == world.tenant_a)
        await session.execute(
            delete(AuthoredDocument).where(AuthoredDocument.course_node_id.in_(nodes))
        )
        await session.commit()
    for tenant in (world.tenant_a, world.tenant_b):
        await drop_work_of_tenant(session_factory, tenant)
    await drop_world(session_factory, world)


# ── The course list ────────────────────────────────────────────────

TEST_YAML = """\
title: Перевірте себе
questions:
- text: Чи 1 непарне?
  options:
  - text: так
    correct: true
  - text: ні
    correct: false
"""


def material(key: str, purpose: str, **fields: Any) -> dict[str, Any]:
    return {"key": key, "purpose": purpose, **fields}


def section_materials() -> list[dict[str, Any]]:
    """Eight materials of the section; one video is not recorded yet."""
    return [
        material("01.guide", "guide", file="01/methodology.md"),
        material("01.1a", "lecture_video", url="https://youtu.be/aaa", title="Ролик А"),
        material("01.1b", "lecture_video", url=None, title="Ролик Б"),
        material("01.1a-t", "short_test", file="01/test.yaml", title="Перевірте себе"),
        material("01.slides", "slides", file="01/slides.pptx", title="Слайди"),
        material("01.notes", "notes", file="01/notes.md", title="Конспект"),
        material("01.5", "homework", file="01/homework.md", title="Позивний"),
        material(
            "01.6",
            "project",
            file="01/project.md",
            base="01/base.zip",
            title="Проєкт",
        ),
    ]


def write_manifest(
    folder: Path, materials: list[dict[str, Any]], *, title: str = "Тема 1"
) -> None:
    data = {
        "title": "Python Starter",
        "language": "uk",
        "sections": [{"key": "01", "title": title, "materials": materials}],
    }
    (folder / "course.yaml").write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )


def write_course(folder: Path) -> None:
    (folder / "01").mkdir()
    for name in ("methodology", "notes", "homework", "project"):
        (folder / "01" / f"{name}.md").write_text(
            f"# {name}\n\nНапишіть програму, яка друкує своє ім'я.\n", encoding="utf-8"
        )
    (folder / "01" / "test.yaml").write_text(TEST_YAML, encoding="utf-8")
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[1])
    slide.shapes.title.text = "Перша програма"
    deck.save(str(folder / "01" / "slides.pptx"))
    with zipfile.ZipFile(folder / "01" / "base.zip", "w") as archive:
        archive.writestr("main.py", "print('hello')\n")
    write_manifest(folder, section_materials())


UPLOADED = [
    None,
    "Ролик А",
    "Перевірте себе",
    "Слайди",
    "Конспект",
    "Позивний",
    "Проєкт",
]


def creations(wire: Wire) -> int:
    return sum(
        1
        for method, path, _ in wire.sent
        if method == "POST" and path.endswith("/documents")
    )


# ── 1. A section lands as the list describes it ────────────────────


async def test_a_section_is_laid_out_as_the_list(bench: Bench) -> None:
    done = await bench.create()

    section = await bench.section()
    assert section["title"] == "Тема 1"
    documents = section["authored_documents"]
    assert [d["title"] for d in documents] == UPLOADED
    assert [d["order"] for d in documents] == list(range(7))
    assert [(d["source_type"], d["task_type"]) for d in documents] == [
        ("text", None),
        ("video", None),
        ("test_object", "test"),
        ("presentation", None),
        ("text", None),
        ("text", "task"),
        ("text", "project"),
    ]
    assert [d["material_role"] for d in documents] == ["methodological"] + [
        "educational"
    ] * 6
    assert documents[2]["test_state"] == "draft"
    base = await bench.client.get(f"/api/v1/documents/{documents[6]['id']}/base")
    assert base.status_code == 200, base.text
    assert "01.1b" in done.text
    assert set(bench.state["materials"]) == {
        m["key"] for m in section_materials() if m["key"] != "01.1b"
    }


async def test_the_state_is_written_after_each_creation(bench: Bench) -> None:
    seen: list[int] = []

    async def look(
        request: httpx.Request, inner: httpx.AsyncBaseTransport
    ) -> httpx.Response | None:
        if request.method == "POST" and request.url.path.endswith("/documents"):
            seen.append(len(bench.state.get("materials", {})))
        return None

    bench.wire.fault = look
    await bench.create()

    assert seen == list(range(7))


# ── 2. A second run writes nothing ─────────────────────────────────


async def test_a_second_run_writes_nothing(bench: Bench) -> None:
    await bench.create()
    before = len(bench.wire.sent)

    again = await bench.upload("--execute")

    assert again.code == 0, again.text
    assert [
        (method, path)
        for method, path, _ in bench.wire.sent[before:]
        if method != "GET" and not path.endswith("/estimate")
    ] == []


# ── 3. A late video takes its own place ────────────────────────────


async def test_a_video_that_appears_later_takes_its_place(bench: Bench) -> None:
    await bench.create()
    materials = section_materials()
    materials[2]["url"] = "https://youtu.be/bbb"
    write_manifest(bench.folder, materials)
    made = creations(bench.wire)

    done = await bench.upload("--execute")

    assert done.code == 0, done.text
    assert creations(bench.wire) == made + 1
    assert await bench.titles() == [*UPLOADED[:2], "Ролик Б", *UPLOADED[2:]]


async def test_a_new_title_is_brought_to_the_server(bench: Bench) -> None:
    await bench.create()
    materials = section_materials()
    materials[5]["title"] = "Конспект: друга редакція"
    write_manifest(bench.folder, materials, title="Тема 1. Перша програма")

    done = await bench.upload("--execute")

    assert done.code == 0, done.text
    assert (await bench.section())["title"] == "Тема 1. Перша програма"
    assert (await bench.titles())[4] == "Конспект: друга редакція"


async def test_a_changed_file_is_only_reported(bench: Bench) -> None:
    await bench.create()
    (bench.folder / "01" / "notes.md").write_text("# інше\n", encoding="utf-8")
    before = len(bench.wire.writes)

    done = await bench.upload("--execute")

    assert done.code == 0, done.text
    assert "01.notes" in done.text and "змінил" in done.text
    assert len(bench.wire.writes) == before


# ── 4. A lost answer never doubles ─────────────────────────────────


def lose_answer(ending: str, *, number: int) -> Fault:
    """The ``number``-th such POST reaches the app; its answer is lost."""
    count = 0

    async def fault(
        request: httpx.Request, inner: httpx.AsyncBaseTransport
    ) -> httpx.Response | None:
        nonlocal count
        if request.method == "POST" and request.url.path.endswith(ending):
            count += 1
            if count == number:
                await (await inner.handle_async_request(request)).aread()
                raise httpx.ReadError("the line dropped")
        return None

    return fault


async def test_a_lost_answer_stops_the_next_run_and_adopt_goes_on(
    bench: Bench,
) -> None:
    bench.wire.fault = lose_answer("/documents", number=3)
    broken = await bench.upload("--create-course", "--execute")
    assert broken.code == 1, broken.text
    assert set(bench.state["materials"]) == {"01.guide", "01.1a"}
    bench.wire.fault = None
    listed = (await bench.section())["authored_documents"]
    lost = listed[-1]["id"]
    before = len(bench.wire.writes)

    stopped = await bench.upload("--execute")

    assert stopped.code == 1, stopped.text
    assert f"--adopt КЛЮЧ={lost}" in stopped.text
    assert len(bench.wire.writes) == before

    done = await bench.upload("--execute", "--adopt", f"01.1a-t={lost}")

    assert done.code == 0, done.text
    assert await bench.titles() == UPLOADED
    assert bench.state["materials"]["01.1a-t"]["id"] == lost


@pytest.mark.parametrize(("ending", "kind"), [("/children", "01"), ("/nodes", None)])
async def test_a_lost_answer_on_a_section_or_course_is_not_repeated(
    bench: Bench, ending: str, kind: str | None
) -> None:
    bench.wire.fault = lose_answer(ending, number=1)
    broken = await bench.upload("--create-course", "--execute")
    assert broken.code == 1, broken.text
    bench.wire.fault = None
    before = len(bench.wire.writes)

    stopped = await bench.upload("--create-course", "--execute")

    assert stopped.code == 1, stopped.text
    assert len(bench.wire.writes) == before
    assert ("--adopt 01=" if kind else "--course ") in stopped.text
    hint = stopped.text.split("--adopt " if kind else "--course ")[1].split()[0]
    value = hint.split("=")[-1].strip("«»`.,")
    resumed = await bench.upload(
        "--execute", *(["--adopt", f"01={value}"] if kind else ["--course", value])
    )
    assert resumed.code == 0, resumed.text
    assert await bench.titles() == UPLOADED


async def test_a_material_the_state_does_not_know_stops_before_any_change(
    bench: Bench,
) -> None:
    await bench.create()
    section = bench.state["sections"]["01"]
    stranger = await bench.client.post(
        f"/api/v1/nodes/{section}/documents",
        data={"source_type": "text"},
        files={"file": ("x.md", b"# x\n", "text/markdown")},
    )
    assert stranger.status_code == 201, stranger.text
    materials = section_materials()
    materials[5]["title"] = "Інша назва"
    write_manifest(bench.folder, materials)
    before = len(bench.wire.writes)

    stopped = await bench.upload("--execute")

    assert stopped.code == 1, stopped.text
    assert stranger.json()["id"] in stopped.text
    assert len(bench.wire.writes) == before


# ── Keys that changed or moved in the list ─────────────────────────


def write_sections(folder: Path, *sections: dict[str, Any]) -> None:
    data = {"title": "Python Starter", "language": "uk", "sections": list(sections)}
    (folder / "course.yaml").write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )


def block(key: str, title: str, materials: list[dict[str, Any]]) -> dict[str, Any]:
    return {"key": key, "title": title, "materials": materials}


async def test_a_renamed_material_key_stops_instead_of_doubling(bench: Bench) -> None:
    await bench.create()
    old = bench.state["materials"]["01.notes"]["id"]
    materials = section_materials()
    materials[5]["key"] = "01.conspect"
    write_manifest(bench.folder, materials)
    made = creations(bench.wire)

    stopped = await bench.upload("--execute")

    assert creations(bench.wire) == made, stopped.text
    assert stopped.code == 1, stopped.text
    assert f"--adopt КЛЮЧ={old}" in stopped.text

    done = await bench.upload("--execute", "--adopt", f"01.conspect={old}")

    assert done.code == 0, done.text
    assert creations(bench.wire) == made
    assert "01.notes" not in bench.state["materials"]
    assert await bench.titles() == UPLOADED


async def test_a_material_dropped_from_the_list_does_not_block(bench: Bench) -> None:
    await bench.create()
    materials = section_materials()
    del materials[5]
    write_manifest(bench.folder, materials)

    done = await bench.upload("--execute")

    assert done.code == 0, done.text
    assert await bench.titles() == [*UPLOADED[:4], *UPLOADED[5:], "Конспект"]


@pytest.mark.parametrize("title", ["Тема 1", "Тема 1, нова назва"])
async def test_a_renamed_section_key_stops_instead_of_doubling(
    bench: Bench, title: str
) -> None:
    await bench.create()
    node = bench.state["sections"]["01"]
    materials = [
        m | {"key": "1" + m["key"].removeprefix("01")} for m in section_materials()
    ]
    write_sections(bench.folder, block("1", title, materials))
    before = len(bench.wire.writes)

    stopped = await bench.run("upload", "--section", "1", "--execute")

    assert len(bench.wire.writes) == before, stopped.text
    assert stopped.code == 1, stopped.text
    assert f"--adopt 1={node}" in stopped.text

    adopts = [f"1={node}"] + [
        f"1{key.removeprefix('01')}={entry['id']}"
        for key, entry in bench.state["materials"].items()
    ]
    made = creations(bench.wire)
    done = await bench.run(
        "upload",
        "--section",
        "1",
        "--execute",
        *[arg for pair in adopts for arg in ("--adopt", pair)],
    )

    assert done.code == 0, done.text
    assert creations(bench.wire) == made
    assert bench.state["sections"] == {"1": node}


@pytest.mark.parametrize("again", [[], ["--again", "01.notes"]])
async def test_a_material_moved_to_another_section_is_not_uploaded_twice(
    bench: Bench, again: list[str]
) -> None:
    await bench.create()
    materials = section_materials()
    moved = materials.pop(5)
    write_sections(
        bench.folder,
        block("01", "Тема 1", materials),
        block("02", "Тема 2", [moved]),
    )
    made = creations(bench.wire)

    done = await bench.run("upload", "--section", "02", "--execute", *again)

    assert done.code == 0, done.text
    assert creations(bench.wire) == made
    assert "у розділі «Тема 1»" in done.text


async def test_a_key_cut_in_a_long_answer_is_still_blotted_out(bench: Bench) -> None:
    async def echo(
        request: httpx.Request, inner: httpx.AsyncBaseTransport
    ) -> httpx.Response | None:
        return httpx.Response(502, text="x" * 290 + request.headers["x-api-key"])

    bench.wire.fault = echo

    refused = await bench.upload("--create-course", "--execute")

    assert refused.code == 1
    assert KEY[:8] not in refused.text


# ── 5. Without --execute nothing is written ────────────────────────


async def test_no_command_writes_without_execute(bench: Bench) -> None:
    dry = await bench.upload("--create-course")
    assert dry.code == 0, dry.text
    assert bench.wire.writes == []
    assert bench.state == {}

    await bench.create()
    materials = section_materials()
    materials[2]["url"] = "https://youtu.be/bbb"
    materials[5]["title"] = "Інша назва"
    write_manifest(bench.folder, materials, title="Інша тема")
    before = len(bench.wire.writes)
    state = bench.state

    for argv in (
        ("upload", "--section", "01"),
        ("publish", "--section", "01"),
        ("status",),
        ("check",),
    ):
        done = await bench.run(*argv)
        assert done.code == 0, f"{argv}: {done.text}"
    assert len(bench.wire.writes) == before
    assert bench.state == state


async def test_a_dry_run_names_the_plan_and_the_price(bench: Bench) -> None:
    dry = await bench.upload("--create-course")

    assert dry.code == 0, dry.text
    for material_ in section_materials():
        assert material_["key"] in dry.text
    assert "юніт" in dry.text and "$" in dry.text
    assert "10.0 хв" in dry.text and "16 хв" in dry.text


async def test_a_dry_run_shows_the_balance_and_the_moves(bench: Bench) -> None:
    await bench.create()
    materials = section_materials()
    materials[2]["url"] = "https://youtu.be/bbb"
    write_manifest(bench.folder, materials)

    dry = await bench.upload()

    assert dry.code == 0, dry.text
    assert "Залишок" in dry.text
    assert "переставити 01.1b" in dry.text


# ── 6. What the panel deleted stays deleted until --again ──────────


async def test_a_deleted_material_comes_back_only_with_again(bench: Bench) -> None:
    await bench.create()
    gone = bench.state["materials"]["01.5"]["id"]
    deleted = await bench.client.delete(f"/api/v1/documents/{gone}")
    assert deleted.status_code == 204, deleted.text
    made = creations(bench.wire)

    done = await bench.upload("--execute")

    assert done.code == 0, done.text
    assert "01.5" in done.text and "--again" in done.text
    assert creations(bench.wire) == made

    back = await bench.upload("--execute", "--again", "01.5")

    assert back.code == 0, back.text
    assert creations(bench.wire) == made + 1
    assert await bench.titles() == UPLOADED
    assert bench.state["materials"]["01.5"]["id"] != gone

    once_more = await bench.upload("--execute", "--again", "01.5")

    assert once_more.code == 0, once_more.text
    assert creations(bench.wire) == made + 1


# ── 7. The key never shows ─────────────────────────────────────────


async def test_the_key_never_shows_when_the_server_refuses_it(
    session_factory: Sessions,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    world = await make_world(session_factory)
    write_course(tmp_path)
    try:
        async with (
            _app(world, session_factory, real_auth=True),
            AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            bench = Bench(world, session_factory, tmp_path, client)
            refused = await bench.upload("--create-course", "--execute")
    finally:
        await drop_world(session_factory, world)

    assert refused.code == 1, refused.text
    assert "401" in refused.text
    captured = capsys.readouterr()
    assert KEY not in refused.text + captured.out + captured.err
    assert KEY not in json.dumps(bench.state)


async def test_a_key_the_server_echoes_is_blotted_out(bench: Bench) -> None:
    async def echo(
        request: httpx.Request, inner: httpx.AsyncBaseTransport
    ) -> httpx.Response | None:
        assert request.headers["x-api-key"] == KEY
        return httpx.Response(400, json={"detail": {"code": "NO", "details": KEY}})

    bench.wire.fault = echo

    refused = await bench.upload("--create-course", "--execute")

    assert refused.code == 1
    assert "NO" in refused.text
    assert KEY not in refused.text


# ── 8. Purposes, before and after the server knows them ────────────


def knows_purposes(kept: dict[str, str]) -> Fault:
    """A server that stores ``purpose``: it echoes it on PATCH and GET."""

    async def fault(
        request: httpx.Request, inner: httpx.AsyncBaseTransport
    ) -> httpx.Response | None:
        parts = request.url.path.split("/")
        if parts[-2:-1] != ["documents"]:
            return None
        if request.method == "PATCH":
            sent = json.loads(request.content)
            if "purpose" in sent:
                kept[parts[-1]] = sent["purpose"]
        real = await inner.handle_async_request(request)
        body = json.loads(await real.aread())
        body["purpose"] = kept.get(parts[-1])
        return httpx.Response(real.status_code, json=body)

    return fault


def purposes(wire: Wire) -> list[str]:
    return [
        json.loads(content)["purpose"]
        for method, _, content in wire.sent
        if method == "PATCH" and b'"purpose"' in content
    ]


SENT = [
    "lecture_video",
    "short_test",
    "slides",
    "notes",
    "homework",
]


def _unaware(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _unaware(v) for k, v in value.items() if k != "purpose"}
    if isinstance(value, list):
        return [_unaware(v) for v in value]
    return value


async def old_server(
    request: httpx.Request, inner: httpx.AsyncBaseTransport
) -> httpx.Response | None:
    """A server that never heard of ``purpose``, whatever the app under test knows."""
    if request.method == "PATCH":
        headers = {k: v for k, v in request.headers.items() if k != "content-length"}
        body = _unaware(json.loads(request.content))
        request = httpx.Request("PATCH", request.url, headers=headers, json=body)
    real = await inner.handle_async_request(request)
    content = await real.aread()
    if not content:
        return httpx.Response(real.status_code)
    return httpx.Response(real.status_code, json=_unaware(json.loads(content)))


async def test_a_server_without_purposes_is_named_once_then_taught(
    bench: Bench,
) -> None:
    bench.wire.fault = old_server
    done = await bench.create()
    assert done.text.count("призначень сервер ще не знає") == 1
    assert purposes(bench.wire) == SENT

    kept: dict[str, str] = {}
    bench.wire.fault = knows_purposes(kept)
    bench.wire.sent.clear()
    taught = await bench.upload("--execute")

    assert taught.code == 0, taught.text
    assert "призначень" not in taught.text
    assert sorted(purposes(bench.wire)) == sorted(SENT)
    assert sorted(kept.values()) == sorted(SENT)

    bench.wire.sent.clear()
    settled = await bench.upload("--execute")

    assert settled.code == 0, settled.text
    assert bench.wire.writes == []


async def test_a_server_with_purposes_gets_them_once(bench: Bench) -> None:
    bench.wire.fault = knows_purposes({})

    done = await bench.create()

    assert "призначень" not in done.text
    assert purposes(bench.wire) == SENT


# ── 9. Refusals ────────────────────────────────────────────────────


async def test_busy_and_too_many_requests_are_waited_out(bench: Bench) -> None:
    refused = {"POST-documents": 2, "reorder": 3}

    async def fault(
        request: httpx.Request, inner: httpx.AsyncBaseTransport
    ) -> httpx.Response | None:
        path = request.url.path
        if path.endswith("/reorder") and refused["reorder"]:
            refused["reorder"] -= 1
            return httpx.Response(409, json={"detail": {"code": "MATERIALS_BUSY"}})
        if (
            request.method == "POST"
            and path.endswith("/documents")
            and refused["POST-documents"]
        ):
            refused["POST-documents"] -= 1
            return httpx.Response(
                429, headers={"Retry-After": "7"}, json={"detail": "slow down"}
            )
        return None

    await bench.create()
    materials = section_materials()
    materials[2]["url"] = "https://youtu.be/bbb"
    write_manifest(bench.folder, materials)
    bench.wire.fault = fault

    done = await bench.upload("--execute")

    assert done.code == 0, done.text
    assert refused == {"POST-documents": 0, "reorder": 0}
    assert bench.slept.count(7.0) == 2
    assert await bench.titles() == [*UPLOADED[:2], "Ролик Б", *UPLOADED[2:]]


async def test_materials_busy_past_five_waits_asks_to_run_again(bench: Bench) -> None:
    await bench.create()
    materials = section_materials()
    materials[2]["url"] = "https://youtu.be/bbb"
    write_manifest(bench.folder, materials)

    async def busy(
        request: httpx.Request, inner: httpx.AsyncBaseTransport
    ) -> httpx.Response | None:
        if request.url.path.endswith("/reorder"):
            return httpx.Response(409, json={"detail": {"code": "MATERIALS_BUSY"}})
        return None

    bench.wire.fault = busy
    stopped = await bench.upload("--execute")

    assert stopped.code == 1, stopped.text
    assert "ще раз" in stopped.text
    assert len(bench.slept) == 5
    assert "01.1b" in bench.state["materials"]


async def test_an_overloaded_intake_is_tried_three_more_times(bench: Bench) -> None:
    async def full(
        request: httpx.Request, inner: httpx.AsyncBaseTransport
    ) -> httpx.Response | None:
        if request.method == "POST" and request.url.path.endswith("/documents"):
            return httpx.Response(
                503,
                headers={"Retry-After": "7200"},
                json={"detail": {"code": "INTAKE_OVERLOADED", "details": "full"}},
            )
        return None

    bench.wire.fault = full
    stopped = await bench.upload("--create-course", "--execute")

    assert stopped.code == 1, stopped.text
    assert creations(bench.wire) == 4
    assert len(bench.slept) == 3 and max(bench.slept) <= 60


async def test_a_refusal_in_the_middle_stops_with_the_state_whole(
    bench: Bench,
) -> None:
    count = 0

    async def refuse_third(
        request: httpx.Request, inner: httpx.AsyncBaseTransport
    ) -> httpx.Response | None:
        nonlocal count
        if request.method == "POST" and request.url.path.endswith("/documents"):
            count += 1
            if count == 3:
                return httpx.Response(
                    422, json={"detail": {"code": "BAD", "details": "not that file"}}
                )
        return None

    bench.wire.fault = refuse_third
    stopped = await bench.upload("--create-course", "--execute")

    assert stopped.code == 1, stopped.text
    assert "BAD" in stopped.text and "not that file" in stopped.text
    assert "01.1a-t" in stopped.text
    assert count == 3
    assert set(bench.state["materials"]) == {"01.guide", "01.1a"}

    bench.wire.fault = None
    done = await bench.upload("--execute")

    assert done.code == 0, done.text
    assert await bench.titles() == UPLOADED


async def test_a_data_file_is_uploaded_in_its_place(bench: Bench) -> None:
    (bench.folder / "01" / "marks.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    materials = section_materials()
    materials.insert(
        5, material("01.data", "task_data", file="01/marks.csv", title="Дані")
    )
    write_manifest(bench.folder, materials)

    done = await bench.upload("--create-course", "--execute")

    assert done.code == 0, done.text
    assert "01.data завантажено" in done.text
    assert await bench.titles() == [*UPLOADED[:4], "Дані", *UPLOADED[4:]]
    [data] = [
        document
        for document in (await bench.section())["authored_documents"]
        if document["source_type"] == "data"
    ]
    assert (data["purpose"], data["state"]) == ("task_data", "ready")


# ── publish and status ─────────────────────────────────────────────


async def test_status_waits_for_a_guide_only_when_the_list_has_one(
    bench: Bench,
) -> None:
    materials = {m["key"]: m for m in section_materials()}
    guide, notes = materials["01.guide"], materials["01.notes"]
    write_sections(bench.folder, block("01", "Тема 1", [notes]))
    await bench.create()
    await bench.processed()

    bare = await bench.run("status", "--section", "01")

    assert "методички в переліку немає" in bare.text, bare.text
    assert "Розділ 01 готовий до здач" in bare.text, bare.text

    write_sections(bench.folder, block("01", "Тема 1", [guide, notes]))
    added = await bench.upload("--execute")
    assert added.code == 0, added.text

    waiting = await bench.run("status", "--section", "01")

    assert "Розділ 01 не готовий" in waiting.text, waiting.text
    assert "методичку не оброблено" in waiting.text, waiting.text
    assert "методички в переліку немає" not in waiting.text, waiting.text


async def test_publish_and_status_say_when_the_section_takes_work(
    bench: Bench,
) -> None:
    await bench.create()

    priced = await bench.run("publish", "--section", "01")
    assert priced.code == 0, priced.text
    assert "01.1a-t" in priced.text and "юніт" in priced.text

    early = await bench.run("status")
    assert "не готовий" in early.text

    published = await bench.run("publish", "--section", "01", "--execute")
    assert published.code == 0, published.text
    assert (await bench.section())["authored_documents"][2]["test_state"] == (
        "published"
    )
    before = len(bench.wire.writes)
    again = await bench.run("publish", "--section", "01", "--execute")
    assert again.code == 0 and len(bench.wire.writes) == before

    await bench.processed()
    normalizing = await bench.run("status")
    assert "не готовий" in normalizing.text and "01.6" in normalizing.text

    async with bench.sessions() as session:
        await session.execute(
            update(ProjectBase)
            .where(
                ProjectBase.authored_document_id
                == bench.state["materials"]["01.6"]["id"]
            )
            .values(state="ready")
        )
        await session.commit()
    ready = await bench.run("status", "--section", "01")

    assert ready.code == 0, ready.text
    assert "Розділ 01 готовий до здач" in ready.text
    assert "01.1b" in ready.text
