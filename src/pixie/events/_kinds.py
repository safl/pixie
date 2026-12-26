"""Closed registry of event kinds pixie emits.

Every mutation carries an event with a well-defined identifier from
this module. Callers import the constant and pass it to
:meth:`pixie.events._log.EventsLog.emit`; the emit call rejects any string not in
:data:`KNOWN_EVENT_KINDS`. A new mutation site adds a constant here
first (with a docstring explaining what state changed and what
``subject_kind`` / ``subject_id`` / ``details`` carry), then wires it
into the call site -- never the other way around.

Naming convention: ``<subject>.<verb>[.<outcome>]`` in lower kebab
form. ``<subject>`` matches the ``subject_kind`` field on the row
so filtering ``kind LIKE 'catalog.%'`` and ``subject_kind =
'entry'`` gives roughly the same slice. ``<outcome>`` distinguishes
async terminal states (``.started`` / ``.done`` / ``.failed``);
synchronous verbs skip it.
"""

from __future__ import annotations

# ---------- catalog + fetch pipeline ---------------------------------
#
# Every catalog-store mutation emits one of these. ``subject_kind`` is
# ``"entry"`` (``subject_id`` = the catalog entry name) for the per-row
# kinds; the ``catalog.import.*`` pair is catalog-scoped instead
# (``subject_kind = "catalog"``) since one import touches many entries.

CATALOG_ENTRY_ADDED = "catalog.entry.added"
"""A new row landed via POST /catalog/entries. POST /ui/catalog/import
emits ``catalog.import.ok`` instead of one of these per entry."""

CATALOG_ENTRY_DELETED = "catalog.entry.deleted"
"""Row deleted via POST /ui/catalog/delete or DELETE /catalog/entries.
On-disk bytes are NOT touched here (see ``catalog.blob.deleted``)."""

CATALOG_ENTRY_UPDATED = "catalog.entry.updated"
"""An Update fetch on an already-fetched entry finished and replaced its
bytes. ``details.content_sha256`` names the new bytes; the fetch itself
is tracked separately via the ``catalog.fetch.*`` events."""

CATALOG_FETCH_STARTED = "catalog.fetch.started"
"""Fetch pipeline kicked off. ``details`` carries the source URL +
whether this is an initial Fetch (``update = False``) or an Update
on an already-fetched entry."""

CATALOG_FETCH_DONE = "catalog.fetch.done"
"""Fetch pipeline finished successfully. ``details.content_sha256``
+ ``details.size_bytes`` name the new bytes."""

CATALOG_FETCH_FAILED = "catalog.fetch.failed"
"""Fetch pipeline errored. ``details.error`` carries the message."""

CATALOG_FETCH_UNCHANGED = "catalog.fetch.unchanged"
"""Update click on an already-fetched entry whose blob is still
present -- nothing to download. The operator's request is
acknowledged (an event fires + the UI shows a short-lived "already
at latest" pill) rather than silently flickering the fetching
badge for a millisecond. ``details.content_sha256`` names the
still-current bytes."""

CATALOG_BLOB_DELETED = "catalog.blob.deleted"
"""On-disk bytes for a content sha dropped via POST
/ui/catalog/delete-blob or the Images page's delete. Every entry with
that sha keeps its row with content_sha256 cleared, so a subsequent
Fetch re-runs the pipeline; ``details.entries_cleared`` counts them.
From the catalog, ``details.forced`` is True when the operator
confirmed through the in-use warning banner."""

CATALOG_IMPORT_OK = "catalog.import.ok"
"""POST /ui/catalog/import fetched a catalog.toml and upserted every
entry it kept, or the first start seeded the bundled catalog
(``details.source = "bundled"``). ``details.url`` + ``details.count``
+ ``details.new`` summarise an import, ``details.problems`` lists up to
100 of the parser's reports, such as the reason for each dropped row,
and ``details.problem_count`` counts them all; no per-entry event
fires."""

CATALOG_IMPORT_FAILED = "catalog.import.failed"
"""POST /ui/catalog/import could not reach the URL or parse the TOML.
``details.error`` carries the exception message."""

# ---------- exports + NBD supervisor ---------------------------------
#
# ``subject_kind`` is always ``"export"``; ``subject_id`` is the export
# name (``pixie-<sha12>.img`` shape).

EXPORT_REGISTERED = "export.registered"
"""New export row via POST /exports; carries ``details.content_sha256``
+ ``details.nbd_port``."""

EXPORT_DELETED = "export.deleted"
"""Export row + running nbdkit torn down via DELETE /exports/<name>
(API-only; ephemeral exports are auto-managed, so there is no UI
delete)."""

