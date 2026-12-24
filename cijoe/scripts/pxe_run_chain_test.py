"""
PXE bootstrap chain test: containerized pixie + a bridged QEMU client
=====================================================================

Minimal end-to-end proof that pixie's PXE stack is wired correctly:

1. Bring pixie up as a container on the host network with
   ``PIXIE_ADMIN_PASSWORD`` set. Wait for ``/healthz``.
2. Create a host bridge that carries a server-side IP and a client
   tap on it. The tap is owned by the current user so the (non-root)
   QEMU client can open it.
3. Start a test-side dnsmasq on the bridge that:
   - hands the QEMU client a DHCP lease
   - hands the firmware ``undionly.kpxe`` (BIOS) or ``ipxe.efi``
     (UEFI) over TFTP
   - once the client re-DHCPs with the ``iPXE`` user-class, hands
     it ``http://<server>:8080/pxe-bootstrap.ipxe`` as the bootfile
4. Start a QEMU client VM with ``-boot n``, tap NIC, blank disk,
   serial-console to a file.
5. Tail the client serial log until every marker in
   ``[test.pxe.chain_markers]`` appears (or the timeout fires).
6. On failure, dump the tail of the serial log + the tail of
   ``podman logs pixie-pxe-test`` for the post-mortem.

The bind + flash portion (catalog seed + nbdboot + NBD serve) is
NOT exercised here; landing that needs the fetch-verb wire-up and
pre-seeded artifacts. This test proves the *bootstrap* chain works
end-to-end: real firmware PXE, real DHCP, real TFTP, real iPXE
chainload, real pixie HTTP response.

Retargetable: False
"""

from __future__ import annotations

import errno
import functools
import json
import logging as log
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from argparse import ArgumentParser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PIXIE_HTTP_PORT = 8080
CONTAINER_NAME = "pixie-pxe-test"
CONTAINER_TAG = "pixie:pxetest"
HEALTHZ_TIMEOUT = 120
# nbdboot / inventory / tui: pixie live env boot is done in ~5 min
# (netboot-pc squashfs fetch + Debian live-boot pivot dominate).
# Full flash exercises the real oras pull (~2.6 GiB) + img.gz
# decompress + dd of the uncompressed image (~10 GiB sparse) which
# adds ~10 min. Keep the base short-mode timeout as-is and let
# ``mode=flash`` bump its own budget.
CHAIN_TIMEOUT = 300
CHAIN_TIMEOUT_FLASH = 1800  # 30 min for the real-nosi flash / nbdboot pipeline
FETCH_TIMEOUT = 120  # short-mode default (unused by the real-nosi tests)
FETCH_TIMEOUT_ORAS = 900  # 15 min for the real-nosi oras pull + blob write
# QEMU virtio-blk serial the test binds pixie-flash-once to. Chosen
# to be a plain-ASCII no-punctuation string because the pixie CLI's
# ``disks.list_disks`` reads serials via lsblk + they must round-trip
# through JSON with no escapes.
FLASH_TARGET_SERIAL = "PIXIETEST"

# Pinned nosi tag the flash chain test seeds. Pin (not ``:latest``)
# so a new weekly release cannot silently shift what the test
# targets -- a nosi format / partition-layout change should fail
# the test on a controlled bump, not on the next Monday's release.
# 2.4 GiB compressed (img.gz) at 2026.W48 / ~10 GiB uncompressed sparsely
# written; adjust the QEMU virtio-blk backing store below if this
# tag ever exceeds ~11 GiB uncompressed.
NOSI_FLASH_TAG = "2026.W48"
# Real nosi catalog URL. The flash + tui tests POST this to
# pixie's ``/ui/catalog/import`` which fetches, parses, and
# upserts every entry -- exercising the real catalog wire (HTTPS
# to github.com/refenv/nosi releases, real TOML parse against the
# real schema) instead of a hand-authored POST /catalog/entries.
# Pinned by tag so a weekly nosi release cannot silently shift
# what the test targets.
NOSI_CATALOG_URL = f"https://github.com/refenv/nosi/releases/download/{NOSI_FLASH_TAG}/catalog.toml"
# Names of the catalog entries the flash + tui tests pick after
# import. Must match nosi's published entry names for the pinned
# tag exactly; a rename upstream fails the test on the fetch step
# with "no entry named ...", which is louder + more actionable
# than an empty catalog. Reflect what's in the fetched catalog
# body -- see NOSI_CATALOG_URL for the source of truth.
NOSI_FLASH_ENTRY_NAME = f"nosi debian-13-headless (x86_64, {NOSI_FLASH_TAG})"
NOSI_FLASH_FORMAT = "img.gz"
NOSI_TUI_ENTRY_NAME = f"nosi debian-13-headless netboot bundle (x86_64, {NOSI_FLASH_TAG})"
NOSI_TUI_FORMAT = "tar.gz"
# nbdboot binds a real nosi disk image + its paired netboot bundle.
# The bundle is what iPXE fetches (kernel + initrd); the disk image
# is what pixie's NBD export serves as the guest's root. Same pinned
# tag as flash + tui so a bump moves all three tests together. The
# names must match nosi's catalog.toml verbatim.
NOSI_NBDBOOT_DISK_ENTRY_NAME = NOSI_FLASH_ENTRY_NAME
NOSI_NBDBOOT_BUNDLE_ENTRY_NAME = NOSI_TUI_ENTRY_NAME

# The consolidated ``live-env-modes`` chain nbdboots the pixie-live-env
# image (arch-headless base + injected pixie CLI) for the pixie-inventory
# / -tui / -flash-* boot modes, through the two entries pixie seeds from
# its bundled catalog. The seeded image src is the latest release asset;
# ``[test.pxe] live_env_image_dir`` replaces it with the image that
# ``make live-env-image`` wrote to that directory.
PIXIE_LIVE_ENV_IMAGE_ENTRY = "pixie-live-env"
PIXIE_LIVE_ENV_BUNDLE_ENTRY = "nosi arch-headless netboot bundle"
# Basenames ``cijoe/scripts/live_env_image.py`` publishes.
LIVE_ENV_IMAGE_FILE = "pixie-live-env-x86_64.img.gz"
LIVE_ENV_CONTENT_SHA_FILE = "pixie-live-env-x86_64.content-sha256"
# Bigger backing store than the other tests (which use 8 GiB and
# never populate more than ~64 KiB) so the real debian-13-headless
# image can dd into it without hitting qcow2 grow-and-write errors
# mid-flash.
FLASH_QCOW2_SIZE = "12G"


def add_args(parser: ArgumentParser) -> None:
    del parser


