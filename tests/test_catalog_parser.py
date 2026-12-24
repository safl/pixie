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
    tui._print_header(stage=stage, title="test")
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