EXPORT_NBDKIT_SPAWNED = "export.nbdkit.spawned"
"""Supervisor spawned an nbdkit subprocess (fresh spawn or the
startup-time respawn walk). ``details.pid`` + ``details.nbd_port``."""

EXPORT_NBDKIT_EXITED = "export.nbdkit.exited"
"""Supervisor observed an nbdkit subprocess died out of band
(``_refresh_row`` noticed no live proc for a ``running`` row).
``details.previous_port`` + ``details.error`` explain."""

# ---------- persistent overlays (alias-keyed volumes) ---------------
#
# ``subject_kind`` is always ``"overlay"``; ``subject_id`` is the
# globally-unique ``alias`` (``""`` for a fleet-wide bulk action). An
# overlay is a single-writer qcow2 volume over one base image, not a
# per-machine file; ``details`` carries ``alias`` / ``image_sha`` /
# ``qcow2_path`` as relevant.

OVERLAY_CREATED = "overlay.created"
"""An alias-keyed qcow2 overlay was materialised via the Create form on
the Overlays page (POST /ui/overlays/create) -- the ONLY path that
brings an overlay into being. The renderer never creates one.
``details`` carries ``alias``, ``image_sha``, and ``qcow2_path``."""

OVERLAY_RESET = "overlay.reset"
"""Operator hit Delete (one alias) or Prune (bulk) on the Overlays
page: the qemu-nbd was terminated, the qcow2 unlinked, the overlays
row deleted. ``subject_id`` is the alias for a single Delete, ``""``
for a bulk Prune (``details.pruned`` counts the reclaimed volumes).
The overlay is gone; recreate it on the Overlays page to use it again."""

OVERLAY_RESIZED = "overlay.resized"
"""Operator grew an overlay's virtual size (POST /ui/overlays/grow):
``qemu-img resize`` bumped the qcow2, the row's ``size_bytes`` was
updated. ``details`` carries ``alias`` + ``old_bytes`` + ``new_bytes``.
The target claims the space by ``resize2fs`` on its next nbdboot."""

OVERLAY_SNAPSHOTTED = "overlay.snapshotted"
"""A qcow2 internal-snapshot op on an unbound overlay (POST
/ui/overlays/snapshot/*): ``details.action`` is ``create`` / ``revert``
/ ``delete`` and ``details.snapshot`` the snapshot name. ``subject_id``
is the alias."""

# ---------- machines + PXE ------------------------------------------
#
# ``subject_kind`` is always ``"machine"``; ``subject_id`` is the
# canonical MAC address.

MACHINE_DISCOVERED = "machine.discovered"
"""First-ever GET /pxe/<mac> for a MAC pixie has not seen before. The
``/pxe/<mac>`` route detects the absent row before ``touch_seen``
auto-registers it and emits this once; subsequent hits do NOT emit
(they update ``last_seen_at`` via the ``pxe.plan.rendered`` event
instead). ``details.boot_mode`` is the auto-registered default."""

MACHINE_BOUND = "machine.bound"
"""First bind for a MAC: PUT /machines/<mac> or POST
/ui/machines/bind. ``details.boot_mode`` +
``details.image_content_sha256`` capture the target state."""

MACHINE_BINDING_CHANGED = "machine.binding.changed"
"""Existing machine's ``boot_mode`` or ``image_content_sha256``
changed via the same route. Distinct from ``.bound`` so an
operator can filter for "any change" vs "first bind ever"."""

MACHINE_DELETED = "machine.deleted"
"""Row deleted via DELETE /machines/<mac> or POST
/ui/machines/delete."""

MACHINE_INVENTORY_UPDATED = "machine.inventory.updated"
"""POST /pxe/<mac>/inventory landed a new hardware inventory blob
from the live-env pixie CLI."""

MACHINE_INVENTORY_CLEARED = "machine.inventory.cleared"
"""POST /ui/machines/re-inventory dropped the stored inventory so
the next PXE boot re-runs the pixie-inventory pass."""

MACHINE_FLASHED = "machine.flashed"
"""A pixie-flash-* pass reported status=done: the live env wrote the
bound image to the target disk. Records the image sha + mode; the
machine's boot_mode is NOT changed (the renderer gates the flash-once
one-shot off ``flashed_at``)."""

MACHINE_FLASH_REARMED = "machine.flash.rearmed"
"""POST /ui/machines/re-flash cleared the flash bookkeeping so a
pixie-flash-once machine flashes again on its next PXE."""

# ---------- PXE plan render + status --------------------------------
#
# The renderer fires exactly one of ``pxe.plan.rendered`` /
# ``pxe.plan.unavailable`` per GET /pxe/<mac>. Status POSTs from the
# target's live env / nbdboot initrd flow through ``pxe.status.received``.

