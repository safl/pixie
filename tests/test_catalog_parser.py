"""One catalog.toml parser serves the server and the live-env TUI: a bad
row is dropped with a reason, and the rest of the catalog loads."""

from __future__ import annotations

import http.server
import io
import logging
import threading
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from markupsafe import escape
from rich.console import Console

from pixie import tui_catalog
from pixie.catalog import bundled_catalog_bytes
from pixie.catalog._schema import CatalogEntry, parse_catalog_toml
from pixie.tui import _app
from tests.conftest import authed

_SHA = "ab" * 32
_OTHER_SHA = "cd" * 32

_MIXED = f"""
version = 2

[[images]]
name = "good"
src = "https://example.com/good.img.gz"
format = "img.gz"
sha256 = "{_SHA.upper()}"
size_bytes = 1234
description = "kept"
arch = "arm64"

[[images]]
name = "[red]local[/red]"
src = "file:///srv/local.img.gz"
format = "img.gz"

[[images]]
name = "bad-sha"
src = "https://example.com/bad.img.gz"
format = "img.gz"
sha256 = "abc123"

[[images]]
name = "good"
src = "https://example.com/second.img.gz"
format = "img.gz"

[[images]]
name = "no-format.img.zst"
src = "https://example.com/no-format.img.zst"

[[images]]
name = "[bold]markup[/bold] x86_64"
src = "oras://ghcr.io/example/markup:latest"
format = "img.gz"
""".encode()

_REASONS = [
    "unknown version=2; parsing anyway",
    "dropped '[red]local[/red]': src 'file:///srv/local.img.gz' is not oras://, "
    "http:// or https://",
    "dropped 'bad-sha': sha256 'abc123' is not 64 hex digits",
    "dropped a second row named 'good'",
    "dropped 'no-format.img.zst': no format",
]


def _row(**fields: str) -> bytes:
    """A version 1 catalog with one row of string fields."""
    lines = ["version = 1", "[[images]]"] + [f'{k} = "{v}"' for k, v in fields.items()]
    return ("\n".join(lines) + "\n").encode()


def _parse(raw: bytes) -> tuple[list[CatalogEntry], list[str]]:
    problems: list[str] = []
    return parse_catalog_toml(raw, problems=problems), problems


def test_parser_drops_each_bad_row_with_a_reason(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="pixie.catalog._schema")

    entries, problems = _parse(_MIXED)

    assert [e.name for e in entries] == ["good", "[bold]markup[/bold] x86_64"]
    assert entries[0].src == "https://example.com/good.img.gz"
    assert entries[0].content_sha256 == _SHA
    assert problems == _REASONS
    assert caplog.records == []


def test_parser_logs_the_reasons_when_the_caller_collects_none(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="pixie.catalog._schema")

    parse_catalog_toml(_MIXED)

    assert [r.getMessage() for r in caplog.records] == [f"catalog.toml: {r}" for r in _REASONS]


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (b'images = { name = "x" }\n', "images is a dict, not an array of tables"),
        (b'images = ["x"]\n', "dropped row 1: a str, not a table"),
        (b"", "no [[images]] rows; is this a catalog.toml?"),
        (b"[tool.foo]\nx = 1\n", "no [[images]] rows; is this a catalog.toml?"),
        (b"version = 1\n", "no [[images]] rows"),
    ],
)
def test_parser_reports_a_document_without_usable_rows(body: bytes, reason: str) -> None:
    assert _parse(body) == ([], [reason])


@pytest.mark.parametrize("literal", ["true", "1.0", '"1"', "2"])
def test_parser_reports_a_version_other_than_the_integer_1(literal: str) -> None:
    body = f'version = {literal}\n[[images]]\nname = "a"\nsrc = "https://e/a"\nformat = "img"\n'
    version = tomllib.loads(f"v = {literal}")["v"]

    entries, problems = _parse(body.encode())

    assert [e.name for e in entries] == ["a"]
    assert problems == [f"unknown version={version!r}; parsing anyway"]


@pytest.mark.parametrize("literal", [f'"{"v" * 5000}"', f"[{', '.join(['1'] * 2000)}]"])
def test_parser_clips_a_long_version(literal: str) -> None:
    body = f'version = {literal}\n[[images]]\nname = "a"\nsrc = "https://e/a"\nformat = "img"\n'
    shown = repr(tomllib.loads(f"v = {literal}")["v"])[:80] + "..."

    assert _parse(body.encode())[1] == [f"unknown version={shown}; parsing anyway"]


@pytest.mark.parametrize(
    "src", ["FILE:///x/a", "file:/x/a", "ftp://x/a", "/srv/a.img", "HTTPS://e/a", "ORAS://g/x:y"]
)
def test_parser_drops_a_src_no_reader_can_fetch(src: str) -> None:
    entries, problems = _parse(_row(name="a", src=src, format="img"))
    assert entries == []
    assert problems == [f"dropped 'a': src {src!r} is not oras://, http:// or https://"]


@pytest.mark.parametrize("src", ["https://e/A", "oras://ghcr.io/x:Y", "http://e/a"])
def test_parser_keeps_a_fetchable_src_as_written(src: str) -> None:
    entries, problems = _parse(_row(name="a", src=src, format="img"))
    assert [e.src for e in entries] == [src]
    assert problems == []


def test_parser_checks_every_sha256_character_and_clips_long_values() -> None:
    hex_but_g = "g" + "a" * 63
    _, problems = _parse(_row(name="a", src="https://e/a", format="img", sha256=hex_but_g))
    assert problems == [f"dropped 'a': sha256 {hex_but_g!r} is not 64 hex digits"]

    _, problems = _parse(_row(name="n" * 500, src="https://e/a", format="img", sha256="z" * 500))
    assert problems == [
        f"dropped {'n' * 80 + '...'!r}: sha256 {'z' * 80 + '...'!r} is not 64 hex digits"
    ]


def test_parser_prefers_content_sha256_over_sha256() -> None:
    entries, _ = _parse(
        _row(name="a", src="https://e/a", format="img", sha256=_SHA, content_sha256=_OTHER_SHA)
    )
    assert entries[0].content_sha256 == _OTHER_SHA


@pytest.mark.parametrize(("size", "expected"), [("inf", 0), ("-5", 0), ("nan", 0), ("7", 7)])
def test_parser_clamps_size_bytes(size: str, expected: int) -> None:
    body = f'[[images]]\nname = "a"\nsrc = "https://e/a"\nformat = "img"\nsize_bytes = {size}\n'
    entries, problems = _parse(body.encode())
    assert [e.size_bytes for e in entries] == [expected]
    assert problems == []


