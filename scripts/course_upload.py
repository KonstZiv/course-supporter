"""Upload a course from one list file, over the author API (Б-1, 29.12).

The list (``course.yaml``) names the sections of a course and, in the order a
student sees them, their materials. A section may hold sections of its own, one
level deep. The script creates the sections, describes them, uploads
the materials, puts them in order, names them and publishes the tests through
the routes the author's panel uses. It never touches the database, the storage
or Redis, and it deletes nothing. A second run changes only what differs from
the list, so a course can be filled in parts over weeks.

Usage (from the repository root)::

    uv run python -m scripts.course_upload check   course.yaml
    uv run python -m scripts.course_upload upload  course.yaml --section 01 [--execute]
    uv run python -m scripts.course_upload publish course.yaml --section 01 [--execute]
    uv run python -m scripts.course_upload status  course.yaml [--section 01]
    uv run python -m scripts.course_upload criteria course.yaml --section 01
                                                    [--scope changed] [--execute]

    --api URL         default $COURSE_SUPPORTER_API; https (http: localhost only)
    --course ID       the course, when it exists already
    --create-course   make a new one (upload)
    --adopt KEY=ID    bind a server material or section the state does not know
    --again KEY       upload again what was deleted on the server

The author's key is $COURSE_SUPPORTER_API_KEY, else asked for without echo. It
is never an argument, never printed and never written to the state.

Nothing is written to the server without ``--execute``: ``upload`` then shows
the plan and the price of every new material, ``publish`` the price of every
test, ``criteria`` what the tasks are checked by and what composing it costs.

A task takes students' works only once its criteria are composed, and only the
author has them composed: ``status`` names the tasks that wait for it, and a
section with one is not ready.

``criteria`` is about the section and the sections inside it. ``--scope`` is the
lists to compose: ``missing`` (the default) — the tasks without criteria, but not
those a repeat does not help (``limit_reached``, ``composition_error``);
``changed`` — those whose guide or section's description has changed since.
They are composed one after another, 2 or 3 minutes each: run the command again
without ``--execute`` to see where they stand.

The list (paths are relative to it; a section or material ``key`` is unique in
the whole file)::

    title: "Python Starter"
    language: uk
    description: "Перший курс програмування."
    sections:
      - key: "01"
        title: "Тема 1. Перша програма"
        description: |
          Що таке програма, як запустити.
        materials:
          - {key: "01.guide", purpose: guide, file: "01/methodology.md"}
          - {key: "01.1a", purpose: lecture_video, url: "https://youtu.be/…",
             title: "Що таке програма"}
      - key: "18"
        title: "Фінальні проєкти"
        sections:
          - key: "18.1"
            title: "Проєкт 1"
            materials:
              - {key: "18.1.guide", purpose: guide, file: "18/1/methodology.md"}

``description`` (course or section) is optional, 1 to 5000 characters. Without the
field the script leaves the server's description as it is. A section needs
``materials``, ``sections`` or both. ``upload --section`` takes a key of either
level and handles that section's own materials only; the outer section is
uploaded before the ones inside it.

``purpose``: ``lecture_video`` (``url``; ``null`` — not recorded yet),
``short_test`` and ``lesson_test`` (``.yaml``), ``slides``, ``notes``,
``homework``, ``extra_homework``, ``project`` (with an optional ``base``
archive), ``guide`` (the one that needs no ``title``), ``task_data``.

State: ``course.state.json`` beside the list maps each key to its server id and
the file's SHA-256 (or the URL). It is written after every successful action.
Keep it: without it the script stops at whatever it does not recognise.

Exit status: 0 — done; 1 — stopped (the message says why; what was done is in
the state, and another run is safe); 2 — the list or the arguments are wrong.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import hashlib
import mimetypes
import os
import sys
import uuid
from collections.abc import Awaitable, Callable, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Final, NamedTuple, Self, cast
from urllib.parse import urlsplit

import fitz
import httpx
import structlog
import yaml
from docx import Document
from pptx import Presentation
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from course_supporter.api.schemas import AuthoredDocumentUpdateRequest
from course_supporter.billing.charging import price_of
from course_supporter.billing.estimates import processing_e_usd
from course_supporter.cost_estimate.actions import MaterialFactors
from course_supporter.homework.test_completeness import incomplete_places
from course_supporter.homework.test_yaml import DraftRefusedError, load_test_yaml
from course_supporter.ingestion.text import SUPPORTED_EXTENSIONS
from course_supporter.ingestion.video_pipeline import media
from course_supporter.language import normalize_and_validate
from course_supporter.security.exceptions import SecurityRejectedError
from course_supporter.security.file_type import extension_of
from course_supporter.security.stage1 import archive_kind_for_filename
from course_supporter.security.text_screen import screen_text

EXIT_STOPPED: Final = 1
EXIT_USAGE: Final = 2
PROCESSING_PER_VIDEO_MINUTE: Final = 1.6
_BUSY_RETRIES: Final = 5
_INTAKE_RETRIES: Final = 3
_RATE_RETRIES: Final = 10
_LONGEST_WAIT: Final = 60.0
_INTAKE_CODES: Final = ("INTAKE_OVERLOADED", "INTAKE_PROBE_UNAVAILABLE")
_DATA_REFUSED: Final = "сервер ще не приймає файлів даних"

type Say = Callable[[str], None]
type Sleep = Callable[[float], Awaitable[None]]
type Node = dict[str, Any]


class ListError(Exception):
    """The list or the arguments are wrong (exit 2)."""


class StopError(Exception):
    """The run cannot go on (exit 1)."""


class RefusedError(StopError):
    """The server's refusal, in words."""

    def __init__(self, status: int, code: str | None, details: str) -> None:
        super().__init__(f"сервер відмовив: {status} {code or ''} {details}")
        self.status, self.code, self.details = status, code, details


