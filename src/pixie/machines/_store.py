"""Machines table + typed row.

One row per MAC, each carrying a unique hostname-style ``name``. The
operator-writable binding is ``boot_mode`` + ``image_content_sha256``
(plus the flash/overlay knobs); the rest are discovery + telemetry.
Discovery is a side-effect of ``GET /pxe/<mac>`` -- the routes
module upserts a row (or bumps ``last_seen_at`` on an existing one)
before rendering the plan.
"""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import threading
from collections.abc import Generator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pixie._util import now_iso
from pixie.images import is_sha256_hex

_DB_WRITE_LOCK = threading.Lock()

# Boot modes pixie renders a plan for. The set is closed on purpose:
# an unknown mode on a row would silently fall through to the default
# and confuse an operator staring at ``GET /machines/<mac>``.
# ``pixie-flash-*`` + ``pixie-inventory`` + ``pixie-tui`` chain into
# pixie's own live env; if that live env has not been staged, the
# renderer emits an ``unavailable`` plan so a bound target boots into
# a readable "live env not yet baked" screen instead of failing
# somewhere further down.
LIVE_ENV_MODES: frozenset[str] = frozenset(
    {
        "pixie-flash-once",
        "pixie-flash-always",
        "pixie-inventory",
        "pixie-tui",
    }
)
"""Boot modes that chain the target into pixie's own live env.
Extracted as its own set so ``pxe/_renderer.py`` and the store
share one source of truth: if a mode is added on one side only, the
renderer silently falls through the plan-render match and the bound
target boots into ``unavailable.j2``. Kept close to :data:`BOOT_MODES`
so a reader adding a mode sees both spots at once."""

BOOT_MODES: frozenset[str] = (
    frozenset({"ipxe-exit", "nbdboot-ephemeral", "nbdboot-overlay"}) | LIVE_ENV_MODES
)

# A freshly-discovered MAC auto-registers with this mode. Default is
# ``pixie-inventory``: non-destructive (boots the live env, collects
# lshw + disks, POSTs them back, reboots to firmware) and immediately
# useful -- it populates the machine's inventory and unblocks the flash
# modes, which require it. Inventory is one-shot: on the first inventory
# POST the binding auto-flips to ``ipxe-exit`` (see pxe/_routes.py) so a
# PXE-first machine doesn't re-inventory + boot-loop. Overridable per
# deploy via ``PIXIE_DEFAULT_BOOT_MODE`` (resolved in web/main.py).
# ``ipxe-exit`` degrades safely when no live env is staged: the renderer
# falls back to an exit plan, so a bare deploy behaves like the old
# default until the operator fetches the live env.
DEFAULT_BOOT_MODE = "pixie-inventory"

# The non-committal auto states: a machine sitting in one of these with
# no bound image has not been meaningfully operator-bound yet. Used to
# tell a first ``machine.bound`` from a later ``machine.binding.changed``.
UNCOMMITTED_BOOT_MODES: frozenset[str] = frozenset({"ipxe-exit", "pixie-inventory"})

# Presentation metadata for the seven boot modes. Ordered least ->
# most invasive so the radio-card picker on ``machine_detail.html``
# reads top-to-bottom by blast radius:
#   ipxe-exit          no-op; boots the installed disk untouched
#   pixie-inventory    live env reads hardware, posts it, exits
#   pixie-tui          live env wizard; nothing happens without an operator
#   nbdboot-ephemeral  runs a full OS every boot; overlay-on-tmpfs, disk untouched
#   nbdboot-overlay    same, but writes land in a persistent qcow2 overlay
#   pixie-flash-once   rewrites the disk once
#   pixie-flash-always rewrites the disk on every boot
# Both nbdboot modes sit above the idle/interactive modes (they
# commandeer the box on every PXE) but below the flash modes (neither
# touches the installed disk). Ephemeral precedes overlay because
# overlay writes survive reboots. Icons pulled from Bootstrap Icons.
#
# Kept next to :data:`BOOT_MODES` on purpose: adding a mode without
# a metadata row here trips the assertion below, so the picker
# cannot silently drop a mode.
BOOT_MODE_META: tuple[tuple[str, dict[str, str]], ...] = (
    (
        "ipxe-exit",
        {
            "icon": "box-arrow-right",
            "short": "Exit to firmware",
            "desc": "Drop through pixie's chain; the BIOS boot order picks the next device.",
        },
    ),
    (
        "pixie-inventory",
        {
            "icon": "hdd-stack",
            "short": "Discover inventory",
            "desc": "Live env posts disk + NIC info to pixie, then exits to firmware.",
        },
    ),
    (
        "pixie-tui",
        {
            "icon": "terminal",
            "short": "Interactive TUI",
            "desc": "Operator-driven wizard on the pixie live env.",
        },
    ),
    (
        "nbdboot-ephemeral",
        {
            "icon": "hdd-network",
            "short": "Netboot (ephemeral)",
            "desc": "Stream the image over NBD; root is overlay-on-tmpfs. Nothing persists.",
        },
    ),
    (
        "nbdboot-overlay",
        {
            "icon": "hdd-network-fill",
            "short": "Netboot (overlay)",
            "desc": "Stream a persistent qcow2 overlay over NBD; writes survive reboots. "
            "Create the overlay on the Overlays page first.",
        },
    ),
    (
        "pixie-flash-once",
        {
            "icon": "download",
            "short": "Flash once",
            "desc": "Live env writes the image to the picked disk, then exits.",
        },
    ),
    (
        "pixie-flash-always",
        {
            "icon": "arrow-clockwise",
            "short": "Flash every boot",
            "desc": "Re-flash the image on every PXE. Any local changes are discarded.",
        },
    ),
)

