"""An author at work while the students study: uploads, one after another.

    python /load/author.py --for 900

Uploads a presentation and two texts, again and again, keeping a few materials
in the queue of the materials' worker, so that it is busy for the whole run.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import random
import time
from pathlib import Path

import httpx
from PIL import Image
from pptx import Presentation
from pptx.util import Inches
from redis.asyncio import Redis
from seed import PARAGRAPH

from course_supporter.config import get_settings

API = "http://app:8000/api/v1"
SLIDES = 30


def _picture() -> io.BytesIO:
    """A picture no compression makes trivial, as a photo on a slide is."""
    noise = Image.effect_noise((900, 600), random.randint(40, 90))  # noqa: S311
    buffer = io.BytesIO()
    noise.convert("RGB").save(buffer, "JPEG", quality=85)
    buffer.seek(0)
    return buffer


def presentation() -> bytes:
    deck = Presentation()
    for number in range(1, SLIDES + 1):
        slide = deck.slides.add_slide(deck.slide_layouts[1])
        slide.shapes.title.text = f"Слайд {number}. Робота зі списками"
        slide.placeholders[1].text = PARAGRAPH * 2
        if number % 3 == 0:
            slide.shapes.add_picture(_picture(), Inches(5), Inches(4), Inches(4))
    buffer = io.BytesIO()
    deck.save(buffer)
    return buffer.getvalue()


async def work(seconds: float) -> None:
    stand = json.loads(Path("/results/stand.json").read_text())
    url = f"{API}/nodes/{stand['spare_node_id']}/documents"
    headers = {"X-API-Key": stand["api_key"]}
    redis = Redis.from_url(get_settings().redis_url)
    deadline = time.time() + seconds
    uploaded = 0
    async with httpx.AsyncClient(headers=headers, timeout=300) as client:
        while time.time() < deadline:
            if await redis.zcard("arq:queue") > 2:
                await asyncio.sleep(2)
                continue
            uploaded += 1
            text = f"Матеріал {uploaded}\n\n{PARAGRAPH * 120}".encode()
            deck = await asyncio.to_thread(presentation)
            for kind, name, content in (
                ("presentation", f"slides-{uploaded}.pptx", deck),
                ("text", f"text-{uploaded}-a.md", text),
                ("text", f"text-{uploaded}-b.md", text + b"\n"),
            ):
                answer = await client.post(
                    url, data={"source_type": kind}, files={"file": (name, content)}
                )
                answer.raise_for_status()
    print(f"author: {uploaded} presentations and {uploaded * 2} texts uploaded")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--for", dest="seconds", type=float, required=True)
    asyncio.run(work(parser.parse_args().seconds))
