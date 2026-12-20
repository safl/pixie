"""``tests/integration/_strict.py``: skips fail the integration run only
when ``PIXIE_INTEGRATION_STRICT=1``, and only for tests under the conftest
that registers the hooks."""

from __future__ import annotations

import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from tests.integration import _strict

_REPO_ROOT = Path(__file__).resolve().parent.parent

_CONFTEST = """\
from tests.integration._strict import (
    pytest_make_collect_report as pytest_make_collect_report,
)
from tests.integration._strict import (
    pytest_runtest_makereport as pytest_runtest_makereport,
)
"""

_TESTS = """\
import pytest


@pytest.fixture
def skips_in_teardown():
    yield
    pytest.skip("teardown skip")


def test_call_skip():
    pytest.skip("tool X missing")


@pytest.mark.skipif(True, reason="marker skip")
def test_marker_skip():
    pass


def test_teardown_skip(skips_in_teardown):
    pass


@pytest.mark.xfail(reason="known")
def test_xfail():
    assert False


def test_pass():
    pass
"""

_OTHER = """\
import pytest


def test_other_skip():
    pytest.skip("outside the hooked directory")
"""

_COLLECT_SKIP = """\
import pytest

pytest.importorskip("no_such_module_for_strict_test")


def test_never_collected():
    pass
"""


def _run(tmp_path: Path, strict: str | None, *paths: str) -> dict[str, set[str]]:
    """Run pytest on ``paths`` under ``tmp_path``; map each test name in the
    JUnit report to the tags of its result elements (failure, error,
    skipped), an empty set for a pass."""
    env = dict(os.environ)
    env.pop(_strict.STRICT_ENV, None)
    if strict is not None:
        env[_strict.STRICT_ENV] = strict
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (str(_REPO_ROOT), env.get("PYTHONPATH", "")) if p
    )
    report = tmp_path / "report.xml"
    subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", f"--junitxml={report}", *paths],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    results: dict[str, set[str]] = {}
    for case in ET.parse(report).getroot().iter("testcase"):
        tags = {child.tag for child in case if child.tag in ("failure", "error", "skipped")}
        results.setdefault(case.get("name") or "", set()).update(tags)
    return results


@pytest.fixture
def suite(tmp_path: Path) -> Path:
    (tmp_path / "hooked").mkdir()
    (tmp_path / "hooked" / "conftest.py").write_text(_CONFTEST)
    (tmp_path / "hooked" / "test_a.py").write_text(_TESTS)
    (tmp_path / "hooked" / "test_collect.py").write_text(_COLLECT_SKIP)
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "test_o.py").write_text(_OTHER)
    return tmp_path


def test_strict_turns_skips_under_the_conftest_into_failures(suite: Path) -> None:
    got = _run(suite, "1", "hooked/test_a.py", "other/test_o.py")
    assert got["test_call_skip"] == {"failure"}
    assert got["test_marker_skip"] == {"error"}  # a setup-phase failure
    assert got["test_teardown_skip"] == {"error"}
    assert got["test_xfail"] == {"skipped"}
    assert got["test_pass"] == set()
    assert got["test_other_skip"] == {"skipped"}


def test_strict_turns_a_collection_skip_into_an_error(suite: Path) -> None:
    got = _run(suite, "1", "hooked/test_collect.py")
    assert got == {"hooked.test_collect": {"error"}}


@pytest.mark.parametrize("strict", [None, "0", ""])
def test_skips_stay_skips_unless_strict_is_1(suite: Path, strict: str | None) -> None:
    got = _run(suite, strict, "hooked/test_a.py", "hooked/test_collect.py")
    assert got["test_call_skip"] == {"skipped"}
    assert got["test_marker_skip"] == {"skipped"}
    assert got["test_teardown_skip"] == {"skipped"}
    assert got["hooked.test_collect"] == {"skipped"}


def test_integration_conftest_registers_the_hooks() -> None:
    from tests.integration import conftest

    assert conftest.pytest_runtest_makereport is _strict.pytest_runtest_makereport
    assert conftest.pytest_make_collect_report is _strict.pytest_make_collect_report
