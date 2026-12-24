"""Catalog entry schema + TOML parse/serialize.

A catalog entry captures what the operator staged and what pixie
learned about it after Fetch. Two entry shapes share the schema:

**Disk-image entry** (``format`` in ``BINDABLE_FORMATS``): flashable
onto a target disk and mountable over NBD for nbdboot. May carry a
``netboot_src`` URL pointing at a sibling netboot-bundle entry.

**Netboot-bundle entry** (``format = "tar.gz"``): a build-time
extract of vmlinuz + initrd + manifest.json from a disk image, so
image-native nbdboot serves the image's own kernel. Fetched entries
of this shape unpack into
``<state_dir>/artifacts/<content_sha256>/``.

Cross-references between the two shapes are by URL (``netboot_src``),
NOT by name. The name-based ``netboot_ref`` field that older nosi
tags shipped is resolved on read to the named sibling's ``src`` and
is not written back.
"""

from __future__ import annotations

import logging
import tomllib
from dataclasses import dataclass, field
from typing import Any

from pixie._util import now_iso
from pixie.images import is_sha256_hex

_log = logging.getLogger(__name__)

# Formats that pixie can flash to a target disk (via the flash engine
# in a later PR) and serve over NBD for nbdboot. Netboot bundles carry
# ``tar.gz`` and land in a different serving path (artifacts, not
# blobs).
BINDABLE_FORMATS: frozenset[str] = frozenset(
    {"img", "img.gz", "img.zst", "img.xz", "img.bz2", "qcow2"}
)

# Known scalar-string fields on a catalog entry. Anything else in the
# TOML gets dropped on write (silently); on read it's kept in
# ``extra`` so a future pixie can round-trip fields it doesn't yet
# know about.
_KNOWN_STR_KEYS: tuple[str, ...] = (
    "name",
    "src",
    "resolved_src",
    "format",
    "arch",
    "description",
    "netboot_src",
    "content_sha256",
    "fetched_at",
    "added_at",
)


@dataclass
class CatalogEntry:
    """One row in the operator's image library.

    ``name`` is the natural key + display label. ``src`` is the fetch
    URL (``oras://`` or ``https://``). ``format`` decides which post-
    fetch pipeline runs. ``netboot_src``, when set on a disk-image
    entry, is the URL of a sibling netboot-bundle entry -- pixie
    resolves it by URL match against the catalog's ``src`` field, no
    name-string comparison.

    Fields written by the operator at add time: ``name``, ``src``,
    ``format``, ``arch``, ``description``, ``netboot_src``. Fields
    populated by the fetch pipeline: ``content_sha256``,
    ``size_bytes``, ``fetched_at``. ``added_at`` is set at add time.
    """

    name: str
    src: str
    format: str
    arch: str = ""
    description: str = ""
    netboot_src: str = ""
    content_sha256: str = ""
    size_bytes: int = 0
    fetched_at: str = ""
    added_at: str = field(default_factory=now_iso)
    # Unknown TOML keys we round-trip so a future pixie schema addition
    # (or an operator-hand-edited catalog with fields we don't parse)
    # survives.
    extra: dict[str, Any] = field(default_factory=dict)

    def is_fetched(self) -> bool:
        return bool(self.content_sha256)

    def is_bindable(self) -> bool:
        """True iff the format is a disk image pixie can flash or
        serve over NBD. Netboot bundles return False."""
        return self.format in BINDABLE_FORMATS

    @property
    def bindable(self) -> bool:
        """Attribute-style alias of :meth:`is_bindable` so Jinja
        templates + ``getattr(entry, 'bindable', False)`` filters
        work without the ``()`` call. Same value; do not diverge."""
        return self.is_bindable()

    @property
    def fetched(self) -> bool:
        """Attribute-style alias of :meth:`is_fetched` for the same
        Jinja / getattr convenience as :attr:`bindable`."""
        return self.is_fetched()

    def to_dict(self) -> dict[str, Any]:
        """JSON-serialisable view. Skips zero-y fields so the JSON
        stays compact + easy to grep."""
        out: dict[str, Any] = {
            "name": self.name,
            "src": self.src,
            "format": self.format,
            "added_at": self.added_at,
        }
        for key in ("arch", "description", "netboot_src", "content_sha256", "fetched_at"):
            val = getattr(self, key)
            if val:
                out[key] = val
        if self.size_bytes:
            out["size_bytes"] = self.size_bytes
        out["fetched"] = self.is_fetched()
        out["bindable"] = self.is_bindable()
        if self.extra:
            out["extra"] = self.extra
        return out


