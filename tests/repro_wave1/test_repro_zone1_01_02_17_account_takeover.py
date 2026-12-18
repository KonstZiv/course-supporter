"""Zone 1 Nos. 1, 2, 17: one stolen session token takes a student's account.

Through the real API against the local database, with the harness of the
existing portal recovery suite (``tests/integration/test_portal_recovery_routes``):
real committed session, stub tenant, a fake arq that captures the mailed links.
``get_current_student`` is not overridden -- the bearer flow is real.

* No. 1 -- a session token issued before a password change still works after.
* No. 2 -- changing the recovery address needs only the session token: the
  request carries no password, and the old confirmed address hears nothing.
* No. 17 -- a reset link issued before a change of address or password still
  resets the password after it.
* The chain -- from one token: new address -> forgot -> new password -> login.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient

from tests.integration.test_portal_recovery_routes import (
    _auth,
    _FakeArq,
    _login,
    _provision,
    _token,
    _token_from_url,
    client,
    fake_arq,
    seed,
)

__all__ = ["client", "fake_arq", "seed"]

pytestmark = pytest.mark.requires_db

_PASSWORD = "correct horse 10"  # what _provision / _token use
_STUDENT_NEW = "student own new 30"
_AUTHOR_NEW = "author sets this 40"
_ATTACKER_NEW = "attacker owns it 50"


async def _set_and_confirm(
    client: AsyncClient, arq: _FakeArq, token: str, email: str
) -> None:
    arq.clear()
    resp = await client.post(
        "/api/v1/portal/recovery-email", json={"email": email}, headers=_auth(token)
    )
    assert resp.status_code == 200, resp.text
    (mail,) = arq.emails("email_confirm")
    confirm = _token_from_url(mail["context"]["confirm_url"])
    resp = await client.post(
        "/api/v1/portal/recovery-email/confirm", json={"token": confirm}
    )
    assert resp.status_code == 204, resp.text


async def _forgot(
    client: AsyncClient, arq: _FakeArq, tenant_id: uuid.UUID, login: str
) -> str:
    arq.clear()
    resp = await client.post(
        "/api/v1/portal/password/forgot",
        json={"tenant_id": str(tenant_id), "login": login},
    )
    assert resp.status_code == 202, resp.text
    (mail,) = arq.emails("password_reset")
    return _token_from_url(mail["context"]["reset_url"])


async def _me(client: AsyncClient, token: str) -> int:
    return (await client.get("/api/v1/portal/me", headers=_auth(token))).status_code


async def test_repro_zone1_01_session_survives_password_change(
    client: AsyncClient, seed: dict[str, uuid.UUID], fake_arq: _FakeArq
) -> None:
    tenant_id = seed["tenant_id"]
    student_id = await _provision(client, "z1n1")
    stolen = await _token(client, tenant_id, "z1n1")
    assert await _me(client, "not-a-token") == 401  # control: /me checks the bearer
    assert await _me(client, stolen) == 200

    # The student resets the password through the portal ...
    await _set_and_confirm(client, fake_arq, stolen, "z1n1@example.com")
    reset = await _forgot(client, fake_arq, tenant_id, "z1n1")
    resp = await client.post(
        "/api/v1/portal/password/reset", json={"token": reset, "password": _STUDENT_NEW}
    )
    assert resp.status_code == 204
    assert await _login(client, tenant_id, "z1n1", _PASSWORD) == 401  # it did change
    after_reset = await _me(client, stolen)

    # ... and then the author sets yet another one.
    resp = await client.post(
        f"/api/v1/students/{student_id}/password", json={"password": _AUTHOR_NEW}
    )
    assert resp.status_code == 204
    after_author = await _me(client, stolen)

    print(
        f"\nold token on /portal/me: after reset={after_reset}, "
        f"after author={after_author}"
    )
    assert after_reset == 200
    assert after_author == 200


async def test_repro_zone1_02_address_change_needs_only_session(
    client: AsyncClient, seed: dict[str, uuid.UUID], fake_arq: _FakeArq
) -> None:
    tenant_id = seed["tenant_id"]
    await _provision(client, "z1n2")
    token = await _token(client, tenant_id, "z1n2")
    await _set_and_confirm(client, fake_arq, token, "victim2@example.com")

    fake_arq.clear()
    body = {"email": "attacker2@example.com"}  # no current password anywhere
    resp = await client.post(
        "/api/v1/portal/recovery-email", json=body, headers=_auth(token)
    )
    recipients = [c["kwargs"].get("to") for c in fake_arq.calls]
    print(
        f"\nchange with session only -> {resp.status_code}; mail went to {recipients}"
    )
    assert resp.status_code == 200
    assert recipients == ["attacker2@example.com"]  # the old address is told nothing


@pytest.mark.parametrize("change", ["recovery_email", "author_password"])
async def test_repro_zone1_17_reset_link_survives_change(
    change: str,
    client: AsyncClient,
    seed: dict[str, uuid.UUID],
    fake_arq: _FakeArq,
) -> None:
    tenant_id = seed["tenant_id"]
    login = f"z1n17{change[:3]}"
    student_id = await _provision(client, login)
    token = await _token(client, tenant_id, login)
    await _set_and_confirm(client, fake_arq, token, f"{login}-old@example.com")
    old_link = await _forgot(client, fake_arq, tenant_id, login)  # in the old mailbox

    if change == "recovery_email":
        await _set_and_confirm(client, fake_arq, token, f"{login}-new@example.com")
    else:
        resp = await client.post(
            f"/api/v1/students/{student_id}/password", json={"password": _AUTHOR_NEW}
        )
        assert resp.status_code == 204

    resp = await client.post(
        "/api/v1/portal/password/reset",
        json={"token": old_link, "password": _ATTACKER_NEW},
    )
    print(f"\nold reset link after {change}: {resp.status_code}")
    assert resp.status_code == 204
    assert await _login(client, tenant_id, login, _ATTACKER_NEW) == 200


async def test_repro_zone1_01_02_17_chain_from_one_token(
    client: AsyncClient, seed: dict[str, uuid.UUID], fake_arq: _FakeArq
) -> None:
    tenant_id = seed["tenant_id"]
    await _provision(client, "z1chain")
    victim_token = await _token(client, tenant_id, "z1chain")
    await _set_and_confirm(client, fake_arq, victim_token, "victim@example.com")

    # From here on the attacker holds only the copied token.
    stolen = victim_token
    me = (await client.get("/api/v1/portal/me", headers=_auth(stolen))).json()
    await _set_and_confirm(client, fake_arq, stolen, "attacker@example.com")
    link = await _forgot(client, fake_arq, uuid.UUID(me["tenant_id"]), me["login"])
    resp = await client.post(
        "/api/v1/portal/password/reset", json={"token": link, "password": _ATTACKER_NEW}
    )
    assert resp.status_code == 204

    victim_login = await _login(client, tenant_id, "z1chain", _PASSWORD)
    attacker_login = await _login(client, tenant_id, "z1chain", _ATTACKER_NEW)
    final = (await client.get("/api/v1/portal/me", headers=_auth(stolen))).json()
    print(
        f"\nvictim password -> {victim_login}; attacker password -> {attacker_login}; "
        f"recovery address now {final['recovery_email']!r} "
        f"confirmed={final['recovery_email_confirmed']}"
    )
    assert victim_login == 401
    assert attacker_login == 200
    assert final["recovery_email"] == "attacker@example.com"
    assert final["recovery_email_confirmed"] is True
