"""The owner's summary as ONE self-contained HTML file (Б-2, steps 1 and 2).

The platform's owner opens it on their own computer: it is saved from the output
of ``scripts/billing_admin.py owner-summary`` (or ``unspent``/``earnings
--format html``), so nothing is written on the server and the site has no entry
for it. Pure functions of the figures — no database, no clock: the caller gives
the moments of the report and of the building.

The page is built from SECTIONS (:class:`Section`): a section's function turns
its figures into a title and a body, :func:`render_page` puts the head and the
sections together. Two sections: the money under units not yet spent
(:func:`unspent_section`, step 1) and the cost and the earnings by month
(:func:`earnings_section`, step 2).

Every tree is drawn TWICE, as two tables: the money in one, the units in the
other (the owner's feedback on step 1: on a 1500 px screen some columns hid in
the scroll). A table is nested ``<details>`` rows that open without JavaScript:
step 1 — all → a school → an account → its packages; step 2 — a month → all →
a school → its courses / its students.

What the file promises (``tests`` lock it): no script, no external style, font,
image or request — every style is inline and the file works opened from a disk;
``noindex``; the text is Ukrainian and plain (a "journal movement" is never
named); no e-mail of a student, no id of a payment provider. A student is named
only when names were asked for.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from html import escape
from typing import TYPE_CHECKING

from course_supporter.billing.earnings import EARNINGS_DATING_NOTE, tax_unknown_note
from course_supporter.billing.exchange_rates import minor_exponent, no_rate_note
from course_supporter.billing.kinds import AccountKind
from course_supporter.billing.partner_report import fee_note

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from datetime import date, datetime

    from course_supporter.billing.earnings import (
        EarningsFigures,
        EarningsReport,
        MonthReport,
        SchoolRow,
    )
    from course_supporter.billing.exchange_rates import ExchangeRates
    from course_supporter.billing.unspent import (
        AccountRow,
        Figures,
        PackageRow,
        TenantRow,
        UnspentReport,
    )

NBSP = "\u00a0"
DASH = "—"

_SYMBOLS = {"EUR": "€", "USD": "$"}
_CENT = Decimal("0.01")

_MONTHS = (
    *("Січень", "Лютий", "Березень", "Квітень", "Травень", "Червень"),
    *("Липень", "Серпень", "Вересень", "Жовтень", "Листопад", "Грудень"),
)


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
    text = f"{abs(value):,}".replace(",", NBSP)
    return f"-{text}" if value < 0 else text


def money_text(minor: int, currency: str) -> str:
    """Whole units of the currency, comma before the decimals: ``1 234,50``."""
    digits = minor_exponent(currency)
    whole, fraction = divmod(abs(minor), 10**digits)
    text = units_text(whole)
    if digits:
        text += f",{fraction:0{digits}d}"
    return f"-{text}" if minor < 0 else text


def usd_text(value: Decimal) -> str:
    """Dollars to the cent, half up, the Ukrainian way: ``12,35``."""
    return money_text(int(value.quantize(_CENT, rounding=ROUND_HALF_UP) * 100), "USD")


def symbol(currency: str) -> str:
    """``€`` and ``$``; any other currency by its code."""
    return _SYMBOLS.get(currency, currency)


def plural(count: int, one: str, few: str, many: str) -> str:
    """The Ukrainian form of a noun after a number: 1 рахунок, 2 рахунки, 5 рахунків."""
    last, tens = count % 10, count % 100
    if last == 1 and tens != 11:
        return one
    if 2 <= last <= 4 and not 12 <= tens <= 14:
        return few
    return many


def month_name(month: date) -> str:
    """``Грудень 2026``."""
    return f"{_MONTHS[month.month - 1]} {month.year}"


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
h3{font-size:1rem;margin:1.25rem 0 .4rem}
dl.meta{display:grid;grid-template-columns:max-content 1fr;gap:.2rem 1rem;
margin:0 0 1rem}
dl.meta dt{color:var(--soft)}dl.meta dd{margin:0}
.note{background:var(--band);border:1px solid var(--line);border-radius:6px;
padding:.6rem .8rem;margin:.75rem 0}
.note ul{margin:.3rem 0 0;padding-inline-start:1.2rem}
.scroll{overflow-x:auto;border:1px solid var(--line);border-radius:6px}
.grid{min-inline-size:max-content}
.row{display:grid;grid-template-columns:minmax(19rem,2.2fr) repeat(var(--cols),
minmax(6.5rem,1fr));
column-gap:.75rem;align-items:baseline;padding:.3rem .6rem;
border-block-end:1px solid var(--line)}
.head{background:var(--band);font-weight:600;position:sticky;inset-block-start:0}
.head .num{white-space:normal;vertical-align:bottom}
.num{text-align:end;font-variant-numeric:tabular-nums;white-space:nowrap}
.earn{font-weight:600}
summary.row{cursor:pointer;list-style:none}
summary.row::-webkit-details-marker{display:none}
summary.row:hover{background:var(--band)}
summary .name::before{content:"\\25B8";display:inline-block;inline-size:1rem;
color:var(--soft)}
details[open]>summary .name::before{content:"\\25BE"}
details.lv1>summary .name{padding-inline-start:1rem}
details.lv2>summary .name{padding-inline-start:2rem}
details.lv3>summary .name{padding-inline-start:3rem}
.leaf .name{padding-inline-start:1rem}
.leaf.lv1 .name{padding-inline-start:2rem}
.leaf.lv2 .name{padding-inline-start:3rem}
.leaf.lv3 .name{padding-inline-start:4rem}
.leaf.lv4 .name{padding-inline-start:5rem}
.pack .name,.group>summary .name{color:var(--soft)}
.total>summary{font-weight:600;background:var(--band)}
details.month{margin:.75rem 0;border:1px solid var(--line);border-radius:6px;
padding:.2rem .8rem .6rem}
details.month>summary{cursor:pointer;font-weight:600;font-size:1.05rem;
padding:.4rem 0}
.sub{color:var(--soft);font-size:.85em;margin-inline-start:.4rem;font-weight:400}
.tag{background:var(--tag-bg);color:var(--tag);border-radius:4px;padding:0 .35rem;
font-size:.8em;margin-inline-start:.4rem;white-space:nowrap}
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


# ── A tree as a table ──────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _Row:
    """A row of a tree table: ``name`` and ``cells`` are HTML already escaped;
    a row with children is a ``<details>``, one without — a plain line."""

    name: str
    cells: tuple[str, ...]
    children: tuple[_Row, ...] = ()
    kind: str = ""
    open: bool = False


def _num(text: str, css: str = "num") -> str:
    return f'<span class="{css}">{text}</span>'


def _render(row: _Row, level: int) -> str:
    cells = "".join(row.cells)
    classes = " ".join(c for c in (f"lv{level}", row.kind) if c)
    if not row.children:
        return (
            f'<div class="row leaf {classes}"><span class="name">{row.name}</span>'
            f"{cells}</div>"
        )
    inner = "".join(_render(child, level + 1) for child in row.children)
    opened = " open" if row.open else ""
    return (
        f'<details class="{classes}"{opened}><summary class="row">'
        f'<span class="name">{row.name}</span>{cells}</summary>{inner}</details>'
    )


def _table(caption: str, columns: Sequence[str], root: _Row) -> str:
    """One table: a caption, a head line of the columns, the tree."""
    head = "".join(f'<span class="num">{escape(c)}</span>' for c in columns)
    return (
        f"<h3>{escape(caption)}</h3>"
        f'<div class="scroll"><div class="grid" style="--cols:{len(columns)}">'
        f'<div class="head"><div class="row"><span class="name">Назва</span>'
        f"{head}</div></div>{_render(root, 0)}</div></div>"
    )


def _tag(text: str) -> str:
    return f'<span class="tag">{escape(text)}</span>'


def _ident(text: str) -> str:
    return f'<span class="sub">{escape(text)}</span>'


def _school_name(tenant_id: object, name: str | None) -> str:
    if tenant_id is None:
        return escape("Школа невідома") + _ident(
            "рахунки знеособлено або виклики не ведуть до школи"
        )
    return escape(name or "без назви") + _ident(f"id {tenant_id}")


def _note(title: str, items: Sequence[str], tail: str = "") -> str:
    lis = "".join(f"<li>{escape(item)}</li>" for item in items)
    after = f"<p>{escape(tail)}</p>" if tail else ""
    return f'<div class="note"><b>{escape(title)}</b><ul>{lis}</ul>{after}</div>'


def _legend(entries: Sequence[tuple[str, str]], tail: str = "") -> str:
    items = "".join(
        f"<li><b>{escape(name)}</b> — {escape(text)}</li>" for name, text in entries
    )
    after = f"<p>{escape(tail)}</p>" if tail else ""
    return (
        f'<div class="note"><b>Що означають стовпчики</b><ul>{items}</ul>{after}</div>'
    )


# ── Section: money under units not yet spent (step 1) ──────────────────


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


_UNSPENT_LEGEND = (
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

_UNSPENT_LEFT_OUT = (
    "Борг автора (різниця — юніти, яких не вистачило) і резерви без пакета "
    "до цих чисел не входять. Пакет, що вже згорів на цей момент, теж: "
    "у нього нічого не залишилось, а його незавершений резерв чи утримання "
    "рахуються лише в поточних залишках рахунку."
)

_UNSPENT_UNITS = (
    "Вільні юніти",
    "У резерві поточних перевірок",
    "Утримано під повернення чи спір",
    "Разом юнітів",
    "Подаровані юніти",
)


def _unspent_units(figures: Figures) -> tuple[str, ...]:
    return tuple(
        _num(units_text(v))
        for v in (
            figures.free_units,
            figures.reserved_units,
            figures.held_units,
            figures.total_units,
            figures.gifted_units,
        )
    )


def _unspent_money(figures: Figures, currencies: Sequence[str]) -> tuple[str, ...]:
    by_currency = {m.currency: m for m in figures.money}
    cells: list[str] = []
    for currency in currencies:
        m = by_currency.get(currency)
        values = (
            (m.free_minor, m.reserved_minor, m.held_minor, m.total_minor)
            if m is not None
            else (0, 0, 0, 0)
        )
        cells += [_num(money_text(v, currency)) for v in values]
    return tuple(cells)


def _unspent_money_columns(currencies: Sequence[str]) -> list[str]:
    return [
        f"{name}, {currency}"
        for currency in currencies
        for name in ("Вільні", "У резерві", "Утримано", "Разом")
    ]


def _package_name(package: PackageRow) -> str:
    kind = "подарунок" if package.gift else "купівля"
    return escape(
        f"Пакет від {_day(package.created_at)} ({kind}), діє до "
        f"{_day(package.expires_at)}; у пакеті було "
        f"{units_text(package.units)}, лишилось {units_text(package.remaining)}"
    )


def _account_name(row: AccountRow) -> str:
    tags = ""
    if row.closed:
        tags += _tag("закритий")
    if row.deleted:
        tags += _tag("видалений")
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
    return f"{escape(label)}{_ident(ident)}{tags}"


def _unspent_tree(
    report: UnspentReport, cells: Callable[[Figures], tuple[str, ...]]
) -> _Row:
    """All → a school → an account → its packages, with ``cells`` of each."""

    def account(row: AccountRow) -> _Row:
        packages = tuple(
            _Row(_package_name(p), cells(p.figures), kind="pack") for p in row.packages
        )
        return _Row(_account_name(row), cells(row.figures), packages)

    def school(row: TenantRow) -> _Row:
        return _Row(
            _school_name(row.tenant_id, row.name),
            cells(row.figures),
            tuple(account(a) for a in row.accounts),
        )

    return _Row(
        escape("Загалом"),
        cells(report.totals),
        tuple(school(t) for t in report.tenants),
        kind="total",
        open=True,
    )


def unspent_section(report: UnspentReport) -> Section:
    """The money under units that are paid, not spent and not burned: all → a
    school → an account → its packages, nested ``<details>``; the money and the
    units in two tables."""
    currencies = [m.currency for m in report.totals.money]
    intro = (
        "<p>Скільки грошей студентів і авторів лежить під юнітами, які оплачені, "
        "ще не витрачені й не згоріли: за них платформа ще винна послугу. "
        "Натисніть на рядок, щоб розгорнути його.</p>"
    )
    legend = _legend(_UNSPENT_LEGEND, _UNSPENT_LEFT_OUT)
    title = "Гроші під невитраченими юнітами"
    if not report.tenants:
        return Section(
            "unspent",
            title,
            intro + "<p>На цей момент невитрачених юнітів немає.</p>" + legend,
        )
    body = intro + legend
    if currencies:
        body += _table(
            "Гроші сплачено з податком",
            _unspent_money_columns(currencies),
            _unspent_tree(report, lambda f: _unspent_money(f, currencies)),
        )
    body += _table("Юніти", _UNSPENT_UNITS, _unspent_tree(report, _unspent_units))
    return Section("unspent", title, body)


# ── Section: cost and earnings by month (step 2) ───────────────────────

_EARN_LEGEND = (
    (
        "Вартість зовнішніх сервісів, $",
        "скільки коштували виклики моделей і сервісів за місяць — ті самі долари, "
        "що у звіті витрат (виклики без ціни не входять, їх видно в таблиці юнітів).",
    ),
    (
        "з неї взяла на себе платформа, $",
        "повтори, збої інфраструктури й екран реплік: за це ніхто не платить юнітами.",
    ),
    (
        "Отримано за використані юніти",
        "частка ціни пакета, що припадає на юніти, списані за дії місяця, з "
        "податком, у валюті оплати — з рахунків студентів і рахунку автора; "
        "погашення боргу автора — у місяці погашення, за дією, що лишила борг.",
    ),
    (
        "з них — рахунок автора",
        "та частина, яку заплатив рахунок автора школи (обробка матеріалів, "
        "підготовка завдань, перевірки за правилом оплати).",
    ),
    (
        "Податок і Комісія Creem",
        "частка податку й комісії пакета пропорційно використаним юнітам.",
    ),
    ("Після податку й комісії", "отримано − податок − комісія."),
    (
        "Заробіток до постійних витрат",
        "після податку й комісії мінус вартість зовнішніх сервісів, усе в євро; "
        "сервер, сховище й пошта не входять.",
    ),
    (
        "Згорілі оплачені юніти",
        "гроші під оплаченими юнітами, термін яких минув цього місяця. У "
        "заробіток не входять; до курсу не прив'язуються.",
    ),
    ("Подаровані юніти", "списані з подарованих пакетів: грошей за ними немає."),
)

_EARN_ROWS = (
    "Рядок курсу — усе, що прив'язано до курсу: перевірки його завдань, підготовка "
    "завдань і обробка матеріалів; «Без курсу» — дії, що до курсу не ведуть. "
    "Рядок студента — його перевірки (хто б не платив) і згорілі юніти його "
    "рахунку; обробка й підготовка — лише в рядках курсів і школи, тому "
    "студенти разом не дають рядка школи."
)

_UNITS_COLUMNS = (
    "Використані оплачені юніти",
    "Подаровані юніти",
    "Згорілі оплачені юніти",
    "Виклики без ціни",
    "Партій без даних Creem",
)


def _rate_text(rates: ExchangeRates) -> str:
    base = symbol(rates.base)
    pairs = "; ".join(
        f"1{NBSP}{base} = {str(rate).replace('.', ',')}{NBSP}{symbol(currency)}"
        for currency, rate in sorted(rates.rates.items())
    )
    return pairs or f"лише {rates.base}"


def _rates_note(rates: ExchangeRates) -> str:
    return (
        "Курси валют онлайн не уточнюються: долари переведено в євро за курсом "
        f"{rates.source} на {rates.as_of:%d.%m.%Y} ({_rate_text(rates)}) із "
        "налаштувань; точні суми — у розрахункових документах."
    )


def _earn_currencies(month: MonthReport) -> list[str]:
    return [m.currency for m in month.totals.money]


def _earn_money_columns(currencies: Sequence[str], base: str) -> list[str]:
    columns = ["Вартість зовнішніх сервісів, $", "з неї взяла на себе платформа, $"]
    for currency in currencies:
        columns += [
            f"Отримано за використані юніти, {currency}",
            f"з них — рахунок автора, {currency}",
            f"Податок, {currency}",
            f"Комісія Creem, {currency}",
            f"Після податку й комісії, {currency}",
        ]
    columns.append(
        "Заробіток до постійних витрат (сервер, сховище, пошта не входять), "
        f"{symbol(base)}"
    )
    columns += [
        f"Згорілі оплачені юніти (у заробіток не входять), {currency}"
        for currency in currencies
    ]
    return columns


def _earn_money(
    figures: EarningsFigures, currencies: Sequence[str], base: str
) -> tuple[str, ...]:
    cells = [_num(usd_text(figures.cost_usd)), _num(usd_text(figures.platform_usd))]
    for currency in currencies:
        line = figures.line(currency)
        if line is None:
            cells += [_num(money_text(0, currency))] * 5
            continue
        total = line.total
        fee = DASH if total.fee_minor is None else money_text(total.fee_minor, currency)
        cells += [
            _num(money_text(total.gross_minor, currency)),
            _num(money_text(line.author.gross_minor, currency)),
            _num(money_text(total.tax_minor, currency)),
            _num(fee),
            _num(money_text(total.net_minor, currency)),
        ]
    earned = (
        DASH
        if figures.earnings_minor is None
        else money_text(figures.earnings_minor, base)
    )
    cells.append(_num(earned, "num earn"))
    for currency in currencies:
        line = figures.line(currency)
        burned = None if line is None else line.burned_minor
        if figures.burned_units is None:
            cells.append(_num(DASH))
        else:
            cells.append(_num(money_text(burned or 0, currency)))
    return tuple(cells)


def _earn_units(figures: EarningsFigures) -> tuple[str, ...]:
    burned = DASH if figures.burned_units is None else units_text(figures.burned_units)
    return (
        _num(units_text(figures.paid_units)),
        _num(units_text(figures.gift_units)),
        _num(burned),
        _num(units_text(figures.unknown_calls)),
        _num(units_text(figures.tax_unknown_batches)),
    )


def earnings_marks(figures: EarningsFigures) -> list[str]:
    """What a row's numbers miss: a rate, a tax, a fee's tariff."""
    marks = [no_rate_note(c) for c in figures.no_rate]
    if figures.tax_unknown:
        marks.append(tax_unknown_note(figures.tax_unknown_batches))
    marks += [
        fee_note(provider, line.currency)
        for line in figures.money
        for provider in line.total.fee_unknown
    ]
    return marks


def _earn_tree(
    month: MonthReport,
    cells: Callable[[EarningsFigures], tuple[str, ...]],
    *,
    marks: bool,
) -> _Row:
    """All → a school → its courses / its students, with ``cells`` of each."""
    columns = len(cells(month.totals))
    blank = tuple(_num("") for _ in range(columns))

    def named(text: str, figures: EarningsFigures) -> str:
        tags = "".join(_tag(m) for m in earnings_marks(figures)) if marks else ""
        return text + tags

    def school(row: SchoolRow) -> _Row:
        courses = tuple(
            _Row(
                named(
                    escape(f"Курс «{c.title or 'без назви'}»")
                    + _ident(f"id {c.course_node_id}")
                    if c.course_node_id is not None
                    else escape("Без курсу"),
                    c.figures,
                ),
                cells(c.figures),
            )
            for c in row.courses
        )
        students = tuple(
            _Row(
                named(
                    _student_name(s.student_id, s.display_name, s.deleted), s.figures
                ),
                cells(s.figures),
            )
            for s in row.students
        )
        groups: list[_Row] = []
        if courses:
            groups.append(_Row(escape("За курсами"), blank, courses, kind="group"))
        if students:
            groups.append(_Row(escape("За студентами"), blank, students, kind="group"))
        return _Row(
            named(_school_name(row.tenant_id, row.name), row.figures),
            cells(row.figures),
            tuple(groups),
        )

    return _Row(
        named(escape("Загалом"), month.totals),
        cells(month.totals),
        tuple(school(s) for s in month.schools),
        kind="total",
        open=True,
    )


def _student_name(student_id: object, name: str | None, deleted: bool) -> str:
    if student_id is None:
        return escape("Студент, власника знеособлено")
    label = f"Студент {name}" if name else "Студент"
    tags = _tag("видалений") if deleted else ""
    return escape(label) + _ident(f"id {student_id}") + tags


def _excluded_line(report: EarningsReport, month: MonthReport) -> str:
    if report.include_test_students:
        return "Службові студенти враховано в усіх числах."
    out = month.excluded
    if out.students == 0:
        return "Службові студенти не враховано; цього місяця в них нічого немає."
    noun = plural(
        out.students,
        "службового студента",
        "службових студентів",
        "службових студентів",
    )
    money = "; ".join(
        f"отримано {money_text(m.total.gross_minor, m.currency)} {m.currency}, "
        f"згоріло {money_text(m.burned_minor or 0, m.currency)} {m.currency}"
        for m in out.figures.money
    )
    return (
        f"Не враховано {units_text(out.students)} {noun}: "
        f"{money or 'грошей немає'}; подарованих юнітів "
        f"{units_text(out.figures.gift_units)}. Долари їхніх перевірок "
        f"({usd_text(out.figures.cost_usd)} $) лишаються у вартості школи, як у "
        "звіті витрат: виклики були справжні; гроші з їхніх власних рахунків "
        "до чисел не входять."
    )


def _month_block(report: EarningsReport, month: MonthReport, *, last: bool) -> str:
    base = report.rates.base
    currencies = _earn_currencies(month)
    earned = month.totals.earnings_minor
    headline = escape(month_name(month.month)) + _ident(
        "заробіток до постійних витрат: "
        + (DASH if earned is None else f"{money_text(earned, base)} {symbol(base)}")
    )
    opened = " open" if last else ""
    if not month.schools:
        body = "<p>Цього місяця ні витрат, ні грошей немає.</p>"
    else:
        body = _table(
            "Гроші",
            _earn_money_columns(currencies, base),
            _earn_tree(month, lambda f: _earn_money(f, currencies, base), marks=True),
        ) + _table("Юніти", _UNITS_COLUMNS, _earn_tree(month, _earn_units, marks=False))
    return (
        f'<details class="month"{opened}><summary>{headline}</summary>'
        f"<p>{escape(_excluded_line(report, month))}</p>{body}</details>"
    )


def earnings_meta(
    report: EarningsReport, *, generated_at: datetime, tenant_label: str | None
) -> list[tuple[str, str]]:
    """What the page's head says about the months: which, when built, the
    filters, the names, the rates."""
    first, last = report.months[0].month, report.months[-1].month
    months = f"{first:%Y-%m}" if first == last else f"{first:%Y-%m} — {last:%Y-%m}"
    return [
        ("Місяці (UTC)", months),
        ("Зібрано", f"{generated_at:%Y-%m-%d %H:%M} UTC"),
        ("Школа", tenant_label if tenant_label else "усі школи"),
        (
            "Імена студентів",
            "показано (у видалених студентів їх немає)"
            if report.names
            else "не показано: студента видно лише за ідентифікатором",
        ),
        (
            "Службові студенти",
            "враховано в усіх числах"
            if report.include_test_students
            else "не враховано (рядок під кожним місяцем)",
        ),
        (
            "Курс валют",
            f"{_rate_text(report.rates)} ({report.rates.source}, "
            f"{report.rates.as_of:%d.%m.%Y}; із налаштувань)",
        ),
    ]


def earnings_section(report: EarningsReport) -> Section:
    """The cost and the earnings: months (the last one open) → all → a school →
    its courses / its students, nested ``<details>``; the money and the units
    in two tables per month."""
    notes = [
        _rates_note(report.rates),
        "Податок і комісія Creem — з даних Creem, комісія без них — за тарифом; "
        f"партій без даних Creem: {units_text(report.batches_without_provider_data)}.",
        EARNINGS_DATING_NOTE,
        "Гроші за згорілі оплачені юніти показано окремим стовпчиком і в "
        "заробіток не входять.",
    ]
    intro = (
        "<p>Чи заробляє платформа: скільки коштували зовнішні сервіси, скільки "
        "грошей отримано за використані юніти, скільки з них податок і комісія "
        "Creem, і що лишається до постійних витрат. Місяць — календарний, UTC. "
        "Натисніть на рядок, щоб розгорнути його.</p>"
    )
    months = "".join(
        _month_block(report, month, last=i == len(report.months) - 1)
        for i, month in enumerate(report.months)
    )
    body = intro + _note("Примітки", notes) + _legend(_EARN_LEGEND, _EARN_ROWS) + months
    return Section("earnings", "Собівартість і заробіток", body)