def test_parser_keeps_toml_dates_and_times_in_extra_as_iso_8601_strings() -> None:
    body = (
        b'[[images]]\nname = "a"\nsrc = "https://e/a"\nformat = "img"\n'
        b"built = 2026-01-02T03:04:05Z\nday = 2026-01-02\nat = 03:04:05\n"
        b"local = 2026-01-02T03:04:05\nlist = [2026-01-02, 1, true]\n"
        b'meta = { when = 03:04:05, who = "x", n = 1.5 }\n'
        b"nan = nan\ninf = +inf\nninf = -inf\nadded_at = 2026-01-02T03:04:05Z\n"
    )
    entries, problems = _parse(body)

    assert problems == []
    assert entries[0].extra == {
        "built": "2026-01-02T03:04:05+00:00",
        "day": "2026-01-02",
        "at": "03:04:05",
        "local": "2026-01-02T03:04:05",
        "list": ["2026-01-02", 1, True],
        "meta": {"when": "03:04:05", "who": "x", "n": 1.5},
        "nan": "nan",
        "inf": "inf",
        "ninf": "-inf",
    }
    assert entries[0].added_at == "2026-01-02T03:04:05+00:00"


def _nested(depth: int) -> str:
    return "[" * depth + "1" + "]" * depth


def test_parser_drops_an_extra_key_nested_deeper_than_32_levels() -> None:
    body = (
        '[[images]]\nname = "a"\nsrc = "https://e/a"\nformat = "img"\n'
        f"ok = {_nested(32)}\ndeep = {_nested(33)}\n"
        f"table = {'{ t = ' * 33}1{' }' * 33}\n"
    ).encode()
    entries, problems = _parse(body)

    assert sorted(entries[0].extra) == ["ok"]
    assert problems == [
        "'a': dropped key 'deep', nested deeper than 32 arrays or tables",
        "'a': dropped key 'table', nested deeper than 32 arrays or tables",
    ]


@pytest.mark.parametrize(
    "key", ["x", "added_at", "fetched_at", "description", "arch", "netboot_src"]
)
def test_parser_reads_a_dotted_key_of_1000_parts(key: str) -> None:
    # tomllib on Python 3.11 to 3.13 raises on a key of more than 1000
    # parts, and str() of a table 1000 deep raises RecursionError on 3.11.
    dotted = ".".join([key] + ["k"] * 999)
    body = f'[[images]]\nname = "a"\nsrc = "https://e/a"\nformat = "img"\n{dotted} = 1\n'
    entries, problems = _parse(body.encode())
    e = entries[0]
    assert e.extra == {}
    assert (e.fetched_at, e.description, e.arch, e.netboot_src) == ("", "", "", "")
    assert e.added_at.endswith("Z")
    expected = ["'a': dropped key 'x', nested deeper than 32 arrays or tables"]
    assert problems == (expected if key == "x" else [])


def test_parser_reports_a_version_nested_deeper_than_32_levels() -> None:
    body = "version." + ".".join(["k"] * 999) + ' = 1\n[[images]]\nname = "a"\n'
    assert _parse(body.encode())[1][0] == (
        "unknown version=a dict nested deeper than 32 arrays or tables; parsing anyway"
    )


def test_parser_drops_an_extra_key_with_an_integer_outside_64_bits() -> None:
    body = (
        '[[images]]\nname = "a"\nsrc = "https://e/a"\nformat = "img"\n'
        f"ok = [{2**63 - 1}, {-(2**63)}]\nbig = 0x{'f' * 4000}\n"
        f"nested = {{ a = [0x{'f' * 16}] }}\nedge = {2**63}\n"
    )
    entries, problems = _parse(body.encode())

    assert entries[0].extra == {"ok": [2**63 - 1, -(2**63)]}
    assert problems == [
        "'a': dropped key 'big', an integer outside the 64-bit range",
        "'a': dropped key 'nested', an integer outside the 64-bit range",
        "'a': dropped key 'edge', an integer outside the 64-bit range",
    ]


def test_parser_raises_value_error_on_nesting_tomllib_cannot_parse() -> None:
    body = f'[[images]]\nname = "a"\nsrc = "https://e/a"\nformat = "img"\nx = {_nested(2000)}\n'
    with pytest.raises(ValueError, match="nests arrays or tables too deeply"):
        _parse(body.encode())
    with pytest.raises(tui_catalog.CatalogError, match="too deeply"):
        tui_catalog.load_bytes(body.encode())


def test_tui_loads_the_rows_the_server_keeps() -> None:
    catalog = tui_catalog.load_bytes(_MIXED, source="test")

    assert [e.name for e in catalog.entries] == ["good", "[bold]markup[/bold] x86_64"]
    good, markup = catalog.entries
    assert (good.sha256, good.format, good.size_bytes, good.description, good.arch) == (
        _SHA,
        "img.gz",
        1234,
        "kept",
        "arm64",
    )
    assert markup.sha256 is None
    assert markup.size_bytes is None
    assert markup.arch == "x86_64"
    assert list(catalog.problems) == _REASONS


def test_tui_raises_on_bytes_that_are_not_toml() -> None:
    with pytest.raises(tui_catalog.CatalogError, match="catalog at test is not valid TOML"):
        tui_catalog.load_bytes(b"[[images]\n", source="test")
    with pytest.raises(tui_catalog.CatalogError, match="catalog at test is not valid TOML"):
        tui_catalog.load_bytes(b"\xff\xfe", source="test")


def test_tui_and_server_read_the_bundled_catalog_alike() -> None:
    raw = bundled_catalog_bytes()
    server, problems = _parse(raw)
    tui = tui_catalog.load_bytes(raw).entries

    assert problems == []
    assert [(e.name, e.src, e.format, e.content_sha256 or None) for e in server] == [
        (e.name, e.src, e.format, e.sha256) for e in tui
    ]


def _wizard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: bytes) -> _app.PixieTui:
    source = tmp_path / "catalog.toml"
    source.write_bytes(body)
    monkeypatch.setenv("PIXIE_IMAGE_ROOT", str(tmp_path / "images"))
    tui = _app.PixieTui(catalog=str(source))
    tui._console = Console(file=io.StringIO(), width=300, highlight=False)
    return tui


def _printed(tui: _app.PixieTui, stage: int) -> str:
    out = tui._console.file
    assert isinstance(out, io.StringIO)
    out.seek(0)
    out.truncate()
    tui._print_header(stage=stage)
    return out.getvalue()


def test_the_wizard_prints_the_problems_on_the_image_pick_screen_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = _MIXED.replace(b'name = "bad-sha"', b'name = ":warning: bad-sha"')
    tui = _wizard(tmp_path, monkeypatch, body)
    tui._refresh_images()

    text = _printed(tui, stage=2)
    for reason in _REASONS:
        shown = reason.replace("'bad-sha'", "':warning: bad-sha'")
        assert f"catalog: {shown}" in text
    assert "catalog load failed" not in text
    assert f"catalog: {_REASONS[0]}" not in _printed(tui, stage=3)

    # A reload that fails must not leave the previous catalog's problems up.
    (tmp_path / "catalog.toml").write_bytes(b"[[images]\n")
    tui._refresh_images()
    text = _printed(tui, stage=2)
    assert "catalog load failed" in text
    assert f"catalog: {_REASONS[0]}" not in text


