"""Check the files that carry a release's version, and print its release notes.

Usage: ``python3 .github/scripts/release_notes.py VERSION``, from the root of
the checkout. Exits non-zero when CHANGELOG.md has no ``## [VERSION] - <date>``
section or uv.lock does not give pixie-lab VERSION. Otherwise prints the notes
of the GitHub Release: that CHANGELOG.md section, then the distribution and
media text. The refenv release actions read the version from pyproject.toml.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

DISTRIBUTION = """\
## Distribution

* Container image: `ghcr.io/refenv/pixie:latest` and `ghcr.io/refenv/pixie:{version}`.
* Python CLI: `uv tool install pixie-lab` (or `pip install pixie-lab`).

## Media assets attached here

* `pixie-live-env-x86_64.img.gz`: the **nbdboot** live-env image, the nosi \
`arch-headless` base disk image with the pixie CLI and the `pixie-on-tty1` \
service injected. Fetch it from the **Catalog** tab (it seeds into a fresh \
catalog), then set `PIXIE_LIVE_ENV_IMAGE_SHA` to select it for the \
`pixie-flash-once`, `pixie-flash-always`, `pixie-inventory` and `pixie-tui` \
boot modes, which nbdboot this image ephemerally.
* `pixie-live-env-x86_64.content-sha256`: the raw-image sha256 to set \
`PIXIE_LIVE_ENV_IMAGE_SHA` to, identical to the `content_sha256` pixie \
assigns after fetching the `pixie-live-env` catalog entry.
* `pixie-live-env-catalog.toml`: the catalog fragment (the `pixie-live-env` \
disk image and its arch-headless netboot bundle) with `content_sha256` filled \
in; the shipped `catalog.toml` also lists these entries.
* `pixie-usbboot-pc-x86_64-*.iso`: bootable USB / ISO media for ad-hoc \
flash-install of images (uncompressed; `dd`, Etcher and Ventoy ready).
* `*.sha256`: checksums for the above.
"""


def changelog_section(changelog: str, version: str) -> str:
    m = re.search(
        rf"^## \[{re.escape(version)}\] - \d{{4}}-\d{{2}}-\d{{2}}\n(.*?)(?=^## |\Z)",
        changelog,
        re.M | re.S,
    )
    if not m:
        raise SystemExit(f"CHANGELOG.md has no '## [{version}] - <date>' section")
    return m.group(1).strip()


def lock_version(lock: str) -> str:
    m = re.search(r'^\[\[package\]\]\nname = "pixie-lab"\nversion = "([^"]+)"$', lock, re.M)
    if not m:
        raise SystemExit("uv.lock has no pixie-lab package")
    return m.group(1)


def notes(root: Path, version: str) -> str:
    section = changelog_section((root / "CHANGELOG.md").read_text(), version)
    locked = lock_version((root / "uv.lock").read_text())
    if locked != version:
        raise SystemExit(f"uv.lock gives pixie-lab {locked}, not {version}")
    return f"{section}\n\n{DISTRIBUTION.format(version=version)}"


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        raise SystemExit("usage: release_notes.py VERSION")
    sys.stdout.write(notes(Path.cwd(), argv[0]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
