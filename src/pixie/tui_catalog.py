"""pixie catalog manifest for the TUI: loading + URL canonicalisation.

A catalog manifest (TOML) lists named images with upstream ``src``
URLs and (optional) pinned ``sha256`` digests:

.. code-block:: toml

    version = 1

    [[images]]
    name = "ubuntu-server-22.04-pixie.img.zst"
    src = "https://github.com/safl/pixie-images/releases/download/v0.1/ubuntu-22.04.img.zst"
    sha256 = "abc123..."
    format = "img.zst"

This module fetches a manifest from a path or URL, parses it with
:func:`pixie.catalog._schema.parse_catalog_toml` (the server's
parser), and canonicalises ``src`` URLs. ``image_ref_for_src``
produces the stable provenance id machine bindings target -- pure
math over the canonical URL.

Module is stdlib-only, as is :mod:`pixie.catalog._schema`, so the
live env needs no server dependencies to load a catalog.
"""

from __future__ import annotations

import hashlib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from pixie import images as _images
from pixie.catalog._schema import parse_catalog_toml


class CatalogError(Exception):
    """Raised when a catalog file fails to parse, validate, or fetch.

    The message is operator-facing: both the ``pixie`` wizard and
    pixie print it verbatim, so it uses "catalog" vocabulary to
    match the UI (the sha256-sidecar checksum file is a distinct
    "manifest" and keeps that term). Subclass only when a call
    site needs to discriminate.
    """


@dataclass(frozen=True)
class CatalogEntry:
    """One image declared in a manifest.

    ``sha256`` is optional in the schema. ``pixie --catalog``
    (portable catalog: display + flash from src) flashes from
    ``src`` without requiring a sha. Digest verification happens at
    flash time for ``oras://`` (the manifest layer digest is the
    URL); for ``http(s)://`` TLS is the in-flight guarantee. When
    ``sha256`` is set, the flash verifies the streamed bytes against
    it on the wire (see ``pixie.flash``); it is also shown in the UI.

    The schema decoupling is intentional: rolling tags (``oras://
    ...:latest``, ``github.com/.../releases/latest/download/...``)
    have no stable sha at catalog-publish time. Pre-pinning would
    freeze the catalog to whatever upstream looked like that
    afternoon, defeating the rolling-publish design.

    ``format`` overrides the extension of ``src`` when the flash
    supports it: pixie's own ``catalog.toml`` serves a ``*.img.gz``
    entry decompressed, as ``img``.
    """

    name: str
    src: str
    sha256: str | None
    format: str | None = None
    size_bytes: int | None = None
    description: str | None = None
    # Informational architecture hint (``x86_64`` / ``arm64`` / ...);
    # operator-facing display only, never used to filter or restrict
    # the flash. Explicit ``arch = "..."`` in the manifest wins;
    # otherwise inferred from ``name`` via
    # :func:`pixie.images.detect_arch_from_name`. ``None`` when neither
    # source resolves a recognised token.
    arch: str | None = None

    @property
    def ref(self) -> str:
        """Stable provenance id, derived from ``src``.

        ``image_ref_for_src(canonicalise_src(self.src))`` -- a
        64-hex sha256 over the canonical URL. Always present
        (it's pure math on ``src``); same value across processes,
        operators, and time. Distinct from ``sha256`` (which is
        the *observed content* hash and can be ``None``).

        Exposed as a property rather than a stored field so the
        invariant ``ref == image_ref_for_src(src)`` cannot drift
        -- there's no second copy to get out of sync.
        """
        return image_ref_for_src(self.src)


@dataclass(frozen=True)
class Catalog:
    """Parsed manifest. Wraps the entry list with a few lookup
    helpers; ``problems`` lists what the parser reported (dropped
    rows, an unknown version, an unresolved ``netboot_ref``).
    """

    entries: tuple[CatalogEntry, ...] = field(default_factory=tuple)
    problems: tuple[str, ...] = ()

    def by_name(self, name: str) -> CatalogEntry | None:
        for entry in self.entries:
            if entry.name == name:
                return entry
        return None

    def __iter__(self) -> Iterator[CatalogEntry]:
        return iter(self.entries)

    def __len__(self) -> int:
        return len(self.entries)


def load_bytes(raw_bytes: bytes, *, source: str = "<bytes>") -> Catalog:
    """Parse a TOML manifest from an in-memory bytes buffer through
    :func:`pixie.catalog._schema.parse_catalog_toml`, the parser the
    server uses, so the TUI and the server accept the same rows.

    ``source`` labels error messages. Raises :class:`CatalogError` when
    the bytes are not UTF-8 TOML; rows the parser drops are listed in
    :attr:`Catalog.problems`. ``arch`` falls back to
    :func:`pixie.images.detect_arch_from_name` for display.
    """
    problems: list[str] = []
    try:
        rows = parse_catalog_toml(raw_bytes, problems=problems)
    except ValueError as exc:
        raise CatalogError(f"catalog at {source} is not valid TOML: {exc}") from exc
    entries = tuple(
        CatalogEntry(
            name=row.name,
            src=row.src,
            sha256=row.content_sha256 or None,
            format=row.format,
            size_bytes=row.size_bytes or None,
            description=row.description or None,
            arch=row.arch or _images.detect_arch_from_name(row.name),
        )
        for row in rows
    )
    return Catalog(entries=entries, problems=tuple(problems))


