"""What the portal tells of a step before it is opened, on a live database.

The course tree over HTTP under the student's own session, and the price of a
submission whose file the doors refuse. No model is called.

Locks:

* a task's description is its author's «Коротко» paragraph, whatever its form
  and however its text is cut into segments, and never the model's summary;
* a task's threshold is the one its review will use: 70 with a "must" of the
  author's own in the edit in force, 80 otherwise; a test's is its latest
  version's pass mark;
* a video's length, a presentation's slides and a test's questions;
* a verdict carries the rule its review recorded: the score needed, and
  whether a mandatory criterion is what failed it;
* the tree takes the same number of queries for 3 tasks and for 30;
* a task without criteria in force is said to take no works, and the whole tree
  asks for the lists once;
* a refused file is named with its reason, as a stored attempt names it.
"""

from __future__ import annotations

import io
import uuid
import zipfile
from collections.abc import AsyncGenerator, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import delete, event, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from course_supporter.api.app import app
from course_supporter.api.deps import get_current_student, get_s3_client
from course_supporter.auth.context import StudentContext
from course_supporter.homework.test_object import (
    DraftBody,
    DraftOption,
    DraftQuestion,
    published_form,
    version_digests,
)
from course_supporter.models import review_structure
from course_supporter.models.review_schema import REVIEW_SCHEMA_VERSION
from course_supporter.models.review_structure import (
    PassRule,
    ReviewStructureV1,
    Verdict,
)
from course_supporter.storage.database import get_session
from course_supporter.storage.orm import (
    AuthoredDocument,
    DocumentSegment,
    DocumentSummary,
    HomeworkSubmission,
    Job,
    Student,
    StudentEnrollment,
    TaskCriteriaOverride,
    Tenant,
)
from course_supporter.storage.task_criteria_list_repository import (
    TaskCriteriaListRepository,
)
from course_supporter.storage.task_criteria_override_repository import (
    TaskCriteriaOverrideRepository,
)
from course_supporter.storage.test_object_repository import TestObjectRepository
from tests._helpers.course_node_factory import make_root_course_node
from tests._helpers.criteria import give_criteria
from tests._helpers.work_cleanup import drop_work_of_tenant

pytestmark = pytest.mark.requires_db

Sessions = async_sessionmaker[AsyncSession]

_HASH = "a" * 64
_MODELS_WORDS = "Опис моделі: відповідь на завдання — 42."


def _criterion(cid: str, weight: str = "must", **more: Any) -> dict[str, Any]:
    return {
        "id": cid,
        "text": f"Criterion {cid}",
        "evidence": f"What shows {cid}",
        "weight": weight,
        "check_method": "model_verdict",
        "soft_descent": False,
        "concepts": [],
        "mandatory_points": [],
        **more,
    }