# ── The list ───────────────────────────────────────────────────────


class Kind(NamedTuple):
    """What a purpose is on the server."""

    source_type: str
    extensions: frozenset[str] = frozenset()
    task_type: str | None = None
    role: str | None = None
    has_purpose: bool = True


_TEXT = frozenset(ext.lstrip(".") for ext in SUPPORTED_EXTENSIONS)
_TEST = Kind("text", frozenset({"yaml", "yml"}), task_type="test")
_HOMEWORK = Kind("text", _TEXT, task_type="task")
KINDS: Final[dict[str, Kind]] = {
    "lecture_video": Kind("video"),
    "short_test": _TEST,
    "lesson_test": _TEST,
    "slides": Kind("presentation", frozenset({"pdf", "pptx", "ppt"})),
    "notes": Kind("text", _TEXT),
    "homework": _HOMEWORK,
    "extra_homework": _HOMEWORK,
    "project": Kind("text", _TEXT, task_type="project", has_purpose=False),
    "guide": Kind("text", _TEXT, role="methodological", has_purpose=False),
    "task_data": Kind("data"),
}


def _context(info: ValidationInfo) -> dict[str, Any]:
    """What ``load_list`` hands to the validators; they share and fill it."""
    return cast("dict[str, Any]", info.context)


class _Entry(BaseModel):
    """A part of the list that has a ``key``, unique in the whole file."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    key: str = Field(min_length=1)

    @field_validator("key")
    @classmethod
    def _unique(cls, key: str, info: ValidationInfo) -> str:
        if key in _context(info)["keys"]:
            raise ValueError("ключ повторюється")
        _context(info)["keys"].add(key)
        return key


class Material(_Entry):
    purpose: str
    title: str | None = None
    file: Path | None = None
    url: str | None = None
    base: Path | None = None

    @property
    def kind(self) -> Kind:
        return KINDS[self.purpose]

    @property
    def is_test(self) -> bool:
        return self.kind.task_type == "test"

    @field_validator("title")
    @classmethod
    def _as_the_server_stores_it(cls, title: str | None) -> str | None:
        if title is None:
            return None
        try:
            checked = AuthoredDocumentUpdateRequest(title=title).title or ""
            return screen_text(checked, name="title", mode="strict").text
        except ValidationError:
            raise ValueError("назва має бути 1–200 знаків в один рядок") from None
        except SecurityRejectedError as exc:
            raise ValueError(f"назву сервер не прийме: {exc.detail}") from None

    @field_validator("file", "base")
    @classmethod
    def _beside_the_list(cls, path: Path | None, info: ValidationInfo) -> Path | None:
        return None if path is None else _context(info)["folder"] / path

    @model_validator(mode="after")
    def _fits_the_purpose(self, info: ValidationInfo) -> Self:
        if self.purpose not in KINDS:
            raise ValueError(f"невідоме призначення «{self.purpose}»")
        source, other = ("file", "url")
        if self.purpose == "lecture_video":
            source, other = other, source
        absent = source not in self.model_fields_set
        if source == "file":  # only a video may wait for its url
            absent = self.file is None
        if absent or other in self.model_fields_set:
            raise ValueError(f"для {self.purpose} потрібне поле {source}, без {other}")
        if self.url is not None and not self.url.startswith(("http://", "https://")):
            raise ValueError("url має починатися з http:// або https://")
        if not self.title and self.purpose != "guide":
            raise ValueError("потрібна назва (title)")
        if self.base and self.purpose != "project":
            raise ValueError("base буває лише в project")
        if _context(info)["check_files"]:
            _check_files(self, _context(info)["language"])
        return self


def _described(text: str | None) -> str:
    """A description that is there says something; ``null`` is not "none"."""
    if text is None or not 1 <= len(text) <= 5000:
        raise ValueError("опис має бути 1–5000 знаків (без опису приберіть поле)")
    return text


#: Absent means "leave the server's own": the validator never sees the default.
Description = Annotated[str | None, AfterValidator(_described)]


class Section(_Entry):
    title: str = Field(min_length=1)
    description: Description = None
    materials: list[Material] = []
    sections: list[Section] = []  # after ``materials``: each sets its own scope

    @field_validator("sections")
    @classmethod
    def _one_level(cls, inner: list[Section]) -> list[Section]:
        if deeper := [s.key for s in inner if s.sections]:
            raise ValueError(f"«{deeper[0]}»: глибше одного вкладеного рівня не можна")
        return inner

    @model_validator(mode="after")
    def _holds_something(self) -> Self:
        if not self.materials and not self.sections:
            raise ValueError("потрібні materials чи sections")
        return self

    @field_validator("key")
    @classmethod
    def _scope(cls, key: str, info: ValidationInfo) -> str:
        # Files of other sections may not be written yet: only this run's count.
        _context(info)["check_files"] = _context(info)["wanted"] in (None, key)
        return key


class Course(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1)
    language: str
    description: Description = None
    sections: list[Section] = Field(min_length=1)

    def every_section(self) -> list[Section]:
        """Both levels, each section before the ones inside it."""
        return [s for top in self.sections for s in (top, *top.sections)]

    @field_validator("language")
    @classmethod
    def _allowed(cls, language: str, info: ValidationInfo) -> str:
        _context(info)["language"] = normalize_and_validate(language)
        return str(_context(info)["language"])


def _check_files(material: Material, language: str) -> None:
    """Raise on what the server would refuse in the material's files."""
    for path in (material.file, material.base):
        if path is not None and not path.is_file():
            raise ValueError(f"немає файла {path}")
    if material.base and archive_kind_for_filename(material.base.name) is None:
        raise ValueError("base має бути архівом .zip, .tar.gz, .tgz або .gz")
    path, wanted = material.file, material.kind.extensions
    if path is None or not wanted:  # a video, or data: the server decides
        return
    ext = extension_of(path.name)
    if ext not in wanted:
        allowed = ", ".join(sorted(wanted))
        raise ValueError(f"для {material.purpose} потрібен файл: {allowed}")
    if ext in ("docx", "pdf", "pptx", "ppt"):
        return
    content = path.read_bytes()
    try:
        content.decode("utf-8")
        if not material.is_test:
            return
        draft = load_test_yaml(content, language=language, filename=path.name).body
    except UnicodeDecodeError:
        raise ValueError(f"{path.name} не читається в UTF-8") from None
    except (DraftRefusedError, SecurityRejectedError) as exc:
        raise ValueError(f"{path.name}: {exc}") from None
    if places := incomplete_places(draft):
        where = ", ".join(f"{p.code.value} (питання {p.question})" for p in places)
        raise ValueError(f"тест не закінчений: {where}")