# Schemes a catalog reader can fetch: the server's fetcher and the
# live env's flash both accept these, in lower case only, and nothing
# else.
_FETCHABLE_SCHEMES = ("oras://", "http://", "https://")


def _clip(value: str, limit: int = 80) -> str:
    """``repr`` of ``value``, cut to ``limit`` characters, for a problem
    string that may be shown on a tty or in a cookie-backed banner."""
    return repr(value if len(value) <= limit else value[:limit] + "...")


def parse_catalog_toml(
    raw: bytes | str, *, problems: list[str] | None = None
) -> list[CatalogEntry]:
    """Parse a nosi-shaped ``catalog.toml`` into ``CatalogEntry``
    objects. The server's seed and Import and the live-env TUI all read
    catalogs through this function.

    A row is dropped when it is not a table, lacks ``name``, ``src`` or
    ``format``, has a ``src`` whose scheme is not ``oras://``,
    ``http://`` or ``https://``, has a ``sha256`` / ``content_sha256``
    that is not 64 hex digits, or repeats an earlier row's name. A
    document with no ``[[images]]`` rows, an unknown ``version`` and an
    unresolved ``netboot_ref`` are reported too, without dropping
    anything. Each report is appended to ``problems`` when the caller
    passes a list, and logged as a warning otherwise. Raises
    ``ValueError`` (``TOMLDecodeError`` or ``UnicodeDecodeError``) when
    ``raw`` is not UTF-8 TOML.

    Backward-compat: an entry with ``netboot_ref = "<name-string>"``
    (older nosi tags) has the ref resolved to the named sibling's src
    within the same catalog; a ref to an absent entry leaves
    ``netboot_src`` empty and is reported.
    """

    def note(reason: str) -> None:
        if problems is None:
            _log.warning("catalog.toml: %s", reason)
        else:
            problems.append(reason)

    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    doc = tomllib.loads(text)

    version = doc.get("version")
    if version is not None and (type(version) is not int or version != 1):
        shown = repr(version)
        if len(shown) > 80:
            shown = shown[:80] + "..."
        note(f"unknown version={shown}; parsing anyway")

    rows = doc.get("images", [])
    if not isinstance(rows, list):
        note(f"images is a {type(rows).__name__}, not an array of tables")
        return []
    if not rows:
        hint = "" if "version" in doc else "; is this a catalog.toml?"
        note(f"no [[images]] rows{hint}")
        return []

    entries: list[CatalogEntry] = []
    seen: set[str] = set()
    # Legacy netboot_ref (name-string) capture: nosi's published
    # catalog.toml uses ``netboot_ref = "<sibling entry name>"``
    # rather than the URL-based ``netboot_src``. Pixie's nbdboot
    # renderer resolves the pair through ``netboot_src`` only, so a
    # name-based ref would leave every nbdboot bind unrenderable.
    # Capture the ref during the first pass, then resolve name ->
    # src through the just-parsed set below.
    _pending_ref: dict[str, str] = {}
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            note(f"dropped row {index}: a {type(row).__name__}, not a table")
            continue
        name = str(row.get("name") or "").strip()
        src = str(row.get("src") or "").strip()
        fmt = str(row.get("format") or "").strip()
        if not (name and src and fmt):
            missing = [k for k, v in (("name", name), ("src", src), ("format", fmt)) if not v]
            label = _clip(name) if name else f"row {index}"
            note(f"dropped {label}: no {', '.join(missing)}")
            continue
        if not src.startswith(_FETCHABLE_SCHEMES):
            note(f"dropped {_clip(name)}: src {_clip(src)} is not oras://, http:// or https://")
            continue
        sha = str(row.get("content_sha256") or row.get("sha256") or "").strip().lower()
        if sha and not is_sha256_hex(sha):
            note(f"dropped {_clip(name)}: sha256 {_clip(sha)} is not 64 hex digits")
            continue
        if name in seen:
            note(f"dropped a second row named {_clip(name)}")
            continue
        seen.add(name)

        size_bytes = row.get("size_bytes") or 0
        try:
            size_int = max(int(size_bytes), 0)
        except (TypeError, ValueError, OverflowError):
            size_int = 0

        netboot_src = str(row.get("netboot_src") or "").strip()
        netboot_ref = str(row.get("netboot_ref") or "").strip()
        if netboot_ref and not netboot_src:
            _pending_ref[name] = netboot_ref

        entry = CatalogEntry(
            name=name,
            src=src,
            format=fmt,
            arch=str(row.get("arch") or ""),
            description=str(row.get("description") or ""),
            netboot_src=netboot_src,
            content_sha256=sha,
            size_bytes=size_int,
            fetched_at=str(row.get("fetched_at") or ""),
            added_at=str(row.get("added_at") or now_iso()),
        )
        # Stash anything we haven't consumed so serialize() can round-trip it.
        extra = {
            k: v
            for k, v in row.items()
            if k not in _KNOWN_STR_KEYS and k not in ("netboot_ref", "size_bytes", "sha256")
        }
        if extra:
            entry.extra = extra
        entries.append(entry)

    # Second pass: resolve legacy netboot_ref (name -> URL) against
    # entries in this same batch. A ref that names an absent entry is
    # reported and leaves netboot_src empty (renderer surfaces a
    # readable "unavailable" plan; better than a silent orphan).
    if _pending_ref:
        by_name = {e.name: e.src for e in entries}
        for entry in entries:
            ref = _pending_ref.get(entry.name)
            if not ref:
                continue
            resolved = by_name.get(ref)
            if resolved:
                entry.netboot_src = resolved
            else:
                note(
                    f"{_clip(entry.name)}: netboot_ref {_clip(ref)} names no entry in "
                    "this catalog; netboot_src left empty"
                )
    return entries