@dataclass
class World:
    """One course, one enrolled student and an outsider."""

    sessions: Sessions
    tenant: uuid.UUID
    course: uuid.UUID
    student: uuid.UUID
    outsider: uuid.UUID
    documents: int = 0

    async def add(
        self,
        source_type: str = "text",
        *,
        task_type: str | None = None,
        segments: Sequence[str] = (),
        **fields: Any,
    ) -> uuid.UUID:
        """A ready document with a summary written by the model."""
        self.documents += 1
        async with self.sessions() as session:
            document = AuthoredDocument(
                course_node_id=self.course,
                course_root_id=self.course,
                source_type=source_type,
                source_url=f"https://example.com/{uuid.uuid4().hex}",
                task_type=task_type,
                language="ukr",
                content_hash=_HASH,
                order=self.documents,
                **fields,
            )
            session.add(document)
            await session.flush()
            summary = DocumentSummary(
                authored_document_id=document.id,
                course_root_id=self.course,
                title="Крок",
                description=_MODELS_WORDS,
                status="ready",
            )
            session.add(summary)
            await session.flush()
            # The last segment is stored first: only ``order`` puts them right.
            for order, content in reversed(list(enumerate(segments))):
                session.add(
                    DocumentSegment(
                        document_summary_id=summary.id,
                        course_root_id=self.course,
                        order=order,
                        content=content,
                        start_pos=0,
                        end_pos=len(content),
                        title="Частина",
                        description=_MODELS_WORDS,
                        main_concepts=[],
                        secondary_concepts=[],
                    )
                )
                await session.flush()
            await session.commit()
            return document.id

    async def edit(
        self,
        task: uuid.UUID,
        criteria: list[dict[str, Any]],
        *,
        content_hash: str = _HASH,
        task_type: str = "task",
    ) -> None:
        async with self.sessions() as session:
            await TaskCriteriaOverrideRepository(session).replace(
                authored_document_id=task,
                source_content_hash=content_hash,
                source_task_type=task_type,
                criteria=criteria,
            )
            await session.commit()

    async def publish(
        self, test: uuid.UUID, *, questions: int, pass_threshold: int | None
    ) -> None:
        options = (
            DraftOption(text="так", correct=True),
            DraftOption(text="ні", correct=False),
        )
        body = published_form(
            DraftBody(
                pass_threshold=pass_threshold,
                questions=tuple(
                    DraftQuestion(text=f"Питання {n}?", options=options)
                    for n in range(questions)
                ),
            ),
            "ukr",
        )
        digests = version_digests(body, "ukr")
        async with self.sessions() as session:
            await TestObjectRepository(session).publish(
                test,
                language="ukr",
                body=body.to_jsonb(),
                content_digest=digests.content_digest,
                answers_digest=digests.answers_digest,
                publication_digest=digests.publication_digest,
            )
            await session.commit()

    async def ingested(
        self, document: uuid.UUID, duration: float | None, *, minutes_ago: int
    ) -> None:
        async with self.sessions() as session:
            session.add(
                Job(
                    tenant_id=self.tenant,
                    course_node_id=self.course,
                    job_type="document_processing",
                    subject_type="authored_document",
                    subject_id=document,
                    status="complete",
                    duration_sec=duration,
                    queued_at=datetime.now(UTC) - timedelta(minutes=minutes_ago),
                )
            )
            await session.commit()

    async def reviewed(
        self, task: uuid.UUID, review: dict[str, Any], *, score: int
    ) -> None:
        async with self.sessions() as session:
            session.add(
                HomeworkSubmission(
                    tenant_id=self.tenant,
                    student_id=self.student,
                    course_node_id=self.course,
                    node_id=self.course,
                    authored_document_id=task,
                    file_url="s3://bucket/homework/work.py",
                    file_type="text/x-python",
                    original_filename="work.py",
                    delivery_mode="in_app",
                    status="completed",
                    review_result=review,
                    score=score,
                )
            )
            await session.commit()

    async def tree(self) -> Response:
        async with _client() as client:
            return await client.get(f"/api/v1/portal/courses/{self.course}/materials")

    async def item(self, document: uuid.UUID) -> dict[str, Any]:
        answer = await self.tree()
        assert answer.status_code == 200, answer.text
        [found] = [
            item for item in answer.json()["documents"] if item["id"] == str(document)
        ]
        return dict(found)


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _sign_in(world: World, student: uuid.UUID) -> None:
    app.dependency_overrides[get_current_student] = lambda: StudentContext(
        student_id=student, tenant_id=world.tenant, login="s", display_name=None
    )


@pytest.fixture()
async def world(session_factory: Sessions) -> AsyncGenerator[World]:
    async with session_factory() as session:
        tenant = Tenant(name=f"tree-fields-{uuid.uuid4().hex[:8]}")
        session.add(tenant)
        await session.flush()
        course = make_root_course_node(tenant_id=tenant.id, title="Курс", order=0)
        student, outsider = (
            Student(tenant_id=tenant.id, external_id=name)
            for name in ("enrolled", "outsider")
        )
        session.add_all([course, student, outsider])
        await session.flush()
        session.add(StudentEnrollment(student_id=student.id, course_node_id=course.id))
        await session.commit()
        made = World(session_factory, tenant.id, course.id, student.id, outsider.id)

    async def _session() -> AsyncGenerator[AsyncSession]:
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_session] = _session
    app.dependency_overrides[get_s3_client] = MagicMock
    _sign_in(made, made.student)
    yield made
    app.dependency_overrides.clear()
    await drop_work_of_tenant(session_factory, made.tenant)
    async with session_factory() as session:
        await session.execute(delete(Tenant).where(Tenant.id == made.tenant))
        await session.commit()