# Guard against a mode landing in BOOT_MODES without a metadata row
# above (or vice versa). Fires at module load so a mismatched pair
# never reaches a running server.
_BOOT_MODE_META_KEYS = {m for m, _ in BOOT_MODE_META}
assert _BOOT_MODE_META_KEYS == BOOT_MODES, (
    f"BOOT_MODE_META keys {_BOOT_MODE_META_KEYS} != BOOT_MODES {BOOT_MODES}"
)

# Normalise MAC to lower-case colon form. Rejects anything else.
_MAC_RE = re.compile(r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$")


class BadMac(ValueError):
    """The provided MAC failed the canonical-form check."""


def normalise_mac(mac: str) -> str:
    """Fold ``mac`` to ``aa:bb:cc:dd:ee:ff`` form + lowercase. Accepts
    the same MAC in ``AA-BB-CC-DD-EE-FF`` or ``aabbccddeeff`` shapes;
    raises :class:`BadMac` on anything unparseable.
    """
    raw = (mac or "").strip().lower().replace("-", ":").replace(".", ":")
    if ":" not in raw and len(raw) == 12:
        raw = ":".join(raw[i : i + 2] for i in range(0, 12, 2))
    if not _MAC_RE.match(raw):
        # Capped: the message is shown in a flash, which a session cookie carries.
        raise BadMac(f"invalid mac: {(mac or '')[:64]!r}")
    return raw


_SCHEMA = """
CREATE TABLE IF NOT EXISTS machines (
    mac                    TEXT PRIMARY KEY,
    name                   TEXT NOT NULL DEFAULT '',
    boot_mode              TEXT NOT NULL DEFAULT 'ipxe-exit',
    image_content_sha256   TEXT NOT NULL DEFAULT '',
    labels                 TEXT NOT NULL DEFAULT '',
    target_disk_serial     TEXT NOT NULL DEFAULT '',
    extra_cmdline          TEXT NOT NULL DEFAULT '',
    overlay_profile        TEXT NOT NULL DEFAULT '',
    overlay_alias          TEXT NOT NULL DEFAULT '',
    flashed_at             TEXT NOT NULL DEFAULT '',
    flashed_image_sha256   TEXT NOT NULL DEFAULT '',
    inventory_json         TEXT NOT NULL DEFAULT '',
    inventory_at           TEXT NOT NULL DEFAULT '',
    discovered_at          TEXT NOT NULL,
    last_seen_at           TEXT NOT NULL,
    last_seen_ip           TEXT NOT NULL DEFAULT '',
    updated_at             TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_machines_image_content_sha
    ON machines(image_content_sha256);
"""

# Boot modes that write to the target disk. Binding these requires a
# ``target_disk_serial`` chosen from the machine's inventory, so the
# live env's flash pipeline has a concrete destination.
_FLASH_MODES: frozenset[str] = frozenset({"pixie-flash-once", "pixie-flash-always"})

# Boot modes that actually consume the machine's bound disk image on the
# next PXE: the flash pipeline writes it, nbdboot serves it over NBD. The
# other modes (ipxe-exit / pixie-inventory / pixie-tui) ignore
# ``image_content_sha256`` entirely, so surfacing a bound image for them
# is noise. Used by the machines-list Image column.
IMAGE_BOOT_MODES: frozenset[str] = _FLASH_MODES | frozenset(
    {"nbdboot-ephemeral", "nbdboot-overlay"}
)

# Bty's shape: alphanumeric-leading, alphanumeric + space + . _ - inside,
# 64 chars max per label, 16 labels max per machine. Matches the CSS-safe
# subset so a label can render as a ``.badge`` without escaping surprises.
_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._\-]{0,63}$")
_LABEL_LIMIT = 16

# Overlay aliases land on disk as ``data/overlays/<alias>.qcow2``.
# Restrict to a filesystem-safe subset so a hand-typed name can't escape
# the storage tree via ``..`` or a directory separator. Same alnum-
# leading shape as labels for consistency; no space to keep the on-disk
# filename shell-friendly. Public so the bind-route overlay resolver
# (pixie.web._overlay_bind) validates a new alias with the SAME rule
# before it ever writes a row or a path.
OVERLAY_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,63}$")

