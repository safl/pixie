"""The unpacked files of a fetched netboot bundle: removed when no row
holds the bundle's sha any more, and never while a fetch of the same
bundle is being recorded."""

from __future__ import annotations

import hashlib
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pixie.catalog import _fetcher
from pixie.catalog._fetcher import FetchError, stream_bytes_to_blob
from pixie.catalog._schema import CatalogEntry
from pixie.catalog._store import CatalogStore
from tests.conftest import authed
from tests.test_catalog_api import _tiny_bundle_bytes

_PAYLOAD = _tiny_bundle_bytes()
_SHA = hashlib.sha256(_PAYLOAD).hexdigest()


def _fetched_bundle(store: CatalogStore, name: str = "x") -> CatalogEntry:
    entry = CatalogEntry(name=name, src=f"https://e/{name}.tgz", format="tar.gz")
    store.upsert(entry)
    stream_bytes_to_blob(_PAYLOAD, entry, store)
    return entry


def _delete(client: TestClient, route: str, name: str) -> None:
    if route == "json":
        r = authed(client).delete("/catalog/entries", params={"name": name})
        assert r.status_code == 204
    else:
        r = authed(client).post(
            "/ui/catalog/delete", data={"name": name, "force": "1"}, follow_redirects=False
        )
        assert r.status_code == 303


@pytest.mark.parametrize("route", ["json", "ui"])
@pytest.mark.parametrize("shared", [False, True])
def test_deleting_a_fetched_bundle_entry_removes_its_unpacked_files(
    route: str, shared: bool, client: TestClient
) -> None:
    """The Images page lists blobs only, and a bundle has no blob, so no
    page could delete the files of a bundle no row holds."""
    store = client.app.state.catalog_store  # type: ignore[attr-defined]
    _fetched_bundle(store)
    if shared:
        _fetched_bundle(store, "other")

    _delete(client, route, "x")

    assert store.get_entry("x") is None
    assert store.artifact_dir(_SHA).is_dir() is shared