# ── What a task is about ───────────────────────────────────────────────

_LONG = "слово " * 200


class TestTheDescription:
    @pytest.mark.parametrize(
        ("segments", "expected"),
        [
            pytest.param(
                ["**Коротко:** про цикли.\n\nУмова."], "про цикли.", id="bold"
            ),
            pytest.param(["**Коротко**: про цикли."], "про цикли.", id="bold-word"),
            pytest.param(["Коротко: про цикли."], "про цикли.", id="plain"),
            pytest.param(
                ["Завдання 1\n\n > КОРОТКО: про\n > цикли."],
                "про цикли.",
                id="quoted-upper-case",
            ),
            pytest.param(
                ["Вступ.\n\n**Корот", "ко:** про ", "цикли."],
                "про цикли.",
                id="across-segments",
            ),
            pytest.param(
                ["Коротко: про\nцикли.\n# Умова\nТекст"],
                "про цикли.",
                id="up-to-a-heading",
            ),
            pytest.param(
                ["Коротко: **цикл** _for_, `task_id` і [приклад](https://e.test/a)."],
                "цикл for, task_id і приклад.",
                id="markdown",
            ),
            pytest.param(["Умова завдання."], None, id="absent"),
            pytest.param(["**Коротко:**\n\nУмова."], None, id="empty"),
            pytest.param(["Опишіть коротко: що зроблено."], None, id="in-a-sentence"),
            pytest.param([], None, id="no-text"),
        ],
    )
    async def test_a_tasks_is_its_authors_paragraph(
        self, world: World, segments: list[str], expected: str | None
    ) -> None:
        task = await world.add(task_type="task", segments=segments)
        assert (await world.item(task))["description"] == expected

    @pytest.mark.parametrize("task_type", ["short_task", "task", "project"])
    async def test_every_kind_of_task_has_it(
        self, world: World, task_type: str
    ) -> None:
        task = await world.add(task_type=task_type, segments=["Коротко: про цикли."])
        assert (await world.item(task))["description"] == "про цикли."

    async def test_a_long_one_is_cut_between_words(self, world: World) -> None:
        task = await world.add(task_type="task", segments=[f"Коротко: {_LONG}"])
        shown = (await world.item(task))["description"]
        assert len(shown) <= 600
        assert set(shown.removesuffix("…").split()) == {"слово"}
        assert shown.endswith("слово…")

    async def test_only_the_beginning_of_the_task_is_read(self, world: World) -> None:
        near, far = [
            await world.add(
                task_type="task", segments=[f"{'x' * before}\n\nКоротко: про цикли."]
            )
            for before in (7_900, 8_100)
        ]
        assert (await world.item(near))["description"] == "про цикли."
        assert (await world.item(far))["description"] is None

    async def test_a_summary_no_longer_active_is_not_read(self, world: World) -> None:
        task = await world.add(task_type="task", segments=["Коротко: старе."])
        async with world.sessions() as session:
            await session.execute(
                update(DocumentSummary)
                .where(DocumentSummary.authored_document_id == task)
                .values(status="failed")
            )
            await session.commit()
        assert (await world.item(task))["description"] is None

    @pytest.mark.parametrize("source_type", ["web", "presentation", "video", "code"])
    async def test_a_task_that_is_not_a_text_has_none(
        self, world: World, source_type: str
    ) -> None:
        more: dict[str, Any] = (
            {"file_roles": {"decision": {}}} if source_type == "code" else {}
        )
        task = await world.add(
            source_type, task_type="task", segments=["Коротко: про цикли."], **more
        )
        assert (await world.item(task))["description"] is None

    async def test_a_materials_is_the_summarys_as_before(self, world: World) -> None:
        material = await world.add(segments=["Коротко: про цикли."])
        assert (await world.item(material))["description"] == _MODELS_WORDS

    async def test_the_models_words_on_a_task_are_nowhere_in_the_tree(
        self, world: World
    ) -> None:
        for task_type in ("short_task", "task", "project"):
            for segments in (["Коротко: про цикли."], ["Умова."]):
                await world.add(task_type=task_type, segments=segments)
        test = await world.add("test_object", task_type="test")
        await world.publish(test, questions=1, pass_threshold=None)
        answer = await world.tree()
        assert len(answer.json()["documents"]) == 7
        assert _MODELS_WORDS not in answer.text


