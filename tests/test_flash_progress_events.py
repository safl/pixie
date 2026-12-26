"""The ``FlashProgress`` event list matches the events ``pixie.flash`` emits.

``FlashProgress``'s docstring is the contract callers dispatch on. An
event documented there but never emitted gives a caller a branch that
never runs, and an emitted event missing from the list is one a caller
does not know to handle.

The scan reads event names where ``flash.py`` passes them: a call of
``FlashProgress`` or of any ``flash.py`` function with an ``event``
parameter, an ``event`` parameter default, and an ``event`` key of a
``{...}`` or ``dict(...)`` literal. In those places an event must be a string literal
or an enclosing function's ``event`` parameter, or the test fails. So
``flash.py`` must not use an ``event`` key or parameter for anything
else. The scan does not follow a carrier called through another name,
and does not check that an emission is reachable.
"""

from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path

from pixie import flash

_SRC = Path(__file__).resolve().parents[1] / "src" / "pixie"
_FLASH = _SRC / "flash.py"
_FUNCS = ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda


def _call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _arg_defaults(args: ast.arguments) -> list[tuple[str, ast.expr | None]]:
    positional = args.posonlyargs + args.args
    pad: list[ast.expr | None] = [None] * (len(positional) - len(args.defaults))
    names = [a.arg for a in positional + args.kwonlyargs]
    return list(zip(names, pad + args.defaults + args.kw_defaults, strict=True))


def _stores_event(func: ast.AST) -> bool:
    return any(
        isinstance(n, ast.Name) and n.id == "event" and isinstance(n.ctx, ast.Store)
        for n in ast.walk(func)
    )


def _carriers(tree: ast.Module) -> dict[str, int | None]:
    """Name of every callable in ``tree`` that takes an event -> the index
    of its positional ``event`` parameter, or None if keyword-only."""
    carriers: dict[str, int | None] = {"FlashProgress": 0}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            a = node.args
            positional = [arg.arg for arg in a.posonlyargs + a.args]
            if "event" in positional:
                carriers[node.name] = positional.index("event")
            elif "event" in (arg.arg for arg in a.kwonlyargs):
                carriers[node.name] = None
    return carriers


def _scan_flash() -> tuple[set[str], list[str]]:
    """Return the literal event names in ``flash.py`` and the source of
    every event expression the scan cannot read."""
    tree = ast.parse(_FLASH.read_text())
    carriers = _carriers(tree)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    events: set[str] = set()
    unreadable: list[str] = []

    def forwarded(node: ast.AST) -> bool:
        """``event`` names an enclosing function's parameter, and no
        enclosing function rebinds it."""
        scope = parents.get(node)
        while scope is not None:
            if isinstance(scope, _FUNCS):
                if _stores_event(scope):
                    return False
                if "event" in (name for name, _ in _arg_defaults(scope.args)):
                    return True
            scope = parents.get(scope)
        return False

    def take(value: ast.expr | None) -> None:
        if value is None:
            return
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            events.add(value.value)
        elif isinstance(value, ast.IfExp):
            take(value.body)
            take(value.orelse)
        elif not (isinstance(value, ast.Name) and value.id == "event" and forwarded(value)):
            unreadable.append(f"line {value.lineno}: {ast.unparse(value)}")

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = _call_name(node)
            if name in carriers:
                index = carriers[name]
                explicit = (index is not None and len(node.args) > index) or any(
                    kw.arg == "event" for kw in node.keywords
                )
                # A ``**`` beside an explicit event cannot carry a second
                # one: Python raises TypeError on the duplicate keyword.
                if any(isinstance(a, ast.Starred) for a in node.args) or (
                    not explicit and any(kw.arg is None for kw in node.keywords)
                ):
                    unreadable.append(f"line {node.lineno}: {ast.unparse(node)}")
                if index is not None and len(node.args) > index:
                    take(node.args[index])
            if name in carriers or name == "dict":
                for kw in node.keywords:
                    if kw.arg == "event":
                        take(kw.value)
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if isinstance(key, ast.Constant) and key.value == "event":
                    take(value)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            for name, default in _arg_defaults(node.args):
                if name == "event":
                    take(default)
    return events, unreadable


