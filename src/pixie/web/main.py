"""FastAPI application factory.

The app attaches a :class:`pixie.catalog._store.CatalogStore` and a
fetch thread pool onto ``app.state`` so the routes can find them via a
request-scoped dep.

Run locally with:

    uv run uvicorn pixie.web.main:app --reload

State + fetch-pool configuration falls back to sane defaults, so a
plain ``uv run pytest`` never needs env-vars set. Overrides:

* ``PIXIE_DATA_DIR``   - state dir (default: /var/lib/pixie).
* ``PIXIE_FETCH_POOL_SIZE`` - concurrent fetches (default: 4).
"""

from __future__ import annotations

import os
import secrets
import tempfile
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from contextlib import suppress as contextlib_suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, Form, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

import pixie
from pixie.catalog import DEFAULT_CATALOG_URL, NOSI_CATALOG_URL
from pixie.catalog._fetcher import remove_artifacts_and_unfetch, remove_unused_artifacts
from pixie.catalog._routes import (
    claim_fetch_slot,
    drop_fetch_state,
    fetch_update_conflicts,
    mark_unchanged,
    run_fetch,
)
from pixie.catalog._routes import router as catalog_router
from pixie.catalog._store import CatalogStore
from pixie.events import EventsLog
from pixie.events._kinds import (
    AUTH_LOGIN_FAILED,
    AUTH_LOGIN_SUCCEEDED,
    CATALOG_BLOB_DELETED,
    CATALOG_ENTRY_DELETED,
    CATALOG_ENTRY_UPDATED,
    CATALOG_FETCH_STARTED,
    CATALOG_FETCH_UNCHANGED,
    CATALOG_IMPORT_FAILED,
    CATALOG_IMPORT_OK,
    EVENTS_CLEARED,
    EXPORT_NBDKIT_SPAWNED,
    LIVE_ENV_IMAGE_SELECTED,
    TFTP_STARTED,
    TFTP_STOPPED,
)
from pixie.events._log import Event
from pixie.events._routes import router as events_router
from pixie.exports._routes import router as exports_router
from pixie.exports._store import ExportsStore, OverlaysStore
from pixie.exports._supervisor import DEFAULT_PORT_BASE, NbdServer
from pixie.images import bindable_image_names
from pixie.machines._bind_events import emit_bind_event
from pixie.machines._info import router as machine_info_router
from pixie.machines._routes import router as machines_router
from pixie.machines._store import (
    BOOT_MODES,
    DEFAULT_BOOT_MODE,
    IMAGE_BOOT_MODES,
    MachinesStore,
)
from pixie.pxe._renderer import PlanRenderer
from pixie.pxe._routes import router as pxe_router
from pixie.tftp import DEFAULT_TFTP_ROOT, TftpServer
from pixie.web._auth import (
    SESSION_AUTHED_KEY,
    SESSION_COOKIE,
    check_password,
    require_auth,
    using_default_password,
)
from pixie.web._flash import flash_context, set_flash
from pixie.web._settings_store import (
    KEY_DATETIME_FORMAT,
    KEY_DISPLAY_TZ,
    KEY_LIVE_ENV_EXTRA_CMDLINE,
    KEY_LIVE_ENV_IMAGE_SHA,
    SettingsStore,
    SettingValueError,
    format_ts,
)
from pixie.web._table_state import DEFAULT_PER_PAGE

_HERE = Path(__file__).resolve().parent
_TEMPLATES_DIR = _HERE / "_templates"
_STATIC_DIR = _HERE / "_static"

DEFAULT_STATE_DIR = Path("/var/lib/pixie")
STATE_DIR_ENV = "PIXIE_DATA_DIR"
# catalog.import.ok keeps at most this many parser problems in its details.
_IMPORT_PROBLEMS_KEPT = 100
FETCH_POOL_SIZE_ENV = "PIXIE_FETCH_POOL_SIZE"
DEFAULT_FETCH_POOL_SIZE = 4

# Catalog entry name of the pixie-live-env disk image the one-click
# "Set up live env" action fetches + selects. Matches the bundled seed
# catalog (and the release catalog fragment); its netboot bundle is
# resolved from the entry's ``netboot_src``, so only the image name is
# pinned here.
LIVE_ENV_IMAGE_ENTRY = "pixie-live-env"

# NBD supervisor knobs. In production ``--network=host`` covers the
# bind + port range; in dev / tests operators tweak.
NBD_PORT_BASE_ENV = "PIXIE_NBD_PORT_BASE"
NBD_BIND_ENV = "PIXIE_NBD_BIND"
DEFAULT_NBD_BIND = "0.0.0.0"
NBDKIT_BIN_ENV = "PIXIE_NBDKIT_BIN"
DEFAULT_NBDKIT_BIN = "nbdkit"

# TFTP subprocess supervision. OFF by default so unit-test / dev
# runs don't try to bind udp/69 (root-required); flipped on inside
# the container image by the compose file's default env.
TFTP_ENABLED_ENV = "PIXIE_TFTP_ENABLED"
TFTP_BIND_ENV = "PIXIE_TFTP_BIND"
TFTP_PORT_ENV = "PIXIE_TFTP_PORT"
TFTP_ROOT_ENV = "PIXIE_TFTP_ROOT"
TFTP_BIN_ENV = "PIXIE_TFTP_BIN"
DEFAULT_TFTP_BIND = "0.0.0.0"
DEFAULT_TFTP_PORT = 69
DEFAULT_TFTP_BIN = "in.tftpd"


def _resolve_nbd_port_base() -> int:
    raw = (os.environ.get(NBD_PORT_BASE_ENV) or "").strip()
    if not raw:
        return DEFAULT_PORT_BASE
    try:
        return max(1, int(raw))
    except ValueError:
        return DEFAULT_PORT_BASE


def _resolve_nbd_bind() -> str:
    return (os.environ.get(NBD_BIND_ENV) or "").strip() or DEFAULT_NBD_BIND


def _resolve_nbdkit_bin() -> str:
    return (os.environ.get(NBDKIT_BIN_ENV) or "").strip() or DEFAULT_NBDKIT_BIN


def _tftp_enabled() -> bool:
    return (os.environ.get(TFTP_ENABLED_ENV) or "").strip().lower() in ("1", "true", "yes", "on")


def _resolve_tftp_bind() -> str:
    return (os.environ.get(TFTP_BIND_ENV) or "").strip() or DEFAULT_TFTP_BIND


def _resolve_tftp_port() -> int:
    raw = (os.environ.get(TFTP_PORT_ENV) or "").strip()
    if not raw:
        return DEFAULT_TFTP_PORT
    try:
        return max(1, int(raw))
    except ValueError:
        return DEFAULT_TFTP_PORT


def _resolve_tftp_root() -> Path:
    override = (os.environ.get(TFTP_ROOT_ENV) or "").strip()
    return Path(override) if override else DEFAULT_TFTP_ROOT


def _resolve_tftp_bin() -> str:
    return (os.environ.get(TFTP_BIN_ENV) or "").strip() or DEFAULT_TFTP_BIN


def _resolve_default_boot_mode() -> str:
    """Boot mode a freshly-discovered MAC auto-registers with.

    ``PIXIE_DEFAULT_BOOT_MODE`` override -> :data:`DEFAULT_BOOT_MODE`
    (``pixie-inventory``). An unknown value falls back to the default
    rather than seeding an unrenderable mode on every new machine."""
    override = (os.environ.get("PIXIE_DEFAULT_BOOT_MODE") or "").strip()
    if override in BOOT_MODES:
        return override
    return DEFAULT_BOOT_MODE


def _resolve_state_dir() -> Path:
    """Where pixie writes state.db + blobs/ + artifacts/.

    Falls back to a per-invocation tempdir when the default
    ``/var/lib/pixie`` is not writable (test environments), so tests
    don't have to set env-vars to construct the app.
    """
    override = os.environ.get(STATE_DIR_ENV, "").strip()
    if override:
        return Path(override)
    if os.access(str(DEFAULT_STATE_DIR.parent), os.W_OK):
        DEFAULT_STATE_DIR.mkdir(parents=True, exist_ok=True)
        return DEFAULT_STATE_DIR
    return Path(tempfile.mkdtemp(prefix="pixie-state-"))


def _resolve_fetch_pool_size() -> int:
    raw = (os.environ.get(FETCH_POOL_SIZE_ENV) or "").strip()
    if not raw:
        return DEFAULT_FETCH_POOL_SIZE
    try:
        n = int(raw)
    except ValueError:
        return DEFAULT_FETCH_POOL_SIZE
    return max(1, n)


class NotAuthenticated(Exception):
    """Raised by the UI dependency when a browser request lacks the
    session cookie. The exception handler redirects to /ui/login."""


def _respawn_exports_at_startup(app: FastAPI) -> None:
    """Walk ``exports_store.list()`` and spawn nbdkit for each row
    whose catalog blob still exists on disk. Called once from the
    lifespan startup path so an operator who bounces the container
    (rebuild + recreate) does not come back to a wall of
    ``status=error nbdkit exited`` rows in the /ui/exports table.

    Runs BEFORE ``yield`` so the first ``GET /pxe/<mac>`` served
    after startup sees the exports as ``running`` again. Errors on
    an individual export (missing blob, nbdkit refuses to spawn)
    update that row's ``status`` + ``error`` but do NOT abort
    startup; the other exports still respawn.
    """
    import logging as _logging

    log = _logging.getLogger(__name__)
    catalog = app.state.catalog_store
    exports_store = app.state.exports_store
    nbd = app.state.nbd_server
    for export in exports_store.list():
        blob_path = catalog.blob_path(export.content_sha256)
        if not blob_path.exists():
            exports_store.update_runtime(
                export.name,
                nbd_port=0,
                status="error",
                error=f"blob missing at {blob_path}",
            )
            log.warning(
                "export %s: blob missing at %s; leaving row in error state",
                export.name,
                blob_path,
            )
            continue
        try:
            port = nbd.spawn(export.name, blob_path)
        except RuntimeError as exc:
            exports_store.update_runtime(
                export.name,
                nbd_port=0,
                status="error",
                error=f"respawn failed: {exc}",
            )
            log.warning("export %s: respawn failed: %s", export.name, exc)
            continue
        exports_store.update_runtime(export.name, nbd_port=port, status="running", error="")
        log.info("export %s: respawned on port %d", export.name, port)
        events = getattr(app.state, "events_log", None)
        if events is not None:
            events.emit(
                EXPORT_NBDKIT_SPAWNED,
                subject_kind="export",
                subject_id=export.name,
                summary=f"nbdkit respawned on port {port} (startup)",
                details={"nbd_port": port, "reason": "startup-respawn"},
            )


def _respawn_overlays_at_startup(app: FastAPI) -> None:
    """Walk the ``overlays`` table and spawn qemu-nbd for each row
    whose qcow2 file still exists on disk. Same intent as
    :func:`_respawn_exports_at_startup` but for the persistent
    per-machine overlay path. Missing qcow2 files land the row in
    ``status=error`` -- the next plan render lazy-creates a fresh
    one, which is the operator-visible reset semantics.
    """
    import logging as _logging
    from pathlib import Path as _Path

    from pixie.pxe._renderer import _overlay_export_name

    log = _logging.getLogger(__name__)
    overlays_store = app.state.overlays_store
    nbd = app.state.nbd_server
    for overlay in overlays_store.list_all():
        qcow2_path = _Path(overlay.qcow2_path)
        if not qcow2_path.exists():
            overlays_store.update_runtime(
                overlay.alias,
                nbd_port=0,
                status="error",
                error=f"qcow2 missing at {qcow2_path}",
            )
            log.warning("overlay %s: qcow2 missing at %s", overlay.alias, qcow2_path)
            continue
        # No ``--offset`` bookkeeping in the extract-at-fetch design:
        # each qcow2 was created with ``backing_file`` pointing at
        # whichever file preferred_serve_path yields, so qemu-nbd
        # serves the right partition at offset 0 already.
        try:
            port = nbd.spawn_qcow2(
                _overlay_export_name(overlay),
                qcow2_path,
            )
        except RuntimeError as exc:
            overlays_store.update_runtime(
                overlay.alias,
                nbd_port=0,
                status="error",
                error=f"respawn failed: {exc}",
            )
            log.warning("overlay %s: qemu-nbd respawn failed: %s", overlay.alias, exc)
            continue
        overlays_store.update_runtime(
            overlay.alias,
            nbd_port=port,
            status="running",
            error="",
        )
        log.info("overlay %s: respawned on port %d", overlay.alias, port)


def _require_ui_auth(request: Request) -> None:
    if not request.session.get(SESSION_AUTHED_KEY):
        raise NotAuthenticated


#: How many "recent events" tiles the per-portion cards show above
#: the /ui/events log link. Tuned once here rather than sprinkled
#: through the /ui/catalog + /ui/machines handlers as a magic 10.
_RECENT_EVENTS_LIMIT = 10


