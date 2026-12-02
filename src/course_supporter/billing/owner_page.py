"""The owner's summary as ONE self-contained HTML file (Б-2 02.12, step 1).

The platform's owner opens it on their own computer: it is saved from the output
of ``scripts/billing_admin.py unspent --format html``, so nothing is written on
the server and the site has no entry for it. Pure functions of the figures —
no database, no clock: the caller gives the moment of the report and of the
building.

The page is built from SECTIONS (:class:`Section`): a section's function turns
its figures into a title and a body, :func:`render_page` puts the head and the
sections together. Step 2 (cost, the students' money, earnings by month) adds a
section function and one line in the caller; nothing here is rewritten.

What the file promises (``tests`` lock it): no script, no external style, font,
image or request — every style is inline and the file works opened from a disk;
``noindex``; the tree is nested ``<details>`` (all → a school → an account → its
packages) that open without JavaScript; the text is Ukrainian and plain (a
"batch" is a "package", a "journal movement" is never named); no e-mail of a
student, no id of a payment provider. A student is named only when names were
asked for.
"""

from __future__ import annotations

from dataclasses import dataclass
from html import escape
from typing import TYPE_CHECKING

from course_supporter.billing.kinds import AccountKind

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

    from course_supporter.billing.unspent import (
        AccountRow,
        Figures,
        PackageRow,
        TenantRow,
        UnspentReport,
    )

NBSP = " "

_NO_DECIMALS = frozenset(
    {
        *("BIF", "CLP", "DJF", "GNF", "ISK", "JPY", "KMF", "KRW", "PYG"),
        *("RWF", "UGX", "UYI", "VND", "VUV", "XAF", "XOF", "XPF"),
    }
)
_THREE_DECIMALS = frozenset({"BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"})
"""ISO 4217 currencies whose minor unit is not a hundredth; the others are."""


@dataclass(frozen=True, slots=True)
class Section:
    """One part of the page: ``body`` is HTML the section's own function built
    (every text in it already escaped); ``key`` is its anchor."""

    key: str
    title: str
    body: str


# ── Numbers ────────────────────────────────────────────────────────────


def units_text(value: int) -> str:
    """Units with a no-break space between thousands: ``12 345``."""
    return f"{value:,}".replace(",", NBSP)


def money_text(minor: int, currency: str) -> str:
    """Whole units of the currency, comma before the decimals: ``1 234,50``."""
    digits = 0 if currency in _NO_DECIMALS else 3 if currency in _THREE_DECIMALS else 2
    whole, fraction = divmod(abs(minor), 10**digits)
    text = units_text(whole)
    if digits:
        text += f",{fraction:0{digits}d}"
    return f"-{text}" if minor < 0 else text


def plural(count: int, one: str, few: str, many: str) -> str:
    """The Ukrainian form of a noun after a number: 1 рахунок, 2 рахунки, 5 рахунків."""
    last, tens = count % 10, count % 100
    if last == 1 and tens != 11:
        return one
    if 2 <= last <= 4 and not 12 <= tens <= 14:
        return few
    return many


def _day(moment: datetime) -> str:
    return f"{moment:%Y-%m-%d}"


# ── The page ───────────────────────────────────────────────────────────

_STYLE = """
:root{--bg:#fbfaf7;--ink:#1b2430;--soft:#5b6675;--line:#d9d6cd;--band:#f1eee6;
--accent:#1f3a5f;--tag:#8a4b00;--tag-bg:#fbe9cf}
@media (prefers-color-scheme:dark){:root{--bg:#161a20;--ink:#e8e6e1;--soft:#9ca6b3;
--line:#343b46;--band:#1e242c;--accent:#9db8e0;--tag:#f2c27c;--tag-bg:#3b2d17}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);line-height:1.45;
font:15px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,"Helvetica Neue",Arial,
sans-serif}
main{max-inline-size:96rem;margin-inline:auto;padding:1.25rem 1rem 3rem}
h1{font-size:1.5rem;margin:0 0 .75rem}
h2{font-size:1.2rem;margin:2rem 0 .5rem;color:var(--accent)}
dl.meta{display:grid;grid-template-columns:max-content 1fr;gap:.2rem 1rem;
margin:0 0 1rem}
dl.meta dt{color:var(--soft)}dl.meta dd{margin:0}
.note{background:var(--band);border:1px solid var(--line);border-radius:6px;
padding:.6rem .8rem;margin:.75rem 0}
.note ul{margin:.3rem 0 0;padding-inline-start:1.2rem}
.scroll{overflow-x:auto;border:1px solid var(--line);border-radius:6px}
.grid{min-inline-size:max-content}
.row{display:grid;grid-template-columns:minmax(19rem,2.2fr) repeat(var(--cols),
minmax(6rem,1fr));
column-gap:.75rem;align-items:baseline;padding:.3rem .6rem;
border-block-end:1px solid var(--line)}
.head{background:var(--band);font-weight:600;position:sticky;inset-block-start:0}
.head .num{white-space:normal;vertical-align:bottom}
.head .grp{text-align:start;border-block-end:1px solid var(--line)}
.num{text-align:end;font-variant-numeric:tabular-nums;white-space:nowrap}
summary.row{cursor:pointer;list-style:none}
summary.row::-webkit-details-marker{display:none}
summary.row:hover{background:var(--band)}
summary .name::before{content:"\\25B8";display:inline-block;inline-size:1rem;
color:var(--soft)}
details[open]>summary .name::before{content:"\\25BE"}
.l1>summary .name{padding-inline-start:1rem}
.l2>summary .name{padding-inline-start:2rem}
.pack .name{padding-inline-start:3.25rem;color:var(--soft)}
.total>summary{font-weight:600;background:var(--band)}
.sub{color:var(--soft);font-size:.85em;margin-inline-start:.4rem}
.tag{background:var(--tag-bg);color:var(--tag);border-radius:4px;padding:0 .35rem;
font-size:.8em;margin-inline-start:.4rem}
code{font-size:.85em}
"""