def main(args, cijoe) -> int:
    del args
    cfg = cijoe.getconf("test.pxe", {})
    if not cfg:
        log.error("missing [test.pxe] section in cijoe config")
        return errno.EINVAL

    workspace = Path.cwd() / "_build" / "test-pxe"
    tftproot = workspace / "tftproot"
    workspace.mkdir(parents=True, exist_ok=True)

    image = cfg.get("pixie_image", CONTAINER_TAG)
    admin_password = cfg["admin_password"]
    seed_base = f"http://127.0.0.1:{PIXIE_HTTP_PORT}"
    client_log = workspace / "client.serial.log"
    if client_log.exists():
        client_log.unlink()

    mode = str(cfg.get("mode", "bootstrap")).lower()
    # ``live-env-modes`` is the consolidated live-env chain: it boots
    # the pixie-live-env image over nbdboot ONCE, then exercises the
    # pixie-inventory / -tui / -flash-once boot modes against it in
    # sequence (its own orchestrator, own container lifecycle). The
    # single-shot ``bootstrap`` + ``nbdboot`` modes fall through to the
    # linear flow below. (The old squashfs single-mode inventory/flash/
    # tui chains were retired with the squashfs live-env; their bind +
    # verify helpers are reused by ``live-env-modes``.)
    if mode == "live-env-modes":
        return _run_live_env_modes(
            cfg, workspace, tftproot, image, admin_password, seed_base, client_log
        )
    if mode not in ("bootstrap", "nbdboot"):
        log.error(
            f"unknown [test.pxe] mode={mode!r}; "
            "expected 'bootstrap', 'nbdboot', or 'live-env-modes'"
        )
        return errno.EINVAL

    container = None
    dnsmasq = None
    client = None
    net_up = False
    try:
        _setup_network(cfg, tftproot)
        net_up = True
        dnsmasq = _start_dnsmasq(cfg, tftproot, workspace)

        container = _run_container(image, admin_password)
        log.info(f"Waiting for pixie /healthz on {seed_base}")
        if not _wait_until(lambda: _http_ready(seed_base), HEALTHZ_TIMEOUT, "pixie /healthz"):
            log.error("pixie container did not become healthy; logs:")
            _dump_container_logs()
            return errno.ETIMEDOUT

        # bootstrap needs no seed; nbdboot fetches its disk image +
        # netboot bundle from the real nosi catalog via oras through
        # pixie's own fetcher (the ~2.6 GiB img.gz -> ~10 GiB blob is
        # the wall-clock cost). The live-env boot modes live in the
        # ``live-env-modes`` orchestrator, not here.
        if mode == "nbdboot":
            log.info(
                "Seeding pixie catalog + binding machine to nbdboot "
                f"(real nosi catalog: {NOSI_CATALOG_URL}, disk: "
                f"{NOSI_NBDBOOT_DISK_ENTRY_NAME!r})"
            )
            seed_err = _seed_nbdboot_and_bind(seed_base, admin_password, cfg)
            if seed_err:
                log.error(f"nbdboot seed failed: rc={seed_err}")
                _dump_container_logs()
                return seed_err

        firmware = str(cfg.get("client_firmware", "bios")).lower()
        if firmware == "uefi" and _find_ovmf() is None:
            log.warning("client_firmware=uefi but no OVMF found; falling back to BIOS")
            firmware = "bios"
        log.info(f"Starting client VM (firmware={firmware}, PXE boot on {cfg['tap_iface']})")
        client = _start_client_vm(workspace, cfg, client_log, firmware)

        markers = _build_markers(cfg)
        forbidden = [(e["key"], e["needle"]) for e in cfg.get("forbidden_markers", [])]
        # ``mode=nbdboot`` pulls the real nosi image + serves it over
        # NBD; the oras pull + decompress to pixie's blob store
        # dominates wall clock, so it gets the longer budget.
        # ``bootstrap`` finishes well within the 5 min short-mode budget.
        chain_deadline = CHAIN_TIMEOUT_FLASH if mode == "nbdboot" else CHAIN_TIMEOUT
        try:
            seen = _wait_for_chain_markers(client_log, markers, chain_deadline, forbidden)
        except ForbiddenMarkerSeen as exc:
            log.error(
                f"PXE chain hit forbidden marker {exc.key!r} ({exc.needle!r}); "
                "a known-bad userland signal appeared on the client serial log "
                "or in pixie's container logs. Dumping context."
            )
            qemu_log = client_log.with_suffix(".qemu.log")
            _dump_tail(qemu_log, 60)
            _dump_tail(workspace / "dnsmasq.log", 60)
            _dump_tail(client_log, 200)
            _dump_container_logs()
            return errno.EPROTO
        missing = [k for k, ok in seen.items() if not ok]
        if missing:
            log.error(f"PXE chain incomplete; missing markers: {', '.join(missing)}")
            # Client process state: an early QEMU exit points at
            # firmware / KVM / tap problems that swallowed the boot
            # before serial output could happen.
            rc = client.poll() if client is not None else None
            if rc is not None:
                log.error(f"client QEMU exited early with rc={rc}")
            else:
                log.error("client QEMU still running at timeout (booted but no marker match)")
            qemu_log = client_log.with_suffix(".qemu.log")
            _dump_tail(qemu_log, 60)
            _dump_tail(workspace / "dnsmasq.log", 60)
            _dump_tail(client_log, 200)
            _dump_container_logs()
            return errno.EPROTO

        # ``nbdboot`` boots into nosi's Debian userspace (which does not
        # run pixie's CLI), so its coverage is the chain markers alone
        # (kernel + systemd + "Debian" banner); nothing to verify
        # server-side. The live-env boot modes' server-side asserts
        # (inventory blob / bind-not-flipped / flashed bytes) run in the
        # ``live-env-modes`` orchestrator.
        log.info(f"PXE {mode} chain test PASSED (all markers seen)")
        return 0
    finally:
        if client is not None:
            _terminate(client, "client VM")
        _stop_container(container)
        if dnsmasq is not None:
            _terminate(dnsmasq, "dnsmasq", sudo=True)
        if net_up:
            _teardown_network(cfg)


# ---------- consolidated live-env-modes chain ------------------------------


def _run_live_env_modes(
    cfg,
    workspace: Path,
    tftproot: Path,
    image: str,
    admin_password: str,
    seed_base: str,
    client_log: Path,
) -> int:
    """Bring pixie up once, nbdboot the pixie-live-env image, then run
    the pixie-inventory / -tui / -flash-once boot modes against it in
    sequence -- one heavy image fetch, three client boots. Each submode
    binds the machine (reusing the single-mode seed/bind helpers), boots
    a fresh client VM, waits its markers, and runs its server-side
    verify; a fresh VM per submode keeps the flash submode's destructive
    write off the others. Returns 0 on success, an errno on the first
    failure (already logged)."""
    # (submode, seed/bind fn, verify fn, config marker key). Order:
    # non-destructive first (inventory, tui), destructive flash last.
    submodes = [
        (
            "inventory",
            lambda: _bind_inventory(seed_base, admin_password, cfg),
            lambda: _verify_server_inventory(seed_base, cfg["client_mac"]),
            "inventory_markers",
        ),
        (
            "tui",
            lambda: _seed_tui_and_bind(seed_base, admin_password, cfg),
            lambda: _verify_tui_effects(seed_base, cfg["client_mac"]),
            "tui_markers",
        ),
        (
            "flash",
            lambda: _seed_flash_and_bind(seed_base, admin_password, cfg),
            lambda: _verify_flash_effects(seed_base, cfg, workspace),
            "flash_markers",
        ),
    ]
    common = list(cfg.get("common_markers", []))
    forbidden = [(e["key"], e["needle"]) for e in cfg.get("forbidden_markers", [])]

    container = None
    dnsmasq = None
    net_up = False
    try:
        _setup_network(cfg, tftproot)
        net_up = True
        dnsmasq = _start_dnsmasq(cfg, tftproot, workspace)
        container = _run_container(image, admin_password)
        log.info(f"Waiting for pixie /healthz on {seed_base}")
        if not _wait_until(lambda: _http_ready(seed_base), HEALTHZ_TIMEOUT, "pixie /healthz"):
            log.error("pixie container did not become healthy; logs:")
            _dump_container_logs()
            return errno.ETIMEDOUT

        # One heavy fetch: the pixie-live-env image + its arch netboot
        # bundle, then select it so every submode nbdboots it.
        if err := _seed_live_env_image(seed_base, admin_password, cfg):
            _dump_container_logs()
            return err

        firmware = str(cfg.get("client_firmware", "bios")).lower()
        if firmware == "uefi" and _find_ovmf() is None:
            log.warning("client_firmware=uefi but no OVMF found; falling back to BIOS")
            firmware = "bios"

        for name, bind_fn, verify_fn, marker_key in submodes:
            log.info(f"=== live-env submode: {name} ===")
            if err := bind_fn():
                log.error(f"submode {name}: bind failed rc={err}")
                _dump_container_logs()
                return err

            sub_log = client_log.with_name(f"client.{name}.serial.log")
            if sub_log.exists():
                sub_log.unlink()
            # Per-submode ``mode`` so _start_client_vm sizes the target
            # disk (flash needs FLASH_QCOW2_SIZE; the others 8G). Drop
            # the shared blank qcow2 first so each submode gets a fresh
            # disk at ITS size -- else flash inherits inventory's 8G.
            (workspace / "client-blank.qcow2").unlink(missing_ok=True)
            sub_cfg = {**cfg, "mode": name, "chain_markers": common + list(cfg.get(marker_key, []))}
            client = _start_client_vm(workspace, sub_cfg, sub_log, firmware)
            try:
                markers = _build_markers(sub_cfg)
                try:
                    seen = _wait_for_chain_markers(sub_log, markers, CHAIN_TIMEOUT_FLASH, forbidden)
                except ForbiddenMarkerSeen as exc:
                    log.error(f"submode {name} hit forbidden marker {exc.key!r} ({exc.needle!r})")
                    _dump_tail(sub_log, 200)
                    _dump_container_logs()
                    return errno.EPROTO
                missing = [k for k, ok in seen.items() if not ok]
                if missing:
                    log.error(f"submode {name}: missing markers: {', '.join(missing)}")
                    _dump_tail(sub_log.with_suffix(".qemu.log"), 60)
                    _dump_tail(sub_log, 200)
                    _dump_container_logs()
                    return errno.EPROTO
                if err := verify_fn():
                    _dump_container_logs()
                    return err
            finally:
                _terminate(client, f"client VM ({name})")
            log.info(f"=== live-env submode {name}: PASSED ===")

        log.info("live-env-modes chain test PASSED (inventory + tui + flash)")
        return 0
    finally:
        _stop_container(container)
        if dnsmasq is not None:
            _terminate(dnsmasq, "dnsmasq", sudo=True)
        if net_up:
            _teardown_network(cfg)