def _deployment_envvar_docs() -> list[dict[str, str]]:
    """Documentation rows for the Settings > Deployment card. Kept in
    ONE place so the docs and the actual env-var constants (elsewhere
    in this module + in ``_auth``) can't drift silently. Rendered
    verbatim in ``settings.html``; each row = one variable."""
    from pixie.web._auth import ADMIN_PASSWORD_ENV

    return [
        {
            "name": ADMIN_PASSWORD_ENV,
            "default": "",
            "purpose": (
                "Password for the /ui/login form. MUST be set; pixie"
                " refuses UI writes when unset. The compose bundle"
                " ships with a random default operators are expected"
                " to replace."
            ),
        },
        {
            "name": "PIXIE_PUBLIC_HOST",
            "default": "127.0.0.1",
            "purpose": (
                "LAN hostname or IP pixie tells iPXE targets to fetch"
                " artifacts from. Set to the pixie host's LAN address"
                " on the deploy so PXE targets can reach it. The"
                " compose bundle sources this from PIXIE_HOST_ADDR"
                " in envvars."
            ),
        },
        {
            "name": "PIXIE_NBD_PUBLIC_HOST",
            "default": "PIXIE_PUBLIC_HOST",
            "purpose": (
                "Separate NBD-server hostname if pixie is fronted by a"
                " reverse proxy for HTTP but NBD is direct. Usually"
                " equal to PIXIE_PUBLIC_HOST."
            ),
        },
        {
            "name": STATE_DIR_ENV,
            "default": str(DEFAULT_STATE_DIR),
            "purpose": (
                "State root. Holds state.db, blobs (fetched image"
                " bytes), artifacts (extracted netboot bundles), and"
                " live-env by default."
            ),
        },
        {
            "name": "PIXIE_LIVE_ENV_EXTRA_CMDLINE",
            "default": "",
            "purpose": (
                "Extra kernel-cmdline tokens appended to every"
                " pixie-live-env chain. Global default; a machine"
                " with its own extra_cmdline binding overrides. See"
                " the Live env page for the live-editable override."
            ),
        },
        {
            "name": "PIXIE_DEFAULT_BOOT_MODE",
            "default": "pixie-inventory",
            "purpose": (
                "Boot mode a freshly-discovered MAC auto-registers with."
                " Default 'pixie-inventory' is non-destructive (collects"
                " lshw + disks, posts them, exits) and one-shot: the first"
                " inventory POST flips it to 'ipxe-exit' so a PXE-first"
                " box does not re-inventory. Set 'ipxe-exit' for the old"
                " exit-by-default behaviour."
            ),
        },
        {
            "name": "PIXIE_LIVE_ENV_IMAGE_SHA",
            "default": "",
            "purpose": (
                "Disk-image content sha (64 hex) the live-env boot modes"
                " boot over EPHEMERAL nbdboot. When set (and the image +"
                " its netboot bundle are fetched) the pixie-inventory /"
                " -tui / -flash-* modes stream this image over NBD --"
                " dracut brings the NIC up where the retired squashfs"
                " live-boot hung on some boards. Empty means those modes"
                " degrade to the unavailable plan. Live-editable override"
                " on the Live env page."
            ),
        },
        {
            "name": "PIXIE_SEED_CATALOG",
            "default": "1",
            "purpose": (
                "Seed a fresh (empty) catalog from the bundled curated"
                " catalog (the netboot-capable nosi subset) on first"
                " start. Set to 0 to start with an empty catalog. Runs"
                " once; never clobbers an operator-populated catalog."
            ),
        },
        {
            "name": "PIXIE_SESSION_SECRET",
            "default": "",
            "purpose": (
                "Signing key for the /ui login session cookie. Set it"
                " (any long random string) to keep operators logged in"
                " across restarts and to share one key across multiple"
                " workers. Unset: pixie persists a generated key under"
                " the data dir, stable for a single-worker deploy."
            ),
        },
        {
            "name": "PIXIE_FETCH_RETRY",
            "default": "10",
            "purpose": (
                "curl retry count for a catalog fetch. Lower it on a"
                " flaky mirror to fail fast instead of sitting through"
                " the full retry backoff."
            ),
        },
        {
            "name": "PIXIE_FETCH_RETRY_DELAY",
            "default": "5",
            "purpose": "Seconds curl waits between catalog-fetch retries.",
        },
        {
            "name": "PIXIE_FETCH_RETRY_MAX_TIME",
            "default": "900",
            "purpose": (
                "Overall curl time budget (seconds) for one catalog"
                " fetch across all retries before it gives up."
            ),
        },
        {
            "name": FETCH_POOL_SIZE_ENV,
            "default": str(DEFAULT_FETCH_POOL_SIZE),
            "purpose": (
                "How many catalog fetches run in parallel. Bump for"
                " a fast pipe with lots of catalog entries; lower on"
                " a shared network so a fetch storm doesn't starve"
                " concurrent flashes."
            ),
        },
        {
            "name": NBD_BIND_ENV,
            "default": DEFAULT_NBD_BIND,
            "purpose": (
                "Address nbdkit binds each per-image export to. Under"
                " --network=host on the compose deploy, 0.0.0.0"
                " reaches the LAN."
            ),
        },
        {
            "name": NBD_PORT_BASE_ENV,
            "default": "10809",
            "purpose": (
                "First TCP port nbdkit reserves for exports; each"
                " subsequent export lands on the next free port."
            ),
        },
        {
            "name": NBDKIT_BIN_ENV,
            "default": DEFAULT_NBDKIT_BIN,
            "purpose": "Path to the nbdkit binary. Defaults to `nbdkit` on $PATH.",
        },
        {
            "name": TFTP_ENABLED_ENV,
            "default": "false",
            "purpose": (
                "Set to 1 / true / yes / on to bring pixie's in-process"
                " TFTP responder up on startup. Requires udp/69, hence"
                " root; the compose file's --network=host + running as"
                " root inside the container handles this."
            ),
        },
        {
            "name": TFTP_BIND_ENV,
            "default": DEFAULT_TFTP_BIND,
            "purpose": "Address pixie's TFTP responder listens on.",
        },
        {
            "name": TFTP_PORT_ENV,
            "default": str(DEFAULT_TFTP_PORT),
            "purpose": "UDP port for pixie's TFTP responder. Standard PXE assumes 69.",
        },
        {
            "name": TFTP_ROOT_ENV,
            "default": "(package-bundled iPXE binaries)",
            "purpose": (
                "Directory pixie serves over TFTP. Defaults to the"
                " iPXE binaries pixie ships (undionly.kpxe, ipxe.efi)."
            ),
        },
        {
            "name": TFTP_BIN_ENV,
            "default": DEFAULT_TFTP_BIN,
            "purpose": "Path to the in.tftpd binary. Only used when TFTP is enabled.",
        },
    ]


def _deployment_state() -> dict[str, Any]:
    """Snapshot of the resolved deployment knobs for rendering in the
    Settings > Deployment card's DHCP + listen sections. Reads the
    resolvers above (each hides the env-var fallback chain) so the
    card shows the actual values pixie is using right now."""
    host = (os.environ.get("PIXIE_PUBLIC_HOST") or "").strip() or "127.0.0.1"
    return {
        "host": host,
        "port": 8080,  # pixie's HTTP listener is hard-coded on the compose bundle
        "tftp_enabled": _tftp_enabled(),
        "tftp_bind": _resolve_tftp_bind(),
        "tftp_port": _resolve_tftp_port(),
        "tftp_root": str(_resolve_tftp_root()),
        "nbd_bind": _resolve_nbd_bind(),
        "nbd_port_base": _resolve_nbd_port_base(),
    }


def _fetch_would_be_noop(entry: Any, store: Any) -> bool:
    """Would :func:`pixie.catalog._fetcher.fetch` take its fast path
    for this entry? True iff the entry is flagged fetched AND the
    corresponding on-disk artifact (blob for a disk image, unpacked
    manifest.json for a tar.gz netboot bundle) is still present.

    Used by the ``/ui/catalog/fetch`` handler to distinguish an
    Update click that would produce no visible change from one that
    would actually re-download bytes. The operator gets a
    catalog.fetch.unchanged event + a short-lived "already at latest"
    pill instead of a millisecond flicker on the fetching badge."""
    if not getattr(entry, "content_sha256", ""):
        return False
    if entry.format == "tar.gz":
        manifest = store.artifact_path(entry.content_sha256, "manifest.json")
        return bool(manifest.is_file())
    blob = store.blob_path(entry.content_sha256)
    return bool(blob.is_file())


def _recent_events_for(events_log: EventsLog, subject_kind: str) -> list[Event]:
    """Tail of the events log filtered to one subject kind. Callers
    are the per-portion recent-events cards on the catalog and
    machines list pages (the per-machine detail page uses a filtered
    read with ``subject_id`` + a larger limit and does not go
    through this helper)."""
    return events_log.list(subject_kind=subject_kind, limit=_RECENT_EVENTS_LIMIT)


def _machine_image_cell(machine: Any, image_names: dict[str, str]) -> tuple[str, str]:
    """``(sha, display_name)`` for the machines-list Image column.

    Returns ``("", "")`` when the machine's boot mode does not consume a
    disk image (ipxe-exit / inventory / tui) or nothing is bound -- the
    column then renders a muted dash instead of a stale sha. Otherwise
    ``sha`` links to ``/ui/images/<sha>`` and ``display_name`` is the
    catalog name (``""`` -> the caller falls back to a short sha, e.g.
    for an orphan blob whose entry was deleted after the bind)."""
    if machine.boot_mode not in IMAGE_BOOT_MODES or not machine.image_content_sha256:
        return ("", "")
    sha = machine.image_content_sha256
    return (sha, image_names.get(sha, ""))


def _list_redirect(base: str, return_qs: str) -> RedirectResponse:
    """303 back to a filtered list view, preserving the ``?q=...&sort=...``
    query the action form round-tripped so the operator's filter / sort /
    page survives the POST (instead of being dumped back to the unfiltered
    list). ``return_qs`` is the raw query string of the page the form was
    submitted from (``request.url.query`` in the template); CR/LF is
    stripped so it can't inject a Location header, and it only ever
    appends after ``?`` -- it can never change the ``base`` path."""
    qs = "".join(ch for ch in (return_qs or "") if ch not in "\r\n").strip()
    url = f"{base}?{qs}" if qs else base
    return RedirectResponse(url=url, status_code=status.HTTP_303_SEE_OTHER)


def _reset_overlay_row(state: Any, alias: str) -> bool:
    """Tear down one persistent overlay by ``alias``: terminate its
    qemu-nbd, unlink the qcow2, drop the ``overlays`` row, and emit
    ``overlay.reset``.

    Returns True iff a row existed. Idempotent: a missing row or a
    missing file are both no-ops. Shared by the per-machine Reset button
    and the Overlays page (single Reset + bulk Prune) so every teardown
    path behaves identically. Kills qemu-nbd first so the qcow2 isn't
    held open when we unlink it. The next nbdboot that references the
    alias lazy-recreates a fresh qcow2 from the base image."""
    from pathlib import Path as _Path

    from pixie.events._kinds import OVERLAY_RESET
    from pixie.pxe._renderer import _overlay_export_name

    overlays = state.overlays_store
    row = overlays.get(alias)
    if row is None:
        return False
    state.nbd_server.terminate(_overlay_export_name(row))
    with contextlib_suppress(FileNotFoundError, OSError):
        _Path(row.qcow2_path).unlink()
    overlays.delete(alias)
    events = getattr(state, "events_log", None)
    if events is not None:
        events.emit(
            OVERLAY_RESET,
            subject_kind="overlay",
            subject_id=alias,
            summary=f"overlay {alias!r} reset (image {row.image_sha[:12]})",
            details={"alias": alias, "image_sha": row.image_sha, "attached_mac": row.attached_mac},
        )
    return True


def _seed_catalog_at_startup(app: FastAPI) -> None:
    """Seed a fresh (empty) catalog from the bundled curated catalog on
    first start, so a plain deploy comes up with the netboot-capable set
    offline. Gated on ``PIXIE_SEED_CATALOG`` (default on) and a one-shot
    ``catalog.seeded`` settings marker so it runs exactly once and never
    clobbers an operator-populated catalog: a non-empty catalog is left
    untouched (the marker is still set so the check is skipped next
    time). A bad bundled file is logged, not fatal -- the app must come
    up regardless."""
    import logging

    from pixie.catalog import (
        CATALOG_SEEDED_KEY,
        SEED_CATALOG_ENV,
        bundled_catalog_bytes,
    )
    from pixie.catalog._schema import parse_catalog_toml

    if (os.environ.get(SEED_CATALOG_ENV, "1") or "").strip() == "0":
        return
    settings = app.state.settings_store
    if settings.get(CATALOG_SEEDED_KEY):
        return
    store = app.state.catalog_store
    if store.list_entries():
        # Existing catalog (upgrade path): mark seeded, don't pollute.
        settings.set_value(CATALOG_SEEDED_KEY, "1")
        return
    problems: list[str] = []
    try:
        entries = parse_catalog_toml(bundled_catalog_bytes(), problems=problems)
    except (ValueError, OSError) as exc:
        logging.getLogger(__name__).warning("catalog seed: bundled catalog unreadable: %s", exc)
        return
    for entry in entries:
        store.import_entry(entry)
    settings.set_value(CATALOG_SEEDED_KEY, "1")
    events = getattr(app.state, "events_log", None)
    if events is not None:
        events.emit(
            CATALOG_IMPORT_OK,
            subject_kind="catalog",
            subject_id="(bundled)",
            summary=f"seeded {len(entries)} curated catalog entries on first start",
            details={
                "count": len(entries),
                "source": "bundled",
                "problems": problems[:_IMPORT_PROBLEMS_KEPT],
                "problem_count": len(problems),
            },
        )


def _resolve_session_secret(state_dir: Path) -> str:
    """Return a STABLE session-cookie signing key.

    ``PIXIE_SESSION_SECRET`` wins if set. Otherwise a generated key is
    persisted under the state dir and reused, because a fresh key on
    every ``create_app()`` logs every operator out on each container
    recreate and hands each uvicorn worker a different key (cookies then
    fail to verify mid-session). Falls back to an in-process key if the
    state dir isn't writable -- still stable for the life of the process.
    """
    env = os.environ.get("PIXIE_SESSION_SECRET")
    if env:
        return env
    secret_path = state_dir / "session_secret"
    try:
        existing = secret_path.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    except OSError:
        pass
    secret = secrets.token_urlsafe(32)
    try:
        secret_path.write_text(secret, encoding="utf-8")
        secret_path.chmod(0o600)
    except OSError:
        pass
    return secret


@dataclass(frozen=True)
class _BlobUsers:
    """What reads a catalog entry's bytes, for the catalog's delete-blob
    action. ``machines`` and ``exports`` can be overridden with
    ``force``; ``overlays`` and ``live_env`` cannot."""

    machines: list[str]
    exports: list[str]
    overlays: list[str]
    live_env: bool

    @property
    def warns(self) -> bool:
        return bool(self.machines or self.exports)

    @property
    def blocks_delete(self) -> bool:
        return bool(self.overlays or self.live_env)


def _blob_users(state: Any, entry: Any) -> _BlobUsers:
    """Uses of ``entry``'s bytes. A netboot bundle's kernel and initrd
    boot every disk image whose ``netboot_src`` is the ``src`` of a
    bundle entry with the same bytes, so a bundle also takes those disk
    images' machines, overlays and live-env selection. Exports serve a
    disk image's own bytes and count only for the entry's own sha."""
    sha = entry.content_sha256
    if not sha:
        return _BlobUsers([], [], [], False)
    shas = {sha}
    if not entry.is_bindable():
        entries = state.catalog_store.list_entries()
        bundle_srcs = {
            e.src for e in entries if e.content_sha256 == sha and not e.is_bindable() and e.src
        }
        shas |= {
            e.content_sha256 for e in entries if e.netboot_src in bundle_srcs and e.content_sha256
        }
    return _BlobUsers(
        machines=[m.mac for m in state.machines_store.list() if m.image_content_sha256 in shas],
        exports=[
            e.name
            for e in state.exports_store.list()
            if e.content_sha256 == sha and state.nbd_server.port_for(e.name) is not None
        ],
        overlays=[o.alias for o in state.overlays_store.list_all() if o.image_sha in shas],
        live_env=state.settings_store.resolve_live_env_image_sha() in shas,
    )


