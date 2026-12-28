"""Queue names shared by the side that enqueues and the worker that serves it.

A module of its own, with no imports, so the mail process can read the name
without loading what the enqueue helpers load (the database, FastAPI).
"""

from __future__ import annotations

from typing import Final

MAIL_QUEUE: Final = "mail"
"""Letters only: ``enqueue.enqueue_email`` puts, ``mail_worker`` serves."""
