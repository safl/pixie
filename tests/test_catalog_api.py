"""JSON + form catalog routes: add, fetch (via synthetic bytes), list,
delete, and the content-addressed blob + artifact serves.
"""

from __future__ import annotations

import io
import json
import tarfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.conftest import TEST_ADMIN_PASSWORD


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    return tmp_path / "state"


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, state_dir: Path) -> Iterator[TestClient]:
    """Custom client fixture that points the app at a per-test state
    dir so each test gets a fresh state.db + blobs/ + artifacts/."""
    monkeypatch.setenv("PIXIE_ADMIN_PASSWORD", TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("PIXIE_DATA_DIR", str(state_dir))
    from pixie.web.main import create_app

    app = create_app()
    with TestClient(app) as c:
        c.post("/ui/login", data={"password": TEST_ADMIN_PASSWORD})
        yield c


def _tiny_bundle_bytes() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        manifest = json.dumps(
            {"variant": "tiny", "arch": "x86_64", "kernel_version": "0.0.0-test"}
        ).encode()
        for name, body in (
            ("vmlinuz", b"KERNEL"),
            ("initrd", b"INITRD"),
            ("manifest.json", manifest),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    return buf.getvalue()


# ---------- add + list --------------------------------------------------


def test_add_entry_appears_in_catalog(client: TestClient) -> None:
    r = client.post(
        "/catalog/entries",
        json={
            "name": "tiny",
            "src": "https://example.com/tiny.img.gz",
            "format": "img.gz",
            "arch": "x86_64",
        },
    )
    assert r.status_code == 201, r.text
    body = r.json()["entry"]
    assert body["name"] == "tiny"
    assert body["fetched"] is False
    assert body["bindable"] is True

    entries = client.get("/catalog").json()["entries"]
    names = [e["name"] for e in entries]
    assert names == ["tiny"]


def test_fetch_in_use_entry_requires_force(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A JSON-API re-fetch of an entry a machine is bound to is refused
    409 unless ?force=true -- same in-use guard the operator UI enforces,
    so an automation client can't silently rot bound machines by moving
    the entry's content sha."""
    client.post(
        "/catalog/entries",
        json={"name": "tiny", "src": "https://example.com/tiny.img.gz", "format": "img.gz"},
    )
    sha = "a" * 64
    state = client.app.state  # type: ignore[attr-defined]
    state.catalog_store.mark_fetched("tiny", content_sha256=sha, size_bytes=1)
    state.machines_store.upsert_binding(
        "aa:bb:cc:dd:ee:01", boot_mode="nbdboot-ephemeral", image_content_sha256=sha
    )

    # In use + no force -> refused, no fetch spawned.
    r = client.post("/catalog/entries/tiny/fetch")
    assert r.status_code == 409, r.text
    assert "in use" in r.json()["detail"]

    # force=true bypasses the gate (stub the real download).
    monkeypatch.setattr("pixie.catalog._routes.run_fetch", lambda **kw: None)
    r2 = client.post("/catalog/entries/tiny/fetch?force=true")
    assert r2.status_code == 202, r2.text


def test_add_entry_conflict_returns_409(client: TestClient) -> None:
    body = {"name": "dup", "src": "https://x/x.img.gz", "format": "img.gz"}
    assert client.post("/catalog/entries", json=body).status_code == 201
    r = client.post("/catalog/entries", json=body)
    assert r.status_code == 409


def test_add_entry_requires_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No session cookie -> 401 on write routes."""
    monkeypatch.setenv("PIXIE_ADMIN_PASSWORD", TEST_ADMIN_PASSWORD)
    monkeypatch.setenv("PIXIE_DATA_DIR", str(tmp_path))
    from pixie.web.main import create_app

    with TestClient(create_app()) as c:
        r = c.post(
            "/catalog/entries",
            json={"name": "x", "src": "https://x/x.img.gz", "format": "img.gz"},
        )
        assert r.status_code == 401


def test_delete_entry_removes_it(client: TestClient) -> None:
    client.post(
        "/catalog/entries",
        json={"name": "tiny", "src": "https://x/x.img.gz", "format": "img.gz"},
    )
    r = client.delete("/catalog/entries", params={"name": "tiny"})
    assert r.status_code == 204
    assert client.get("/catalog").json()["entries"] == []


def test_delete_missing_returns_404(client: TestClient) -> None:
    r = client.delete("/catalog/entries", params={"name": "nope"})
    assert r.status_code == 404


# ---------- fetch (via synthetic bytes injection) ----------------------


def test_disk_image_blob_end_to_end(client: TestClient, state_dir: Path) -> None:
    """The fetch pipeline is HTTP-driven; here we bypass the network by
    calling ``stream_bytes_to_blob`` directly, then verify ``GET /catalog``
    reflects the sha and ``GET /b/<sha>/<name>`` serves the bytes."""
    from pixie.catalog._fetcher import stream_bytes_to_blob
    from pixie.catalog._schema import CatalogEntry
    from pixie.catalog._store import CatalogStore

    payload = b"ROOTFS-CONTENT"
    store = CatalogStore(state_dir)
    entry = CatalogEntry(name="tiny", src="https://example.com/tiny.img.gz", format="img.gz")
    store.upsert(entry)
    result = stream_bytes_to_blob(payload, entry, store)

    catalog_entry = client.get("/catalog").json()["entries"]
    assert len(catalog_entry) == 1
    row = catalog_entry[0]
    assert row["content_sha256"] == result.content_sha256
    assert row["size_bytes"] == len(payload)
    assert row["fetched"] is True

    # Open serve: no cookies + content-matches
    r = client.get(f"/b/{result.content_sha256}/tiny.img.gz")
    assert r.status_code == 200
    assert r.content == payload

    # HEAD is served with Content-Length + no body so the ported
    # pixie CLI's ``flash._probe_image_url_http`` can size an image
    # before dispatching an auto-flash. A 405 here (regression to
    # ``@router.get`` only) aborts every pixie-hosted auto-flash
    # before ``dd`` fires; see #237.
    h = client.head(f"/b/{result.content_sha256}/tiny.img.gz")
    assert h.status_code == 200
    assert h.content == b""
    assert h.headers["content-length"] == str(len(payload))

    # HEAD on a missing blob still 404s (same read guard as GET).
    h404 = client.head("/b/" + "b" * 64 + "/nope.img.gz")
    assert h404.status_code == 404


def test_catalog_toml_projection_for_pixie_tui_wizard(client: TestClient, state_dir: Path) -> None:
    """The pixie CLI's interactive wizard defaults its catalog
    source to ``<server>/catalog.toml`` when a ``--mac`` is set (see
    ``pixie.tui._app.PixieTui.__init__``); its parser only reads
    ``version = 1`` + ``[[images]]``. Assert pixie serves that
    projection with the expected shape + skips entries that are not
    fetched."""
    from pixie.catalog._fetcher import stream_bytes_to_blob
    from pixie.catalog._schema import CatalogEntry
    from pixie.catalog._store import CatalogStore

    store = CatalogStore(state_dir)
    ready = CatalogEntry(
        name="ready-image",
        src="https://example.com/ready.img.gz",
        format="img.gz",
        arch="x86_64",
        description='a "quoted" image',
    )
    store.upsert(ready)
    stream_bytes_to_blob(b"ROOTFS", ready, store)
    store.upsert(
        CatalogEntry(name="staged-only", src="https://example.com/pending.img", format="img")
    )

    r = client.get("/catalog.toml")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/toml")
    body = r.text
    assert body.startswith("version = 1")
    assert 'name = "ready-image"' in body
    # Description with a double-quote must round-trip through TOML.
    assert 'description = "a \\"quoted\\" image"' in body
    # Un-downloaded entries stay out of the wire projection.
    assert "staged-only" not in body
    # HEAD works too so a curl -I on catalog.toml can be used to
    # probe reachability without pulling the whole catalog.
    h = client.head("/catalog.toml")
    assert h.status_code == 200
    assert h.content == b""


@pytest.mark.parametrize("fmt", ["img", "img.gz", "img.zst", "img.xz"])
def test_catalog_toml_src_serves_the_declared_sha(
    client: TestClient, state_dir: Path, fmt: str
) -> None:
    """The wizard flashes each entry's ``src`` and verifies the stream
    against its ``sha256``, decompressing per its ``format``. Pixie stores
    a compressed source decompressed, under the sha of the raw bytes, so
    ``src`` must name bytes that hash to ``sha256`` in ``format``: pixie's
    own blob, not the upstream compressed file."""
    import hashlib
    import urllib.parse

    from pixie.catalog._fetcher import stream_bytes_to_blob
    from pixie.catalog._schema import CatalogEntry, parse_catalog_toml
    from pixie.catalog._store import CatalogStore

    store = CatalogStore(state_dir)
    entry = CatalogEntry(
        name="nosi debian (x86_64)", src=f"https://example.com/disk.{fmt}", format=fmt
    )
    store.upsert(entry)
    stream_bytes_to_blob(b"RAW DISK BYTES", entry, store)

    (served,) = parse_catalog_toml(client.get("/catalog.toml").content)
    assert served.format == "img"
    body = client.get(urllib.parse.urlsplit(served.src).path)
    assert body.status_code == 200
    assert hashlib.sha256(body.content).hexdigest() == served.content_sha256


@pytest.mark.parametrize(
    ("host", "prefix"),
    [
        ("pixie", "http://pixie/b/"),
        ("pixie:8080", "http://pixie:8080/b/"),
        ("[fd00::1]:8080", "http://[fd00::1]:8080/b/"),
    ],
)
def test_catalog_toml_src_uses_the_request_url(
    client: TestClient,
    state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    host: str,
    prefix: str,
) -> None:
    """``src`` is built on the URL the client used for catalog.toml, which
    it has just reached: no port is added, an IPv6 host keeps its
    brackets, and ``PIXIE_PUBLIC_HOST`` (127.0.0.1 in a compose deploy by
    default) does not replace it."""
    from pixie.catalog._fetcher import stream_bytes_to_blob
    from pixie.catalog._schema import CatalogEntry, parse_catalog_toml
    from pixie.catalog._store import CatalogStore

    monkeypatch.setenv("PIXIE_PUBLIC_HOST", "127.0.0.1")
    store = CatalogStore(state_dir)
    entry = CatalogEntry(name="d", src="https://example.com/d.img.gz", format="img.gz")
    store.upsert(entry)
    stream_bytes_to_blob(b"RAW", entry, store)

    body = client.get("/catalog.toml", headers={"host": host}).content
    (served,) = parse_catalog_toml(body)
    assert served.src == f"{prefix}{served.content_sha256}/d"


@pytest.mark.parametrize(
    ("kwargs", "prefix"),
    [
        ({"base_url": "https://pixie"}, "https://pixie/b/"),
        ({"root_path": "/pixie"}, "http://testserver/pixie/b/"),
    ],
)
def test_catalog_toml_src_keeps_scheme_and_root_path(
    client: TestClient, state_dir: Path, kwargs: dict[str, str], prefix: str
) -> None:
    """A catalog loaded over https, or under a proxy's path prefix, lists
    blob URLs with the same scheme and prefix."""
    from pixie.catalog._fetcher import stream_bytes_to_blob
    from pixie.catalog._schema import CatalogEntry, parse_catalog_toml
    from pixie.catalog._store import CatalogStore

    store = CatalogStore(state_dir)
    entry = CatalogEntry(name="d", src="https://example.com/d.img.gz", format="img.gz")
    store.upsert(entry)
    stream_bytes_to_blob(b"RAW", entry, store)

    other = TestClient(client.app, **kwargs)
    (served,) = parse_catalog_toml(other.get("/catalog.toml").content)
    assert served.src == f"{prefix}{served.content_sha256}/d"


def test_catalog_toml_keeps_a_bundle_upstream_and_drops_a_missing_blob(
    client: TestClient, state_dir: Path
) -> None:
    """A netboot bundle has no ``/b/`` blob, so it keeps its upstream
    ``src``. A disk image whose blob is gone would get a ``src`` that
    returns 404, so it is left out."""
    import shutil

    from pixie.catalog._fetcher import stream_bytes_to_blob
    from pixie.catalog._schema import CatalogEntry, parse_catalog_toml
    from pixie.catalog._store import CatalogStore

    store = CatalogStore(state_dir)
    bundle = CatalogEntry(name="nb", src="https://example.com/nb.tar.gz", format="tar.gz")
    store.upsert(bundle)
    stream_bytes_to_blob(_tiny_bundle_bytes(), bundle, store)
    gone = CatalogEntry(name="gone", src="https://example.com/gone.img", format="img")
    store.upsert(gone)
    result = stream_bytes_to_blob(b"GONE", gone, store)
    shutil.rmtree(store.blob_path(result.content_sha256).parent)

    served = parse_catalog_toml(client.get("/catalog.toml").content)
    assert [(e.name, e.src, e.format) for e in served] == [
        ("nb", "https://example.com/nb.tar.gz", "tar.gz")
    ]


def test_netboot_bundle_serves_artifacts(client: TestClient, state_dir: Path) -> None:
    """A fetched tar.gz bundle unpacks + serves vmlinuz + initrd +
    manifest.json at content-addressed URLs."""
    from pixie.catalog._fetcher import stream_bytes_to_blob
    from pixie.catalog._schema import CatalogEntry
    from pixie.catalog._store import CatalogStore

    payload = _tiny_bundle_bytes()
    store = CatalogStore(state_dir)
    entry = CatalogEntry(name="tiny-nb", src="https://x/tiny-netboot.tar.gz", format="tar.gz")
    store.upsert(entry)
    result = stream_bytes_to_blob(payload, entry, store)

    sha = result.content_sha256
    r_vm = client.get(f"/artifacts/{sha}/vmlinuz")
    r_ir = client.get(f"/artifacts/{sha}/initrd")
    r_mf = client.get(f"/artifacts/{sha}/manifest.json")
    assert r_vm.status_code == 200
    assert r_vm.content == b"KERNEL"
    assert r_ir.status_code == 200
    assert r_ir.content == b"INITRD"
    assert r_mf.status_code == 200
    assert r_mf.json()["variant"] == "tiny"

    # Artifacts accept HEAD too, mirrors the blob route: iPXE only
    # GETs but keeping the two routes symmetric protects against a
    # future probe-verb change (or an operator curl -I) 405ing.
    h_vm = client.head(f"/artifacts/{sha}/vmlinuz")
    assert h_vm.status_code == 200
    assert h_vm.content == b""
    assert h_vm.headers["content-length"] == str(len(b"KERNEL"))


def test_artifact_serve_rejects_bad_sha(client: TestClient) -> None:
    r = client.get("/artifacts/not-a-sha/vmlinuz")
    assert r.status_code == 404
    r = client.get("/artifacts/" + "a" * 64 + "/../secret")
    # Path traversal caught by the filename allowlist.
    assert r.status_code == 404


def test_blob_serve_rejects_bad_sha(client: TestClient) -> None:
    r = client.get("/b/short/blob.img.gz")
    assert r.status_code == 404


def test_artifact_serve_rejects_unknown_filename(client: TestClient) -> None:
    r = client.get("/artifacts/" + "a" * 64 + "/secret.env")
    assert r.status_code == 404


def test_serve_404_when_content_not_yet_on_disk(client: TestClient) -> None:
    """The URL sha is content-addressed; nothing has fetched, nothing
    serves. 404 without leaking anything about what shas the store
    might know about."""
    r = client.get("/b/" + "a" * 64 + "/foo.img.gz")
    assert r.status_code == 404
    r = client.get("/artifacts/" + "a" * 64 + "/vmlinuz")
    assert r.status_code == 404


def test_catalog_toml_escapes_every_string_field(client: TestClient, state_dir: Path) -> None:
    """A quote, backslash or control character in any field must not
    break the document: the live-env wizard parses it with tomllib and
    lists no catalog images when the parse fails."""
    import tomllib

    from pixie import tui_catalog
    from pixie._util import blob_url
    from pixie.catalog._fetcher import stream_bytes_to_blob
    from pixie.catalog._schema import CatalogEntry
    from pixie.catalog._store import CatalogStore

    store = CatalogStore(state_dir)
    entry = CatalogEntry(
        name='ubuntu "lts" \x1b[31m',
        src="https://example.com/a\\b.img.gz",
        format="img.gz",
        arch='x86"64\x1b',
        description="".join(map(chr, range(0x20))) + '\x7f \\ " \u00e9 \U0001f600',
        netboot_src='https://example.com/"nb"\x1b.tar.gz',
    )
    store.upsert(entry)
    stream_bytes_to_blob(b"ROOTFS", entry, store)
    odd_format = CatalogEntry(name="odd", src="https://example.com/odd", format='raw"\x1b')
    store.upsert(odd_format)
    stream_bytes_to_blob(b"ODD", odd_format, store)

    body = client.get("/catalog.toml").content
    doc = tomllib.loads(body.decode("utf-8"))
    assert doc["version"] == 1
    image, odd = sorted(doc["images"], key=lambda i: i["name"] == "odd")
    assert image["name"] == entry.name
    # ``src`` is pixie's blob URL, which quotes the name.
    assert image["src"] == blob_url("http://testserver", image["sha256"], entry.name)
    assert image["arch"] == entry.arch
    assert image["description"] == entry.description
    assert image["netboot_src"] == entry.netboot_src
    assert odd["format"] == odd_format.format
    names = {i.name for i in tui_catalog.load_bytes(body).entries}
    assert names == {entry.name, "odd"}


@pytest.mark.parametrize("error", ["fetch", "internal"])
def test_a_fetch_of_a_deleted_entry_writes_no_status_for_an_entry_added_again(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, error: str
) -> None:
    """An operator who deletes an entry while it downloads and adds it
    again with another ``src`` must not see the old download's progress
    or error on the new entry."""
    import threading
    import time

    from pixie.catalog import _fetcher
    from pixie.catalog._fetcher import FetchError

    entered, release = threading.Event(), threading.Event()

    def fake_fetch(entry, store, progress=None):  # type: ignore[no-untyped-def]
        entered.set()
        release.wait(10)
        progress({"phase": "downloading", "bytes_downloaded": 1})
        if error == "fetch":
            raise FetchError("old src: 404")
        raise RuntimeError("old src broke")

    monkeypatch.setattr(_fetcher, "fetch", fake_fetch)
    add = {"name": "x", "src": "https://a.example/x.img", "format": "img"}
    assert client.post("/catalog/entries", json=add).status_code == 201
    assert client.post("/catalog/entries/x/fetch").status_code == 202
    assert entered.wait(5)
    assert client.delete("/catalog/entries", params={"name": "x"}).status_code == 204
    again = {**add, "src": "https://b.example/x.img"}
    assert client.post("/catalog/entries", json=again).status_code == 201

    release.set()
    events = client.app.state.events_log  # type: ignore[attr-defined]
    deadline = time.monotonic() + 10
    while not events.list(kind="catalog.fetch.failed") and time.monotonic() < deadline:
        time.sleep(0.02)

    assert events.list(kind="catalog.fetch.failed")
    (row,) = client.get("/catalog").json()["entries"]
    assert row["src"] == again["src"]
    assert "fetch_state" not in row and "fetch_error" not in row
    assert "x" not in client.app.state.fetch_states  # type: ignore[attr-defined]


def test_fetch_states_json_omits_the_claim_id(client: TestClient) -> None:
    from pixie.catalog._routes import claim_fetch_slot

    states = client.app.state.fetch_states  # type: ignore[attr-defined]
    claim_fetch_slot(states, "x")

    body = client.get("/ui/fetch-states.json").json()

    assert body["x"]["state"] == "fetching"
    assert "fetch_id" not in body["x"]
    assert "fetch_id" in states["x"]
