"""The suite's apps keep their state where the suite removes it."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent


def test_an_app_a_test_builds_keeps_its_state_under_the_pytest_basetemp(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    from pixie.web.main import create_app

    state_dir = create_app().state.catalog_store.state_dir
    assert state_dir.is_relative_to(tmp_path_factory.getbasetemp().resolve())


def test_the_module_level_app_keeps_its_state_in_the_conftest_directory(tmp_path: Path) -> None:
    """Test modules import pixie.web.main at collection, before any
    fixture runs, so only tests/conftest.py can set PIXIE_DATA_DIR for
    the module-level app. A fresh interpreter imports both in that order,
    with TMPDIR under the pytest basetemp."""
    env = {k: v for k, v in os.environ.items() if k != "PIXIE_DATA_DIR"}
    env["TMPDIR"] = str(tmp_path)
    code = (
        "import tests.conftest as c, pixie.web.main as m;"
        "print(c._IMPORT_DATA_DIR);"
        "print(m.app.state.catalog_store.state_dir)"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert Path(out[1]) == Path(out[0]).resolve()
