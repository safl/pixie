"""Image catalog discovery.

Recognises the supported on-disk image formats (``.qcow2``, ``.img``,
``.img.zst``, ``.img.xz``, ``.img.gz``, ``.img.bz2``) and lists them
under a configured image root.

Format-choice rationale: pixie-shipped images all use **gzip** for
universal flasher / OS / tooling support. The flash code accepts
**any** of ``.img``, ``.img.zst``, ``.img.xz``, ``.img.gz``,
``.img.bz2`` for operator-supplied images so format choice is
not forced on operators with their own pipelines.

- The **USB stick image** ships as ``.iso.gz``. Operators write
  it host-side via Etcher / Rufus / Raspberry Pi Imager, which
  decompress .gz natively (xz tripped Etcher's bundled
  decompressor regardless of how the file was shaped; gzip has
  no equivalent quirk). Stick prep is a one-shot, host-side cost.
  Universal flasher compat wins for media written once during
  setup; zstd's flash-time-decompression edge is irrelevant for a
  one-shot write -- the per-job reflash hot path applies to
  operator-supplied target images, not to pixie-shipped artifacts.
- Operators running per-job CI reflash on a fast disk can pick
  ``.img.zst`` for their own images and the flash code will
  stream-decompress at zstd's ~800-1500 MB/s. zstd's only
  downside is the version-cliff in some host-side flasher
  ecosystems, which doesn't apply to pixie's flash code -- it
  shells out to the system ``zstd`` binary, which is universal
  on Linux.
- Decompression speed ranking (rough): zstd > gzip > xz > bzip2.
  Pick based on workload: gzip for one-shot delivery, zstd for
  hot-path reflash.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Default image root. Operators override via the ``PIXIE_IMAGE_ROOT``
# environment variable. The USB live stick mounts the PIXIE_IMAGES
# partition here.
DEFAULT_IMAGE_ROOT = Path("/var/lib/pixie/images")

# Supported extensions, ordered most-specific first so multi-suffix
# variants (``.img.zst``, ``.img.xz``, ``.img.gz``, ``.img.bz2``)
# win over the bare ``.img``.
_EXTENSIONS: tuple[tuple[str, str], ...] = (
    (".img.zst", "img.zst"),
    (".img.xz", "img.xz"),
    (".img.gz", "img.gz"),
    (".img.bz2", "img.bz2"),
    (".qcow2", "qcow2"),
    (".img", "img"),
)

# Extensions explicitly NOT supported by the single-stream flash
# pipeline. Tarballs wrap the actual image inside per-file headers;
# decompressing the gzip/xz layer doesn't yield raw image bytes,
# it yields a tar stream. dd'ing that into a target disk would
# write tar headers into the MBR. Operators with these files must
# extract first (``tar -xzf foo.tar.gz`` etc.) and drop the
# resulting .img onto PIXIE_IMAGES.
_TARBALL_HINT_EXTS: tuple[str, ...] = (
    ".tar.gz",
    ".tar.xz",
    ".tar.bz2",
    ".tar.zst",
    ".tgz",
    ".txz",
    ".tbz2",
    ".tzst",
)


def is_tarball_extension(name: str) -> bool:
    """Return True if ``name`` looks like a tar archive that pixie
    cannot flash directly (caller should hint the operator to
    extract first)."""
    lower = name.lower()
    return any(lower.endswith(ext) for ext in _TARBALL_HINT_EXTS)


@dataclass(frozen=True)
class Image:
    """A discovered image file. Plain bytes-on-disk metadata only.

    ``sha256`` is the lower-case hex SHA-256 of the image bytes when
    a cached value is available (sidecar ``.sha256`` file or
    in-memory). ``None`` means "no sidecar present"; callers compute
    on demand if they need it.

    ``arch`` is an informational architecture hint (``x86_64`` /
    ``arm64`` / etc.) derived from the filename via
    :func:`detect_arch_from_name`. Never restricts flash eligibility
    -- pixie writes whatever bytes the operator points at; arch is a
    display-only column so the operator can see at a glance what
    platform an image targets. ``None`` when the filename carries
    no recognised arch token.
    """

    name: str
    path: Path
    format: str
    size_bytes: int
    sha256: str | None = None
    arch: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "path": str(self.path),
            "format": self.format,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "arch": self.arch,
        }


def default_image_root() -> Path:
    """Resolve the configured image root.

    Precedence: ``PIXIE_IMAGE_ROOT`` env var, then ``DEFAULT_IMAGE_ROOT``.
    """
    env = os.environ.get("PIXIE_IMAGE_ROOT")
    return Path(env) if env else DEFAULT_IMAGE_ROOT


# Formats pixie can flash or serve as an NBD-backed root disk. Everything
# in ``_EXTENSIONS`` is a raw-disk container the flash pipeline knows
# how to stream through ``dd``. Not a superset: entries the catalog
# ships as sidecars for a different consumer (e.g. ``tar.gz`` netboot
# bundles that pixie's catalog fetcher unpacks into ``artifacts/<sha>/``
# for the iPXE renderer) are deliberately absent so the operator
# picker + machine-binding gate exclude them. ``CatalogEntry.is_bindable``
# reads this set, so a row added to ``_EXTENSIONS`` makes the format
# bindable; flashing it still needs a decoder branch in ``pixie.flash``.
BINDABLE_FORMATS: frozenset[str] = frozenset(fmt for _, fmt in _EXTENSIONS)


def detect_format(path: Path) -> str | None:
    """Return the image format identifier for ``path``, or ``None``."""
    name = path.name.lower()
    for ext, fmt in _EXTENSIONS:
        if name.endswith(ext):
            return fmt
    return None


# Filename arch tokens, mapped to a canonical short name. Order
# matters: scan the LONGEST tokens first so ``x86_64`` wins over a
# spurious match on ``x86`` in (say) ``x86_64-thing``. The canonical
# names match what ``uname -m`` reports on Linux for the same
# platform, so the displayed value lines up with what an operator
# sees logging into a flashed target.
_ARCH_TOKENS: tuple[tuple[str, str], ...] = (
    ("x86_64", "x86_64"),
    ("x86-64", "x86_64"),
    ("aarch64", "arm64"),
    ("amd64", "x86_64"),
    ("arm64", "arm64"),
    ("armhf", "arm"),
    ("armv7l", "arm"),
    ("armv6l", "armv6"),
    ("riscv64", "riscv64"),
    ("ppc64le", "ppc64le"),
    ("s390x", "s390x"),
    ("i686", "i386"),
    ("i386", "i386"),
)


def detect_arch_from_name(name: str) -> str | None:
    """Best-effort architecture hint from an image filename.

    Returns a canonical short arch name (matching ``uname -m`` on
    Linux: ``x86_64``, ``arm64``, ``i386``, ``arm``, ``riscv64``,
    etc.) or ``None`` when nothing is recognised.

    Pure substring match, case-insensitive, longest token first.
    Informational only -- callers do not filter or restrict based
    on it (pixie writes whatever bytes the operator points at).
    Common token forms map to one canonical:

    * ``amd64`` / ``x86_64`` / ``x86-64`` -> ``x86_64``
    * ``arm64`` / ``aarch64`` -> ``arm64``
    * ``armhf`` / ``armv7l`` -> ``arm``
    """
    lower = name.lower()
    for token, canonical in _ARCH_TOKENS:
        if token in lower:
            return canonical
    return None


def list_images(root: Path) -> list[Image]:
    """List supported images directly under ``root`` (non-recursive).

    Reads any cached SHA from the sidecar ``<file>.sha256`` if
    present (cheap; an operator may have computed it via
    ``sha256sum > <file>.sha256``). Does NOT compute SHA on the fly
    -- multi-GiB hashing on every listing would be punishing; this
    is for the ``pixie`` CLI's USB-stick scan path where O(1) listing
    matters.
    """
    if not root.exists() or not root.is_dir():
        return []

    out: list[Image] = []
    for p in sorted(root.iterdir()):
        # Symlinks could point outside ``root``; the bytes would
        # then be served via ``GET /images/<sha>`` even though
        # they live outside the operator-configured image root.
        # Reject symlinks defensively -- operators who really
        # want to share files across roots can copy or hardlink.
        if p.is_symlink():
            continue
        if not p.is_file():
            continue
        # Skip sidecar files; they're not images themselves.
        if p.name.endswith(".sha256"):
            continue
        fmt = detect_format(p)
        if fmt is None:
            continue
        # ``stat`` can race with concurrent unlink (operator drops
        # a file out of PIXIE_IMAGES between iterdir and stat).
        # Skip rather than crash the listing.
        try:
            size_bytes = p.stat().st_size
        except FileNotFoundError:
            continue
        out.append(
            Image(
                name=p.name,
                path=p,
                format=fmt,
                size_bytes=size_bytes,
                sha256=_read_sidecar_sha(p),
                arch=detect_arch_from_name(p.name),
            )
        )
    return out


def _sidecar_path(image_path: Path) -> Path:
    """Where the SHA-256 sidecar for ``image_path`` lives.

    Convention: ``foo.img.zst`` -> ``foo.img.zst.sha256``. Matches
    the sha256sum-style sidecar most release artifacts ship with
    so an operator can verify manually:

        sha256sum -c foo.img.zst.sha256
    """
    return image_path.with_name(image_path.name + ".sha256")


SHA256_HEX_LEN = 64
_SHA_HEX = frozenset("0123456789abcdef")


def bindable_image_names(catalog: Any) -> dict[str, str]:
    """Map disk-content sha -> a human name, for resolving a machine's
    bound image to something readable. Multiple catalog entries can
    resolve to one sha; the alphabetically-first name wins so the label
    is stable across polls."""
    names: dict[str, str] = {}
    for e in sorted(catalog.list_entries(), key=lambda e: e.name):
        if e.is_bindable() and e.content_sha256 and e.content_sha256 not in names:
            names[e.content_sha256] = e.name
    return names


def is_sha256_hex(s: str) -> bool:
    """Return ``True`` iff ``s`` is a lower-case 64-char SHA-256
    hex digest. Single predicate shared by sidecar parsing,
    manifest validation, and the URL-key dispatch in pixie.
    """
    return len(s) == SHA256_HEX_LEN and all(c in _SHA_HEX for c in s)


def _read_sidecar_sha(image_path: Path) -> str | None:
    """Read a sidecar ``<file>.sha256`` if present + parseable.

    Tolerates two common shapes:

      * Just the hex digest on one line (``abc123...``).
      * ``sha256sum`` output: ``abc123...  filename`` (we take
        the first whitespace-separated token).

    Returns ``None`` (not an error) if the sidecar is missing,
    unreadable, or the digest doesn't look like a 64-char lower-
    case hex string. Callers treat None as "no sidecar" and decide
    whether to compute on demand.
    """
    sidecar = _sidecar_path(image_path)
    try:
        head = sidecar.read_text(encoding="utf-8").strip().split(maxsplit=1)
    except (FileNotFoundError, IsADirectoryError, PermissionError):
        return None
    if not head:
        return None
    digest = head[0].strip().lower()
    if not is_sha256_hex(digest):
        return None
    return digest