def render_page(
    *,
    title: str,
    meta: Sequence[tuple[str, str]],
    sections: Sequence[Section],
) -> str:
    """The whole file: head, the facts about the report, then the sections."""
    facts = "".join(
        f"<dt>{escape(label)}</dt><dd>{escape(value)}</dd>" for label, value in meta
    )
    parts = "".join(
        f'<section id="{escape(s.key)}"><h2>{escape(s.title)}</h2>{s.body}</section>'
        for s in sections
    )
    return (
        "<!doctype html>\n"
        '<html lang="uk"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="robots" content="noindex,nofollow,noarchive">'
        '<meta name="color-scheme" content="light dark">'
        f"<title>{escape(title)}</title><style>{_STYLE}</style></head><body><main>"
        f'<h1>{escape(title)}</h1><dl class="meta">{facts}</dl>{parts}'
        "</main></body></html>\n"
    )


# ── Section: money under units not yet spent ──────────────────────────


def unspent_meta(
    report: UnspentReport, *, generated_at: datetime, tenant_label: str | None
) -> list[tuple[str, str]]:
    """What the page's head says about this report: the moment, the building, the
    filters, the names, the service students."""
    at = f"{report.at:%Y-%m-%d %H:%M} UTC"
    return [
        ("Стан на момент", at),
        ("Зібрано", f"{generated_at:%Y-%m-%d %H:%M} UTC"),
        ("Школа", tenant_label if tenant_label else "усі школи"),
        (
            "Імена студентів",
            "показано (у видалених студентів їх немає)"
            if report.names
            else "не показано: студента видно лише за ідентифікатором",
        ),
        ("Службові студенти", _service_line(report)),
    ]


def _service_line(report: UnspentReport) -> str:
    if report.include_test_students:
        return "враховано в усіх числах"
    out = report.excluded
    if out.accounts == 0:
        return "не враховано; рахунків службових студентів із залишком немає"
    noun = plural(out.accounts, "рахунок", "рахунки", "рахунків")
    return (
        f"не враховано {units_text(out.accounts)} {noun} службових студентів: "
        f"{_figures_words(out.figures)}"
    )


def _figures_words(figures: Figures) -> str:
    """The units and the money of a row in a sentence (for the head's lines)."""
    parts = [
        f"вільних юнітів {units_text(figures.free_units)}",
        f"у резерві {units_text(figures.reserved_units)}",
        f"утримано {units_text(figures.held_units)}",
        f"подарованих {units_text(figures.gifted_units)}",
    ]
    parts += [
        f"{m.currency} разом {money_text(m.total_minor, m.currency)}"
        for m in figures.money
    ]
    return "; ".join(parts)


_LEGEND = (
    (
        "Вільні юніти",
        "оплачені, ще не витрачені й не згоріли; ними можна платити зараз.",
    ),
    (
        "У резерві поточних перевірок",
        "відкладені під дії, що тривають: списання ще не було.",
    ),
    (
        "Утримано під повернення чи спір",
        "заблоковані, поки платіжна система розглядає повернення або спір.",
    ),
    ("Разом юнітів", "вільні, у резерві й утримані разом."),
    (
        "Подаровані юніти",
        "зараховані адміністратором або з тестової купівлі: грошей за ними немає; "
        "у «Разом юнітів» не входять.",
    ),
    (
        "Гроші сплачено з податком",
        "частка ціни пакета, що припадає на ці юніти (ціна ÷ юніти пакета × юніти), "
        "у валюті оплати; кожне число округлено один раз, тож частини можуть "
        "відрізнятися від суми на одиницю найменшої частки. Валюти не складаються.",
    ),
)

_LEFT_OUT = (
    "Борг автора (різниця — юніти, яких не вистачило) і резерви без пакета "
    "до цих чисел не входять. Пакет, що вже згорів на цей момент, теж: "
    "у нього нічого не залишилось, а його незавершений резерв чи утримання "
    "рахуються лише в поточних залишках рахунку."
)


def _legend() -> str:
    items = "".join(
        f"<li><b>{escape(name)}</b> — {escape(text)}</li>" for name, text in _LEGEND
    )
    return (
        f'<div class="note"><b>Що означають стовпчики</b><ul>{items}</ul>'
        f"<p>{escape(_LEFT_OUT)}</p></div>"
    )