def test_the_wizard_counts_the_problems_past_ten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = "".join(
        f'[[images]]\nname = "r{i}"\nsrc = "file:///x"\nformat = "img"\n' for i in range(13)
    )
    tui = _wizard(tmp_path, monkeypatch, f"version = 1\n{rows}".encode())
    tui._refresh_images()

    text = _printed(tui, stage=2)
    assert text.count("catalog: dropped") == 10
    assert "catalog: 3 more problem(s) not shown" in text


class _CatalogServer(http.server.ThreadingHTTPServer):
    body: bytes


class _CatalogHandler(http.server.BaseHTTPRequestHandler):
    server: _CatalogServer

    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", str(len(self.server.body)))
        self.end_headers()
        self.wfile.write(self.server.body)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def catalog_server() -> Iterator[_CatalogServer]:
    server = _CatalogServer(("127.0.0.1", 0), _CatalogHandler)
    server.body = _MIXED
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def _import(client: TestClient, server: _CatalogServer, *, follow: bool = True) -> Any:
    url = f"http://127.0.0.1:{server.server_address[1]}/catalog.toml"
    return authed(client).post("/ui/catalog/import", data={"url": url}, follow_redirects=follow)


def _import_events(client: TestClient) -> list[dict[str, Any]]:
    return client.get("/events", params={"kind": "catalog.import.ok"}).json()["events"]


def test_import_lists_the_parser_problems(
    client: TestClient, catalog_server: _CatalogServer
) -> None:
    page = _import(client, catalog_server)

    names = [e["name"] for e in client.get("/catalog").json()["entries"]]
    assert sorted(names) == sorted(["good", "[bold]markup[/bold] x86_64"])
    assert _import_events(client)[0]["details"]["problems"] == _REASONS
    expected = (
        "Imported 2 source(s) (2 new). Hit Fetch on a row to download its bytes. "
        f"5 problem(s): {_REASONS[0]}; {_REASONS[1]}; "
        "the catalog.import.ok event on the Events page lists more."
    )
    assert f'<div class="alert alert-warning">{escape(expected)}</div>' in page.text

    events_page = client.get("/ui/events").text
    assert "5 problem(s)</summary>" in events_page
    for reason in _REASONS:
        assert f"<li>{escape(reason)}</li>" in events_page


def test_import_names_both_problems_when_there_are_two(
    client: TestClient, catalog_server: _CatalogServer
) -> None:
    catalog_server.body = (
        b'version = 1\n[[images]]\nname = "a"\nsrc = "https://e/a"\nformat = "img"\n'
        b'[[images]]\nname = "a"\nsrc = "https://e/b"\nformat = "img"\n'
        b'[[images]]\nname = "c"\nsrc = "file:///c"\nformat = "img"\n'
    )

    page = _import(client, catalog_server)

    expected = (
        "Imported 1 source(s) (1 new). Hit Fetch on a row to download its bytes. "
        "2 problem(s): dropped a second row named 'a'; "
        "dropped 'c': src 'file:///c' is not oras://, http:// or https://"
    )
    assert f'<div class="alert alert-warning">{escape(expected)}</div>' in page.text


def test_import_keeps_the_flash_cookie_under_4_kib(
    client: TestClient, catalog_server: _CatalogServer
) -> None:
    # Astral characters cost the most cookie bytes, and names and srcs
    # this long are only bounded by the flash's cut of each reason.
    wide = "\U0001f600" * 200
    rows = "".join(
        f'[[images]]\nname = "{wide}{i}"\nsrc = "{wide}"\nformat = "img"\n' for i in range(150)
    )
    catalog_server.body = f"version = 1\n{rows}".encode()

    response = _import(client, catalog_server, follow=False)

    assert len(response.headers["set-cookie"]) < 4096
    details = _import_events(client)[0]["details"]
    assert (len(details["problems"]), details["problem_count"]) == (100, 150)
    assert "first 100 of 150 problem(s)</summary>" in client.get("/ui/events").text


_SHA_A = "a" * 64
_SHA_B = "b" * 64


def _entry(client: TestClient, name: str) -> dict[str, Any]:
    entries = client.get("/catalog").json()["entries"]
    return next(e for e in entries if e["name"] == name)


def _pinned_row(src: str, fmt: str = "img", sha: str = _SHA_B) -> bytes:
    """One row as another pixie's /catalog.toml lists a fetched entry."""
    return (
        f'version = 1\n[[images]]\nname = "x"\nsrc = "{src}"\nformat = "{fmt}"\n'
        f'sha256 = "{sha}"\nsize_bytes = 123\nfetched_at = "2026-01-01T00:00:00Z"\n'
    ).encode()


_MAC = "aa:bb:cc:dd:ee:01"


def _fetched_row(client: TestClient, src: str = "https://e/x.img", fmt: str = "img") -> None:
    """A fetched row ``x`` with sha _SHA_A that a machine is bound to."""
    store = client.app.state.catalog_store  # type: ignore[attr-defined]
    store.upsert(
        CatalogEntry(
            name="x",
            src=src,
            format=fmt,
            added_at="t0",
            netboot_src="https://e/old-bundle",
            extra={"old_key": "o"},
        )
    )
    store.mark_fetched("x", content_sha256=_SHA_A, size_bytes=7)
    machines = client.app.state.machines_store  # type: ignore[attr-defined]
    machines.upsert_binding(_MAC, boot_mode="nbdboot-ephemeral", image_content_sha256=_SHA_A)


def _bound_image(client: TestClient) -> dict[str, Any]:
    image: dict[str, Any] = authed(client).get(f"/machines/{_MAC}/info").json()["binding"]["image"]
    return image


def test_import_of_a_pinned_sha256_leaves_a_new_row_unfetched(
    client: TestClient, catalog_server: _CatalogServer
) -> None:
    catalog_server.body = _pinned_row("https://e/x.img")
    page = _import(client, catalog_server)

    entry = _entry(client, "x")
    assert entry["fetched"] is False
    assert "content_sha256" not in entry
    assert "size_bytes" not in entry
    assert "fetched_at" not in entry
    assert "download the bytes for this entry" in page.text


