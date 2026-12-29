"""A disk image blob removed by the Images page Delete or by Delete blob
while another row's fetch of the same bytes is being recorded: the row
ends up either fetched with the blob on disk or unfetched."""

from __future__ import annotations

import hashlib
import shutil
import threading

import pytest
from fastapi.testclient import TestClient

from pixie import _partition
from pixie._partition import PartitionInfo
from pixie.catalog import _fetcher
from pixie.catalog._fetcher import FetchError, stream_bytes_to_blob
from pixie.catalog._schema import CatalogEntry
from pixie.catalog._store import CatalogStore
from tests.conftest import authed

_PAYLOAD = b"disk image bytes"
_SHA = hashlib.sha256(_PAYLOAD).hexdigest()


def _remove(client: TestClient, route: str) -> None:
    if route == "images":
        r = authed(client).post(f"/ui/images/{_SHA}/delete", follow_redirects=False)
    else:
        r = authed(client).post(
            "/ui/catalog/delete-blob", data={"name": "x", "force": "1"}, follow_redirects=False
        )
    assert r.status_code == 303


def _rows(store: CatalogStore, *, x_fetched: bool) -> CatalogEntry:
    x = CatalogEntry(name="x", src="https://e/x.img", format="img")
    store.upsert(x)
    if x_fetched:
        stream_bytes_to_blob(_PAYLOAD, x, store)
    y = CatalogEntry(name="y", src="https://e/y.img", format="img")
    store.upsert(y)
    return y