# ── What score it needs ────────────────────────────────────────────────


def _rule(item: dict[str, Any]) -> tuple[int | None, bool]:
    return item["pass_threshold"], item["has_required_criteria"]


class TestTheThreshold:
    @pytest.mark.parametrize("task_type", ["short_task", "task", "project"])
    async def test_no_list_yet(self, world: World, task_type: str) -> None:
        task = await world.add(task_type=task_type)
        assert _rule(await world.item(task)) == (80, False)

    async def test_the_models_list(self, world: World) -> None:
        task = await world.add(task_type="task")
        async with world.sessions() as session:
            lists = TaskCriteriaListRepository(session)
            claimed = await lists.claim(
                authored_document_id=task,
                source_content_hash=_HASH,
                source_task_type="task",
                form_version=2,
            )
            assert claimed is not None
            assert await lists.mark_ready(
                claimed.id,
                claimed_at=claimed.claimed_at,
                criteria=[_criterion("c1")],
                contradictions=[],
                concepts_in_input=False,
                dropped_concept_count=0,
                input_fingerprint="f" * 64,
            )
            await session.commit()
        assert _rule(await world.item(task)) == (80, False)

    @pytest.mark.parametrize("task_type", ["short_task", "task", "project"])
    async def test_the_authors_edit_with_a_must_of_their_own(
        self, world: World, task_type: str
    ) -> None:
        task = await world.add(task_type=task_type)
        await world.edit(
            task, [_criterion("c1", must_by_author=True)], task_type=task_type
        )
        assert _rule(await world.item(task)) == (70, True)

    @pytest.mark.parametrize(
        "marks", [{}, {"must_by_author": False}], ids=["before-the-mark", "kept"]
    )
    async def test_the_authors_edit_without_one(
        self, world: World, marks: dict[str, Any]
    ) -> None:
        task = await world.add(task_type="task")
        await world.edit(task, [_criterion("c1", **marks)])
        assert _rule(await world.item(task)) == (80, False)

    async def test_an_edit_of_an_earlier_version(self, world: World) -> None:
        old_text, old_type = [await world.add(task_type="task") for _ in range(2)]
        criteria = [_criterion("c1", must_by_author=True)]
        await world.edit(old_text, criteria, content_hash="b" * 64)
        await world.edit(old_type, criteria, task_type="project")
        assert _rule(await world.item(old_text)) == (80, False)
        assert _rule(await world.item(old_type)) == (80, False)

    async def test_a_reset_edit(self, world: World) -> None:
        task = await world.add(task_type="task")
        await world.edit(task, [_criterion("c1", must_by_author=True)])
        async with world.sessions() as session:
            await session.execute(
                update(TaskCriteriaOverride)
                .where(TaskCriteriaOverride.authored_document_id == task)
                .values(deleted_at=datetime.now(UTC))
            )
            await session.commit()
        assert _rule(await world.item(task)) == (80, False)

    async def test_an_edit_that_does_not_read_costs_its_own_field_only(
        self, world: World
    ) -> None:
        broken = await world.add(task_type="task", segments=["Коротко: про цикли."])
        whole = await world.add(task_type="task")
        await world.edit(broken, [_criterion("c1", weight="a secret weight")])
        await world.edit(whole, [_criterion("c1", must_by_author=True)])

        with capture_logs() as logs:
            shown = await world.item(broken)

        assert _rule(shown) == (None, False)
        assert shown["description"] == "про цикли."
        assert _rule(await world.item(whole)) == (70, True)
        [logged] = [e for e in logs if e["event"] == "criteria_override_invalid"]
        assert logged["authored_document_id"] == str(broken)
        assert "a secret weight" not in str(logged)

    async def test_a_material_has_none(self, world: World) -> None:
        for source_type in ("text", "video", "presentation", "web", "audio"):
            material = await world.add(source_type)
            assert _rule(await world.item(material)) == (None, False)


