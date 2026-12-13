"""The hidden engines stay hidden: each is imported only by the modules named for it (every import
counts, inside functions and type-only ones too), and code written the way users write Bast imports none.

See `tests/architecture/__init__.py`: do not edit these lists to make a change pass.
"""

from pathlib import Path

import pytest

from tests.architecture._rules import REPO, engine_imports_outside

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
    "graphql",  # only `DBAPIError`, to tell a statement timeout from other errors (see test_doors.py)
    "jobs.scheduler",
    "mcp.tokens",
    "modules.observability",
    "notifications.actions",
    "notifications.sending",
    "observability.pool",
    "observability.ready",
    "organizations.actions",
    "organizations.backfill",
    "organizations.request",
    "realtime.runtime",  # the existence check behind a lost subscription (never sent to anyone)
    "testing.database",
    "testing.pytest",
    "views.sessions",
)

# Strawberry, the GraphQL core it is built on, and cross-web (whose HTTPException Strawberry raises).
GRAPHQL_ENGINE = (
    "app",
    "graphql",
    "_graphql_shape",
    "_graphql_subscriptions",
    "realtime.graphql_ws",
    "realtime.runtime",  # type hints only
    "testing.graphql_docs",
)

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

ALEMBIC = ("cli", "models.migrate", "organizations.backfill")
GRANIAN = ("cli",)

RULES = {
    "sqlalchemy": SQLALCHEMY,
    "strawberry": GRAPHQL_ENGINE,
    "graphql": GRAPHQL_ENGINE,
    "cross_web": GRAPHQL_ENGINE,
    "starlette": STARLETTE,
    "alembic": ALEMBIC,
    "granian": GRANIAN,
}

ENGINES = sorted(RULES)

# Code written the way users write Bast: the example apps and the apps the test suite serves.
USER_CODE = [(REPO, "examples"), (REPO / "tests", "apps")]


@pytest.mark.parametrize("engine", ENGINES)
def test_engine_is_imported_only_where_named(engine: str) -> None:
    assert engine_imports_outside(engine, RULES[engine]) == []


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize(("root", "package"), USER_CODE, ids=["examples", "tests.apps"])
def test_user_code_imports_no_engine(engine: str, root: Path, package: str) -> None:
    assert engine_imports_outside(engine, allowed=(), root=root, package=package) == []
