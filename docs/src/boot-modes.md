# Boot modes

Every machine pixie has seen is bound to exactly one of six boot
modes. On the target's next PXE request, pixie renders an iPXE plan
whose shape depends on the mode. The bind form on the machine detail
page picks the mode by clicking a card; the JSON API accepts the same
tokens.

## The seven modes

### `ipxe-exit`

Pixie exits the iPXE chain. The target's BIOS boot order picks the
next bootable device. A pure no-op: pixie won't reflash a machine or
netboot it. This is where `pixie-inventory` self-terminates to (see
below), and where an operator parks a machine pixie should leave alone.

### `pixie-inventory` (default)

The target boots pixie's own live env. The `pixie` CLI collects
disk + NIC + lshw output and POSTs it to `/pxe/<mac>/inventory`,
then the target reboots to firmware. Prerequisite for
`pixie-flash-*`: without inventory, pixie doesn't know which disk
serial to hand the flash pipeline.

This is the **default a freshly-discovered MAC auto-registers with**:
it's non-destructive (touches no disk) and immediately useful (every
new machine's hardware shows up on `/ui/machines`, and the flash modes
become available without a manual pass). It is **one-shot** -- on the
first successful inventory POST pixie flips the binding to `ipxe-exit`,
so a PXE-first machine inventories itself exactly once and then stops
touching the boot (no re-inventory loop). Rebinding to
`pixie-inventory` buys one more pass. If no live env is staged the plan
degrades to `unavailable`/exit, so a bare deploy behaves like the old
exit-by-default until the operator fetches the live env. Set
`PIXIE_DEFAULT_BOOT_MODE=ipxe-exit` to restore the old exit-by-default.

### `pixie-tui`

The target boots pixie's live env into an interactive TUI. An
operator drives the wizard on the target's own console (or IP-KVM /
serial-over-LAN). Useful for one-off image picks that don't need
recording on pixie's side.

### `pixie-flash-once`

The target boots pixie's live env, which writes the bound image to
the picked disk serial, then reboots to firmware. Pixie flips the
binding to `ipxe-exit` after a successful flash so the next PXE
lands the target on its freshly-flashed local disk. Requires
inventory + a target disk serial.

### `pixie-flash-always`

Same as `pixie-flash-once` but pixie leaves the binding on
`pixie-flash-always` after the flash. Every PXE re-flashes the
image; any local changes between reboots are discarded. Useful
for CI reflash loops where the target is expected to boot from a
known-clean image each cycle.

### `nbdboot-ephemeral`

The target boots the image's OWN kernel (extracted from the sibling
netboot bundle) and mounts the image over NBD. Root is an
overlay-on-tmpfs: writes go to RAM, nothing propagates back to the
source blob and nothing survives a reboot. Multiple targets can
`nbdboot-ephemeral` the same image simultaneously because they each get
their own tmpfs overlay.

### `nbdboot-overlay`

Same netboot path, but root is a **persistent qcow2 overlay** instead
of tmpfs: a writable volume with the image's base blob as
`backing_file`, served by `qemu-nbd` at a dedicated port. The target
mounts the NBD device read-write; system-level changes (apt-installed
packages, hardware-specific config, kernel modules) land on the qcow2
and survive reboots. This is dev mode: same image, durable writes.

