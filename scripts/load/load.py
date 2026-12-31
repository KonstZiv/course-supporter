"""The crowd: people who sign up, sign in, study, answer and send homework.

    python /load/load.py signup  --run s10m --count 200 --over 600
    python /load/load.py login   --run l1m  --group qa  --over 60
    python /load/load.py lesson  --run p15  --group qb  --over 900
    python /load/load.py reviews --run q8   --group qc  --over 1800 --visitors 1

Each person asks for what the portal's pages ask for, in the portal's order and
with a person's pauses; the waiting screen of a review does not refresh itself,
so a person presses "refresh". Every request goes to ``/results/<run>.jsonl``:
its step, its status and how long it took. A step named ``page:…`` is a whole
page — its requests go in parallel, and the page is as slow as the slowest.

``--one-address`` puts everybody behind one client address; otherwise each
person has their own (the API trusts the stand's X-Forwarded-For).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import aiohttp
from redis.asyncio import Redis
from works import work_of

from course_supporter.config import get_settings

RESULTS = Path("/results")
API = "http://app:8000/api/v1"
MAIL = "http://stub-mail:8081/letters"
ORIGIN = "http://portal.stand"
REVIEW_REFRESH_S = 30.0
TEST_REFRESH_S = (3, 5, 10, 15, 20, 30)
TIMEOUT = aiohttp.ClientTimeout(total=300)


class Journal:
    """Every request of a run, one JSON line each."""

    def __init__(self, run: str) -> None:
        self._file = (RESULTS / f"{run}.jsonl").open("w")
        self._started = time.time()

    def write(
        self, person: int, step: str, status: int, spent: float, **more: Any
    ) -> None:
        line = {
            "at": round(time.time() - self._started, 3),
            "person": person,
            "step": step,
            "status": status,
            "s": round(spent, 4),
            **more,
        }
        self._file.write(json.dumps(line, ensure_ascii=False) + "\n")
        self._file.flush()


class Answer:
    """A response read whole."""

    def __init__(self, status: int, body: Any) -> None:
        self.status = status
        self.body = body

    @property
    def ok(self) -> bool:
        return self.status < 400


class Person:
    """One visitor of the portal: a browser, an address, and maybe a session."""

    def __init__(
        self,
        number: int,
        http: aiohttp.ClientSession,
        journal: Journal,
        stand: dict[str, Any],
        one_address: bool,
    ) -> None:
        self.number = number
        self.stand = stand
        self._http = http
        self._journal = journal
        address = (
            "203.0.113.7"
            if one_address
            else f"198.51.{number // 250}.{number % 250 + 1}"
        )
        self._headers = {"X-Forwarded-For": address, "Origin": ORIGIN}
        self._preflighted: set[str] = set()

    async def ask(self, step: str, method: str, path: str, **kwargs: Any) -> Answer:
        """One request, with the browser's preflight the first time for its URL."""
        signed_in = "Authorization" in self._headers
        if (signed_in or "json" in kwargs) and path not in self._preflighted:
            self._preflighted.add(path)
            await self._send("preflight", "OPTIONS", path, preflight=method)
        return await self._send(step, method, path, **kwargs)

    async def _send(
        self, step: str, method: str, path: str, preflight: str = "", **kwargs: Any
    ) -> Answer:
        headers = dict(self._headers)
        if preflight:
            headers.pop("Authorization", None)
            headers["Access-Control-Request-Method"] = preflight
            headers["Access-Control-Request-Headers"] = "authorization,content-type"
        started = time.perf_counter()
        more: dict[str, Any] = {}
        try:
            async with self._http.request(
                method, f"{API}{path}", headers=headers, **kwargs
            ) as response:
                raw = await response.read()
                status = response.status
                if status >= 400:
                    more["body"] = raw.decode(errors="replace")[:300]
                    more["retry_after"] = response.headers.get("Retry-After")
        except (aiohttp.ClientError, TimeoutError) as error:
            raw, status = b"", 0
            more["body"] = type(error).__name__
        self._journal.write(
            self.number, step, status, time.perf_counter() - started, **more
        )
        try:
            return Answer(status or 599, json.loads(raw) if raw else None)
        except ValueError:
            return Answer(status, raw)

    async def page(self, name: str, *requests: Awaitable[Answer]) -> list[Answer]:
        """The parallel requests of one page; the page is as slow as the slowest."""
        started = time.perf_counter()
        answers = await asyncio.gather(*requests)
        worst = max(answer.status for answer in answers)
        self._journal.write(
            self.number, f"page:{name}", worst, time.perf_counter() - started
        )
        return answers

    def note(self, step: str, spent: float, **more: Any) -> None:
        self._journal.write(self.number, step, 0, spent, **more)

    # ── the door ──

    async def sign_up(self, run: str) -> bool:
        """The course link → the form → the letter → the confirmed session."""
        tenant, key = self.stand["tenant_id"], self.stand["enroll_key"]
        await self.ask("join card", "GET", f"/portal/join/{tenant}/{key}")
        await pause(5, 20)
        login = f"{run}-{self.number:03d}"
        mailbox = f"{login}@mail.stand"
        form = {
            "login": login,
            "password": self.stand["password"],
            "email": mailbox,
            "display_name": f"Student {login}",
            "interface_language": "uk",
            "adult": True,
            "terms_version": self.stand["terms_version"],
            "text_sha256": self.stand["terms_sha"],
        }
        answer = await self.ask(
            "signup", "POST", f"/portal/join/{tenant}/{key}/signup", json=form
        )
        if not answer.ok:
            return False
        sent = time.time()
        letter = await self._letter(mailbox)
        self.note("letter arrived", letter["at"] - sent)
        await pause(5, 20)
        token = letter["links"][0].partition("token=")[2]
        answer = await self.ask(
            "confirm", "POST", "/portal/join/confirm", json={"token": token}
        )
        self._session_of(answer)
        return answer.ok

    async def _letter(self, mailbox: str) -> dict[str, Any]:
        while True:
            async with self._http.get(MAIL, params={"to": mailbox}) as response:
                letters: list[dict[str, Any]] = await response.json()
            if letters:
                return letters[-1]
            await asyncio.sleep(0.5)

    async def sign_in(self, group: str, by_email: bool = False) -> bool:
        login = f"{group}-{self.number:03d}"
        if by_email:
            path = "/portal/login-by-email"
            form = {"email": f"{login}@mail.stand"}
        else:
            path = "/portal/login"
            form = {"tenant_id": self.stand["tenant_id"], "login": login}
        form["password"] = self.stand["password"]
        answer = await self.ask("login", "POST", path, json=form)
        self._session_of(answer)
        return answer.ok

    def _session_of(self, answer: Answer) -> None:
        if answer.ok:
            token = answer.body["access_token"]
            self._headers["Authorization"] = f"Bearer {token}"

    # ── the pages ──

    async def home(self) -> None:
        await self.page(
            "home",
            self.ask("outlook", "GET", "/portal/billing/outlook"),
            self.ask("balance", "GET", "/portal/billing/balance"),
            self.ask("courses", "GET", "/portal/courses"),
            self.ask("me", "GET", "/portal/me"),
        )

    async def course(self) -> None:
        await self.page("course", self._tree(), self._outlook())

    async def material(self, material_id: str) -> None:
        await self.page(
            "material", self.ask("material", "GET", f"/portal/materials/{material_id}")
        )
        await self._tree()

    def _tree(self) -> Awaitable[Answer]:
        course = self.stand["course_id"]
        return self.ask("course tree", "GET", f"/portal/courses/{course}/materials")

    def _outlook(self) -> Awaitable[Answer]:
        return self.ask("outlook", "GET", "/portal/billing/outlook")

    def _attempts(self, task_id: str) -> Awaitable[Answer]:
        return self.ask("attempts", "GET", f"/portal/tasks/{task_id}/submissions")

    def _price(
        self, task_id: str, form: aiohttp.FormData | None = None
    ) -> Awaitable[Answer]:
        step = "price with file" if form else "price"
        return self.ask(step, "POST", f"/portal/tasks/{task_id}/estimate", data=form)

    async def test(self, deadline: float) -> None:
        """Open the test, answer it, and refresh until the result is there."""
        test_id = self.stand["test_id"]
        structure, *_ = await self.page(
            "test",
            self.ask("test", "GET", f"/portal/tasks/{test_id}/test"),
            self.ask("languages", "GET", "/portal/languages"),
            self._price(test_id),
            self._attempts(test_id),
        )
        if not structure.ok:
            return
        await pause(60, 150)
        answers = {
            question["number"]: [random.choice(question["options"])["label"]]  # noqa: S311
            for question in structure.body["questions"]
        }
        sent = await self.ask(
            "send test",
            "POST",
            f"/portal/tasks/{test_id}/test-submissions",
            json={"answers": answers, "test_version": structure.body["version"]},
        )
        if not sent.ok:
            return
        sent_at = time.perf_counter()
        await self.page("test sent", self._attempts(test_id), self._tree())
        for wait in (*TEST_REFRESH_S, *[TEST_REFRESH_S[-1]] * 10_000):
            await asyncio.sleep(wait)
            if await self._reviewed(test_id, sent.body["submission_id"]):
                self.note("test result seen", time.perf_counter() - sent_at)
                return
            if time.time() > deadline:
                self.note("test result not seen", time.perf_counter() - sent_at)
                return
            if time.perf_counter() - sent_at > 90:
                # a person goes on to the homework without the result
                self.note("test result given up", time.perf_counter() - sent_at)
                return

    async def _reviewed(self, task_id: str, submission_id: str) -> bool:
        """Press "refresh"; when the review is there, open it."""
        attempts = await self._attempts(task_id)
        if not attempts.ok:
            return False
        mine = next(a for a in attempts.body if a["id"] == submission_id)
        state = mine["presentation"]["state"]
        if state == "in_progress":
            return False
        await self.page(
            "review",
            self.ask("review", "GET", f"/portal/submissions/{submission_id}"),
            self._tree(),
        )
        return bool(state == "reviewed")

    async def open_homework(self) -> None:
        task_id = self.stand["task_id"]
        await self.page(
            "homework",
            self.ask("material", "GET", f"/portal/materials/{task_id}"),
            self.ask("languages", "GET", "/portal/languages"),
            self.ask("policy", "GET", "/portal/submission-policy"),
            self._price(task_id),
            self._attempts(task_id),
        )

    async def send_homework(self, author: str) -> str | None:
        """The price with the file, then the work itself; the attempt's id."""
        task_id = self.stand["task_id"]
        work = await asyncio.to_thread(work_of, author, self.number)

        def form() -> aiohttp.FormData:
            data = aiohttp.FormData({"response_language": "ukr"})
            data.add_field(
                "file", work.content, filename=work.filename, content_type=work.mime
            )
            return data

        price = await self._price(task_id, form())
        await pause(3, 10)
        sent = await self.ask(
            "send homework",
            "POST",
            f"/portal/tasks/{task_id}/submissions",
            data=form(),
        )
        if not sent.ok:
            return None
        self.note("price shown", 0, price=price.body)
        await self.page(
            "homework sent", self._attempts(task_id), self._tree(), self._price(task_id)
        )
        return str(sent.body["submission_id"])

    async def wait_for_review(self, submission_id: str, deadline: float) -> None:
        """A person looks again about twice a minute, sometimes by reloading."""
        sent_at = time.perf_counter()
        while time.time() < deadline:
            await pause(REVIEW_REFRESH_S * 0.5, REVIEW_REFRESH_S * 1.5)
            if await self._reviewed(self.stand["task_id"], submission_id):
                self.note("review seen", time.perf_counter() - sent_at)
                return
            if random.random() < 0.2:  # noqa: S311
                await self.page("reload", self._tree(), self._outlook())
                await self.open_homework()
        self.note("review not seen", time.perf_counter() - sent_at)


