"""Talk to the models' stub: ``reset <time scale>`` or ``stats``."""

from __future__ import annotations

import json
import sys
from urllib.request import Request, urlopen

STUB = "http://stub-models:8080"


def _call(path: str, body: dict[str, float] | None = None) -> str:
    data = None if body is None else json.dumps(body).encode()
    with urlopen(Request(f"{STUB}{path}", data=data)) as response:  # noqa: S310
        text: str = response.read().decode()
        return text


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["reset", scale]:
            _call("/control", {"scale": float(scale)})
            _call("/stats/reset", {})
        case ["stats"]:
            print(_call("/stats"))
        case _:
            sys.exit(__doc__)