def _key_at(raw: Any, location: tuple[int | str, ...]) -> str:
    """The ``key`` of the innermost part of the list an error points into."""
    label = "перелік"
    for part in location:
        try:
            raw = raw[part]
        except (KeyError, IndexError, TypeError):
            break
        if isinstance(raw, dict):
            label = str(raw.get("key", label))
    return label


def load_list(path: Path, wanted: str | None, *, check_files: bool) -> Course:
    """The list; every fault of it at once, each named with its key."""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ListError(f"{path}: не читається: {exc}") from exc
    context = {
        "keys": set[str](),
        "folder": path.parent,
        "language": "uk",
        "wanted": wanted if check_files else "",
        "check_files": False,
    }
    try:
        return Course.model_validate(raw, context=context)
    except ValidationError as exc:
        faults = []
        for error in exc.errors():
            where = error["loc"]
            field = f"{where[-1]}: " if where and isinstance(where[-1], str) else ""
            message = error["msg"].removeprefix("Value error, ")
            faults.append(f"«{_key_at(raw, where)}»: {field}{message}")
        raise ListError("у переліку є помилки:\n  " + "\n  ".join(faults)) from None


# ── Price ──────────────────────────────────────────────────────────


def _factors(material: Material) -> MaterialFactors:
    """What the server will price a file by (``cost_estimate.actions``)."""
    path = material.file
    assert path is not None
    ext = extension_of(path.name)
    if material.kind.source_type == "presentation":
        if ext == "pdf":
            with fitz.open(path) as pdf:
                slides = [page.get_text().strip() for page in pdf]
        else:
            slides = [
                "\n".join(s.text_frame.text for s in p.shapes if s.has_text_frame)
                for p in Presentation(str(path)).slides
            ]
        chars = len("\n\n".join(s for s in slides if s.strip()))
        return MaterialFactors(
            slides=len(slides),
            image_only_slides=sum(not s.strip() for s in slides),
            text_chars=chars,
            safety_chars=chars,
        )
    if ext == "docx":
        chars = len("\n\n".join(p.text for p in Document(str(path)).paragraphs))
    else:
        chars = len(path.read_text(encoding="utf-8"))
    return MaterialFactors(text_chars=chars, safety_chars=chars)


class Price(NamedTuple):
    units: int
    usd: Decimal
    video_sec: float = 0.0


async def price(material: Material) -> Price | str:
    """The price of processing a new material, or why it is not known."""
    if material.is_test:
        return Price(0, Decimal(0))
    if material.purpose == "task_data":
        return _DATA_REFUSED
    seconds = 0.0
    try:
        if material.url:
            seconds = await media.probe_intake_duration_sec(material.url)
            factors = MaterialFactors(duration_sec=seconds)
        else:
            factors = _factors(material)
    except Exception as exc:  # any reader may fail: the price is then unknown
        return f"не вдалося прочитати ({type(exc).__name__})"
    usd = processing_e_usd(kind=material.kind.source_type, factors=factors)
    return "оцінка не вийшла" if usd is None else Price(price_of(usd), usd, seconds)


# ── State and server ───────────────────────────────────────────────


class State(BaseModel):
    """``<list>.state.json``: what of the list is on the server, and as what."""

    course: str | None = None
    sections: dict[str, str] = {}
    materials: dict[str, dict[str, str]] = {}

    @classmethod
    def load(cls, path: Path) -> Self:
        if not path.exists():
            return cls()
        try:
            return cls.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ListError(f"{path}: стан не читається: {exc}") from exc

    def save(self, path: Path) -> None:
        temporary = path.with_name(f"{path.name}.tmp")
        temporary.write_text(self.model_dump_json(indent=2), encoding="utf-8")
        temporary.replace(path)


def _refusal(response: httpx.Response) -> tuple[str | None, str]:
    try:
        detail = response.json()["detail"]
    except (ValueError, KeyError, TypeError):
        sent = response.request.headers["x-api-key"]
        return None, response.text.replace(sent, "***")[:300]  # before the cut
    if isinstance(detail, dict):
        rest = {k: v for k, v in detail.items() if k != "code"}
        return detail.get("code"), str(detail.get("details") or rest or "")
    if isinstance(detail, list):
        faults = (f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in detail)
        return None, "; ".join(faults)
    return None, str(detail)