# A machine name is what people type and put in their test configs next
# to the target's hostname, so it follows the RFC 1123 host label rules,
# folded to lowercase.
MACHINE_NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")

# Blank names are left out of the index: this pixie never writes one,
# but a pixie downgraded onto this state.db creates rows without a name,
# and they must not collide. The next upgrade backfills them.
_NAME_INDEX = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_machines_name ON machines(name) WHERE name != ''"
)


class DuplicateName(ValueError):
    """Another machine already carries the requested name."""


def validate_name(raw: str) -> str:
    """Strip, lowercase and check a machine name. A name that parses as
    a MAC is rejected so a name-or-MAC reference (see
    :meth:`MachinesStore.resolve`) can never be ambiguous."""
    name = (raw or "").strip().lower()
    if not MACHINE_NAME_RE.match(name):
        raise ValueError(
            f"name {name!r} must be a hostname label: a-z / 0-9 / -, "
            "1-63 chars, no leading or trailing -"
        )
    with contextlib.suppress(BadMac):
        normalise_mac(name)
        raise ValueError(f"name {name!r} reads as a MAC address; pick a name that does not")
    return name


def _default_name(conn: sqlite3.Connection, mac: str) -> str:
    """The name a machine gets on its first row-create: derived from the
    MAC, with a numeric suffix only when someone has hand-picked exactly
    that name for another machine."""
    base = "machine-" + mac.replace(":", "")
    name, n = base, 1
    while conn.execute(
        "SELECT 1 FROM machines WHERE name = ? AND mac != ?", (name, mac)
    ).fetchone():
        n += 1
        name = f"{base}-{n}"
    return name


