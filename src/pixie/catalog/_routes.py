"""HTTP routes for the catalog + blob + artifacts surface.

Mounted from :mod:`pixie.web.main` at repo-root paths (``/catalog``,
``/b/``, ``/artifacts/``).

Read routes (``GET /catalog``, ``GET /b/<sha>/<name>``,
``GET /artifacts/<sha>/{file}``) are OPEN by design: the PXE-boot
targets that hit ``/artifacts/`` and ``/b/`` cannot hold a session
cookie, and pixie's trust model is LAN-only (the operator is
expected to firewall the appliance off the public internet). Write
routes (``POST`` / ``DELETE``) require a valid pixie session.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from pixie._util import blob_url, now_iso
from pixie.catalog import _fetcher
from pixie.catalog._fetcher import (
    FetchError,
    FetchResult,
    entry_from_dict,
    remove_unused_artifacts,
    served_format,
)
from pixie.catalog._store import CatalogStore
from pixie.events._kinds import (
    CATALOG_ENTRY_ADDED,
    CATALOG_ENTRY_DELETED,
    CATALOG_FETCH_DONE,
    CATALOG_FETCH_FAILED,
    CATALOG_FETCH_STARTED,
)
from pixie.images import is_sha256_hex
from pixie.web._auth import require_auth

_log = logging.getLogger(__name__)

# Serialises the check-then-claim on the per-app ``fetch_states`` dict so
# two near-simultaneous POSTs for the same entry can't both spawn a
# fetch (the guard reads the state then writes "fetching" -- without the
# lock that is a race across request threads + pool workers). Reentrant,
# since run_fetch writes its ``done`` status while holding it.
_FETCH_LOCK = threading.RLock()


def claim_fetch_slot(states: dict[str, dict[str, Any]], name: str) -> str | None:
    """Atomically claim the in-flight fetch slot for ``name``. Marks the
    entry ``fetching`` and returns the claim's ``fetch_id`` for
    :func:`run_fetch` if the slot was free; returns None if a fetch is
    already in flight. Shared by the JSON API + the operator UI so neither
    can spawn a duplicate download from two clicks."""
    with _FETCH_LOCK:
        if states.get(name, {}).get("state") == "fetching":
            return None
        return _claim(states, name)


def _claim(states: dict[str, dict[str, Any]], name: str) -> str:
    fetch_id = uuid.uuid4().hex
    states[name] = {
        "state": "fetching",
        "started_at": now_iso(),
        "error": None,
        "fetch_id": fetch_id,
    }
    return fetch_id


def drop_fetch_state(states: dict[str, dict[str, Any]], name: str, only: str | None = None) -> None:
    """Remove ``name``'s fetch status unless a fetch is in flight, or,
    with ``only``, unless the status is ``only``. Under the lock
    :func:`claim_fetch_slot` takes, so a fetch that starts between the
    check and the removal keeps its ``fetching`` marker."""
    with _FETCH_LOCK:
        current = states.get(name, {}).get("state")
        if current != "fetching" and (only is None or current == only):
            states.pop(name, None)


def mark_unchanged(states: dict[str, dict[str, Any]], name: str, content_sha256: str) -> bool:
    """Record that a Fetch found ``name`` already at ``content_sha256``.
    Returns False, and records nothing, while a fetch is in flight."""
    with _FETCH_LOCK:
        if states.get(name, {}).get("state") == "fetching":
            return False
        states[name] = {
            "state": "unchanged",
            "at_iso": now_iso(),
            "content_sha256": content_sha256,
        }
    return True


def fetch_update_conflicts(state: Any, content_sha256: str) -> tuple[list[str], list[str]]:
    """``(bound_macs, running_export_names)`` that currently consume
    ``content_sha256`` -- the things a re-fetch that shifts the sha would
    silently rot. Empty for a pristine (never-fetched) entry. Shared so
    the UI's Update-in-use warning and the JSON API's force gate agree on
    what 'in use' means."""
    if not content_sha256:
        return ([], [])
    machines = getattr(state, "machines_store", None)
    exports = getattr(state, "exports_store", None)
    macs = (
        [m.mac for m in machines.list() if m.image_content_sha256 == content_sha256]
        if machines is not None
        else []
    )
    running = (
        [
            e.name
            for e in exports.list()
            if e.content_sha256 == content_sha256 and e.status == "running"
        ]
        if exports is not None
        else []
    )
    return (macs, running)


# Filenames the netboot bundle carries + we serve. iPXE templates
# reference these; keep the allowlist tight so ``/artifacts/<sha>/../..``
# style traversal never even reaches the store.
_ARTIFACT_FILES = frozenset({"vmlinuz", "initrd", "manifest.json"})


class AddEntryBody(BaseModel):
    """Operator-facing body for ``POST /catalog/entries``. Deliberately
    tight: only fields the operator writes at add time; content_sha /
    size / fetched_at are populated by the fetch pipeline."""

    name: str = Field(..., min_length=1)
    src: str = Field(..., min_length=1)
    format: str = Field(..., min_length=1)
    arch: str = ""
    description: str = ""
    netboot_src: str = ""


def _get_store(request: Request) -> CatalogStore:
    """Route-scoped dep: catalog store lives on app.state, attached at
    startup by ``create_app``. Not passed via Depends so the router
    can stay a thin wrapper."""
    store: CatalogStore | None = getattr(request.app.state, "catalog_store", None)
    if store is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="catalog store not initialised",
        )
    return store


def _get_fetch_pool(request: Request) -> ThreadPoolExecutor:
    """The fetch pipeline is blocking IO (a curl subprocess + tarfile).
    Route handlers submit ``fetch(...)`` to a shared thread pool so
    concurrent downloads don't block the event loop."""
    pool: ThreadPoolExecutor | None = getattr(request.app.state, "fetch_pool", None)
    if pool is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="fetch pool not initialised",
        )
    return pool