class TestATest:
    @pytest.mark.parametrize("pass_threshold", [60, None])
    async def test_its_mark_and_its_questions(
        self, world: World, pass_threshold: int | None
    ) -> None:
        test = await world.add("test_object", task_type="test")
        await world.publish(test, questions=3, pass_threshold=pass_threshold)
        item = await world.item(test)
        assert _rule(item) == (pass_threshold, False)
        assert item["question_count"] == 3
        assert item["description"] is None

    async def test_the_latest_version_is_told(self, world: World) -> None:
        test = await world.add("test_object", task_type="test")
        await world.publish(test, questions=3, pass_threshold=60)
        await world.publish(test, questions=2, pass_threshold=None)
        item = await world.item(test)
        assert (item["pass_threshold"], item["question_count"]) == (None, 2)


# ── How long it is ─────────────────────────────────────────────────────


class TestTheSize:
    async def test_the_last_length_recorded(self, world: World) -> None:
        video = await world.add("video")
        await world.ingested(video, 100.0, minutes_ago=30)
        await world.ingested(video, 754.6, minutes_ago=20)
        await world.ingested(video, None, minutes_ago=10)
        assert (await world.item(video))["duration_sec"] == 755

    async def test_no_length_recorded(self, world: World) -> None:
        video, never = await world.add("video"), await world.add("video")
        await world.ingested(video, None, minutes_ago=10)
        assert (await world.item(video))["duration_sec"] is None
        assert (await world.item(never))["duration_sec"] is None

    @pytest.mark.parametrize(
        ("slides", "expected"), [(["a.webp", "b.webp"], 2), ([], None), (None, None)]
    )
    async def test_the_slides(
        self, world: World, slides: list[str] | None, expected: int | None
    ) -> None:
        deck = await world.add("presentation", slide_keys=slides)
        assert (await world.item(deck))["slide_count"] == expected

    async def test_only_what_the_step_is(self, world: World) -> None:
        """A text says nothing of a length, slides or questions."""
        item = await world.item(await world.add(task_type="task"))
        assert [
            item[name] for name in ("duration_sec", "slide_count", "question_count")
        ] == [None, None, None]


# ── Why a work passed or not ───────────────────────────────────────────


def _review(**parts: Any) -> dict[str, Any]:
    return ReviewStructureV1(
        schema_version=REVIEW_SCHEMA_VERSION, language="ukr", **parts
    ).model_dump(mode="json")


