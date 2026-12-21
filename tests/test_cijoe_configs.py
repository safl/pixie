"""The CI jobs install one pinned cijoe version, and the cijoe configs and
tasks use none of the interfaces that version reports as deprecated."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github/workflows/cicd.yaml"
MAKEFILE = ROOT / "Makefile"
CONFIGS = sorted((ROOT / "cijoe/configs").glob("*.toml"))
TASKS = sorted((ROOT / "cijoe/tasks").glob("*.yaml"))

# The sdist ships src/ and tests/ only; these checks need the checkout.
pytestmark = pytest.mark.skipif(not WORKFLOW.is_file(), reason="needs the git checkout")


def _workflow_version() -> str:
    m = re.search(r'^  CIJOE_VERSION: "(\d+\.\d+\.\d+)"$', WORKFLOW.read_text(), re.M)
    assert m, "no CIJOE_VERSION in the workflow env"
    return m.group(1)


def test_every_cijoe_install_uses_the_pinned_version() -> None:
    _workflow_version()
    text = WORKFLOW.read_text()
    installs = [
        line.strip() for line in text.splitlines() if re.search(r"\binstall\b.*\bcijoe\b", line)
    ]
    assert len(installs) == text.count("- name: Install cijoe"), installs
    assert installs, "no cijoe install found"
    assert all(line.endswith('"cijoe==${CIJOE_VERSION}"') for line in installs), installs


def test_makefile_installs_the_same_cijoe_version() -> None:
    text = MAKEFILE.read_text()
    m = re.search(r"^CIJOE_VERSION \?= (\S+)$", text, re.M)
    assert m and m.group(1) == _workflow_version()
    installs = [
        line.strip()
        for line in text.splitlines()
        if re.search(r"^\t(?!@echo).*\binstall\b.*\bcijoe", line)
    ]
    assert installs == ['pipx install --force "cijoe==$(CIJOE_VERSION)"'], installs


def test_configs_use_task_and_targets_tables() -> None:
    assert CONFIGS
    for path in CONFIGS:
        cijoe = tomllib.loads(path.read_text()).get("cijoe", {})
        assert "workflow" not in cijoe, f"{path.name}: [cijoe.workflow] is deprecated"
        assert "transport" not in cijoe, f"{path.name}: [cijoe.transport] is deprecated"
        assert cijoe.get("task", {}).get("fail_fast") is True, f"{path.name}: fail_fast off"


def test_task_steps_name_a_target_not_a_transport() -> None:
    assert TASKS
    for path in TASKS:
        text = path.read_text()
        assert "core.wait_for_transport" not in text, path.name
        assert not re.search(r"^\s+transport(_name)?:", text, re.M), path.name