class Api:
    """The author's routes; waits out the refusals that are safe to repeat."""

    def __init__(self, http: httpx.AsyncClient, sleep: Sleep, say: Say) -> None:
        self.http, self.sleep, self.say = http, sleep, say

    async def call(self, method: str, path: str, **kwargs: Any) -> Any:
        busy = overloaded = limited = 0
        lost = "" if method == "GET" else "; невідомо, чи запит дійшов, не повторюю"
        while True:
            try:
                response = await self.http.request(method, path, **kwargs)
            except httpx.HTTPError as exc:
                error = type(exc).__name__
                raise StopError(f"зв'язок: {error} на {method} {path}{lost}") from exc
            if response.is_success:
                return response.json() if response.content else None
            status = response.status_code
            code, details = _refusal(response)
            try:
                wait = float(response.headers.get("retry-after", 5))
            except ValueError:
                wait = 5.0
            if status == 429 and limited < _RATE_RETRIES:
                limited, wait = limited + 1, min(_LONGEST_WAIT, wait)
                self.say(f"  сервер просить зачекати: чекаю {wait:.0f} с")
            elif code == "MATERIALS_BUSY" and busy < _BUSY_RETRIES:
                busy, wait = busy + 1, 2.0
            elif code == "MATERIALS_BUSY":
                raise StopError(
                    "матеріали розділу ще зберігаються після обробки: "
                    "запустіть ще раз, це безпечно"
                )
            elif code in _INTAKE_CODES and overloaded < _INTAKE_RETRIES:
                overloaded, wait = overloaded + 1, min(_LONGEST_WAIT, wait)
            else:
                if status >= 500 and code not in _INTAKE_CODES:
                    details += lost
                raise RefusedError(status, code, details)
            await self.sleep(wait)


# ── The commands ───────────────────────────────────────────────────


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _nodes(node: Node) -> Iterator[Node]:
    """The node and every node under it."""
    yield node
    for child in node["children"]:
        yield from _nodes(child)


def _source(material: Material) -> dict[str, str]:
    """What the state remembers of a material's content."""
    if material.file:
        return {"sha256": _sha(material.file)}
    return {"url": material.url or ""}