@pytest.mark.parametrize("pinned", [False, True])
def test_reimport_keeps_the_fetch_state_of_an_unchanged_row(
    pinned: bool, client: TestClient, catalog_server: _CatalogServer
) -> None:
    _fetched_row(client)
    before = _entry(client, "x")
    pin = f'sha256 = "{_SHA_B}"\nsize_bytes = 123\n' if pinned else ""
    catalog_server.body = (
        'version = 1\n[[images]]\nname = "x"\nsrc = "https://e/x.img"\nformat = "img"\n'
        f'description = "new"\nnetboot_src = "https://e/new-bundle"\nnew_key = "n"\n{pin}'
    ).encode()
    page = _import(client, catalog_server)

    entry = _entry(client, "x")
    assert entry["content_sha256"] == _SHA_A
    assert entry["size_bytes"] == 7
    assert entry["fetched_at"] == before["fetched_at"]
    assert entry["added_at"] == "t0"
    assert entry["description"] == "new"
    assert entry["netboot_src"] == "https://e/new-bundle"
    assert entry["extra"] == {"new_key": "n"}
    assert _bound_image(client) == {"sha256": _SHA_A, "name": "x"}
    assert "Imported 1 source(s) (0 new)." in page.text
    assert _import_events(client)[0]["details"]["new"] == 0


def test_reimport_keeps_the_fetch_state_when_the_toml_pins_the_rows_sha(
    client: TestClient, catalog_server: _CatalogServer
) -> None:
    """Importing a pixie's own /catalog.toml lists a fetched oras:// row
    under its blob URL and served format, with the row's sha."""
    _fetched_row(client, src="oras://r/x:latest", fmt="img.gz")
    blob_url = f"http://pixie/b/{_SHA_A}/x"
    catalog_server.body = _pinned_row(blob_url, "img", sha=_SHA_A)
    _import(client, catalog_server)

    entry = _entry(client, "x")
    assert (entry["src"], entry["format"]) == (blob_url, "img")
    assert (entry["content_sha256"], entry["size_bytes"]) == (_SHA_A, 7)
    assert _bound_image(client) == {"sha256": _SHA_A, "name": "x"}


@pytest.mark.parametrize(
    ("src", "fmt"), [("https://e/other.img", "img"), ("https://e/x.img", "img.gz")]
)
def test_reimport_clears_the_fetch_state_when_src_or_format_changes(
    src: str, fmt: str, client: TestClient, catalog_server: _CatalogServer
) -> None:
    _fetched_row(client)
    client.app.state.fetch_states["x"] = {"state": "error", "error": "404"}  # type: ignore[attr-defined]
    catalog_server.body = _pinned_row(src, fmt)
    _import(client, catalog_server)

    entry = _entry(client, "x")
    assert entry["fetched"] is False
    assert (entry["src"], entry["format"]) == (src, fmt)
    assert "size_bytes" not in entry
    assert "fetched_at" not in entry
    assert entry["added_at"] == "t0"
    assert "x" not in client.app.state.fetch_states  # type: ignore[attr-defined]


def test_reimport_keeps_a_running_fetchs_status(
    client: TestClient, catalog_server: _CatalogServer
) -> None:
    _fetched_row(client)
    running = {"state": "fetching"}
    client.app.state.fetch_states["x"] = running  # type: ignore[attr-defined]
    catalog_server.body = _pinned_row("https://e/other.img")
    _import(client, catalog_server)

    assert client.app.state.fetch_states["x"] is running  # type: ignore[attr-defined]


def test_reimport_keeps_the_fetch_status_of_a_kept_row(
    client: TestClient, catalog_server: _CatalogServer
) -> None:
    _fetched_row(client)
    status = {"state": "error", "error": "404"}
    client.app.state.fetch_states["x"] = status  # type: ignore[attr-defined]
    catalog_server.body = _row(name="x", src="https://e/x.img", format="img")
    _import(client, catalog_server)

    assert client.app.state.fetch_states["x"] is status  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("src", "fmt"), [("https://e/b", "img"), (None, "img.gz")], ids=["src", "format"]
)
@pytest.mark.parametrize("pipeline", ["run_fetch", "stream_bytes_to_blob"])
def test_a_fetch_that_an_import_overtook_fails_and_marks_nothing(
    pipeline: str, src: str | None, fmt: str, tmp_path: Path
) -> None:
    from pixie.catalog._fetcher import FetchError, stream_bytes_to_blob
    from pixie.catalog._routes import run_fetch
    from pixie.catalog._store import CatalogStore
    from tests.test_fetch_progress import _spawn_server

    server, url, _thread = _spawn_server()
    events: list[str] = []
    states: dict[str, dict[str, Any]] = {}
    try:
        store = CatalogStore(tmp_path)
        snapshot = CatalogEntry(name="x", src=url, format="img")
        store.upsert(snapshot)
        changed = CatalogEntry(name="x", src=src or url, format=fmt)
        assert store.import_entry(changed) == "reset"
        with pytest.raises(FetchError, match="changed or removed during the fetch"):
            if pipeline == "run_fetch":
                run_fetch(
                    name="x",
                    entry=snapshot,
                    store=store,
                    states=states,
                    log_emit=lambda kind, **kw: events.append(kind),
                )
            else:
                stream_bytes_to_blob(b"bytes", snapshot, store)
    finally:
        server.shutdown()
        server.server_close()

    entry = store.get_entry("x")
    assert entry is not None
    assert (entry.src, entry.format, entry.content_sha256) == (changed.src, fmt, "")
    if pipeline == "run_fetch":
        assert states["x"]["state"] == "error"
        assert events == ["catalog.fetch.failed"]


@pytest.mark.parametrize("change", ["import", "unfetched"])
def test_a_fetch_of_a_fetched_row_that_changed_fails(change: str, tmp_path: Path) -> None:
    """The fetcher's fast path, which returns without downloading when
    the snapshot is fetched and its blob is on disk, checks the row too:
    an Import can reset it, and "delete blob but keep the entry" clears
    its sha."""
    from pixie.catalog._fetcher import FetchError, stream_bytes_to_blob
    from pixie.catalog._routes import run_fetch
    from pixie.catalog._store import CatalogStore

    store = CatalogStore(tmp_path)
    store.upsert(CatalogEntry(name="x", src="https://e/a.img", format="img"))
    stream_bytes_to_blob(
        b"bytes", CatalogEntry(name="x", src="https://e/a.img", format="img"), store
    )
    snapshot = store.get_entry("x")
    assert snapshot is not None and snapshot.is_fetched()
    if change == "import":
        store.import_entry(CatalogEntry(name="x", src="https://e/b.img", format="img"))
    else:
        store.mark_unfetched("x")
    events: list[str] = []
    states: dict[str, dict[str, Any]] = {}
    with pytest.raises(FetchError, match="changed or removed during the fetch"):
        run_fetch(
            name="x",
            entry=snapshot,
            store=store,
            states=states,
            log_emit=lambda kind, **kw: events.append(kind),
        )
    assert states["x"]["state"] == "error"
    assert events == ["catalog.fetch.failed"]


