"""pixie catalog manifest: TOML parser + URL canonicalisation.

A catalog manifest (TOML) lists named images with upstream ``src``
URLs and (optional) pinned ``sha256`` digests:

.. code-block:: toml

    version = 1

    [[images]]
    name = "ubuntu-server-22.04-pixie.img.zst"
    src = "https://github.com/safl/pixie-images/releases/download/v0.1/ubuntu-22.04.img.zst"
    sha256 = "abc123..."
    format = "img.zst"

pixie holds no image bytes. The live env fetches each ``src``
directly; this module is the schema parser + URL canonicaliser.
``image_ref_for_src`` produces the stable provenance id
machine bindings target -- pure math over the canonical URL.

Module is stdlib-only -- ``tomllib`` is in Python 3.11+ stdlib,
``hashlib`` / ``urllib`` are too.
"""

from __future__ import annotations

import hashlib
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Self

from pixie import images as _images

# Manifest schema version this implementation understands.
SCHEMA_VERSION = 1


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

    ``format`` defaults to whatever ``pixie.images.detect_format``
    returns for ``name`` -- so a manifest entry named
    ``foo.img.zst`` doesn't need to repeat ``format = "img.zst"``.
    Operators can still set it explicitly to disambiguate or to
    name a format detection wouldn't infer (e.g. extension-less
    files served from a CDN).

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

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Self:
        for required in ("name", "src"):
            if required not in raw:
                raise CatalogError(
                    f"catalog entry missing required field: {required!r} (entry: {raw!r})"
                )
        src = str(raw["src"])
        sha: str | None = None
        if "sha256" in raw and raw["sha256"] is not None:
            sha = str(raw["sha256"]).strip().lower()
            if not _images.is_sha256_hex(sha):
                raise CatalogError(
                    f"catalog entry {raw['name']!r}: sha256 must be a 64-char "
                    f"lower-case hex string, got {sha!r}"
                )
        # Trust-but-verify: if the inbound dict carries a ``ref``
        # field, recompute it from ``src`` and reject on mismatch.
        # Catches drift between a producer's canonicalisation and
        # ours, and prevents a malformed import from binding
        # machines to bytes the operator didn't intend. Bare-text
        # ``ref`` is normalised to lower-case hex like ``sha256``.
        if "ref" in raw and raw["ref"] is not None:
            supplied_ref = str(raw["ref"]).strip().lower()
            try:
                expected_ref = image_ref_for_src(src)
            except ValueError as exc:
                raise CatalogError(
                    f"catalog entry {raw['name']!r}: cannot verify ``ref`` "
                    f"because ``src`` is malformed: {exc}"
                ) from exc
            if supplied_ref != expected_ref:
                raise CatalogError(
                    f"catalog entry {raw['name']!r}: ``ref`` mismatch: "
                    f"supplied {supplied_ref!r} but image_ref_for_src(src) "
                    f"= {expected_ref!r}. The ref must equal "
                    f"sha256(canonicalise_src(src)); either the producer's "
                    f"canonicalisation differs from ours or the entry was "
                    f"tampered with."
                )
        name = str(raw["name"])
        return cls(
            name=name,
            src=src,
            sha256=sha,
            format=raw.get("format") or _images.detect_format(Path(name)),
            size_bytes=int(raw["size_bytes"]) if raw.get("size_bytes") is not None else None,
            description=raw.get("description"),
            arch=raw.get("arch") or _images.detect_arch_from_name(name),
        )


@dataclass(frozen=True)
class Catalog:
    """Parsed manifest. Wraps the entry list with a few lookup
    helpers; otherwise just a typed container.
    """

    version: int
    entries: tuple[CatalogEntry, ...] = field(default_factory=tuple)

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
    """Parse a TOML manifest from an in-memory bytes buffer.

    Used by ``pixie.tui``'s ``--catalog`` fetcher when the catalog
    comes from HTTP / ORAS rather than a local path. ``source`` is
    a label for error messages (a URL, a label like ``<http>``);
    the bytes themselves carry no provenance.
    """
    try:
        raw = tomllib.loads(raw_bytes.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise CatalogError(f"catalog at {source} is not valid TOML: {exc}") from exc

    version = raw.get("version")
    if version != SCHEMA_VERSION:
        raise CatalogError(
            f"catalog at {source}: version={version!r}, "
            f"this pixie understands version={SCHEMA_VERSION}"
        )

    images_raw = raw.get("images", [])
    if not isinstance(images_raw, list):
        raise CatalogError(
            f"catalog at {source}: ``images`` must be an array of tables, "
            f"got {type(images_raw).__name__}"
        )

    entries: list[CatalogEntry] = []
    seen_names: set[str] = set()
    for raw_entry in images_raw:
        if not isinstance(raw_entry, dict):
            raise CatalogError(
                f"catalog at {source}: ``images`` entry must be a table, "
                f"got {type(raw_entry).__name__}"
            )
        entry = CatalogEntry.from_dict(raw_entry)
        if entry.name in seen_names:
            raise CatalogError(f"catalog at {source}: duplicate image name {entry.name!r}")
        # Contract: a catalog manifest is a PUBLISHABLE artifact -- pixie
        # serves one, the GitHub release publishes one, an operator points
        # ``pixie --catalog`` at one. ``file://`` srcs are meaningless to any
        # receiver other than the publisher's host (the path's gone the
        # moment you copy the file elsewhere), so they cannot appear in a
        # parsed catalog. Local files live in the image-root and are
        # discovered separately (``images.list_images``); they never make
        # it into a manifest.
        if entry.src.startswith("file://"):
            raise CatalogError(
                f"catalog at {source}: entry {entry.name!r} has ``file://`` src "
                f"({entry.src!r}); catalog manifests carry only remote sources "
                f"(oras:// / http:// / https://) so the file is meaningful to a "
                f"receiver. Local files belong in the image-root, not a manifest."
            )
        seen_names.add(entry.name)
        entries.append(entry)

    return Catalog(version=version, entries=tuple(entries))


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