The overlay must **already exist** before you can bind to it. You
create it on the Overlays page (`/ui/overlays`), then select it on the
machine's bind form, exactly as you fetch an image on the Catalog page
before binding it. Selecting an overlay never creates one. The overlay
is a **globally-unique named volume over one base image**, not a
per-machine file, and it implies its own base image; see
[](#overlays-are-volumes-not-per-machine-files) below.

**Kexec into a locally-installed kernel.** The netboot bundle owns
the kernel and initrd pixie serves. Installing `linux-image-*` on the
target's persistent overlay writes files to `/boot` but the next
power-cycle refetches pixie's kernel and those files sit unused.
`kexec` bridges that gap: the netboot kernel comes up, then the
operator runs
`kexec -l /boot/vmlinuz-<v> --initrd=/boot/initrd.img-<v>
--reuse-cmdline && systemctl kexec` to switch to the local kernel
without going through firmware. Every netboot-shipping nosi variant
now bakes `kexec-tools` in; see nosi's [Custom kernel under netboot
(kexec)](https://refenv.github.io/nosi/kexec.html) for the full
workflow. Recovery from a bad kernel is a power-cycle back to
pixie's kernel; nothing kexec's automatically, so a broken install
never becomes a boot loop.

## Overlays are volumes, not per-machine files

An overlay is a **globally-unique named writable volume** layered over
exactly one base image. The alias is the identity, not the machine:
`data/overlays/<alias>.qcow2`, a single qcow2 whose `backing_file` is
the image's base blob. There is no `(mac, image, profile)` key and no
per-machine directory; two machines cannot mint independent files
under the same name, because the name is the volume.

**The alias implies its image.** Attaching an alias binds the machine
to that overlay's base image; you don't re-pick the image on the bind
form, the volume already knows it. Overlays are created on the Overlays
page over a chosen base image, never conjured by a bind, so the bind
form only ever *selects* an existing one. Because the alias carries the
image, moving a volume between machines is just re-binding the alias;
the base image follows.

**Single-writer, enforced in the app.** At most one machine holds an
alias at a time. Binding an alias already attached to another machine
is refused ("overlay `<alias>` held by `<mac>`; detach first") on both
the operator form and the `PUT /machines/{mac}` API, before any qcow2
is touched. The qemu qcow2 lock is the backstop; the app-level check
is the operator-facing guard. Rebinding a machine to a different
overlay, or to any non-`nbdboot-overlay` mode (including
`nbdboot-ephemeral`), releases the hold it had.

**Managing volumes.** The Overlays page (`/ui/overlays`) is where every
overlay is created, listed, and removed. **Create** materializes a
fresh qcow2 over a chosen (already-fetched) base image up front, so the
overlay genuinely exists the moment it appears in the list. Each row
shows its state: *serving* (a live machine is bound to it and
`qemu-nbd` is up), *held* (attached to a machine, nothing serving),
*free* (unattached, kept for a future bind), *orphaned* (attached to a
MAC with no machine row), or *missing* (the qcow2 is gone). **Delete**
tears down `qemu-nbd` and removes one volume entirely (qcow2 + row); to
wipe an overlay clean, delete it and create a fresh one. **Prune**
reclaims the junk states (orphaned + missing) in bulk and deliberately
leaves free volumes alone.

## Bindings

A binding is what pixie serves a MAC next time it PXEs: a boot mode,
plus (for the modes that need one) an image, plus (for
`nbdboot-overlay`) the selected overlay alias. A fresh MAC
auto-registers with
`PIXIE_DEFAULT_BOOT_MODE` (default `pixie-inventory`, which
self-terminates to `ipxe-exit` after one inventory pass) and no image
on first contact; the machine detail page is where an operator promotes
it. Saving the bind form persists all three fields
together, and the plan renderer reads them per PXE request: it resolves
the image's netboot bundle, resolves the alias to its overlay (and
base image), ensures the NBD export is up, and renders the plan. A
binding that can't be satisfied (no image bound, bundle not fetched,
alias held elsewhere) degrades to an `unavailable` plan whose comment
names the reason, rather than serving a broken boot.

## Prerequisites at a glance

| Mode | Needs image | Needs inventory | Needs target disk |
|------|-------------|-----------------|-------------------|
| `ipxe-exit` | no | no | no |
| `pixie-inventory` | no | no | no |
| `pixie-tui` | no | no | no |
| `pixie-flash-once` | yes | yes | yes |
| `pixie-flash-always` | yes | yes | yes |
| `nbdboot-ephemeral` | yes (with sibling netboot bundle) | no | no |
| `nbdboot-overlay` | implied by the overlay (create it first) | no | no |

The bind form on the machine detail page enforces these prerequisites
client-side; the server enforces them again with a 422 on the
`PUT /machines/{mac}` endpoint.

## Extra kernel cmdline

Every mode that boots pixie's live env or the nbdboot chain accepts
extra kernel-cmdline tokens. Deploy-wide default:
`PIXIE_LIVE_ENV_EXTRA_CMDLINE` in the container env. Per-machine
override on the bind form: the `Extra kernel cmdline` text field.
A non-blank per-machine value fully overrides the deploy-wide default
for that ONE machine, so hardware quirks stay scoped to the target
that needs them. See [](hardware-quirks.md) for known-good tokens.
