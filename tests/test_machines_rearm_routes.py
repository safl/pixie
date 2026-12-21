"""The Re-flash and Re-inventory forms on a machine's page accept the MAC as
form input: an unparseable or unknown MAC must not raise or record an
event, and a MAC in another notation acts on the canonical machine."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from pixie.events._kinds import MACHINE_FLASH_REARMED, MACHINE_INVENTORY_CLEARED
from tests.conftest import authed

ROUTES = [
    ("/ui/machines/re-flash", MACHINE_FLASH_REARMED),
    ("/ui/machines/re-inventory", MACHINE_INVENTORY_CLEARED),
]


def _events(client: TestClient, kind: str) -> list[str]:
    log = client.app.state.events_log  # type: ignore[attr-defined]
    return [e.subject_id for e in log.list(kind=kind)]


@pytest.mark.parametrize(("route", "kind"), ROUTES)
def test_unparseable_mac_redirects_with_an_error(client: TestClient, route: str, kind: str) -> None:
    c = authed(client)
    r = c.post(route, data={"mac": "not-a-mac"}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/ui/machines"
    assert "invalid mac" in c.get("/ui/machines").text
    assert _events(client, kind) == []


@pytest.mark.parametrize(("route", "kind"), ROUTES)
def test_unknown_mac_redirects_without_an_event(client: TestClient, route: str, kind: str) -> None:
    c = authed(client)
    r = c.post(route, data={"mac": "aa:bb:cc:dd:ee:99"}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/ui/machines"
    assert "No machine aa:bb:cc:dd:ee:99" in c.get("/ui/machines").text
    assert _events(client, kind) == []


@pytest.mark.parametrize(("route", "kind"), ROUTES)
def test_other_mac_notation_acts_on_the_canonical_machine(
    client: TestClient, route: str, kind: str
) -> None:
    c = authed(client)
    mac = "aa:bb:cc:dd:ee:f4"
    client.get(f"/pxe/{mac}")  # discovery creates the row
    client.post(f"/pxe/{mac}/inventory", json={"lshw": {}, "disks": [{"path": "/dev/sda"}]})
    store = client.app.state.machines_store  # type: ignore[attr-defined]
    store.mark_flashed(mac, "a" * 64)
    r = c.post(route, data={"mac": "AA-BB-CC-DD-EE-F4"}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == f"/ui/machines/{mac}"
    assert _events(client, kind) == [mac]
    row = store.get(mac)
    if kind == MACHINE_FLASH_REARMED:
        assert (row.flashed_at, bool(row.inventory)) == ("", True)
    else:
        assert (row.flashed_at != "", row.inventory) == (True, {})


def test_unparseable_mac_message_is_capped(client: TestClient) -> None:
    c = authed(client)
    c.post("/ui/machines/re-flash", data={"mac": "x" * 5000}, follow_redirects=False)
    page = c.get("/ui/machines").text
    assert "invalid mac" in page and "x" * 64 in page
    assert "x" * 65 not in page


def test_delete_unknown_mac_reports_no_machine(client: TestClient) -> None:
    c = authed(client)
    r = c.post("/ui/machines/delete", data={"mac": "aa:bb:cc:dd:ee:98"}, follow_redirects=False)
    assert r.status_code == 303
    page = c.get("/ui/machines").text
    assert "No machine aa:bb:cc:dd:ee:98" in page
    assert "Deleted machine" not in page


def test_delete_reports_an_unparseable_mac(client: TestClient) -> None:
    c = authed(client)
    r = c.post("/ui/machines/delete", data={"mac": "not-a-mac"}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/ui/machines"
    assert "Delete rejected: invalid mac" in c.get("/ui/machines").text
