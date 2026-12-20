"""The live env's status POSTs after a flash: one "done" POST per flash,
retried once, and no failure of the POST turns a written disk into a
failed run."""

from __future__ import annotations

import functools
import http.server
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest

from pixie import disks, flash
from pixie.tui import _app

_MAC = "aa:bb:cc:dd:ee:01"


class _Server(http.server.ThreadingHTTPServer):
    delay: float = 0.0
    # "ok", "fail-first" (500 on the first POST) or "garbage" (no HTTP
    # status line in the reply).
    mode: str = "ok"
    posts: list[str]


class _Handler(http.server.BaseHTTPRequestHandler):
    server: _Server

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        self.server.posts.append(self.rfile.read(length).decode())
        time.sleep(self.server.delay)
        if self.server.mode == "garbage":
            self.wfile.write(b"garbage\r\n\r\n")
            return
        if self.server.mode == "fail-first" and len(self.server.posts) == 1:
            self.send_response(500)
        else:
            self.send_response(204)
        self.end_headers()

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Server]:
    monkeypatch.setattr(_app, "_DONE_POST_RETRY_DELAY", 0.0)
    srv = _Server(("127.0.0.1", 0), _Handler)
    srv.posts = []
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _url(server: _Server) -> str:
    return f"http://127.0.0.1:{server.server_address[1]}"


def _auto_tui(
    server_url: str, monkeypatch: pytest.MonkeyPatch, *, timeout: float = 10.0
) -> tuple[_app.PixieTui, list[str]]:
    tui = _app.PixieTui(server=server_url, mac=_MAC)
    tui._auto_image = "/images/x.img"
    tui._auto_target_disk_serial = "S1"
    tui._auto_format = "img"
    reboots: list[str] = []
    monkeypatch.setattr(
        disks, "list_disks", lambda: [{"path": "/dev/sdz", "serial": "S1", "type": "disk"}]
    )
    monkeypatch.setattr(tui, "_probe_and_plan", lambda image, disk: (object(), []))
    monkeypatch.setattr(flash, "execute_plan", lambda *a, **kw: None)
    monkeypatch.setattr(_app, "_emit_console_marker", lambda *a, **kw: None)
    monkeypatch.setattr(tui, "_do_reboot", lambda: reboots.append("reboot"))
    monkeypatch.setattr(
        _app, "post_pxe_status", functools.partial(_app.post_pxe_status, timeout=timeout)
    )
    return tui, reboots


def test_auto_flash_posts_done_once(server: _Server, monkeypatch: pytest.MonkeyPatch) -> None:
    tui, reboots = _auto_tui(_url(server), monkeypatch)
    assert tui._run_auto() == 0
    assert reboots == ["reboot"]
    assert server.posts == ['{"status": "done"}']


def test_failed_done_post_is_retried_once(server: _Server, monkeypatch: pytest.MonkeyPatch) -> None:
    server.mode = "fail-first"
    tui, _ = _auto_tui(_url(server), monkeypatch)
    tui._post_pxe_done_if_configured()
    assert server.posts == ['{"status": "done"}'] * 2


def test_done_post_is_retried_only_once(server: _Server, monkeypatch: pytest.MonkeyPatch) -> None:
    server.mode = "garbage"
    tui, _ = _auto_tui(_url(server), monkeypatch)
    tui._post_pxe_done_if_configured()
    assert server.posts == ['{"status": "done"}'] * 2


def test_malformed_server_url_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    tui, _ = _auto_tui("http://[::1", monkeypatch)
    sleeps: list[float] = []
    monkeypatch.setattr(_app.time, "sleep", sleeps.append)
    tui._post_pxe_done_if_configured()
    assert sleeps == []


def test_done_post_timeout_does_not_fail_the_flash(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.delay = 1.0
    tui, reboots = _auto_tui(_url(server), monkeypatch, timeout=0.3)
    assert tui._run_auto() == 0
    assert tui._state.post_flash
    assert reboots == ["reboot"]


@pytest.mark.parametrize("server_url", ["http://[::1", "http://a..b"])
def test_malformed_server_url_does_not_fail_the_flash(
    server_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    tui, reboots = _auto_tui(server_url, monkeypatch)
    assert tui._run_auto() == 0
    assert tui._state.post_flash
    assert reboots == ["reboot"]


def test_failure_post_with_a_garbage_reply_does_not_raise(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.mode = "garbage"
    tui, _ = _auto_tui(_url(server), monkeypatch)
    tui._post_auto_failure("x")
    assert server.posts == ['{"status": "failed", "reason": "x"}']


def test_post_pxe_status_read_timeout_is_not_a_urlerror(server: _Server) -> None:
    """A server that accepts the connection and does not answer raises
    TimeoutError, which is not a URLError."""
    server.delay = 1.0
    with pytest.raises(TimeoutError):
        _app.post_pxe_status(_url(server), _MAC, "done", timeout=0.3)
