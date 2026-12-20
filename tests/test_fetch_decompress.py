"""``_decompress_to_tmpfile`` turns every decoder failure into ``FetchError``
and leaves neither a ``decompress-*.raw`` file nor an open descriptor
behind, on success or failure."""

from __future__ import annotations

import errno
import gzip
import lzma
import os
import signal
import subprocess
import tempfile
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from pixie.catalog import _fetcher
from pixie.catalog._fetcher import FetchError, _decompress_to_tmpfile


def _patch_module(monkeypatch: pytest.MonkeyPatch, name: str, **attrs: Any) -> None:
    """Rebind ``_fetcher.<name>`` to a copy of the module with ``attrs``
    replaced, so the real module stays untouched for other code."""
    module = getattr(_fetcher, name)
    monkeypatch.setattr(_fetcher, name, types.SimpleNamespace(**{**vars(module), **attrs}))


@pytest.fixture
def tmp_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    d = tmp_path / "tmp"
    fds: list[int] = []
    real_mkstemp = tempfile.mkstemp

    def recording_mkstemp(*args: object, **kwargs: object) -> tuple[int, str]:
        fd, name = real_mkstemp(*args, **kwargs)  # type: ignore[call-overload]
        fds.append(fd)
        return fd, name

    _patch_module(monkeypatch, "tempfile", mkstemp=recording_mkstemp)
    yield d
    assert list(d.iterdir()) == [], "decompress left a scratch file"
    for fd in fds:
        with pytest.raises(OSError) as exc_info:
            os.fstat(fd)
        assert exc_info.value.errno == errno.EBADF, "decompress leaked its mkstemp descriptor"


@pytest.fixture
def failing_zstd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "zstd"
    fake.write_text("#!/bin/sh\nprintf partial\nexit 1\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")


def test_gzip_success_leaves_no_descriptor(tmp_path: Path, tmp_dir: Path) -> None:
    src = tmp_path / "src.img.gz"
    src.write_bytes(gzip.compress(b"x" * 100_000))
    out, _sha, size = _decompress_to_tmpfile(src, "img.gz", tmp_dir)
    assert size == 100_000
    out.unlink()


def test_corrupt_deflate_stream_raises_fetch_error(tmp_path: Path, tmp_dir: Path) -> None:
    # A valid gzip header followed by a deflate block of the reserved
    # type 3, which zlib reports as zlib.error, not BadGzipFile.
    src = tmp_path / "src.img.gz"
    src.write_bytes(b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\xff" + b"\xff" * 64)
    with pytest.raises(FetchError, match=r"decompress img\.gz failed"):
        _decompress_to_tmpfile(src, "img.gz", tmp_dir)


def test_zstd_failure_removes_the_tmpfile(
    tmp_path: Path, tmp_dir: Path, failing_zstd: None
) -> None:
    src = tmp_path / "src.img.zst"
    src.write_bytes(b"not zstd")
    with pytest.raises(FetchError, match="zstd -d exited 1"):
        _decompress_to_tmpfile(src, "img.zst", tmp_dir)


def test_missing_zstd_removes_the_tmpfile(
    tmp_path: Path, tmp_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("pixie.catalog._fetcher.shutil.which", lambda _name: None)
    src = tmp_path / "src.img.zst"
    src.write_bytes(b"")
    with pytest.raises(FetchError, match="needs the 'zstd' binary"):
        _decompress_to_tmpfile(src, "img.zst", tmp_dir)


def test_unsupported_format_removes_the_tmpfile(tmp_path: Path, tmp_dir: Path) -> None:
    src = tmp_path / "src.img.bz2"
    src.write_bytes(b"")
    with pytest.raises(FetchError, match="unsupported compressed img format"):
        _decompress_to_tmpfile(src, "img.bz2", tmp_dir)


def test_truncated_xz_raises_fetch_error(tmp_path: Path, tmp_dir: Path) -> None:
    src = tmp_path / "src.img.xz"
    src.write_bytes(lzma.compress(os.urandom(100_000))[:-64])
    with pytest.raises(FetchError, match=r"decompress img\.xz failed"):
        _decompress_to_tmpfile(src, "img.xz", tmp_dir)


def test_unusable_tmp_dir_raises_fetch_error(tmp_path: Path) -> None:
    not_a_dir = tmp_path / "file"
    not_a_dir.write_bytes(b"")
    with pytest.raises(FetchError, match=r"decompress img\.gz failed"):
        _decompress_to_tmpfile(tmp_path / "src.img.gz", "img.gz", not_a_dir)


def test_failing_mkstemp_raises_fetch_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_space(*_args: object, **_kwargs: object) -> tuple[int, str]:
        raise OSError(errno.ENOSPC, "No space left on device")

    _patch_module(monkeypatch, "tempfile", mkstemp=no_space)
    with pytest.raises(FetchError, match=r"decompress img\.gz failed"):
        _decompress_to_tmpfile(tmp_path / "src.img.gz", "img.gz", tmp_path / "tmp")


class _Injected(Exception):
    pass


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (_Injected("copy failed"), _Injected),
        (KeyboardInterrupt(), KeyboardInterrupt),
        (OSError(errno.ENOSPC, "No space left on device"), FetchError),
    ],
)
def test_failed_copy_kills_zstd_and_removes_the_tmpfile(
    tmp_path: Path,
    tmp_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    raised: BaseException,
    expected: type[BaseException],
) -> None:
    """The copy raises while zstd still has output to write; zstd must
    end by SIGKILL, not by its own exit after the fake's 30 s sleep."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "zstd"
    fake.write_text("#!/bin/sh\nhead -c 4194304 /dev/zero\nexec sleep 30\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")

    class _FailingHash:
        def update(self, _data: bytes) -> None:
            raise raised

    procs: list[subprocess.Popen[bytes]] = []

    def recording_popen(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        proc: subprocess.Popen[bytes] = subprocess.Popen(*args, **kwargs)
        procs.append(proc)
        return proc

    _patch_module(monkeypatch, "hashlib", sha256=_FailingHash)
    _patch_module(monkeypatch, "subprocess", Popen=recording_popen)
    src = tmp_path / "src.img.zst"
    src.write_bytes(b"")
    with pytest.raises(expected):
        _decompress_to_tmpfile(src, "img.zst", tmp_dir)
    (proc,) = procs
    try:
        assert proc.wait(timeout=5) == -signal.SIGKILL, "zstd was not killed"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
