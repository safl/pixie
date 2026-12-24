"""The image formats pixie can bind, and the formats fetch decompresses,
each have one definition that every reader follows."""

from __future__ import annotations

import gzip
import hashlib
import lzma
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pixie import images
from pixie.catalog import _fetcher, _schema
from pixie.catalog._fetcher import DECOMPRESSED_ON_FETCH, _decompress_to_tmpfile
from pixie.catalog._schema import CatalogEntry
from tests.conftest import authed


def test_the_catalog_reads_the_bindable_formats_from_images() -> None:
    assert _schema.BINDABLE_FORMATS is images.BINDABLE_FORMATS


@pytest.mark.parametrize("fmt", sorted(fmt for _, fmt in images._EXTENSIONS))
def test_every_disk_image_format_is_bindable(fmt: str) -> None:
    assert CatalogEntry(name="x", src="https://e/x", format=fmt).is_bindable()


def test_a_netboot_bundle_is_not_bindable() -> None:
    assert not CatalogEntry(name="x", src="https://e/x", format="tar.gz").is_bindable()


def _zstd(data: bytes) -> bytes:
    if shutil.which("zstd") is None:
        pytest.skip("zstd binary not installed")
    return subprocess.run(["zstd", "-q", "-c"], input=data, capture_output=True, check=True).stdout


_COMPRESSORS: dict[str, Callable[[bytes], bytes]] = {
    "img.gz": gzip.compress,
    "img.xz": lzma.compress,
    "img.zst": _zstd,
}


@pytest.mark.parametrize("fmt", sorted(DECOMPRESSED_ON_FETCH))
def test_fetch_decompresses_every_format_it_claims(tmp_path: Path, fmt: str) -> None:
    raw = b"raw disk bytes " * 1000
    src = tmp_path / f"disk.{fmt}"
    src.write_bytes(_COMPRESSORS[fmt](raw))

    out, sha, size = _decompress_to_tmpfile(src, fmt, tmp_path / "tmp")

    assert (out.read_bytes(), sha, size) == (raw, hashlib.sha256(raw).hexdigest(), len(raw))


@pytest.mark.parametrize(
    ("fmt", "whole_disk"),
    [
        ("img", True),
        ("img.gz", True),
        ("img.zst", True),
        ("img.xz", True),
        ("img.bz2", False),
        ("qcow2", False),
        ("tar.gz", False),
    ],
)
def test_fetch_extracts_the_rootfs_from_a_raw_or_decompressed_blob(
    fmt: str, whole_disk: bool
) -> None:
    assert (fmt in _fetcher._WHOLE_DISK_IMG_FORMATS) is whole_disk


@pytest.mark.parametrize(
    ("fmt", "advertised"),
    [
        ("img.gz", "img"),
        ("img.zst", "img"),
        ("img.xz", "img"),
        ("img", "img"),
        ("img.bz2", "img.bz2"),
        ("qcow2", "qcow2"),
    ],
)
def test_the_flash_plan_names_the_format_of_the_blob(
    client: TestClient, fmt: str, advertised: str
) -> None:
    c = authed(client)
    mac = "aa:bb:cc:dd:ee:40"
    sha = "b" * 64
    catalog = c.app.state.catalog_store  # type: ignore[attr-defined]
    catalog.upsert(CatalogEntry(name="disk", src=f"https://e/disk.{fmt}", format=fmt))
    catalog.mark_fetched("disk", content_sha256=sha, size_bytes=42)
    c.post(f"/pxe/{mac}/inventory", json={"disks": [{"path": "/dev/sda", "serial": "SN"}]})
    bound = c.put(
        f"/machines/{mac}",
        json={
            "boot_mode": "pixie-flash-once",
            "image_content_sha256": sha,
            "target_disk_serial": "SN",
        },
    )
    assert bound.status_code == 200, bound.text

    plan = client.get(f"/pxe/{mac}/plan").json()

    assert plan["mode"] == "flash"
    assert plan["format"] == advertised