# ---------- network: host bridge + tap + dnsmasq ---------------------------


def _setup_network(cfg, tftproot: Path) -> None:
    bridge = cfg["bridge"]
    tap = cfg["tap_iface"]
    ip = cfg["server_pxe_ip"]
    user = _whoami()

    _teardown_network(cfg)  # idempotent: clear any leftovers from a prior run
    _sudo(["ip", "link", "add", bridge, "type", "bridge"])
    _sudo(["ip", "addr", "add", f"{ip}/24", "dev", bridge])
    _sudo(["ip", "link", "set", bridge, "up"])
    _sudo(["ip", "tuntap", "add", "dev", tap, "mode", "tap", "user", user])
    _sudo(["ip", "link", "set", tap, "master", bridge])
    _sudo(["ip", "link", "set", tap, "up"])

    # On a runner with docker installed, br_netfilter is loaded and the
    # FORWARD policy is DROP, so frames crossing a Linux bridge get
    # passed to iptables and the client's DHCP broadcast can be dropped.
    # Bypass iptables entirely on this synthetic test bridge.
    for k in (
        "net.bridge.bridge-nf-call-iptables=0",
        "net.bridge.bridge-nf-call-ip6tables=0",
        "net.bridge.bridge-nf-call-arptables=0",
    ):
        _sudo(["sysctl", "-w", k], check=False)

    tftproot.mkdir(parents=True, exist_ok=True)
    for nbp in ("undionly.kpxe", "ipxe.efi"):
        src = Path("/usr/lib/ipxe") / nbp
        if src.is_file():
            shutil.copy2(src, tftproot / nbp)
        else:
            log.warning(f"iPXE NBP not found: {src} (install the 'ipxe' package)")


def _teardown_network(cfg) -> None:
    bridge = cfg["bridge"]
    tap = cfg["tap_iface"]
    _sudo(["ip", "link", "set", tap, "down"], check=False)
    _sudo(["ip", "link", "del", tap], check=False)
    _sudo(["ip", "link", "set", bridge, "down"], check=False)
    _sudo(["ip", "link", "del", bridge], check=False)


def _start_dnsmasq(cfg, tftproot: Path, workspace: Path):
    """Test-side dnsmasq on the bridge: DHCP + TFTP, chainloading pixie's
    HTTP iPXE bootstrap. Pixie serves no DHCP; this is the synthetic
    segment's only DHCP source."""
    conf = workspace / "dnsmasq.conf"
    server_ip = cfg["server_pxe_ip"]
    # dnsmasq is launched as root (via sudo) but drops privileges after
    # binding its sockets. Its default drop target is ``nobody``/
    # ``dnsmasq``, which on a CI runner cannot traverse the 0750
    # ``/home/<user>`` to reach the workspace tftp-root. Pin the drop
    # target to the user who owns the workspace + tap.
    user = _whoami()
    conf.write_text(
        "# Test-only DHCP+TFTP for the synthetic PXE bridge (test\n"
        "# machinery, not part of pixie: production relies on the\n"
        "# operator's LAN DHCP).\n"
        "port=0\n"
        f"user={user}\n"
        "log-dhcp\n"
        f"interface={cfg['bridge']}\n"
        "bind-interfaces\n"
        "except-interface=lo\n"
        f"dhcp-range={cfg['dhcp_range_lo']},{cfg['dhcp_range_hi']},{cfg['pxe_netmask']},1h\n"
        "enable-tftp\n"
        f"tftp-root={tftproot}\n"
        "dhcp-match=set:bios,option:client-arch,0\n"
        "dhcp-match=set:efi,option:client-arch,7\n"
        "dhcp-match=set:efi,option:client-arch,9\n"
        "dhcp-userclass=set:ipxe,iPXE\n"
        "dhcp-boot=tag:!ipxe,tag:bios,undionly.kpxe\n"
        "dhcp-boot=tag:!ipxe,tag:efi,ipxe.efi\n"
        f"dhcp-boot=tag:ipxe,http://{server_ip}:{PIXIE_HTTP_PORT}/pxe-bootstrap.ipxe\n",
        encoding="utf-8",
    )
    log_path = workspace / "dnsmasq.log"
    proc = subprocess.Popen(
        [
            "sudo",
            "-n",
            "dnsmasq",
            "--keep-in-foreground",
            "--log-facility=-",
            f"--conf-file={conf}",
        ],
        stdin=subprocess.DEVNULL,
        stdout=open(log_path, "wb"),  # noqa: SIM115 - lives for the dnsmasq process
        stderr=subprocess.STDOUT,
    )
    return proc


def _whoami() -> str:
    import getpass

    return getpass.getuser()


# ---------- pixie container ------------------------------------------------


def _run_container(image: str, admin_password: str):
    """Run the pixie container detached on host networking with
    ``PIXIE_ADMIN_PASSWORD`` set. Host networking keeps ``/healthz``
    reachable via loopback while the client's PXE HTTP fetch hits the
    same process via the bridge IP."""
    subprocess.run(
        ["podman", "rm", "-f", CONTAINER_NAME],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    cmd = [
        "podman",
        "run",
        "-d",
        "--name",
        CONTAINER_NAME,
        "--network=host",
        "-e",
        f"PIXIE_ADMIN_PASSWORD={admin_password}",
        # Suppress pixie's in-container in.tftpd: the test's host-
        # side dnsmasq owns udp/69 on this bridge, and the container
        # is on --network=host so binding :69 inside would collide
        # (in.tftpd already exits rc=71 on the runner because
        # rootless podman can't bind privileged ports). The bootstrap
        # chain here doesn't need pixie's TFTP surface at all.
        "-e",
        "PIXIE_TFTP_ENABLED=0",
    ]
    cmd.append(image)
    subprocess.run(cmd, check=True, capture_output=True)
    return CONTAINER_NAME


def _stop_container(handle, *, name=None) -> None:
    target = handle or name
    if target is None:
        return
    subprocess.run(
        ["podman", "rm", "-f", target],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )


def _dump_container_logs() -> None:
    log.error(f"--- podman logs {CONTAINER_NAME} ---")
    res = subprocess.run(
        ["podman", "logs", "--tail", "200", CONTAINER_NAME],
        capture_output=True,
        text=True,
        check=False,
    )
    for line in (res.stdout + res.stderr).splitlines():
        log.error(line)


# ---------- client VM ------------------------------------------------------


_OVMF_PAIRS = (
    ("/usr/share/OVMF/OVMF_CODE_4M.fd", "/usr/share/OVMF/OVMF_VARS_4M.fd"),
    ("/usr/share/OVMF/OVMF_CODE.fd", "/usr/share/OVMF/OVMF_VARS.fd"),
    ("/usr/share/ovmf/OVMF_CODE.fd", "/usr/share/ovmf/OVMF_VARS.fd"),
)


def _find_ovmf():
    for code, vars_tpl in _OVMF_PAIRS:
        if Path(code).is_file() and Path(vars_tpl).is_file():
            return code, vars_tpl
    return None


def _start_client_vm(workspace: Path, cfg, log_path: Path, firmware: str = "bios"):
    blank_disk = workspace / "client-blank.qcow2"
    # ``mode=flash`` dds a real nosi image (~10 GiB uncompressed
    # sparsely written) onto this disk; the other modes never
    # populate more than a few KiB of the backing store. Size the
    # qcow2 large enough for the real image; qcow2 stays sparse so
    # the other tests pay no on-disk cost for the larger virtual
    # size. Growing an existing qcow2 mid-run needs qemu-img resize;
    # the leave-existing-alone branch below assumes the disk was
    # created at the right size or a fresh workspace.
    disk_size = FLASH_QCOW2_SIZE if str(cfg.get("mode", "")).lower() == "flash" else "8G"
    if not blank_disk.exists():
        subprocess.run(
            ["qemu-img", "create", "-f", "qcow2", str(blank_disk), disk_size],
            check=True,
            capture_output=True,
        )
    fw_args: list[str] = []
    if firmware == "uefi":
        ovmf = _find_ovmf()
        if ovmf is None:
            raise RuntimeError("client_firmware=uefi but no OVMF firmware found")
        code, vars_tpl = ovmf
        vars_copy = workspace / "client-ovmf-vars.fd"
        shutil.copy(vars_tpl, vars_copy)
        fw_args = [
            "-drive",
            f"if=pflash,format=raw,unit=0,readonly=on,file={code}",
            "-drive",
            f"if=pflash,format=raw,unit=1,file={vars_copy}",
        ]
    cmd = [
        "qemu-system-x86_64",
        "-enable-kvm",
        "-cpu",
        "host",
        *fw_args,
        "-smp",
        "1",
        "-m",
        # Sized for the pixie live env's own footprint. In inventory
        # mode Debian live-boot's do_httpmount downloads the whole
        # squashfs into a ramfs before mounting, and our netboot-pc
        # bake weighs ~750 MiB. 1 GiB left wget OOM-killed mid-fetch
        # on the runner (kernel panic at ~8.6 s); 4 GiB carries the
        # ramfs + kernel + tmpfs headroom + running processes with
        # room to spare. Ramboot + bootstrap modes fit in less but
        # the shared driver runs one config, so pick the ceiling.
        "4G",
        "-drive",
        f"file={blank_disk},if=none,id=flashdrive,format=qcow2",
        "-device",
        "virtio-blk-pci,drive=flashdrive,serial=PIXIETEST",
        "-nographic",
        # COM1 (ttyS0) for chain markers, COM2 (ttyS1) to null so the
        # kernel-side 8250 driver's view of both ports is deterministic
        # regardless of which the PXE templates prefer.
        "-serial",
        f"file:{log_path}",
        "-serial",
        "null",
        "-boot",
        "n",
        "-netdev",
        f"tap,id=pxe,ifname={cfg['tap_iface']},script=no,downscript=no",
        "-device",
        f"virtio-net,netdev=pxe,mac={cfg['client_mac']},bootindex=1",
    ]
    # Capture QEMU's stdout+stderr so a startup failure (missing
    # /dev/kvm access, tap open EBUSY, invalid firmware path, ...)
    # leaves a diagnosable trail. DEVNULL here has burned us once
    # already: the client silently failed to spawn on the runner and
    # every marker was "missing" without any actionable log.
    qemu_log = log_path.with_suffix(".qemu.log")
    return subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=open(qemu_log, "wb"),
        stderr=subprocess.STDOUT,
    )


