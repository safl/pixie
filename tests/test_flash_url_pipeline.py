"""flash._flash_url streams a raw or compressed image from HTTP to the
target, and every stage's exit status decides the result.

The target is a regular file, so the suite needs curl, dd, tee,
sha256sum and the decompressors but no block device; the loop-device
runs are in tests/integration/test_flash.py.
"""

from __future__ import annotations

import bz2
import gzip
import hashlib
import http.server
import lzma
import shutil
import subprocess
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import IO, Any

import pytest

from pixie import flash

_RAW = bytes(range(256)) * 16384  # 4 MiB

_WRITERS: dict[str, Callable[..., None]] = {
    "img": flash._flash_url,
    "img.gz": flash._flash_gz_from_url,
    "img.xz": flash._flash_xz_from_url,
    "img.zst": flash._flash_zst_from_url,
    "img.bz2": flash._flash_bz2_from_url,
}


_TOOLS = {"img.gz": "gzip", "img.xz": "xz", "img.zst": "zstd", "img.bz2": "bzip2"}


def _compress(fmt: str, data: bytes) -> bytes:
    if fmt == "img":
        return data
    if shutil.which(_TOOLS[fmt]) is None:
        pytest.skip(f"{_TOOLS[fmt]} binary not installed")
    if fmt == "img.gz":
        return gzip.compress(data)
    if fmt == "img.xz":
        return lzma.compress(data)
    if fmt == "img.bz2":
        return bz2.compress(data)
    return subprocess.run(["zstd", "-q", "-c"], input=data, capture_output=True, check=True).stdout


@pytest.fixture
def served(tmp_path: Path) -> Iterator[tuple[Path, str]]:
    """A directory and the base URL a local HTTP server serves it at."""
    root = tmp_path / "www"
    root.mkdir()

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, directory=str(root), **kwargs)

        def log_message(self, *args: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Quiet)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield root, f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def _publish(served: tuple[Path, str], fmt: str, body: bytes) -> str:
    root, base = served
    (root / f"disk.{fmt}").write_bytes(body)
    return f"{base}/disk.{fmt}"


def _target(tmp_path: Path) -> Path:
    target = tmp_path / "target"
    target.write_bytes(b"\0" * len(_RAW))
    return target


def _no_progress(_event: flash.FlashProgress) -> None:
    pass


@pytest.mark.parametrize("fmt", sorted(_WRITERS))
@pytest.mark.parametrize("progress", [None, _no_progress], ids=["quiet", "progress"])
def test_url_flash_writes_the_image_and_checks_the_fetched_digest(
    tmp_path: Path, served: tuple[Path, str], fmt: str, progress: Any
) -> None:
    body = _compress(fmt, _RAW)
    url = _publish(served, fmt, body)
    target = _target(tmp_path)
    sha = "sha256:" + hashlib.sha256(body).hexdigest()

    _WRITERS[fmt](url, target, progress=progress, expected_sha=sha)

    assert target.read_bytes() == _RAW


@pytest.mark.parametrize("fmt", sorted(_WRITERS))
def test_url_flash_rejects_a_wrong_digest(
    tmp_path: Path, served: tuple[Path, str], fmt: str
) -> None:
    url = _publish(served, fmt, _compress(fmt, _RAW))

    with pytest.raises(flash.FlashIntegrityError):
        _WRITERS[fmt](url, _target(tmp_path), expected_sha="sha256:" + "0" * 64)


