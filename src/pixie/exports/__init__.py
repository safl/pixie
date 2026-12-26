"""NBD-export supervisor + persistence.

An **export** is a name-plus-content_sha256 pair that pixie serves over
NBD. The bytes come from the catalog blob at
``<state_dir>/blobs/<content_sha256>/blob``; the name is a short
identifier the operator can type + iPXE can reference.

One subprocess per export, one TCP port each: nbdkit with
``--filter=cow`` for an ephemeral export, qemu-nbd on a qcow2 for a
persistent overlay. Ports are allocated from a base + scan; the
assigned port lands on the export or overlay row, and ``GET /exports``
lists the ephemeral exports.
"""
