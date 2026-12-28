"""Catalog store: SQLite-backed metadata + content-addressed blobs
and artifacts on the filesystem.

One ``state.db`` under ``<state_dir>`` holds every catalog entry;
blobs land at ``<state_dir>/blobs/<content_sha256>/blob`` and the
tar.gz-unpacked netboot artifacts at
``<state_dir>/artifacts/<content_sha256>/{vmlinuz,initrd,manifest.json}``.

Both paths are content-addressed: the same bytes served under
different catalog names share on-disk storage, and an entry's blob
URL (``/b/<sha>/<name>``) never changes across renames as long as the
content is stable. Pixie is an operator-curated library, not a
URL->bytes cache: a name in the catalog is a stable label for a
particular content_sha256, not a memoisation of an origin URL.
"""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Literal

from pixie._db import WRITE_LOCK, connect
from pixie._util import now_iso
from pixie.catalog._schema import CatalogEntry

# SQLite schema, applied as ``CREATE TABLE IF NOT EXISTS`` when the
# store is constructed. Catalog rows are metadata pointers to blobs
# on disk, so a lost state.db costs a reimport, not the bytes.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS catalog_entries (
    name           TEXT PRIMARY KEY,
    src            TEXT NOT NULL,
    format         TEXT NOT NULL,
    arch           TEXT NOT NULL DEFAULT '',
    description    TEXT NOT NULL DEFAULT '',
    netboot_src    TEXT NOT NULL DEFAULT '',
    content_sha256 TEXT NOT NULL DEFAULT '',
    size_bytes     INTEGER NOT NULL DEFAULT 0,
    fetched_at     TEXT NOT NULL DEFAULT '',
    added_at       TEXT NOT NULL,
    extra_json     TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_catalog_entries_src ON catalog_entries(src);
CREATE INDEX IF NOT EXISTS idx_catalog_entries_content_sha
    ON catalog_entries(content_sha256);