@pytest.mark.parametrize("fmt", sorted(_WRITERS))
def test_url_flash_fails_when_the_download_meter_fails(
    tmp_path: Path, served: tuple[Path, str], fmt: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The meter passes every byte through and then exits 1."""

    def failing_meter(
        upstream: IO[bytes], progress: Any, total: int | None
    ) -> tuple[subprocess.Popen[Any], None]:
        proc = subprocess.Popen(["sh", "-c", "cat; exit 1"], stdin=upstream, stdout=subprocess.PIPE)
        return proc, None

    monkeypatch.setattr(flash, "_spawn_download_meter", failing_meter)
    url = _publish(served, fmt, _compress(fmt, _RAW))

    with pytest.raises(flash.FlashError, match="download meter exited 1"):
        _WRITERS[fmt](url, _target(tmp_path), progress=_no_progress)


def test_url_flash_reports_a_decompressor_failure(tmp_path: Path, served: tuple[Path, str]) -> None:
    url = _publish(served, "img.gz", b"not gzip")

    with pytest.raises(flash.FlashError, match="gzip -d exited"):
        flash._flash_gz_from_url(url, _target(tmp_path))


def test_url_flash_reports_a_curl_failure(tmp_path: Path, served: tuple[Path, str]) -> None:
    _, base = served

    with pytest.raises(flash.FlashError, match="curl exited"):
        flash._flash_url(f"{base}/missing.img", _target(tmp_path))


@pytest.mark.parametrize(("fmt", "write_total"), [("img", len(_RAW)), ("img.gz", None)])
def test_url_flash_takes_the_write_total_from_the_layer_size_only_for_a_raw_image(
    tmp_path: Path,
    served: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
    fmt: str,
    write_total: int | None,
) -> None:
    """An oras source reports its layer size; a stand-in returns the
    plain URL with that size so no registry is needed."""
    body = _compress(fmt, _RAW)
    url = _publish(served, fmt, body)
    monkeypatch.setattr(
        flash, "_curl_args_for_source", lambda u: ([*flash._CURL_BASE, u], len(body), None)
    )
    events: list[flash.FlashProgress] = []

    _WRITERS[fmt](url, _target(tmp_path), progress=events.append)

    writing = [e.total_bytes for e in events if e.event == "writing_progress"]
    downloading = [e.total_bytes for e in events if e.event == "downloading_progress"]
    assert writing and set(writing) == {write_total}
    assert downloading and set(downloading) == {len(body)}


@pytest.mark.parametrize("fmt", sorted(_WRITERS))
@pytest.mark.parametrize("progress", [None, _no_progress], ids=["quiet", "progress"])
def test_url_flash_names_dd_when_the_target_fails(
    served: tuple[Path, str], fmt: str, progress: Any
) -> None:
    """Every stage upstream of a failed dd fails too; the error names dd."""
    url = _publish(served, fmt, _compress(fmt, _RAW))

    with pytest.raises(flash.FlashError, match=r"^dd exited \d+ writing "):
        _WRITERS[fmt](url, Path("/dev/full"), progress=progress)


@pytest.mark.parametrize("progress", [None, _no_progress], ids=["quiet", "progress"])
def test_url_flash_stops_the_pipeline_when_a_stage_cannot_start(
    tmp_path: Path, served: tuple[Path, str], progress: Any
) -> None:
    url = _publish(served, "img", _RAW * 4)
    raised: list[BaseException] = []

    def run() -> None:
        try:
            flash._flash_url(
                url, _target(tmp_path), ["no-such-decompressor"], "nope", progress=progress
            )
        except BaseException as exc:
            raised.append(exc)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(20)

    assert not worker.is_alive(), "the pipeline hung after a stage failed to start"
    assert [type(e) for e in raised] == [FileNotFoundError]


@pytest.mark.parametrize("progress", [None, _no_progress], ids=["quiet", "progress"])
def test_url_flash_stops_sha256sum_when_tee_cannot_start(
    tmp_path: Path, served: tuple[Path, str], monkeypatch: pytest.MonkeyPatch, progress: Any
) -> None:
    """``sha256sum`` starts before ``tee``, and ``_flash_url`` never gets
    a handle on it when ``tee`` fails to start."""
    url = _publish(served, "img", _RAW)
    started: list[tuple[str, subprocess.Popen[Any]]] = []
    real_popen = subprocess.Popen

    def popen(args: list[str], *a: Any, **kw: Any) -> subprocess.Popen[Any]:
        if args[0] == "tee":
            raise FileNotFoundError("tee")
        proc = real_popen(args, *a, **kw)
        started.append((args[0], proc))
        return proc

    monkeypatch.setattr(flash.subprocess, "Popen", popen)
    sha = "sha256:" + hashlib.sha256(_RAW).hexdigest()

    with pytest.raises(FileNotFoundError):
        flash._flash_url(url, _target(tmp_path), progress=progress, expected_sha=sha)

    assert "sha256sum" in [name for name, _ in started]
    assert [name for name, proc in started if proc.poll() is None] == []
    assert [name for name, proc in started if proc.stdout and not proc.stdout.closed] == []
