"""Honest project archives, built the way students and authors really pack them.

The lock against refusing too much (operator rule of 19.12 for file checks):
every project here is one a person makes without trying to break anything --
a ``node_modules/`` of thousands of small files, a ``.venv/`` left in, a path
over a hundred characters and eight directories deep, names in Cyrillic and
with spaces (as Finder writes them, decomposed, too), a real small docx made
by python-docx, the ``__MACOSX/`` companions Finder adds, and the same work
packed with its folder and without it. Each must pass the project door.
"""

from __future__ import annotations

import io
import random
import struct
import tarfile
import unicodedata
import zipfile
import zlib


def docx(text: str) -> bytes:
    """A real, small Word document, made the way Word's own library makes it."""
    from docx import Document

    buf = io.BytesIO()
    document = Document()
    document.add_heading("Звіт", level=1)
    document.add_paragraph(text)
    document.save(buf)
    return buf.getvalue()


def screenshot_png(side: int, seed: int) -> bytes:
    """A screenshot as some tools save it: a PNG whose pixels are not compressed.

    Half of each row is busy (noise, as text and icons are to a compressor),
    half is a flat background, and the image data is stored, not deflated --
    so the docx it goes into compresses it only part of the way.
    """
    rng = random.Random(seed)  # noqa: S311 -- reproducible pixels, not a secret
    busy = side * 3 // 2
    rows = b"".join(
        b"\x00" + rng.randbytes(busy) + b"\xf0" * (side * 3 - busy) for _ in range(side)
    )

    def chunk(kind: bytes, body: bytes) -> bytes:
        crc = zlib.crc32(kind + body) & 0xFFFFFFFF
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", crc)

    header = struct.pack(">IIBBBBB", side, side, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows, 0))
        + chunk(b"IEND", b"")
    )


def docx_with_screenshots(text: str, *, count: int = 4, side: int = 1000) -> bytes:
    """A real report with screenshots that unfolds past 10 MB, made by python-docx."""
    from docx import Document
    from docx.shared import Cm

    buf = io.BytesIO()
    document = Document()
    document.add_heading("Звіт", level=1)
    document.add_paragraph(text)
    for i in range(count):
        document.add_paragraph(f"Рисунок {i + 1}")
        document.add_picture(io.BytesIO(screenshot_png(side, seed=i)), width=Cm(15))
    document.save(buf)
    return buf.getvalue()


# A directory path eight levels deep; with the file's name over 100 chars.
DEEP_DIR = "src/course/lessons/week_03/practice/solutions/helpers/internal"
DEEP_FILE = f"{DEEP_DIR}/normalise_student_answers_before_comparing_them.py"
assert DEEP_FILE.count("/") >= 8 and len(DEEP_FILE) > 100

REPORT_DOCX = "docs/Звіт з лабораторної.docx"
NOTES_MD = "docs/нотатки студента.md"


def base_files() -> dict[str, bytes]:
    """The author's project: what a base archive holds, no junk."""
    return {
        "main.py": b"from util import add\n\nprint(add(1, 2))\n",
        "util.py": b"def add(a, b):\n    return a + b\n",
        "README.md": "# Лабораторна 3\n\nЗапуск: `python main.py`\n".encode(),
        "requirements.txt": b"requests==2.32.3\n",
        ".gitignore": b".venv/\nnode_modules/\n",
        "package.json": b'{"name": "lab3", "version": "1.0.0"}\n',
        DEEP_FILE: b"def normalise(answer):\n    return answer.strip().lower()\n",
    }


def student_files() -> dict[str, bytes]:
    """The base with the student's work on top: one change, three new files."""
    files = base_files()
    files["main.py"] = (
        b"from util import add\n\n\ndef main():\n    print(add(2, 3))\n\n\nmain()\n"
    )
    files["tests/test_util.py"] = (
        b"from util import add\n\n\ndef test_add():\n    assert add(2, 2) == 4\n"
    )
    files[NOTES_MD] = "Що зроблено: додав тест і функцію main.\n".encode()
    files[REPORT_DOCX] = docx("Я переписав main.py і додав тест для add.")
    return files


def junk(top: str = "") -> dict[str, bytes]:
    """What really comes along: dependencies, caches, Finder's companions."""
    files: dict[str, bytes] = {}
    for i in range(3000):
        files[f"{top}node_modules/pkg-{i:04d}/index.js"] = (
            f"module.exports = {i};\n".encode()
        )
    for i in range(300):
        files[f"{top}.venv/lib/python3.12/site-packages/mod_{i}/__init__.py"] = (
            b"x = 1\n"
        )
    files[f"{top}.venv/pyvenv.cfg"] = b"home = /usr/bin\n"
    files[f"{top}__pycache__/util.cpython-312.pyc"] = b"\x00\x01\x02"
    files[f"{top}.DS_Store"] = b"\x00\x00\x00\x01Bud1"
    # Finder writes an AppleDouble companion under __MACOSX/ for each file,
    # mirroring the archive's own folders.
    for name in ("main.py", "util.py", REPORT_DOCX):
        parent, _, leaf = f"{top}{name}".rpartition("/")
        prefix = f"{parent}/" if parent else ""
        files[f"__MACOSX/{prefix}._{leaf}"] = b"\x00\x05\x16\x07\x00\x02\x00\x00"
    return files


def wrapped(files: dict[str, bytes], top: str) -> dict[str, bytes]:
    """The same work packed with its folder: every path under ``top/``."""
    return {f"{top}/{path}": content for path, content in files.items()}


def as_finder_names(files: dict[str, bytes]) -> dict[str, bytes]:
    """Names decomposed (NFD), as macOS Finder writes them into a zip."""
    return {unicodedata.normalize("NFD", p): c for p, c in files.items()}


def zip_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


def tar_gz_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()