async def pause(low: float, high: float) -> None:
    await asyncio.sleep(random.uniform(low, high))  # noqa: S311


# ── the scenarios ──


async def signup(person: Person, args: argparse.Namespace, _: float) -> None:
    if await person.sign_up(args.run):
        await person.course()


async def login(person: Person, args: argparse.Namespace, _: float) -> None:
    if await person.sign_in(args.group, args.by_email):
        await person.home()


async def lesson(person: Person, args: argparse.Namespace, deadline: float) -> None:
    """The first lesson whole: three materials, the test, the homework, the review."""
    if not await person.sign_in(args.group, args.by_email):
        return
    await person.home()
    await pause(5, 15)
    await person.course()
    await pause(5, 15)
    await person.course()  # the lesson's page asks for the same two again
    materials = person.stand["materials"]
    for material_id in (
        materials["video"][0],
        materials["text"][0],
        materials["presentation"][0],
    ):
        await person.material(material_id)
        await pause(20, 90)
    await person.test(deadline)
    await pause(5, 20)
    await person.open_homework()
    await pause(60, 180)
    submission = await person.send_homework(f"{args.group}-{person.number}")
    if submission:
        await person.wait_for_review(submission, deadline)


async def reviews(person: Person, args: argparse.Namespace, _: float) -> None:
    """The homework alone; how long it waits is read from the database."""
    if await person.sign_in(args.group):
        await person.send_homework(f"{args.group}-{person.number}")