def _fetch_states(request: Request) -> dict[str, dict[str, Any]]:
    """Per-name fetch tracker used by ``GET /catalog`` to advertise
    in-flight / error state to the operator UI. Each value has a
    ``state`` of ``fetching``, ``done``, ``unchanged`` or ``error``.
    ``fetching``, ``done`` and ``error`` values carry ``started_at`` and
    the ``fetch_id`` of the claim :func:`run_fetch` writes under; a
    ``fetching`` value adds ``error: None`` and the progress keys, an
    ``error`` value adds the ``error`` string, and an ``unchanged`` value
    has ``at_iso`` and ``content_sha256`` instead.
    """
    states: dict[str, dict[str, Any]] | None = getattr(request.app.state, "fetch_states", None)
    if states is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="fetch state map not initialised",
        )
    return states


def _decode_sha(seg: str) -> str:
    if not is_sha256_hex(seg):
        raise HTTPException(status_code=404, detail="not found")
    return seg


def _emit_event(
    request: Request,
    kind: str,
    *,
    subject_kind: str = "",
    subject_id: str = "",
    summary: str = "",
    details: dict[str, Any] | None = None,
) -> None:
    """Fire-and-forget event emit. Skips silently when the events log
    isn't attached (e.g. lightweight unit-test app construction)."""
    log = getattr(request.app.state, "events_log", None)
    if log is None:
        return
    log.emit(
        kind,
        subject_kind=subject_kind,
        subject_id=subject_id,
        summary=summary,
        details=details or {},
    )


router = APIRouter()


# ----------------------- catalog CRUD --------------------------------


@router.get("/catalog")
def list_catalog(request: Request) -> dict[str, Any]:
    """Every catalog entry the operator has staged, downloaded or not.
    Presence in this list does not imply the bytes are on disk (see
    ``fetched``). Ships transient fetch state so the UI can render a
    "downloading" pill without a second poll."""
    store = _get_store(request)
    states = _fetch_states(request)
    entries: list[dict[str, Any]] = []
    for e in store.list_entries():
        row = e.to_dict()
        st = states.get(e.name)
        if st:
            row["fetch_state"] = st.get("state")
            if st.get("started_at"):
                row["fetch_started_at"] = st["started_at"]
            if st.get("error"):
                row["fetch_error"] = st["error"]
        entries.append(row)
    return {"entries": entries}


def _toml_str(value: str) -> str:
    """``value`` as a TOML basic string: ``\\`` and ``"`` get a backslash
    escape, U+0000-U+001F and U+007F are written as ``\\uXXXX``, which
    TOML 1.0 parsers such as tomllib accept. Every field is operator input."""
    out = []
    for ch in value:
        if ch in ('"', "\\"):
            out.append("\\" + ch)
        elif ch < " " or ch == "\x7f":
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