PXE_PLAN_RENDERED = "pxe.plan.rendered"
"""GET /pxe/<mac> emitted a bootable iPXE plan for a known
boot_mode. ``details.boot_mode`` names which mode; ``subject_kind``
= ``machine``, ``subject_id`` = mac."""

PXE_PLAN_UNAVAILABLE = "pxe.plan.unavailable"
"""GET /pxe/<mac> fell back to unavailable.j2 (missing binding,
missing bundle, missing live-env media, unknown mode).
``details.reason`` carries the human-readable explanation the
plan comment carries."""

PXE_STATUS_RECEIVED = "pxe.status.received"
"""POST /pxe/<mac>/status from the target initrd or live env.
``details.status`` is the raw status token
(``nbdboot.up``, ``nbdboot.nbd_connect_failed``, ``nbdboot.die``, ...)."""

# ---------- TFTP subprocess supervisor ------------------------------
#
# No subject (``subject_kind`` = "") -- the TFTP process is per-pixie,
# not per-resource. Useful for the operator to prove udp/69 came up.

TFTP_STARTED = "tftp.started"
"""``pixie.tftp.TftpServer.start`` succeeded and ``in.tftpd`` is
listening on the resolved bind:port."""

TFTP_STOPPED = "tftp.stopped"
"""The tftp supervisor tore its subprocess down on shutdown."""

# ---------- auth ----------------------------------------------------
#
# ``subject_kind`` = "" (single-tenant; no per-operator identity).

AUTH_LOGIN_SUCCEEDED = "auth.login.succeeded"
"""POST /ui/login with the correct admin password."""

AUTH_LOGIN_FAILED = "auth.login.failed"
"""POST /ui/login with a wrong admin password."""

EVENTS_CLEARED = "events.cleared"
"""Operator wiped the event log via ``POST /ui/events/clear``. Emitted
right after the wipe so the freshly-empty log still records who reset
it and when; carries the deleted-row count in ``details``."""

# ---------- live env ------------------------------------------------

LIVE_ENV_IMAGE_SELECTED = "live_env.image.selected"
"""The one-click "Set up live env" action fetched the pixie-live-env
image + its bundle and selected the image (set ``live_env.image_sha``).
Carries the selected ``image_sha`` in ``details``."""


# The canonical closed set. Every kind above is registered here; the
# ``EventsLog.emit`` call rejects anything not in this frozenset.
KNOWN_EVENT_KINDS: frozenset[str] = frozenset(
    {
        CATALOG_ENTRY_ADDED,
        CATALOG_ENTRY_DELETED,
        CATALOG_ENTRY_UPDATED,
        CATALOG_FETCH_STARTED,
        CATALOG_FETCH_DONE,
        CATALOG_FETCH_FAILED,
        CATALOG_FETCH_UNCHANGED,
        CATALOG_BLOB_DELETED,
        CATALOG_IMPORT_OK,
        CATALOG_IMPORT_FAILED,
        EXPORT_REGISTERED,
        EXPORT_DELETED,
        EXPORT_NBDKIT_SPAWNED,
        EXPORT_NBDKIT_EXITED,
        OVERLAY_CREATED,
        OVERLAY_RESET,
        OVERLAY_RESIZED,
        OVERLAY_SNAPSHOTTED,
        MACHINE_DISCOVERED,
        MACHINE_BOUND,
        MACHINE_BINDING_CHANGED,
        MACHINE_DELETED,
        MACHINE_INVENTORY_UPDATED,
        MACHINE_INVENTORY_CLEARED,
        MACHINE_FLASHED,
        MACHINE_FLASH_REARMED,
        PXE_PLAN_RENDERED,
        PXE_PLAN_UNAVAILABLE,
        PXE_STATUS_RECEIVED,
        TFTP_STARTED,
        TFTP_STOPPED,
        AUTH_LOGIN_SUCCEEDED,
        AUTH_LOGIN_FAILED,
        EVENTS_CLEARED,
        LIVE_ENV_IMAGE_SELECTED,
    }
)


# The subset of kinds the dashboard's event-errors count treats as
# errors. The ``EventsLog.stats`` query ORs this against a suffix
# match (``LIKE '%.failed'``) and a summary-substring probe on
# ``pxe.status.received`` (target-side ``died`` / ``failed`` /
# ``emergency`` tokens), so a kind that already ends in ``.failed``
# does not need to be listed here.
ERROR_KINDS: frozenset[str] = frozenset(
    {
        EXPORT_NBDKIT_EXITED,
        PXE_PLAN_UNAVAILABLE,
    }
)
