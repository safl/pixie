"""Stdlib-only helpers shared across pixie modules.

Keep this module import-cheap (no fastapi / jinja pulls) so the CLI +
fetch worker can import it before the web layer boots.
"""

from __future__ import annotations

import urllib.parse
from datetime import UTC, datetime

CHUNK = 64 * 1024  # 64 KiB streaming block for download + tar extract


def now_iso() -> str:
    """UTC ISO-8601 timestamp with second precision + trailing Z. Written
    directly into catalog + event rows without further formatting."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def blob_url(base: str, sha: str, name: str) -> str:
    """URL of the stored blob ``sha`` on pixie's ``/b/`` route under ``base``.

    The route serves by sha only; ``name`` is URL-quoted because nosi
    entry names contain spaces and parentheses, which ``urllib`` rejects
    in a URL path.
    """
    return f"{base.rstrip('/')}/b/{sha}/{urllib.parse.quote(name, safe='')}"