def serialise_catalog(entries: list[CatalogEntry]) -> bytes:
    """Serialise entries back to TOML matching the nosi shape.

    Hand-rolled emitter (no ``tomli_w`` dep): the schema is flat, and a
    conservative "known keys only" emitter beats surprising an operator
    with re-quoted strings from a general TOML writer.
    """
    lines: list[str] = ["version = 1", ""]
    for e in entries:
        lines.append("[[images]]")
        for key in (
            "name",
            "src",
            "format",
            "arch",
            "description",
            "netboot_src",
            "content_sha256",
            "fetched_at",
            "added_at",
        ):
            val = getattr(e, key, "") or ""
            if not val:
                continue
            escaped = str(val).replace("\\", "\\\\").replace('"', '\\"')
            lines.append(f'{key} = "{escaped}"')
        if e.size_bytes:
            lines.append(f"size_bytes = {e.size_bytes}")
        for key, val in e.extra.items():
            # Only round-trip scalar strings/ints; anything else came
            # from an unusual source and we don't want to reformat it.
            if isinstance(val, str):
                escaped = val.replace("\\", "\\\\").replace('"', '\\"')
                lines.append(f'{key} = "{escaped}"')
            elif isinstance(val, int):
                lines.append(f"{key} = {val}")
        lines.append("")
    return "\n".join(lines).encode("utf-8")
