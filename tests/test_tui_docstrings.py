"""Checks that statements in the TUI's docstrings and messages match the code.

The wizard numbers its stages in screen docstrings, in the header
breadcrumb, and in ``_print_header(stage=...)`` calls, and the ``pixie``
console script prints an install command when a dependency is missing.
A screen docstring that says "Stage 2" on the stage-3 screen, or an
install command naming a distribution or extra that does not exist,
misleads the reader.
"""

from __future__ import annotations

import ast
import re
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest
from rich.panel import Panel

import pixie.tui
from pixie.tui import _app
from pixie.tui._app import PixieTui, _State, _TuiImage, _WizardStage

_ROOT = Path(__file__).resolve().parents[1]
_APP = _ROOT / "src" / "pixie" / "tui" / "_app.py"
# Methods other than the five stage screens that print the header, and
# the stages they pass, in source order.
_OTHER_HEADERS = {
    "_run_auto": [3, 3, 4],
    "_screen_flash_running": [4],
    "_screen_change_catalog": [1],
}
_BREADCRUMB = {
    _WizardStage.SELECT_CATALOG: "Catalog",
    _WizardStage.SELECT_IMAGE: "Image",
    _WizardStage.SELECT_DISK: "Disk",
    _WizardStage.CONFIRM_FLASH: "Flash",
    _WizardStage.REBOOT_OR_DONE: "Reboot",
}


def _methods() -> dict[str, ast.FunctionDef]:
    tree = ast.parse(_APP.read_text())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "PixieTui")
    return {n.name: n for n in cls.body if isinstance(n, ast.FunctionDef)}


def _header_calls(method: ast.FunctionDef) -> list[ast.Call]:
    calls = [
        node
        for node in ast.walk(method)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "_print_header"
    ]
    return sorted(calls, key=lambda c: (c.lineno, c.col_offset))


def _header_stages(name: str, method: ast.FunctionDef) -> list[object]:
    stages = []
    for call in _header_calls(method):
        kws = [kw.value for kw in call.keywords if kw.arg == "stage"]
        assert len(kws) == 1 and not call.args, f"{name}: {ast.unparse(call)} has no stage="
        assert isinstance(kws[0], ast.Constant), f"{name}: {ast.unparse(call)} is not a literal"
        stages.append(kws[0].value)
    return stages


@pytest.mark.parametrize("stage", list(_WizardStage), ids=lambda s: s.name)
def test_screen_docstring_and_header_name_the_stage(stage: _WizardStage) -> None:
    name = f"_screen_{stage.name.lower()}"
    method = _methods().get(name)
    assert method is not None, f"PixieTui has no {name}"
    doc = ast.get_docstring(method) or ""
    m = re.match(r"Stage (\d+):", doc)
    assert m, f"{name} docstring does not open with 'Stage N:'"
    assert int(m.group(1)) == stage.value, f"{name} docstring says stage {m.group(1)}"
    stages = _header_stages(name, method)
    assert stages, f"{name} prints no header"
    assert set(stages) == {stage.value}, f"{name}: header stages {stages}, expected {stage.value}"


def test_every_header_names_a_known_stage() -> None:
    expected = {f"_screen_{s.name.lower()}": [s.value] for s in _WizardStage} | _OTHER_HEADERS
    found = {}
    for name, method in _methods().items():
        stages = _header_stages(name, method)
        if stages:
            found[name] = stages
    assert found == expected, (
        "a method that prints the header changed, was added or was removed; "
        "update _OTHER_HEADERS if that was intended"
    )


@pytest.mark.parametrize(
    ("name", "stage"),
    [
        ("_screen_reboot_or_done", _WizardStage.SELECT_DISK),
        ("_screen_select_image", _WizardStage.SELECT_CATALOG),
    ],
)
def test_screen_docstring_names_the_stage_back_returns_to(name: str, stage: _WizardStage) -> None:
    doc = ast.get_docstring(_methods()[name]) or ""
    body = doc.split("\n", 1)[1].lower()
    assert set(re.findall(r"stage (\d+)", body)) == {str(stage.value)}, (
        f"{name} docstring body should name stage {stage.value} only; "
        "update the parametrize list if another stage is meant"
    )


