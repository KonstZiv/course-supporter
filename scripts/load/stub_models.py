"""The model providers' stand-in: right-shaped answers after a model's delay.

Serves the two wires the stand's stages use — the OpenAI-compatible one
(Mistral, DeepSeek) and DashScope's own. A stage is recognised by its prompt; an
answer is built from the prompt's own data, so the application's validators
accept it and a work reaches ``completed`` with a score and a review.

``POST /control {"scale": 20}`` divides every delay (long series run in
compressed time); ``GET /stats`` gives the calls in flight, their peak and the
requests and tokens of every minute; ``POST /stats/reset`` starts over.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
import time
from collections import Counter
from typing import Any

from aiohttp import web

# stage → (median delay in seconds, output tokens). The four review stages add
# up to the length of one review on prod.
STAGES: dict[str, tuple[float, int]] = {
    "safety": (3.0, 64),
    "attempt_classifier": (2.0, 120),
    "criteria_evaluation": (62.0, 5963),
    "review_explanation": (45.0, 4662),
    "key_explanation": (20.0, 1500),
    "text_mapping": (15.0, 1500),
    "slides_mapping": (20.0, 2000),
    "slide_vision": (6.0, 500),
}
JITTER = 0.12  # sigma of the log-normal spread of one stage
CHARS_PER_TOKEN = 3.0


class Stats:
    """What the providers would see: calls in flight, and per minute."""

    def __init__(self) -> None:
        self.scale = float(os.environ.get("TIME_SCALE", "1"))
        self.reset()

    def reset(self) -> None:
        self.in_flight: Counter[str] = Counter()
        self.peak: Counter[str] = Counter()
        self.calls: Counter[str] = Counter()
        self.minutes: dict[int, Counter[str]] = {}
        self.unknown: list[str] = []


stats = Stats()


def _between(prompt: str, tag: str) -> str:
    """The text of the last ``<tag>`` block (the first ones may be the rules)."""
    end = prompt.rfind(f"</{tag}>")
    start = prompt.rfind(f"<{tag}>", 0, end)
    return prompt[start + len(tag) + 2 : end].strip() if start >= 0 else ""


def _stage(system: str, user: str, has_image: bool) -> str:
    if has_image:
        return "slide_vision"
    if "<items_to_judge>" in user:
        return "criteria_evaluation"
    if "<result>" in user and "<verdicts>" in user:
        return "review_explanation"
    if "Analyze the following" in user and "safety" in user.lower():
        return "safety"
    if "<author_answers>" in user:
        return "key_explanation"
    if "<slides>" in user:
        return "slides_mapping"
    if "cover lines 1 to" in user:
        return "text_mapping"
    if "Task the submission should attempt" in user:
        return "attempt_classifier"
    return "unknown"


def _quote(work: str, number: int) -> str:
    """A whole line of the work, of a length a quote may have."""
    lines = [
        line.strip()
        for line in work.splitlines()
        if 8 <= len(line.strip()) <= 200 and not line.startswith("---")
    ]
    return lines[number % len(lines)] if lines else work.strip()[:60]


def _verdicts(user: str) -> dict[str, Any]:
    items: list[str] = json.loads(_between(user, "items_to_judge"))
    work = _between(user, "student_submission")
    verdicts = []
    for number, item in enumerate(items):
        met = number != 1  # one criterion is not met: a review with a remark
        verdicts.append(
            {
                "id": item,
                "verdict": "met" if met else "not_met",
                "quote": _quote(work, number) if met else None,
                "missing": None if met else "Немає прикладу з порожнім списком.",
            }
        )
    return {"verdicts": verdicts}


def _explanation(user: str) -> dict[str, Any]:
    result = json.loads(_between(user, "result"))
    criteria = json.loads(_between(user, "verdicts"))
    remarks = [
        {
            "id": criterion["id"],
            "what": "У роботі немає прикладу з порожнім списком.",
            "why": "Без нього не видно, що функція не впаде на порожніх даних.",
            "todo": "Додайте виклик із порожнім списком і покажіть результат.",
            "links": [],
        }
        for criterion in criteria
        if criterion.get("verdict") == "not_met"
    ]
    return {
        "passed": result["passed"],
        "why": "Основні вимоги виконано, залишилося одне зауваження.",
        "remarks": remarks,
        "mentor_voice": "Добра робота: розвʼязок читається легко.",
    }


def _key_explanations(user: str) -> dict[str, Any]:
    numbers = list(json.loads(_between(user, "author_answers")))
    return {
        "explanations": {n: "Саме так це пояснено в матеріалі теми." for n in numbers},
        "doubts": dict.fromkeys(numbers, False),
    }


def _text_map(user: str) -> dict[str, Any]:
    found = re.search(r"cover lines 1 to (\d+)", re.sub(r"\s+", " ", user))
    lines = int(found.group(1)) if found else 1
    step = max(1, lines // 4)
    starts = [n for n in range(1, lines + 1, step) if lines - n + 1 >= step or n == 1]
    ends = [n - 1 for n in starts[1:]] + [lines]
    return {
        "title": "Матеріал заняття",
        "description": "Короткий опис матеріалу.",
        "segments": [
            {
                "start_line": start,
                "end_line": end,
                "title": f"Частина {number}",
                "description": "Про що ця частина.",
                "main_concepts": ["список"],
                "secondary_concepts": [],
            }
            for number, (start, end) in enumerate(zip(starts, ends, strict=True), 1)
        ],
    }


def _slides_map(user: str) -> dict[str, Any]:
    slides = int(_between(user, "n_slides"))
    middle = max(1, slides // 2)
    parts = [(1, middle)] + ([(middle + 1, slides)] if slides > middle else [])
    return {
        "title": "Презентація заняття",
        "description": "Короткий опис презентації.",
        "segments": [
            {
                "start_slide": start,
                "end_slide": end,
                "title": f"Слайди {start}-{end}",
                "description": "Про що ці слайди.",
                "main_concepts": ["список"],
                "secondary_concepts": [],
            }
            for start, end in parts
        ],
    }


def _answer(stage: str, user: str) -> str:
    match stage:
        case "slide_vision":
            return "Слайд із заголовком і трьома пунктами про роботу зі списками."
        case "criteria_evaluation":
            body = _verdicts(user)
        case "review_explanation":
            body = _explanation(user)
        case "safety":
            body = {
                "source": "stage2",
                "is_safe": True,
                "violations": [],
                "confidence": 0.99,
                "reasoning": "An ordinary homework.",
            }
        case "attempt_classifier":
            body = {"verdict": "match", "confidence": 0.95, "reason": "It is the task."}
        case "key_explanation":
            body = _key_explanations(user)
        case "slides_mapping":
            body = _slides_map(user)
        case "text_mapping":
            body = _text_map(user)
        case _:
            body = {}
    return json.dumps(body, ensure_ascii=False)


async def _serve(system: str, user: str, has_image: bool) -> tuple[str, int, int]:
    """Wait as the stage's model would; the answer and its tokens in and out."""
    stage = _stage(system, user, has_image)
    if stage == "unknown":
        stats.unknown.append(user[:300])
    median, tokens_out = STAGES.get(stage, (1.0, 50))
    tokens_in = int((len(system) + len(user)) / CHARS_PER_TOKEN)
    minute = stats.minutes.setdefault(int(time.time() // 60), Counter())
    minute.update(requests=1, tokens_in=tokens_in, tokens_out=tokens_out)
    stats.calls[stage] += 1
    for key in (stage, "all"):
        stats.in_flight[key] += 1
        stats.peak[key] = max(stats.peak[key], stats.in_flight[key])
    try:
        await asyncio.sleep(median * random.lognormvariate(0, JITTER) / stats.scale)
    finally:
        for key in (stage, "all"):
            stats.in_flight[key] -= 1
    return _answer(stage, user), tokens_in, tokens_out


def _split(messages: list[dict[str, Any]]) -> tuple[str, str, bool]:
    """The system text, the user text, and whether an image came with it."""
    texts = {"system": "", "user": ""}
    has_image = False
    for message in messages:
        content = message["content"]
        parts = [{"text": content}] if isinstance(content, str) else content
        for part in parts:
            has_image = has_image or "image" in part or part.get("type") == "image_url"
            texts[message["role"]] += part.get("text", "")
    return texts["system"], texts["user"], has_image


async def _openai(request: web.Request) -> web.Response:
    body = await request.json()
    answer, tokens_in, tokens_out = await _serve(*_split(body["messages"]))
    message = {"role": "assistant", "content": answer}
    return web.json_response(
        {
            "id": "stand",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": body["model"],
            "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": tokens_in,
                "completion_tokens": tokens_out,
                "total_tokens": tokens_in + tokens_out,
            },
        }
    )


async def _dashscope(request: web.Request) -> web.Response:
    body = await request.json()
    answer, tokens_in, tokens_out = await _serve(*_split(body["input"]["messages"]))
    return web.json_response(
        {
            "request_id": "stand",
            "output": {"text": answer, "finish_reason": "stop"},
            "usage": {
                "input_tokens": tokens_in,
                "output_tokens": tokens_out,
                "total_tokens": tokens_in + tokens_out,
            },
        }
    )


async def _control(request: web.Request) -> web.Response:
    stats.scale = float((await request.json())["scale"])
    return web.json_response({"scale": stats.scale})


async def _stats(_: web.Request) -> web.Response:
    return web.json_response(
        {
            "scale": stats.scale,
            "in_flight": stats.in_flight,
            "peak": stats.peak,
            "calls": stats.calls,
            "minutes": stats.minutes,
            "unknown": stats.unknown[:5],
        }
    )


async def _reset(_: web.Request) -> web.Response:
    in_flight = stats.in_flight
    stats.reset()
    stats.in_flight = in_flight
    return web.json_response({})


def main() -> None:
    app = web.Application(client_max_size=2**27)
    app.router.add_post("/v1/chat/completions", _openai)
    group = "/api/v1/services/aigc"
    app.router.add_post(f"{group}/text-generation/generation", _dashscope)
    app.router.add_post(f"{group}/multimodal-generation/generation", _dashscope)
    app.router.add_post("/control", _control)
    app.router.add_get("/stats", _stats)
    app.router.add_post("/stats/reset", _reset)
    web.run_app(app, port=8080, access_log=None)


if __name__ == "__main__":
    main()
