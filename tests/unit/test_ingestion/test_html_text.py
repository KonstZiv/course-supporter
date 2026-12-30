"""An author's HTML file as text: whole, in order, nothing twice."""

from __future__ import annotations

import pytest
from bs4 import BeautifulSoup

from course_supporter.ingestion.html_text import html_blocks
from course_supporter.ingestion.text import TextProcessor
from course_supporter.models.source import ChunkType


def _texts(html: str) -> list[str]:
    return [block.text for block in html_blocks(html)]


def _before(html: str) -> list[tuple[str, int | None]]:
    """The headings and paragraphs as they were read before the rest was."""
    found = BeautifulSoup(html, "html.parser").find_all(
        ["h1", "h2", "h3", "h4", "h5", "h6", "p"]
    )
    return [
        (text, int(element.name[1]) if element.name != "p" else None)
        for element in found
        if (text := element.get_text(strip=True))
    ]


@pytest.mark.parametrize(
    "html",
    [
        pytest.param(
            "<!DOCTYPE html><html><head><meta charset='utf-8'><title>T</title>"
            "<style>p {color: red}</style></head><body>\n<h1> Цикли </h1>\n"
            "<div class='x'>\n  <p>Перший\n     рядок,  два пробіли.</p>\n"
            "  <h3>AT&amp;T &lt;b&gt; &#8212; &copy;</h3><p>\u00a0край&nbsp;</p>\n"
            "</div><p></p><p>  </p><p>останній</p></body></html>",
            id="page",
        ),
        pytest.param("<h2>Без тіла</h2><p>a\n\n\tb</p>", id="fragment"),
    ],
)
def test_headings_and_paragraphs_alone_read_as_before(html: str) -> None:
    assert [tuple(block) for block in html_blocks(html)] == _before(html)


@pytest.mark.parametrize(
    ("html", "texts"),
    [
        pytest.param(
            "<p>Напишіть <b>функцію</b> <code>while</code>.</p>",
            ["Напишіть функцію while."],
            id="no-glue-and-no-space-before-the-dot",
        ),
        pytest.param(
            "<p>\n  один<i> два </i>\n  три&nbsp; <b>ч</b>отири\n</p>",
            ["один два три\u00a0 чотири"],
            id="spaces-as-a-browser-shows-them",
        ),
        pytest.param("<p>a<br>b <br/> c</p>", ["a\nb\nc"], id="line-break"),
        pytest.param("<p>a<!-- x --> b</p>", ["a b"], id="comment"),
        pytest.param(
            "<ul><li>раз</li><li>два <b>з</b>\n половиною</li></ul>",
            ["- раз\n- два з половиною"],
            id="list",
        ),
        pytest.param(
            "<ol><li>a<ul><li>b</li><li><p>c</p></li></ul></li><li>d</li></ol>",
            ["- a\n  - b\n  - c\n- d"],
            id="list-in-a-list",
        ),
        pytest.param(
            "<ul><li><p>a</p><pre>if x:\n    y</pre></li><li>b<ul><li>c</li></ul>"
            "d</li></ul>",
            ["- a\n  if x:\n      y\n- b\n  - c\n  d"],
            id="an-item-of-several-lines",
        ),
        pytest.param(
            "<table><caption>Ціни</caption><thead><tr><th>Місто<th>Ціна</thead>"
            "<tr><td>Київ</td><td> <b>1</b> 000 </td></tr>"
            "<tr><td></td><td>&nbsp;</td></tr></table>",
            ["Ціни\nМісто | Ціна\nКиїв | 1 000"],
            id="table",
        ),
        pytest.param(
            "<table><tr><td>a<td><table><tr><td>b<td>c</table><td>"
            "<ul><li>d<li>e</ul></table>",
            ["a | b | c | - d\n- e"],
            id="table-and-list-in-a-table",
        ),
        pytest.param(
            "<p>Код:</p><pre>\n<code>  <b>if</b> x:\n      y  =  1\n</code></pre>",
            ["Код:", "  if x:\n      y  =  1"],
            id="pre-as-it-is",
        ),
        pytest.param(
            "<pre><div>a</div><div>  b</div>c<br>d<ul><li>e</li></ul></pre>",
            ["a\n  b\nc\nd\ne"],
            id="pre-is-one-block",
        ),
        pytest.param(
            "до<h1>З</h1><div>у div <i>далі</i><p>абзац</p>після</div>кінець",
            ["до", "З", "у div далі", "абзац", "після", "кінець"],
            id="bare-text-in-order",
        ),
        pytest.param(
            "<head><title>Вкладка</title><style>s</style></head><body><p>a</p>"
            "<script>x()</script><style>s</style><template><p>t</p></template></body>",
            ["a"],
            id="what-is-not-text",
        ),
        pytest.param(
            "<head><title>T</title><body><p>one<p>two<ul><li>x<li>y</ul>",
            ["one", "two", "- x\n- y"],
            id="omitted-end-tags",
        ),
        pytest.param("<p>" * 5000 + "a", ["a"], id="deep"),
    ],
)
def test_the_whole_text_once(html: str, texts: list[str]) -> None:
    assert _texts(html) == texts


def test_a_paragraph_inside_a_heading_is_the_heading() -> None:
    html = "<h2><p>Цикли</p></h2><p>a</p><p>b<h3>c</h3>d"
    assert [tuple(block) for block in html_blocks(html)] == [
        ("Цикли", 2),
        ("a", None),
        ("b", None),
        ("c", 3),
        ("d", None),
    ]


def test_a_list_a_table_and_a_pre_are_a_paragraph_each() -> None:
    html = (
        "<h2>З</h2><ul><li>a</li><li>b</li></ul>"
        "<table><tr><td><h3>c</h3></td></tr><tr><td>d</td></tr></table><pre>e\n\nf</pre>"
    )
    chunks = TextProcessor._parse_html_text(html)
    assert [(c.chunk_type, c.text, c.index) for c in chunks] == [
        (ChunkType.HEADING, "З", 0),
        (ChunkType.PARAGRAPH, "- a\n- b", 1),
        (ChunkType.PARAGRAPH, "c\nd", 2),
        (ChunkType.PARAGRAPH, "e\n\nf", 3),
    ]
    assert chunks[0].metadata == {"level": 2}