# Cap for ``fetch_bytes`` over http(s) and oras. 4 MiB is roomy for
# a hand-edited TOML index (hundreds of entries) while keeping a
# hostile / misconfigured remote from OOMing the caller. Local-file
# reads are uncapped: the operator's own filesystem is not a hostile
# boundary.
REMOTE_CATALOG_MAX_BYTES = 4 * 1024 * 1024


def classify_source(source: str) -> str:
    """Return the dispatch kind for a catalog source: ``"path"``,
    ``"http"``, or ``"oras"``. Raises :class:`ValueError` otherwise.

    Heuristic: an explicit ``http://`` / ``https://`` / ``oras://`` /
    ``file://`` scheme dispatches by scheme. Everything else (bare
    paths like ``./catalog.toml`` or ``/etc/pixie/catalog.toml``) is
    treated as a filesystem path. ``file://`` maps to ``"path"``.
    """
    parsed = urllib.parse.urlparse(source)
    if parsed.scheme in ("http", "https"):
        if not parsed.netloc:
            raise ValueError(
                f"catalog URL missing a host: {source!r} (expected http(s)://<host>/<path>)"
            )
        return "http"
    if parsed.scheme == "oras":
        return "oras"
    if parsed.scheme in ("", "file"):
        return "path"
    raise ValueError(
        f"catalog source must be a local path or http(s):// / oras:// URL; "
        f"got scheme {parsed.scheme!r} in {source!r}"
    )


def fetch_bytes(source: str, *, timeout: float = 30.0) -> bytes:
    """Fetch a catalog TOML's raw bytes from a path / http(s) / oras source.

    Caps remote responses at :data:`REMOTE_CATALOG_MAX_BYTES`. Resolves
    ``oras://`` references through :mod:`pixie.oras` (anonymous-pull flow
    against the OCI registry). Returns the raw TOML bytes; the caller
    feeds these to :func:`load_bytes`.
    """
    kind = classify_source(source)
    if kind == "path":
        parsed = urllib.parse.urlparse(source)
        path = Path(parsed.path) if parsed.scheme == "file" else Path(source)
        return path.read_bytes()
    if kind == "oras":
        # Defer the import so callers that never use oras don't pay
        # the import cost. (``pixie.oras`` is pure-stdlib, so this is
        # mostly cosmetic, but keeps the load graph tidy.)
        from pixie import oras as _oras

        resolved = _oras.resolve_ref(source, timeout=timeout)
        req = urllib.request.Request(resolved.blob_url, headers=resolved.headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(REMOTE_CATALOG_MAX_BYTES + 1)
    else:  # kind == "http"
        with urllib.request.urlopen(source, timeout=timeout) as resp:
            raw = resp.read(REMOTE_CATALOG_MAX_BYTES + 1)
    if len(raw) > REMOTE_CATALOG_MAX_BYTES:
        raise CatalogError(
            f"catalog response from {source} exceeded "
            f"{REMOTE_CATALOG_MAX_BYTES} bytes; refusing to parse"
        )
    return bytes(raw)


def load_source(source: str, *, timeout: float = 30.0) -> Catalog:
    """Fetch + parse a catalog from any supported source.

    Convenience wrapper combining :func:`fetch_bytes` and
    :func:`load_bytes`. Used by ``pixie --catalog`` and pixie's
    catalog ingestion path.
    """
    raw = fetch_bytes(source, timeout=timeout)
    return load_bytes(raw, source=source)


# ---------------------------------------------------------------------------
# Image-ref derivation
#
# Every catalog entry has a stable identifier ``image_ref`` derived from
# its ``src`` URL. The same canonicalisation rules apply to all source
# schemes so trivial variations don't produce phantom-duplicate entries.
# See ``docs/src/reference.md`` for the locked rule tables; tests in
# ``tests/test_catalog.py`` cover every row of each table.

_HTTP_DEFAULT_PORTS = {"http": 80, "https": 443}


def _canonicalise_file(src: str) -> str:
    """Canonicalise a ``file://<root-relative-path>`` src.

    - strip the ``file://`` prefix
    - reject any ``..`` segment (no escaping image-root)
    - reject NUL bytes
    - drop ``.`` and empty path segments (collapse ``./``, ``//``,
      leading ``/``)
    - preserve case (Linux filesystems are case-sensitive)
    - reject empty result
    """
    assert src.startswith("file://")
    path = src[len("file://") :]
    if "\x00" in path:
        raise ValueError(f"file:// src contains NUL byte: {src!r}")
    segments = path.split("/")
    if any(seg == ".." for seg in segments):
        raise ValueError(f"file:// src contains '..' segment: {src!r}")
    kept = [seg for seg in segments if seg and seg != "."]
    if not kept:
        raise ValueError(f"file:// src normalises to empty path: {src!r}")
    return "file://" + "/".join(kept)


def _canonicalise_http(src: str) -> str:
    """Canonicalise an ``http://`` / ``https://`` src.

    - lower-case scheme + host
    - strip default port (``:80`` for http, ``:443`` for https)
    - preserve path / query / fragment / trailing slash / percent-
      encoding literally (servers can disambiguate by these)
    """
    parsed = urllib.parse.urlsplit(src)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"unexpected scheme {scheme!r} for http canonicaliser: {src!r}")
    host = parsed.hostname
    if not host:
        raise ValueError(f"http(s) src missing host: {src!r}")
    host = host.lower()
    netloc = host
    if parsed.port is not None and parsed.port != _HTTP_DEFAULT_PORTS[scheme]:
        netloc = f"{host}:{parsed.port}"
    return urllib.parse.urlunsplit((scheme, netloc, parsed.path, parsed.query, parsed.fragment))