# ---------- markers + small utils ------------------------------------------


def _build_markers(cfg):
    """Every ``[test.pxe.chain_markers]`` entry is (key, substring)
    matched against the client serial log AND pixie's container
    logs (so a server-side hit still counts when the client-side
    console doesn't spell the fetch out). The per-MAC ``/pxe/<mac>``
    fetch marker is added automatically.

    iPXE emits colon-form MACs in its console output
    (``http://.../pxe/52:54:00:11:22:33``); uvicorn logs the URL
    percent-encoded (``52%3A54%3A00%3A11%3A22%3A33``). To match
    both without a special case, key on the colon-form MAC (which
    contains no delimiters the encoder rewrites -- ``52:54:...``
    literally in the serial log) OR its percent-encoded twin
    (``52%3A54%3A...``) via the ``/pxe/52`` prefix + first octet;
    both hits are strictly under ``/pxe/`` so no bootstrap-side
    collision."""
    out = [(entry["key"], entry["needle"]) for entry in cfg.get("chain_markers", [])]
    mac_colon = cfg["client_mac"].lower()
    first_octet = mac_colon.split(":", 1)[0]
    # ``/pxe/<mac[0:2]>`` is a stable substring that appears in both
    # iPXE's console output and uvicorn's access log; ``/pxe-bootstrap
    # .ipxe`` (the earlier marker) starts with ``/pxe-`` not ``/pxe/``
    # so there's no ambiguity.
    out.append(("ipxe-fetch-permac", f"/pxe/{first_octet}"))
    return out


def _wait_for_chain_markers(log_path: Path, markers, timeout: int, forbidden=None):
    """Poll the client serial log + pixie's container logs for the
    positive markers, checking the same buffers for any ``forbidden``
    substrings each round. A forbidden hit shortcuts the wait with
    ``ForbiddenMarkerSeen`` so the caller fails the test loud instead
    of timing out looking for a positive marker that would never
    arrive (the DNS / sshd / emergency-shell regressions come with
    highly recognisable serial output and belong in this list rather
    than in the reactive "check what's missing" branch)."""
    seen = {key: False for key, _ in markers}
    forbidden = forbidden or []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not all(seen.values()):
        body = ""
        if log_path.exists():
            body = log_path.read_text(encoding="utf-8", errors="replace")
            for key, needle in markers:
                if not seen[key] and needle in body:
                    log.info(f"  + {key}: matched {needle!r}")
                    seen[key] = True
        cont = _container_log_snapshot()
        for key, needle in markers:
            if not seen[key] and needle in cont:
                log.info(f"  + {key}: matched {needle!r} in container logs")
                seen[key] = True
        for key, needle in forbidden:
            if needle in body or needle in cont:
                raise ForbiddenMarkerSeen(key, needle)
        if all(seen.values()):
            break
        time.sleep(2)
    return seen


class ForbiddenMarkerSeen(RuntimeError):
    """A ``[[test.pxe.forbidden_markers]]`` entry was observed on the
    client serial log or in pixie's container logs. Raised by the
    marker-polling loop so the caller can log the exact key + needle
    that fired and fail with a distinct error code."""

    def __init__(self, key: str, needle: str) -> None:
        super().__init__(f"forbidden marker {key!r} matched {needle!r}")
        self.key = key
        self.needle = needle


def _container_log_snapshot() -> str:
    res = subprocess.run(
        ["podman", "logs", "--tail", "500", CONTAINER_NAME],
        capture_output=True,
        text=True,
        check=False,
    )
    return res.stdout + res.stderr


def _wait_until(predicate, timeout: int, what: str) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(2)
    log.error(f"timed out after {timeout:.0f}s waiting for: {what}")
    return False


def _http_ready(base: str) -> bool:
    try:
        with urllib.request.urlopen(f"{base}/healthz", timeout=2):
            return True
    except (urllib.error.URLError, OSError):
        return False


def _dump_tail(path: Path, lines: int) -> None:
    if not path.is_file():
        log.error(f"{path}: file does not exist")
        return
    body = path.read_text(encoding="utf-8", errors="replace")
    log.error(f"--- last {lines} lines of {path} ---")
    for line in body.splitlines()[-lines:]:
        log.error(line)


def _sudo(cmd, check: bool = True):
    return subprocess.run(["sudo", "-n", *cmd], check=check, capture_output=True, text=True)


def _terminate(proc, what: str, sudo: bool = False) -> None:
    log.info(f"Terminating {what} (pid={proc.pid})")
    if sudo:
        subprocess.run(["sudo", "-n", "kill", str(proc.pid)], check=False)
    else:
        proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


def _seed_nbdboot_and_bind(seed_base: str, admin_password: str, cfg) -> int:
    """Import the real nosi catalog, trigger fetch on the paired
    disk-image + netboot-bundle entries, wait for both content_sha256
    values, then PUT /machines/<mac> with boot_mode=nbdboot-ephemeral bound to
    the disk sha. Returns 0 on success, an errno on any failure
    (already logged).

    The disk-image entry's ``netboot_src`` is set by
    ``parse_catalog_toml`` at import time via the two-pass netboot_ref
    (name) -> src (URL) resolution -- pixie.s nbdboot render then
    resolves the sibling bundle by that URL without the test doing
    anything special. On real hardware this is exactly the operator's
    flow: import catalog, Download bundle + disk, bind nbdboot."""
    catalog_url = str(cfg.get("nosi_catalog_url", NOSI_CATALOG_URL))
    disk_entry = str(cfg.get("nosi_nbdboot_disk_entry_name", NOSI_NBDBOOT_DISK_ENTRY_NAME))
    bundle_entry = str(cfg.get("nosi_nbdboot_bundle_entry_name", NOSI_NBDBOOT_BUNDLE_ENTRY_NAME))
    mac = cfg["client_mac"]

    try:
        cookie = _login(seed_base, admin_password)
    except Exception as exc:
        log.error(f"login failed: {exc}")
        return errno.EACCES

    if err := _import_catalog(seed_base, cookie, catalog_url):
        return err
    for name in (disk_entry, bundle_entry):
        if not _catalog_has_entry(seed_base, name):
            log.error(
                f"catalog import from {catalog_url!r} did not surface expected entry "
                f"{name!r}; nosi published entry names for tag "
                f"{NOSI_FLASH_TAG!r} may have drifted from what this test expects."
            )
            return errno.ENOENT

    # Fetch the netboot bundle first so pixie has the artifact
    # directory before the nbdboot renderer needs it, then the disk
    # image (the slow leg -- ~2.6 GiB oras pull + img.gz decompress
    # to blob).
    if err := _fetch_entry(seed_base, cookie, bundle_entry):
        return err
    if err := _fetch_entry(seed_base, cookie, disk_entry):
        return err

    log.info(
        f"Waiting up to {FETCH_TIMEOUT_ORAS}s for pixie to pull "
        f"the nosi bundle + disk image from ghcr.io"
    )
    try:
        bundle_sha = _wait_content_sha(seed_base, bundle_entry, timeout=FETCH_TIMEOUT_ORAS)
        disk_sha = _wait_content_sha(seed_base, disk_entry, timeout=FETCH_TIMEOUT_ORAS)
    except TimeoutError as exc:
        log.error(str(exc))
        return errno.ETIMEDOUT

    log.info(f"Bundle sha={bundle_sha[:12]}...; disk sha={disk_sha[:12]}...")
    try:
        _bind_machine(seed_base, cookie, mac, disk_sha)
    except Exception as exc:
        log.error(f"machine bind failed: {exc}")
        return errno.EPROTO
    log.info(f"Machine {mac} bound to boot_mode=nbdboot-ephemeral (real nosi disk + bundle)")
    return 0