def create_app() -> FastAPI:
    """Build the FastAPI app. Factory shape so tests can construct a
    fresh app per fixture without global state."""

    @asynccontextmanager
    async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
        # startup: state already attached below; kick off TFTP if
        # enabled (bind udp/69 requires root; disabled in unit / dev).
        if getattr(app.state, "tftp_server", None) is not None:
            try:
                app.state.tftp_server.start()
                events = getattr(app.state, "events_log", None)
                if events is not None:
                    events.emit(TFTP_STARTED, summary="tftp subprocess up")
            except RuntimeError as exc:
                import logging as _logging

                _logging.getLogger(__name__).warning("tftp start failed: %s", exc)
        # Re-spawn nbdkit for every stored export whose catalog blob
        # still exists. A container recreate takes down nbdkit
        # subprocesses (they are children of the previous uvicorn),
        # but the export rows in state.db persist. Without this
        # startup pass the rows come back as ``status=error``
        # ``nbdkit exited`` forever until an operator deletes + POSTs
        # them again. Idempotent per name; harmless on cold boot
        # (empty export list -> no-op).
        _respawn_exports_at_startup(app)
        # Same intent for persistent named overlays: any qcow2 whose
        # file still exists gets a qemu-nbd resurrected so the next
        # ``GET /pxe/<mac>`` for a machine bound to a non-blank
        # ``overlay_alias`` finds a running export at a known port.
        # Idempotent.
        _respawn_overlays_at_startup(app)
        try:
            yield
        finally:
            # Stop children on graceful shutdown so a Ctrl-C +
            # restart doesn't leave orphan processes clinging to
            # NBD ports or udp/69.
            with contextlib_suppress(Exception):
                app.state.nbd_server.stop()
            if getattr(app.state, "tftp_server", None) is not None:
                with contextlib_suppress(Exception):
                    app.state.tftp_server.stop()
                    events = getattr(app.state, "events_log", None)
                    if events is not None:
                        events.emit(TFTP_STOPPED, summary="tftp subprocess down")

    app = FastAPI(
        title="pixie",
        version=pixie.__version__,
        description="Bare-metal netboot appliance.",
        lifespan=_lifespan,
    )

    # State on app.state. Route handlers read via
    # ``request.app.state.<name>``.
    state_dir = _resolve_state_dir()
    app.state.catalog_store = CatalogStore(state_dir)
    app.state.exports_store = ExportsStore(app.state.catalog_store.db_path)
    app.state.overlays_store = OverlaysStore(app.state.catalog_store.db_path)
    app.state.machines_store = MachinesStore(
        app.state.catalog_store.db_path, default_boot_mode=_resolve_default_boot_mode()
    )
    app.state.events_log = EventsLog(app.state.catalog_store.db_path)
    app.state.settings_store = SettingsStore(app.state.catalog_store.db_path)
    # Seed the curated catalog on a fresh deploy (env-gated, one-shot).
    _seed_catalog_at_startup(app)
    app.state.nbd_server = NbdServer(
        port_base=_resolve_nbd_port_base(),
        bind=_resolve_nbd_bind(),
        nbdkit_bin=_resolve_nbdkit_bin(),
    )
    # Root for per-machine qcow2 overlay files. Sub-directory under
    # the state dir so a single ``PIXIE_DATA_DIR`` override still
    # relocates everything (catalog blobs + overlays + state.db)
    # together.
    app.state.overlays_dir = state_dir / "overlays"
    app.state.overlays_dir.mkdir(parents=True, exist_ok=True)
    app.state.pxe_renderer = PlanRenderer(
        catalog=app.state.catalog_store,
        exports=app.state.exports_store,
        overlays=app.state.overlays_store,
        nbd=app.state.nbd_server,
        overlays_dir=app.state.overlays_dir,
    )
    app.state.tftp_server = (
        TftpServer(
            bind=_resolve_tftp_bind(),
            port=_resolve_tftp_port(),
            root=_resolve_tftp_root(),
            bin=_resolve_tftp_bin(),
        )
        if _tftp_enabled()
        else None
    )
    app.state.fetch_pool = ThreadPoolExecutor(
        max_workers=_resolve_fetch_pool_size(),
        thread_name_prefix="pixie-fetch",
    )
    app.state.fetch_states = {}
    # Progress for the one-click "Set up live env" action (fetch the
    # pixie-live-env image + its bundle, then select the image). One per
    # pixie, mirrors a fetch_states entry: state running/done/error +
    # step + the underlying fetch's phase/byte counters.
    app.state.live_env_setup_state = {}

    # SessionMiddleware signs the ``pixie-token`` cookie. Sliding TTL:
    # 7 days from last touch. ``https_only=False`` because pixie is
    # LAN-only by design; operators front with TLS if they want it.
    app.add_middleware(
        SessionMiddleware,
        secret_key=_resolve_session_secret(Path(str(app.state.catalog_store.db_path)).parent),
        session_cookie=SESSION_COOKIE,
        max_age=60 * 60 * 24 * 7,
        same_site="strict",
        https_only=False,
    )

    templates = Jinja2Templates(directory=str(_TEMPLATES_DIR), context_processors=[flash_context])
    # Friendly boot-mode labels (mode -> {icon, short, desc}) available to
    # every template + the machines-list poller JS, so raw mode strings
    # like ``pixie-flash-once`` render as "Flash once" with a tooltip.
    from pixie.machines._store import BOOT_MODE_META as _BOOT_MODE_META

    templates.env.globals["boot_mode_meta_map"] = dict(_BOOT_MODE_META)
    # Register the table-helpers query-string builder as a Jinja
    # global so the pagination + search macros can compose links
    # without every template having to reach into ``request.url``.
    from pixie.web._table_state import build_query_string as _qs_helper

    templates.env.globals["_qs"] = _qs_helper

    # ``fmt_ts`` folds a raw ISO-8601 timestamp (as pixie writes them
    # to state.db) through the operator's current Settings picks:
    # timezone + strftime pattern. A closure over ``app.state.settings_store``
    # keeps the filter dependency-free at the call site
    # (``{{ e.ts | fmt_ts }}``) while still picking up a live Settings
    # change on the next render, since ``resolve_*`` reads the DB on
    # every call.
    def _fmt_ts_filter(raw: str) -> str:
        return format_ts(raw or "", app.state.settings_store)

    templates.env.filters["fmt_ts"] = _fmt_ts_filter

    from pixie.web._inventory import humanize_bytes, humanize_hz

    templates.env.filters["humanize_bytes"] = humanize_bytes
    templates.env.filters["humanize_hz"] = humanize_hz
    if _STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")

    # ---------- exception handlers -----------------------------------

    @app.exception_handler(NotAuthenticated)
    async def _redirect_to_login(_request: Request, _exc: NotAuthenticated) -> RedirectResponse:
        return RedirectResponse(url="/ui/login", status_code=status.HTTP_303_SEE_OTHER)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse | RedirectResponse:
        # A bad/missing form field on a ``/ui/*`` POST should land the
        # operator back on the page with a flash banner, not a raw JSON
        # 422 that ejects them out of the HTML UI with only the browser
        # Back button to recover. The JSON API paths keep the
        # machine-readable 422.
        if request.url.path.startswith("/ui/"):
            set_flash(
                request,
                "That form was invalid or incomplete; nothing was changed.",
                "danger",
            )
            ref = urlparse(request.headers.get("referer", "")).path
            back = ref if ref.startswith("/ui/") else "/ui/machines"
            return RedirectResponse(url=back, status_code=status.HTTP_303_SEE_OTHER)
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={"detail": exc.errors()},
        )

    # ---------- open routes ------------------------------------------

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"status": "ok", "service": "pixie", "version": pixie.__version__}

    @app.api_route("/pivot/nbdboot.cpio.gz", methods=["GET", "HEAD"])
    def pivot_nbdboot() -> Response:
        """Serve the nbdboot pivot overlay as a gzipped newc-cpio.

        Loaded by ``ipxe/nbdboot.j2`` as a supplementary ``initrd``
        directive after nosi's own initrd. Linux concatenates cpio
        streams during initramfs unpack; same-path entries from a
        later overlay win, so ``/scripts/nbdboot`` here shadows any
        legacy ``/scripts/ramboot`` in nosi's baked initrd -- and a
        future nosi release can ship a generic initrd (no
        pixie-flavour pivot script) without breaking anything on
        pixie's side.

        Route is OPEN by design (the target holds no session cookie
        at boot). Built once per app startup from
        :mod:`pixie.pivot`; the bytes are byte-identical across
        builds so a downstream cacher can treat the URL as
        immutable per pixie release."""
        from pixie.pivot import build_pivot_cpio_gz

        # Rebuilt lazily but memoised on ``app.state`` so the second
        # + subsequent hits don't pay the (~ms) cpio-assembly cost.
        blob = getattr(app.state, "pivot_nbdboot_cpio_gz", None)
        if blob is None:
            blob = build_pivot_cpio_gz()
            app.state.pivot_nbdboot_cpio_gz = blob
        return Response(content=blob, media_type="application/gzip")

    @app.get("/", include_in_schema=False)
    def root() -> RedirectResponse:
        return RedirectResponse(url="/ui/", status_code=status.HTTP_303_SEE_OTHER)

    # ---------- ui: login / logout / dashboard -----------------------

    @app.get("/ui/login", response_class=HTMLResponse)
    def ui_login_form(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "version": pixie.__version__,
                "error": None,
                "authed": False,
                "page": "login",
                "using_default_password": using_default_password(),
            },
        )

    @app.post("/ui/login", response_class=HTMLResponse)
    def ui_login(request: Request, password: str = Form(...)) -> Any:
        events = getattr(request.app.state, "events_log", None)
        if not check_password(password):
            if events is not None:
                events.emit(
                    AUTH_LOGIN_FAILED,
                    summary="wrong password",
                )
            return templates.TemplateResponse(
                request,
                "login.html",
                {
                    "version": pixie.__version__,
                    "error": "Invalid password.",
                    "authed": False,
                    "page": "login",
                    "using_default_password": using_default_password(),
                },
                status_code=status.HTTP_401_UNAUTHORIZED,
            )
        if events is not None:
            events.emit(AUTH_LOGIN_SUCCEEDED, summary="admin logged in")
        request.session[SESSION_AUTHED_KEY] = True
        return RedirectResponse(url="/ui/", status_code=status.HTTP_303_SEE_OTHER)

    @app.post("/ui/logout")
    def ui_logout(request: Request) -> RedirectResponse:
        request.session.clear()
        return RedirectResponse(url="/ui/login", status_code=status.HTTP_303_SEE_OTHER)

    @app.get("/ui/", response_class=HTMLResponse)
    def ui_dashboard(
        request: Request,
        _auth: None = Depends(_require_ui_auth),
    ) -> HTMLResponse:
        # Landing page: summary counts + latest events. The catalog
        # moved to its own /ui/catalog route so the brand pill's
        # "Home" click lands on a page that reads as a status
        # overview rather than a management surface.
        events = request.app.state.events_log.list(limit=10)
        stats = _dashboard_stats(request)
        return templates.TemplateResponse(
            request,
            "dashboard.html",
            {
                "version": pixie.__version__,
                "stats": stats,
                "events": events,
                "authed": True,
                "page": "dashboard",
            },
        )

    @app.get("/ui/catalog", response_class=HTMLResponse)
    def ui_catalog(
        request: Request,
        q: str = "",
        page: int = 1,
        per_page: int = DEFAULT_PER_PAGE,
        sort: str = "",
        dir: str = "",
        _auth: None = Depends(_require_ui_auth),
    ) -> HTMLResponse:
        """Sources-only catalog listing: the URLs pixie can fetch, with
        their fetch state. NBD-serving state and overlay usage moved to
        the Images view (each fetched disk-image source materialises an
        image; usages key off the disk content sha, not the catalog
        row). Netboot bundles are served as HTTP artifacts from
        ``/artifacts/<sha>/{vmlinuz,initrd}``, never over NBD."""
        from pixie.web._table_state import (
            filter_rows,
            parse_pagination,
            parse_sort,
            sort_rows,
        )

        catalog = request.app.state.catalog_store
        events_log = request.app.state.events_log
        all_entries = catalog.list_entries()
        filtered = filter_rows(
            all_entries,
            q,
            fields=("name", "src", "netboot_src", "arch", "format", "description"),
        )
        sort_state = parse_sort(
            dict(request.query_params),
            allowed={
                "name": "name",
                "format": "format",
                "arch": "arch",
                "added_at": "added_at",
                "size_bytes": "size_bytes",
            },
            default_column="name",
        )
        filtered = sort_rows(filtered, sort_state)
        page_state = parse_pagination(dict(request.query_params), total=len(filtered))
        page_entries = filtered[page_state.offset : page_state.offset + page_state.per_page]
        preserved = {
            k: v
            for k, v in {
                "q": q,
                "sort": sort_state.column if sort_state.column != "name" else "",
                "dir": sort_state.direction if sort_state.direction != "asc" else "",
                "per_page": str(page_state.per_page)
                if page_state.per_page != DEFAULT_PER_PAGE
                else "",
            }.items()
            if v
        }
        # Most recent catalog-scoped events (add / delete / fetch
        # started / done / failed). Renders under the entry table
        # with a link to /ui/events for the full log. Same shape
        # lands on the machines list page so a per-portion events
        # surface is where the operator expects it to be.
        catalog_events = _recent_events_for(events_log, "entry")
        return templates.TemplateResponse(
            request,
            "catalog.html",
            {
                "version": pixie.__version__,
                "entries": page_entries,
                "fetch_states": request.app.state.fetch_states,
                "q": q,
                "sort": sort_state,
                "page_state": page_state,
                "preserved": preserved,
                "catalog_events": catalog_events,
                "default_catalog_url": DEFAULT_CATALOG_URL,
                "nosi_catalog_url": NOSI_CATALOG_URL,
                "authed": True,
                "page": "catalog",
            },
        )

    @app.get("/ui/catalog/{name}", response_model=None)
    def ui_catalog_detail(
        request: Request,
        name: str,
        _auth: None = Depends(_require_ui_auth),
    ) -> HTMLResponse | RedirectResponse:
        """Per-entry detail: description + sibling relations. A
        disk-image entry with a ``netboot_src`` URL surfaces its
        netboot-bundle sibling (if the operator has imported it); a
        netboot-bundle entry surfaces every disk-image entry pointing
        at its ``src`` via ``netboot_src``. Falls through to
        /ui/catalog on an unknown name."""
        from pixie.exports._routes import _refresh_row

        catalog = request.app.state.catalog_store
        entry = catalog.get_entry(name)
        if entry is None:
            return RedirectResponse(url="/ui/catalog", status_code=status.HTTP_303_SEE_OTHER)
        all_entries = catalog.list_entries()
        # Forward relation: this entry's netboot_src -> sibling bundle.
        forward = None
        if entry.netboot_src:
            forward = next((e for e in all_entries if e.src == entry.netboot_src), None)
        # Reverse relation: any disk image whose netboot_src == entry.src.
        backward = [e for e in all_entries if e.netboot_src == entry.src] if entry.src else []
        # NBD export state for the entry itself (disk images only).
        exp = None
        if entry.bindable and entry.content_sha256:
            for row in request.app.state.exports_store.list():
                if row.content_sha256 == entry.content_sha256:
                    exp = _refresh_row(
                        row,
                        request.app.state.nbd_server,
                        request.app.state.exports_store,
                        request.app.state.events_log,
                    )
                    break
        return templates.TemplateResponse(
            request,
            "catalog_detail.html",
            {
                "version": pixie.__version__,
                "entry": entry,
                "fetch_state": (request.app.state.fetch_states.get(entry.name) or {}),
                "netboot_sibling": forward,
                "disk_image_users": backward,
                "export": exp,
                "warn_delete": bool(request.query_params.get("warn_delete")),
                "warn_delete_blob": bool(request.query_params.get("warn_delete_blob")),
                "warn_update": bool(request.query_params.get("warn_update")),
                "orphans_bundle_name": (
                    forward.name
                    if (forward is not None and entry.bindable and forward.fetched)
                    else None
                ),
                "breaks_nbdboot_for": [e.name for e in backward] if not entry.bindable else [],
                "blob_users": _blob_users(request.app.state, entry),
                "authed": True,
                "page": "catalog",
            },
        )

    @app.get("/ui/exports")
    def ui_exports_redirect() -> RedirectResponse:
        """Exports surfaced on the Images view (per disk content sha).
        Keep the URL alive as a permanent redirect so any operator
        bookmarks and any older docs still land on the right place."""
        return RedirectResponse(url="/ui/images", status_code=status.HTTP_308_PERMANENT_REDIRECT)

    # NB: there is deliberately no `/ui/exports/delete` route. Ephemeral
    # NBD exports are auto-managed (created on an nbdboot render, respawned
    # at startup); deleting one out from under a booting machine is a
    # footgun with no operator use-case, and no template ever offered the
    # button. Power users still have the audited `DELETE /exports/{name}`
    # JSON route. Persistent overlays -- the volumes operators DO manage --
    # live on the Overlays page.

    @app.get("/ui/machines", response_class=HTMLResponse)
    def ui_machines(
        request: Request,
        q: str = "",
        page: int = 1,
        per_page: int = DEFAULT_PER_PAGE,
        sort: str = "",
        dir: str = "",
        _auth: None = Depends(_require_ui_auth),
    ) -> HTMLResponse:
        from pixie.web._table_state import (
            filter_rows,
            parse_pagination,
            parse_sort,
            sort_rows,
        )

        all_machines = request.app.state.machines_store.list()
        filtered = filter_rows(
            all_machines,
            q,
            fields=(
                "name",
                "mac",
                "boot_mode",
                "image_content_sha256",
                "last_seen_ip",
                "labels",
                "target_disk_serial",
            ),
        )
        sort_state = parse_sort(
            dict(request.query_params),
            allowed={
                "name": "name",
                "mac": "mac",
                "boot_mode": "boot_mode",
                "last_seen_at": "last_seen_at",
                "last_seen_ip": "last_seen_ip",
                "discovered_at": "discovered_at",
            },
            default_column="last_seen_at",
            default_direction="desc",
        )
        filtered = sort_rows(filtered, sort_state)
        page_state = parse_pagination(dict(request.query_params), total=len(filtered))
        page_machines = filtered[page_state.offset : page_state.offset + page_state.per_page]
        preserved = {
            k: v
            for k, v in {
                "q": q,
                "sort": sort_state.column if sort_state.column != "last_seen_at" else "",
                "dir": sort_state.direction if sort_state.direction != "desc" else "",
                "per_page": str(page_state.per_page)
                if page_state.per_page != DEFAULT_PER_PAGE
                else "",
            }.items()
            if v
        }
        # Most recent machine-scoped events (bound / discovered /
        # inventory / status). Rendered under the machine table with
        # a link to /ui/events for the full log; the per-machine
        # detail page already does the same but filtered on that one
        # MAC.
        machine_events = _recent_events_for(request.app.state.events_log, "machine")
        # Resolve each bound image sha to a readable name so the Image
        # column links to /ui/images/<sha> instead of showing a bare
        # hash; the cell is blank for modes that don't consume an image.
        image_names = bindable_image_names(request.app.state.catalog_store)
        image_cells = {m.mac: _machine_image_cell(m, image_names) for m in page_machines}
        return templates.TemplateResponse(
            request,
            "machines.html",
            {
                "version": pixie.__version__,
                "machines": page_machines,
                "image_cells": image_cells,
                "q": q,
                "sort": sort_state,
                "page_state": page_state,
                "preserved": preserved,
                "machine_events": machine_events,
                "authed": True,
                "page": "machines",
            },
        )

    @app.get("/ui/machines/{mac}", response_model=None)
    def ui_machine_detail(
        request: Request,
        mac: str,
        bind_error: str = "",
        _auth: None = Depends(_require_ui_auth),
    ) -> HTMLResponse | RedirectResponse:
        """Per-machine detail: telemetry + boot-mode binding form +
        the inventory blob pixie stored on the row (from
        ``POST /pxe/<mac>/inventory``, driven by the live env's
        pixie CLI). ``mac`` may also be the machine's name. Falls
        through to /ui/machines when neither matches a row."""
        from pixie.machines._store import BOOT_MODE_META
        from pixie.web._bind_preview import bind_preview_text
        from pixie.web._inventory import normalise_inventory

        machine = request.app.state.machines_store.resolve(mac)
        if machine is None:
            return RedirectResponse(url="/ui/machines", status_code=status.HTTP_303_SEE_OTHER)
        inv = normalise_inventory(machine.inventory)
        events = request.app.state.events_log.list(
            subject_kind="machine",
            subject_id=machine.mac,
            limit=25,
        )
        # Bindable entries: fetched disk images (bindable=True on the
        # catalog schema means it has a content_sha256 an operator can
        # point a machine at). Netboot-bundle rows are excluded --
        # they are pointed at by the sibling disk-image row's
        # ``netboot_src``, not bound directly.
        bindable_entries = [
            e
            for e in request.app.state.catalog_store.list_entries()
            if getattr(e, "bindable", False)
        ]
        # Overlay aliases for the nbdboot-overlay picker. ALL overlays are
        # surfaced regardless of the machine's currently-bound image,
        # because selecting an overlay IMPLIES its base image (the picker
        # is how the operator chooses the image in this mode). Each is
        # shown free / held-here / held-elsewhere (the last rendered
        # disabled with the holder MAC) so the operator sees single-writer
        # locks up front instead of hitting a rejected bind. Overlays are
        # created on the Overlays page; this form never creates one.
        overlay_aliases = list(request.app.state.overlays_store.list_all())
        overlay_image_names = {
            e.content_sha256: e.name for e in bindable_entries if e.content_sha256
        }
        # Plain-English narration of what the next PXE will do given
        # the current bind. Rendered into the preview panel so an
        # operator sees a real description on page load, not a bare
        # placeholder that only fills in after a form-side JS edit.
        # The client-side JS refreshes this same string on any bind
        # form change; the server-side render is the correct initial
        # state (matches the JS's MODE_PREVIEWS shape).
        picked_image = next(
            (e for e in bindable_entries if e.content_sha256 == machine.image_content_sha256),
            None,
        )
        initial_bind_preview = bind_preview_text(
            boot_mode=machine.boot_mode,
            image_name=picked_image.name if picked_image else "",
            disk_label=machine.target_disk_serial,
            overlay_alias=machine.overlay_alias,
        )
        return templates.TemplateResponse(
            request,
            "machine_detail.html",
            {
                "version": pixie.__version__,
                "machine": machine,
                "inv": inv,
                "events": events,
                "bindable_entries": bindable_entries,
                "boot_mode_meta": BOOT_MODE_META,
                "overlay_aliases": overlay_aliases,
                "overlay_image_names": overlay_image_names,
                "initial_bind_preview": initial_bind_preview,
                "global_live_env_extra_cmdline": (
                    request.app.state.settings_store.resolve_live_env_extra_cmdline()
                ),
                "bind_error": bind_error,
                "authed": True,
                "page": "machines",
            },
        )

    @app.post("/ui/machines/bind")
    def ui_machines_bind(
        request: Request,
        mac: str = Form(...),
        boot_mode: str = Form(...),
        image_content_sha256: str = Form(""),
        target_disk_serial: str = Form(""),
        extra_cmdline: str = Form(""),
        overlay_alias: str = Form(""),
        _auth: None = Depends(_require_ui_auth),
    ) -> RedirectResponse:
        """Persist a boot-mode binding. Labels are edited on their
        own row (see ``/ui/machines/{mac}/labels/edit``) so a bind
        does not risk clobbering the operator's tagging.

        UI-side: a bad MAC falls back to the machines list; any bind
        rejection (e.g. an overlay alias held single-writer by another
        machine, raised as ValueError) redirects back to the machine
        detail with ``?bind_error=`` so the operator sees WHY the Save
        did not apply instead of a silent no-op, or, for a MAC with no
        row yet, to the machines list with the error flashed. Labels on the row
        survive the bind untouched via ``upsert_binding`` pulling them
        off the current row.

        ``overlay_alias`` carries the picker's chosen value (only
        meaningful for ``boot_mode='nbdboot-overlay'``). Attaching an
        overlay IMPLIES its base image (the machine's
        ``image_content_sha256`` is overridden to the overlay's).
        Select-only: the overlay must already exist (created on the
        Overlays page); a non-existent or malformed alias is refused
        (the bind is dropped, ``?bind_error=`` explains why). Single-
        writer: an alias held by a DIFFERENT machine is refused; the
        operator must detach it there first. Every other mode ignores
        ``overlay_alias`` and folds back to no overlay."""
        from urllib.parse import quote

        from pixie.machines._store import BadMac, normalise_mac
        from pixie.web._overlay_bind import overlay_state, resolve_overlay_bind

        choice = overlay_alias.strip()
        try:
            canon = normalise_mac(mac)
            store = request.app.state.machines_store
            overlays, _overlays_dir = overlay_state(request.app.state)
            current = store.get(canon)
            existing_labels = list(current.labels) if current else []

            # Single-writer + alias-implies-image + select-only (never
            # create) all live in the shared resolver so the JSON API
            # behaves the same. A held-elsewhere or non-existent alias
            # raises ValueError -> surfaced back on the detail page (no
            # partial state is written).
            image_sha, resolved = resolve_overlay_bind(
                overlays=overlays,
                mac=canon,
                boot_mode=boot_mode,
                image_sha=image_content_sha256.strip().lower(),
                alias=choice,
            )
            row = store.upsert_binding(
                canon,
                boot_mode=boot_mode,
                image_content_sha256=image_sha,
                labels=existing_labels,
                target_disk_serial=target_disk_serial,
                extra_cmdline=extra_cmdline,
                overlay_alias=resolved,
            )
        except BadMac as exc:
            # No valid per-machine URL to redirect to; fall back to the list.
            set_flash(request, f"Bind rejected: {exc}", "danger")
            return RedirectResponse(url="/ui/machines", status_code=status.HTTP_303_SEE_OTHER)
        except ValueError as exc:
            # ui_machine_detail redirects a MAC with no row to the list,
            # which would drop ?bind_error=.
            if request.app.state.machines_store.resolve(mac) is None:
                set_flash(request, f"Bind rejected: {exc}", "danger")
                return RedirectResponse(url="/ui/machines", status_code=status.HTTP_303_SEE_OTHER)
            return RedirectResponse(
                url=f"/ui/machines/{quote(mac, safe='')}?bind_error={quote(str(exc), safe='')}",
                status_code=status.HTTP_303_SEE_OTHER,
            )
        # Same audit trail as the JSON API's PUT /machines/{mac}: emit
        # machine.bound / machine.binding.changed so a UI bind isn't
        # invisible in /ui/events.
        emit_bind_event(getattr(request.app.state, "events_log", None), current, row)
        set_flash(request, f"Bound {canon} to {boot_mode}.", "success")
        return RedirectResponse(url="/ui/machines", status_code=status.HTTP_303_SEE_OTHER)

    # Overlay lifecycle (create / delete / prune) lives solely on the
    # Overlays page now -- see the /ui/overlays/* routes below. The
    # machine bind form only SELECTS an existing overlay, so there is no
    # per-machine overlay-reset route any more.

    # ---------- ui: overlays management -----------------------------
    #
    # Persistent alias-keyed qcow2 overlay volumes get their own page.
    # The bind form only shows one machine's overlay aliases, so
    # fleet-wide disk pressure + reclaimable junk have no home there.
    # Rows join the
    # overlays table against the machine registry, catalog, NBD
    # supervisor + the qcow2 on disk (see web/_overlays.py). Reset
    # tears one down; Prune reclaims every file-missing / machine-
    # orphaned row in one shot (never an idle keep).

    def _overlay_views_now(request: Request, *, with_snapshots: bool = False) -> list[Any]:
        from pixie.web._overlays import build_overlay_views

        state = request.app.state
        return build_overlay_views(
            overlays=state.overlays_store,
            machines=state.machines_store,
            catalog=state.catalog_store,
            nbd=state.nbd_server,
            with_snapshots=with_snapshots,
        )

    @app.get("/ui/overlays", response_model=None)
    def ui_overlays(
        request: Request,
        _auth: None = Depends(_require_ui_auth),
    ) -> HTMLResponse:
        from pixie.web._overlays import overlay_totals

        views = _overlay_views_now(request, with_snapshots=True)
        # Recent overlay-lifecycle events (created / reset / booted).
        # subject_kind is "machine" for all of them, so filter by the
        # ``overlay.`` kind prefix rather than subject_kind here.
        overlay_events = [
            e for e in request.app.state.events_log.list(limit=200) if e.kind.startswith("overlay.")
        ][:_RECENT_EVENTS_LIMIT]
        # Base images for the Create form: fetched, bindable disk images
        # (a backing_file needs the blob present). Same filter the machine
        # bind form uses, so the two pickers agree on what is layer-able.
        catalog = request.app.state.catalog_store
        base_images = [
            e
            for e in catalog.list_entries()
            if getattr(e, "bindable", False) and getattr(e, "fetched", False)
        ]
        return templates.TemplateResponse(
            request,
            "overlays.html",
            {
                "version": pixie.__version__,
                "overlays": views,
                "totals": overlay_totals(views),
                "overlay_events": overlay_events,
                "base_images": base_images,
                "authed": True,
                "page": "overlays",
            },
        )

    @app.get("/ui/overlays-live.json")
    def ui_overlays_live(
        request: Request,
        _auth: None = Depends(_require_ui_auth),
    ) -> JSONResponse:
        from pixie.web._overlays import overlay_totals

        store: SettingsStore = request.app.state.settings_store
        views = _overlay_views_now(request)
        rows: dict[str, dict[str, Any]] = {}
        for v in views:
            j = v.to_json()
            j["mtime_display"] = format_ts(v.mtime, store) if v.mtime else "-"
            rows[v.key] = j
        return JSONResponse({"rows": rows, "totals": overlay_totals(views).to_json()})

    @app.post("/ui/overlays/create")
    def ui_overlays_create(
        request: Request,
        alias: str = Form(...),
        image_content_sha256: str = Form(...),
        size_gib: float = Form(0),
        _auth: None = Depends(_require_ui_auth),
    ) -> RedirectResponse:
        """Create a persistent overlay explicitly: validate the alias,
        materialize the qcow2 over the chosen (already-fetched) base
        image, and record the row. This is the ONLY way an overlay comes
        into being -- selecting one on a machine never creates it, just
        as selecting an image never fetches it. Emits ``overlay.created``
        and lands the new overlay in the ``free`` state, ready to attach.

        ``size_gib`` provisions the overlay's virtual disk larger than the
        base image so the target has room to install into (the base roots
        are deliberately small). 0 / unset inherits the base size. The
        extra space is COW-cheap until written; the target claims it by
        ``resize2fs`` on its next nbdboot."""
        from pixie.events._kinds import OVERLAY_CREATED
        from pixie.exports._store import Overlay
        from pixie.exports._supervisor import NbdServer, preferred_serve_path
        from pixie.machines._store import OVERLAY_ALIAS_RE
        from pixie.pxe._renderer import overlay_qcow2_path
        from pixie.web._overlay_bind import overlay_state

        def _fail(msg: str) -> RedirectResponse:
            set_flash(request, msg, "danger")
            return RedirectResponse(url="/ui/overlays", status_code=status.HTTP_303_SEE_OTHER)

        alias = alias.strip()
        sha = image_content_sha256.strip().lower()
        overlays, overlays_dir = overlay_state(request.app.state)
        if not OVERLAY_ALIAS_RE.match(alias):
            return _fail(
                "Alias must be alphanumeric-leading; a-z / A-Z / 0-9 / . _ - (max 64 chars)."
            )
        if overlays.get(alias) is not None:
            return _fail(f"Overlay {alias!r} already exists; pick a different alias.")
        catalog = request.app.state.catalog_store
        entry = next(
            (e for e in catalog.list_entries() if e.content_sha256 == sha and e.content_sha256),
            None,
        )
        if entry is None:
            return _fail("Select a base image to layer the overlay over.")
        blob = catalog.blob_path(sha)
        if not blob.is_file():
            return _fail(f"Base image {entry.name!r} is not fetched; fetch it first.")

        base = preferred_serve_path(blob)
        try:
            base_bytes = base.stat().st_size
        except OSError:
            base_bytes = 0
        want_bytes = int(size_gib * 1024**3) if size_gib and size_gib > 0 else 0
        if want_bytes and base_bytes and want_bytes < base_bytes:
            return _fail(
                f"Overlay size must be at least the base image size "
                f"({base_bytes / 1024**3:.1f} GiB)."
            )
        # Record the actual virtual size (explicit, else the inherited
        # base size) so the page + grow validation have a real figure.
        stored_bytes = want_bytes or base_bytes

        qcow2 = overlay_qcow2_path(overlays_dir, alias)
        try:
            NbdServer.create_qcow2(qcow2, base, size_bytes=want_bytes or None)
        except RuntimeError as exc:
            return _fail(f"Could not create the overlay qcow2: {exc}")
        overlays.upsert(
            Overlay(alias=alias, image_sha=sha, qcow2_path=str(qcow2), size_bytes=stored_bytes)
        )
        events = getattr(request.app.state, "events_log", None)
        if events is not None:
            events.emit(
                OVERLAY_CREATED,
                subject_kind="overlay",
                subject_id=alias,
                summary=f"overlay {alias!r} created over image {sha[:12]}",
                details={
                    "alias": alias,
                    "image_sha": sha,
                    "qcow2_path": str(qcow2),
                    "size_bytes": stored_bytes,
                },
            )
        _size_note = f" ({stored_bytes / 1024**3:.0f} GiB)" if stored_bytes else ""
        set_flash(request, f"Overlay {alias!r} created over {entry.name}{_size_note}.", "success")
        return RedirectResponse(url="/ui/overlays", status_code=status.HTTP_303_SEE_OTHER)

    def _overlay_for_mutation(request: Request, alias: str) -> tuple[Any, Any]:
        """Resolve an overlay for a mutating op (grow / snapshot), or flash
        why it can't proceed and return ``(None, None)``. Mutations touch
        the qcow2 with qemu-img, which needs it quiesced: the overlay must
        exist and be unbound (no machine holds the single-writer lock).
        The caller then terminates its qemu-nbd before the op so there is
        no lock contention -- safe precisely because it is unbound."""
        from pixie.web._overlay_bind import overlay_state

        overlays, _ = overlay_state(request.app.state)
        row = overlays.get(alias.strip())
        if row is None:
            set_flash(request, f"No overlay named {alias.strip()!r}.", "danger")
            return None, None
        if row.attached_mac:
            set_flash(
                request,
                f"Overlay {row.alias!r} is bound to {row.attached_mac}; set that machine "
                "to another boot mode to unbind it before changing the overlay.",
                "danger",
            )
            return None, None
        return overlays, row

    @app.post("/ui/overlays/grow")
    def ui_overlays_grow(
        request: Request,
        alias: str = Form(...),
        size_gib: float = Form(...),
        _auth: None = Depends(_require_ui_auth),
    ) -> RedirectResponse:
        """Grow an unbound overlay's virtual disk (``qemu-img resize``) and
        record the new size. Grow-only (shrinking a filesystem loses data).
        The target claims the extra space by ``resize2fs`` on its next
        nbdboot -- growing here does not touch a running box."""
        from pathlib import Path

        from pixie.events._kinds import OVERLAY_RESIZED
        from pixie.exports._supervisor import NbdServer
        from pixie.pxe._renderer import _overlay_export_name

        _redir = RedirectResponse(url="/ui/overlays", status_code=status.HTTP_303_SEE_OTHER)
        overlays, row = _overlay_for_mutation(request, alias)
        if row is None:
            return _redir
        new_bytes = int(size_gib * 1024**3) if size_gib and size_gib > 0 else 0
        qcow2 = Path(row.qcow2_path)
        try:
            current = NbdServer.qcow2_virtual_size(qcow2)
        except RuntimeError as exc:
            set_flash(request, f"Cannot read overlay {row.alias!r}: {exc}", "danger")
            return _redir
        if new_bytes <= current:
            set_flash(
                request,
                f"New size must be larger than the current {current / 1024**3:.1f} GiB.",
                "danger",
            )
            return _redir
        request.app.state.nbd_server.terminate(_overlay_export_name(row))
        try:
            NbdServer.resize_qcow2(qcow2, new_bytes)
        except RuntimeError as exc:
            set_flash(request, f"Grow failed: {exc}", "danger")
            return _redir
        overlays.update_size(row.alias, new_bytes)
        events = getattr(request.app.state, "events_log", None)
        if events is not None:
            events.emit(
                OVERLAY_RESIZED,
                subject_kind="overlay",
                subject_id=row.alias,
                summary=f"overlay {row.alias!r} grown to {new_bytes / 1024**3:.0f} GiB",
                details={"alias": row.alias, "old_bytes": current, "new_bytes": new_bytes},
            )
        set_flash(
            request,
            f"Overlay {row.alias!r} grown to {new_bytes / 1024**3:.0f} GiB; "
            "takes effect on the target's next nbdboot.",
            "success",
        )
        return _redir

    def _overlay_snapshot_op(
        request: Request, alias: str, snapshot: str, action: str
    ) -> RedirectResponse:
        """Shared body for the three snapshot routes. Validates the name,
        gates on an unbound overlay, drops any qemu-nbd (safe: unbound),
        runs the qemu-img snapshot op, emits ``overlay.snapshotted``."""
        import re
        from pathlib import Path

        from pixie.events._kinds import OVERLAY_SNAPSHOTTED
        from pixie.exports._supervisor import NbdServer
        from pixie.pxe._renderer import _overlay_export_name

        _redir = RedirectResponse(url="/ui/overlays", status_code=status.HTTP_303_SEE_OTHER)
        snap = (snapshot or "").strip()
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$", snap):
            set_flash(
                request,
                "Snapshot name must be alphanumeric-leading; a-z / A-Z / 0-9 / . _ - (max 64).",
                "danger",
            )
            return _redir
        _overlays, row = _overlay_for_mutation(request, alias)
        if row is None:
            return _redir
        qcow2 = Path(row.qcow2_path)
        request.app.state.nbd_server.terminate(_overlay_export_name(row))
        op = {
            "create": NbdServer.snapshot_create,
            "revert": NbdServer.snapshot_apply,
            "delete": NbdServer.snapshot_delete,
        }[action]
        try:
            op(qcow2, snap)
        except RuntimeError as exc:
            set_flash(request, f"Snapshot {action} failed: {exc}", "danger")
            return _redir
        events = getattr(request.app.state, "events_log", None)
        if events is not None:
            events.emit(
                OVERLAY_SNAPSHOTTED,
                subject_kind="overlay",
                subject_id=row.alias,
                summary=f"overlay {row.alias!r} snapshot {action}: {snap!r}",
                details={"alias": row.alias, "action": action, "snapshot": snap},
            )
        verb = {"create": "created", "revert": "reverted to", "delete": "deleted"}[action]
        set_flash(request, f"Overlay {row.alias!r}: snapshot {snap!r} {verb}.", "success")
        return _redir

    @app.post("/ui/overlays/snapshot/create")
    def ui_overlays_snapshot_create(
        request: Request,
        alias: str = Form(...),
        snapshot: str = Form(...),
        _auth: None = Depends(_require_ui_auth),
    ) -> RedirectResponse:
        """Take a qcow2 internal snapshot of an unbound overlay -- a
        named, revertible checkpoint of everything written so far."""
        return _overlay_snapshot_op(request, alias, snapshot, "create")

    @app.post("/ui/overlays/snapshot/revert")
    def ui_overlays_snapshot_revert(
        request: Request,
        alias: str = Form(...),
        snapshot: str = Form(...),
        _auth: None = Depends(_require_ui_auth),
    ) -> RedirectResponse:
        """Roll an unbound overlay back to a named snapshot. Destroys
        every write made since that snapshot -- the classic "known good
        state" restore."""
        return _overlay_snapshot_op(request, alias, snapshot, "revert")

    @app.post("/ui/overlays/snapshot/delete")
    def ui_overlays_snapshot_delete(
        request: Request,
        alias: str = Form(...),
        snapshot: str = Form(...),
        _auth: None = Depends(_require_ui_auth),
    ) -> RedirectResponse:
        """Delete a named snapshot from an unbound overlay (reclaims its
        space in the qcow2). The overlay's current state is untouched."""
        return _overlay_snapshot_op(request, alias, snapshot, "delete")

    @app.post("/ui/overlays/delete")
    def ui_overlays_delete(
        request: Request,
        alias: str = Form(...),
        _auth: None = Depends(_require_ui_auth),
    ) -> RedirectResponse:
        """Delete a single overlay: terminate its qemu-nbd, unlink the
        qcow2, and drop the row. A machine bound to it via nbdboot-overlay
        renders ``unavailable`` until rebound. This is the deliberate
        counterpart to Create; to wipe an overlay's contents, delete and
        create a fresh one."""
        _reset_overlay_row(request.app.state, alias)
        set_flash(request, f"Overlay {alias!r} deleted.", "success")
        return RedirectResponse(url="/ui/overlays", status_code=status.HTTP_303_SEE_OTHER)

    @app.post("/ui/overlays/prune")
    def ui_overlays_prune(
        request: Request,
        _auth: None = Depends(_require_ui_auth),
    ) -> RedirectResponse:
        """Reclaim every overlay whose qcow2 is gone from disk or whose
        holder MAC pixie no longer tracks. Deliberate ``free`` volumes
        (unattached, a machine could still rebind to them) are left
        untouched."""
        pruned = 0
        for v in _overlay_views_now(request):
            if v.reclaimable and _reset_overlay_row(request.app.state, v.alias):
                pruned += 1
        events = getattr(request.app.state, "events_log", None)
        if events is not None and pruned:
            from pixie.events._kinds import OVERLAY_RESET

            events.emit(
                OVERLAY_RESET,
                subject_kind="overlay",
                subject_id="",
                summary=f"pruned {pruned} reclaimable overlay(s)",
                details={"pruned": pruned},
            )
        set_flash(
            request,
            f"Reclaimed {pruned} overlay(s)." if pruned else "Nothing to reclaim.",
            "success" if pruned else "info",
        )
        return RedirectResponse(url="/ui/overlays", status_code=status.HTTP_303_SEE_OTHER)

    # ---------- ui: images (materialised catalog content) -----------
    #
    # Catalog = sources (what you can fetch). An Image = the fetched
    # content, identity = the disk content sha; machines, exports, and
    # overlays all key off that sha, so this page is a group-by-sha
    # rollup: per image, its on-disk footprint + every live usage +
    # links into the per-usage admin surfaces.

    @app.get("/ui/images", response_class=HTMLResponse)
    def ui_images(
        request: Request,
        _auth: None = Depends(_require_ui_auth),
    ) -> HTMLResponse:
        from pixie.web._images import build_image_views

        state = request.app.state
        views = build_image_views(
            catalog=state.catalog_store,
            exports=state.exports_store,
            overlays=state.overlays_store,
            machines=state.machines_store,
            nbd=state.nbd_server,
            live_env_image_sha=state.settings_store.resolve_live_env_image_sha(),
        )
        return templates.TemplateResponse(
            request,
            "images.html",
            {
                "version": pixie.__version__,
                "images": views,
                "authed": True,
                "page": "images",
            },
        )

    def _image_view_for(request: Request, sha: str) -> Any:
        from pixie.web._images import build_image_views

        state = request.app.state
        views = build_image_views(
            catalog=state.catalog_store,
            exports=state.exports_store,
            overlays=state.overlays_store,
            machines=state.machines_store,
            nbd=state.nbd_server,
            live_env_image_sha=state.settings_store.resolve_live_env_image_sha(),
        )
        return next((v for v in views if v.sha == sha), None)

    @app.get("/ui/images/{sha}", response_model=None)
    def ui_image_detail(
        request: Request,
        sha: str,
        _auth: None = Depends(_require_ui_auth),
    ) -> HTMLResponse | RedirectResponse:
        image = _image_view_for(request, sha)
        if image is None:
            return RedirectResponse(url="/ui/images", status_code=status.HTTP_303_SEE_OTHER)
        store = request.app.state.catalog_store
        return templates.TemplateResponse(
            request,
            "image_detail.html",
            {
                "version": pixie.__version__,
                "image": image,
                "blob_path": str(store.blob_path(sha)),
                "authed": True,
                "page": "images",
            },
        )

    @app.post("/ui/images/{sha}/delete")
    def ui_image_delete(
        request: Request,
        sha: str,
        _auth: None = Depends(_require_ui_auth),
    ) -> RedirectResponse:
        """GC an image: delete its on-disk bytes (the whole ``blobs/<sha>/``
        dir -- raw disk AND ``rootfs.raw``)
        and clear the sha off every catalog entry that resolved to it.
        Refuses while anything still depends on it (machines / running
        export / overlays / the live-env selection); the usage count IS the refcount. Orphan blobs
        (no catalog entry) delete straight through."""
        import shutil

        state = request.app.state
        image = _image_view_for(request, sha)
        if image is None or image.in_use:
            # Still in use (bound machine / export / overlay / the live-env
            # selection) or already gone: bounce back, no-op.
            return RedirectResponse(url="/ui/images", status_code=status.HTTP_303_SEE_OTHER)

        store = state.catalog_store
        # Defensive: drop any (idle) export bound to the blob first.
        for exp in state.exports_store.list():
            if exp.content_sha256 == sha:
                state.nbd_server.terminate(exp.name)
                state.exports_store.delete(exp.name)
        # Remove the whole sha dir (blob + rootfs.raw), not just ``blob``.
        with contextlib_suppress(FileNotFoundError, OSError):
            shutil.rmtree(store.blob_path(sha).parent)
        # Clear the sha off every entry that pointed at it.
        cleared = 0
        for e in store.list_entries():
            if e.content_sha256 == sha:
                store.mark_unfetched(e.name)
                drop_fetch_state(state.fetch_states, e.name)
                cleared += 1
        events = getattr(state, "events_log", None)
        if events is not None:
            events.emit(
                CATALOG_BLOB_DELETED,
                subject_kind="entry",
                subject_id=image.primary_name,
                summary=f"image GC: freed {image.footprint_bytes} bytes (sha {sha[:12]})",
                details={"sha": sha, "entries_cleared": cleared, "orphan": image.orphan},
            )
        return RedirectResponse(url="/ui/images", status_code=status.HTTP_303_SEE_OTHER)

    @app.post("/ui/machines/{mac}/name/edit")
    def ui_machines_name_edit(
        request: Request,
        mac: str,
        name: str = Form(""),
        _auth: None = Depends(_require_ui_auth),
    ) -> RedirectResponse:
        """Rename one machine. A bad or taken name flashes and leaves the
        old name in place, same as a rejected label edit."""
        from pixie.machines._store import BadMac

        try:
            request.app.state.machines_store.set_name(mac, name)
        except (BadMac, ValueError) as exc:
            set_flash(request, f"Rename rejected: {exc}", "danger")
            return RedirectResponse(
                url=f"/ui/machines/{mac}", status_code=status.HTTP_303_SEE_OTHER
            )
        set_flash(request, "Name updated.", "success")
        return RedirectResponse(url=f"/ui/machines/{mac}", status_code=status.HTTP_303_SEE_OTHER)

    @app.post("/ui/machines/{mac}/labels/edit")
    def ui_machines_labels_edit(
        request: Request,
        mac: str,
        labels: str = Form(""),
        _auth: None = Depends(_require_ui_auth),
    ) -> RedirectResponse:
        """Edit the labels on one machine row. Independent of the
        bind form: labels are metadata (search, filter, grouping)
        and have no effect on the plan render, so a label edit does
        not need a boot_mode + image + target_disk_serial round-trip.

        Blank clears the labels. ``parse_labels`` enforces the same
        alphanumeric-leading shape the JSON PUT path does; a bad
        label surfaces as 400 (previously silently swallowed, which
        made "why did my label edit not take" a debug ratdance)."""
        from pixie.machines._store import BadMac, parse_labels

        try:
            parsed = parse_labels(labels)
            request.app.state.machines_store.set_labels(mac, parsed)
        except (BadMac, ValueError) as exc:
            # Flash + redirect back to the machine page rather than a raw
            # 400 JSON that would eject the operator out of the HTML UI.
            set_flash(request, f"Label update rejected: {exc}", "danger")
            return RedirectResponse(
                url=f"/ui/machines/{mac}", status_code=status.HTTP_303_SEE_OTHER
            )
        set_flash(request, "Labels updated.", "success")
        return RedirectResponse(url=f"/ui/machines/{mac}", status_code=status.HTTP_303_SEE_OTHER)

    @app.post("/ui/machines/delete")
    def ui_machines_delete(
        request: Request,
        mac: str = Form(...),
        return_qs: str = Form(""),
        _auth: None = Depends(_require_ui_auth),
    ) -> RedirectResponse:
        from pixie.machines._bind_events import delete_machine_row
        from pixie.machines._store import BadMac, normalise_mac

        try:
            canon = normalise_mac(mac)
        except BadMac as exc:
            set_flash(request, f"Delete rejected: {exc}", "danger")
            return _list_redirect("/ui/machines", return_qs)
        # Same shared path as the JSON API: releases any overlay hold +
        # emits machine.deleted, so the audit trail no longer depends on
        # which door the delete came through.
        if delete_machine_row(request.app.state, canon):
            set_flash(request, f"Deleted machine {canon}.", "success")
        else:
            set_flash(request, f"No machine {canon}; nothing to delete.", "danger")
        return _list_redirect("/ui/machines", return_qs)

    @app.post("/ui/machines/re-inventory")
    def ui_machines_re_inventory(
        request: Request,
        mac: str = Form(...),
        _auth: None = Depends(_require_ui_auth),
    ) -> RedirectResponse:
        """Clear the machine's stored inventory so the next PXE boot
        re-runs pixie-inventory. Meaningful while the machine is in
        pixie-inventory mode: the renderer serves the inventory live env
        again once the stored inventory is empty (a machine with
        inventory otherwise gets an exit plan)."""
        from pixie.events._kinds import MACHINE_INVENTORY_CLEARED
        from pixie.machines._store import BadMac, normalise_mac

        try:
            mac = normalise_mac(mac)
        except BadMac as exc:
            set_flash(request, f"Re-inventory rejected: {exc}", "danger")
            return RedirectResponse(url="/ui/machines", status_code=status.HTTP_303_SEE_OTHER)
        if not request.app.state.machines_store.clear_inventory(mac):
            set_flash(request, f"No machine {mac}; nothing to re-inventory.", "danger")
            return RedirectResponse(url="/ui/machines", status_code=status.HTTP_303_SEE_OTHER)
        events = getattr(request.app.state, "events_log", None)
        if events is not None:
            with contextlib_suppress(Exception):
                events.emit(
                    MACHINE_INVENTORY_CLEARED,
                    subject_kind="machine",
                    subject_id=mac,
                    summary=f"{mac}: inventory cleared, re-inventories on next PXE",
                )
        set_flash(
            request,
            f"Cleared inventory for {mac}; it re-inventories on the next PXE boot.",
            "success",
        )
        return RedirectResponse(url=f"/ui/machines/{mac}", status_code=status.HTTP_303_SEE_OTHER)

    @app.post("/ui/machines/re-flash")
    def ui_machines_re_flash(
        request: Request,
        mac: str = Form(...),
        _auth: None = Depends(_require_ui_auth),
    ) -> RedirectResponse:
        """Re-arm a pixie-flash-once machine: clear ``flashed_at`` so the
        next PXE flashes the bound image again. boot_mode is untouched --
        the operator does not have to mode-juggle to re-flash. Meaningful
        only while the machine is on pixie-flash-once and has already
        flashed; a no-op otherwise."""
        from pixie.events._kinds import MACHINE_FLASH_REARMED
        from pixie.machines._store import BadMac, normalise_mac

        try:
            mac = normalise_mac(mac)
        except BadMac as exc:
            set_flash(request, f"Re-flash rejected: {exc}", "danger")
            return RedirectResponse(url="/ui/machines", status_code=status.HTTP_303_SEE_OTHER)
        if not request.app.state.machines_store.rearm_flash(mac):
            set_flash(request, f"No machine {mac}; nothing to re-flash.", "danger")
            return RedirectResponse(url="/ui/machines", status_code=status.HTTP_303_SEE_OTHER)
        events = getattr(request.app.state, "events_log", None)
        if events is not None:
            with contextlib_suppress(Exception):
                events.emit(
                    MACHINE_FLASH_REARMED,
                    subject_kind="machine",
                    subject_id=mac,
                    summary=f"{mac}: re-armed, flashes again on next PXE",
                )
        set_flash(
            request,
            f"Re-armed {mac}; it flashes the bound image again on the next PXE boot.",
            "success",
        )
        return RedirectResponse(url=f"/ui/machines/{mac}", status_code=status.HTTP_303_SEE_OTHER)

    @app.get("/ui/events", response_class=HTMLResponse)
    def ui_events(
        request: Request,
        q: str = "",
        kind: str = "",
        subject_kind: str = "",
        page: int = 1,
        per_page: int = DEFAULT_PER_PAGE,
        sort: str = "",
        dir: str = "",
        _auth: None = Depends(_require_ui_auth),
    ) -> HTMLResponse:
        from pixie.events._kinds import KNOWN_EVENT_KINDS
        from pixie.web._table_state import (
            filter_rows,
            parse_pagination,
            parse_sort,
            sort_rows,
        )

        all_events = request.app.state.events_log.list(limit=2000)
        # Kind + subject_kind dropdowns are strict-equality filters
        # applied BEFORE the freeform ``q`` search, so a "delete all
        # entries" query narrowed to ``kind=catalog.entry.deleted`` doesn't
        # also drag in the ``catalog.import.ok`` rows whose summary
        # mentions "delete". Values are allowlisted against the event
        # kind registry + observed subject_kinds so an operator can't
        # accidentally hit the page with a bogus ``?kind=nope`` value
        # and see "0 of 0" without knowing why.
        kind_choices = sorted(KNOWN_EVENT_KINDS)
        subject_kind_choices = sorted({e.subject_kind for e in all_events if e.subject_kind})
        kind_selected = kind if kind in kind_choices else ""
        subject_kind_selected = subject_kind if subject_kind in subject_kind_choices else ""
        if kind_selected:
            all_events = [e for e in all_events if e.kind == kind_selected]
        if subject_kind_selected:
            all_events = [e for e in all_events if e.subject_kind == subject_kind_selected]
        filtered = filter_rows(
            all_events,
            q,
            fields=("kind", "subject_kind", "subject_id", "summary", "ts"),
        )
        sort_state = parse_sort(
            dict(request.query_params),
            allowed={
                "ts": "ts",
                "kind": "kind",
                "subject_id": "subject_id",
            },
            default_column="ts",
            default_direction="desc",
        )
        filtered = sort_rows(filtered, sort_state)
        page_state = parse_pagination(dict(request.query_params), total=len(filtered))
        page_events = filtered[page_state.offset : page_state.offset + page_state.per_page]
        preserved = {
            k: v
            for k, v in {
                "q": q,
                "kind": kind_selected,
                "subject_kind": subject_kind_selected,
                "sort": sort_state.column if sort_state.column != "ts" else "",
                "dir": sort_state.direction if sort_state.direction != "desc" else "",
                "per_page": str(page_state.per_page)
                if page_state.per_page != DEFAULT_PER_PAGE
                else "",
            }.items()
            if v
        }
        return templates.TemplateResponse(
            request,
            "events.html",
            {
                "version": pixie.__version__,
                "events": page_events,
                "q": q,
                "kind_choices": kind_choices,
                "kind_selected": kind_selected,
                "subject_kind_choices": subject_kind_choices,
                "subject_kind_selected": subject_kind_selected,
                "sort": sort_state,
                "page_state": page_state,
                "preserved": preserved,
                "authed": True,
                "page": "events",
            },
        )

    # ---------- ping under session-auth ------------------------------

    @app.get("/api/ping")
    def api_ping(
        _auth: None = Depends(require_auth),
    ) -> dict[str, Any]:
        return {"pong": True, "version": pixie.__version__}

    # ---------- dashboard + events live refresh ---------------------
    #
    # Two more polling endpoints in the same shape as fetch-states +
    # machines-live. The dashboard cards + recent-events table poll
    # these so an operator watching a target fetch complete or a
    # binding change sees the count tick without a page reload.

    def _dashboard_stats(request: Request) -> dict[str, Any]:
        """Same shape as ``ui_dashboard`` computes; factored so the
        JSON endpoint + the HTML render share the calculation."""
        from pixie.exports._routes import _refresh_row

        catalog = request.app.state.catalog_store
        exports_store = request.app.state.exports_store
        machines_store = request.app.state.machines_store
        events_log = request.app.state.events_log
        nbd = request.app.state.nbd_server
        entries = catalog.list_entries()
        exports = [_refresh_row(e, nbd, exports_store, events_log) for e in exports_store.list()]
        machines = machines_store.list()
        images = [e for e in entries if getattr(e, "bindable", False)]
        bundles = [e for e in entries if not getattr(e, "bindable", False)]
        # New model: Catalog = sources; Images = the materialised
        # entities (identity = disk sha) with a footprint + usage
        # refcount; Overlays = per-machine writable. Roll those up so
        # the dashboard speaks the same vocabulary as the nav.
        from pixie.web._images import build_image_views
        from pixie.web._inventory import humanize_bytes
        from pixie.web._overlays import build_overlay_views, overlay_totals

        overlays_store = request.app.state.overlays_store
        image_views = build_image_views(
            catalog=catalog,
            exports=exports_store,
            overlays=overlays_store,
            machines=machines_store,
            nbd=nbd,
            live_env_image_sha=request.app.state.settings_store.resolve_live_env_image_sha(),
        )
        images_bytes = sum(v.footprint_bytes for v in image_views)
        images_reclaimable = sum(1 for v in image_views if not v.in_use)
        ov_tot = overlay_totals(
            build_overlay_views(
                overlays=overlays_store, machines=machines_store, catalog=catalog, nbd=nbd
            )
        )
        # Live-env readiness. ``pixie-tui`` / ``pixie-inventory`` /
        # ``pixie-flash-*`` boot the disk image named by
        # ``live_env.image_sha`` (PIXIE_LIVE_ENV_IMAGE_SHA / the Live env
        # page) over ephemeral nbdboot. Ready == a sha is selected AND
        # its catalog image is fetched on disk; otherwise those modes
        # degrade to the "unavailable" plan. The renderer does the full
        # bundle+blob check at boot; this is the at-a-glance signal.
        live_env_image_sha = request.app.state.settings_store.resolve_live_env_image_sha()
        live_env_ready = bool(live_env_image_sha) and any(
            e.content_sha256 == live_env_image_sha for e in images if e.content_sha256
        )
        # Events summary: total row count + unacknowledged error
        # count + newest ts. ``events_ack_ts`` is a soft cursor an
        # operator advances by hitting Acknowledge on the dashboard;
        # events with ts > that value count towards ``error_count``,
        # everything older is treated as read.
        settings_store = request.app.state.settings_store
        events_ack_ts = settings_store.get("events_ack_ts") or ""
        events_stats = events_log.stats(ack_ts=events_ack_ts)
        return {
            "machines_total": len(machines),
            "machines_bound": sum(1 for m in machines if m.image_content_sha256),
            "machines_with_inventory": sum(1 for m in machines if m.inventory),
            "catalog_total": len(entries),
            "catalog_fetched": sum(1 for e in entries if getattr(e, "content_sha256", "")),
            "catalog_unfetched": sum(1 for e in entries if not getattr(e, "content_sha256", "")),
            "catalog_images_total": len(images),
            "catalog_images_fetched": sum(1 for e in images if e.content_sha256),
            "catalog_bundles_total": len(bundles),
            "catalog_bundles_fetched": sum(1 for e in bundles if e.content_sha256),
            "images_count": len(image_views),
            "images_bytes": images_bytes,
            "images_bytes_display": humanize_bytes(images_bytes),
            "images_reclaimable": images_reclaimable,
            "overlays_count": ov_tot.count,
            "overlays_bytes": ov_tot.used_bytes,
            "overlays_bytes_display": humanize_bytes(ov_tot.used_bytes),
            "overlays_running": ov_tot.running,
            "exports_total": len(exports),
            "exports_running": sum(1 for e in exports if e.status == "running"),
            "exports_error": sum(1 for e in exports if e.status == "error"),
            "events_total": events_stats["total"],
            "events_error_count": events_stats["error_count"],
            "events_last_ts": events_stats["last_ts"],
            "events_ack_ts": events_ack_ts,
            "live_env_ready": live_env_ready,
            "live_env_image_sha": live_env_image_sha,
        }

    @app.get("/ui/dashboard-live.json")
    def ui_dashboard_live(
        request: Request,
        _auth: None = Depends(_require_ui_auth),
    ) -> JSONResponse:
        return JSONResponse(_dashboard_stats(request))

    @app.get("/ui/events-live.json")
    def ui_events_live(
        request: Request,
        since_ts: str = "",
        limit: int = 25,
        _auth: None = Depends(_require_ui_auth),
    ) -> JSONResponse:
        """Return the N most recent events. Optional ``since_ts``
        (a raw ISO string the caller got from a previous poll) trims
        to rows strictly newer than that stamp so the JS can insert
        just the new rows into the log. The clamp on ``limit``
        protects the endpoint against a runaway ``?limit=99999``."""
        limit = max(1, min(limit, 200))
        settings_store: SettingsStore = request.app.state.settings_store
        events = request.app.state.events_log.list(limit=limit)
        out: list[dict[str, Any]] = []
        for e in events:
            if since_ts and e.ts <= since_ts:
                continue
            out.append(
                {
                    "ts": e.ts,
                    "ts_display": format_ts(e.ts, settings_store),
                    "kind": e.kind,
                    "subject_kind": e.subject_kind,
                    "subject_id": e.subject_id,
                    "summary": e.summary or "",
                }
            )
        return JSONResponse({"events": out})

    @app.post("/ui/events/ack")
    def ui_events_ack(
        request: Request,
        next: str = Form("/ui/"),
        return_qs: str = Form(""),
        _auth: None = Depends(_require_ui_auth),
    ) -> RedirectResponse:
        """Advance the events-ack cursor to now so the dashboard's
        error count zeros out. Kept as a bulk-ack (no per-event
        checkbox) because the intent is "operator has seen the
        current state, silence the counter until something new
        fails" -- a per-row ack would need a per-row column and a
        write for each acknowledgement. Row-level filtering /
        searching still happens on ``/ui/events`` via the existing
        kind + subject_kind pickers.

        ``next`` lets the caller pick the landing page: the dashboard
        button omits it (default /ui/); the events page passes
        /ui/events so the operator stays put. Constrained to a /ui/
        path so the field can't be turned into an open redirect.
        """
        from pixie._util import now_iso as _ack_now

        request.app.state.settings_store.set_value("events_ack_ts", _ack_now())
        # ``next`` picks the base page (dashboard vs events); return_qs
        # carries the events-page filter so an ack from a filtered view
        # lands back on the same filter.
        target = next if next.startswith("/ui/") else "/ui/"
        return _list_redirect(target, return_qs)

    @app.post("/ui/events/clear")
    def ui_events_clear(
        request: Request,
        return_qs: str = Form(""),
        _auth: None = Depends(_require_ui_auth),
    ) -> RedirectResponse:
        """Wipe the whole event log, then drop one ``events.cleared``
        marker so the freshly-empty log still records the reset. Also
        advances the ack cursor: with the history gone there's nothing
        left to be unacknowledged, so the dashboard error count zeros.
        Destructive; the events page gates the button behind a confirm
        dialog."""
        from pixie._util import now_iso as _ack_now

        removed = request.app.state.events_log.clear()
        request.app.state.events_log.emit(
            EVENTS_CLEARED,
            summary=f"event log cleared ({removed} rows)",
            details={"removed": removed},
        )
        request.app.state.settings_store.set_value("events_ack_ts", _ack_now())
        return _list_redirect("/ui/events", return_qs)

    # ---------- live fetch progress ---------------------------------
    #
    # Small JSON echo of ``app.state.fetch_states``. The catalog page
    # polls this while any row is in flight so the operator sees
    # ``downloading 42 / 512 MiB`` -> ``decompressing`` -> ``unpacking``
    # -> ``done`` without a full page reload. Auth-required because
    # the payload names catalog entries; not sensitive by itself but
    # part of the admin-only surface.

    @app.get("/ui/fetch-states.json")
    def ui_catalog_fetch_states(
        request: Request,
        _auth: None = Depends(_require_ui_auth),
    ) -> JSONResponse:
        return JSONResponse(
            {
                name: {k: v for k, v in st.items() if k != "fetch_id"}
                for name, st in dict(request.app.state.fetch_states).items()
            }
        )

    # ---------- machines live refresh --------------------------------
    #
    # Compact JSON of the operator-visible per-machine fields the
    # list + detail templates render live. The machines page + detail
    # page poll this so a target booting into nbdboot updates
    # ``last_seen_at`` + ``last_seen_ip`` + inventory-disks count
    # without a page reload. Keyed by MAC so the JS updates the
    # matching row in place. Auth-required because the payload names
    # machines by MAC.

    @app.get("/ui/machines-live.json")
    def ui_machines_live(
        request: Request,
        _auth: None = Depends(_require_ui_auth),
    ) -> JSONResponse:
        store: SettingsStore = request.app.state.settings_store
        image_names = bindable_image_names(request.app.state.catalog_store)
        out: dict[str, dict[str, Any]] = {}
        for m in request.app.state.machines_store.list():
            disks = (m.inventory or {}).get("disks") or []
            image_sha, image_name = _machine_image_cell(m, image_names)
            # Pre-formatted timestamps let the JS drop cells into the
            # DOM verbatim + stay consistent with the server-rendered
            # fmt_ts filter (same timezone + strftime picks from
            # Settings). Raw ISO stays alongside in case the browser
            # ever wants to compute "time since" on the client.
            out[m.mac] = {
                "boot_mode": m.boot_mode,
                "image_content_sha256": m.image_content_sha256,
                "image_sha": image_sha,
                "image_name": image_name,
                "labels": list(m.labels),
                "last_seen_at": m.last_seen_at,
                "last_seen_at_display": format_ts(m.last_seen_at, store),
                "last_seen_ip": m.last_seen_ip,
                "inventory_at": m.inventory_at or "",
                "inventory_at_display": format_ts(m.inventory_at or "", store),
                "disks_count": len(disks) if isinstance(disks, list) else 0,
                "has_lshw": bool((m.inventory or {}).get("lshw")),
                "target_disk_serial": m.target_disk_serial,
            }
        return JSONResponse(out)

    # ---------- ui: catalog admin forms ------------------------------
    #
    # These forms redirect back to /ui/ so an operator's browser stays
    # on the dashboard after each mutation. Behaviour mirrors the JSON
    # /catalog routes but with form-encoded input + 303 redirect.

    from pixie._util import now_iso as _now_iso
    from pixie.catalog._fetcher import FetchError

    @app.post("/ui/catalog/fetch")
    def ui_catalog_fetch(
        request: Request,
        name: str = Form(...),
        force: str = Form(""),
        return_qs: str = Form(""),
        _auth: None = Depends(_require_ui_auth),
    ) -> RedirectResponse:
        store = request.app.state.catalog_store
        entry = store.get_entry(name)
        if entry is None:
            return _list_redirect("/ui/catalog", return_qs)

        # Update-fetch guard. A fetch on an already-fetched entry
        # ("Update" in the UI) re-runs the pipeline; if the sha shifts
        # (moved oras:// tag, upstream re-tag) any machine currently bound
        # to the OLD sha silently rots. Bounce to the detail page with
        # warn_update=1 unless the operator opts in via force=1 (from the
        # banner). Same in-use check the JSON API uses for its force gate.
        # A pristine fetch (no content_sha256 yet) skips the guard -- the
        # entry is not in use so there is nothing to warn about.
        if entry.content_sha256 and not force:
            macs, running = fetch_update_conflicts(request.app.state, entry.content_sha256)
            if macs or running:
                return RedirectResponse(
                    url=f"/ui/catalog/{name}?warn_update=1",
                    status_code=status.HTTP_303_SEE_OTHER,
                )

        states = request.app.state.fetch_states
        is_update = bool(entry.content_sha256)
        events = getattr(request.app.state, "events_log", None)

        # Unchanged fast path: if this is an Update click on an
        # entry that IS already fetched AND its blob (or unpacked
        # artifact set) is still on disk, the fetcher would take
        # its own fast path and return immediately -- the operator
        # sees no visible change, only a millisecond flicker on
        # the state pill. Detect that here and record a short-lived
        # "unchanged" acknowledgement instead so the row shows
        # "already at latest" for ~8 s and the events log carries
        # the operator's click as a catalog.fetch.unchanged event.
        if is_update and _fetch_would_be_noop(entry, store):
            if not mark_unchanged(states, name, entry.content_sha256):
                return _list_redirect("/ui/catalog", return_qs)
            if events is not None:
                events.emit(
                    CATALOG_FETCH_UNCHANGED,
                    subject_kind="entry",
                    subject_id=name,
                    summary=f"{name}: already at latest (sha {entry.content_sha256[:12]})",
                    details={"content_sha256": entry.content_sha256},
                )

            # Auto-clear the acknowledgement after a short window so
            # a page revisit an hour later doesn't still show it. Uses
            # the fetch pool as the timer host (a real fetch would use
            # a pool slot too, so budgeting matches).
            def _clear_unchanged() -> None:
                import time as _time

                _time.sleep(8.0)
                drop_fetch_state(states, name, only="unchanged")

            request.app.state.fetch_pool.submit(_clear_unchanged)
            return _list_redirect("/ui/catalog", return_qs)

        # Atomic in-flight claim (shared with the JSON API): if a fetch is
        # already running for this entry, bounce without spawning a second.
        fetch_id = claim_fetch_slot(states, name)
        if fetch_id is None:
            return _list_redirect("/ui/catalog", return_qs)
        if events is not None:
            events.emit(
                CATALOG_FETCH_STARTED,
                subject_kind="entry",
                subject_id=name,
                summary=f"{name} <- {entry.src}",
                details={"src": entry.src, "update": is_update},
            )

        def _bg() -> None:
            # Delegate the fetch + fetch_states pill (with byte progress) +
            # DONE/FAILED events to the shared worker; on a successful
            # update, also record the UI-only "entry updated" event.
            try:
                result = run_fetch(
                    name=name,
                    entry=entry,
                    store=store,
                    states=states,
                    log_emit=(events.emit if events is not None else None),
                    fetch_id=fetch_id,
                )
            except Exception:
                return  # run_fetch already recorded the error + emitted FAILED
            if is_update and events is not None:
                events.emit(
                    CATALOG_ENTRY_UPDATED,
                    subject_kind="entry",
                    subject_id=name,
                    summary=f"{name}: bytes refreshed",
                    details={"content_sha256": result.content_sha256},
                )

        request.app.state.fetch_pool.submit(_bg)
        return _list_redirect("/ui/catalog", return_qs)

    @app.post("/ui/catalog/delete")
    def ui_catalog_delete(
        request: Request,
        name: str = Form(...),
        force: str = Form(""),
        return_qs: str = Form(""),
        _auth: None = Depends(_require_ui_auth),
    ) -> RedirectResponse:
        """Delete a catalog entry. Relation-aware: when the entry has
        a sibling that would be left dangling (a disk image that
        names an already-fetched netboot bundle, or a netboot bundle
        that is named by any disk image's ``netboot_src``), bounce
        the operator back to the entry's detail page with a
        ``warn_delete`` marker so the second click is intentional.
        A hidden ``force=1`` from that confirmation form skips the
        bounce and deletes.

        Skipping this check on the JSON API is deliberate: automation
        callers set force=1 or use the raw ``DELETE /catalog/entries``
        endpoint that never had a warning path."""
        store = request.app.state.catalog_store
        entry = store.get_entry(name)
        if entry is None:
            return _list_redirect("/ui/catalog", return_qs)
        if not force:
            # Compute the relations for this entry so we know whether
            # deletion would break someone.
            all_entries = store.list_entries()
            breaks_nbdboot_for: list[str] = []
            orphans_bundle: str | None = None
            if entry.bindable:
                # Deleting a disk image orphans its sibling bundle
                # (harmless -- the bundle is still fetched -- but the
                # operator should know).
                if entry.netboot_src:
                    sibling = next(
                        (e for e in all_entries if e.src == entry.netboot_src),
                        None,
                    )
                    if sibling is not None and sibling.fetched:
                        orphans_bundle = sibling.name
            else:
                # Deleting a bundle breaks nbdboot for every disk
                # image whose netboot_src pointed at it.
                if entry.src:
                    breaks_nbdboot_for = [e.name for e in all_entries if e.netboot_src == entry.src]
            if breaks_nbdboot_for or orphans_bundle:
                # Bounce with a marker so /ui/catalog/<name> can
                # render the warning inline.
                return RedirectResponse(
                    url=f"/ui/catalog/{name}?warn_delete=1",
                    status_code=status.HTTP_303_SEE_OTHER,
                )
        cleared: list[str] = []
        store.delete(name, cleared)
        request.app.state.fetch_states.pop(name, None)
        for sha in cleared:
            # The Images page lists blobs only, so nothing else removes
            # a netboot bundle's unpacked files. Unlike Delete blob, no
            # use blocks the removal: the boot path finds a bundle
            # through its row, which is gone.
            remove_unused_artifacts(store, sha)
        events = getattr(request.app.state, "events_log", None)
        if events is not None:
            events.emit(
                CATALOG_ENTRY_DELETED,
                subject_kind="entry",
                subject_id=name,
                summary=name,
                details={"forced": bool(force)},
            )
        return _list_redirect("/ui/catalog", return_qs)

    @app.post("/ui/catalog/delete-blob")
    def ui_catalog_delete_blob(
        request: Request,
        name: str = Form(...),
        force: str = Form(""),
        _auth: None = Depends(_require_ui_auth),
    ) -> RedirectResponse:
        """Delete the on-disk bytes behind an entry (the whole
        ``blobs/<sha>/`` dir and the artifact dir) while keeping the
        catalog row. Every entry with the same content sha is marked
        unfetched, since the bytes are shared, so Fetch runs the full
        pipeline again next time.

        Uses of the sha are checked first (``_blob_users``). A bound
        machine or a running export bounces to the entry's detail page
        with ``warn_delete_blob=1``, whose banner can resubmit with
        ``force=1``. An overlay over the image or the live-env selection
        bounces there even with ``force``: the overlay's qcow2 and the
        live-env boot modes read the bytes, so those have to be removed
        or re-pointed first. For a netboot bundle the uses are those of
        the disk images it boots."""
        import shutil

        state = request.app.state
        store = state.catalog_store
        entry = store.get_entry(name)
        if entry is None or not entry.content_sha256:
            return RedirectResponse(url="/ui/catalog", status_code=status.HTTP_303_SEE_OTHER)
        sha = entry.content_sha256
        users = _blob_users(state, entry)
        if users.blocks_delete or (users.warns and not force):
            return RedirectResponse(
                url=f"/ui/catalog/{name}?warn_delete_blob=1",
                status_code=status.HTTP_303_SEE_OTHER,
            )
        # Stop any nbdkit process serving the blob first so the file
        # handle drops, then remove the bytes.
        for exp in state.exports_store.list():
            if exp.content_sha256 == sha:
                state.nbd_server.terminate(exp.name)
                state.exports_store.delete(exp.name)
        with contextlib_suppress(FileNotFoundError, OSError):
            shutil.rmtree(store.blob_path(sha).parent)
        unfetched = remove_artifacts_and_unfetch(store, sha)
        for unfetched_name in unfetched:
            drop_fetch_state(state.fetch_states, unfetched_name)
        cleared = len(unfetched)
        log = getattr(state, "events_log", None)
        if log is not None:
            log.emit(
                CATALOG_BLOB_DELETED,
                subject_kind="entry",
                subject_id=name,
                summary=f"blob deleted for {name} (sha {sha[:12]})",
                details={"sha": sha, "forced": bool(force), "entries_cleared": cleared},
            )
        return RedirectResponse(url=f"/ui/catalog/{name}", status_code=status.HTTP_303_SEE_OTHER)

    @app.post("/ui/catalog/import")
    def ui_catalog_import(
        request: Request,
        url: str = Form(...),
        _auth: None = Depends(_require_ui_auth),
    ) -> RedirectResponse:
        """Fetch a catalog TOML from the given URL and upsert every
        entry :func:`pixie.catalog._schema.parse_catalog_toml` keeps, through
        :meth:`pixie.catalog._store.CatalogStore.import_entry`. Import
        fetches no bytes. The parser's problems,
        such as a dropped row, are listed in the flash message and in the
        event's ``details.problems``."""
        import httpx

        from pixie.catalog._schema import parse_catalog_toml

        target_url = (url or "").strip()
        if not target_url:
            set_flash(request, "Enter a catalog URL to import.", "warning")
            return RedirectResponse(url="/ui/catalog", status_code=status.HTTP_303_SEE_OTHER)
        problems: list[str] = []
        try:
            r = httpx.get(target_url, timeout=15.0, follow_redirects=True)
            r.raise_for_status()
            entries = parse_catalog_toml(r.content, problems=problems)
        except (httpx.HTTPError, ValueError) as exc:
            log = getattr(request.app.state, "events_log", None)
            if log is not None:
                log.emit(
                    CATALOG_IMPORT_FAILED,
                    subject_kind="catalog",
                    subject_id=target_url,
                    summary=f"import from {target_url} failed",
                    details={"error": str(exc)[:200]},
                )
            set_flash(request, f"Import failed: {str(exc)[:200]}", "danger")
            return RedirectResponse(url="/ui/catalog", status_code=status.HTTP_303_SEE_OTHER)
        store = request.app.state.catalog_store
        fetch_states = request.app.state.fetch_states
        added = 0
        cleared: list[str] = []
        try:
            for entry in entries:
                outcome = store.import_entry(entry, cleared=cleared)
                added += outcome == "new"
                # A fetch status belongs to the source it was for, and a new
                # row has none. A running fetch keeps its marker and ends in
                # an error, since its bytes are not the new source's.
                if outcome != "kept":
                    drop_fetch_state(fetch_states, entry.name)
        finally:
            # Also after an error, since the resets before it are committed.
            for sha in cleared:
                # A reset leaves the row's old netboot bundle, if any, held by no row.
                remove_unused_artifacts(store, sha)
        log = getattr(request.app.state, "events_log", None)
        if log is not None:
            log.emit(
                CATALOG_IMPORT_OK,
                subject_kind="catalog",
                subject_id=target_url,
                summary=f"imported {len(entries)} entries from {target_url} ({added} new)",
                details={
                    "url": target_url,
                    "count": len(entries),
                    "new": added,
                    "problems": problems[:_IMPORT_PROBLEMS_KEPT],
                    "problem_count": len(problems),
                },
            )
        message = (
            f"Imported {len(entries)} source(s) ({added} new). "
            "Hit Fetch on a row to download its bytes."
        )
        if problems:
            # The flash rides in the session cookie, which a browser
            # drops past 4 KiB; a non-ASCII character costs up to 16
            # bytes there (a \uXXXX pair, then base64). Show two reasons
            # and point at the Events page for the rest.
            shown = "; ".join(p[:120] for p in problems[:2])
            message += f" {len(problems)} problem(s): {shown}"
            if len(problems) > 2:
                message += "; the catalog.import.ok event on the Events page lists more."
        set_flash(request, message, "warning" if problems else "success")
        return RedirectResponse(url="/ui/catalog", status_code=status.HTTP_303_SEE_OTHER)

    # ---------- settings pane ---------------------------------------

    def _settings_context(request: Request, flash_error: str | None = None) -> dict[str, Any]:
        """Build the render context for /ui/settings. Each row exposes
        the effective value (what pixie will use), the stored override
        (blank when unset), and the source bucket (override / env /
        default) so the operator sees the provenance chain at a
        glance."""
        store: SettingsStore = request.app.state.settings_store
        tz_override = store.get(KEY_DISPLAY_TZ) or ""
        try:
            tz_effective = str(store.resolve_display_timezone())
        except SettingValueError as exc:
            tz_effective = f"(invalid: {exc})"
        fmt_override = store.get(KEY_DATETIME_FORMAT) or ""
        fmt_effective = store.resolve_datetime_format()
        deployment_envvars = _deployment_envvar_docs()
        deployment_state = _deployment_state()
        return {
            "version": pixie.__version__,
            "authed": True,
            "page": "settings",
            "deployment_envvars": deployment_envvars,
            "deployment": deployment_state,
            "display_tz": {
                "override": tz_override,
                "effective": tz_effective,
                "default": "UTC",
                "env": "PIXIE_DISPLAY_TZ",
                "updated_at": store.updated_at(KEY_DISPLAY_TZ) or "",
            },
            "datetime_format": {
                "override": fmt_override,
                "effective": fmt_effective,
                "default": "%Y-%m-%d %H:%M:%S %Z",
                "env": "PIXIE_DATETIME_FORMAT",
                "updated_at": store.updated_at(KEY_DATETIME_FORMAT) or "",
            },
            "flash_error": flash_error,
        }

    @app.get("/ui/settings", response_class=HTMLResponse)
    def ui_settings(
        request: Request,
        _auth: None = Depends(_require_ui_auth),
    ) -> HTMLResponse:
        return templates.TemplateResponse(request, "settings.html", _settings_context(request))

    @app.post("/ui/settings/display/edit", response_model=None)
    def ui_settings_display_edit(
        request: Request,
        timezone: str = Form(""),
        datetime_format: str = Form(""),
        _auth: None = Depends(_require_ui_auth),
    ) -> HTMLResponse | RedirectResponse:
        """Persist the two Display settings. Blank inputs CLEAR the
        override so the value falls back to env / default. Both fields
        are validated BEFORE any write so a bad tz + a good format
        don't leave the DB in a half-updated state."""
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        store: SettingsStore = request.app.state.settings_store
        tz_raw = (timezone or "").strip()
        fmt_raw = (datetime_format or "").strip()
        # Validate tz + fmt up-front so a bad value on either side
        # rejects the whole submit rather than partially applying.
        if tz_raw:
            try:
                ZoneInfo(tz_raw)
            except ZoneInfoNotFoundError:
                return templates.TemplateResponse(
                    request,
                    "settings.html",
                    _settings_context(
                        request,
                        flash_error=f"'{tz_raw}' is not a known IANA timezone.",
                    ),
                    status_code=400,
                )
        if fmt_raw:
            try:
                datetime.now(UTC).strftime(fmt_raw)
            except ValueError as exc:
                return templates.TemplateResponse(
                    request,
                    "settings.html",
                    _settings_context(
                        request,
                        flash_error=f"invalid datetime format: {exc}",
                    ),
                    status_code=400,
                )
        if tz_raw:
            store.set_value(KEY_DISPLAY_TZ, tz_raw)
        else:
            store.clear(KEY_DISPLAY_TZ)
        if fmt_raw:
            store.set_value(KEY_DATETIME_FORMAT, fmt_raw)
        else:
            store.clear(KEY_DATETIME_FORMAT)
        set_flash(request, "Display settings saved.", "success")
        return RedirectResponse(url="/ui/settings", status_code=status.HTTP_303_SEE_OTHER)

    def _live_env_context(request: Request, flash_error: str | None = None) -> dict[str, Any]:
        """Render context for the dedicated /ui/live-env pane: the
        selected live-env disk image (nbdboot), the one-click setup
        progress, plus the extra-cmdline override."""
        state = request.app.state
        store: SettingsStore = state.settings_store
        # Ready == an image sha is selected AND its catalog image is
        # fetched on disk (the at-a-glance signal; the renderer does the
        # full bundle+blob check at boot).
        selected_sha = store.resolve_live_env_image_sha()
        live_env_ready = bool(selected_sha) and any(
            e.content_sha256 == selected_sha
            for e in state.catalog_store.list_entries()
            if getattr(e, "bindable", False) and e.content_sha256
        )
        return {
            "version": pixie.__version__,
            "authed": True,
            "page": "live-env",
            "live_env_ready": live_env_ready,
            "live_env_setup_state": dict(state.live_env_setup_state),
            "live_env_extra_cmdline": {
                "override": store.get(KEY_LIVE_ENV_EXTRA_CMDLINE) or "",
                "effective": store.resolve_live_env_extra_cmdline(),
                "default": "",
                "env": "PIXIE_LIVE_ENV_EXTRA_CMDLINE",
                "updated_at": store.updated_at(KEY_LIVE_ENV_EXTRA_CMDLINE) or "",
            },
            "live_env_image_sha": {
                "override": store.get(KEY_LIVE_ENV_IMAGE_SHA) or "",
                "effective": store.resolve_live_env_image_sha(),
                "default": "",
                "env": "PIXIE_LIVE_ENV_IMAGE_SHA",
                "updated_at": store.updated_at(KEY_LIVE_ENV_IMAGE_SHA) or "",
            },
            # Fetched bindable images (sha -> name) so the Advanced sha
            # field can be a dropdown instead of a raw 64-hex paste.
            "fetched_images": bindable_image_names(state.catalog_store),
            "flash_error": flash_error,
        }

    @app.get("/ui/live-env", response_class=HTMLResponse)
    def ui_live_env(
        request: Request,
        _auth: None = Depends(_require_ui_auth),
    ) -> HTMLResponse:
        return templates.TemplateResponse(request, "live_env.html", _live_env_context(request))

    @app.post("/ui/live-env/cmdline/edit", response_model=None)
    def ui_live_env_cmdline_edit(
        request: Request,
        extra_cmdline: str = Form(""),
        _auth: None = Depends(_require_ui_auth),
    ) -> HTMLResponse | RedirectResponse:
        """Persist the live-env extra cmdline. Blank clears the
        override so the value falls back to $PIXIE_LIVE_ENV_EXTRA_CMDLINE
        then empty. Rejects any newline in the input -- the tokens go
        onto a single-line iPXE ``kernel`` directive and a newline
        would truncate the render before the ``initrd``/``boot`` lines
        that follow."""
        store: SettingsStore = request.app.state.settings_store
        raw = (extra_cmdline or "").strip()
        if "\n" in raw or "\r" in raw:
            return templates.TemplateResponse(
                request,
                "live_env.html",
                _live_env_context(
                    request,
                    flash_error=(
                        "Live-env extra cmdline must be a single line "
                        "(newlines truncate the iPXE render)."
                    ),
                ),
                status_code=400,
            )
        if raw:
            store.set_value(KEY_LIVE_ENV_EXTRA_CMDLINE, raw)
        else:
            store.clear(KEY_LIVE_ENV_EXTRA_CMDLINE)
        set_flash(request, "Live-env cmdline saved.", "success")
        return RedirectResponse(url="/ui/live-env", status_code=status.HTTP_303_SEE_OTHER)

    @app.post("/ui/live-env/image/edit", response_model=None)
    def ui_live_env_image_edit(
        request: Request,
        live_env_image_sha: str = Form(""),
        _auth: None = Depends(_require_ui_auth),
    ) -> HTMLResponse | RedirectResponse:
        """Persist the live-env disk-image content sha (programmatic
        endpoint: the operator-facing UI uses the one-click Set up, but
        the chain-test harness + scripted config POST here to select an
        image by its ``content_sha256`` at runtime). Blank clears the
        override so the value falls back to $PIXIE_LIVE_ENV_IMAGE_SHA then
        empty. Rejects anything that is not 64 lowercase hex chars."""
        from pixie.images import is_sha256_hex

        store: SettingsStore = request.app.state.settings_store
        raw = (live_env_image_sha or "").strip().lower()
        if raw and not is_sha256_hex(raw):
            return templates.TemplateResponse(
                request,
                "live_env.html",
                _live_env_context(
                    request,
                    flash_error=(
                        "Live-env image sha must be 64 hex chars "
                        "(a fetched disk-image's content_sha256)."
                    ),
                ),
                status_code=400,
            )
        if raw:
            store.set_value(KEY_LIVE_ENV_IMAGE_SHA, raw)
        else:
            store.clear(KEY_LIVE_ENV_IMAGE_SHA)
        set_flash(
            request,
            "Live-env image updated." if raw else "Live-env image cleared.",
            "success",
        )
        return RedirectResponse(url="/ui/live-env", status_code=status.HTTP_303_SEE_OTHER)

    @app.post("/ui/live-env/setup")
    def ui_live_env_setup(
        request: Request,
        _auth: None = Depends(_require_ui_auth),
    ) -> RedirectResponse:
        """One-click live-env setup: fetch the ``pixie-live-env`` image +
        its netboot bundle (from the seeded catalog), then select the
        image (set ``live_env.image_sha``) -- the whole
        catalog-fetch-then-copy-sha dance in a single click. Runs on the
        fetch pool; progress lands on ``app.state.live_env_setup_state``
        for the Live env page to poll. Idempotent: re-running when
        everything is already fetched just re-selects the image."""
        state = request.app.state
        store = state.catalog_store
        settings: SettingsStore = state.settings_store
        setup_state = state.live_env_setup_state
        events = getattr(state, "events_log", None)

        if setup_state.get("state") == "running":
            return RedirectResponse(url="/ui/live-env", status_code=status.HTTP_303_SEE_OTHER)

        image_entry = store.get_entry(LIVE_ENV_IMAGE_ENTRY)
        if image_entry is None:
            setup_state.clear()
            setup_state.update(
                {
                    "state": "error",
                    "error": (
                        f"no {LIVE_ENV_IMAGE_ENTRY!r} entry in the catalog; import the "
                        "release catalog first (it seeds on a fresh deploy)."
                    ),
                    "at_iso": _now_iso(),
                }
            )
            return RedirectResponse(url="/ui/live-env", status_code=status.HTTP_303_SEE_OTHER)
        bundle_entry = (
            store.get_entry_by_src(image_entry.netboot_src) if image_entry.netboot_src else None
        )
        if bundle_entry is None:
            setup_state.clear()
            setup_state.update(
                {
                    "state": "error",
                    "error": (
                        f"{LIVE_ENV_IMAGE_ENTRY!r} has no netboot bundle in the catalog "
                        "(its netboot_src does not resolve)."
                    ),
                    "at_iso": _now_iso(),
                }
            )
            return RedirectResponse(url="/ui/live-env", status_code=status.HTTP_303_SEE_OTHER)

        setup_state.clear()
        setup_state.update({"state": "running", "step": "bundle", "at_iso": _now_iso()})

        def _step_report(step: str) -> Callable[[dict[str, Any]], None]:
            def cb(payload: dict[str, Any]) -> None:
                setup_state.update(payload)
                setup_state["step"] = step
                setup_state["state"] = "running"

            return cb

        catalog_states = state.fetch_states
        log_emit = events.emit if events is not None else None

        def _run() -> None:
            try:
                # Bundle first (small; the render needs its unpacked
                # kernel/initrd), then the image (the ~900 MiB leg). Both
                # go through the SHARED catalog fetch worker, so the
                # Catalog / Images pane shows fetching / done / error pills
                # on these two entries exactly like a manual Fetch would;
                # ``extra_progress`` keeps the Live-env page's own step
                # progress updated in the same pass (no separate code path).
                setup_state["step"] = "bundle"
                run_fetch(
                    name=bundle_entry.name,
                    entry=bundle_entry,
                    store=store,
                    states=catalog_states,
                    log_emit=log_emit,
                    extra_progress=_step_report("bundle"),
                )
                setup_state["step"] = "image"
                img = run_fetch(
                    name=image_entry.name,
                    entry=image_entry,
                    store=store,
                    states=catalog_states,
                    log_emit=log_emit,
                    extra_progress=_step_report("image"),
                )
                settings.set_value(KEY_LIVE_ENV_IMAGE_SHA, img.content_sha256)
                setup_state.clear()
                setup_state.update(
                    {
                        "state": "done",
                        "image_sha": img.content_sha256,
                        "at_iso": _now_iso(),
                    }
                )
                if events is not None:
                    events.emit(
                        LIVE_ENV_IMAGE_SELECTED,
                        summary=(
                            f"live env set up + selected (image sha {img.content_sha256[:12]})"
                        ),
                        details={"image_sha": img.content_sha256},
                    )
            except FetchError as exc:
                setup_state.clear()
                setup_state.update({"state": "error", "error": str(exc), "at_iso": _now_iso()})
            except Exception as exc:  # pragma: no cover -- defensive
                setup_state.clear()
                setup_state.update(
                    {"state": "error", "error": f"internal: {exc}", "at_iso": _now_iso()}
                )

        state.fetch_pool.submit(_run)
        return RedirectResponse(url="/ui/live-env", status_code=status.HTTP_303_SEE_OTHER)

    @app.get("/ui/live-env/setup-state.json")
    def ui_live_env_setup_state(
        request: Request,
        _auth: None = Depends(_require_ui_auth),
    ) -> JSONResponse:
        """Poll target for the Live env page's setup progress bar."""
        return JSONResponse(dict(request.app.state.live_env_setup_state))

    # ---------- feature routers --------------------------------------
    #
    # Catalog + blob + artifacts routes live at the same URL shape they
    # had in the trio (``/catalog``, ``/b/``, ``/artifacts/``) so
    # operator muscle memory + iPXE templates keep working.
    app.include_router(catalog_router)
    app.include_router(exports_router)
    app.include_router(machines_router)
    app.include_router(machine_info_router)
    app.include_router(pxe_router)
    app.include_router(events_router)

    return app


# Module-level app so ``uvicorn pixie.web.main:app`` works without a
# factory flag.
app = create_app()