def test_a_blob_delete_waits_until_a_bundle_fetch_is_recorded(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Row ``y`` fetches the bundle row ``x`` holds. A blob delete of
    ``x`` while ``y``'s fetch is being recorded must not leave ``y``
    fetched without the files."""
    store = client.app.state.catalog_store  # type: ignore[attr-defined]
    _fetched_bundle(store)
    y = CatalogEntry(name="y", src="https://e/y.tgz", format="tar.gz")
    store.upsert(y)

    def delete_blob() -> None:
        authed(client).post(
            "/ui/catalog/delete-blob", data={"name": "x", "force": "1"}, follow_redirects=False
        )

    deleter = threading.Thread(target=delete_blob)
    mark_fetched = store.mark_fetched
    waited: list[bool] = []

    def delete_then_mark(*args, **kwargs):  # type: ignore[no-untyped-def]
        deleter.start()
        deleter.join(0.5)
        waited.append(deleter.is_alive())
        return mark_fetched(*args, **kwargs)

    monkeypatch.setattr(store, "mark_fetched", delete_then_mark)
    stream_bytes_to_blob(_PAYLOAD, y, store)
    deleter.join(5)

    assert waited == [True]
    entry = store.get_entry("y")
    assert entry is not None
    assert entry.is_fetched() is store.artifact_dir(_SHA).is_dir()


def test_a_second_unpack_of_a_bundle_keeps_the_first_unpack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two rows that fetch the same bytes at once unpack into one
    directory. The second must not replace the files the first has
    committed, which a machine may be reading."""
    store = CatalogStore(tmp_path)
    tar_gz = tmp_path / "bundle.tar.gz"
    tar_gz.write_bytes(_PAYLOAD)
    target = store.artifact_dir(_SHA)
    tar_open = _fetcher.tarfile.open
    first: list[int] = []

    def first_unpack_commits_meanwhile(*args, **kwargs):  # type: ignore[no-untyped-def]
        if not first:
            first.append(0)
            _fetcher._unpack_netboot_bundle(tar_gz, target)
            first[0] = (target / "manifest.json").stat().st_ino
        return tar_open(*args, **kwargs)

    monkeypatch.setattr(_fetcher.tarfile, "open", first_unpack_commits_meanwhile)
    _fetcher._unpack_netboot_bundle(tar_gz, target)
    monkeypatch.undo()

    assert first == [(target / "manifest.json").stat().st_ino]
    assert sorted(p.name for p in target.parent.iterdir()) == [_SHA]


def test_an_unpack_commits_while_no_removal_holds_the_artifacts_lock(tmp_path: Path) -> None:
    store = CatalogStore(tmp_path)
    tar_gz = tmp_path / "bundle.tar.gz"
    tar_gz.write_bytes(_PAYLOAD)
    target = store.artifact_dir(_SHA)
    unpacker = threading.Thread(target=_fetcher._unpack_netboot_bundle, args=(tar_gz, target))

    with _fetcher._ARTIFACTS_LOCK:
        unpacker.start()
        unpacker.join(0.5)
        blocked = unpacker.is_alive() and not (target / "manifest.json").exists()
    unpacker.join(5)

    assert blocked
    assert (target / "manifest.json").is_file()


def test_the_catalog_page_says_what_a_delete_leaves_on_disk(client: TestClient) -> None:
    store = client.app.state.catalog_store  # type: ignore[attr-defined]
    store.upsert(CatalogEntry(name="bundle", src="https://e/b.tgz", format="tar.gz"))
    store.upsert(CatalogEntry(name="disk", src="https://e/d.img", format="img"))
    store.upsert(CatalogEntry(name="gz", src="https://e/d.img.gz", format="img.gz"))

    page = authed(client).get("/ui/catalog").text

    assert "Delete catalog entry bundle? Its unpacked netboot bundle is removed" in page
    assert "Delete catalog entry bundle? The fetched blob stays on disk." not in page
    for name in ("disk", "gz"):
        assert f"Delete catalog entry {name}? The fetched blob stays on disk." in page

    detail = authed(client).get("/ui/catalog/bundle").text
    assert "Delete catalog entry bundle? Its unpacked netboot bundle is removed" in detail
    assert "The on-disk blob (if any) stays" not in detail
    for name in ("disk", "gz"):
        detail = authed(client).get(f"/ui/catalog/{name}").text
        assert f"Delete catalog entry {name}? The on-disk blob (if any) stays" in detail


def test_a_bundle_fetch_whose_files_a_removal_deleted_before_the_listing_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A removal between the unpack and the listing ends in the "bundle
    removed" FetchError, not an internal error."""
    import shutil

    store = CatalogStore(tmp_path)
    y = CatalogEntry(name="y", src="https://e/y.tgz", format="tar.gz")
    store.upsert(y)
    list_files = _fetcher._list_artifact_files

    def removed_then_list(artifact_dir: Path) -> list[str]:
        shutil.rmtree(artifact_dir)
        return list_files(artifact_dir)

    monkeypatch.setattr(_fetcher, "_list_artifact_files", removed_then_list)
    with pytest.raises(FetchError, match="unpacked netboot bundle was removed during the fetch"):
        stream_bytes_to_blob(_PAYLOAD, y, store)
    entry = store.get_entry("y")
    assert entry is not None and not entry.is_fetched()


def test_the_fast_path_downloads_a_fetched_bundle_whose_files_were_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A removal between the fast path's check and its listing must not
    return a result without the files."""
    import shutil

    store = CatalogStore(tmp_path)
    _fetched_bundle(store)
    snapshot = store.get_entry("x")
    assert snapshot is not None and snapshot.is_fetched()
    list_files = _fetcher._list_artifact_files
    downloaded: list[bool] = []

    def removed_then_list(artifact_dir: Path) -> list[str]:
        if not downloaded:
            shutil.rmtree(artifact_dir, ignore_errors=True)
        return list_files(artifact_dir)

    def download(*args, **kwargs):  # type: ignore[no-untyped-def]
        downloaded.append(True)
        raise FetchError("downloading")

    monkeypatch.setattr(_fetcher, "_list_artifact_files", removed_then_list)
    monkeypatch.setattr(_fetcher, "_resolve_fetch_url", download)
    with pytest.raises(FetchError, match="downloading"):
        _fetcher.fetch(snapshot, store)
    assert downloaded == [True]
