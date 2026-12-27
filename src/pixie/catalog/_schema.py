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

import datetime
import logging
import math
import tomllib
from dataclasses import dataclass, field
from typing import Any

from pixie._util import now_iso
from pixie.images import BINDABLE_FORMATS, is_sha256_hex

_log = logging.getLogger(__name__)

# Known scalar-string fields on a catalog entry. Any key not listed here
# or consumed by the parser is kept in ``extra`` on read;
# ``serialise_catalog`` writes back its ``str`` and ``int`` values.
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
    ``ValueError`` when ``raw`` is not UTF-8 TOML or nests arrays or
    tables deeper than ``tomllib`` can parse.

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
    try:
        doc = tomllib.loads(text)
    except RecursionError as exc:
        raise ValueError("catalog.toml nests arrays or tables too deeply to parse") from exc

    version = doc.get("version")
    if version is not None and (type(version) is not int or version != 1):
        if _unstorable(version) == _TOO_DEEP:
            shown = f"a {type(version).__name__} {_TOO_DEEP}"
        else:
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
        name = _scalar_text(row.get("name")).strip()
        src = _scalar_text(row.get("src")).strip()
        fmt = _scalar_text(row.get("format")).strip()
        if not (name and src and fmt):
            missing = [k for k, v in (("name", name), ("src", src), ("format", fmt)) if not v]
            label = _clip(name) if name else f"row {index}"
            note(f"dropped {label}: no {', '.join(missing)}")
            continue
        if not src.startswith(_FETCHABLE_SCHEMES):
            note(f"dropped {_clip(name)}: src {_clip(src)} is not oras://, http:// or https://")
            continue
        sha = _scalar_text(row.get("content_sha256") or row.get("sha256")).strip().lower()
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

        netboot_src = _scalar_text(row.get("netboot_src")).strip()
        netboot_ref = _scalar_text(row.get("netboot_ref")).strip()
        if netboot_ref and not netboot_src:
            _pending_ref[name] = netboot_ref

        entry = CatalogEntry(
            name=name,
            src=src,
            format=fmt,
            arch=_scalar_text(row.get("arch")),
            description=_scalar_text(row.get("description")),
            netboot_src=netboot_src,
            content_sha256=sha,
            size_bytes=size_int,
            fetched_at=_scalar_text(row.get("fetched_at")),
            added_at=_scalar_text(row.get("added_at")) or now_iso(),
        )
        # Stash anything we haven't consumed so serialise_catalog() can
        # round-trip it.
        extra: dict[str, Any] = {}
        for k, v in row.items():
            if k in _KNOWN_STR_KEYS or k in ("netboot_ref", "size_bytes", "sha256"):
                continue
            reason = _unstorable(v)
            if reason:
                note(f"{_clip(name)}: dropped key {_clip(k)}, {reason}")
                continue
            extra[k] = _json_safe(v)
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


# ``GET /catalog`` fails to serialise a value in ``extra`` that nests
# about 250 arrays or tables; a catalog row needs far fewer than 32.
_MAX_EXTRA_DEPTH = 32
_TOO_DEEP = f"nested deeper than {_MAX_EXTRA_DEPTH} arrays or tables"
# ``json.dumps`` raises on an int of more than 4300 digits, which a TOML
# hex, octal or binary literal can give.
_TOO_BIG = "an integer outside the 64-bit range"


def _unstorable(value: Any) -> str | None:
    """Why the store cannot write ``value`` to ``extra``, or ``None``.
    Iterative, since ``tomllib`` builds a dotted key of any length
    without recursing."""
    stack = [(value, 0)]
    while stack:
        item, level = stack.pop()
        if isinstance(item, (list, dict)):
            if level == _MAX_EXTRA_DEPTH:
                return _TOO_DEEP
            children = item.values() if isinstance(item, dict) else item
            stack.extend((child, level + 1) for child in children)
        elif type(item) is int and not -(2**63) <= item < 2**63:
            return _TOO_BIG
    return None


def _scalar_text(value: Any) -> str:
    """A TOML scalar as text, a date or time as its ISO 8601 string, and
    ``""`` for a missing or false value, an array or a table, since
    ``str()`` of a table 1000 deep raises ``RecursionError`` on Python
    3.11."""
    if not value or isinstance(value, (list, dict)):
        return ""
    if isinstance(value, (datetime.date, datetime.time)):
        return value.isoformat()
    return str(value)


def _json_safe(value: Any) -> Any:
    """``value`` with each TOML date, time and datetime replaced by its
    ISO 8601 string, and each ``nan``, ``inf`` and ``-inf`` by that
    string, since the store writes ``extra`` as JSON."""
    if isinstance(value, (datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, float) and not math.isfinite(value):
        return repr(value)
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    return value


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
