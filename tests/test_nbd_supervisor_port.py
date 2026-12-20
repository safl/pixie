"""``NbdServer.port_for`` reports a port only while the export's process
runs: the Images page, the overlays view and ``_refresh_row`` read it to
decide whether an export is serving."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from pixie.catalog._store import CatalogStore
from pixie.events import EventsLog
from pixie.exports._routes import _refresh_row
from pixie.exports._store import Export, ExportsStore
from pixie.exports._supervisor import NbdServer


class _FakeNbdkit:
    """A stand-in for nbdkit that runs until ``stop()`` creates its exit file."""

    def __init__(self, tmp_path: Path) -> None:
        self.exit_file = tmp_path / "fake-nbdkit.exit"
        self.bin = tmp_path / "fake-nbdkit"
        self.bin.write_text(f'#!/bin/sh\nwhile [ ! -e "{self.exit_file}" ]; do sleep 0.05; done\n')
        self.bin.chmod(0o755)

    def stop(self, nbd: NbdServer, name: str) -> None:
        self.exit_file.touch()
        deadline = time.monotonic() + 5
        while nbd.is_running(name) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not nbd.is_running(name)


@pytest.fixture
def blob(tmp_path: Path) -> Path:
    path = tmp_path / "blob"
    path.write_bytes(b"\x00" * 4096)
    return path


@pytest.fixture
def served(tmp_path: Path, blob: Path) -> Iterator[tuple[NbdServer, _FakeNbdkit, int]]:
    fake = _FakeNbdkit(tmp_path)
    nbd = NbdServer(port_base=29809, bind="127.0.0.1", nbdkit_bin=str(fake.bin))
    port = nbd.spawn("exp", blob)
    try:
        yield nbd, fake, port
    finally:
        fake.exit_file.touch()
        nbd.stop()


def test_port_for_is_none_after_the_process_exits(
    served: tuple[NbdServer, _FakeNbdkit, int],
) -> None:
    nbd, fake, port = served
    assert nbd.port_for("exp") == port
    fake.stop(nbd, "exp")
    assert nbd.port_for("exp") is None


def test_port_for_unknown_export_is_none() -> None:
    assert NbdServer().port_for("nope") is None


def _running_row(tmp_path: Path, port: int) -> tuple[ExportsStore, EventsLog]:
    catalog = CatalogStore(tmp_path / "state")
    exports = ExportsStore(catalog.db_path)
    exports.upsert(Export("exp", "a" * 64))
    exports.update_runtime("exp", nbd_port=port, status="running")
    return exports, EventsLog(catalog.db_path)


def _exited_events(log: EventsLog) -> list[dict[str, object]]:
    return [e.details for e in log.list(limit=100) if e.kind == "export.nbdkit.exited"]


def test_refresh_row_records_an_exited_process_once(
    served: tuple[NbdServer, _FakeNbdkit, int], tmp_path: Path
) -> None:
    nbd, fake, port = served
    exports, log = _running_row(tmp_path, port)
    fake.stop(nbd, "exp")

    for _ in range(3):
        row = _refresh_row(exports.get("exp"), nbd, exports, log)
    assert (row.status, row.nbd_port, row.error) == ("error", 0, "nbdkit exited")
    stored = exports.get("exp")
    assert (stored.status, stored.nbd_port) == ("error", 0)
    assert _exited_events(log) == [{"previous_port": port}]


def test_concurrent_refreshes_record_the_exit_once(
    served: tuple[NbdServer, _FakeNbdkit, int], tmp_path: Path
) -> None:
    nbd, fake, port = served
    exports, log = _running_row(tmp_path, port)
    fake.stop(nbd, "exp")
    rows = [exports.get("exp") for _ in range(8)]
    barrier = threading.Barrier(len(rows))

    def refresh(row: Export) -> None:
        barrier.wait()
        _refresh_row(row, nbd, exports, log)

    threads = [threading.Thread(target=refresh, args=(row,)) for row in rows]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(_exited_events(log)) == 1
