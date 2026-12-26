"""Sphinx-role references in pixie's source name objects that exist.

A docstring or comment that cites ``:func:`pixie.catalog.fetch.fetch``` or
``:meth:`reload``` after the function was renamed or removed sends the
reader looking for code that is not there. This test resolves every
``:func:``, ``:meth:``, ``:class:``, ``:data:``, ``:attr:``, ``:exc:`` and
``:mod:`` reference in ``src/pixie`` and checks the object's kind against
the role. A target resolves against the module that cites it, else by
import; a bare ``:meth:`` or ``:attr:`` resolves against the class whose
body holds the citing line.
"""

from __future__ import annotations
import __future__

import ast
import builtins
import importlib
import inspect
import re
from pathlib import Path
from types import ModuleType

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
_ROLES = ("func", "meth", "class", "data", "attr", "exc", "mod")
# Any ``:role:`...``` span, across a line break, with an optional
# ``title <target>`` form. A span this does not parse fails the test.
_SPAN = re.compile(r":(" + "|".join(_ROLES) + r"):`([^`]*)`")
# Anything shaped like a role, so a misspelt or unsupported one is reported
# instead of skipped: any ``:word:`` directly before a backtick, a known
# role followed by spaces, and a known role missing either colon.
_KNOWN = "|".join(_ROLES)
_ROLE_LIKE = re.compile(
    r"(?<![\w`]):[A-Za-z][\w+-]*(?::[A-Za-z][\w+-]*)?:`"
    rf"|(?<![\w`]):(?:{_KNOWN}):\s+`"
    rf"|(?<![\w:])(?:{_KNOWN}):`"
    rf"|(?<![\w`]):(?:{_KNOWN})`"
)
_NAME = r"~?([A-Za-z_][A-Za-z0-9_.]*)"
_TARGET = re.compile(rf"^{_NAME}$|^[^<>]+<\s*{_NAME}\s*>$")

_MISSING = object()
_INSTANCE_ATTR = object()


def _module_name(path: Path) -> str:
    rel = path.relative_to(_SRC).with_suffix("")
    parts = rel.parts[:-1] if rel.name == "__init__" else rel.parts
    return ".".join(parts)


def _defines(cls: type, name: str) -> bool:
    """True if ``cls`` or a base other than ``object`` defines ``name``."""
    return any(name in base.__dict__ for base in cls.__mro__ if base is not object)


def _walk(obj: object, attrs: list[str]) -> object:
    for attr in attrs:
        if inspect.isclass(obj) and not _defines(obj, attr):
            return _MISSING
        obj = getattr(obj, attr, _MISSING)
        if obj is _MISSING:
            return _MISSING
    return obj


def _resolve_dotted(target: str) -> object:
    parts = target.split(".")
    for i in range(len(parts), 0, -1):
        try:
            mod = importlib.import_module(".".join(parts[:i]))
        except ImportError:
            continue
        return _walk(mod, parts[i:])
    return _MISSING


def _instance_attrs(cls_node: ast.ClassDef) -> set[str]:
    """Names assigned as ``self.x`` in the class, plus annotated class fields."""
    names = set()
    for node in ast.walk(cls_node):
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign | ast.AugAssign):
            targets = [node.target]
        for t in targets:
            if (
                isinstance(t, ast.Attribute)
                and isinstance(t.value, ast.Name)
                and t.value.id == "self"
            ):
                names.add(t.attr)
    for stmt in cls_node.body:
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            names.add(stmt.target.id)
    return names


def _enclosing_class(tree: ast.Module, lineno: int) -> ast.ClassDef | None:
    best = None
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ClassDef)
            and node.lineno <= lineno <= (node.end_lineno or 0)
            and (best is None or node.lineno > best.lineno)
        ):
            best = node
    return best