SCENARIOS: dict[str, Callable[[Person, argparse.Namespace, float], Awaitable[None]]] = {
    "signup": signup,
    "login": login,
    "lesson": lesson,
    "reviews": reviews,
}


async def visit(person: Person, group: str, every: float, stop: asyncio.Event) -> None:
    """Somebody who only reads: what the pages are like meanwhile."""
    await person.sign_in(group)
    while not stop.is_set():
        await person.course()
        await person.material(person.stand["materials"]["text"][0])
        await asyncio.sleep(every)


async def queue_empty(deadline: float) -> None:
    """Till the last review is given, or the deadline."""
    redis = Redis.from_url(get_settings().redis_url)
    while time.time() < deadline and await redis.zcard("homework"):  # noqa: ASYNC110
        await asyncio.sleep(1)
    await redis.aclose()


async def run(args: argparse.Namespace) -> None:
    stand = json.loads((RESULTS / "stand.json").read_text())
    journal = Journal(args.run)
    started = time.time()
    deadline = started + args.until
    connector = aiohttp.TCPConnector(limit=0)
    async with aiohttp.ClientSession(connector=connector, timeout=TIMEOUT) as http:

        async def come(number: int) -> None:
            await asyncio.sleep(args.over * (number - 1) / args.count)
            person = Person(number, http, journal, stand, args.one_address)
            await SCENARIOS[args.scenario](person, args, deadline)

        stop = asyncio.Event()
        watchers = [
            asyncio.create_task(
                visit(Person(n, http, journal, stand, False), args.group, 5.0, stop)
            )
            for n in range(1, args.visitors + 1)
        ]
        await asyncio.gather(*(come(n) for n in range(1, args.count + 1)))
        if args.visitors:
            await queue_empty(deadline)
        stop.set()
        await asyncio.gather(*watchers)
    print(f"{args.run}: {args.count} people, {time.time() - started:.0f} s")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("scenario", choices=SCENARIOS)
    parser.add_argument("--run", required=True, help="names the journal of the run")
    parser.add_argument("--group", default="", help="the students of seed.py")
    parser.add_argument("--count", type=int, default=200)
    parser.add_argument("--over", type=float, required=True, help="seconds of arrivals")
    parser.add_argument(
        "--until", type=float, default=7200, help="seconds after which nobody waits"
    )
    parser.add_argument(
        "--visitors",
        type=int,
        default=0,
        help="readers beside the rest, till the queue is empty",
    )
    parser.add_argument("--one-address", action="store_true")
    parser.add_argument("--by-email", action="store_true")
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
