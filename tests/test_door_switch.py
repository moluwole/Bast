"""`Bast(doors=...)` (or `doors` in `config/app.py`): an app turns its REST or GraphQL door off, and what changes."""

import sys
from collections.abc import AsyncGenerator, Iterable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from starlette.routing import Route, WebSocketRoute
from starlette.types import ASGIApp, Receive, Scope, Send

from bast import Bast, Middleware, Settings
from bast.csrf import CrossSiteGuard
from bast.doors import ACTION_DOORS
from bast.errors import ConfigurationError
from bast.graphql import PATH as GRAPHQL_PATH
from bast.database import engine as bast_db
from bast.realtime import PATH as REALTIME_PATH
from bast.testing.database import test_database_url
from tests.support.mcp import body, build_toolbox, mcp_client, running

BARE = "tests.apps.bare"
QUOTE = {"symbol": "BAST", "quantity": 3}
QUOTE_QUERY = {"query": 'query { quote(symbol: "BAST", quantity: 3) }'}
CROSS_SITE = {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"}


def _bare(doors: Iterable[str] | None = None, middleware: list[object] | None = None) -> Bast:
    """The kernel-only app (one public action, no database) with the action `doors` given."""
    return Bast(modules=[BARE], features=[], settings=Settings(), doors=doors, middleware=middleware)


@asynccontextmanager
async def _client(app: Bast) -> AsyncGenerator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        yield client


class _Stamp:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self.app(scope, receive, send)


def test_action_doors_are_rest_and_graphql() -> None:
    assert ACTION_DOORS == ("rest", "graphql")


async def test_default_serves_both(fresh_process: None) -> None:
    app = _bare()
    assert app.doors == frozenset({"rest", "graphql"})
    async with _client(app) as c:
        assert (await c.post("/api/quote", json=QUOTE)).status_code == 200
        assert (await c.post("/graphql", json=QUOTE_QUERY)).status_code == 200


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE", "PUT"])
@pytest.mark.parametrize("path", ["/api", "/api/", "/api/quote", "/api/x/y/z"])
async def test_rest_off_api_is_404(path: str, method: str, fresh_process: None) -> None:
    app = _bare(["graphql"])
    async with _client(app) as c:
        response = await c.request(method, path, json=QUOTE if method != "GET" else None)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


async def test_rest_off_cross_site_post_is_404_not_403(fresh_process: None) -> None:
    app = _bare(["graphql"])
    async with _client(app) as c:
        response = await c.post("/api/quote", json=QUOTE, headers=CROSS_SITE)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


async def test_rest_off_graphql_and_health_still_served(fresh_process: None) -> None:
    app = _bare(["graphql"])
    async with _client(app) as c:
        g = await c.post("/graphql", json=QUOTE_QUERY)
        assert g.json()["data"]["quote"] == {"symbol": "BAST", "total": "7.50"}
        assert (await c.get("/health")).json() == {"status": "ok"}


async def test_rest_off_mcp_still_serves_tools(settings: Settings, fresh_process: None) -> None:
    app = build_toolbox(settings, doors=["graphql"])
    assert app.doors == frozenset({"graphql"})
    async with running(app), mcp_client(app) as client:
        called = await client.call_tool("echo", {"text": "hi"})
        assert called.is_error is False and body(called) == {"text": "hi"}
    async with _client(app) as c:
        assert (await c.post("/api/echo", json={"text": "hi"})).status_code == 404


async def test_graphql_off(fresh_process: None) -> None:
    app = _bare(["rest"])
    assert app.doors == frozenset({"rest"})
    async with _client(app) as c:
        refused = await c.post("/graphql", json=QUOTE_QUERY)
        assert refused.status_code == 404 and refused.json()["error"]["code"] == "not_found"
        assert (await c.post("/api/quote", json=QUOTE)).json() == {"symbol": "BAST", "total": "7.50"}
    assert GRAPHQL_PATH not in {route.path for route in app.routes if isinstance(route, Route)}


async def test_no_action_doors_mcp_only(settings: Settings, fresh_process: None) -> None:
    app = build_toolbox(settings, doors=[])
    assert app.doors == frozenset()
    assert app.served_doors == frozenset({"health", "mcp"})
    assert CrossSiteGuard not in [entry.cls for entry in app.middleware]
    async with running(app), mcp_client(app) as client:
        assert (await client.call_tool("echo", {"text": "hi"})).is_error is False


def test_served_doors_and_csrf_scope(fresh_process: None) -> None:
    app = _bare(["graphql"])
    assert app.served_doors == frozenset({"graphql", "health"})
    [guard] = [entry for entry in app.middleware if entry.cls is CrossSiteGuard]
    assert guard.doors == frozenset({"graphql"})


def test_default_served_doors_unchanged(fresh_process: None) -> None:
    app = _bare()
    assert app.served_doors == frozenset({"rest", "graphql", "health"})
    [guard] = [entry for entry in app.middleware if entry.cls is CrossSiteGuard]
    assert guard.doors == frozenset({"rest", "graphql"})


def test_middleware_on_turned_off_door_refused(fresh_process: None) -> None:
    with pytest.raises(ConfigurationError, match=r"door 'rest' is turned off in this app \(doors=\('graphql',\)\)"):
        _bare(["graphql"], middleware=[Middleware(_Stamp, doors=["rest"])])


def test_middleware_on_a_feature_door_still_says_feature_off(fresh_process: None) -> None:
    with pytest.raises(ConfigurationError, match=r"door 'mcp' is not served by this app \(its feature is off\)"):
        _bare(["graphql"], middleware=[Middleware(_Stamp, doors=["mcp"])])


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("graphql", r"Bast\(doors=\.\.\.\): doors must be a list of door names \(rest, graphql\), got 'graphql'"),
        (["health"], r"door 'health' cannot be turned off: /health is always served"),
        (["mcp"], r"door 'mcp' is served by the 'mcp' feature: turn it on or off in features"),
        (["storage"], r"door 'storage' is served by the 'storage' feature: turn it on or off in features"),
        (["realtime"], r"door 'realtime' is served by the 'realtime' feature: turn it on or off in features"),
        (["soap"], r"unknown door 'soap' \(the doors are rest, graphql\)"),
        (["rest", "rest"], r"door 'rest' is listed twice"),
        ([1], r"each door must be a door name, got 1"),
        ({"rest": 1}, r"doors must be a list of door names \(rest, graphql\), got \{'rest': 1\}"),
    ],
)
def test_bad_doors_refused(value: object, message: str, fresh_process: None) -> None:
    with pytest.raises(ConfigurationError, match=message):
        Bast(modules=[BARE], features=[], settings=Settings(), doors=value)  # pyright: ignore[reportArgumentType]  # untyped callers: what the check is for