def _migrate_schema(conn: sqlite3.Connection) -> None:
    """Additive column adds for existing state.db files. Idempotent."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(machines)").fetchall()}
    if "name" not in cols:
        conn.execute("ALTER TABLE machines ADD COLUMN name TEXT NOT NULL DEFAULT ''")
    for (mac,) in conn.execute("SELECT mac FROM machines WHERE name = ''").fetchall():
        conn.execute("UPDATE machines SET name = ? WHERE mac = ?", (_default_name(conn, mac), mac))
    if "inventory_json" not in cols:
        conn.execute("ALTER TABLE machines ADD COLUMN inventory_json TEXT NOT NULL DEFAULT ''")
    if "inventory_at" not in cols:
        conn.execute("ALTER TABLE machines ADD COLUMN inventory_at TEXT NOT NULL DEFAULT ''")
    if "labels" not in cols:
        conn.execute("ALTER TABLE machines ADD COLUMN labels TEXT NOT NULL DEFAULT ''")
    if "target_disk_serial" not in cols:
        conn.execute("ALTER TABLE machines ADD COLUMN target_disk_serial TEXT NOT NULL DEFAULT ''")
    if "extra_cmdline" not in cols:
        conn.execute("ALTER TABLE machines ADD COLUMN extra_cmdline TEXT NOT NULL DEFAULT ''")
    if "overlay_profile" not in cols:
        conn.execute("ALTER TABLE machines ADD COLUMN overlay_profile TEXT NOT NULL DEFAULT ''")
    # Flash bookkeeping: when a pixie-flash-* pass completes it records
    # WHEN it flashed + WHICH image sha, so the operator can inspect the
    # last flash and the renderer can gate the pixie-flash-once one-shot
    # without mutating boot_mode (see PxeRenderer.render).
    if "flashed_at" not in cols:
        conn.execute("ALTER TABLE machines ADD COLUMN flashed_at TEXT NOT NULL DEFAULT ''")
    if "flashed_image_sha256" not in cols:
        conn.execute(
            "ALTER TABLE machines ADD COLUMN flashed_image_sha256 TEXT NOT NULL DEFAULT ''"
        )
    # Overlay re-model: a machine now binds a globally-unique overlay
    # ``alias`` instead of a per-(mac,image) ``profile``. Seed the new
    # column from the old one with the SAME deterministic mapping the
    # overlays-table migration uses (``<profile>-<mac_slug>``) so a
    # machine keeps pointing at the same qcow2.
    if "overlay_alias" not in cols:
        conn.execute("ALTER TABLE machines ADD COLUMN overlay_alias TEXT NOT NULL DEFAULT ''")
        conn.execute(
            "UPDATE machines SET overlay_alias = overlay_profile || '-' || "
            "REPLACE(mac, ':', '-') WHERE overlay_profile != '' AND overlay_alias = ''"
        )
    # Retired 2026-07 pre-1.0: sanboot_drive was carried on the bind
    # form as an iPXE ``sanboot`` BIOS drive slug, but pixie never
    # actually rendered it into any iPXE template -- the ipxe-exit
    # plan just does ``exit`` and hands off to firmware boot order.
    # Dropped from the schema (no back-compat shim); the column is
    # gone from fresh state.dbs and stays as an unused column on
    # existing ones. SQLite is forgiving of unread columns.
    # Renamed 2026-07: ``boot_mode='ramboot'`` -> ``'nbdboot'``. The
    # earlier name evoked "loads root into RAM" which is not what
    # this mode does -- it's a netboot that mounts the root over
    # NBD. Operator-facing rename only: kernel cmdline still says
    # ``boot=ramboot`` and pixie-media's ``/scripts/ramboot`` still
    # ships under that name so currently-published nosi netboot
    # bundles keep working. Longer-term the mode-specific pivot
    # script should not be baked into nosi's artifact at all --
    # decoupling is a follow-up (see nbdboot.j2 template comment).
    # Migrate silently -- an existing state.db from before the
    # rename still resolves.
    conn.execute("UPDATE machines SET boot_mode = 'nbdboot' WHERE boot_mode = 'ramboot'")
    # Split 2026-07: the single ``nbdboot`` mode overloaded ephemeral vs
    # persistent on one form, inferred from ``overlay_alias``. It is now
    # two explicit modes. A row that carried a named overlay becomes
    # ``nbdboot-overlay``; a blank-alias row becomes ``nbdboot-ephemeral``.
    # One-time forward migration (no back-compat: ``nbdboot`` is no longer
    # a valid mode). Order matters -- resolve the overlay rows first.
    conn.execute(
        "UPDATE machines SET boot_mode = 'nbdboot-overlay' "
        "WHERE boot_mode = 'nbdboot' AND overlay_alias != ''"
    )
    conn.execute("UPDATE machines SET boot_mode = 'nbdboot-ephemeral' WHERE boot_mode = 'nbdboot'")


def parse_labels(raw: str) -> list[str]:
    """Split a comma-separated label string into a normalised list.
    Whitespace-only tokens are dropped; duplicates are folded to a
    single occurrence in first-seen order. Raises :class:`ValueError`
    on any token that fails :data:`_LABEL_RE` or when the count
    exceeds :data:`_LABEL_LIMIT`."""
    out: list[str] = []
    seen: set[str] = set()
    for tok in (raw or "").split(","):
        s = tok.strip()
        if not s:
            continue
        if not _LABEL_RE.match(s):
            raise ValueError(
                f"label {s!r} must be alphanumeric-leading + a-z/0-9/space/._- (max 64 chars)"
            )
        if s in seen:
            continue
        seen.add(s)
        out.append(s)
    if len(out) > _LABEL_LIMIT:
        raise ValueError(f"at most {_LABEL_LIMIT} labels per machine (got {len(out)})")
    return out


@dataclass
class Machine:
    mac: str
    name: str = ""
    """Unique hostname-style name (see :func:`validate_name`). Every row
    has one: discovery assigns ``machine-<mac>`` and an operator renames
    it. Blank only on a ``Machine`` built outside the store."""
    boot_mode: str = DEFAULT_BOOT_MODE
    image_content_sha256: str = ""
    labels: list[str] = field(default_factory=list)
    target_disk_serial: str = ""
    extra_cmdline: str = ""
    """Per-machine kernel-cmdline tokens appended to the pixie-live-env
    + nbdboot chains AFTER the global ``PIXIE_LIVE_ENV_EXTRA_CMDLINE``
    fallback. Blank means "no per-machine tokens, use the global";
    non-blank fully overrides the global for THIS machine (does not
    concatenate). Intended for the odd hardware quirk that needs a
    workaround on ONE target without dragging the deploy-wide default
    with it."""
    overlay_profile: str = ""
    """Legacy per-(mac,image) overlay profile name. Superseded by
    ``overlay_alias``; kept only so a pre-re-model state.db still reads.
    Not consulted by the renderer or UI anymore."""
    overlay_alias: str = ""
    """The globally-unique overlay ``alias`` this machine attaches for
    ``boot_mode == 'nbdboot-overlay'``. It names a persistent writable
    volume (a qcow2 over a base image; see :mod:`pixie.exports._store`)
    that must already exist -- overlays are created on the Overlays page,
    never conjured by a bind. The overlay carries its own ``image_sha``,
    and the bind sets this machine's ``image_content_sha256`` to match.
    Single-writer: at most one machine holds an alias at a time
    (``Overlay.attached_mac``). Ignored by ``nbdboot-ephemeral`` (whose
    writes vanish on reboot) and every other mode."""
    flashed_at: str = ""
    """When the last ``pixie-flash-*`` pass on this machine completed
    (the live env POSTed ``status=done``). Blank means "never flashed
    under the current bind". For ``pixie-flash-once`` the renderer reads
    this (together with :attr:`flashed_image_sha256`) to serve an exit
    plan on the NEXT PXE instead of re-flashing -- the one-shot without
    mutating :attr:`boot_mode`. Cleared by a Re-flash re-arm."""
    flashed_image_sha256: str = ""
    """The ``image_content_sha256`` that was written at :attr:`flashed_at`.
    The one-shot gate only fires while this still matches the bound
    image; binding a DIFFERENT image implicitly re-arms the flash."""
    inventory: dict[str, Any] = field(default_factory=dict)
    inventory_at: str = ""
    discovered_at: str = field(default_factory=now_iso)
    last_seen_at: str = field(default_factory=now_iso)
    last_seen_ip: str = ""
    updated_at: str = field(default_factory=now_iso)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "mac": self.mac,
            "boot_mode": self.boot_mode,
            "discovered_at": self.discovered_at,
            "last_seen_at": self.last_seen_at,
            "updated_at": self.updated_at,
        }
        if self.name:
            out["name"] = self.name
        if self.image_content_sha256:
            out["image_content_sha256"] = self.image_content_sha256
        if self.labels:
            out["labels"] = list(self.labels)
        if self.target_disk_serial:
            out["target_disk_serial"] = self.target_disk_serial
        if self.extra_cmdline:
            out["extra_cmdline"] = self.extra_cmdline
        if self.overlay_alias:
            out["overlay_alias"] = self.overlay_alias
        if self.flashed_at:
            out["flashed_at"] = self.flashed_at
            out["flashed_image_sha256"] = self.flashed_image_sha256
        if self.last_seen_ip:
            out["last_seen_ip"] = self.last_seen_ip
        if self.inventory:
            out["inventory_at"] = self.inventory_at
            out["inventory"] = self.inventory
        return out


class MachinesStore:
    def __init__(self, db_path: Path, *, default_boot_mode: str = DEFAULT_BOOT_MODE) -> None:
        self.db_path = Path(db_path)
        # Boot mode a brand-new MAC auto-registers with, resolved once from
        # the deploy's ``PIXIE_DEFAULT_BOOT_MODE`` and used by EVERY lazy
        # row-create path (touch_seen on PXE discovery, set_labels on a
        # tag-first edit, set_inventory on a stray inventory POST) so a
        # machine's first-seen mode never depends on which door created it.
        self._default_boot_mode = (
            default_boot_mode if default_boot_mode in BOOT_MODES else DEFAULT_BOOT_MODE
        )
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        with self._conn() as conn:
            conn.executescript(_SCHEMA)
            _migrate_schema(conn)
            conn.execute(_NAME_INDEX)

    @contextlib.contextmanager
    def _conn(self) -> Generator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("PRAGMA busy_timeout = 5000")  # wait out a concurrent writer, don't error
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def list(self) -> list[Machine]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM machines ORDER BY mac").fetchall()
        return [_row(r) for r in rows]

    def get(self, mac: str) -> Machine | None:
        canon = normalise_mac(mac)
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM machines WHERE mac = ?", (canon,)).fetchone()
        return _row(row) if row else None

    def resolve(self, ref: str) -> Machine | None:
        """Look a machine up by MAC (any shape :func:`normalise_mac`
        accepts) or by name. ``None`` when neither matches."""
        try:
            return self.get(ref)
        except BadMac:
            pass
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM machines WHERE name = ?", ((ref or "").strip().lower(),)
            ).fetchone()
        return _row(row) if row else None

    def set_name(self, mac: str, name: str) -> Machine:
        """Rename a machine. Creates the row on first contact like
        :meth:`set_labels`, so a machine that never PXEs into pixie can
        still be registered by MAC. Raises :class:`DuplicateName` when
        another machine holds the name."""
        canon = normalise_mac(mac)
        clean = validate_name(name)
        now = now_iso()
        with _DB_WRITE_LOCK, self._conn() as conn:
            holder = conn.execute(
                "SELECT mac FROM machines WHERE name = ? AND mac != ?", (clean, canon)
            ).fetchone()
            if holder is not None:
                raise DuplicateName(f"name {clean!r} is already used by {holder['mac']}")
            existing = conn.execute("SELECT 1 FROM machines WHERE mac = ?", (canon,)).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO machines (
                        mac, name, boot_mode, image_content_sha256,
                        discovered_at, last_seen_at, last_seen_ip, updated_at
                    ) VALUES (?, ?, ?, '', ?, ?, '', ?)
                    """,
                    (canon, clean, self._default_boot_mode, now, now, now),
                )
            else:
                conn.execute(
                    "UPDATE machines SET name = ?, updated_at = ? WHERE mac = ?",
                    (clean, now, canon),
                )
            row = conn.execute("SELECT * FROM machines WHERE mac = ?", (canon,)).fetchone()
        return _row(row)

    def upsert_binding(
        self,
        mac: str,
        *,
        boot_mode: str,
        image_content_sha256: str = "",
        labels: Sequence[str] | None = None,
        target_disk_serial: str = "",
        extra_cmdline: str = "",
        overlay_alias: str = "",
    ) -> Machine:
        """Operator-driven write: set boot mode + optional image ref.
        Creates the row if it doesn't exist; preserves discovery
        telemetry (``discovered_at``, ``last_seen_*``) on update.

        ``labels`` is a pre-parsed list (caller runs :func:`parse_labels`
        so form + JSON paths share the validator).
        ``target_disk_serial`` is the disk serial the live env's flash
        pipeline matches at flash time -- an operator picks it from
        the machine's reported inventory.
        ``extra_cmdline`` is a space-separated string of tokens appended
        to the kernel cmdline on the live-env + nbdboot chains for
        this ONE machine, overriding the global
        ``PIXIE_LIVE_ENV_EXTRA_CMDLINE`` fallback. Newlines are
        rejected so a stray paste can't smuggle a second cmdline into
        the iPXE render.
        ``overlay_alias`` names a globally-unique persistent overlay for
        ``nbdboot`` (blank = ephemeral tmpfs). The alias carries its own
        base image; single-writer exclusivity + the alias<->image link
        are enforced by the bind route (which also sets
        ``image_content_sha256`` to the overlay's image). Must match a
        filesystem-safe subset so the on-disk qcow2 name stays legible.
        """
        canon = normalise_mac(mac)
        if boot_mode not in BOOT_MODES:
            raise ValueError(f"unknown boot_mode {boot_mode!r}; valid: {sorted(BOOT_MODES)}")
        if image_content_sha256 and not is_sha256_hex(image_content_sha256):
            raise ValueError("image_content_sha256 must be 64 lowercase hex chars")
        labels_json = _labels_to_json(list(labels or []))
        target_serial = (target_disk_serial or "").strip()
        extra = (extra_cmdline or "").strip()
        if "\n" in extra or "\r" in extra:
            raise ValueError(
                "extra_cmdline must be a single line (newlines truncate the iPXE render)"
            )
        overlay = (overlay_alias or "").strip()
        if overlay and not OVERLAY_ALIAS_RE.match(overlay):
            raise ValueError(
                "overlay_alias must be alphanumeric-leading; a-z / A-Z / 0-9 / . _ - "
                "(max 64 chars); avoids filesystem escapes into the qcow2 storage path"
            )

        now = now_iso()
        with _DB_WRITE_LOCK, self._conn() as conn:
            existing = conn.execute("SELECT * FROM machines WHERE mac = ?", (canon,)).fetchone()
            # Flash modes need to know which disk to overwrite. The live
            # env matches ``target_disk_serial`` against currently-attached
            # disks at flash time; a bind that doesn't name one would
            # either fall through to "flash /dev/sda blindly" (dangerous)
            # or refuse (silent no-op). Reject early so the operator sees
            # a 422 pointing at the missing prerequisite, and require the
            # value be one of the serials on the machine's stored
            # inventory so a hand-typed sha doesn't sneak past. New /
            # never-inventoried MACs are told to run pixie-inventory
            # first.
            if boot_mode in _FLASH_MODES:
                inv_disks = _inventory_disk_serials(existing)
                if not inv_disks:
                    raise ValueError(
                        f"boot_mode={boot_mode!r} requires a target_disk_serial, "
                        "but this machine has no inventory yet. "
                        "Bind boot_mode=pixie-inventory + power-cycle first."
                    )
                if not target_serial:
                    raise ValueError(
                        f"boot_mode={boot_mode!r} requires target_disk_serial "
                        f"(one of: {sorted(inv_disks)})"
                    )
                if target_serial not in inv_disks:
                    raise ValueError(
                        f"target_disk_serial={target_serial!r} is not in this "
                        f"machine's inventory (known: {sorted(inv_disks)})"
                    )
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO machines (
                        mac, name, boot_mode, image_content_sha256,
                        labels, target_disk_serial, extra_cmdline,
                        overlay_alias,
                        discovered_at, last_seen_at, last_seen_ip, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?)
                    """,
                    (
                        canon,
                        _default_name(conn, canon),
                        boot_mode,
                        image_content_sha256,
                        labels_json,
                        target_serial,
                        extra,
                        overlay,
                        now,
                        now,
                        now,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE machines
                    SET boot_mode = ?, image_content_sha256 = ?,
                        labels = ?, target_disk_serial = ?,
                        extra_cmdline = ?, overlay_alias = ?,
                        updated_at = ?
                    WHERE mac = ?
                    """,
                    (
                        boot_mode,
                        image_content_sha256,
                        labels_json,
                        target_serial,
                        extra,
                        overlay,
                        now,
                        canon,
                    ),
                )
            row = conn.execute("SELECT * FROM machines WHERE mac = ?", (canon,)).fetchone()
        return _row(row)

    def touch_seen(self, mac: str, *, ip: str = "") -> Machine:
        """Discovery-side write: create-or-update ``last_seen_at`` +
        optionally ``last_seen_ip``. Does NOT touch operator fields.

        A brand-new MAC is auto-registered with the store's
        :attr:`_default_boot_mode` (the deploy's ``PIXIE_DEFAULT_BOOT_MODE``,
        resolved once at construction), the same default every lazy-create
        path uses."""
        canon = normalise_mac(mac)
        mode = self._default_boot_mode
        now = now_iso()
        with _DB_WRITE_LOCK, self._conn() as conn:
            existing = conn.execute("SELECT * FROM machines WHERE mac = ?", (canon,)).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO machines (
                        mac, name, boot_mode, image_content_sha256,
                        discovered_at, last_seen_at, last_seen_ip, updated_at
                    ) VALUES (?, ?, ?, '', ?, ?, ?, ?)
                    """,
                    (canon, _default_name(conn, canon), mode, now, now, ip, now),
                )
            else:
                conn.execute(
                    """
                    UPDATE machines
                    SET last_seen_at = ?, last_seen_ip = ?, updated_at = ?
                    WHERE mac = ?
                    """,
                    (now, ip or existing["last_seen_ip"], now, canon),
                )
            row = conn.execute("SELECT * FROM machines WHERE mac = ?", (canon,)).fetchone()
        return _row(row)

    def delete(self, mac: str) -> bool:
        canon = normalise_mac(mac)
        with _DB_WRITE_LOCK, self._conn() as conn:
            cur = conn.execute("DELETE FROM machines WHERE mac = ?", (canon,))
            return cur.rowcount > 0

    def set_labels(self, mac: str, labels: Sequence[str]) -> Machine:
        """Store operator-supplied labels against the row. Creates the
        row on first contact (mirrors ``touch_seen`` + ``set_inventory``)
        so an operator tagging a machine before it has PXE'd works.

        ``labels`` is a pre-parsed list -- callers run
        :func:`parse_labels` so the form + JSON paths share the
        validator. Passing an empty list CLEARS the labels."""
        canon = normalise_mac(mac)
        now = now_iso()
        labels_json = _labels_to_json(list(labels or []))
        with _DB_WRITE_LOCK, self._conn() as conn:
            existing = conn.execute("SELECT * FROM machines WHERE mac = ?", (canon,)).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO machines (
                        mac, name, boot_mode, image_content_sha256,
                        labels, discovered_at, last_seen_at, last_seen_ip, updated_at
                    ) VALUES (?, ?, ?, '', ?, ?, ?, '', ?)
                    """,
                    (
                        canon,
                        _default_name(conn, canon),
                        self._default_boot_mode,
                        labels_json,
                        now,
                        now,
                        now,
                    ),
                )
            else:
                conn.execute(
                    "UPDATE machines SET labels = ?, updated_at = ? WHERE mac = ?",
                    (labels_json, now, canon),
                )
            row = conn.execute("SELECT * FROM machines WHERE mac = ?", (canon,)).fetchone()
        return _row(row)

    def mark_flashed(self, mac: str, image_sha256: str) -> None:
        """Record that a ``pixie-flash-*`` pass just wrote ``image_sha256``
        to this machine's disk. Stamps ``flashed_at`` + the image sha so
        the operator can see the last flash and the renderer can gate the
        ``pixie-flash-once`` one-shot. No-op on a missing row."""
        canon = normalise_mac(mac)
        with _DB_WRITE_LOCK, self._conn() as conn:
            conn.execute(
                "UPDATE machines SET flashed_at = ?, flashed_image_sha256 = ?, updated_at = ? "
                "WHERE mac = ?",
                (now_iso(), image_sha256, now_iso(), canon),
            )

    def rearm_flash(self, mac: str) -> bool:
        """Clear the flash bookkeeping so a ``pixie-flash-once`` machine
        flashes again on its next PXE (Re-flash on next boot). No-op on a
        missing row; leaves ``boot_mode`` untouched.
        Returns False when no machine has ``mac``."""
        canon = normalise_mac(mac)
        with _DB_WRITE_LOCK, self._conn() as conn:
            cur = conn.execute(
                "UPDATE machines SET flashed_at = '', flashed_image_sha256 = '', updated_at = ? "
                "WHERE mac = ?",
                (now_iso(), canon),
            )
            return cur.rowcount == 1

    def clear_inventory(self, mac: str) -> bool:
        """Drop the stored inventory for ``mac`` so the next PXE boot
        re-runs the pixie-inventory pass: the renderer serves the
        inventory live env again once ``inventory`` is empty (see
        ``PxeRenderer.render``). No-op on a missing row.
        Returns False when no machine has ``mac``."""
        canon = normalise_mac(mac)
        with _DB_WRITE_LOCK, self._conn() as conn:
            cur = conn.execute(
                "UPDATE machines SET inventory_json = '', inventory_at = '', updated_at = ? "
                "WHERE mac = ?",
                (now_iso(), canon),
            )
            return cur.rowcount == 1

    def set_inventory(self, mac: str, inventory: dict[str, Any]) -> Machine:
        """Store a fresh inventory blob against the machine row. Creates
        the row on first contact (mirrors touch_seen shape) so a bare
        POST from a live env's first boot lands correctly."""

        canon = normalise_mac(mac)
        now = now_iso()
        blob = json.dumps(inventory)
        with _DB_WRITE_LOCK, self._conn() as conn:
            existing = conn.execute("SELECT * FROM machines WHERE mac = ?", (canon,)).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO machines (
                        mac, name, boot_mode, image_content_sha256,
                        inventory_json, inventory_at,
                        discovered_at, last_seen_at, last_seen_ip, updated_at
                    ) VALUES (?, ?, ?, '', ?, ?, ?, ?, '', ?)
                    """,
                    (
                        canon,
                        _default_name(conn, canon),
                        self._default_boot_mode,
                        blob,
                        now,
                        now,
                        now,
                        now,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE machines
                    SET inventory_json = ?, inventory_at = ?, updated_at = ?
                    WHERE mac = ?
                    """,
                    (blob, now, now, canon),
                )
            row = conn.execute("SELECT * FROM machines WHERE mac = ?", (canon,)).fetchone()
        return _row(row)