def _currencies(report: UnspentReport) -> list[str]:
    return [m.currency for m in report.totals.money]


def _head(currencies: Sequence[str]) -> str:
    """Two header lines: the groups, then the columns."""
    units = (
        "вільні юніти",
        "у резерві поточних перевірок",
        "утримано під повернення чи спір",
        "разом юнітів",
        "подаровані юніти",
    )
    top = '<div class="row"><span class="name"></span>'
    top += '<span class="grp" style="grid-column:span 5">Юніти</span>'
    sub = '<div class="row"><span class="name">Назва</span>'
    sub += "".join(f'<span class="num">{name}</span>' for name in units)
    for currency in currencies:
        top += (
            '<span class="grp" style="grid-column:span 4">'
            f"Гроші сплачено з податком, {escape(currency)}</span>"
        )
        sub += "".join(
            f'<span class="num">{name}</span>'
            for name in ("вільні", "у резерві", "утримано", "разом")
        )
    return f'<div class="head">{top}</div>{sub}</div></div>'


def _cells(figures: Figures, currencies: Sequence[str]) -> str:
    cells = [
        figures.free_units,
        figures.reserved_units,
        figures.held_units,
        figures.total_units,
        figures.gifted_units,
    ]
    out = "".join(f'<span class="num">{units_text(c)}</span>' for c in cells)
    by_currency = {m.currency: m for m in figures.money}
    for currency in currencies:
        m = by_currency.get(currency)
        values = (
            (m.free_minor, m.reserved_minor, m.held_minor, m.total_minor)
            if m is not None
            else (0, 0, 0, 0)
        )
        out += "".join(
            f'<span class="num">{money_text(v, currency)}</span>' for v in values
        )
    return out


def _package_row(package: PackageRow, currencies: Sequence[str]) -> str:
    kind = "подарунок" if package.gift else "купівля"
    name = (
        f"Пакет від {_day(package.created_at)} ({kind}), діє до "
        f"{_day(package.expires_at)}; у пакеті було "
        f"{units_text(package.units)}, лишилось {units_text(package.remaining)}"
    )
    return (
        f'<div class="row pack"><span class="name">{escape(name)}</span>'
        f"{_cells(package.figures, currencies)}</div>"
    )


def _account_name(row: AccountRow) -> str:
    tags = ""
    if row.closed:
        tags += '<span class="tag">закритий</span>'
    if row.deleted:
        tags += '<span class="tag">видалений</span>'
    if row.kind is AccountKind.AUTHOR:
        label = "Рахунок автора школи"
        ident = f"рахунок {row.account_id}"
    elif row.student_id is None:
        label = "Студент, власника знеособлено"
        ident = f"рахунок {row.account_id}"
    else:
        label = "Студент"
        ident = f"id {row.student_id}"
    if row.display_name:
        label = f"{label} {row.display_name}"
    return f'{escape(label)}<span class="sub">{escape(ident)}</span>{tags}'


def _account(row: AccountRow, currencies: list[str]) -> str:
    packages = "".join(_package_row(p, currencies) for p in row.packages)
    return (
        '<details class="l2"><summary class="row">'
        f'<span class="name">{_account_name(row)}</span>'
        f"{_cells(row.figures, currencies)}</summary>{packages}</details>"
    )


def _tenant(row: TenantRow, currencies: list[str]) -> str:
    if row.tenant_id is None:
        name = "Школа невідома (власників знеособлено)"
        ident = ""
    else:
        name = row.name or "без назви"
        ident = f'<span class="sub">id {escape(str(row.tenant_id))}</span>'
    accounts = "".join(_account(a, currencies) for a in row.accounts)
    return (
        '<details class="l1"><summary class="row">'
        f'<span class="name">{escape(name)}{ident}</span>'
        f"{_cells(row.figures, currencies)}</summary>{accounts}</details>"
    )


def unspent_section(report: UnspentReport) -> Section:
    """The money under units that are paid, not spent and not burned: all → a
    school → an account → its packages, nested ``<details>``."""
    currencies = _currencies(report)
    intro = (
        "<p>Скільки грошей студентів і авторів лежить під юнітами, які оплачені, "
        "ще не витрачені й не згоріли: за них платформа ще винна послугу. "
        "Натисніть на рядок, щоб розгорнути його.</p>"
    )
    if not report.tenants:
        return Section(
            "unspent",
            "Гроші під невитраченими юнітами",
            intro + "<p>На цей момент невитрачених юнітів немає.</p>" + _legend(),
        )
    cols = 5 + 4 * len(currencies)
    tree = "".join(_tenant(t, currencies) for t in report.tenants)
    body = (
        intro
        + _legend()
        + f'<div class="scroll"><div class="grid" style="--cols:{cols}">'
        + _head(currencies)
        + '<details class="total" open><summary class="row">'
        + '<span class="name">Загалом</span>'
        + f"{_cells(report.totals, currencies)}</summary>{tree}</details>"
        + "</div></div>"
    )
    return Section("unspent", "Гроші під невитраченими юнітами", body)