def test_tuple_and_set_accepted(fresh_process: None) -> None:
    assert _bare(("graphql",)).doors == frozenset({"graphql"})
    assert _bare({"rest"}).doors == frozenset({"rest"})


@pytest.fixture
def doors_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A `doorsconfig` package whose `app.py` has no features and only the GraphQL door; never outlives the test."""
    package = tmp_path / "doorsconfig"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "app.py").write_text('features = []\ndoors = ["graphql"]\n')
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    try:
        yield package
    finally:
        for name in [n for n in sys.modules if n == "doorsconfig" or n.startswith("doorsconfig.")]:
            del sys.modules[name]


def test_doors_from_config_package(doors_config: Path, fresh_process: None) -> None:
    app = Bast(modules=[BARE], settings=Settings(), config_package="doorsconfig")
    assert app.doors == frozenset({"graphql"})
    assert Bast(modules=[BARE], settings=Settings(), config_package="doorsconfig", doors=["rest"]).doors == frozenset({"rest"})


def test_bad_doors_in_config_package_name_the_file(doors_config: Path, fresh_process: None) -> None:
    (doors_config / "app.py").write_text('features = []\ndoors = ["soap"]\n')
    with pytest.raises(ConfigurationError, match=r"doorsconfig/app\.py: unknown door 'soap'"):
        Bast(modules=[BARE], settings=Settings(), config_package="doorsconfig")


def test_features_in_code_without_config_package_read_no_doors(doors_config: Path, fresh_process: None) -> None:
    # The config package is importable, but features given in code read nothing from any config package.
    assert _bare().doors == frozenset({"rest", "graphql"})


SUBSCRIPTIONS = "tests.apps.subscriptionshop"
REALTIME_FEATURES = ("database", "auth", "organizations", "audit", "realtime")


@asynccontextmanager
async def _subscription_shop(tmp_path: Path, settings: Settings, doors: list[str] | None) -> AsyncGenerator[Bast]:
    """The subscription shop with `realtime` on the memory broker (built only: no tables, no requests)."""
    sys.modules.pop(SUBSCRIPTIONS, None)
    configured = settings.model_copy(
        update={"realtime_broker": "memory", "rate_limit_store": "memory", "database_url": test_database_url(tmp_path)}
    )
    app = Bast(modules=[SUBSCRIPTIONS], features=REALTIME_FEATURES, settings=configured, doors=doors)
    try:
        yield app
    finally:
        await app.database.engine.dispose()
        bast_db.reset()


def _websocket_paths(app: Bast) -> set[str]:
    return {route.path for route in app.routes if isinstance(route, WebSocketRoute)}


async def test_realtime_mounts_the_graphql_websocket_by_default(tmp_path: Path, settings: Settings, fresh_process: None) -> None:
    async with _subscription_shop(tmp_path, settings, None) as app:
        assert _websocket_paths(app) == {REALTIME_PATH, GRAPHQL_PATH}


async def test_graphql_off_with_realtime_has_no_graphql_websocket(tmp_path: Path, settings: Settings, fresh_process: None) -> None:
    async with _subscription_shop(tmp_path, settings, ["rest"]) as app:
        assert _websocket_paths(app) == {REALTIME_PATH}