def _canonicalise_oras(src: str) -> str:
    """Canonicalise an ``oras://`` src.

    - lower-case host + repository (DNS / OCI distribution spec)
    - preserve tag literally (OCI tags are case-sensitive)
    - preserve digest literally
    - validates structure via ``pixie.oras.parse_ref`` so a malformed
      ref errors here rather than mid-flash

    Lower-cases the ``<host>/<repo>`` prefix BEFORE handing to
    parse_ref so operators who type ``oras://Ghcr.IO/Owner/...``
    don't get rejected by parse_ref's lowercase-only repo regex
    (which enforces the OCI spec but is stricter than what real
    registries accept).
    """
    from pixie import oras as _oras

    body = src[len("oras://") :]
    if not body:
        raise ValueError("empty oras src")
    # Locate the tag/digest separator and lower-case only the
    # <host>/<repo> prefix; tag / digest after it keep their case.
    if "@" in body:
        idx = body.rindex("@")
    elif ":" in body:
        idx = body.rindex(":")
    else:
        # No separator -- parse_ref will reject below.
        idx = len(body)
    prefix = body[:idx].lower()
    suffix = body[idx:]
    try:
        ref = _oras.parse_ref(f"oras://{prefix}{suffix}")
    except _oras.OrasError as exc:
        raise ValueError(f"malformed oras src: {exc}") from exc
    if ref.digest is not None:
        return f"oras://{ref.host}/{ref.repository}@{ref.digest}"
    return f"oras://{ref.host}/{ref.repository}:{ref.tag}"


def canonicalise_src(src: str) -> str:
    """Return the canonical form of a catalog ``src`` URL.

    Dispatches on scheme:

    - ``file://<rel-path>``  -- root-relative; segments normalised.
    - ``http(s)://...``      -- scheme + host lower-cased; default
      port stripped.
    - ``oras://...``         -- host + repo lower-cased.

    Raises :class:`ValueError` for any other scheme or malformed
    input. The full per-scheme rule table lives in
    ``docs/src/reference.md``; tests cover every row.

    Scheme prefix matching is case-insensitive (so ``HTTPS://...``
    dispatches to the http canonicaliser, which then lower-cases
    the scheme). Other parts of each scheme have scheme-specific
    case rules in their respective helpers.
    """
    if not src:
        raise ValueError("empty src")
    lowered = src.lower()
    if lowered.startswith("file://"):
        return _canonicalise_file(src)
    if lowered.startswith(("http://", "https://")):
        return _canonicalise_http(src)
    if lowered.startswith("oras://"):
        return _canonicalise_oras(src)
    raise ValueError(f"unsupported src scheme: {src!r} (expected file://, http(s)://, or oras://)")


def image_ref_for_src(src: str) -> str:
    """Compute the ``image_ref`` for a catalog ``src``.

    Returns a 64-character lowercase hex string -- the SHA-256 of
    the canonical form of ``src`` (see :func:`canonicalise_src`).
    Same algorithm for every source kind so the catalog has a
    uniform identifier space.

    The image-ref is **stable provenance**: identical src strings
    produce identical refs across operators, machines, and time.
    It is **not** a content hash; an oras rolling tag's ref stays
    the same when the underlying content changes. The observed
    content hash lives separately in ``CatalogEntry.disk_image_sha``
    (populated on first cache).
    """
    canonical = canonicalise_src(src)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
