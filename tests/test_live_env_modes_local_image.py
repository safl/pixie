"""The live-env modes chain test boots the pixie-live-env image built in
the same CI run: the cijoe script repoints the seeded catalog entry at a
local copy of the build, and the workflow hands that copy to the job."""

from __future__ import annotations

import errno
import gzip
import hashlib
import importlib.util
import json
import re
import socket
import sys
import threading
import time
import tomllib
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest

from tests.conftest import TEST_ADMIN_PASSWORD

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "cijoe/scripts/pxe_run_chain_test.py"
BUILD_SCRIPT = ROOT / "cijoe/scripts/live_env_image.py"
WORKFLOW = ROOT / ".github/workflows/cicd.yaml"
CONFIG = ROOT / "cijoe/configs/test-pxe-live-env-modes.toml"

# The sdist ships src/ and tests/ only; these tests need the checkout.
pytestmark = pytest.mark.skipif(not SCRIPT.is_file(), reason="needs the git checkout")


def _load(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def chain() -> ModuleType:
    return _load(SCRIPT)


@pytest.fixture
def build(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """cijoe/scripts/live_env_image.py, which imports its sibling
    media_common; neither stays on sys.path or in sys.modules."""
    monkeypatch.syspath_prepend(str(BUILD_SCRIPT.parent))
    monkeypatch.delitem(sys.modules, "media_common", raising=False)
    return _load(BUILD_SCRIPT)


@pytest.fixture
def pixie_base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """The real pixie app with its bundled catalog seeded, on a socket,
    since the chain script talks to pixie over urllib."""
    import uvicorn

    monkeypatch.setenv("PIXIE_ADMIN_PASSWORD", TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("PIXIE_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("PIXIE_SEED_CATALOG", "1")
    from pixie.web.main import create_app

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(), log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        assert time.monotonic() < deadline, "pixie did not start"
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=10)
    sock.close()


def _build(directory: Path, chain: ModuleType, *, sidecar: str | None = None) -> str:
    """Write a stand-in for the ``make live-env-image`` output and return
    the raw image sha."""
    raw = b"pixie-live-env stand-in disk image\n" * 4096
    sha = hashlib.sha256(raw).hexdigest()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / chain.LIVE_ENV_IMAGE_FILE).write_bytes(gzip.compress(raw))
    (directory / chain.LIVE_ENV_CONTENT_SHA_FILE).write_text(f"{sidecar or sha}\n")
    return sha


def _skip_bundle_fetch(chain: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    """The seeded netboot bundle is an oras ref on ghcr.io; leave it
    unfetched and let the image entry go through the real fetch, but
    only from 127.0.0.1, never from the seeded release URL."""
    bundle = chain.PIXIE_LIVE_ENV_BUNDLE_ENTRY
    fetch, wait = chain._fetch_entry, chain._wait_content_sha

    def fetch_local(base: str, cookie: str, name: str) -> int:
        if name == bundle:
            return 0
        src = _entry(base, name)["src"]
        assert src.startswith("http://127.0.0.1:"), f"{name!r} would fetch {src}"
        return fetch(base, cookie, name)

    monkeypatch.setattr(chain, "_fetch_entry", fetch_local)
    monkeypatch.setattr(
        chain,
        "_wait_content_sha",
        # The script waits up to FETCH_TIMEOUT_ORAS (900 s); a broken fetch
        # should fail the test in seconds.
        lambda b, name, timeout=60: "0" * 64 if name == bundle else wait(b, name, timeout=15),
    )


def _entry(base: str, name: str) -> dict:
    with urllib.request.urlopen(f"{base}/catalog", timeout=5) as resp:
        entries = json.loads(resp.read())["entries"]
    return next(e for e in entries if e["name"] == name)


def _live_env_sha(base: str, chain: ModuleType) -> str:
    req = urllib.request.Request(
        f"{base}/ui/dashboard-live.json",
        headers={"Cookie": chain._login(base, TEST_ADMIN_PASSWORD)},
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read())["live_env_image_sha"]


def test_seed_boots_the_image_in_live_env_image_dir(
    chain: ModuleType, pixie_base: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sha = _build(tmp_path / "disk", chain)
    seeded = _entry(pixie_base, chain.PIXIE_LIVE_ENV_IMAGE_ENTRY)
    _skip_bundle_fetch(chain, monkeypatch)

    rc = chain._seed_live_env_image(
        pixie_base, TEST_ADMIN_PASSWORD, {"live_env_image_dir": str(tmp_path / "disk")}
    )

    assert rc == 0
    entry = _entry(pixie_base, chain.PIXIE_LIVE_ENV_IMAGE_ENTRY)
    assert re.fullmatch(r"http://127\.0\.0\.1:\d+/pixie-live-env-x86_64\.img\.gz", entry["src"])
    assert entry["content_sha256"] == sha
    for key in ("format", "arch", "description", "netboot_src"):
        assert entry[key] == seeded[key], key
    assert _live_env_sha(pixie_base, chain) == sha


def test_seed_fails_when_the_fetched_sha_differs_from_the_sidecar(
    chain: ModuleType, pixie_base: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _build(tmp_path / "disk", chain, sidecar="ab" * 32)
    _skip_bundle_fetch(chain, monkeypatch)

    rc = chain._seed_live_env_image(
        pixie_base, TEST_ADMIN_PASSWORD, {"live_env_image_dir": str(tmp_path / "disk")}
    )

    assert rc == errno.EPROTO
    assert _live_env_sha(pixie_base, chain) == ""


@pytest.mark.parametrize("missing", ["image", "sidecar", "bad-sidecar"])
def test_seed_fails_without_a_built_image(
    chain: ModuleType, pixie_base: str, tmp_path: Path, missing: str
) -> None:
    directory = tmp_path / "disk"
    _build(directory, chain)
    if missing == "image":
        (directory / chain.LIVE_ENV_IMAGE_FILE).unlink()
    elif missing == "sidecar":
        (directory / chain.LIVE_ENV_CONTENT_SHA_FILE).unlink()
    else:
        (directory / chain.LIVE_ENV_CONTENT_SHA_FILE).write_text("not a sha\n")
    seeded = _entry(pixie_base, chain.PIXIE_LIVE_ENV_IMAGE_ENTRY)

    rc = chain._seed_live_env_image(
        pixie_base, TEST_ADMIN_PASSWORD, {"live_env_image_dir": str(directory)}
    )

    assert rc == errno.ENOENT
    assert _entry(pixie_base, chain.PIXIE_LIVE_ENV_IMAGE_ENTRY)["src"] == seeded["src"]


def test_seed_without_live_env_image_dir_keeps_the_release_src(
    chain: ModuleType, pixie_base: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seeded = _entry(pixie_base, chain.PIXIE_LIVE_ENV_IMAGE_ENTRY)
    fetched: list[str] = []
    monkeypatch.setattr(chain, "_fetch_entry", lambda b, c, name: fetched.append(name) or 0)
    monkeypatch.setattr(chain, "_wait_content_sha", lambda b, name, timeout=60: "cd" * 32)
    monkeypatch.setattr(chain, "_set_live_env_image_sha", lambda b, c, sha: 0)

    rc = chain._seed_live_env_image(pixie_base, TEST_ADMIN_PASSWORD, {"live_env_image_dir": ""})

    assert rc == 0
    assert fetched == [chain.PIXIE_LIVE_ENV_BUNDLE_ENTRY, chain.PIXIE_LIVE_ENV_IMAGE_ENTRY]
    assert _entry(pixie_base, chain.PIXIE_LIVE_ENV_IMAGE_ENTRY) == seeded


def test_the_chain_script_reads_the_files_the_build_writes(
    chain: ModuleType, build: ModuleType
) -> None:
    assert chain.LIVE_ENV_IMAGE_FILE == build.ASSET_BASENAME
    assert chain.LIVE_ENV_CONTENT_SHA_FILE == build.CONTENT_SHA_BASENAME


def test_the_seeded_entry_points_at_the_asset_the_release_publishes(build: ModuleType) -> None:
    """No CI job fetches the seeded pixie-live-env src, so check that it
    names the release asset the build publishes."""
    seeded = tomllib.loads((ROOT / "src/pixie/catalog/catalog.toml").read_text())["images"]
    entry = next(e for e in seeded if e["name"] == build.DEFAULT_IMAGE_NAME)
    assert entry["src"] == build.DEFAULT_CATALOG_SRC
    assert entry["src"].endswith("/" + build.ASSET_BASENAME)
    assert entry["netboot_src"] == build.DEFAULT_NETBOOT_SRC


def _job(name: str) -> str:
    text = WORKFLOW.read_text()
    m = re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  [a-z][\w-]*:\n|\Z)", text, re.M | re.S)
    assert m, f"no job {name} in the workflow"
    return m.group(1)


def test_the_modes_job_downloads_this_runs_image_into_live_env_image_dir() -> None:
    cfg = tomllib.loads(CONFIG.read_text())["test"]["pxe"]
    image_dir = cfg["live_env_image_dir"].replace("{{ local.env.HOME }}", "~")
    build = _job("build-live-env-image")
    modes = _job("test-pxe-live-env-modes")

    upload = re.search(
        r"name: pixie-live-env-image-x86_64\n.*?path: \|\n((?:\s{12}[^\s:]+\n)+)", build, re.S
    )
    assert upload, "build-live-env-image does not upload pixie-live-env-image-x86_64"
    paths = upload.group(1).split()
    # upload-artifact roots the artifact at the paths' common ancestor, so
    # one path outside image_dir would nest the files below the download path.
    assert all(p.startswith(f"{image_dir}/") for p in paths), paths
    for name in ("pixie-live-env-x86_64.img.gz", "pixie-live-env-x86_64.content-sha256"):
        assert f"{image_dir}/{name}" in paths, name
    assert re.search(r"^    needs:.*\bbuild-live-env-image\b", modes, re.M)
    download = re.search(
        r"uses: actions/download-artifact@\S+\n\s+with:\n"
        r"\s+name: pixie-live-env-image-x86_64\n\s+path: (\S+)\n",
        modes,
    )
    assert download, "test-pxe-live-env-modes does not download pixie-live-env-image-x86_64"
    assert download.group(1).rstrip("/") == image_dir
    assert download.start() < modes.index("run: make test-pxe-live-env-modes")
