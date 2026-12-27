"""``POST /ui/catalog/delete-blob``: deleting one entry's bytes must not
pull a base image out from under an overlay or the live-env selection, and
must not leave other entries with the same sha marked as fetched."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from pixie.catalog._schema import CatalogEntry
from pixie.exports._store import Export, Overlay
from pixie.web._settings_store import KEY_LIVE_ENV_IMAGE_SHA
from tests.conftest import authed

_SHA = "a" * 64


def _seed(client: TestClient) -> Path:
    store = client.app.state.catalog_store
    store.upsert(
        CatalogEntry(name="ubuntu", src="oras://x/y:latest", format="img.gz", content_sha256=_SHA)
    )
    store.upsert(
        CatalogEntry(
            name="ubuntu-alias", src="https://x/y.img.gz", format="img.gz", content_sha256=_SHA
        )
    )
    blob = store.blob_path(_SHA)
    blob.parent.mkdir(parents=True, exist_ok=True)
    blob.write_bytes(b"\x00" * 4096)
    (blob.parent / "rootfs.raw").write_bytes(b"\x00" * 2048)
    return blob


def _delete(c: TestClient, *, force: bool = False):
    data = {"name": "ubuntu"}
    if force:
        data["force"] = "1"
    return c.post("/ui/catalog/delete-blob", data=data, follow_redirects=False)


def test_unused_blob_is_deleted_for_every_entry_with_the_sha(client: TestClient) -> None:
    c = authed(client)
    blob = _seed(client)
    r = _delete(c)
    assert r.status_code == 303
    assert r.headers["location"] == "/ui/catalog/ubuntu"
    assert not blob.parent.exists()  # blob and rootfs.raw
    store = client.app.state.catalog_store
    assert store.get_entry("ubuntu").content_sha256 == ""
    assert store.get_entry("ubuntu-alias").content_sha256 == ""


def test_overlay_over_the_blob_blocks_delete_even_when_forced(
    client: TestClient, tmp_path: Path
) -> None:
    c = authed(client)
    blob = _seed(client)
    client.app.state.overlays_store.upsert(Overlay("prod", _SHA, str(tmp_path / "ov.qcow2")))
    for force in (False, True):
        r = _delete(c, force=force)
        assert r.headers["location"] == "/ui/catalog/ubuntu?warn_delete_blob=1"
        assert blob.exists()
        assert client.app.state.catalog_store.get_entry("ubuntu").content_sha256 == _SHA


def test_live_env_selection_blocks_delete_even_when_forced(client: TestClient) -> None:
    c = authed(client)
    blob = _seed(client)
    client.app.state.settings_store.set_value(KEY_LIVE_ENV_IMAGE_SHA, _SHA)
    for force in (False, True):
        r = _delete(c, force=force)
        assert r.headers["location"] == "/ui/catalog/ubuntu?warn_delete_blob=1"
        assert blob.exists()


def test_bound_machine_warns_and_force_deletes(client: TestClient) -> None:
    c = authed(client)
    blob = _seed(client)
    client.app.state.machines_store.upsert_binding(
        "aa:aa:aa:aa:aa:aa", boot_mode="nbdboot-ephemeral", image_content_sha256=_SHA
    )
    r = _delete(c)
    assert r.headers["location"] == "/ui/catalog/ubuntu?warn_delete_blob=1"
    assert blob.exists()
    r = _delete(c, force=True)
    assert r.headers["location"] == "/ui/catalog/ubuntu"
    assert not blob.exists()


def test_warning_names_overlays_and_live_env_without_a_force_button(
    client: TestClient, tmp_path: Path
) -> None:
    c = authed(client)
    _seed(client)
    client.app.state.overlays_store.upsert(Overlay("prod", _SHA, str(tmp_path / "ov.qcow2")))
    client.app.state.settings_store.set_value(KEY_LIVE_ENV_IMAGE_SHA, _SHA)
    body = c.get("/ui/catalog/ubuntu?warn_delete_blob=1").text
    assert "prod" in body
    assert "live-env image" in body
    assert "Delete blob anyway" not in body


def test_warning_for_a_bound_machine_offers_force(client: TestClient) -> None:
    c = authed(client)
    _seed(client)
    client.app.state.machines_store.upsert_binding(
        "aa:aa:aa:aa:aa:aa", boot_mode="nbdboot-ephemeral", image_content_sha256=_SHA
    )
    body = c.get("/ui/catalog/ubuntu?warn_delete_blob=1").text
    assert "aa:aa:aa:aa:aa:aa" in body
    assert "Delete blob anyway" in body


def test_netboot_bundle_takes_the_uses_of_the_disk_images_it_boots(
    client: TestClient, tmp_path: Path
) -> None:
    c = authed(client)
    state = client.app.state
    bundle_sha = "b" * 64
    state.catalog_store.upsert(
        CatalogEntry(
            name="arch",
            src="oras://x/arch:latest",
            format="img.gz",
            content_sha256=_SHA,
            netboot_src="oras://x/arch-netboot:latest",
        )
    )
    state.catalog_store.upsert(
        CatalogEntry(
            name="arch-netboot",
            src="oras://x/arch-netboot:latest",
            format="tar.gz",
            content_sha256=bundle_sha,
        )
    )
    adir = state.catalog_store.artifact_dir(bundle_sha)
    adir.mkdir(parents=True)
    (adir / "vmlinuz").write_bytes(b"K")
    state.overlays_store.upsert(Overlay("prod", _SHA, str(tmp_path / "ov.qcow2")))

    r = c.post(
        "/ui/catalog/delete-blob",
        data={"name": "arch-netboot", "force": "1"},
        follow_redirects=False,
    )
    assert r.headers["location"] == "/ui/catalog/arch-netboot?warn_delete_blob=1"
    assert adir.exists()
    body = c.get("/ui/catalog/arch-netboot?warn_delete_blob=1").text
    assert "Overlays over a disk image this bundle boots:" in body
    assert "prod" in body


def test_bundle_sha_shared_by_two_bundle_entries_takes_both_srcs_uses(
    client: TestClient,
) -> None:
    c = authed(client)
    state = client.app.state
    bundle_sha = "b" * 64
    state.catalog_store.upsert(
        CatalogEntry(
            name="arch",
            src="oras://x/arch:latest",
            format="img.gz",
            content_sha256=_SHA,
            netboot_src="oras://x/arch-netboot:latest",
        )
    )
    for name, src in (
        ("arch-netboot", "oras://x/arch-netboot:latest"),
        ("arch-netboot-pinned", "oras://x/arch-netboot:2026.12"),
    ):
        state.catalog_store.upsert(
            CatalogEntry(name=name, src=src, format="tar.gz", content_sha256=bundle_sha)
        )
    adir = state.catalog_store.artifact_dir(bundle_sha)
    adir.mkdir(parents=True)
    state.settings_store.set_value(KEY_LIVE_ENV_IMAGE_SHA, _SHA)

    r = c.post(
        "/ui/catalog/delete-blob",
        data={"name": "arch-netboot-pinned", "force": "1"},
        follow_redirects=False,
    )
    assert r.headers["location"] == "/ui/catalog/arch-netboot-pinned?warn_delete_blob=1"
    assert adir.exists()


def test_running_export_warns_and_force_stops_it(client: TestClient, monkeypatch) -> None:
    c = authed(client)
    state = client.app.state
    blob = _seed(client)
    state.exports_store.upsert(Export("exp-ubuntu", _SHA, nbd_port=10809, status="running"))
    ports = {"exp-ubuntu": 10809}
    monkeypatch.setattr(state.nbd_server, "port_for", ports.get)
    monkeypatch.setattr(state.nbd_server, "terminate", lambda name: ports.pop(name, None))

    r = _delete(c)
    assert r.headers["location"] == "/ui/catalog/ubuntu?warn_delete_blob=1"
    body = c.get("/ui/catalog/ubuntu?warn_delete_blob=1").text
    assert "exp-ubuntu" in body
    assert "Change those machines" not in body  # no machine is bound

    r = _delete(c, force=True)
    assert r.headers["location"] == "/ui/catalog/ubuntu"
    assert ports == {}
    assert state.exports_store.get("exp-ubuntu") is None
    assert not blob.parent.exists()


def test_export_row_marked_running_without_a_process_does_not_warn(client: TestClient) -> None:
    c = authed(client)
    blob = _seed(client)
    client.app.state.exports_store.upsert(
        Export("exp-ubuntu", _SHA, nbd_port=10809, status="running")
    )
    r = _delete(c)
    assert r.headers["location"] == "/ui/catalog/ubuntu"
    assert not blob.parent.exists()


def test_delete_keeps_the_claim_of_a_fetch_in_flight(client: TestClient) -> None:
    from pixie.catalog._routes import claim_fetch_slot

    c = authed(client)
    _seed(client)
    states = client.app.state.fetch_states
    held = claim_fetch_slot(states, "ubuntu-alias")
    states["ubuntu"] = {"state": "error", "error": "404"}

    _delete(c)

    assert states["ubuntu-alias"]["fetch_id"] == held
    assert "ubuntu" not in states


def test_fetch_of_an_entry_at_latest_leaves_a_fetch_in_flight_alone(client: TestClient) -> None:
    from pixie.catalog._routes import claim_fetch_slot

    c = authed(client)
    _seed(client)
    states = client.app.state.fetch_states
    held = claim_fetch_slot(states, "ubuntu")

    r = c.post("/ui/catalog/fetch", data={"name": "ubuntu"}, follow_redirects=False)

    assert r.status_code == 303
    assert states["ubuntu"]["fetch_id"] == held
    assert client.app.state.events_log.list(kind="catalog.fetch.unchanged") == []