def test_a_fetch_whose_row_was_deleted_leaves_no_status(tmp_path: Path) -> None:
    from pixie.catalog._fetcher import FetchError
    from pixie.catalog._routes import run_fetch
    from pixie.catalog._store import CatalogStore
    from tests.test_fetch_progress import _spawn_server

    server, url, _thread = _spawn_server()
    states: dict[str, dict[str, Any]] = {}
    try:
        store = CatalogStore(tmp_path)
        snapshot = CatalogEntry(name="x", src=url, format="img")
        store.upsert(snapshot)
        store.delete("x")
        with pytest.raises(FetchError, match="changed or removed during the fetch"):
            run_fetch(name="x", entry=snapshot, store=store, states=states)
    finally:
        server.shutdown()
        server.server_close()
    assert states == {}


@pytest.mark.parametrize("change", ["import", "import-then-fetched", "unfetched", "delete"])
def test_a_fetch_whose_row_changed_after_it_was_marked_fetched_reports_no_done(
    change: str, client: TestClient, catalog_server: _CatalogServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An Import that resets the row, a delete of its blob or of the row,
    between ``mark_fetched`` and the status write leaves the row without
    the fetched bytes, so the fetch must not report ``done``."""
    from pixie.catalog import _fetcher
    from pixie.catalog._fetcher import FetchError, stream_bytes_to_blob
    from pixie.catalog._routes import claim_fetch_slot, run_fetch

    state = client.app.state  # type: ignore[attr-defined]
    snapshot = CatalogEntry(name="x", src="https://e/x.img", format="img")
    state.catalog_store.upsert(snapshot)

    def fetch_then_change(entry, store, progress=None):  # type: ignore[no-untyped-def]
        result = stream_bytes_to_blob(b"bytes", entry, store)
        if change.startswith("import"):
            catalog_server.body = _row(name="x", src="https://e/other.img", format="img")
            _import(client, catalog_server)
            if change == "import-then-fetched":
                store.mark_fetched("x", content_sha256=_SHA_A, size_bytes=1)
        elif change == "unfetched":
            store.mark_unfetched("x")
        else:
            assert (
                authed(client).delete("/catalog/entries", params={"name": "x"}).status_code == 204
            )
        return result

    monkeypatch.setattr(_fetcher, "fetch", fetch_then_change)
    fetch_id = claim_fetch_slot(state.fetch_states, "x")
    with pytest.raises(FetchError, match="changed or removed during the fetch"):
        run_fetch(
            name="x",
            entry=snapshot,
            store=state.catalog_store,
            states=state.fetch_states,
            log_emit=state.events_log.emit,
            fetch_id=fetch_id,
        )

    assert not state.events_log.list(kind="catalog.fetch.done")
    assert state.events_log.list(kind="catalog.fetch.failed")
    if change != "delete":
        assert state.fetch_states["x"]["state"] == "error"
    else:
        assert "x" not in state.fetch_states


def test_a_fetch_reports_done_after_an_import_that_pins_the_fetched_sha(
    client: TestClient, catalog_server: _CatalogServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Import keeps the fetch fields of a row whose ``sha256`` it pins,
    even with another ``src``, so the row still holds the fetched bytes."""
    import hashlib

    from pixie.catalog import _fetcher
    from pixie.catalog._fetcher import stream_bytes_to_blob
    from pixie.catalog._routes import claim_fetch_slot, run_fetch

    state = client.app.state  # type: ignore[attr-defined]
    snapshot = CatalogEntry(name="x", src="https://e/x.img", format="img")
    state.catalog_store.upsert(snapshot)

    def fetch_then_import(entry, store, progress=None):  # type: ignore[no-untyped-def]
        result = stream_bytes_to_blob(b"bytes", entry, store)
        sha = hashlib.sha256(b"bytes").hexdigest()
        catalog_server.body = _pinned_row("https://mirror/x.img", sha=sha)
        _import(client, catalog_server)
        return result

    monkeypatch.setattr(_fetcher, "fetch", fetch_then_import)
    fetch_id = claim_fetch_slot(state.fetch_states, "x")
    run_fetch(
        name="x",
        entry=snapshot,
        store=state.catalog_store,
        states=state.fetch_states,
        log_emit=state.events_log.emit,
        fetch_id=fetch_id,
    )

    assert state.fetch_states["x"]["state"] == "done"
    assert state.events_log.list(kind="catalog.fetch.done")
    assert _entry(client, "x")["src"] == "https://mirror/x.img"


def test_a_status_drop_waits_until_the_done_event_is_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An Import that resets the row just after the fetch's check drops
    the ``done`` status, and its own event follows the ``done`` event."""
    from pixie.catalog import _fetcher
    from pixie.catalog._fetcher import stream_bytes_to_blob
    from pixie.catalog._routes import claim_fetch_slot, drop_fetch_state, run_fetch
    from pixie.catalog._store import CatalogStore

    store = CatalogStore(tmp_path)
    entry = CatalogEntry(name="x", src="https://e/x.img", format="img")
    store.upsert(entry)
    states: dict[str, dict[str, Any]] = {}
    fetch_id = claim_fetch_slot(states, "x")
    monkeypatch.setattr(
        _fetcher,
        "fetch",
        lambda entry, store, progress=None: stream_bytes_to_blob(b"b", entry, store),
    )
    drop = threading.Thread(target=drop_fetch_state, args=(states, "x"))
    waited: list[bool] = []

    def log_emit(kind: str, **kw: Any) -> None:
        drop.start()
        drop.join(0.2)
        waited.append(drop.is_alive())

    run_fetch(
        name="x", entry=entry, store=store, states=states, log_emit=log_emit, fetch_id=fetch_id
    )
    drop.join(5)

    assert waited == [True]
    assert "x" not in states


def test_a_fetch_whose_done_event_cannot_be_logged_keeps_the_done_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    from pixie.catalog import _fetcher
    from pixie.catalog._fetcher import stream_bytes_to_blob
    from pixie.catalog._routes import claim_fetch_slot, run_fetch
    from pixie.catalog._store import CatalogStore

    store = CatalogStore(tmp_path)
    entry = CatalogEntry(name="x", src="https://e/x.img", format="img")
    store.upsert(entry)
    states: dict[str, dict[str, Any]] = {}
    fetch_id = claim_fetch_slot(states, "x")
    monkeypatch.setattr(
        _fetcher,
        "fetch",
        lambda entry, store, progress=None: stream_bytes_to_blob(b"b", entry, store),
    )

    def log_emit(kind: str, **kw: Any) -> None:
        raise sqlite3.OperationalError("database is locked")

    with pytest.raises(sqlite3.OperationalError):
        run_fetch(
            name="x", entry=entry, store=store, states=states, log_emit=log_emit, fetch_id=fetch_id
        )
    assert states["x"]["state"] == "done"


def test_import_of_a_new_row_drops_a_stale_fetch_status(
    client: TestClient, catalog_server: _CatalogServer
) -> None:
    client.app.state.fetch_states["x"] = {"state": "error", "error": "old"}  # type: ignore[attr-defined]
    catalog_server.body = _row(name="x", src="https://e/x.img", format="img")
    _import(client, catalog_server)

    assert "x" not in client.app.state.fetch_states  # type: ignore[attr-defined]


@pytest.mark.parametrize("shared", [False, True])
def test_an_overtaken_bundle_fetch_removes_its_unpacked_files(shared: bool, tmp_path: Path) -> None:
    """The Images page lists blobs only, so an unpacked bundle no row
    holds would stay on disk with nothing to delete it from."""
    import hashlib

    from pixie.catalog._fetcher import FetchError, stream_bytes_to_blob
    from pixie.catalog._store import CatalogStore
    from tests.test_catalog_api import _tiny_bundle_bytes

    payload = _tiny_bundle_bytes()
    sha = hashlib.sha256(payload).hexdigest()
    store = CatalogStore(tmp_path)
    if shared:
        store.upsert(CatalogEntry(name="other", src="https://e/o.tgz", format="tar.gz"))
        store.mark_fetched("other", content_sha256=sha, size_bytes=len(payload))
    snapshot = CatalogEntry(name="x", src="https://e/a.tgz", format="tar.gz")
    store.upsert(snapshot)
    store.import_entry(CatalogEntry(name="x", src="https://e/b.tgz", format="tar.gz"))
    if shared:
        store.artifact_dir(sha).mkdir(parents=True)
    with pytest.raises(FetchError, match="changed or removed during the fetch"):
        stream_bytes_to_blob(payload, snapshot, store)
    assert store.artifact_dir(sha).is_dir() is shared


@pytest.mark.parametrize("change", ["src", "format", "shared", "kept"])
def test_import_that_resets_a_bundle_removes_its_unpacked_files(
    change: str, client: TestClient, catalog_server: _CatalogServer
) -> None:
    """The Images page lists blobs only, so an unpacked bundle no row
    holds after the reset would stay on disk with nothing to delete it
    from. A bundle another row holds, or that the Import keeps, stays."""
    import hashlib

    from pixie.catalog._fetcher import stream_bytes_to_blob
    from tests.test_catalog_api import _tiny_bundle_bytes

    store = client.app.state.catalog_store  # type: ignore[attr-defined]
    payload = _tiny_bundle_bytes()
    sha = hashlib.sha256(payload).hexdigest()
    bundle = CatalogEntry(name="x", src="https://e/a.tgz", format="tar.gz")
    store.upsert(bundle)
    stream_bytes_to_blob(payload, bundle, store)
    if change == "shared":
        store.upsert(CatalogEntry(name="other", src="https://e/o.tgz", format="tar.gz"))
        store.mark_fetched("other", content_sha256=sha, size_bytes=len(payload))
    assert store.artifact_dir(sha).is_dir()

    if change == "format":
        catalog_server.body = _row(name="x", src="https://e/a.tgz", format="img")
    elif change == "kept":
        catalog_server.body = _row(name="x", src="https://e/a.tgz", format="tar.gz")
    else:
        catalog_server.body = _row(name="x", src="https://e/b.tgz", format="tar.gz")
    _import(client, catalog_server)

    assert _entry(client, "x")["fetched"] is (change == "kept")
    assert store.artifact_dir(sha).is_dir() is (change in ("shared", "kept"))


def test_import_that_resets_an_unfetched_bundle_keeps_the_other_bundles(
    client: TestClient, catalog_server: _CatalogServer
) -> None:
    import hashlib

    from pixie.catalog._fetcher import stream_bytes_to_blob
    from tests.test_catalog_api import _tiny_bundle_bytes

    store = client.app.state.catalog_store  # type: ignore[attr-defined]
    payload = _tiny_bundle_bytes()
    fetched = CatalogEntry(name="other", src="https://e/o.tgz", format="tar.gz")
    store.upsert(fetched)
    stream_bytes_to_blob(payload, fetched, store)
    store.upsert(CatalogEntry(name="x", src="https://e/a.tgz", format="tar.gz"))
    catalog_server.body = _row(name="x", src="https://e/b.tgz", format="tar.gz")
    _import(client, catalog_server)

    assert store.artifact_dir(hashlib.sha256(payload).hexdigest()).is_dir()


def test_import_that_fails_after_a_reset_removes_the_reset_bundles_files(
    client: TestClient, catalog_server: _CatalogServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib
    import sqlite3

    from pixie.catalog._fetcher import stream_bytes_to_blob
    from tests.test_catalog_api import _tiny_bundle_bytes

    store = client.app.state.catalog_store  # type: ignore[attr-defined]
    payload = _tiny_bundle_bytes()
    bundle = CatalogEntry(name="x", src="https://e/a.tgz", format="tar.gz")
    store.upsert(bundle)
    stream_bytes_to_blob(payload, bundle, store)
    import_entry = store.import_entry

    def fail_on_y(entry: CatalogEntry, cleared: list[str] | None = None) -> str:
        if entry.name == "y":
            raise sqlite3.OperationalError("database is locked")
        return import_entry(entry, cleared)

    monkeypatch.setattr(store, "import_entry", fail_on_y)
    catalog_server.body = (
        _row(name="x", src="https://e/b.tgz", format="tar.gz")
        + b'[[images]]\nname = "y"\nsrc = "https://e/y.img"\nformat = "img"\n'
    )
    with pytest.raises(sqlite3.OperationalError):
        _import(client, catalog_server)

    assert not store.artifact_dir(hashlib.sha256(payload).hexdigest()).exists()


def test_a_bundle_fetch_whose_files_an_import_removed_fails(
    client: TestClient, catalog_server: _CatalogServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Row ``y`` fetches the bundle row ``x`` holds. An Import that resets
    ``x`` after ``y`` unpacked but before ``y`` is marked fetched removes
    the files, so ``y`` must not be marked fetched without them."""
    import hashlib

    from pixie.catalog import _fetcher
    from pixie.catalog._fetcher import FetchError, stream_bytes_to_blob
    from tests.test_catalog_api import _tiny_bundle_bytes

    store = client.app.state.catalog_store  # type: ignore[attr-defined]
    payload = _tiny_bundle_bytes()
    sha = hashlib.sha256(payload).hexdigest()
    x = CatalogEntry(name="x", src="https://e/a.tgz", format="tar.gz")
    store.upsert(x)
    stream_bytes_to_blob(payload, x, store)
    y = CatalogEntry(name="y", src="https://e/y.tgz", format="tar.gz")
    store.upsert(y)
    record = _fetcher._record_fetch

    def import_then_record(*args, **kwargs):  # type: ignore[no-untyped-def]
        catalog_server.body = _row(name="x", src="https://e/b.tgz", format="tar.gz")
        _import(client, catalog_server)
        record(*args, **kwargs)

    monkeypatch.setattr(_fetcher, "_record_fetch", import_then_record)
    with pytest.raises(FetchError, match="unpacked netboot bundle was removed during the fetch"):
        stream_bytes_to_blob(payload, y, store)

    assert _entry(client, "y")["fetched"] is False
    assert not store.artifact_dir(sha).exists()


def test_a_bundle_fetch_waits_for_a_removal_in_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    from pixie.catalog import _fetcher
    from pixie.catalog._fetcher import FetchError, remove_unused_artifacts, stream_bytes_to_blob
    from pixie.catalog._store import CatalogStore
    from tests.test_catalog_api import _tiny_bundle_bytes

    store = CatalogStore(tmp_path)
    payload = _tiny_bundle_bytes()
    sha = hashlib.sha256(payload).hexdigest()
    x = CatalogEntry(name="x", src="https://e/a.tgz", format="tar.gz")
    store.upsert(x)
    stream_bytes_to_blob(payload, x, store)
    store.import_entry(CatalogEntry(name="x", src="https://e/b.tgz", format="tar.gz"))
    y = CatalogEntry(name="y", src="https://e/y.tgz", format="tar.gz")
    store.upsert(y)

    errors: list[str] = []

    def record_y() -> None:
        try:
            _fetcher._record_fetch(store, y, sha, len(payload))
        except FetchError as exc:
            errors.append(str(exc))

    recorder = threading.Thread(target=record_y)
    in_use = store.content_shas_in_use
    waited: list[bool] = []

    def in_use_then_record() -> set[str]:
        shas = in_use()
        recorder.start()
        recorder.join(0.2)
        waited.append(recorder.is_alive())
        return shas

    monkeypatch.setattr(store, "content_shas_in_use", in_use_then_record)
    remove_unused_artifacts(store, sha)
    recorder.join(5)

    assert waited == [True]
    assert errors and "unpacked netboot bundle was removed" in errors[0]
    entry = store.get_entry("y")
    assert entry is not None and not entry.is_fetched()


def test_import_entry_reports_the_sha_a_reset_clears(tmp_path: Path) -> None:
    from pixie.catalog._store import CatalogStore

    store = CatalogStore(tmp_path)
    cleared: list[str] = []
    store.import_entry(CatalogEntry(name="x", src="https://e/a.img", format="img"), cleared)
    store.mark_fetched("x", content_sha256=_SHA_A, size_bytes=1)
    store.import_entry(CatalogEntry(name="x", src="https://e/a.img", format="img"), cleared)
    assert cleared == []
    store.import_entry(CatalogEntry(name="x", src="https://e/b.img", format="img"), cleared)
    store.import_entry(CatalogEntry(name="x", src="https://e/c.img", format="img"), cleared)
    assert cleared == [_SHA_A]


def test_import_entry_waits_for_another_processs_write(tmp_path: Path) -> None:
    """A write committed by another connection between import_entry's
    read and its write must not be overwritten with the stale row."""
    import sqlite3
    import time

    from pixie.catalog._store import CatalogStore

    store = CatalogStore(tmp_path)
    store.upsert(CatalogEntry(name="x", src="https://e/x.img", format="img"))
    other = sqlite3.connect(str(store.db_path), timeout=5.0)
    other.execute("BEGIN IMMEDIATE")
    other.execute("UPDATE catalog_entries SET content_sha256 = ? WHERE name = 'x'", (_SHA_A,))
    outcome: list[str] = []
    t = threading.Thread(
        target=lambda: outcome.append(
            store.import_entry(CatalogEntry(name="x", src="https://e/x.img", format="img"))
        )
    )
    t.start()
    time.sleep(0.3)
    assert outcome == []
    other.commit()
    other.close()
    t.join(timeout=5)

    assert outcome == ["kept"]
    entry = store.get_entry("x")
    assert entry is not None
    assert entry.content_sha256 == _SHA_A


def test_import_stores_every_row_when_one_has_a_toml_datetime(
    client: TestClient, catalog_server: _CatalogServer
) -> None:
    catalog_server.body = (
        b'version = 1\n[[images]]\nname = "a"\nsrc = "https://e/a"\nformat = "img"\n'
        b'[[images]]\nname = "b"\nsrc = "https://e/b"\nformat = "img"\n'
        b"built = 2026-01-02T03:04:05Z\n"
        b'[[images]]\nname = "c"\nsrc = "https://e/c"\nformat = "img"\n'
    )

    _import(client, catalog_server)

    names = sorted(e["name"] for e in client.get("/catalog").json()["entries"])
    assert names == ["a", "b", "c"]
    assert _entry(client, "b")["extra"] == {"built": "2026-01-02T03:04:05+00:00"}
    assert _import_events(client)[0]["details"]["count"] == 3


def test_import_drops_a_deeply_nested_key_and_lists_the_catalog(
    client: TestClient, catalog_server: _CatalogServer
) -> None:
    catalog_server.body = (
        'version = 1\n[[images]]\nname = "a"\nsrc = "https://e/a"\nformat = "img"\n'
        f"ok = {_nested(32)}\ndeep = {_nested(300)}\n"
    ).encode()

    _import(client, catalog_server)

    response = client.get("/catalog")
    assert response.status_code == 200
    assert sorted(response.json()["entries"][0]["extra"]) == ["ok"]
    assert _import_events(client)[0]["details"]["problems"] == [
        "'a': dropped key 'deep', nested deeper than 32 arrays or tables"
    ]


def test_import_of_nesting_tomllib_cannot_parse_reports_the_failure(
    client: TestClient, catalog_server: _CatalogServer
) -> None:
    catalog_server.body = f"x = {_nested(2000)}\n".encode()

    page = _import(client, catalog_server)

    assert "Import failed: catalog.toml nests arrays or tables too deeply" in page.text
    failed = client.get("/events", params={"kind": "catalog.import.failed"}).json()["events"]
    assert len(failed) == 1


def test_import_stores_every_row_when_one_has_a_4000_digit_integer(
    client: TestClient, catalog_server: _CatalogServer
) -> None:
    catalog_server.body = (
        'version = 1\n[[images]]\nname = "a"\nsrc = "https://e/a"\nformat = "img"\n'
        f'[[images]]\nname = "b"\nsrc = "https://e/b"\nformat = "img"\nbig = 0x{"f" * 4000}\n'
        '[[images]]\nname = "c"\nsrc = "https://e/c"\nformat = "img"\n'
    ).encode()

    _import(client, catalog_server)

    names = sorted(e["name"] for e in client.get("/catalog").json()["entries"])
    assert names == ["a", "b", "c"]
    assert _import_events(client)[0]["details"]["problems"] == [
        "'b': dropped key 'big', an integer outside the 64-bit range"
    ]


def test_a_fetch_without_a_claim_claims_the_slot_and_stops_writing_once_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The live-env setup calls run_fetch without claim_fetch_slot."""
    from pixie.catalog import _fetcher
    from pixie.catalog._fetcher import FetchError
    from pixie.catalog._routes import run_fetch
    from pixie.catalog._store import CatalogStore

    store = CatalogStore(tmp_path)
    entry = CatalogEntry(name="x", src="https://e/x.img", format="img")
    store.upsert(entry)
    states: dict[str, dict[str, Any]] = {}
    seen: list[str] = []

    def fake_fetch(entry, store, progress=None):  # type: ignore[no-untyped-def]
        seen.append(states["x"]["state"])
        states.pop("x")  # the entry's status was dropped, as a delete does
        progress({"phase": "downloading", "bytes_downloaded": 1})
        raise FetchError("404")

    monkeypatch.setattr(_fetcher, "fetch", fake_fetch)
    with pytest.raises(FetchError):
        run_fetch(name="x", entry=entry, store=store, states=states)

    assert seen == ["fetching"]
    assert states == {}


def test_a_fetch_without_a_claim_leaves_a_held_claim_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pixie.catalog import _fetcher
    from pixie.catalog._fetcher import FetchError
    from pixie.catalog._routes import claim_fetch_slot, run_fetch
    from pixie.catalog._store import CatalogStore

    store = CatalogStore(tmp_path)
    entry = CatalogEntry(name="x", src="https://e/x.img", format="img")
    store.upsert(entry)
    states: dict[str, dict[str, Any]] = {}
    held = claim_fetch_slot(states, "x")

    def fake_fetch(entry, store, progress=None):  # type: ignore[no-untyped-def]
        progress({"phase": "downloading", "bytes_downloaded": 1})
        raise FetchError("404")

    monkeypatch.setattr(_fetcher, "fetch", fake_fetch)
    with pytest.raises(FetchError):
        run_fetch(name="x", entry=entry, store=store, states=states)

    assert states["x"]["fetch_id"] == held
    assert states["x"]["state"] == "fetching"
    assert "phase" not in states["x"]


def test_unchanged_status_is_not_recorded_or_dropped_over_a_fetch_in_flight() -> None:
    from pixie.catalog._routes import claim_fetch_slot, drop_fetch_state, mark_unchanged

    states: dict[str, dict[str, Any]] = {}
    held = claim_fetch_slot(states, "x")

    assert mark_unchanged(states, "x", _SHA_A) is False
    drop_fetch_state(states, "x", only="unchanged")
    assert states["x"]["fetch_id"] == held

    states["y"] = {"state": "error", "error": "404"}
    drop_fetch_state(states, "y", only="unchanged")
    assert states["y"]["state"] == "error"

    assert mark_unchanged(states, "z", _SHA_A) is True
    drop_fetch_state(states, "z", only="unchanged")
    assert "z" not in states


def test_a_fetch_without_a_claim_reports_done_after_the_claim_holder_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fetch without a claim marked the row fetched, so the row's
    status must not stay the claim holder's error."""
    from pixie.catalog import _fetcher
    from pixie.catalog._fetcher import FetchResult
    from pixie.catalog._routes import claim_fetch_slot, run_fetch
    from pixie.catalog._store import CatalogStore

    store = CatalogStore(tmp_path)
    entry = CatalogEntry(name="x", src="https://e/x.img", format="img")
    store.upsert(entry)
    states: dict[str, dict[str, Any]] = {}
    claim_fetch_slot(states, "x")

    def fake_fetch(entry, store, progress=None):  # type: ignore[no-untyped-def]
        progress({"phase": "downloading", "bytes_downloaded": 1})
        assert states["x"].get("phase") is None  # no progress over the held claim
        states["x"] = {"state": "error", "error": "manual fetch failed"}
        store.mark_fetched("x", content_sha256=_SHA_A, size_bytes=1)
        return FetchResult(name="x", content_sha256=_SHA_A, size_bytes=1, format="img")

    monkeypatch.setattr(_fetcher, "fetch", fake_fetch)
    run_fetch(name="x", entry=entry, store=store, states=states)

    assert states["x"]["state"] == "done"


def test_a_fetch_without_a_claim_that_succeeds_leaves_a_fetch_in_flight_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pixie.catalog import _fetcher
    from pixie.catalog._fetcher import FetchResult
    from pixie.catalog._routes import claim_fetch_slot, run_fetch
    from pixie.catalog._store import CatalogStore

    store = CatalogStore(tmp_path)
    entry = CatalogEntry(name="x", src="https://e/x.img", format="img")
    store.upsert(entry)
    states: dict[str, dict[str, Any]] = {}
    held = claim_fetch_slot(states, "x")

    def fake_fetch(entry, store, progress=None):  # type: ignore[no-untyped-def]
        store.mark_fetched("x", content_sha256=_SHA_A, size_bytes=1)
        return FetchResult(name="x", content_sha256=_SHA_A, size_bytes=1, format="img")

    monkeypatch.setattr(_fetcher, "fetch", fake_fetch)
    run_fetch(name="x", entry=entry, store=store, states=states)

    assert states["x"]["fetch_id"] == held
    assert states["x"]["state"] == "fetching"


def test_a_fetch_without_a_claim_writes_no_status_once_the_entry_was_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pixie.catalog import _fetcher
    from pixie.catalog._fetcher import FetchError, FetchResult
    from pixie.catalog._routes import claim_fetch_slot, run_fetch
    from pixie.catalog._store import CatalogStore

    store = CatalogStore(tmp_path)
    entry = CatalogEntry(name="x", src="https://e/x.img", format="img")
    store.upsert(entry)
    states: dict[str, dict[str, Any]] = {}
    claim_fetch_slot(states, "x")

    def fake_fetch(entry, store, progress=None):  # type: ignore[no-untyped-def]
        store.mark_fetched("x", content_sha256=_SHA_A, size_bytes=1)
        store.delete("x")
        states.pop("x")  # the delete routes drop the status after the row
        return FetchResult(name="x", content_sha256=_SHA_A, size_bytes=1, format="img")

    monkeypatch.setattr(_fetcher, "fetch", fake_fetch)
    with pytest.raises(FetchError, match="changed or removed during the fetch"):
        run_fetch(name="x", entry=entry, store=store, states=states)

    assert states == {}