def _inventory_disk_serials(row: sqlite3.Row | None) -> set[str]:
    """Pull the set of disk serials off a stored inventory blob. Used
    to check ``target_disk_serial`` against the machine's reported
    hardware at bind time. Returns an empty set when the row is
    missing, the inventory blob is empty / malformed, or none of the
    disks report a serial."""

    if row is None:
        return set()
    with contextlib.suppress(IndexError, KeyError):
        raw = row["inventory_json"] or ""
        if not raw:
            return set()
        try:
            parsed = json.loads(raw)
        except ValueError:
            return set()
        if not isinstance(parsed, dict):
            return set()
        disks = parsed.get("disks") or []
        if not isinstance(disks, list):
            return set()
        out: set[str] = set()
        for d in disks:
            if not isinstance(d, dict):
                continue
            serial = str(d.get("serial") or "").strip()
            if serial:
                out.add(serial)
        return out
    return set()


def _labels_to_json(labels: list[str]) -> str:
    """Serialise a validated label list to a JSON array string. Empty
    list -> ``''`` so the DB stores a single trivially-checkable form."""

    return json.dumps(list(labels)) if labels else ""


def _labels_from_json(raw: str) -> list[str]:
    """Parse a stored labels JSON string. Malformed values fall back to
    an empty list -- the migration path may leave a legacy row with
    unexpected shape and pre-1.0 pixie tolerates it rather than 500'ing
    the machines page."""

    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    return [str(x) for x in parsed if isinstance(x, str)]