def _documented_events() -> tuple[set[str], list[str]]:
    """Event names in the ``Current events:`` list of the docstring, and
    every bullet line in that list that does not open with one name."""
    doc = inspect.getdoc(flash.FlashProgress) or ""
    start = re.search(r"Current\s+events:[ \t]*\n", doc)
    assert start, "FlashProgress docstring has no 'Current events:' list"
    names: set[str] = set()
    malformed: list[str] = []
    for line in doc[start.end() :].splitlines():
        # The list ends at the first line that is neither blank, a
        # bullet, nor an indented continuation of one.
        if line and not line.startswith((" ", "-", "*", "+")):
            break
        if not re.match(r"[-*+] ", line):
            continue
        m = re.fullmatch(r"[-*+] ``(\w+)`` +- .*", line)
        if m is None:
            malformed.append(line)
        else:
            names.add(m.group(1))
    return names, malformed


def _string_constants(node: ast.expr) -> set[str] | None:
    """String constants in ``node``, or None if ``node`` holds anything else."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, ast.Tuple | ast.List | ast.Set):
        out: set[str] = set()
        for elt in node.elts:
            sub = _string_constants(elt)
            if sub is None:
                return None
            out |= sub
        return out
    return None


def _tui_dispatched_events() -> tuple[set[str], list[str]]:
    """Event names ``_on_progress`` in the TUI compares ``.event`` with,
    and every other use of ``.event`` there."""
    tree = ast.parse((_SRC / "tui" / "_app.py").read_text())
    funcs = [
        n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_on_progress"
    ]
    assert len(funcs) == 1, "expected one _on_progress in tui/_app.py"
    events: set[str] = set()
    compared: set[ast.AST] = set()
    other_uses: list[str] = []
    for node in ast.walk(funcs[0]):
        if not isinstance(node, ast.Compare):
            continue
        operands = [node.left, *node.comparators]
        attrs = [op for op in operands if isinstance(op, ast.Attribute) and op.attr == "event"]
        if not attrs:
            continue
        for op in operands:
            if op in attrs:
                compared.add(op)
                continue
            consts = _string_constants(op)
            if consts is None:
                other_uses.append(f"line {node.lineno}: {ast.unparse(node)}")
            else:
                events |= consts
    other_uses.extend(
        f"line {node.lineno}: {ast.unparse(node)}"
        for node in ast.walk(funcs[0])
        if isinstance(node, ast.Attribute) and node.attr == "event" and node not in compared
    )
    return events, other_uses


def test_documented_events_are_the_emitted_events() -> None:
    emitted, unreadable = _scan_flash()
    assert not unreadable, f"event names the scan cannot read: {unreadable}"
    assert "started" in emitted, "the ast walk found no _emit calls"
    documented, malformed = _documented_events()
    assert not malformed, f"event bullets that do not open with one ``name``: {malformed}"
    assert documented == emitted


def _foreign_carrier_use(node: ast.AST, carriers: set[str]) -> bool:
    """``node`` constructs ``FlashProgress``, or names another ``flash.py``
    carrier as ``flash.<name>`` or imports it from ``pixie.flash``."""
    if isinstance(node, ast.Call) and _call_name(node) == "FlashProgress":
        return True
    if isinstance(node, ast.Attribute) and node.attr in carriers - {"FlashProgress"}:
        return isinstance(node.value, ast.Name) and node.value.id == "flash"
    if isinstance(node, ast.ImportFrom) and node.module == "pixie.flash":
        return any(alias.name in carriers - {"FlashProgress"} for alias in node.names)
    return False


def test_only_flash_constructs_flash_progress() -> None:
    """Events constructed outside ``flash.py`` would escape the scan."""
    carriers = set(_carriers(ast.parse(_FLASH.read_text())))
    others = [
        f"{path.relative_to(_SRC)}:{node.lineno}"
        for path in sorted(_SRC.rglob("*.py"))
        if path != _FLASH
        for node in ast.walk(ast.parse(path.read_text()))
        if _foreign_carrier_use(node, carriers)
    ]
    assert others == []


def test_tui_dispatches_on_no_unemitted_event() -> None:
    dispatched, other_uses = _tui_dispatched_events()
    assert not other_uses, f"_on_progress uses .event outside a comparison: {other_uses}"
    assert dispatched, "the ast walk found no .event comparisons"
    emitted, _ = _scan_flash()
    assert dispatched <= emitted