def _resolve_member(module: ModuleType, tree: ast.Module, lineno: int, name: str) -> object:
    """A bare ``:meth:``/``:attr:`` name: the enclosing class, else the only class."""
    cls_node = _enclosing_class(tree, lineno)
    if cls_node is None:
        classes = [n for n in tree.body if isinstance(n, ast.ClassDef)]
        if len(classes) != 1:
            return _MISSING
        cls_node = classes[0]
    cls = getattr(module, cls_node.name, _MISSING)
    if cls is _MISSING:
        return _MISSING
    if _defines(cls, name):
        return getattr(cls, name)
    return _INSTANCE_ATTR if name in _instance_attrs(cls_node) else _MISSING


def _kind_ok(role: str, obj: object) -> bool:
    if role == "mod":
        return isinstance(obj, ModuleType)
    if role == "class":
        return inspect.isclass(obj)
    if role == "exc":
        return inspect.isclass(obj) and issubclass(obj, BaseException)
    if role == "func":
        return inspect.isroutine(obj) and "." not in getattr(obj, "__qualname__", "")
    if role == "meth":
        return inspect.isroutine(obj) and "." in getattr(obj, "__qualname__", "")
    # :data: and :attr: name values, not modules, classes or functions.
    return not (isinstance(obj, ModuleType) or inspect.isclass(obj) or inspect.isroutine(obj))


def _references() -> list[tuple[str, int, str, str]]:
    refs = []
    for path in sorted((_SRC / "pixie").rglob("*.py")):
        rel = str(path.relative_to(_SRC))
        text = path.read_text()
        for m in _SPAN.finditer(text):
            lineno = text.count("\n", 0, m.start()) + 1
            refs.append((rel, lineno, m.group(1), m.group(2)))
    return refs


_REFS = _references()


def test_references_found() -> None:
    assert len(_REFS) > 40


def test_every_role_is_checked() -> None:
    unchecked = []
    for path in sorted((_SRC / "pixie").rglob("*.py")):
        text = path.read_text()
        checked = {m.start() for m in _SPAN.finditer(text)}
        for m in _ROLE_LIKE.finditer(text):
            if m.start() not in checked:
                lineno = text.count("\n", 0, m.start()) + 1
                unchecked.append(f"{path.relative_to(_SRC)}:{lineno} {m.group(0)!r}")
    assert not unchecked, "roles this test does not resolve: " + ", ".join(unchecked)


@pytest.mark.parametrize(
    ("path", "lineno", "role", "span"), _REFS, ids=[f"{p}:{n}" for p, n, _, _ in _REFS]
)
def test_reference_resolves(path: str, lineno: int, role: str, span: str) -> None:
    m = _TARGET.match(" ".join(span.split()))
    assert m, f"{path}:{lineno} :{role}:`{span}` is not a reference this test can parse"
    target = m.group(1) or m.group(2)
    module = importlib.import_module(_module_name(_SRC / path))
    head, _, rest = target.partition(".")
    if rest and hasattr(module, head):
        obj = _walk(module, target.split("."))
        if obj is _MISSING and "." not in rest and inspect.isclass(getattr(module, head)):
            tree = ast.parse((_SRC / path).read_text())
            cls_nodes = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == head]
            if cls_nodes and rest in _instance_attrs(cls_nodes[0]):
                obj = _INSTANCE_ATTR
        if obj is _MISSING:
            obj = _resolve_dotted(target)
    elif rest or role == "mod":
        obj = _resolve_dotted(target)
    elif role in ("meth", "attr"):
        tree = ast.parse((_SRC / path).read_text())
        obj = _resolve_member(module, tree, lineno, target)
    else:
        obj = getattr(module, target, _MISSING)
        if target.startswith("__") or isinstance(obj, __future__._Feature):
            obj = _MISSING
        if obj is _MISSING and role in ("class", "exc"):
            obj = getattr(builtins, target, _MISSING)
    assert obj is not _MISSING, f"{path}:{lineno} :{role}:`{target}` names nothing"
    if obj is _INSTANCE_ATTR:
        assert role == "attr", f"{path}:{lineno} :{role}:`{target}` is an instance attribute"
        return
    assert _kind_ok(role, obj), f"{path}:{lineno} :{role}:`{target}` names a {type(obj).__name__}"