@pytest.mark.parametrize("stage", list(_WizardStage), ids=lambda s: s.name)
def test_main_loop_dispatches_each_stage_to_its_screen(stage: _WizardStage) -> None:
    tui = PixieTui.__new__(PixieTui)
    called: list[str] = []

    class _Stub:
        def stage(self) -> _WizardStage:
            return stage

    tui._state = _Stub()  # type: ignore[assignment]
    for name in _methods():
        if name.startswith("_screen_"):

            def record(*_a: Any, _name: str = name, **_k: Any) -> str:
                called.append(_name)
                return "quit"

            setattr(tui, name, record)
    tui._main_loop()
    assert called == [f"_screen_{stage.name.lower()}"]


@pytest.mark.parametrize("stage", list(_WizardStage), ids=lambda s: s.name)
def test_header_breadcrumb_highlights_the_stage(
    stage: _WizardStage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PIXIE_IMAGE_ROOT", str(tmp_path))
    tui = PixieTui()
    printed: list[object] = []

    class _Recorder:
        def print(self, *objects: object, **_k: object) -> None:
            printed.extend(objects)

    tui._console = _Recorder()  # type: ignore[assignment]
    tui._print_header(stage=stage.value)
    panel = next(o for o in printed if isinstance(o, Panel))
    body = str(panel.renderable)
    steps = next(line for line in body.splitlines() if "Steps:" in line)
    crumbs = re.findall(r"\](\d)\.(\w+)\[/\]", steps)
    assert crumbs == [(str(s.value), _BREADCRUMB[s]) for s in _WizardStage]
    highlighted = re.findall(rf"\[bold {re.escape(_app._ACCENT)}\](\d)\.(\w+)\[/\]", steps)
    assert highlighted == [(str(stage.value), _BREADCRUMB[stage])]


def test_back_from_reboot_keeps_the_image_and_returns_to_disk_selection(tmp_path: Path) -> None:
    image = _TuiImage(name="x.img", fmt="img", size_bytes=1, path=tmp_path / "x.img")
    state = _State(
        image_root=tmp_path,
        selected_image=image,
        selected_disk={"path": "/dev/sdz"},
        post_flash=True,
        catalog_chosen=True,
    )
    state.back()
    assert state.stage() is _WizardStage.SELECT_DISK
    assert state.selected_image is image


def test_back_from_image_selection_returns_to_catalog_selection(tmp_path: Path) -> None:
    state = _State(image_root=tmp_path, catalog_chosen=True)
    assert state.stage() is _WizardStage.SELECT_IMAGE
    state.back()
    assert state.stage() is _WizardStage.SELECT_CATALOG


def _no_file(*_a: object, **_k: object) -> None:
    raise OSError("tests do not write /run/pixie.status")


def test_missing_dependency_hint_names_this_distribution(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A None entry in sys.modules makes ``import pixie.tui._app`` raise
    # ImportError, which is what a missing dependency of _app produces.
    monkeypatch.setitem(sys.modules, "pixie.tui._app", None)
    # main() appends to /run/pixie.status, which a root test run could write.
    monkeypatch.setattr(pixie.tui, "open", _no_file, raising=False)
    with pytest.raises(SystemExit) as exc:
        pixie.tui.main([])
    assert exc.value.code == 1
    hint = capsys.readouterr().err.strip().splitlines()[-1]
    project = tomllib.loads((_ROOT / "pyproject.toml").read_text())["project"]
    extras = set(project.get("optional-dependencies", {}))
    for extra in re.findall(r"[A-Za-z0-9_.-]+\[([^\]]*)\]", hint):
        named = {e.strip() for e in extra.split(",") if e.strip()}
        assert named <= extras, f"undefined extras {named - extras}: {hint}"
    commands = re.findall(r"`([^`]+)`", hint)
    assert commands, f"no backticked install command in: {hint}"
    for command in commands:
        args = [t.strip("'\"") for t in command.split() if not t.startswith("-")]
        assert re.sub(r"\[.*\]$", "", args[-1]) == project["name"], hint
