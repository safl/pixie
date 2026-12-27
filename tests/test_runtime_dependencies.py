"""Every runtime dependency in pyproject.toml is imported by ``src/pixie``,
every third-party package ``src/pixie`` names in an import statement is
a runtime dependency, and the packages the live-env builder vendors next
to the CLI are exactly the third-party imports the CLI reaches. A
dependency that nothing imports is still installed by every user and
copied into every live-env image; a CLI import the builder does not
vendor fails on the live env with ModuleNotFoundError."""

from __future__ import annotations

import ast
import re
import sys
import tomllib
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
LIVE_ENV_IMAGE = ROOT / "cijoe" / "scripts" / "live_env_image.py"

# Distributions that pixie needs but does not import by name. The value
# names what uses them.
_INDIRECT = {
    "itsdangerous": "starlette.middleware.sessions.SessionMiddleware",
    "python-multipart": "fastapi.Form() parsing",
    "uvicorn": "the Containerfile CMD, uvicorn pixie.web.main:app",
}


def _dist_name(requirement: str) -> str:
    match = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", requirement)
    assert match, requirement
    return match.group(0).lower().replace("_", "-")


def _runtime_deps() -> list[str]:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    return [_dist_name(r) for r in project["dependencies"]]


def _module_file(module: str) -> Path | None:
    base = SRC.joinpath(*module.split("."))
    for path in (base.with_suffix(".py"), base / "__init__.py"):
        if path.is_file():
            return path
    return None


def _is_type_checking(node: ast.AST) -> bool:
    return isinstance(node, ast.If) and (
        (isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING")
        or (isinstance(node.test, ast.Attribute) and node.test.attr == "TYPE_CHECKING")
    )


def _imports(module: str, path: Path) -> Iterator[str]:
    """Absolute names that ``module`` imports at run time, including
    ``from x import y`` as ``x.y`` so a submodule ``y`` is found. Imports
    under ``if TYPE_CHECKING:`` are skipped."""
    package = module if path.name == "__init__.py" else module.rpartition(".")[0]
    stack: list[ast.AST] = [ast.parse(path.read_text())]
    while stack:
        node = stack.pop()
        if _is_type_checking(node):
            assert isinstance(node, ast.If)
            stack.extend(node.orelse)
            continue
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = package.split(".")
                base = ".".join(parts[: len(parts) - node.level + 1])
                source = f"{base}.{node.module}" if node.module else base
            else:
                assert node.module
                source = node.module
            yield source
            yield from (f"{source}.{alias.name}" for alias in node.names)
        stack.extend(ast.iter_child_nodes(node))


def _third_party(start: list[str]) -> set[str]:
    """Top-level non-stdlib, non-pixie names imported by the pixie
    modules reachable from ``start``."""
    found: set[str] = set()
    seen: set[str] = set()
    todo = list(start)
    while todo:
        module = todo.pop()
        if module in seen:
            continue
        seen.add(module)
        # Importing pixie.a.b runs pixie/__init__.py and pixie/a/__init__.py.
        todo.extend(module.rsplit(".", n)[0] for n in range(1, module.count(".") + 1))
        path = _module_file(module)
        if path is None:
            continue
        for name in _imports(module, path):
            top = name.split(".")[0]
            if top == "pixie":
                todo.append(name)
            elif top not in sys.stdlib_module_names and top != "__future__":
                found.add(top)
    return found


def _all_pixie_modules() -> list[str]:
    return [
        ".".join(p.relative_to(SRC).with_suffix("").parts).removesuffix(".__init__")
        for p in (SRC / "pixie").rglob("*.py")
    ]


def _vendored_cli_deps() -> list[str]:
    tree = ast.parse(LIVE_ENV_IMAGE.read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target, value = node.target, node.value
        else:
            continue
        if isinstance(target, ast.Name) and target.id == "CLI_RUNTIME_DEPS":
            deps = ast.literal_eval(value)
            assert isinstance(deps, tuple), deps
            return [_dist_name(d) for d in deps]
    raise AssertionError("live_env_image.py defines no CLI_RUNTIME_DEPS")


def test_every_runtime_dependency_is_imported() -> None:
    imported = _third_party(_all_pixie_modules())
    unused = [
        dep
        for dep in _runtime_deps()
        if dep not in _INDIRECT and dep.replace("-", "_") not in imported
    ]
    assert unused == []


def test_every_third_party_import_is_a_runtime_dependency() -> None:
    # A package that is installed only as another dependency's dependency
    # can be dropped or resolved to an incompatible version by it.
    declared = {dep.replace("-", "_") for dep in _runtime_deps()}
    assert sorted(_third_party(_all_pixie_modules()) - declared) == []


def test_indirect_dependencies_are_runtime_dependencies() -> None:
    assert set(_INDIRECT) <= set(_runtime_deps())


# The sdist ships src/ and tests/ only; this check needs the checkout.
@pytest.mark.skipif(not LIVE_ENV_IMAGE.is_file(), reason="needs the git checkout")
def test_vendored_cli_deps_are_the_cli_imports() -> None:
    vendored = _vendored_cli_deps()
    assert set(vendored) <= set(_runtime_deps())
    # The live-env launcher runs ``from pixie.tui import main``.
    assert {d.replace("-", "_") for d in vendored} == _third_party(["pixie.tui"])
