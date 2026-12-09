"""Origins of the resubmission safeguard for the pure tests (task 13b, step 2).

The safeguard keeps an item's earlier "met" only from its ORIGIN — the latest
earlier submission where the model itself said "met" on it — and only while
the blocks of the work the item depends on have not changed since
(``criteria_verdicts._kept_by_safeguard``). The tests written before step 2
gave the earlier row alone; :func:`unchanged_origins` gives each such row as
its own origin, of a work the same as the current one — the case in which the
old rule and the new one agree.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass

from course_supporter.homework.criteria_verdicts import (
    EarlierVerdict,
    SafeguardOrigin,
    SubmittedWork,
)


@dataclass(frozen=True)
class Origin:
    """A row the model itself said "met" on, as ``origin_verdicts`` returns it."""

    submission_id: uuid.UUID
    criteria_layer: str
    criteria_source_id: uuid.UUID
    verdict: str = "met"
    quote: str | None = None
    quote_file: str | None = None
    quote_line_start: int | None = None
    quote_line_end: int | None = None


def origin_of(
    row: EarlierVerdict, then: SubmittedWork, *, quote: str | None = None
) -> SafeguardOrigin:
    """``row`` as an origin whose work was ``then``: its quote placed there.

    ``quote`` — the origin's own quote, when it is not the row's.
    """
    said = row.quote if quote is None else quote
    place = then.find(said) if said is not None else None
    lines = place.lines if place is not None else None
    return SafeguardOrigin(
        verdict=Origin(
            submission_id=row.submission_id,
            criteria_layer=row.criteria_layer,
            criteria_source_id=row.criteria_source_id,
            verdict=row.verdict,
            quote=said,
            quote_file=place.file if place is not None else None,
            quote_line_start=lines[0] if lines is not None else None,
            quote_line_end=lines[1] if lines is not None else None,
        ),
        work=then.blocks,
    )


def unchanged_origins(
    earlier: Mapping[str, EarlierVerdict], work: SubmittedWork
) -> dict[str, SafeguardOrigin]:
    """Each earlier row as its own origin, of a work the same as ``work``."""
    return {item_id: origin_of(row, work) for item_id, row in earlier.items()}


def unreadable(row: EarlierVerdict, then: SubmittedWork) -> SafeguardOrigin:
    """``row``'s origin whose work could not be read."""
    origin = origin_of(row, then)
    return SafeguardOrigin(verdict=origin.verdict, work=None)
