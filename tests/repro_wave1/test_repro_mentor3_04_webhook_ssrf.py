"""Mentor zone 3 No. 4: ``validate_webhook_url`` lets local targets through.

The finding names ``homework/webhook.py:178`` (the re-validation before
delivery); the check itself is ``api/url_validation.py``. Three shapes:

* ``0.0.0.0`` and IPv4-mapped IPv6 ``::ffff:127.0.0.1`` are not in
  ``_BLOCKED_NETWORKS`` and pass;
* a host that resolves to a public address at validation time and to a
  private one at connect time passes -- the validator returns the URL, not
  the address it checked, so httpx resolves again.

Each accepted URL is then POSTed by httpx, the client ``deliver_webhook``
uses, and must land on a server listening on this machine's loopback.
"""

from __future__ import annotations

import socket
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, ClassVar

import httpx
import pytest
from fastapi import HTTPException

from course_supporter.api.url_validation import validate_webhook_url


class _Recorder(BaseHTTPRequestHandler):
    hits: ClassVar[list[str]] = []

    def do_POST(self) -> None:
        type(self).hits.append(self.path)
        self.send_response(204)
        self.end_headers()

    def log_message(self, *_: Any) -> None:
        pass


@pytest.fixture()
def local_server() -> Iterator[int]:
    _Recorder.hits = []
    server = HTTPServer(("127.0.0.1", 0), _Recorder)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1]
    server.shutdown()


async def test_repro_mentor3_04_positive_control() -> None:
    with pytest.raises(HTTPException):
        await validate_webhook_url("http://127.0.0.1:8080/hook")


# A URL host under test, not a bind address.
@pytest.mark.parametrize("host", ["0.0.0.0", "[::ffff:127.0.0.1]"])  # noqa: S104
async def test_repro_mentor3_04_unblocked_local_forms(
    host: str, local_server: int
) -> None:
    url = f"http://{host}:{local_server}/hook"
    assert await validate_webhook_url(url) == url  # passed the SSRF check

    async with httpx.AsyncClient(timeout=5) as client:
        resp = await client.post(url, json={"event": "x"})
    print(
        f"\n{url} -> validated, POST status {resp.status_code}, hits={_Recorder.hits}"
    )
    assert _Recorder.hits == ["/hook"]  # the POST reached loopback


async def test_repro_mentor3_04_dns_rebinding(
    local_server: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = socket.getaddrinfo
    answers = iter(["93.184.216.34", "127.0.0.1"])  # public, then loopback
    seen: list[str] = []

    def rebinding(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        # anyio hands the host over IDNA-encoded, as bytes.
        name = host.decode() if isinstance(host, bytes) else host
        if name == "rebind.example":
            ip = next(answers)
            seen.append(ip)
            return real(ip, port, *args, **kwargs)
        return real(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", rebinding)
    url = f"http://rebind.example:{local_server}/hook"
    assert await validate_webhook_url(url) == url

    async with httpx.AsyncClient(timeout=5) as client:
        await client.post(url, json={"event": "x"})
    print(f"\nresolutions={seen} hits={_Recorder.hits}")
    assert seen == ["93.184.216.34", "127.0.0.1"]  # two separate resolutions
    assert _Recorder.hits == ["/hook"]
