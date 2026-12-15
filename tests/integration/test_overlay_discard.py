"""A target's discard reaches the persistent overlay's qcow2.

Drives :meth:`NbdServer.spawn_qcow2` IN-PROCESS against the real
qemu-nbd, the same way the overlay routes do, then writes and discards
through the NBD export with qemu-io as the client. A target's fstrim
on its NBD root arrives as exactly these NBD_CMD_TRIM requests; if
qemu-nbd drops them, the overlay only ever grows and the pixie disk
fills.

Marked ``integration``: needs qemu-nbd, qemu-io and qemu-img (Debian /
Ubuntu ``qemu-utils``), and is skipped when they are not on PATH. No
container and no privileges. ``tmp_path`` must be on a file system
that supports hole punching, or the freed clusters never leave the
qcow2's allocated size.
"""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from pixie.exports._supervisor import NbdServer

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        any(shutil.which(t) is None for t in ("qemu-nbd", "qemu-io", "qemu-img")),
        reason="needs qemu-nbd, qemu-io and qemu-img (qemu-utils)",
    ),
]

_BASE_SIZE = 64 * 1024 * 1024
_WRITE_SIZE = 32 * 1024 * 1024
_DISCARD_SIZE = 24 * 1024 * 1024
_BASE_PATTERN = 0x11
# Clear of the container suite's NBD range (19809 and up) so both can
# run in one session.
_PORT_BASE = 21809


def _allocated(qcow2: Path) -> int:
    """Host bytes the qcow2 occupies. ``-U`` because qemu-nbd holds the
    image lock while the export is up."""
    out = subprocess.run(
        ["qemu-img", "info", "-U", "--output=json", str(qcow2)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return int(json.loads(out)["actual-size"])


def _wait_listening(port: int, timeout: float = 10.0) -> None:
    """``spawn_qcow2`` returns before qemu-nbd is known to accept."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1.0).close()
            return
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.05)


def _qemu_io(port: int, name: str, cmd: str) -> None:
    proc = subprocess.run(
        ["qemu-io", "-f", "raw", f"nbd://127.0.0.1:{port}/{name}", "-c", cmd],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"qemu-io {cmd!r} failed: {proc.stdout}{proc.stderr}"


@pytest.fixture
def nbd() -> Iterator[NbdServer]:
    srv = NbdServer(port_base=_PORT_BASE, bind="127.0.0.1")
    try:
        yield srv
    finally:
        srv.stop()


def test_overlay_discard_frees_qcow2_space(tmp_path: Path, nbd: NbdServer) -> None:
    base = tmp_path / "base.img"
    base.write_bytes(bytes([_BASE_PATTERN]) * _BASE_SIZE)
    qcow2 = tmp_path / "overlay.qcow2"
    NbdServer.create_qcow2(qcow2, base)

    name = "overlay-discard"
    port = nbd.spawn_qcow2(name, qcow2)
    _wait_listening(port)

    _qemu_io(port, name, f"write -P 0xab 0 {_WRITE_SIZE}")
    written = _allocated(qcow2)
    assert written >= _WRITE_SIZE, f"write did not allocate: {written} bytes"

    _qemu_io(port, name, f"discard 0 {_DISCARD_SIZE}")
    trimmed = _allocated(qcow2)
    assert trimmed < written - _DISCARD_SIZE // 2, (
        f"discard did not reach the qcow2: {written} bytes before, {trimmed} after"
    )

    # Data outside the discarded range is unchanged: the rest of the write,
    # and the backing file where nothing was written.
    _qemu_io(port, name, f"read -P 0xab {_DISCARD_SIZE} {_WRITE_SIZE - _DISCARD_SIZE}")
    _qemu_io(port, name, f"read -P {_BASE_PATTERN:#x} {_WRITE_SIZE} {_BASE_SIZE - _WRITE_SIZE}")