"""


class CatalogStore:
    """Thin repository over ``state.db`` for catalog rows.

    Blob + artifact storage on the filesystem is siblings of the DB
    (``<state_dir>/{blobs,artifacts}/``); the store owns their
    directory-shape but does NOT own the fetch pipeline that fills
    them -- that lives in :mod:`pixie.catalog._fetcher`.
    """

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(state_dir).resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "state.db"
        self.blobs_dir = self.state_dir / "blobs"
        self.artifacts_dir = self.state_dir / "artifacts"
        self.blobs_dir.mkdir(exist_ok=True)
        self.artifacts_dir.mkdir(exist_ok=True)
        self._ensure_schema()

    # ---------- schema init ---------------------------------------

    def _ensure_schema(self) -> None:
        with connect(self.db_path) as conn:
            conn.executescript(_SCHEMA)

    # ---------- entry CRUD ----------------------------------------

    def list_entries(self) -> list[CatalogEntry]:
        with connect(self.db_path) as conn:
            rows = conn.execute("SELECT * FROM catalog_entries ORDER BY LOWER(name)").fetchall()
        return [_row_to_entry(r) for r in rows]

    def get_entry(self, name: str) -> CatalogEntry | None:
        with connect(self.db_path) as conn:
            row = conn.execute("SELECT * FROM catalog_entries WHERE name = ?", (name,)).fetchone()
        return _row_to_entry(row) if row else None

    def get_entry_by_src(self, src: str) -> CatalogEntry | None:
        """Look up an entry by its ``src`` URL. This is the pairing key
        for ``netboot_src`` cross-reference: pixie resolves a
        disk-image entry's netboot bundle by matching src, never by
        name."""
        with connect(self.db_path) as conn:
            row = conn.execute("SELECT * FROM catalog_entries WHERE src = ?", (src,)).fetchone()
        return _row_to_entry(row) if row else None

    def upsert(self, entry: CatalogEntry) -> None:
        """Insert or update an entry by name. Uses INSERT OR REPLACE so
        editing an entry doesn't leave orphan rows; a full row write
        is cheap at catalog sizes."""
        with WRITE_LOCK, connect(self.db_path) as conn:
            _write_row(conn, entry)

    def import_entry(self, entry: CatalogEntry, cleared: list[str] | None = None) -> ImportOutcome:
        """Insert or update an entry read from a catalog TOML.

        A TOML's ``sha256``, ``size_bytes`` and ``fetched_at`` describe
        bytes on the host that wrote it, so they are never stored. An
        existing row keeps its own fetch fields, which machines bound to
        its sha resolve through, when the TOML row has the same ``src``
        and ``format`` or pins the sha the row already holds. Otherwise
        its bytes no longer match the row and the row becomes unfetched
        (``"reset"``), and the sha it held, if any, is appended to
        ``cleared``. ``added_at`` is kept for an existing row.

        ``BEGIN IMMEDIATE`` takes SQLite's write lock before the SELECT,
        so a writer in another process cannot change the row between the
        read and the write."""
        with WRITE_LOCK, connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM catalog_entries WHERE name = ?", (entry.name,)
            ).fetchone()
            old = _row_to_entry(row) if row else None
            kept = (
                old
                if old
                and (
                    (old.src, old.format) == (entry.src, entry.format)
                    or (entry.content_sha256 and entry.content_sha256 == old.content_sha256)
                )
                else None
            )
            _write_row(
                conn,
                replace(
                    entry,
                    content_sha256=kept.content_sha256 if kept else "",
                    size_bytes=kept.size_bytes if kept else 0,
                    fetched_at=kept.fetched_at if kept else "",
                    added_at=old.added_at if old else entry.added_at,
                ),
            )
        if old is not None and not kept and old.content_sha256 and cleared is not None:
            cleared.append(old.content_sha256)
        if old is None:
            return "new"
        return "kept" if kept else "reset"

    def delete(self, name: str, cleared: list[str] | None = None) -> bool:
        """Remove an entry by name. Returns True iff a row was removed.
        The sha the row held, if any, is appended to ``cleared``, read
        in the same transaction. Blob + artifact bytes are NOT deleted
        here; they may be shared by other entries with the same
        content_sha256."""
        with WRITE_LOCK, connect(self.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT content_sha256 FROM catalog_entries WHERE name = ?", (name,)
            ).fetchone()
            if row is None:
                return False
            conn.execute("DELETE FROM catalog_entries WHERE name = ?", (name,))
        if row["content_sha256"] and cleared is not None:
            cleared.append(str(row["content_sha256"]))
        return True

    def mark_unfetched(self, name: str) -> None:
        """Reverse of :meth:`mark_fetched`: clear the row's fetched
        fields (content sha, size, timestamp) without deleting the
        row itself. Used by the "delete blob but keep the entry"
        path so a subsequent Fetch re-runs the pipeline instead of
        needing the operator to re-Import the URL."""
        with WRITE_LOCK, connect(self.db_path) as conn:
            conn.execute(
                """
                UPDATE catalog_entries
                SET content_sha256 = '', size_bytes = 0, fetched_at = ''
                WHERE name = ?
                """,
                (name,),
            )

    def mark_fetched(
        self,
        name: str,
        *,
        content_sha256: str,
        size_bytes: int,
        src: str | None = None,
        fmt: str | None = None,
    ) -> bool:
        """Post-fetch update: record content sha + size + timestamp.
        Return False when no row matched: the row was deleted during the
        fetch, or, with ``src`` and ``fmt``, an Import changed its
        ``src`` or ``format``, so the fetched bytes are not the row's."""
        query = (
            "UPDATE catalog_entries SET content_sha256 = ?, size_bytes = ?, fetched_at = ? "
            "WHERE name = ?"
        )
        params: list[object] = [content_sha256, size_bytes, now_iso(), name]
        if src is not None:
            query += " AND src = ?"
            params.append(src)
        if fmt is not None:
            query += " AND format = ?"
            params.append(fmt)
        with WRITE_LOCK, connect(self.db_path) as conn:
            return conn.execute(query, params).rowcount > 0

    # ---------- content-addressed storage paths -------------------

    def blob_path(self, content_sha256: str) -> Path:
        """Where a fetched disk-image blob lives on disk."""
        return self.blobs_dir / content_sha256 / "blob"

    def artifact_dir(self, content_sha256: str) -> Path:
        """Where an unpacked netboot bundle's files live on disk."""
        return self.artifacts_dir / content_sha256

    def artifact_path(self, content_sha256: str, filename: str) -> Path:
        return self.artifact_dir(content_sha256) / filename

    def content_shas_in_use(self) -> set[str]:
        """The union of content_sha256 values referenced by any
        catalog row. Used to compute GC candidates."""
        with connect(self.db_path) as conn:
            rows = conn.execute(
                "SELECT DISTINCT content_sha256 FROM catalog_entries WHERE content_sha256 != ''"
            ).fetchall()
        return {str(r["content_sha256"]) for r in rows}


ImportOutcome = Literal["new", "kept", "reset"]
"""What :meth:`CatalogStore.import_entry` did: added a row, updated a
row and kept its fetch fields, or updated a row and cleared them."""


def _write_row(conn: sqlite3.Connection, entry: CatalogEntry) -> None:
    import json as _json

    conn.execute(
        """
        INSERT OR REPLACE INTO catalog_entries (
            name, src, format, arch, description, netboot_src,
            content_sha256, size_bytes, fetched_at, added_at,
            extra_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            entry.name,
            entry.src,
            entry.format,
            entry.arch,
            entry.description,
            entry.netboot_src,
            entry.content_sha256,
            entry.size_bytes,
            entry.fetched_at,
            entry.added_at,
            _json.dumps(entry.extra),
        ),
    )


def _row_to_entry(row: sqlite3.Row) -> CatalogEntry:
    import json as _json

    try:
        extra = _json.loads(row["extra_json"] or "{}")
        if not isinstance(extra, dict):
            extra = {}
    except _json.JSONDecodeError:
        extra = {}

    return CatalogEntry(
        name=row["name"],
        src=row["src"],
        format=row["format"],
        arch=row["arch"],
        description=row["description"],
        netboot_src=row["netboot_src"],
        content_sha256=row["content_sha256"],
        size_bytes=row["size_bytes"] or 0,
        fetched_at=row["fetched_at"],
        added_at=row["added_at"],
        extra=extra,
    )
