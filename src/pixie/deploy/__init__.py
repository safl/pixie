"""pixie-lab: deploy generator + operator convenience CLI.

``pixie-lab init [dest]`` emits a ready-to-run compose deployment for
pixie: a ``compose.yml`` with one service on ``--network=host``, an
``envvars.example`` with the settings an operator MUST fill (admin
password, host address for LAN visibility), a ``data/`` scaffold and
a README.

``pixie-lab deploy [dest]`` builds on init: auto-fills envvars with a
detected LAN IP + generated password, then runs ``podman compose
up -d`` and waits for ``/healthz`` to answer 200.

``pixie-lab purge [dest]`` asks for a y/N confirmation (``--yes``
skips it), then stops and removes the container (``compose down
--remove-orphans``). ``--data`` also deletes ``data/``, ``--images``
the container image, and ``--all`` the deploy directory including
``data/``.

pixie-lab emits no Quadlet units and has no upgrade or backup / restore
commands.
"""

from __future__ import annotations

from pixie.deploy._main import main

__all__ = ["main"]