def _set_live_env_image_sha(seed_base: str, cookie: str, sha: str) -> int:
    """POST /ui/live-env/image/edit to select the live-env disk image
    the pixie-* boot modes nbdboot. Returns 0 or an errno."""
    body = urllib.parse.urlencode({"live_env_image_sha": sha}).encode("utf-8")
    req = urllib.request.Request(
        f"{seed_base}/ui/live-env/image/edit",
        data=body,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded", "Cookie": cookie},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status not in (200, 303):
                log.error(f"POST /ui/live-env/image/edit -> {resp.status}")
                return errno.EPROTO
    except urllib.error.HTTPError as exc:
        log.error(f"POST /ui/live-env/image/edit: HTTP {exc.code}")
        return errno.EPROTO
    log.info(f"live_env.image_sha set to {sha[:12]}...")
    return 0


class _QuietFileHandler(SimpleHTTPRequestHandler):
    """Serves one directory without a stderr line per request."""

    def log_message(self, *args) -> None:
        del args


def _serve_dir(directory: Path) -> ThreadingHTTPServer:
    """Serve ``directory`` over HTTP on an ephemeral 127.0.0.1 port from
    a daemon thread. The pixie container runs with ``--network=host``,
    so its fetcher reaches this server at the same address. The server
    ignores ``Range``."""
    handler = functools.partial(_QuietFileHandler, directory=str(directory))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _local_live_env_image(image_dir: str) -> tuple[Path, str]:
    """Return the directory holding ``LIVE_ENV_IMAGE_FILE`` and the raw
    image sha from its ``LIVE_ENV_CONTENT_SHA_FILE`` sidecar. Raises
    ``FileNotFoundError`` when either file is missing and ``ValueError``
    when the sidecar does not hold a sha256."""
    directory = Path(image_dir).expanduser()
    for name in (LIVE_ENV_IMAGE_FILE, LIVE_ENV_CONTENT_SHA_FILE):
        if not (directory / name).is_file():
            raise FileNotFoundError(f"{directory / name} does not exist")
    sha = (directory / LIVE_ENV_CONTENT_SHA_FILE).read_text(encoding="utf-8").strip()
    if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
        raise ValueError(
            f"{directory / LIVE_ENV_CONTENT_SHA_FILE} holds {sha[:80]!r}, not a sha256"
        )
    return directory, sha


def _replace_entry_src(seed_base: str, cookie: str, name: str, src: str) -> int:
    """Delete catalog entry ``name`` and add it again with ``src``,
    keeping its format, arch, description and netboot_src. Returns 0
    or an errno (logged)."""
    try:
        with urllib.request.urlopen(f"{seed_base}/catalog", timeout=10) as resp:
            entries = json.loads(resp.read()).get("entries", [])
    except (urllib.error.URLError, OSError, ValueError) as exc:
        log.error(f"GET /catalog: {exc}")
        return errno.EPROTO
    old = next((e for e in entries if e.get("name") == name), None)
    if old is None:
        log.error(f"catalog has no entry {name!r} to repoint at {src}")
        return errno.ENOENT
    keep = ("name", "format", "arch", "description", "netboot_src")
    body = {key: old.get(key, "") for key in keep}
    body["src"] = src
    requests = (
        ("DELETE", f"/catalog/entries?name={urllib.parse.quote(name, safe='')}", None, 204),
        ("POST", "/catalog/entries", json.dumps(body).encode("utf-8"), 201),
    )
    for method, path, data, expected in requests:
        req = urllib.request.Request(
            f"{seed_base}{path}",
            data=data,
            method=method,
            headers={"Content-Type": "application/json", "Cookie": cookie},
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                if resp.status != expected:
                    log.error(f"{method} {path} returned {resp.status}")
                    return errno.EPROTO
        except urllib.error.HTTPError as exc:
            log.error(f"{method} {path}: HTTP {exc.code}")
            return errno.EPROTO
    log.info(f"catalog entry {name!r} now has src {src}")
    return 0


def _seed_live_env_image(seed_base: str, admin_password: str, cfg) -> int:
    """Fetch the seeded pixie-live-env disk image + its arch-headless
    netboot bundle, wait for their content shas, then set
    ``live_env.image_sha`` so the pixie-inventory / -tui / -flash-* boot
    modes nbdboot this image. Returns 0 or an errno (logged).

    With ``live_env_image_dir`` set, the image entry's src is replaced
    by a local HTTP URL for the image built into that directory, and the
    fetched content sha must equal the build's sidecar. Without it, the
    entry keeps the latest release asset as its src. Run ONCE for the
    consolidated chain; the per-submode bind/verify reuse the same
    booted image. The machine bind is left to the submode."""
    image_entry = str(cfg.get("live_env_image_entry", PIXIE_LIVE_ENV_IMAGE_ENTRY))
    bundle_entry = str(cfg.get("live_env_bundle_entry", PIXIE_LIVE_ENV_BUNDLE_ENTRY))
    image_dir = str(cfg.get("live_env_image_dir", "")).strip()

    built_sha = ""
    server: ThreadingHTTPServer | None = None
    if image_dir:
        try:
            directory, built_sha = _local_live_env_image(image_dir)
        except (OSError, ValueError) as exc:
            log.error(
                f"live_env_image_dir: {exc}; run `make live-env-image`, or set "
                'live_env_image_dir = "" to boot the latest release\'s image'
            )
            return errno.ENOENT
        mtime = time.strftime(
            "%Y-%m-%d %H:%M:%S",
            time.localtime((directory / LIVE_ENV_IMAGE_FILE).stat().st_mtime),
        )
        log.info(f"Booting {directory / LIVE_ENV_IMAGE_FILE} (mtime {mtime}), sha {built_sha}")
    else:
        log.warning(
            "[test.pxe] live_env_image_dir is unset: booting the latest pixie "
            "release's pixie-live-env image, not one built from this checkout"
        )

    try:
        cookie = _login(seed_base, admin_password)
    except Exception as exc:
        log.error(f"login failed: {exc}")
        return errno.EACCES

    for name in (image_entry, bundle_entry):
        if not _catalog_has_entry(seed_base, name):
            log.error(
                f"seeded catalog is missing {name!r} -- PIXIE_SEED_CATALOG off, "
                "or the bundled catalog's entry names drifted from this test."
            )
            return errno.ENOENT

    try:
        if built_sha:
            server = _serve_dir(directory)
            src = f"http://127.0.0.1:{server.server_address[1]}/{LIVE_ENV_IMAGE_FILE}"
            if err := _replace_entry_src(seed_base, cookie, image_entry, src):
                return err
        if err := _fetch_entry(seed_base, cookie, bundle_entry):
            return err
        if err := _fetch_entry(seed_base, cookie, image_entry):
            return err

        log.info(
            f"Waiting up to {FETCH_TIMEOUT_ORAS}s for the pixie-live-env image "
            "+ arch netboot bundle (oras) to fetch"
        )
        try:
            _wait_content_sha(seed_base, bundle_entry, timeout=FETCH_TIMEOUT_ORAS)
            image_sha = _wait_content_sha(seed_base, image_entry, timeout=FETCH_TIMEOUT_ORAS)
        except TimeoutError as exc:
            log.error(str(exc))
            return errno.ETIMEDOUT
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()

    if built_sha and image_sha != built_sha:
        log.error(
            f"{image_entry!r} fetched with content sha {image_sha}, but the "
            f"build's {LIVE_ENV_CONTENT_SHA_FILE} holds {built_sha}"
        )
        return errno.EPROTO
    return _set_live_env_image_sha(seed_base, cookie, image_sha)


def _login(base: str, password: str) -> str:
    """POST /ui/login, capture the pixie-token Set-Cookie off the 303
    redirect. urllib follows redirects and drops Set-Cookie by
    default; intercept the 303 to grab it."""

    class _CaptureRedirect(urllib.request.HTTPRedirectHandler):
        def http_error_303(self, req, fp, code, msg, headers):  # type: ignore[override]
            raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)

    body = f"password={password}".encode()
    req = urllib.request.Request(
        f"{base}/ui/login",
        data=body,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    opener = urllib.request.build_opener(_CaptureRedirect())
    try:
        opener.open(req, timeout=10)
    except urllib.error.HTTPError as exc:
        for raw in exc.headers.get_all("Set-Cookie") or []:
            head = raw.split(";", 1)[0].strip()
            if head.startswith("pixie-token="):
                return head
    raise RuntimeError("no pixie-token cookie in login response")


def _wait_content_sha(base: str, name: str, timeout: float = FETCH_TIMEOUT) -> str:
    """Poll ``GET /catalog`` until ``name`` has a populated
    ``content_sha256``. Raises ``TimeoutError`` on fetch failure or
    deadline miss."""
    deadline = time.monotonic() + timeout
    last_state = "?"
    while time.monotonic() < deadline:
        req = urllib.request.Request(f"{base}/catalog")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                entries = json.loads(resp.read()).get("entries", [])
        except (urllib.error.URLError, OSError):
            time.sleep(1.0)
            continue
        for entry in entries:
            if entry.get("name") != name:
                continue
            state = entry.get("fetch_state") or "?"
            last_state = state
            if state == "error":
                err = entry.get("fetch_error") or "unknown"
                raise TimeoutError(f"fetch failed for {name!r}: {err}")
            sha = entry.get("content_sha256")
            if sha:
                return str(sha)
        time.sleep(1.0)
    raise TimeoutError(
        f"fetch never populated content_sha256 for {name!r} within {timeout}s "
        f"(last state: {last_state})"
    )


_INVENTORY_TIMEOUT_S = 120


def _verify_server_inventory(base: str, mac: str) -> int:
    """After the client boots into the pixie live env and
    ``pixie-on-tty1.service`` runs the real pixie CLI, its
    ``_auto_post_inventory`` background thread POSTs an inventory
    blob to ``/pxe/<mac>/inventory``. That happens some seconds
    after ``systemd`` finishes early boot (Rich imports + cmdline
    parse + wizard startup can take 1-5s on a warm VM), so poll
    for a bounded window rather than one-shot the GET.

    The blob's shape comes from ``pixie.disks.list_disks()`` +
    ``pixie.tui._app.collect_lshw()``. The only field the test
    can be sure exists in a QEMU-virt boot is ``disks`` with at
    least one entry (``/dev/nbd0``); assert on that + that lshw
    is present-or-null (empty on runners without lshw)."""
    url = f"{base}/machines/{mac}/inventory"
    log.info(f"Polling server-side inventory: GET {url}")
    deadline = time.monotonic() + _INVENTORY_TIMEOUT_S
    last_err: str | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                body = json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            last_err = f"HTTP {exc.code}: {exc.reason}"
            if exc.code != 404:
                log.error(f"GET {url} -> {last_err}")
                return errno.EPROTO
            time.sleep(3.0)
            continue
        except (urllib.error.URLError, OSError) as exc:
            last_err = f"transport: {exc}"
            time.sleep(3.0)
            continue

        inv = body.get("inventory") or {}
        disks = inv.get("disks") or []
        if not disks:
            last_err = "inventory has empty disks list"
            time.sleep(3.0)
            continue
        log.info(
            f"Server-side inventory ok: mac={body.get('mac')} "
            f"disks_count={len(disks)} has_lshw={inv.get('lshw') is not None}"
        )
        return 0

    log.error(f"inventory did not arrive within {_INVENTORY_TIMEOUT_S}s (last: {last_err})")
    return errno.ETIMEDOUT


def _bind_machine(base: str, cookie: str, mac: str, image_sha: str) -> None:
    body = {"boot_mode": "nbdboot-ephemeral", "image_content_sha256": image_sha}
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        f"{base}/machines/{mac}",
        data=data,
        method="PUT",
        headers={"Content-Type": "application/json", "Cookie": cookie},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        if resp.status != 200:
            raise RuntimeError(f"PUT /machines/{mac} returned {resp.status}")


def _bind_inventory(seed_base: str, admin_password: str, cfg) -> int:
    """Login + PUT /machines/<mac> with boot_mode=pixie-inventory.
    Distinct from ``_bind_machine`` because inventory needs no catalog
    seed and no image_content_sha256 -- pixie's PXE renderer resolves
    the live-env chain from the operator-staged live-env dir alone.
    Returns 0 on success, an errno on any failure (already logged)."""
    try:
        cookie = _login(seed_base, admin_password)
    except Exception as exc:
        log.error(f"login failed: {exc}")
        return errno.EACCES

    body = {"boot_mode": "pixie-inventory"}
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        f"{seed_base}/machines/{cfg['client_mac']}",
        data=data,
        method="PUT",
        headers={"Content-Type": "application/json", "Cookie": cookie},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status != 200:
                log.error(f"PUT /machines/{cfg['client_mac']} returned {resp.status}")
                return errno.EPROTO
    except urllib.error.HTTPError as exc:
        log.error(f"PUT /machines/{cfg['client_mac']}: HTTP {exc.code}")
        return errno.EPROTO
    log.info(f"Machine {cfg['client_mac']} bound to boot_mode=pixie-inventory")
    return 0


# ---------- flash mode: seed synthetic image + bind pixie-flash-once -------


def _import_catalog(seed_base: str, cookie: str, catalog_url: str) -> int:
    """Drive pixie's ``POST /ui/catalog/import`` with the real nosi
    catalog URL. This hits pixie's own import path (httpx fetch,
    parse_catalog_toml, upsert every entry) rather than the test
    hand-authoring a single POST /catalog/entries -- so a nosi
    schema break OR a change to pixie's parser is caught by CI, not
    silently masked.

    Returns 0 on success; errno.EPROTO if the form POST is rejected;
    errno.ENOENT if the import redirect suggests a validation error
    (empty entry list, unreachable URL). ``/ui/catalog/import``
    always redirects to /ui/catalog on both success and failure, so
    verify the outcome by GETting /catalog next."""
    body = urllib.parse.urlencode({"url": catalog_url}).encode("utf-8")
    req = urllib.request.Request(
        f"{seed_base}/ui/catalog/import",
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Cookie": cookie,
        },
    )
    log.info(f"POST /ui/catalog/import url={catalog_url!r}")
    # urllib follows the 303-See-Other redirect back to /ui/catalog
    # which returns 200 (HTML); we do not care about the body -- the
    # subsequent _catalog_has_entry check validates the store side.
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            if resp.status not in (200, 303):
                log.error(f"POST /ui/catalog/import returned {resp.status}")
                return errno.EPROTO
    except urllib.error.HTTPError as exc:
        log.error(f"POST /ui/catalog/import: HTTP {exc.code}")
        return errno.EPROTO
    return 0


def _catalog_has_entry(seed_base: str, entry_name: str) -> bool:
    """GET /catalog + return True iff an entry with the given name
    is present. Used after ``/ui/catalog/import`` to prove the
    import actually populated the store."""
    try:
        with urllib.request.urlopen(f"{seed_base}/catalog", timeout=5) as resp:
            entries = json.loads(resp.read()).get("entries", [])
    except (urllib.error.URLError, OSError):
        return False
    return any(e.get("name") == entry_name for e in entries)


def _fetch_entry(seed_base: str, cookie: str, entry_name: str) -> int:
    """POST /catalog/entries/<name>/fetch to trigger pixie's fetch
    pipeline on a specific already-imported entry. Path-encodes the
    name so spaces + parens in nosi's ``nosi debian-13-headless
    (x86_64, TAG)``-style names survive."""
    encoded = urllib.parse.quote(entry_name, safe="")
    req = urllib.request.Request(
        f"{seed_base}/catalog/entries/{encoded}/fetch",
        data=b"",
        method="POST",
        headers={"Content-Type": "application/json", "Cookie": cookie},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status != 202:
                log.error(f"POST /catalog/entries/{entry_name}/fetch returned {resp.status}")
                return errno.EPROTO
    except urllib.error.HTTPError as exc:
        log.error(f"POST /catalog/entries/{entry_name}/fetch: HTTP {exc.code}")
        return errno.EPROTO
    log.info(f"Fetch triggered for {entry_name!r}")
    return 0


def _post_flash_inventory(seed_base: str, mac: str, disk_serial: str) -> int:
    """The pixie-flash bind refuses unless the machine already has an
    inventory entry naming ``disk_serial``. Live-env clients POST that
    themselves on first boot; here we seed it directly via the open
    ``POST /pxe/<mac>/inventory`` endpoint so the bind PUT that
    follows passes the ``target_disk_serial in inventory`` check. This
    row will be overwritten by the real live-env POST later, so the
    seeded disks list is purely a pre-bind formality."""
    body = json.dumps(
        {"disks": [{"path": "/dev/sda", "serial": disk_serial}], "lshw": None}
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{seed_base}/pxe/{mac}/inventory",
        data=body,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status != 204:
                log.error(f"POST /pxe/{mac}/inventory returned {resp.status}")
                return errno.EPROTO
    except urllib.error.HTTPError as exc:
        log.error(f"POST /pxe/{mac}/inventory: HTTP {exc.code}")
        return errno.EPROTO
    return 0


_FLASH_BOOT_MODES = ("pixie-flash-once", "pixie-flash-always")


def _seed_flash_and_bind(seed_base: str, admin_password: str, cfg) -> int:
    """Login, POST + fetch the real nosi flash image, wait for its
    content_sha256, seed a matching inventory disk on the machine,
    then PUT /machines/<mac> with the configured flash boot_mode +
    image_content_sha256 + target_disk_serial. Returns 0 on success,
    an errno on any failure (already logged). ``flash_boot_mode`` in
    the config defaults to ``pixie-flash-once``; the always variant
    exercises the same wire but the post-chain assertion in
    ``_verify_flash_effects`` inverts (mode must NOT flip).

    The catalog entry's ``src`` is the pinned nosi oras ref
    (``NOSI_FLASH_IMAGE``); pixie's own fetcher pulls it from
    ghcr.io through the oras client. Fetch is the slow leg (~2.6
    GiB compressed) -- allow ``FETCH_TIMEOUT_ORAS`` for it rather
    than the short local-http budget the nbdboot/tui modes use."""
    catalog_url = str(cfg.get("nosi_catalog_url", NOSI_CATALOG_URL))
    entry_name = str(cfg.get("nosi_flash_entry_name", NOSI_FLASH_ENTRY_NAME))
    mac = cfg["client_mac"]
    disk_serial = str(cfg.get("target_disk_serial", FLASH_TARGET_SERIAL))
    boot_mode = str(cfg.get("flash_boot_mode", "pixie-flash-once"))
    if boot_mode not in _FLASH_BOOT_MODES:
        log.error(
            f"unknown [test.pxe] flash_boot_mode={boot_mode!r}; expected one of {_FLASH_BOOT_MODES}"
        )
        return errno.EINVAL

    try:
        cookie = _login(seed_base, admin_password)
    except Exception as exc:
        log.error(f"login failed: {exc}")
        return errno.EACCES

    if err := _import_catalog(seed_base, cookie, catalog_url):
        return err
    if not _catalog_has_entry(seed_base, entry_name):
        log.error(
            f"catalog import from {catalog_url!r} did not surface expected entry "
            f"{entry_name!r}; nosi published entry names for tag {NOSI_FLASH_TAG!r} "
            "may have drifted from what this test expects."
        )
        return errno.ENOENT
    if err := _fetch_entry(seed_base, cookie, entry_name):
        return err

    log.info(
        f"Waiting up to {FETCH_TIMEOUT_ORAS}s for pixie to pull "
        f"{entry_name!r} from ghcr.io (real nosi image, ~2.6 GiB compressed)"
    )
    try:
        image_sha = _wait_content_sha(seed_base, entry_name, timeout=FETCH_TIMEOUT_ORAS)
    except TimeoutError as exc:
        log.error(str(exc))
        return errno.ETIMEDOUT

    log.info(f"Flash-target sha={image_sha[:12]}... (real nosi pull complete)")

    if err := _post_flash_inventory(seed_base, mac, disk_serial):
        return err

    body = {
        "boot_mode": boot_mode,
        "image_content_sha256": image_sha,
        "target_disk_serial": disk_serial,
    }
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        f"{seed_base}/machines/{mac}",
        data=data,
        method="PUT",
        headers={"Content-Type": "application/json", "Cookie": cookie},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status != 200:
                log.error(f"PUT /machines/{mac} returned {resp.status}")
                return errno.EPROTO
    except urllib.error.HTTPError as exc:
        # 422 here means the bind guard rejected -- the most likely
        # cause is that the inventory seed step above did not stick
        # (row create race). Print the body so the operator can see
        # which validator fired.
        log.error(
            f"PUT /machines/{mac}: HTTP {exc.code}: "
            f"{exc.read().decode('utf-8', errors='replace')!r}"
        )
        return errno.EPROTO
    log.info(
        f"Machine {mac} bound to boot_mode={boot_mode} "
        f"(image_sha={image_sha[:12]}..., target_disk_serial={disk_serial})"
    )
    return 0


_FLASH_EFFECT_TIMEOUT_S = 180


def _verify_flash_effects(seed_base: str, cfg, workspace: Path) -> int:
    """After the live env's pixie CLI runs ``_run_auto``, it dds the
    image onto the target disk (matched by serial), then POSTs
    ``/pxe/<mac>/status`` with status=done. The status handler RECORDS
    the flash (``flashed_at`` + ``flashed_image_sha256``) WITHOUT
    changing boot_mode -- the renderer serves an exit plan on the next
    PXE because the flash was recorded, so pixie-flash-once still
    flashes exactly once. Assertions:

    1. For ``pixie-flash-once``: poll ``GET /machines/<mac>`` until
       ``flashed_at`` is set -- proves the /done POST landed -- and
       assert boot_mode STAYS pixie-flash-once (the one-shot must not
       flip the mode).
       For ``pixie-flash-always``: sleep long enough that any change
       WOULD have shown up, then GET once and assert boot_mode still
       reads ``pixie-flash-always``. Same /done POST fires from the
       CLI; this side of the wire is what differs.
    2. Read the QEMU-side qcow2 blank disk raw and grep for the
       flash marker -- proves the CLI actually wrote the image (not
       just POSTed done and reboot-panicked). qemu-img convert to a
       throwaway raw file avoids parsing qcow2 by hand.

    Returns 0 on success, an errno on any failure (already logged)."""
    mac = cfg["client_mac"]
    boot_mode = str(cfg.get("flash_boot_mode", "pixie-flash-once"))
    url = f"{seed_base}/machines/{mac}"
    if boot_mode == "pixie-flash-once":
        log.info(f"Polling for pixie-flash-once flash record (flashed_at set): GET {url}")
        deadline = time.monotonic() + _FLASH_EFFECT_TIMEOUT_S
        last: str | None = None
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(url, timeout=5) as resp:
                    body = json.loads(resp.read())
            except (urllib.error.URLError, OSError) as exc:
                last = f"transport: {exc}"
                time.sleep(3.0)
                continue
            if body.get("flashed_at"):
                observed_mode = body.get("boot_mode")
                if observed_mode != "pixie-flash-once":
                    log.error(
                        f"pixie-flash-once must NOT flip on /done; observed "
                        f"boot_mode={observed_mode!r}. The one-shot is renderer-gated, "
                        "not a mode mutation -- server-side regressed."
                    )
                    return errno.EPROTO
                log.info(
                    "flashed_at recorded and boot_mode stays pixie-flash-once "
                    "(post-flash /done landed)"
                )
                break
            last = body.get("boot_mode")
            time.sleep(3.0)
        else:
            log.error(
                f"flashed_at not recorded within {_FLASH_EFFECT_TIMEOUT_S}s "
                f"(last boot_mode: {last!r}); live-env flash pipeline never POSTed /done"
            )
            return errno.ETIMEDOUT
    else:
        # pixie-flash-always: sleep past the point a once-mode flip
        # would have committed (single GET_TIMEOUT worth is enough --
        # the CLI POSTs /done well before that), then assert the mode
        # is unchanged. Using the same 15s window twice would be
        # cheaper but leaves a race where a slow /done arrives after
        # the check; 30s covers real jitter without inflating wall
        # clock.
        settle_s = 30
        log.info(
            f"pixie-flash-always: sleeping {settle_s}s past /done and "
            f"asserting mode stays put: GET {url}"
        )
        time.sleep(settle_s)
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                body = json.loads(resp.read())
        except (urllib.error.URLError, OSError) as exc:
            log.error(f"GET {url} failed: {exc}")
            return errno.EPROTO
        observed = body.get("boot_mode")
        if observed != "pixie-flash-always":
            log.error(
                f"pixie-flash-always must not flip on /done; observed "
                f"boot_mode={observed!r} after {settle_s}s. Server-side flip "
                "logic regressed."
            )
            return errno.EPROTO
        log.info("pixie-flash-always survived /done (mode unchanged as required)")

    # ``client-blank.qcow2`` is the qcow2 the client wrote through;
    # convert to raw so we can seek(0) + read the first bytes without
    # depending on a qcow2 parser. qemu-img is on the runner already
    # (we used it to create the disk). ``-U`` bypasses the shared-
    # write lock QEMU still holds on the qcow2 -- the client VM is
    # tore down in the outer ``finally``, not here, so at this point
    # the file is still in use. Read-only convert is safe with -U;
    # the qcow2 metadata is stable enough to read the leading raw
    # sectors even while the guest keeps running.
    blank_qcow = workspace / "client-blank.qcow2"
    log.info(f"Reading first sector of {blank_qcow} for disk-signature check")
    # ``qemu-img info`` isn't enough (it inspects qcow2 metadata, not
    # guest content). Read the first LBA through ``qemu-img dd``
    # bs=512 count=1 to pull the guest-visible sector 0 without a
    # full-disk convert (which on a 12 GiB qcow2 with real image
    # data is minutes of I/O when we only care about 512 bytes).
    # ``-U`` bypasses the shared-write lock QEMU still holds on the
    # qcow2 -- the client VM is torn down in the outer ``finally``,
    # not here, so the file is still in use.
    sector0 = workspace / "client-blank.sector0"
    dd = subprocess.run(
        [
            "qemu-img",
            "dd",
            "-U",
            "-f",
            "qcow2",
            "-O",
            "raw",
            f"if={blank_qcow}",
            f"of={sector0}",
            "bs=512",
            "count=1",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if dd.returncode != 0:
        log.error(f"qemu-img dd failed: {dd.stderr.strip()}")
        return errno.EIO
    try:
        with open(sector0, "rb") as fh:
            first_sector = fh.read(512)
    except OSError as exc:
        log.error(f"reading sector 0 failed: {exc}")
        return errno.EIO
    finally:
        sector0.unlink(missing_ok=True)
    if len(first_sector) < 512:
        log.error(
            f"sector 0 short read: got {len(first_sector)} bytes; "
            "flash pipeline never touched the disk"
        )
        return errno.EPROTO
    # Real disk images end sector 0 with the 0x55 0xAA boot signature
    # (both MBR and hybrid-MBR-with-GPT layouts carry it -- the GPT
    # header starts at LBA 1 but the protective-MBR at LBA 0 keeps
    # the signature). A blank qcow2 reads back all zeros; missing
    # signature means the CLI reported flash-complete but the dd
    # never landed.
    if first_sector[510:512] != b"\x55\xaa":
        # Not a MBR/GPT? Could be an OS raw partition-table-less
        # image; dump the first 16 bytes to make the failure
        # actionable rather than "no signature, no idea".
        head = first_sector[:16]
        log.error(
            f"target disk sector 0 missing 0x55 0xAA boot signature "
            f"(bytes [510:512]={first_sector[510:512]!r}); head[:16]={head!r}. "
            "The nosi flash pipeline reported complete but no partition "
            "table landed on the disk."
        )
        return errno.EPROTO
    log.info(
        "Target disk carries a 0x55 0xAA boot signature "
        "-- real nosi image landed sector-0 correctly"
    )
    return 0


# ---------- tui mode: seed catalog + bind pixie-tui + verify wire ---------


def _seed_tui_and_bind(seed_base: str, admin_password: str, cfg) -> int:
    """Login, POST + fetch the synthetic flash image so the catalog
    has one downloaded entry the wizard can render, then PUT
    /machines/<mac> with boot_mode=pixie-tui. Returns 0 on success,
    an errno on any failure (already logged).

    Unlike ``_seed_flash_and_bind`` we set NO image_content_sha256 +
    NO target_disk_serial: pixie-tui is the operator-picks-things
    mode; the plan JSON always returns mode=interactive and the CLI
    drops into the wizard. Presence of a downloaded catalog entry is
    only there so the wizard's image picker has something to show
    (otherwise a "no images" panel renders instead of the picker).

    Seeds a real nosi netboot bundle (~70 MiB tar.gz) rather than the
    full 2.6 GiB disk image the flash test uses. The wizard only
    needs a downloaded catalog row to render; format doesn't matter
    for the picker (the CLI never runs the flash pipeline in this
    test), and 70 MiB fetches from ghcr.io in a fraction of the
    time. Still exercises the real oras client + real ghcr auth +
    real bundle unpack."""
    catalog_url = str(cfg.get("nosi_catalog_url", NOSI_CATALOG_URL))
    entry_name = str(cfg.get("nosi_tui_entry_name", NOSI_TUI_ENTRY_NAME))
    mac = cfg["client_mac"]

    try:
        cookie = _login(seed_base, admin_password)
    except Exception as exc:
        log.error(f"login failed: {exc}")
        return errno.EACCES

    if err := _import_catalog(seed_base, cookie, catalog_url):
        return err
    if not _catalog_has_entry(seed_base, entry_name):
        log.error(
            f"catalog import from {catalog_url!r} did not surface expected entry "
            f"{entry_name!r}; nosi published entry names for tag {NOSI_FLASH_TAG!r} "
            "may have drifted from what this test expects."
        )
        return errno.ENOENT
    if err := _fetch_entry(seed_base, cookie, entry_name):
        return err

    log.info(
        f"Waiting up to {FETCH_TIMEOUT_ORAS}s for pixie to pull "
        f"{entry_name!r} from ghcr.io (real nosi netboot bundle, ~70 MiB tar.gz)"
    )
    try:
        _wait_content_sha(seed_base, entry_name, timeout=FETCH_TIMEOUT_ORAS)
    except TimeoutError as exc:
        log.error(str(exc))
        return errno.ETIMEDOUT

    body = {"boot_mode": "pixie-tui"}
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        f"{seed_base}/machines/{mac}",
        data=data,
        method="PUT",
        headers={"Content-Type": "application/json", "Cookie": cookie},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status != 200:
                log.error(f"PUT /machines/{mac} returned {resp.status}")
                return errno.EPROTO
    except urllib.error.HTTPError as exc:
        log.error(f"PUT /machines/{mac}: HTTP {exc.code}")
        return errno.EPROTO
    log.info(f"Machine {mac} bound to boot_mode=pixie-tui (1 downloaded catalog entry ready)")
    return 0


_TUI_EFFECT_TIMEOUT_S = 60


def _verify_tui_effects(seed_base: str, mac: str) -> int:
    """After the live env's pixie CLI honors mode=interactive and
    reaches its SELECT_IMAGE screen, assertions:

    1. GET /machines/<mac> still shows boot_mode=pixie-tui -- the
       server did NOT flip the bind. Only pixie-flash-once flips on
       /done; pixie-tui + pixie-flash-always are meant to persist.
       Since the wizard never fires /done (we don't drive keystrokes
       into QEMU), a flip here would signal an unexpected server-
       side rewrite.
    2. Catalog wire actually worked: the CLI's wizard loads its
       catalog from GET /catalog.toml (server-driven default). We
       cannot directly observe that from the outside, but the
       chain-marker "pixie: wizard select_image" fires from
       _screen_select_image which runs AFTER _refresh_images
       succeeds -- so its presence in the chain marker set (already
       asserted in _wait_for_chain_markers) is the wire-worked
       signal. This helper is purely the mode-not-flipped guard.

    Returns 0 on success, an errno on any failure (already logged)."""
    url = f"{seed_base}/machines/{mac}"
    time.sleep(5)  # small settle so a racy plan re-fetch cannot mask the check
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            body = json.loads(resp.read())
    except (urllib.error.URLError, OSError) as exc:
        log.error(f"GET {url} failed: {exc}")
        return errno.EPROTO
    observed = body.get("boot_mode")
    if observed != "pixie-tui":
        log.error(
            f"pixie-tui must persist across live-env boot; observed "
            f"boot_mode={observed!r} after {_TUI_EFFECT_TIMEOUT_S}s. "
            "Server-side bind rewriter regressed."
        )
        return errno.EPROTO
    log.info("pixie-tui bind persists across live-env boot (mode unchanged)")
    return 0
