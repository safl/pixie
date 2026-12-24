"""pixie._db: the connection helper and the one write lock that every
store sharing state.db takes."""

from __future__ import annotations

import ast
import re
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path

import pytest

from pixie import _db
from pixie.catalog._schema import CatalogEntry
from pixie.catalog._store import CatalogStore
from pixie.events._kinds import CATALOG_IMPORT_OK
from pixie.events._log import EventsLog
from pixie.exports._store import Export, ExportsStore, Overlay, OverlaysStore
from pixie.machines._store import MachinesStore
from pixie.web._settings_store import SettingsStore


def test_connect_commits_a_block_that_succeeds(tmp_path: Path) -> None:
    db = tmp_path / "t.db"
    with _db.connect(db) as conn:
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.execute("INSERT INTO t VALUES ('kept')")

    with _db.connect(db) as conn:
        row = conn.execute("SELECT v FROM t").fetchone()
    assert isinstance(row, sqlite3.Row)
    assert row["v"] == "kept"


def test_connect_discards_a_block_that_raises(tmp_path: Path) -> None:
    db = tmp_path / "t.db"
    with _db.connect(db) as conn:
        conn.execute("CREATE TABLE t (v TEXT)")

    with pytest.raises(RuntimeError), _db.connect(db) as conn:
        conn.execute("INSERT INTO t VALUES ('dropped')")
        raise RuntimeError

    with _db.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0


def test_connect_waits_five_seconds_for_another_writer(tmp_path: Path) -> None:
    with _db.connect(tmp_path / "t.db") as conn:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def _writes(tmp_path: Path) -> dict[str, Callable[[], object]]:
    """One write per store, each against the same state.db."""
    catalog = CatalogStore(tmp_path)
    db = catalog.db_path
    exports, overlays = ExportsStore(db), OverlaysStore(db)
    machines, events, settings = MachinesStore(db), EventsLog(db), SettingsStore(db)
    return {
        "catalog": lambda: catalog.upsert(CatalogEntry(name="a", src="https://e/a", format="img")),
        "exports": lambda: exports.upsert(Export(name="a", content_sha256="a" * 64)),
        "overlays": lambda: overlays.upsert(
            Overlay(alias="a", image_sha="a" * 64, qcow2_path="/q")
        ),
        "machines": lambda: machines.set_name("aa:bb:cc:dd:ee:01", "m1"),
        "events": lambda: events.emit(CATALOG_IMPORT_OK, summary="x"),
        "settings": lambda: settings.set_value("timezone", "UTC"),
    }


@pytest.mark.parametrize(
    "store", ["catalog", "exports", "overlays", "machines", "events", "settings"]
)
def test_every_store_writes_under_the_one_lock(tmp_path: Path, store: str) -> None:
    write = _writes(tmp_path)[store]
    done = threading.Event()

    def run() -> None:
        write()
        done.set()

    with _db.WRITE_LOCK:
        writer = threading.Thread(target=run, daemon=True)
        writer.start()
        assert not done.wait(0.3), f"{store} wrote without taking pixie._db.WRITE_LOCK"
    assert done.wait(5), f"{store} did not write after the lock was released"
    writer.join(5)


_STORE_MODULES = [
    "src/pixie/catalog/_store.py",
    "src/pixie/events/_log.py",
    "src/pixie/exports/_store.py",
    "src/pixie/machines/_store.py",
    "src/pixie/web/_settings_store.py",
]
_WRITE_SQL = re.compile(r"\b(INSERT|UPDATE|DELETE|REPLACE)\b", re.IGNORECASE)


def _unlocked_writes(path: Path) -> list[str]:
    """``func:line`` of each ``with ... connect(...)`` block outside
    ``_ensure_schema`` that runs write SQL without ``WRITE_LOCK``."""
    found = []
    for func in ast.walk(ast.parse(path.read_text())):
        if not isinstance(func, ast.FunctionDef) or func.name == "_ensure_schema":
            continue
        for node in ast.walk(func):
            if not isinstance(node, ast.With):
                continue
            items = [ast.unparse(i.context_expr) for i in node.items]
            if not any(i.startswith("connect(") for i in items) or "WRITE_LOCK" in items:
                continue
            sql = [
                c.value
                for c in ast.walk(node)
                if isinstance(c, ast.Constant) and isinstance(c.value, str)
            ]
            if any(_WRITE_SQL.search(text) for text in sql):
                found.append(f"{func.name}:{node.lineno}")
    return found


@pytest.mark.parametrize("module", _STORE_MODULES)
def test_every_write_block_takes_the_lock(module: str) -> None:
    path = Path(__file__).resolve().parents[1] / module
    assert _unlocked_writes(path) == []
