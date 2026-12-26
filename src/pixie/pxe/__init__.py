"""PXE plan rendering + boot flow.

An operator points a target's DHCP + TFTP chain at pixie's
``/pxe-bootstrap.ipxe`` (fetched over HTTP by iPXE); the bootstrap
chain-loads ``/pxe/<mac>``, which returns the target-specific iPXE
plan derived from the machine's boot mode:

* ``ipxe-exit`` -> chain out of iPXE, boot the local disk.
* ``nbdboot-ephemeral`` and ``nbdboot-overlay`` -> image-native kernel +
  initrd from the artifacts directory of the image's netboot bundle,
  root over NBD: the shared disk-image blob behind a copy-on-write
  nbdkit export, or the machine's persistent qcow2 overlay.
* the ``pixie-*`` live-env modes -> the same ephemeral nbdboot plan for
  the configured live-env image, or the exit plan once a one-shot
  inventory or flash has completed.

An nbdboot plan addresses the kernel and initrd by the netboot bundle's
sha256 and the ephemeral export by the first 12 hex digits of the
image's sha256, so renaming a catalog entry does not change what the
target boots.
"""

from __future__ import annotations