class Work:
    def __init__(
        self,
        args: argparse.Namespace,
        course: Course,
        api: Api,
        say: Say,
    ) -> None:
        self.args, self.course, self.api, self.say = args, course, api, say
        self.state_path = args.manifest.with_name(f"{args.manifest.stem}.state.json")
        self.state = State.load(self.state_path)
        self.execute: bool = getattr(args, "execute", False)
        self.again: set[str] = set(getattr(args, "again", []))
        self.adopt: dict[str, str] = dict(getattr(args, "adopt", []))
        self.server_has_purpose: bool | None = None
        self.parents = {
            inner.key: top.key for top in course.sections for inner in top.sections
        }

    def _save(self) -> None:
        if self.execute:
            self.state.save(self.state_path)

    # ── Finding what is there ──

    async def course_id(self) -> str | None:
        """The course to work on; ``None`` — a dry run would create it."""
        asked, known = self.args.course, self.state.course
        if asked and known and asked != known:
            raise StopError(f"у стані записано інший курс: {known}")
        if asked or known:
            self.state.course = asked or known
            return self.state.course
        if not getattr(self.args, "create_course", False):
            raise ListError(
                "курс невідомий: дайте --course ID (upload: чи --create-course)"
            )
        roots: list[Node] = []
        while True:
            params = {"limit": 100, "offset": len(roots)}
            page = await self.api.call("GET", "/nodes", params=params)
            roots += page["items"]
            if not page["items"] or len(roots) >= page["total"]:
                break
        title = self.course.title
        if same := [r["id"] for r in roots if r["title"].strip() == title]:
            raise StopError(
                f"курс «{title}» уже є на сервері, а стан його не знає; якщо це "
                f"він, запустіть із --course {same[0]}"
            )
        self.say(f"+ курс «{title}»")
        if not self.execute:
            return None
        body = {"title": title, "default_language": self.course.language}
        if self.course.description:
            body["description"] = self.course.description
        self.state.course = (await self.api.call("POST", "/nodes", json=body))["id"]
        self._save()
        return self.state.course

    async def tree(self, course_id: str) -> Node:
        """The course with every section and material under it."""
        found: Node = await self.api.call("GET", f"/nodes/{course_id}/detail")
        return found

    def find_section(
        self, children: dict[str, Node], nodes: dict[str, Node], section: Section
    ) -> Node | None:
        """The section among its parent's ``children``, or ``None``.

        Stops rather than make a second one. ``nodes`` is the whole course: a
        section renamed in the list may also have changed its level there.
        """
        key, sections = section.key, self.state.sections
        listed = {s.key for s in self.course.every_section()}
        taken = {v for k, v in sections.items() if k != key and k in listed}
        if adopted := self.adopt.get(key):
            if adopted not in children or adopted in taken:
                raise StopError(f"--adopt {key}: такого вільного розділу немає")
            for old in [k for k, v in sections.items() if v == adopted]:
                del sections[old]
            sections[key] = adopted
        if known := self.state.sections.get(key):
            if known not in children:
                raise StopError(
                    f"розділу «{key}» зі стану в курсі немає (видалений чи "
                    "перенесений); щоб створити знову, приберіть його зі стану"
                )
            return children[known]
        for old, ident in sections.items():
            if old not in listed and ident in nodes:
                title = nodes[ident]["title"]
                renamed = f"--adopt {key}={ident}"
                if ident in children:
                    hint = f"якщо ключ перейменовано: {renamed}"
                else:
                    hint = (
                        "він лежить в іншому місці курсу: якщо це той самий розділ, "
                        f"перенесіть його в панелі й запустіть із {renamed}"
                    )
                raise StopError(
                    f"розділ «{title}» є на сервері під ключем «{old}», якого в "
                    f"переліку вже немає; {hint}; якщо розділ прибрано з переліку "
                    f"навмисно, вилучіть ключ «{old}» зі стану"
                )
        for child in children.values():
            if child["title"].strip() == section.title and child["id"] not in taken:
                raise StopError(
                    f"розділ «{section.title}» уже є, а стан його не знає; якщо це "
                    f"він: --adopt {key}={child['id']}"
                )
        return None

    def bind_adopted(self, section: Section, documents: list[Node]) -> None:
        """Apply ``--adopt``, then stop at any material the state does not know."""
        present = {d["id"] for d in documents}
        entries = self.state.materials
        listed = {m.key for s in self.course.every_section() for m in s.materials}
        for material in section.materials:
            if doc_id := self.adopt.get(material.key):
                holders = {
                    entries[k]["id"]: k for k in listed - {material.key} & set(entries)
                }
                if holder := holders.get(doc_id):
                    raise StopError(
                        f"--adopt {material.key}: цей матеріал записано під ключем "
                        f"«{holder}», який є в переліку"
                    )
                if doc_id not in present:
                    raise StopError(
                        f"--adopt {material.key}: такого матеріалу в розділі немає"
                    )
                for old in [k for k, e in entries.items() if e["id"] == doc_id]:
                    del entries[old]
                entries[material.key] = {"id": doc_id, **_source(material)}
        # With something left to upload, a material under a key that the list no
        # longer has may be that very one, renamed: it counts as unknown.
        missing = any(
            m.key not in entries and (m.file or m.url) for m in section.materials
        )
        known = {e["id"] for k, e in entries.items() if k in listed or not missing}
        if unknown := [d for d in documents if d["id"] not in known]:
            lines = [
                f"  «{d['title'] or d['filename'] or d['source_url']}»: "
                f"--adopt КЛЮЧ={d['id']}"
                for d in unknown
            ]
            raise StopError(
                "у розділі є матеріали, яких стан не знає (обірваний запуск, "
                "перейменований ключ або додані в панелі); прив'яжіть їх чи "
                "приберіть у панелі; нічого не змінено:\n" + "\n".join(lines)
            )

    def to_create(
        self, section: Section, documents: list[Node], nodes: list[Node]
    ) -> list[Material]:
        """The materials to upload; the other differences are only named."""
        present = {d["id"] for d in documents}
        held = {
            d["id"]: node["title"] for node in nodes for d in node["authored_documents"]
        }
        new: list[Material] = []
        for material in section.materials:
            key, entry = material.key, self.state.materials.get(material.key)
            ready = bool(material.file or material.url)
            if entry and entry["id"] not in present and entry["id"] in held:
                where = held[entry["id"]]
                self.say(f"! {key}: лежить у розділі «{where}», не завантажую")
            elif entry is None or (entry["id"] not in present and key in self.again):
                if ready:
                    new.append(material)
                else:
                    self.say(f"  {key}: ролик ще не готовий, пропущено")
            elif entry["id"] not in present:
                self.say(
                    f"! {key}: у розділі на сервері немає; завантажити знову: "
                    f"--again {key}"
                )
            elif _source(material).items() - entry.items():
                self.say(
                    f"! {key}: файл чи адреса змінилися після завантаження; "
                    "матеріал не замінюю (заміна означає втрату здач)"
                )
        return new

    # ── upload ──

    async def upload(self, section: Section) -> None:
        keys = {section.key} | {m.key for m in section.materials}
        if stray := (self.again | set(self.adopt)) - keys:
            raise ListError(f"--adopt/--again: не з цього розділу: {sorted(stray)}")
        outer = self.parents.get(section.key)
        absent = f"розділу «{outer}» на сервері немає: спершу --section {outer}"
        if outer and outer not in self.state.sections:  # before any write
            raise StopError(absent)
        course_id = await self.course_id()
        root = await self.tree(course_id) if course_id else None
        nodes = {n["id"]: n for n in _nodes(root)} if root else {}
        children = {c["id"]: c for c in root["children"]} if root else {}
        parent_id = course_id
        if outer:
            parent_id = self.state.sections[outer]
            if parent_id not in children:
                raise StopError(absent)
            children = {c["id"]: c for c in children[parent_id]["children"]}
        node = self.find_section(children, nodes, section)
        documents = node["authored_documents"] if node else []
        self.bind_adopted(section, documents)
        self._save()
        text = self.course.description
        if redescribed := bool(root and text and root["description"] != text):
            self.say("~ опис курсу")
        self.say(f"Розділ {section.key} «{section.title}»")
        new = self.to_create(section, documents, list(nodes.values()))
        changed: dict[str, str] = {}
        if node is not None and node["title"] != section.title:
            changed["title"] = section.title
            self.say(f"~ назва розділу: «{section.title}»")
        text = section.description
        if node is not None and text and node["description"] != text:
            changed["description"] = text
            self.say("~ опис розділу")
        if self.execute:
            assert course_id is not None and parent_id is not None
            if redescribed:
                body = {"description": self.course.description}
                await self.api.call("PATCH", f"/nodes/{course_id}", json=body)
            node_id = node["id"] if node else await self.new_section(parent_id, section)
            if changed:
                await self.api.call("PATCH", f"/nodes/{node_id}", json=changed)
            for material in new:
                await self.create(node_id, material)
            made = {n["id"]: n for n in _nodes(await self.tree(course_id))}
            documents = made[node_id]["authored_documents"]
        else:
            if node is None:
                self.say("+ розділ")
            await self.show_prices(new, course_id)
            documents = documents + [{"id": m.key, "title": m.title} for m in new]
        await self.converge(section, documents, new)

    async def new_section(self, parent_id: str, section: Section) -> str:
        path, body = f"/nodes/{parent_id}/children", {"title": section.title}
        if section.description:
            body["description"] = section.description
        node_id: str = (await self.api.call("POST", path, json=body))["id"]
        self.state.sections[section.key] = node_id
        self._save()
        self.say("+ розділ створено")
        return node_id

    async def create(self, node_id: str, material: Material) -> None:
        kind, files = material.kind, None
        data = {"source_type": kind.source_type}
        if kind.task_type:
            data["task_type"] = kind.task_type
        if kind.role:
            data["material_role"] = kind.role
        if path := material.file:
            content = path.read_bytes()
            mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            files = {"file": (path.name, content, mime)}
            source = {"sha256": hashlib.sha256(content).hexdigest()}
        else:
            data["source_url"] = material.url or ""
            source = {"url": data["source_url"]}
        try:
            url = f"/nodes/{node_id}/documents"
            made = await self.api.call("POST", url, data=data, files=files)
        except RefusedError as exc:
            data_unknown = exc.status == 422 and "source_type" in exc.details
            if material.purpose == "task_data" and data_unknown:
                self.say(f"! {material.key}: {_DATA_REFUSED}")
                return
            raise StopError(f"«{material.key}»: {exc}") from exc
        self.state.materials[material.key] = {"id": made["id"], **source}
        self._save()
        self.say(f"+ {material.key} завантажено")

    async def converge(
        self, section: Section, documents: list[Node], new: list[Material]
    ) -> None:
        """Names, purposes, project bases and order, as the list has them."""
        by_id = {d["id"]: d for d in documents}
        present: list[tuple[Material, str]] = []
        for material in section.materials:
            entry = self.state.materials.get(material.key)
            if entry and entry["id"] in by_id:
                present.append((material, entry["id"]))
                await self.rename(material, by_id[entry["id"]], material in new)
                await self.attach_base(material, entry)
            elif not self.execute and material in new:
                present.append((material, material.key))
        if self.server_has_purpose is False:
            self.say("! призначень сервер ще не знає")
        current = [d["id"] for d in documents]
        for place, (material, doc_id) in enumerate(present):
            if current[place] == doc_id:
                continue
            self.say(f"~ переставити {material.key} на місце {place}")
            if self.execute:
                url, body = f"/documents/{doc_id}/reorder", {"order": place}
                await self.api.call("POST", url, json=body)
            current.remove(doc_id)
            current.insert(place, doc_id)

    async def rename(self, material: Material, document: Node, fresh: bool) -> None:
        if not material.title:
            return
        body: dict[str, str] = {}
        if document["title"] != material.title:
            body["title"] = material.title
        if material.kind.has_purpose:
            unseen = "purpose" not in document
            if not fresh and unseen and self.server_has_purpose is not False:
                document = await self.api.call("GET", f"/documents/{document['id']}")
                self.server_has_purpose = "purpose" in document
            current = document.get("purpose", material.purpose)
            if fresh or current != material.purpose:
                # With the title: a server without ``purpose`` needs a known field.
                body |= {"title": material.title, "purpose": material.purpose}
        if not body:
            return
        if not fresh:
            self.say(f"~ {material.key}: назву чи призначення виправити")
        if not self.execute:
            return
        saved = await self.api.call("PATCH", f"/documents/{document['id']}", json=body)
        if "purpose" in body:
            self.server_has_purpose = saved.get("purpose") == body["purpose"]

    async def base_of(self, document_id: str) -> Node | None:
        """The project base of a material, or ``None`` when it has none."""
        try:
            found: Node = await self.api.call("GET", f"/documents/{document_id}/base")
        except RefusedError as exc:
            if exc.status != 404:
                raise
            return None
        return found

    async def attach_base(self, material: Material, entry: dict[str, str]) -> None:
        if material.base is None:
            return
        digest = _sha(material.base)
        if "base_sha256" in entry:
            if entry["base_sha256"] != digest:
                self.say(f"! {material.key}: архів base змінився, не замінюю")
            return
        if await self.base_of(entry["id"]) is None:
            self.say(f"+ {material.key}: база проєкту")
            if not self.execute:
                return
            files = {"file": (material.base.name, material.base.read_bytes())}
            url = f"/documents/{entry['id']}/base"
            await self.api.call("POST", url, files=files)
        entry["base_sha256"] = digest
        self._save()

    async def show_prices(self, new: list[Material], course_id: str | None) -> None:
        units, usd, seconds, unpriced = 0, Decimal(0), 0.0, 0
        for material in new:
            found = await price(material)
            head = f"+ {material.key} ({material.purpose}) «{material.title or '—'}»"
            if isinstance(found, str):
                unpriced += 1
                self.say(f"{head}: ціна невідома: {found}")
                continue
            units, usd = units + found.units, usd + found.usd
            seconds += found.video_sec
            note = " (публікація тесту окремо)" if material.is_test else ""
            cost = f"орієнтовна собівартість ${found.usd:.3f}"
            self.say(f"{head}: {found.units} юнітів, {cost}{note}")
        self.say(
            f"Разом нових: {len(new)}; {units} юнітів, "
            f"орієнтовна собівартість ${usd:.2f}; "
            f"не ввійшло в суму матеріалів: {unpriced}"
        )
        if seconds:
            minutes = seconds / 60
            processing = minutes * PROCESSING_PER_VIDEO_MINUTE
            self.say(f"Відео: {minutes:.1f} хв; обробка ≈ {processing:.0f} хв")
        if course_id:
            url = f"/nodes/{course_id}/documents/estimate"
            body = {"kind": "text", "text_chars": 0}
            left = (await self.api.call("POST", url, json=body))["available_units"]
            self.say(f"Залишок: {'невідомий' if left is None else f'{left} юнітів'}")

    # ── publish and status ──

    async def uploaded(self, section: Section) -> dict[str, Node] | None:
        """The server's materials of a section, by id; ``None`` — no section."""
        course_id = await self.course_id()
        assert course_id is not None
        nodes = {n["id"]: n for n in _nodes(await self.tree(course_id))}
        node = nodes.get(self.state.sections.get(section.key, ""))
        return {d["id"]: d for d in node["authored_documents"]} if node else None

    def document_of(
        self, material: Material, documents: dict[str, Node]
    ) -> Node | None:
        entry = self.state.materials.get(material.key)
        return documents.get(entry["id"]) if entry else None

    async def publish(self, section: Section) -> None:
        documents = await self.uploaded(section) or {}
        for material in section.materials:
            if not material.is_test:
                continue
            key, document = material.key, self.document_of(material, documents)
            if document is None:
                self.say(f"! {key}: ще не завантажено")
            elif document["test_state"] == "published":
                self.say(f"  {key}: опубліковано")
            elif document["test_state"] == "changed":
                self.say(f"! {key}: є неопубліковані зміни з панелі, не чіпаю")
            elif self.execute:
                await self.api.call("POST", f"/tests/{document['id']}/publish")
                self.say(f"+ {key}: опубліковано")
            else:
                url = f"/documents/{document['id']}/reference/estimate"
                quote = await self.api.call("POST", url)
                units = quote["price_units"]
                unknown = f"ціна невідома ({quote['unpriced_reason']})"
                cost = unknown if units is None else f"{units} юнітів"
                self.say(f"+ {key}: буде опубліковано, {cost}")

    async def without_criteria(self, section: Section) -> dict[str, Node]:
        """The section's own tasks that take no works yet, by document id."""
        node_id = self.state.sections[section.key]
        found = await self.api.call("GET", f"/nodes/{node_id}/criteria")
        return {
            task["document_id"]: task
            for task in found["tasks"]
            if task["submissions_closed"] and task["node_id"] == node_id
        }

    async def criteria(self, section: Section) -> None:
        """What the tasks are checked by; with ``--execute`` compose ``--scope``."""
        await self.course_id()
        if (node_id := self.state.sections.get(section.key)) is None:
            raise StopError(f"розділ «{section.key}» ще не завантажено")
        url = f"/nodes/{node_id}/criteria"
        found = await self.api.call("GET", url)
        self.say(
            f"Розділ {section.key} «{section.title}»: завдань {len(found['tasks'])}"
        )
        for task in found["tasks"]:
            self.say(f"  «{task['title']}»: {_criteria_state(task)}")
        for scope, words in _SCOPES.items():
            there = found[scope]
            self.say(f"{words}: {there['count']}, {_units(there['price_units'])}")
        self.say(f"Складається зараз: {found['composing']}")
        if found["charging_enabled"]:
            self.say(f"Залишок: {_units(found['available_units'])}")
        else:
            self.say("З рахунка не списується")
        if not self.execute:
            return
        params = {"scope": self.args.scope}
        # What was printed above is what the author agrees to pay at most.
        if (units := found[self.args.scope]["price_units"]) is not None:
            params["shown_price_units"] = units
        try:
            done = await self.api.call("POST", f"{url}/compose", params=params)
        except RefusedError as exc:
            if why := _COMPOSE_REFUSED.get(exc.code or ""):
                raise StopError(why) from exc
            raise
        self.say(f"+ у черзі: {len(done['queued'])}, {_units(done['price_units'])}")
        titles = {task["document_id"]: task["title"] for task in found["tasks"]}
        for skipped in done["skipped"]:
            name = titles.get(skipped["document_id"], skipped["document_id"])
            self.say(f"! «{name}» пропущено: {_SKIPPED[skipped['reason']]}")

    async def status(self, section: Section) -> None:
        found = await self.uploaded(section)
        documents = found or {}
        self.say(f"Розділ {section.key} «{section.title}»")
        # With materials, each missing one says so itself.
        absent = found is None and not section.materials
        waiting = ["розділ не створено"] if absent else []
        guide_ready = False
        listed: set[str] = set()
        closed = await self.without_criteria(section) if documents else {}
        for material in section.materials:
            key = material.key
            document = self.document_of(material, documents)
            if document is None:
                if not (material.file or material.url):
                    self.say(f"  {key}: ролик ще не готовий")
                elif material.purpose == "task_data":
                    self.say(f"  {key}: не завантажено ({_DATA_REFUSED}?)")
                else:
                    self.say(f"! {key}: немає на сервері")
                    waiting.append(key)
                continue
            listed.add(document["id"])
            done, words = _progress(document)
            if done and material.base:
                base = await self.base_of(document["id"])
                state = base["state"] if base else "немає"
                reason = (base["failure_reason"] if base else None) or ""
                done, words = state == "ready", f"{words}; база: {state} {reason}"
            if done and (task := closed.get(document["id"])):
                done, words = False, f"{words}; {_closed(task)}"
            self.say(f"  {key}: {words}")
            if not done:
                waiting.append(key)
            guide_ready |= done and material.purpose == "guide"
        for doc_id, document in documents.items():
            if doc_id not in listed:
                done, words = _progress(document)
                name = document["title"] or document["filename"]
                if done and (task := closed.get(doc_id)):
                    done, words = False, f"{words}; {_closed(task)}"
                self.say(f"! зайвий матеріал {doc_id} «{name}»: {words}")
                if not done:
                    waiting.append(doc_id)
        if not any(m.purpose == "guide" for m in section.materials):
            self.say("  методички в переліку немає")
        elif not guide_ready:
            waiting.append("методичку не оброблено")
        if waiting:
            verdict = f"не готовий: {', '.join(waiting)}"
        elif section.materials:
            verdict = "готовий до здач"
        else:
            inner = ", ".join(s.key for s in section.sections)
            verdict = f"без власних матеріалів; вкладені: {inner}"
        self.say(f"Розділ {section.key} {verdict}")


