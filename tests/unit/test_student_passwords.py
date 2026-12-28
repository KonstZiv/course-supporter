"""Tests for student-portal password hashing (Phase 6 T1)."""

from __future__ import annotations

import ast
import asyncio
import threading
from pathlib import Path

import pytest

import course_supporter.api
from course_supporter.auth import student_passwords
from course_supporter.auth.student_passwords import (
    MIN_PASSWORD_LENGTH,
    WeakPasswordError,
    hash_password,
    hash_password_async,
    validate_password_length,
    verify_password,
    verify_password_async,
)


class TestHashVerify:
    def test_hash_then_verify_roundtrip(self) -> None:
        h = hash_password("correct horse battery")
        assert verify_password("correct horse battery", h) is True

    def test_verify_wrong_password_false(self) -> None:
        h = hash_password("correct horse battery")
        assert verify_password("wrong password here", h) is False

    def test_verify_malformed_hash_false(self) -> None:
        """A malformed stored hash maps to False, not an exception."""
        assert verify_password("anything at all", "not-a-real-hash") is False

    def test_hash_is_salted(self) -> None:
        """Two hashes of the same password differ (random salt)."""
        assert hash_password("same password 123") != hash_password("same password 123")

    def test_hash_is_argon2id(self) -> None:
        """Produced hash uses the argon2id variant."""
        assert hash_password("argon2id please").startswith("$argon2id$")


class TestPasswordPolicy:
    def test_min_length_boundary_ok(self) -> None:
        """Exactly MIN_PASSWORD_LENGTH chars is accepted."""
        validate_password_length("x" * MIN_PASSWORD_LENGTH)  # no raise

    def test_below_min_length_raises(self) -> None:
        with pytest.raises(WeakPasswordError):
            validate_password_length("x" * (MIN_PASSWORD_LENGTH - 1))

    def test_hash_rejects_short_password(self) -> None:
        with pytest.raises(WeakPasswordError):
            hash_password("short")


class TestOffTheEventLoop:
    async def test_the_async_pair_answers_as_the_sync_one(self) -> None:
        h = await hash_password_async("correct horse battery")
        assert h.startswith("$argon2id$")
        assert await verify_password_async("correct horse battery", h) is True
        assert await verify_password_async("wrong password here", h) is False
        assert await verify_password_async("anything", "not-a-real-hash") is False

    async def test_a_short_password_is_refused(self) -> None:
        with pytest.raises(WeakPasswordError):
            await hash_password_async("short")

    async def test_two_hashes_at_a_time(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Eight are asked for, two run, the rest wait for a thread."""
        gate, lock = threading.Event(), threading.Lock()
        running: list[str] = []
        peak = 0

        class Held:
            def hash(self, password: str) -> str:
                nonlocal peak
                with lock:
                    running.append(password)
                    peak = max(peak, len(running))
                assert gate.wait(10)
                with lock:
                    running.remove(password)
                return password

        monkeypatch.setattr(student_passwords, "_hasher", Held())
        asked = [f"long password {n}" for n in range(8)]
        tasks = [asyncio.create_task(hash_password_async(p)) for p in asked]
        try:
            async with asyncio.timeout(10):
                while len(running) < 2:  # noqa: ASYNC110 — set by the threads
                    await asyncio.sleep(0.01)
            await asyncio.sleep(0.1)  # a third thread, if any, would enter here
        finally:
            gate.set()
        assert await asyncio.gather(*tasks) == asked
        assert peak == 2


_API = Path(course_supporter.api.__file__).parent
_BLOCKING = {"hash_password", "verify_password", "PasswordHasher"}


def _blocking_names(source: str) -> set[str]:
    """The synchronous hashers ``source`` names: imported (under any alias) or
    reached through a module."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.alias):
            found.add(node.name)
        elif isinstance(node, ast.Attribute):
            found.add(node.attr)
        elif isinstance(node, ast.Name):
            found.add(node.id)
    return found & _BLOCKING


class TestNoBlockingHashInTheApi:
    """A route awaits the async pair: one synchronous call in a coroutine stops
    the whole API process for the time of a hash."""

    def test_no_module_of_the_api_names_a_synchronous_hasher(self) -> None:
        modules = sorted(_API.rglob("*.py"))
        assert len(modules) > 20
        named = {
            str(path.relative_to(_API)): names
            for path in modules
            if (names := _blocking_names(path.read_text(encoding="utf-8")))
        }
        assert named == {}

    @pytest.mark.parametrize(
        "source",
        [
            "from course_supporter.auth.student_passwords import hash_password",
            "from course_supporter.auth.student_passwords import verify_password as v",
            "student_passwords.hash_password(body.password)",
            "from argon2 import PasswordHasher",
        ],
    )
    def test_the_guard_sees_a_call_put_back(self, source: str) -> None:
        assert _blocking_names(source)
