"""The hidden engines stay hidden: each is imported only by the modules named for it (every import
counts, inside functions and type-only ones too), and code written the way users write Bast imports none.

See `tests/architecture/__init__.py`: do not edit these lists to make a change pass.
"""

import re
from pathlib import Path

import pytest

from archunitpython import extract_graph

from tests.architecture._bast import bast_imports, describe, is_under
from tests.architecture._imports import dynamic_imports
from tests.architecture._rules import REPO, SRC, engine_imports_outside

# Module names are relative to `bast`; a package name (`database`) covers the whole package.
SQLALCHEMY = (
    "database",
    "models",
    "_context",  # type hints only
    "auth.actions",
    "auth.policies",
    "auth.request",
    "auth.verification",
    "cache.invalidation",
    "cli",  # migrations and the database commands, inside the commands
    "jobs.scheduler",
    "mcp.tokens",
    "modules.observability",
    "notifications.actions",
    "notifications.sending",
    "oauth.accounts",
    "oauth.authorize",
    "oauth.consent",
    "oauth.step",
    "oauth.token",
    "observability.pool",
    "observability.ready",
    "organizations.actions",
    "organizations.backfill",
    "organizations.request",
    "realtime.runtime",  # the existence check behind a lost subscription (never sent to anyone)
    "search.database",
    "search.indexing",
    "search.sql",
    "search.tables",
    "testing.database",
    "testing.pytest",
    "views.sessions",
)

STRAWBERRY = (
    "app",
    "graphql",
    "_graphql_shape",
    "_graphql_subscriptions",
    "realtime.runtime",  # type hints only
    "testing.graphql_docs",
)

# graphql-core, the GraphQL implementation Strawberry is built on.
GRAPHQL_CORE = (
    "graphql",
    "_graphql_shape",
    "_graphql_subscriptions",
    "realtime.graphql_ws",
    "testing.graphql_docs",
)

CROSS_WEB = ("graphql",)  # Strawberry raises cross-web's HTTPException without re-exporting it

STARLETTE = (
    "app",
    "doors",
    "rest",
    "graphql",
    "body_limit",
    "cors",
    "csrf",
    "middleware",
    "hooks",  # type hints only
    "auth.request",
    "cache.http",
    "mcp.door",
    "mcp.tokens",
    "modules.mcp",
    "modules.realtime",
    "oauth.authorize",
    "oauth.metadata",
    "oauth.step",
    "oauth.token",
    "observability.http",
    "observability.ready",
    "organizations.request",
    "realtime.connection",
    "realtime.graphql_ws",
    "realtime.runtime",
    "storage.routes",
    "testing.acting",
    "testing.client",
    "testing.websocket",
    "uploads.multipart",
    "views.install",
    "views.pages",
    "views.static",
)

ALEMBIC = ("cli", "models.migrate", "organizations.backfill", "search.migration")
GRANIAN = ("cli",)

RULES = {
    "sqlalchemy": SQLALCHEMY,
    "strawberry": STRAWBERRY,
    "graphql": GRAPHQL_CORE,
    "cross_web": CROSS_WEB,
    "starlette": STARLETTE,
    "alembic": ALEMBIC,
    "granian": GRANIAN,
}

ENGINES = sorted(RULES)

# (engine, module): allowed for type hints only; a running import is a violation.
TYPE_ONLY = {("sqlalchemy", "_context"), ("starlette", "hooks"), ("strawberry", "realtime.runtime")}

# Code written the way users write Bast: the example apps and the apps the test suite serves.
USER_CODE = [(REPO, "examples"), (REPO / "tests", "apps")]


@pytest.mark.parametrize("engine", ENGINES)
def test_engine_is_imported_only_where_named(engine: str) -> None:
    assert engine_imports_outside(engine, RULES[engine]) == []


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize(("root", "package"), USER_CODE, ids=["examples", "tests.apps"])
def test_user_code_imports_no_engine(engine: str, root: Path, package: str) -> None:
    assert engine_imports_outside(engine, allowed=(), root=root, package=package) == []


@pytest.mark.parametrize("engine", ENGINES)
def test_every_allowed_module_still_imports_the_engine(engine: str) -> None:
    importing = {e.source for e in bast_imports() if is_under(e.target, engine)}
    stale = [m for m in RULES[engine] if not any(is_under(s, f"bast.{m}") for s in importing)]
    assert stale == [], f"these no longer import {engine}: remove them from its list: {stale}"


@pytest.mark.parametrize(("engine", "module"), sorted(TYPE_ONLY))
def test_type_only_engine_imports_stay_type_only(engine: str, module: str) -> None:
    edges = [e for e in bast_imports() if e.source == f"bast.{module}" and is_under(e.target, engine)]
    assert edges, f"bast.{module} no longer imports {engine}: remove it from its list and TYPE_ONLY"
    assert [describe(e) for e in edges if e.kind != "type_checking"] == []


IGNORE_DIRECTIVE = re.compile(r"archunit[-:]\s*ignore", re.IGNORECASE)


def test_no_source_switches_the_engine_rules_off() -> None:
    # ArchUnitPython skips an import marked `# archunit: ignore` (or `archunit-ignore`).
    roots = (REPO / "src" / "bast", REPO / "examples", REPO / "tests" / "apps")
    files = [f for root in roots for f in root.rglob("*.py")]
    assert len(files) > 100
    marked = [
        f"{f.relative_to(REPO)}:{n}"
        for f in files
        for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1)
        if IGNORE_DIRECTIVE.search(line)
    ]
    assert marked == []


def test_archunitpython_reads_every_file() -> None:
    # It skips files a `.archignore` lists, and folders named build, dist, venv, .env, node_modules or
    # *.egg-info: none may hide a file of Bast or of the user-style apps from the engine rules.
    ignores = [p for root in (REPO, SRC, REPO / "tests", REPO / "examples") for p in root.glob("**/.archignore")]
    assert [str(p.relative_to(REPO)) for p in ignores if ".venv" not in p.parts] == []
    for root, package in [(SRC, "bast"), *USER_CODE]:
        files = {str(p) for p in (root / package).rglob("*.py")}
        read = {edge.source for edge in extract_graph(str(root))}
        assert sorted(files - read) == []


def _module(path: Path) -> str:
    parts = path.relative_to(SRC).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def test_no_engine_is_imported_by_name_outside_its_modules() -> None:
    # importlib.import_module("sqlalchemy") through an alias is invisible to ArchUnitPython.
    misplaced = [
        f"{_module(path)}:{call.line} imports {call.literal!r} by name"
        for path in sorted((SRC / "bast").rglob("*.py"))
        for call in dynamic_imports(path.read_text(encoding="utf-8"))
        if call.literal is not None
        and call.literal.split(".")[0] in RULES
        and not is_under(_module(path), *(f"bast.{m}" for m in RULES[call.literal.split(".")[0]]))
    ]
    assert misplaced == []


@pytest.mark.parametrize(("root", "package"), USER_CODE, ids=["examples", "tests.apps"])
def test_user_code_imports_no_engine_by_name(root: Path, package: str) -> None:
    # The aliased forms ArchUnitPython does not see (`import importlib as il; il.import_module(...)`).
    named = [
        f"{path.relative_to(REPO)}:{call.line} imports {call.literal!r} by name"
        for path in sorted((root / package).rglob("*.py"))
        for call in dynamic_imports(path.read_text(encoding="utf-8"))
        if call.literal is not None and call.literal.split(".")[0] in RULES
    ]
    assert named == []