def _progress(document: Node) -> tuple[bool, str]:
    """Is a material done, and how to say where it stands."""
    if test := document["test_state"]:
        words = {"draft": "чернетка тесту", "published": "тест опубліковано"}
        return test != "draft", words.get(test, "тест опубліковано, є зміни")
    if document["state"] == "ready":
        return True, "оброблено"
    if document["state"] == "error":
        return False, f"помилка обробки: {document['error_message']}"
    return False, f"обробляється ({document['processing_phase']})"


_SCOPES: Final = {"missing": "Без критеріїв", "changed": "Застаріли"}
_SKIPPED: Final = {
    "composing": "уже складається",
    "task_busy": "із завданням іде інша робота",
    "task_not_ready": "завдання ще не оброблено",
    "author_edit": "діє правка автора, новий перелік — кнопкою завдання в панелі",
}
_COMPOSE_REFUSED: Final = {
    "price_changed": (
        "ціна змінилася, тож нічого не запущено: запустіть команду ще раз — "
        "спершу без --execute, щоб побачити нову ціну"
    ),
    "insufficient_units": "бракує юнітів, нічого не запущено: ціна й залишок вище",
}


def _units(units: int | None) -> str:
    return "ціна невідома" if units is None else f"{units} юнітів"


def _closed(task: Node) -> str:
    """Why a task takes no works yet; the command that composes is ``criteria``."""
    return f"ще не приймає робіт: критерії — {_criteria_state(task)}"