@router.api_route("/catalog.toml", methods=["GET", "HEAD"], response_class=Response)
def catalog_toml(request: Request) -> Response:
    """TOML projection of the current catalog for the TUI wizard.

    The wizard (``pixie.tui._app.PixieTui.__init__``) defaults its
    catalog source to ``<server>/catalog.toml`` in server-driven
    mode, and reads it with the server's own parser
    (:func:`pixie.catalog._schema.parse_catalog_toml`). Without this
    endpoint, a pixie-tui-bound machine's live env falls into
    interactive mode but immediately fails catalog-load with a
    404, leaving the operator on an "empty catalog" screen when
    the real problem is a wire mismatch. Emits only fetched entries
    (those with a ``content_sha256``).

    A disk-image entry's ``src`` and ``format`` name pixie's own blob,
    as the PXE flash plan does: ``sha256`` is the sha of the stored
    bytes, which for a compressed source are decompressed, so the
    upstream file would not verify against it. ``src`` is built on the
    URL the client used for this request, which it has just reached.
    An entry whose blob is missing is left out, since its ``src`` would
    return 404. A netboot bundle keeps its upstream ``src``; its bytes
    are unpacked, not stored as a blob."""
    store = _get_store(request)
    base = str(request.base_url)
    lines = ["version = 1", ""]
    for e in store.list_entries():
        if not e.content_sha256:
            continue
        if e.format == "tar.gz":
            src, fmt = e.src, e.format
        elif store.blob_path(e.content_sha256).is_file():
            src = blob_url(base, e.content_sha256, e.name)
            fmt = served_format(e.format)
        else:
            continue
        lines.append("[[images]]")
        lines.append(f"name = {_toml_str(e.name)}")
        lines.append(f"src = {_toml_str(src)}")
        lines.append(f"format = {_toml_str(fmt)}")
        if e.arch:
            lines.append(f"arch = {_toml_str(e.arch)}")
        if e.description:
            lines.append(f"description = {_toml_str(e.description)}")
        if e.netboot_src:
            lines.append(f"netboot_src = {_toml_str(e.netboot_src)}")
        lines.append(f"sha256 = {_toml_str(e.content_sha256)}")
        if e.size_bytes:
            lines.append(f"size_bytes = {e.size_bytes}")
        lines.append("")
    body = ("\n".join(lines) + "\n").encode("utf-8")
    return Response(content=body, media_type="application/toml")


@router.post("/catalog/entries", status_code=201)
def add_entry(
    request: Request,
    body: AddEntryBody,
    _auth: None = Depends(require_auth),
) -> dict[str, Any]:
    """Stage a new catalog entry. Does NOT fetch bytes; the operator
    hits Fetch as a separate step (or a UI Fetch button POSTs both
    add + fetch in a single click)."""
    store = _get_store(request)
    if store.get_entry(body.name):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"entry {body.name!r} already exists",
        )
    entry = entry_from_dict(body.model_dump())
    store.upsert(entry)
    _emit_event(
        request,
        CATALOG_ENTRY_ADDED,
        subject_kind="entry",
        subject_id=entry.name,
        summary=f"{entry.name} ({entry.format})",
    )
    return {"entry": entry.to_dict()}


@router.delete("/catalog/entries", status_code=204)
def delete_entry(
    request: Request,
    name: str,
    _auth: None = Depends(require_auth),
) -> Response:
    """Delete a catalog entry by name (``?name=<name>`` query param).
    A disk image's blob stays on disk, listed on the Images page; a
    netboot bundle's unpacked files are removed unless another entry
    holds the bundle."""
    store = _get_store(request)
    cleared: list[str] = []
    if not store.delete(name, cleared):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"no entry with name={name!r}",
        )
    _fetch_states(request).pop(name, None)
    for sha in cleared:
        remove_unused_artifacts(store, sha)
    _emit_event(
        request,
        CATALOG_ENTRY_DELETED,
        subject_kind="entry",
        subject_id=name,
        summary=name,
    )
    return Response(status_code=204)


