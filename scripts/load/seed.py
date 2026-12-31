"""Fill the stand: one course as large as the real one, and its students.

    python /load/seed.py course                     # once, on an empty database
    python /load/seed.py students q8 --count 200 --units 300

``course`` makes a tenant with an open course of 17 topics and 255 materials.
The first topic is the measured lesson: a video, texts, a presentation, a test
written in the system and a task with a ready list of criteria. ``students``
adds a fresh group (logins ``q8-001`` …): a run on its own group starts from
first attempts and a known balance. What the other scripts need to know is kept
in ``/results/stand.json``.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from PIL import Image, ImageDraw
from sqlalchemy.ext.asyncio import AsyncSession

from course_supporter.auth.keys import generate_api_key
from course_supporter.auth.student_passwords import hash_password
from course_supporter.billing.accounts import (
    get_or_create_author_account,
    get_or_create_student_account,
)
from course_supporter.billing.consent import record_student_consent
from course_supporter.billing.kinds import ConsentChannel
from course_supporter.billing.ledger import credit_admin
from course_supporter.config import get_settings
from course_supporter.homework.criteria_form import CRITERIA_FORM_VERSION
from course_supporter.open_courses.links import generate_enroll_key
from course_supporter.storage.database import async_session
from course_supporter.storage.orm import (
    APIKey,
    AuthoredDocument,
    CourseNode,
    DocumentSegment,
    DocumentSummary,
    Student,
    StudentCredential,
    TaskCriteriaList,
    Tenant,
)
from course_supporter.storage.s3 import S3Client
from course_supporter.storage.student_enrollment_repository import (
    StudentEnrollmentRepository,
)

STAND = Path("/results/stand.json")
API = "http://app:8000/api/v1"
PASSWORD = "stand password 10"  # noqa: S105
TOPICS = 17
MATERIALS_PER_TOPIC = 15
SLIDES = 20
ACTOR = "load-stand"
TERMS_SHA = "a" * 64

PARAGRAPH = (
    "Список у Python зберігає впорядковані значення. Ми додаємо елементи, "
    "перебираємо їх у циклі й відбираємо потрібні за умовою. Приклади нижче "
    "показують, як працює кожна дія і де легко помилитися.\n"
)
TASK_TEXT = (
    "Завдання. Напишіть функцію, яка приймає список чисел і повертає список "
    "парних. Поясніть своїми словами, як працює цикл. Додайте три приклади "
    "виклику, серед них — порожній список, і таблицю з результатами.\n"
)
CRITERIA = [
    ("Функція приймає список чисел і повертає список парних", "must", "work"),
    ("Є приклад виклику з порожнім списком", "should", "place"),
    ("Пояснено своїми словами, як працює цикл", "should", "place"),
    ("Є таблиця з результатами прикладів", "should", "place"),
    ("Імена змінних зрозумілі без коментарів", "may", "work"),
    ("Наведено щонайменше три приклади виклику", "should", "work"),
    ("Текст роботи поділено на частини", "may", "work"),
    ("Код відформатовано однаково", "may", "work"),
]


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _course_test() -> dict[str, Any]:
    """Ten questions of four options, one of them right."""
    return {
        "title": "Тест до першого заняття",
        "pass_threshold": 70,
        "questions": [
            {
                "text": f"Запитання {q}: що поверне перебір списку в прикладі {q}?",
                "options": [
                    {"text": f"Варіант {q}.{o} про список", "correct": o == q % 4}
                    for o in range(4)
                ],
            }
            for q in range(1, 11)
        ],
    }


def _slide(number: int) -> bytes:
    image = Image.new("RGB", (1280, 720), "white")
    ImageDraw.Draw(image).text((80, 80), f"Slide {number}: lists", fill="black")
    buffer = io.BytesIO()
    image.save(buffer, "WEBP")
    return buffer.getvalue()


async def _document(
    session: AsyncSession,
    s3: S3Client,
    node: CourseNode,
    root: CourseNode,
    order: int,
    kind: str,
) -> AuthoredDocument:
    """One processed material: its file, its summary and its text in segments."""
    title = f"{node.title} — матеріал {order + 1}"
    text = TASK_TEXT if kind == "task" else PARAGRAPH * 20
    document = AuthoredDocument(
        course_node_id=node.id,
        course_root_id=root.id,
        source_type="text" if kind == "task" else kind,
        task_type="task" if kind == "task" else None,
        order=order,
        title=title,
        source_url="https://www.youtube.com/watch?v=stand",
        content_hash=_sha(title + text),
        processed_at=datetime.now(UTC),
    )
    session.add(document)
    await session.flush()
    prefix = f"stand/{document.id}"
    if kind == "presentation":
        document.slide_keys = [f"{prefix}/{n}.webp" for n in range(1, SLIDES + 1)]
        for number, key in enumerate(document.slide_keys, 1):
            await s3.upload_file(key, _slide(number), "image/webp")
    if kind in ("text", "task"):
        document.filename = "material.md"
        document.source_url = await s3.upload_file(
            f"{prefix}/material.md", text.encode(), "text/markdown"
        )
    summary = DocumentSummary(
        authored_document_id=document.id,
        course_root_id=root.id,
        title=title,
        description="Матеріал про списки.",
        main_concepts=["список", "цикл"],
        content_char_count=len(text),
        status="ready",
    )
    session.add(summary)
    await session.flush()
    half = len(text) // 2
    for index, (start, end) in enumerate([(0, half), (half, len(text))]):
        session.add(
            DocumentSegment(
                document_summary_id=summary.id,
                course_root_id=root.id,
                order=index,
                start_pos=start,
                end_pos=end,
                title=f"Частина {index + 1}",
                description="Про що ця частина.",
                content=text[start:end],
                main_concepts=["список"],
                content_char_count=end - start,
            )
        )
    return document


def _criteria_list(task: AuthoredDocument) -> TaskCriteriaList:
    criteria = [
        {
            "id": f"c{number}",
            "text": text,
            "evidence": "видно в тексті роботи",
            "weight": weight,
            "check_method": "model_verdict",
            "soft_descent": False,
            "concepts": [],
            "mandatory_points": [],
            "scope": scope,
        }
        for number, (text, weight, scope) in enumerate(CRITERIA, 1)
    ]
    return TaskCriteriaList(
        authored_document_id=task.id,
        source_content_hash=task.content_hash,
        source_task_type=task.task_type,
        form_version=CRITERIA_FORM_VERSION,
        state="ready",
        criteria=criteria,
        contradictions=[],
        concepts_in_input=False,
        dropped_concept_count=0,
        input_fingerprint=_sha("stand"),
    )


async def _publish_test(node_id: str, key: str) -> str:
    """Write the lesson's test through the author's routes, as an author does."""
    async with httpx.AsyncClient(headers={"X-API-Key": key}, timeout=60) as client:
        made = await client.post(f"{API}/nodes/{node_id}/tests", json=_course_test())
        made.raise_for_status()
        test_id: str = made.json()["id"]
        published = await client.post(f"{API}/tests/{test_id}/publish")
        published.raise_for_status()
    return test_id


async def seed_course() -> None:
    settings = get_settings()
    api_key, key_hash, key_prefix = generate_api_key()
    lesson: dict[str, list[str]] = {"video": [], "text": [], "presentation": []}
    # The lesson's 14 materials and its written test; then 16 topics alike.
    kinds = ["video", "text", "text", "presentation", *["text"] * 9, "task"]
    async with (
        S3Client(
            settings.s3_endpoint,
            settings.s3_access_key,
            settings.s3_secret_key.get_secret_value(),
            settings.s3_bucket,
        ) as s3,
        async_session() as session,
    ):
        tenant = Tenant(name="Stand")
        session.add(tenant)
        await session.flush()
        session.add(
            APIKey(
                tenant_id=tenant.id,
                key_hash=key_hash,
                key_prefix=key_prefix,
                label="stand",
                scopes=["prep", "check"],
                plan_id="basic",
            )
        )
        root = CourseNode(
            tenant_id=tenant.id,
            title="Курс стенда",
            default_language="ukr",
            enroll_key=generate_enroll_key(),
        )
        session.add(root)
        await session.flush()
        nodes = []
        for topic in range(TOPICS):
            node = CourseNode(
                tenant_id=tenant.id,
                parent_id=root.id,
                title=f"Тема {topic + 1}",
                order=topic,
            )
            session.add(node)
            await session.flush()
            nodes.append(node)
            topic_kinds = kinds if topic == 0 else ["text", *kinds]
            for order, kind in enumerate(topic_kinds[:MATERIALS_PER_TOPIC]):
                document = await _document(session, s3, node, root, order, kind)
                if topic == 0 and kind == "task":
                    session.add(_criteria_list(document))
                    task_id = str(document.id)
                elif topic == 0:
                    lesson[kind].append(str(document.id))
        author = await get_or_create_author_account(
            session, tenant_id=tenant.id, actor=ACTOR
        )
        await credit_admin(
            session, account_id=author.id, units=100_000, reason="stand", actor=ACTOR
        )
        await session.commit()
        stand = {
            "tenant_id": str(tenant.id),
            "course_id": str(root.id),
            "enroll_key": root.enroll_key,
            "api_key": api_key,
            "lesson_node_id": str(nodes[0].id),
            "spare_node_id": str(nodes[-1].id),
            "materials": lesson,
            "task_id": task_id,
            "password": PASSWORD,
            "terms_version": settings.billing_terms_version,
            "terms_sha": TERMS_SHA,
        }
    stand["test_id"] = await _publish_test(stand["lesson_node_id"], api_key)
    STAND.write_text(json.dumps(stand, indent=2))
    print(f"course {stand['course_id']}: {TOPICS} topics")


async def seed_students(group: str, count: int, units: int) -> None:
    stand = json.loads(STAND.read_text())
    settings = get_settings()
    password_hash = hash_password(PASSWORD)
    async with async_session() as session:
        course = await session.get(CourseNode, stand["course_id"])
        assert course is not None
        now = datetime.now(UTC)
        for number in range(1, count + 1):
            login = f"{group}-{number:03d}"
            student = Student(
                tenant_id=course.tenant_id,
                external_id=login,
                display_name=f"Student {login}",
                interface_language="ukr",
                adult_confirmed_at=now,
            )
            session.add(student)
            await session.flush()
            session.add(
                StudentCredential(
                    student_id=student.id,
                    tenant_id=course.tenant_id,
                    login=login,
                    password_hash=password_hash,
                    recovery_email=f"{login}@mail.stand",
                    recovery_email_confirmed_at=now,
                )
            )
            await StudentEnrollmentRepository(session).bind(
                tenant_id=course.tenant_id,
                student_id=student.id,
                course_node_id=course.id,
                source="self",
            )
            await record_student_consent(
                session,
                tenant_id=course.tenant_id,
                student_id=student.id,
                terms_version=settings.billing_terms_version,
                current_version=settings.billing_terms_version,
                text_sha256=TERMS_SHA,
                channel=ConsentChannel.PORTAL,
            )
            account = await get_or_create_student_account(
                session, tenant_id=course.tenant_id, student_id=student.id, actor=ACTOR
            )
            if units:
                await credit_admin(
                    session,
                    account_id=account.id,
                    units=units,
                    reason="stand",
                    actor=ACTOR,
                )
        await session.commit()
    print(f"students {group}-001 … {group}-{count:03d}, {units} units each")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("course")
    students = commands.add_parser("students")
    students.add_argument("group")
    students.add_argument("--count", type=int, default=200)
    students.add_argument("--units", type=int, default=0)
    args = parser.parse_args()
    if args.command == "course":
        asyncio.run(seed_course())
    else:
        asyncio.run(seed_students(args.group, args.count, args.units))


if __name__ == "__main__":
    main()