def _criteria_state(task: Node) -> str:
    """Where the criteria of one task stand, and what composing them costs."""
    if task["status"] == "composing" or task["composing_again"]:
        return "складаються"
    if task["status"] != "ready":
        reason = f" ({task['reason_code']})" if task["reason_code"] else ""
        return f"немає{reason}, {_units(task['compose_price_units'])}"
    if task["author_edit"]:
        state = "діє правка автора"
    elif task["input_changed"]:
        state = f"застаріли, {_units(task['compose_price_units'])}"
    else:
        state = "є"
    failed = task["again_reason_code"]
    return f"{state}; скласти заново не вдалося ({failed})" if failed else state


# ── Running ────────────────────────────────────────────────────────


def api_base(url: str) -> str:
    """The API's address, if the key may be sent to it."""
    parts = urlsplit(url)
    local = parts.hostname in ("localhost", "127.0.0.1", "::1")
    safe = parts.scheme == "https" or (parts.scheme == "http" and local)
    if not safe or not parts.hostname or parts.username or parts.password:
        raise ListError(
            "--api (чи COURSE_SUPPORTER_API): потрібна адреса https://… без логіна; "
            "http лише для localhost"
        )
    return url.rstrip("/")


def _uuid(value: str) -> str:
    return str(uuid.UUID(value))


