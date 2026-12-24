"""SQLite access for the stores that share ``state.db``: catalog,
exports, overlays, machines, events and settings."""

from __future__ import annotations

import contextlib
import sqlite3
import threading
from collections.abc import Generator
from pathlib import Path

WRITE_LOCK = threading.Lock()
"""Held around every write to ``state.db`` except the stores'
``_ensure_schema()``, which ``create_app`` runs before any request
thread exists. SQLite admits one writer
per file at a time, so one lock for the process orders the stores'
writers here rather than in ``busy_timeout``. A block that holds it
runs only SQL on its own connection, so it cannot wait on another
holder."""


@contextlib.contextmanager
def connect(db_path: Path) -> Generator[sqlite3.Connection]:
    """Open ``db_path`` with ``sqlite3.Row`` rows; commit when the block
    succeeds, close in any case. The 5 s timeout, SQLite's
    ``busy_timeout``, makes a write wait for a writer in another process
    instead of failing."""
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()