def _row(r: sqlite3.Row) -> Machine:

    inv: dict[str, Any] = {}
    inv_at = ""
    labels: list[str] = []
    target_serial = ""
    # New columns post-migration; older schema pre-v0.9 may not
    # have them yet. sqlite3.Row raises IndexError on missing keys.
    with contextlib.suppress(IndexError, KeyError):
        raw = r["inventory_json"] or ""
        if raw:
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                inv = parsed
    with contextlib.suppress(IndexError, KeyError):
        inv_at = r["inventory_at"] or ""
    with contextlib.suppress(IndexError, KeyError):
        labels = _labels_from_json(r["labels"] or "")
    with contextlib.suppress(IndexError, KeyError):
        target_serial = r["target_disk_serial"] or ""
    extra_cmdline = ""
    with contextlib.suppress(IndexError, KeyError):
        extra_cmdline = r["extra_cmdline"] or ""
    overlay_profile = ""
    with contextlib.suppress(IndexError, KeyError):
        overlay_profile = r["overlay_profile"] or ""
    overlay_alias = ""
    with contextlib.suppress(IndexError, KeyError):
        overlay_alias = r["overlay_alias"] or ""
    flashed_at = ""
    with contextlib.suppress(IndexError, KeyError):
        flashed_at = r["flashed_at"] or ""
    flashed_image_sha256 = ""
    with contextlib.suppress(IndexError, KeyError):
        flashed_image_sha256 = r["flashed_image_sha256"] or ""
    name = ""
    with contextlib.suppress(IndexError, KeyError):
        name = r["name"] or ""
    return Machine(
        mac=r["mac"],
        name=name,
        boot_mode=r["boot_mode"],
        image_content_sha256=r["image_content_sha256"],
        labels=labels,
        target_disk_serial=target_serial,
        extra_cmdline=extra_cmdline,
        overlay_profile=overlay_profile,
        overlay_alias=overlay_alias,
        flashed_at=flashed_at,
        flashed_image_sha256=flashed_image_sha256,
        inventory=inv,
        inventory_at=inv_at,
        discovered_at=r["discovered_at"],
        last_seen_at=r["last_seen_at"],
        last_seen_ip=r["last_seen_ip"],
        updated_at=r["updated_at"],
    )
