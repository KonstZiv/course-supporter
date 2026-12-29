"""The quote fix of 2026-11-07 leaves two calibrated prompts byte for byte.

The fix of the student's problem 2 — a short whole line is a quote, a "met"
taken back after its quote fell is unconfirmed — is the code's alone: the
evaluation prompt and the explanation prompt were calibrated on live answers,
and the explanation already knows ``quote_not_found``. Their bytes are pinned
here, so a change to either is a decision made on purpose — with a new hash
in this file — and never a side effect.

The explanation prompt v3 (2026-11-13) is pinned beside v2 as it was written:
the stage reads v3 since, v2 stays as the calibrated history it is, and v3's
calibration is the live measurement of v2 against v3 before the merge.

The explanation prompts v4 and v4_with_replies (task 13, explanation side,
2026-11-23) are pinned beside them as written: the text types' two stages
read them since, v3 and v3_with_replies stay as the calibrated history, and
their calibration is the live measurement of v3 against v4.

The evaluation prompts v2 and v2_with_replies (task 13, K4, 2026-11-23) are
pinned beside them as written: the text types' two evaluation stages read
them since — copies of v1 and v1_with_replies with the block of the earlier
attempt — v1 and v1_with_replies stay as the calibrated history, and their
calibration is the live measurement of v1 against v2 on repeated attempts.

The explanation prompts v5 and v5_with_replies (task 12b, the ladder of
hints, 2026-12-03) are pinned beside them as written: the text types' two
explanation stages read them since — v4 and v4_with_replies with the section
on the hint's rung and the example of rung 3 outside the limits
(``test_explanation_prompt_v5.py``) — and v4 and v4_with_replies stay as the
history. v5_with_replies also holds the way ``rule`` of DD-SP-DS (2026-12-03),
merged into the same file (``test_explanation_prompt_v5_with_replies.py``).
Both re-pinned the same day, on purpose: their rungs 2 and 3 sharpened after
the paid measurement of v4 against v5 (before: 075d9e87… and ed665618…).

The explanation prompts v6 and v6_with_replies (task 13b, step 2, 2026-12-07)
are pinned beside them as written: the text types' two explanation stages
read them since — v5 and v5_with_replies with the rule "One cause, one
remark" and the slot of the work's changed blocks
(``test_explanation_prompt_v6.py``) — and v5 and v5_with_replies stay as the
history. Their calibration is a paid measurement of v5 against v6, on the
operator's word, before the merge.

The prompts of M-66 (2026-12-28) — the composition's v5, the explanation's v7
and v8_with_replies, the project's v2 — are pinned beside the ones before them
as written: each is that one with the author's guide in marked regions
(``test_author_guide_prompts.py``). Their calibration is a paid run of its own
after this change; it may move the words of the regions, with new hashes here.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]

_PINNED = {
    "prompts/criteria_evaluation/v1.md": (
        "1067450153909de49254dfcd27d752b27d6753a142d04720149c845eb68d24a0"
    ),
    "prompts/criteria_evaluation/v1_with_replies.md": (
        "5b90a8c0161c3c5806f75923489a768f818db368c51977a32070d5e2d3fe4865"
    ),
    "prompts/criteria_evaluation/v2.md": (
        "0abf6466df31c8d2ac3c6ef356d74bfbb845af72c12010f3935103e9c45e8242"
    ),
    "prompts/criteria_evaluation/v2_with_replies.md": (
        "a60a656f2f21941101f7adeaab3b979d34c197902c00fb92c9d00fdc42dbbb2d"
    ),
    "prompts/review_explanation/v2.md": (
        "315afd0b1e35aa13e9bb133de1702cfa36f6cc05732d04c59a32c6f29a7bf0f3"
    ),
    "prompts/review_explanation/v3.md": (
        "6b1bca3ca00762c5beabe84ca4bc415f16b75630024c8fe6ff76357c362ca435"
    ),
    "prompts/review_explanation/v4.md": (
        "2fde8ef73e2817d12f8d9d171c9bb5a11900713214508e8bf6239e3ed3655113"
    ),
    "prompts/review_explanation/v4_with_replies.md": (
        "d41ff085df498f72dc69345fef7f7dae5cc963c48595d994e5d37bc2111d06db"
    ),
    "prompts/review_explanation/v5.md": (
        "eeacf41f8cbfea35fc66f80f454cf5a6b3f2202b3a7aabbd9c1ce6f997f02c58"
    ),
    "prompts/review_explanation/v5_with_replies.md": (
        "272f60cea00d594dd0291e1dccb641db72f66a3b950538ea46f4b1e285268456"
    ),
    "prompts/review_explanation/v6.md": (
        "39d129b8d6e2292a3fdcd066f5cf63b9c58e06d467e510efc7b5e0bfef45781a"
    ),
    "prompts/review_explanation/v6_with_replies.md": (
        "b11987aa43c9e9415d53d96ac86ac56794bc557f6ebe1c64de6af21ee868f763"
    ),
    "prompts/review_explanation/v7_with_replies.md": (
        "7354da175424f3589830c795d74501868caccbd4a39a55933a886977dc9ef30a"
    ),
    "prompts/review_explanation/v7.md": (
        "dd662c1f9277a1386eaeeabef4a14446c7c1ef3372a1baf509a879ca1e6d3b7d"
    ),
    "prompts/review_explanation/v8_with_replies.md": (
        "07f384ee8612cfe65798d4a4b2355ad1ecabf282a168ff40a940cde1d36dea5b"
    ),
    "prompts/review_explanation_project/v1.md": (
        "c7d933baa239583991e3404be08a1f306bd7cf84b47c5e799a5fc5ab8ea82c3c"
    ),
    "prompts/review_explanation_project/v2.md": (
        "28f8fbc4da23d5e0374b90c617210ab69286efc4c87f4cbca7ff5b452c6d1ba1"
    ),
    "prompts/criteria_decomposition/v5.md": (
        "ab6146a6efe4447d9d1bb784aec53e424e47f4aafbe356ff2febdd157ca7588d"
    ),
}


@pytest.mark.parametrize(("path", "digest"), sorted(_PINNED.items()))
def test_the_prompt_is_byte_for_byte_the_calibrated_one(path: str, digest: str) -> None:
    data = (_REPO_ROOT / path).read_bytes()
    assert hashlib.sha256(data).hexdigest() == digest, path