@pytest.mark.parametrize("route", ["images", "delete-blob"])
def test_a_blob_removal_waits_until_a_disk_image_fetch_is_recorded(
    route: str, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = client.app.state.catalog_store  # type: ignore[attr-defined]
    # Delete blob needs a row that holds the sha; the Images page lists
    # the blob of a fetch not yet recorded as an orphan.
    y = _rows(store, x_fetched=route == "delete-blob")
    remover = threading.Thread(target=_remove, args=(client, route))
    mark_fetched = store.mark_fetched
    waited: list[bool] = []

    def remove_then_mark(*args, **kwargs):  # type: ignore[no-untyped-def]
        remover.start()
        remover.join(0.5)
        waited.append(remover.is_alive() and store.blob_path(_SHA).is_file())
        return mark_fetched(*args, **kwargs)

    monkeypatch.setattr(store, "mark_fetched", remove_then_mark)
    stream_bytes_to_blob(_PAYLOAD, y, store)
    remover.join(5)

    assert waited == [True]
    entry = store.get_entry("y")
    assert entry is not None
    assert not entry.is_fetched()
    assert not store.blob_path(_SHA).parent.exists()


@pytest.mark.parametrize("route", ["images", "delete-blob"])
def test_a_disk_image_fetch_whose_blob_a_removal_deleted_fails(
    route: str, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = client.app.state.catalog_store  # type: ignore[attr-defined]
    y = _rows(store, x_fetched=route == "delete-blob")
    record_fetch = _fetcher._record_fetch

    def remove_then_record(*args, **kwargs):  # type: ignore[no-untyped-def]
        _remove(client, route)
        return record_fetch(*args, **kwargs)

    monkeypatch.setattr(_fetcher, "_record_fetch", remove_then_record)
    with pytest.raises(FetchError, match="blob was removed during the fetch"):
        stream_bytes_to_blob(_PAYLOAD, y, store)

    entry = store.get_entry("y")
    assert entry is not None
    assert not entry.is_fetched()


def test_a_blob_commits_while_no_removal_holds_the_files_lock(client: TestClient) -> None:
    store = client.app.state.catalog_store  # type: ignore[attr-defined]
    y = _rows(store, x_fetched=False)
    fetcher = threading.Thread(target=stream_bytes_to_blob, args=(_PAYLOAD, y, store))

    with _fetcher._FILES_LOCK:
        fetcher.start()
        fetcher.join(0.5)
        blocked = fetcher.is_alive() and not store.blob_path(_SHA).exists()
    fetcher.join(5)

    assert blocked
    assert store.blob_path(_SHA).is_file()


def _download(url, headers, dest_dir, progress=None):  # type: ignore[no-untyped-def]
    dest_dir.mkdir(parents=True, exist_ok=True)
    path = dest_dir / f"{threading.get_ident()}.inflight"
    path.write_bytes(_PAYLOAD)
    return path, _SHA, len(_PAYLOAD)


def _partitioned(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fetches download ``_PAYLOAD`` and copy all of it as the root
    partition with the real ``extract_partition``."""
    monkeypatch.setattr(_fetcher, "_stream_to_tmpfile", _download)
    monkeypatch.setattr(_fetcher, "root_partition_number", lambda blob: 1)
    monkeypatch.setattr(
        _partition, "partition_info", lambda blob, n: PartitionInfo(0, len(_PAYLOAD))
    )


def test_a_fetch_whose_blob_was_removed_and_fetched_again_during_the_extract_fails(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``y``'s extract loses its copy to a removal, and another fetch then
    commits the same blob again before the copy is renamed."""
    store = client.app.state.catalog_store  # type: ignore[attr-defined]
    y = _rows(store, x_fetched=False)
    _partitioned(monkeypatch)
    move = shutil.move

    def remove_and_commit_again_then_move(src, dst):  # type: ignore[no-untyped-def]
        _remove(client, "images")
        again = store.state_dir / "tmp" / "again.inflight"
        again.write_bytes(_PAYLOAD)
        _fetcher._commit_blob(store, again, _SHA)
        return move(src, dst)

    monkeypatch.setattr(_partition.shutil, "move", remove_and_commit_again_then_move)
    with pytest.raises(FetchError, match="blob was removed during the fetch"):
        _fetcher.fetch(y, store)

    entry = store.get_entry("y")
    assert entry is not None
    assert not entry.is_fetched()
    assert sorted(p.name for p in store.blob_path(_SHA).parent.iterdir()) == ["blob"]


def test_a_fetch_whose_blob_was_removed_before_the_extract_copy_leaves_no_blob_directory(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = client.app.state.catalog_store  # type: ignore[attr-defined]
    y = _rows(store, x_fetched=False)
    _partitioned(monkeypatch)

    def remove_then_info(blob, n):  # type: ignore[no-untyped-def]
        _remove(client, "images")
        return PartitionInfo(0, len(_PAYLOAD))

    monkeypatch.setattr(_partition, "partition_info", remove_then_info)
    with pytest.raises(FetchError, match="blob was removed during the fetch"):
        _fetcher.fetch(y, store)

    assert not store.blob_path(_SHA).parent.exists()


def test_two_fetches_of_one_disk_image_extract_a_complete_rootfs(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``x``'s extract renames its copy while ``y``'s extract of the same
    bytes has opened its own copy for writing."""
    store = client.app.state.catalog_store  # type: ignore[attr-defined]
    y = _rows(store, x_fetched=False)
    x = store.get_entry("x")
    assert x is not None
    _partitioned(monkeypatch)
    y_opened, x_done = threading.Event(), threading.Event()
    main = threading.get_ident()
    real_open, move = open, shutil.move
    errors: list[BaseException] = []

    def open_and_wait(path, mode="r", *args, **kwargs):  # type: ignore[no-untyped-def]
        f = real_open(path, mode, *args, **kwargs)
        if threading.get_ident() != main and str(path).endswith(".inflight") and "w" in mode:
            y_opened.set()
            x_done.wait(5)
        return f

    def fetch_y() -> None:
        try:
            _fetcher.fetch(y, store)
        except BaseException as exc:
            errors.append(exc)

    fetcher = threading.Thread(target=fetch_y)

    def start_y_then_move(src, dst):  # type: ignore[no-untyped-def]
        if threading.get_ident() == main:
            fetcher.start()
            y_opened.wait(5)
        return move(src, dst)

    monkeypatch.setattr(_partition, "open", open_and_wait, raising=False)
    monkeypatch.setattr(_partition.shutil, "move", start_y_then_move)
    _fetcher.fetch(x, store)
    rootfs = store.blob_path(_SHA).parent / "rootfs.raw"
    x_rootfs = rootfs.read_bytes()
    x_inode = rootfs.stat().st_ino
    x_done.set()
    fetcher.join(5)

    assert x_rootfs == _PAYLOAD
    assert errors == []
    # A machine may be reading the rootfs.raw that x renamed into place.
    assert rootfs.stat().st_ino == x_inode
    assert sorted(p.name for p in rootfs.parent.iterdir()) == ["blob", "rootfs.raw"]


def test_a_fetch_whose_blob_a_removal_deleted_without_its_directory_removes_the_directory(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``shutil.rmtree(..., ignore_errors=True)`` in a removal deletes the
    blob but leaves the directory when the extract creates a file in the
    directory meanwhile."""
    store = client.app.state.catalog_store  # type: ignore[attr-defined]
    y = _rows(store, x_fetched=False)
    _partitioned(monkeypatch)
    move = shutil.move

    def unlink_blob_then_move(src, dst):  # type: ignore[no-untyped-def]
        store.blob_path(_SHA).unlink()
        return move(src, dst)

    monkeypatch.setattr(_partition.shutil, "move", unlink_blob_then_move)
    with pytest.raises(FetchError, match="blob was removed during the fetch"):
        _fetcher.fetch(y, store)

    assert not store.blob_path(_SHA).parent.exists()


def test_a_missing_file_outside_the_blob_directory_fails_the_fetch_with_that_error(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = client.app.state.catalog_store  # type: ignore[attr-defined]
    y = _rows(store, x_fetched=False)
    _partitioned(monkeypatch)
    missing = FileNotFoundError(2, "No such file or directory", "/elsewhere/file")

    def raise_missing(blob):  # type: ignore[no-untyped-def]
        raise missing

    monkeypatch.setattr(_fetcher, "root_partition_number", raise_missing)
    with pytest.raises(FileNotFoundError) as caught:
        _fetcher.fetch(y, store)

    assert caught.value is missing
