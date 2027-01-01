"""Bast's own import graph (`_imports.scan` over `src/bast`), read once per test session."""

from functools import cache

from tests.architecture._imports import ImportEdge, modules, scan
from tests.architecture._rules import SRC

ENGINES = ("sqlalchemy", "strawberry", "graphql", "cross_web", "starlette", "alembic", "granian")


@cache
def bast_imports() -> tuple[ImportEdge, ...]:
    return tuple(scan(SRC / "bast", "bast"))


@cache
def bast_modules() -> frozenset[str]:
    return frozenset(modules(SRC / "bast", "bast"))


def is_under(module: str, *packages: str) -> bool:
    """Whether `module` is one of `packages` or inside one of them."""
    return any(module == p or module.startswith(f"{p}.") for p in packages)


def describe(edge: ImportEdge) -> str:
    names = f" ({', '.join(edge.names)})" if edge.names else ""
    return f"{edge.source}:{edge.line} imports {edge.target}{names} [{edge.kind}]"
