"""Bast's own import scan, for the rules ArchUnitPython cannot express exactly.

ArchUnitPython resolves `from bast import policies` to `bast/__init__.py` rather than `bast/policies.py`,
and does not tell an import inside a function from one at module level. Both matter here: an internal
rule must see the submodule, and only a module-level import can make an import-time cycle (Bast puts
imports inside functions and under `if TYPE_CHECKING:` precisely to avoid them, and to keep optional
extras optional). This scan reads each file's syntax tree and records, for every import:

- `module`: runs when the importing module is loaded (top level, a class body, the `else:` of
  `if TYPE_CHECKING:`, a `try:` block);
- `function`: runs only when a function is called;
- `type_checking`: never runs (inside `if TYPE_CHECKING:`).
"""

import ast
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

Kind = Literal["module", "function", "type_checking"]


@dataclass(frozen=True)
class ImportEdge:
    source: str  # dotted name of the importing module
    target: str  # dotted name of the imported module (a submodule when `from pkg import submodule`)
    names: tuple[str, ...]  # the names a `from` import takes from `target` (empty for a submodule or `import`)
    kind: Kind
    line: int


def modules(package_dir: Path, package: str) -> set[str]:
    """The dotted names of every module under `package_dir` (a package is its `__init__`)."""
    return set(_module_names(package_dir, package).values())


def _module_names(package_dir: Path, package: str) -> dict[Path, str]:
    names: dict[Path, str] = {}
    for path in sorted(package_dir.rglob("*.py")):
        parts = path.relative_to(package_dir).with_suffix("").parts
        if parts[-1] == "__init__":
            parts = parts[:-1]
        names[path] = ".".join((package, *parts))
    return names


def _is_type_checking(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


class _Collector(ast.NodeVisitor):
    def __init__(self, module: str, is_package: bool, known: set[str]) -> None:
        self.module = module
        self.is_package = is_package
        self.known = known
        self.kind: Kind = "module"
        self.edges: list[ImportEdge] = []

    def _with_kind(self, kind: Kind, nodes: Iterable[ast.AST]) -> None:
        outer = self.kind
        if outer != "type_checking":  # nothing inside `if TYPE_CHECKING:` ever runs
            self.kind = kind
        for node in nodes:
            self.visit(node)
        self.kind = outer

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._with_kind("function", node.body)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._with_kind("function", node.body)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._with_kind("function", [node.body])

    def visit_If(self, node: ast.If) -> None:
        if _is_type_checking(node.test):
            self._with_kind("type_checking", node.body)
            for child in node.orelse:
                self.visit(child)
        else:
            self.generic_visit(node)

    def _add(self, target: str, names: tuple[str, ...], line: int) -> None:
        self.edges.append(ImportEdge(self.module, target, names, self.kind, line))

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._add(alias.name, (), node.lineno)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level:
            base = self.module.split(".")
            if not self.is_package:
                base = base[:-1]
            if node.level - 1 >= len(base):
                raise ValueError(f"{self.module}:{node.lineno}: relative import beyond the top-level package")
            base = base[: len(base) - (node.level - 1)]
            target = ".".join([*base, *([node.module] if node.module else [])])
        else:
            target = node.module or ""
        names = tuple(alias.name for alias in node.names)
        self._add(target, names, node.lineno)
        for name in names:
            if f"{target}.{name}" in self.known:
                self._add(f"{target}.{name}", (), node.lineno)


def scan(package_dir: Path, package: str) -> list[ImportEdge]:
    """Every import in every `.py` file under `package_dir`, whose modules are named under `package`."""
    names = _module_names(package_dir, package)
    known = set(names.values())
    edges: list[ImportEdge] = []
    for path, module in names.items():
        collector = _Collector(module, path.name == "__init__.py", known)
        collector.visit(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        edges.extend(collector.edges)
    return edges


def cycles(edges: Iterable[ImportEdge], depth: int) -> list[list[str]]:
    """The import-time cycles between groups of modules (names cut to their first `depth` parts): the
    strongly connected components, larger than one group, of the module-level import graph. Each cycle and
    the list are sorted. `import a.b.c` also runs `a` and `a.b`; that is not modelled, and needs not be at
    depth 2, where a package and its modules are one group."""
    graph: dict[str, set[str]] = defaultdict(set)
    for edge in edges:
        if edge.kind != "module":
            continue
        source = ".".join(edge.source.split(".")[:depth])
        target = ".".join(edge.target.split(".")[:depth])
        if source != target:
            graph[source].add(target)

    # Tarjan's algorithm, iterative (a deep import chain must not hit the recursion limit).
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    found: list[list[str]] = []
    for root in sorted(graph):
        if root in index:
            continue
        work: list[tuple[str, list[str]]] = [(root, sorted(graph[root]))]
        index[root] = low[root] = len(index)
        stack.append(root)
        on_stack.add(root)
        while work:
            node, pending = work[-1]
            if pending:
                nxt = pending.pop()
                if nxt not in index:
                    index[nxt] = low[nxt] = len(index)
                    stack.append(nxt)
                    on_stack.add(nxt)
                    work.append((nxt, sorted(graph.get(nxt, ()))))
                elif nxt in on_stack:
                    low[node] = min(low[node], index[nxt])
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == index[node]:
                component: list[str] = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component.append(member)
                    if member == node:
                        break
                if len(component) > 1:
                    found.append(sorted(component))
    return sorted(found)


@dataclass(frozen=True)
class DynamicImport:
    line: int
    literal: str | None  # the module name when it is a plain string literal; None when computed


_LOADERS = frozenset({"import_module", "__import__"})


def dynamic_imports(source: str) -> list[DynamicImport]:
    """Every call that imports a module by name (`importlib.import_module`, `__import__`), through any
    alias the file binds (`import importlib as il`, `from importlib import import_module as im`). Reached
    another way (`getattr(importlib, ...)`) it is not seen."""
    tree = ast.parse(source)
    modules = {"importlib", "builtins"}  # names bound to a module that has a loader
    loaders = {"__import__"}  # names bound to a loader itself
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in ("importlib", "builtins"):
                    modules.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module in ("importlib", "builtins"):
            for alias in node.names:
                if alias.name == "*":
                    loaders |= _LOADERS  # `from importlib import *` binds import_module
                elif alias.name in _LOADERS:
                    loaders.add(alias.asname or alias.name)
    found: list[DynamicImport] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_loader = (isinstance(func, ast.Name) and func.id in loaders) or (
            isinstance(func, ast.Attribute)
            and func.attr in _LOADERS
            and isinstance(func.value, ast.Name)
            and func.value.id in modules
        )
        if not is_loader:
            continue
        name = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "name"), None)
        relative = len(node.args) > 1 or any(k.arg == "package" for k in node.keywords)
        literal = name.value if isinstance(name, ast.Constant) and isinstance(name.value, str) else None
        found.append(DynamicImport(node.lineno, None if relative else literal))
    return found
