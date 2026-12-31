"""A mail server that delivers to nobody.

SMTP on 1025: takes a letter, waits ``MAIL_DELAY_S`` as a real server does, and
keeps the time it arrived with the links in it. HTTP on 8081: ``GET /letters``
gives them back, so the load script can follow a confirm link.
"""

from __future__ import annotations

import asyncio
import email
import email.policy
import os
import re
import time

from aiohttp import web

DELAY_S = float(os.environ.get("MAIL_DELAY_S", "1.0"))
LINK = re.compile(r"https?://[^\s\"'<>]+token=[^\s\"'<>]+")

letters: list[dict[str, object]] = []


def _keep(recipient: str, raw: bytes) -> None:
    message = email.message_from_bytes(raw, policy=email.policy.default)
    body = message.get_body(preferencelist=("plain", "html"))
    links = LINK.findall(body.get_content() if body else "")
    letters.append({"to": recipient, "at": time.time(), "links": links})


async def _talk(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    async def say(line: str) -> None:
        writer.write(f"{line}\r\n".encode())
        await writer.drain()

    recipient = ""
    await say("220 stand")
    while line := await reader.readline():
        command = line.decode(errors="replace").strip()
        verb = command[:4].upper()
        if verb == "RCPT":
            recipient = command.partition("<")[2].partition(">")[0]
        if verb == "DATA":
            await say("354 go on")
            raw = await reader.readuntil(b"\r\n.\r\n")
            await asyncio.sleep(DELAY_S)
            _keep(recipient, raw)
        if verb == "QUIT":
            await say("221 bye")
            break
        await say("250 ok")
    writer.close()


async def _letters(request: web.Request) -> web.Response:
    wanted = request.query.get("to")
    return web.json_response([x for x in letters if wanted in (None, x["to"])])


async def main() -> None:
    app = web.Application()
    app.router.add_get("/letters", _letters)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", 8081).start()  # noqa: S104
    server = await asyncio.start_server(_talk, "0.0.0.0", 1025, limit=2**22)  # noqa: S104
    await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
