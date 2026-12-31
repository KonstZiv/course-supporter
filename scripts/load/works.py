"""The homework the crowd sends: four kinds, each work its student's own."""

from __future__ import annotations

import io
from collections.abc import Callable
from typing import NamedTuple

import fitz
from docx import Document

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
PARAGRAPH = (
    "Функція отримує список чисел і повертає новий список із парних.\n"
    "Цикл бере елементи по одному, умова залишає лише потрібні.\n"
    "Якщо список порожній, цикл не виконається жодного разу.\n"
    "Я перевірив три приклади й записав результати в таблицю.\n"
)
CODE = '''
def even_numbers_{n}(numbers: list[int]) -> list[int]:
    """Return the even numbers of the list, attempt {n}."""
    result = []
    for number in numbers:
        if number % 2 == 0:
            result.append(number)
    return result


print(even_numbers_{n}([1, 2, 3, {n}]))
'''


class Work(NamedTuple):
    """A file as a browser sends it."""

    filename: str
    mime: str
    content: bytes


def _words(author: str, paragraphs: int) -> str:
    parts = [f"Частина {n}, робота {author}.\n{PARAGRAPH}" for n in range(paragraphs)]
    return "\n".join(parts)


def _text(author: str) -> Work:
    return Work("homework.txt", "text/plain", _words(author, 30).encode())


def _python(author: str) -> Work:
    source = f"# Робота {author}\n" + "".join(CODE.format(n=n) for n in range(24))
    return Work("homework.py", "text/x-python", source.encode())


def _docx(author: str) -> Work:
    document = Document()
    document.add_heading(f"Робота {author}")
    for line in _words(author, 22).splitlines():
        document.add_paragraph(line)
    table = document.add_table(rows=0, cols=3)
    for n in range(20):
        cells = table.add_row().cells
        cells[0].text, cells[1].text = f"приклад {n}", f"[1, 2, {n}]"
        cells[2].text = "парні числа"
    buffer = io.BytesIO()
    document.save(buffer)
    mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    return Work("homework.docx", mime, buffer.getvalue())


def _pdf(author: str) -> Work:
    document = fitz.open()
    lines = _words(author, 30).splitlines()
    for start in range(0, len(lines), 45):
        page = document.new_page()
        page.insert_font(fontname="body", fontfile=FONT)
        page.insert_text(
            (50, 60), lines[start : start + 45], fontname="body", fontsize=10
        )
    document.subset_fonts()
    return Work("homework.pdf", "application/pdf", document.tobytes(deflate=True))


KINDS: tuple[Callable[[str], Work], ...] = (_text, _python, _docx, _pdf)


def work_of(author: str, number: int) -> Work:
    """The ``number``-th student's work; the kinds go round."""
    return KINDS[number % len(KINDS)](author)