class TestThePassRule:
    async def _shown(
        self, world: World, review: dict[str, Any], *, score: int
    ) -> dict[str, Any]:
        """The verdict of the attempt, the same in the tree and in its list."""
        task = await world.add(task_type="task")
        await world.reviewed(task, review, score=score)
        overlay = (await world.item(task))["overlay"]
        async with _client() as client:
            attempts = await client.get(f"/api/v1/portal/tasks/{task}/submissions")
        [attempt] = attempts.json()
        verdict = overlay["last"]["verdict"]
        assert verdict == overlay["best"]["verdict"] == attempt["verdict"]
        return dict(verdict)

    @pytest.mark.parametrize(
        ("basis", "score", "threshold", "passed", "unmet"),
        [
            ("author_musts_met", 85, 70, True, False),
            ("author_musts_unmet", 85, 70, False, True),
            ("author_musts_below_threshold", 60, 70, False, False),
            ("no_author_musts_passed", 85, 80, True, False),
            ("no_author_musts_failed", 60, 80, False, False),
        ],
    )
    async def test_each_branch(
        self,
        world: World,
        basis: Any,
        score: int,
        threshold: int,
        passed: bool,
        unmet: bool,
    ) -> None:
        rule = PassRule(basis=basis, score=score, threshold=threshold)
        review = _review(verdict=Verdict(passed=passed, why="Чому.", rule=rule))
        shown = await self._shown(world, review, score=score)
        assert shown["passed"] is passed
        assert shown["pass_rule"] == {"threshold": threshold, "required_unmet": unmet}

    async def test_the_threshold_is_the_recorded_one(self, world: World) -> None:
        """Not today's constant: the review may be older than it."""
        rule = PassRule(basis="no_author_musts_passed", score=66, threshold=65)
        review = _review(verdict=Verdict(passed=True, why="Чому.", rule=rule))
        shown = await self._shown(world, review, score=66)
        assert shown["pass_rule"] == {"threshold": 65, "required_unmet": False}

    @pytest.mark.parametrize(
        "review",
        [
            pytest.param(
                {"verdict": {"passed": True, "correctness": "correct"}}, id="pre-v1"
            ),
            pytest.param(
                _review(verdict=Verdict(passed=True, why="Чому.")), id="before-the-rule"
            ),
            pytest.param(
                _review(
                    test=review_structure.TestSection(
                        score=90,
                        questions=[
                            review_structure.TestQuestionResult(
                                number="1", correct=True
                            )
                        ],
                    ),
                    verdict=Verdict(passed=True),
                ),
                id="a-test",
            ),
        ],
    )
    async def test_a_review_without_a_rule_has_none(
        self, world: World, review: dict[str, Any]
    ) -> None:
        assert (await self._shown(world, review, score=90))["pass_rule"] is None


# ── What the tree costs, and who sees it ───────────────────────────────


@contextmanager
def _statements(sessions: Sessions) -> Iterator[list[str]]:
    seen: list[str] = []

    def listen(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        seen.append(statement)

    engine = sessions.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", listen)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", listen)


async def _a_course_of(world: World, tasks: int) -> None:
    """``tasks`` tasks, each with a brief and an edit, and as many of the rest."""
    for _ in range(tasks):
        task = await world.add(task_type="task", segments=["Коротко: ", "про цикли."])
        await world.edit(task, [_criterion("c1", must_by_author=True)])
        test = await world.add("test_object", task_type="test")
        await world.publish(test, questions=1, pass_threshold=50)
        await world.ingested(await world.add("video"), 60.0, minutes_ago=1)
        await world.add("presentation", slide_keys=["a.webp"])


async def test_the_number_of_queries_does_not_grow_with_the_course(
    world: World,
) -> None:
    await _a_course_of(world, 3)
    with _statements(world.sessions) as small:
        assert len((await world.tree()).json()["documents"]) == 12
    await _a_course_of(world, 27)
    with _statements(world.sessions) as large:
        assert len((await world.tree()).json()["documents"]) == 120
    assert len(small) == len(large)
    assert not [s for s in large if "test_versions.body," in s], "no questions read"