def run_fetch(
    *,
    name: str,
    entry: Any,
    store: CatalogStore,
    states: dict[str, dict[str, Any]],
    log_emit: Callable[..., Any] | None = None,
    extra_progress: Callable[[dict[str, Any]], None] | None = None,
    fetch_id: str | None = None,
) -> FetchResult:
    """Shared worker for every 'fetch a catalog entry' path: the JSON API
    (:func:`start_fetch`), the operator UI Fetch button
    (``ui_catalog_fetch``), and the live-env one-click setup.

    Runs in a fetch-pool thread. Drives the per-entry ``fetch_states``
    pill the Catalog pane polls -- ``fetching`` (with live byte progress
    merged in) then ``done`` / ``error`` -- and emits the
    ``CATALOG_FETCH_DONE`` / ``CATALOG_FETCH_FAILED`` events. Callers set
    the initial ``fetching`` state + emit ``CATALOG_FETCH_STARTED`` before
    submitting, so an immediate poll already sees the row in flight.

    ``extra_progress`` is an optional secondary progress sink: the
    live-env setup wires its own Live-env-page state here so a single
    fetch updates both surfaces without a second code path. On failure
    this records the error state, emits ``CATALOG_FETCH_FAILED``, and
    RE-RAISES so a sequential caller (live-env setup) stops;
    fire-and-forget callers suppress.

    ``fetch_id`` is the claim :func:`claim_fetch_slot` returned; without
    one, ``run_fetch`` claims the slot itself unless another fetch holds
    it, and then writes only ``done``, over the status a finished fetch
    left, since its success marks the row fetched. The status is written
    only while ``states[name]`` still holds that claim, so a fetch whose
    entry was deleted, and perhaps added again under the same name, does
    not write its status onto the new row. ``run_fetch`` reports ``done``
    only if the row, read after the fetch, holds the fetched sha, and
    otherwise fails as if the row changed during the fetch. That includes
    a fetch without a claim that marked the row with other bytes, as when
    upstream changed between the two downloads.
    """
    guest = False
    with _FETCH_LOCK:
        if fetch_id is None:
            if states.get(name, {}).get("state") == "fetching":
                fetch_id, guest = uuid.uuid4().hex, True
            else:
                fetch_id = _claim(states, name)
        started = states.get(name, {}).get("started_at")

    def _write(state: dict[str, Any] | None) -> None:
        with _FETCH_LOCK:
            current = states.get(name, {})
            done_as_guest = (
                guest
                and state is not None
                and state["state"] == "done"
                and current.get("state") not in (None, "fetching")
            )
            if current.get("fetch_id") != fetch_id and not done_as_guest:
                return
            if state is None:
                states.pop(name)
            else:
                states[name] = {**state, "fetch_id": fetch_id}

    def _report(payload: dict[str, Any]) -> None:
        # Merge each phase transition into the row so the poller sees
        # phase + bytes_downloaded / total_bytes while state stays
        # "fetching" (keeps the in-flight guards + button-disable live).
        _write({"state": "fetching", "started_at": started, "error": None, **payload})
        if extra_progress is not None:
            extra_progress(payload)

    def _fail(exc: FetchError) -> None:
        if store.get_entry(name) is None:
            # The row was deleted but its status not yet dropped: the
            # delete routes drop the status after removing the row.
            _write(None)
        else:
            _write({"state": "error", "started_at": started, "error": str(exc)})
        if log_emit is not None:
            log_emit(CATALOG_FETCH_FAILED, subject_kind="entry", subject_id=name, summary=str(exc))

    try:
        # Call via the module so a test that monkeypatches
        # ``pixie.catalog._fetcher.fetch`` reaches this shared worker,
        # which the API and the UI both call.
        result = _fetcher.fetch(entry, store, progress=_report)
    except FetchError as exc:
        _fail(exc)
        raise
    except Exception as exc:
        _log.exception("catalog fetch for %r failed internally", name)
        _write({"state": "error", "started_at": started, "error": f"internal: {exc}"})
        if log_emit is not None:
            log_emit(
                CATALOG_FETCH_FAILED,
                subject_kind="entry",
                subject_id=name,
                summary=f"internal: {exc}",
            )
        raise
    with _FETCH_LOCK:
        # An Import reset or a delete after mark_fetched leaves the row
        # without these bytes. Checked, written and logged under the lock
        # drop_fetch_state takes, so an Import that resets the row after
        # the check drops ``done`` and logs its event after this one.
        row = store.get_entry(name)
        if row is not None and row.content_sha256 == result.content_sha256:
            _write({"state": "done", "started_at": started})
            if log_emit is not None:
                log_emit(
                    CATALOG_FETCH_DONE,
                    subject_kind="entry",
                    subject_id=name,
                    summary=f"{name}: {result.size_bytes} bytes, sha {result.content_sha256[:12]}",
                    details={
                        "content_sha256": result.content_sha256,
                        "size_bytes": result.size_bytes,
                    },
                )
            return result
    changed = FetchError(_fetcher._ROW_CHANGED.format(name=name))
    _fail(changed)
    raise changed


