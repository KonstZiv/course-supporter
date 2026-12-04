"""Shared JSON-output normalization for LLM provider responses.

Some models (notably Gemini in free-text mode) wrap an otherwise valid
JSON object in a markdown ```json ... ``` fence. The ingestion StageRouter
path parses provider output as JSON directly, so an un-stripped fence makes
``model_validate_json`` fail at the leading backtick ("expected value at
line 1 column 1").

A fence may also stand *inside* a valid answer: a string field of the JSON
holding a fenced code example (the explanation's remark on rung 3, task 12b).
Cutting the first fence out of such an answer would throw the JSON away and
keep the example. So the rule is: text that already parses as JSON is
returned as it is; only text that does not is looked into for a fence.

This module is the single home for that normalization (previously duplicated
in ``providers/anthropic.py`` and ``providers/dashscope.py``). Providers call
:func:`strip_markdown_json` on their output when the caller declares it
expects JSON (``LLMRequest.expects_json``), so downstream validators always
receive bare JSON regardless of which provider answered.
"""

from __future__ import annotations

import json
import re

_MD_JSON_RE = re.compile(r"```(?:json)?\s*\n?(.*?)\n?\s*```", re.DOTALL)


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def strip_markdown_json(text: str) -> str:
    """Return ``text`` as JSON: as it is when it already parses, else unfenced.

    ``text`` with surrounding whitespace removed is returned unchanged when it
    already parses as JSON — a fence inside one of its strings is part of the
    answer. Otherwise the inner content of the first ```` ```json ... ``` ````
    (or bare ```` ``` ````) fenced block is returned, prose around it
    dropped; with no fence, the stripped text. Safe to apply unconditionally
    to any JSON-expecting provider output.

    >>> strip_markdown_json('```json\\n{"a": 1}\\n```')
    '{"a": 1}'
    >>> strip_markdown_json('{"a": 1}')
    '{"a": 1}'
    >>> strip_markdown_json('{"todo": "```py\\\\nx = 1\\\\n```"}')
    '{"todo": "```py\\\\nx = 1\\\\n```"}'
    """
    stripped = text.strip()
    if _is_json(stripped):
        return stripped
    match = _MD_JSON_RE.search(stripped)
    return match.group(1).strip() if match else stripped