class TestWhatTakesWorks:
    async def test_only_a_task_without_criteria_does_not(self, world: World) -> None:
        bare = await world.add(task_type="task")
        project = await world.add(task_type="project")
        edited = await world.add(task_type="task")
        await world.edit(edited, [_criterion("c1")])
        outdated = await world.add(task_type="task")
        await world.edit(outdated, [_criterion("c1")], content_hash="b" * 64)
        listed = await world.add(task_type="short_task")
        async with world.sessions() as session:
            await give_criteria(
                session, await session.get_one(AuthoredDocument, listed)
            )
            await session.commit()
        test = await world.add("test_object", task_type="test")
        await world.publish(test, questions=1, pass_threshold=50)
        material = await world.add("video")

        takes = {
            document: (await world.item(document))["accepts_submissions"]
            for document in (bare, project, edited, outdated, listed, test, material)
        }

        assert takes == {
            bare: False,
            project: False,
            edited: True,
            outdated: False,
            listed: True,
            test: True,
            material: True,
        }

    async def test_two_hundred_tasks_take_one_query_more(self, world: World) -> None:
        """The edits were read before (the threshold); the lists are the one."""
        for number in range(200):
            task = await world.add(task_type="task")
            if number % 2:
                async with world.sessions() as session:
                    await give_criteria(
                        session, await session.get_one(AuthoredDocument, task)
                    )
                    await session.commit()

        with _statements(world.sessions) as seen:
            documents = (await world.tree()).json()["documents"]

        assert [d["accepts_submissions"] for d in documents] == [False, True] * 100
        assert sum("FROM task_criteria_lists" in s for s in seen) == 1
        assert sum("FROM task_criteria_overrides" in s for s in seen) == 1
        # The criteria themselves stay in the database.
        [heads] = [s for s in seen if "FROM task_criteria_lists" in s]
        assert "task_criteria_lists.criteria," not in heads


async def test_another_courses_student_gets_the_same_404(world: World) -> None:
    await _a_course_of(world, 1)
    _sign_in(world, world.outsider)
    refused = await world.tree()
    async with _client() as client:
        missing = await client.get(f"/api/v1/portal/courses/{uuid.uuid4()}/materials")
    assert (refused.status_code, refused.content) == (404, missing.content)


# ── A file refused at the price ────────────────────────────────────────


def _zip(**members: bytes) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, content in members.items():
            archive.writestr(name.replace("__", "."), content)
    return out.getvalue()


class TestTheRefusalAtThePrice:
    async def _refused(self, task: uuid.UUID, name: str, data: bytes) -> dict[str, Any]:
        async with _client() as client:
            answer = await client.post(
                f"/api/v1/portal/tasks/{task}/estimate",
                files={"file": (name, data, "application/octet-stream")},
            )
        assert answer.status_code == 422, answer.text
        return dict(answer.json()["detail"])

    async def test_a_file_with_a_secrets_name_is_named(self, world: World) -> None:
        task = await world.add(task_type="task", segments=["Умова."])
        secret = b'{"token": "sk-live-do-not-leak"}\n'
        detail = await self._refused(
            task, "work.zip", _zip(credentials__json=secret, __env=b"KEY=1\n")
        )
        assert detail["code"] == "empty_document"
        assert detail["details"].startswith("empty_document: ")
        assert detail["not_opened"] == [
            {
                "path": "credentials.json",
                "reason": "may_contain_secrets",
                "size": len(secret),
            },
            {"path": ".env", "reason": "may_contain_secrets", "size": 6},
        ]
        assert "sk-live" not in str(detail)

    async def test_a_refusal_about_no_file_has_an_empty_list(
        self, world: World
    ) -> None:
        task = await world.add(task_type="task", segments=["Умова."])
        # A whole answer in an old encoding of a language the task is not in.
        greek = (
            "Η συνάρτηση διαβάζει τη λίστα, αθροίζει τα στοιχεία της και "
            "επιστρέφει το αποτέλεσμα. Για κενή λίστα επιστρέφει μηδέν.\n"
        ) * 8
        detail = await self._refused(task, "work.txt", greek.encode("cp1253"))
        assert detail["code"] == "charset_violation"
        assert detail["not_opened"] == []
        assert set(detail) == {"code", "details", "not_opened"}

    async def test_another_student_gets_the_same_404(self, world: World) -> None:
        task = await world.add(task_type="task", segments=["Умова."])
        _sign_in(world, world.outsider)
        file = {"file": ("work.zip", _zip(__env=b"KEY=1\n"), "application/zip")}
        async with _client() as client:
            refused, missing = [
                await client.post(f"/api/v1/portal/tasks/{one}/estimate", files=file)
                for one in (task, uuid.uuid4())
            ]
        assert (refused.status_code, refused.content) == (404, missing.content)
