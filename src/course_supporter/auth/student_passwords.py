"""Argon2id password hashing for student-portal credentials (Phase 6 T1).

API keys use a fast, unsalted SHA-256 (``auth/keys.py``) — appropriate for
high-entropy random tokens. Student passwords are low-entropy human secrets
and need a slow, salted KDF: argon2id via ``argon2-cffi``. This module is the
single point for hashing and verifying portal passwords plus the length policy
(NIST: length over forced composition).

One hash takes tens of milliseconds of CPU and 64 MiB, so a coroutine never
computes it itself: it awaits :func:`hash_password_async` or
:func:`verify_password_async`, which run the synchronous functions in this
module's own threads (``HASHING_THREADS``). A burst of passwords then waits for
a thread while the event loop serves everybody else. A route ends its read
transaction before it awaits them, so the wait keeps no database connection;
the one exception is ``set_recovery_email`` (``portal_recovery``), which checks
the password under its lock on the credential and keeps its connection.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import Final

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

# Minimum password length (KD17 ratify Q3). Length floor only — no forced
# composition rules, per current NIST guidance.
MIN_PASSWORD_LENGTH = 10

MAX_PASSWORD_LENGTH: Final = 1024
"""The longest password a request may carry, in characters. Every request schema
with a password refers to it, so a longer one is a 422 before any hashing."""

HASHING_THREADS: Final = 2
"""How many passwords one process hashes at a time.

The server has 2 vCPU and runs two API processes, and one argon2id hash already
uses 4 threads of its own: more hashes at once finish no sooner, and each takes
another 64 MiB. The pool is separate from ``asyncio.to_thread``'s, so a long
queue of passwords does not occupy the threads of other work.
"""

# Argon2id with argon2-cffi defaults (id type, sensible time/memory cost).
_hasher = PasswordHasher()

_executor = ThreadPoolExecutor(
    max_workers=HASHING_THREADS, thread_name_prefix="password-hash"
)


class WeakPasswordError(ValueError):
    """Raised when a password fails the minimum-length policy."""


def validate_password_length(password: str) -> None:
    """Raise :class:`WeakPasswordError` if the password is too short."""
    if len(password) < MIN_PASSWORD_LENGTH:
        msg = f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
        raise WeakPasswordError(msg)


def hash_password(password: str) -> str:
    """Validate length, then return an argon2id hash.

    Blocks the calling thread: a coroutine uses :func:`hash_password_async`.

    Raises:
        WeakPasswordError: if the password is shorter than
            ``MIN_PASSWORD_LENGTH``.
    """
    validate_password_length(password)
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    """Return ``True`` iff ``password`` matches ``password_hash``.

    Never raises on a wrong password or a malformed stored hash — both map to
    ``False`` so callers branch on a plain boolean. Blocks the calling thread:
    a coroutine uses :func:`verify_password_async`.
    """
    try:
        return _hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


async def hash_password_async(password: str) -> str:
    """:func:`hash_password` in a hashing thread, off the event loop.

    A too-short password is refused at once, without waiting for a thread.

    Raises:
        WeakPasswordError: as :func:`hash_password`.
    """
    validate_password_length(password)
    return await asyncio.get_running_loop().run_in_executor(
        _executor, hash_password, password
    )


async def verify_password_async(password: str, password_hash: str) -> bool:
    """:func:`verify_password` in a hashing thread, off the event loop."""
    return await asyncio.get_running_loop().run_in_executor(
        _executor, verify_password, password, password_hash
    )