def _binding(value: str) -> tuple[str, str]:
    key, _, ident = value.partition("=")
    return key, _uuid(ident)


def build_parser() -> argparse.ArgumentParser:
    """The command line (module docstring)."""
    parser = argparse.ArgumentParser(description="Upload a course from a list")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("check", "upload", "publish", "status", "criteria"):
        # No abbreviations: ``--e`` must not be read as ``--execute``.
        p = sub.add_parser(name, allow_abbrev=False)
        p.add_argument("manifest", type=Path)
        if name == "check":
            continue
        p.add_argument("--section", required=name != "status")
        p.add_argument("--api")
        course = p.add_mutually_exclusive_group()
        course.add_argument("--course", type=_uuid)
        if name == "status":
            continue
        p.add_argument("--execute", action="store_true")
        if name == "criteria":
            p.add_argument("--scope", choices=_SCOPES, default="missing")
        if name == "upload":
            course.add_argument("--create-course", action="store_true")
            p.add_argument("--adopt", action="append", default=[], type=_binding)
            p.add_argument("--again", action="append", default=[])
    return parser


async def run(
    argv: list[str],
    *,
    say: Say,
    transport: httpx.AsyncBaseTransport | None = None,
    sleep: Sleep = asyncio.sleep,
) -> int:
    """Run one command, report through ``say``; the exit status."""
    args = build_parser().parse_args(argv)
    key = ""

    def report(line: str) -> None:
        say(line.replace(key, "***") if key else line)

    try:
        wanted = getattr(args, "section", None)
        reads_files = args.command not in ("status", "criteria")
        course = load_list(args.manifest, wanted, check_files=reads_files)
        sections = [s for s in course.every_section() if wanted in (None, s.key)]
        if not sections:
            raise ListError(f"у переліку немає розділу «{wanted}»")
        if args.command == "check":
            report("перелік і файли гаразд")
            return 0
        base = api_base(args.api or os.environ.get("COURSE_SUPPORTER_API", ""))
        key = os.environ.get("COURSE_SUPPORTER_API_KEY", "").strip()
        key = key or getpass.getpass("Ключ автора: ").strip()
        if not key:
            raise ListError("порожній ключ автора")
        async with httpx.AsyncClient(
            base_url=f"{base}/api/v1",
            headers={"X-API-Key": key},
            timeout=httpx.Timeout(600, connect=15),
            transport=transport,
        ) as http:
            work = Work(args, course, Api(http, sleep, report), report)
            command = getattr(work, args.command)
            for section in sections:
                await command(section)
    except ListError as exc:
        report(f"помилка: {exc}")
        return EXIT_USAGE
    except StopError as exc:
        report(f"зупинка: {exc}")
        return EXIT_STOPPED
    except Exception as exc:
        report(f"зупинка: неочікувана помилка {type(exc).__name__}: {exc}")
        return EXIT_STOPPED
    return 0


def main(argv: list[str] | None = None) -> int:
    """Entry point: the command's report goes to the terminal."""
    # The libraries' own warnings would mix into the report.
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(40))
    try:
        return asyncio.run(run(sys.argv[1:] if argv is None else argv, say=print))
    except KeyboardInterrupt:
        print("зупинено; зроблене записано в стані, запускати ще раз безпечно")
        return EXIT_STOPPED


if __name__ == "__main__":
    sys.exit(main())