@router.post("/catalog/entries/{name}/fetch", status_code=202)
async def start_fetch(
    request: Request,
    name: str,
    force: bool = False,
    _auth: None = Depends(require_auth),
) -> dict[str, Any]:
    """Kick off a fetch for the named entry. Returns 202 immediately;
    the actual download runs in the fetch pool. ``GET /catalog``
    reflects fetching / error state via the ``fetch_state`` field.

    A re-fetch can change the content sha (a moved ``oras://`` tag, an
    upstream re-tag) and break every machine bound to the old sha.
    ``fetch()`` returns early while the blob (for a bundle, the
    unpacked manifest.json) is on disk, so the sha can change only
    when it is missing. Same guard as the operator UI:
    if the entry is in use, refuse with 409 unless ``?force=true``.
    """
    store = _get_store(request)
    entry = store.get_entry(name)
    if entry is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"no entry with name={name!r}",
        )

    if entry.content_sha256 and not force:
        macs, running = fetch_update_conflicts(request.app.state, entry.content_sha256)
        if macs or running:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"entry {name!r} is in use (machines={macs}, exports={running}); "
                    "a re-fetch may change its content sha and break them. Retry with "
                    "?force=true to update anyway."
                ),
            )

    states = _fetch_states(request)
    fetch_id = claim_fetch_slot(states, name)
    if fetch_id is None:
        # In-flight already; return the current state instead of spawning
        # a second task (the claim is atomic across request threads).
        return {"state": "fetching", "started_at": states[name].get("started_at")}
    pool = _get_fetch_pool(request)
    log = getattr(request.app.state, "events_log", None)
    log_emit = log.emit if log is not None else None

    if log_emit is not None:
        log_emit(
            CATALOG_FETCH_STARTED,
            subject_kind="entry",
            subject_id=name,
            summary=f"{name} <- {entry.src}",
        )

    def _bg() -> None:
        # Fire-and-forget: run_fetch records the error state + emits
        # CATALOG_FETCH_FAILED itself, then re-raises for sequential
        # callers; here we suppress so the discarded Future doesn't warn.
        with contextlib.suppress(Exception):
            run_fetch(
                name=name,
                entry=entry,
                store=store,
                states=states,
                log_emit=log_emit,
                fetch_id=fetch_id,
            )

    pool.submit(_bg)
    return {"state": "fetching", "started_at": states[name].get("started_at")}


# ----------------------- blob + artifact serve -----------------------


@router.api_route("/b/{sha}/{name:path}", methods=["GET", "HEAD"])
def serve_blob(request: Request, sha: str, name: str) -> FileResponse:
    """Content-addressed blob serve: ``/b/<content_sha256>/<display-name>``.

    ``name`` is display-only (so operators + logs see a recognisable
    filename); the sha is what routes the request. Any entry with a
    matching ``content_sha256`` -- multiple entries CAN share the
    same content -- serves the same bytes at the same URL. Renaming
    a catalog entry does not change its blob URL.

    Open route: iPXE targets don't carry sessions. HEAD is served
    too: ``flash.probe_image_url``
    HEADs the image URL to read Content-Length before it commits to
    an auto-flash plan, and when that URL is pixie's own /b/... a
    405 there aborts the flash before ``dd`` fires.
    """
    store = _get_store(request)
    sha = _decode_sha(sha)
    blob = store.blob_path(sha)
    if not blob.is_file():
        raise HTTPException(status_code=404, detail="blob not found")
    # Sanitise the ``name`` for Content-Disposition; iPXE doesn't
    # care, but operator curl -O should land on a reasonable filename.
    display = name.rsplit("/", 1)[-1] or f"pixie-{sha[:12]}.bin"
    # Starlette's FileResponse strips the body on HEAD automatically
    # (its ``__call__`` skips file streaming when scope.method ==
    # "HEAD") while keeping Content-Length + Content-Type headers,
    # which is what ``flash.probe_image_url`` reads.
    return FileResponse(str(blob), filename=display)


@router.api_route("/artifacts/{sha}/{filename}", methods=["GET", "HEAD"])
def serve_artifact(request: Request, sha: str, filename: str) -> FileResponse:
    """Content-addressed netboot artifact serve. The iPXE ``nbdboot.j2``
    plan points at ``/artifacts/<content_sha256>/{vmlinuz,initrd}``.

    Open route + narrow allowlist for the ``filename`` segment; any
    other file name 404s so a caller can never coax a lookup outside
    ``artifact_dir/<sha>/``.
    """
    store = _get_store(request)
    sha = _decode_sha(sha)
    if filename not in _ARTIFACT_FILES:
        raise HTTPException(status_code=404, detail="not found")
    target = store.artifact_path(sha, filename)
    if not target.is_file():
        raise HTTPException(status_code=404, detail="artifact not found")
    return FileResponse(str(target))
