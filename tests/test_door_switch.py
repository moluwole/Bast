"""`Bast(doors=...)` (or `doors` in `config/app.py`): an app turns its REST or GraphQL door off, and what changes."""

import logging
import sys
from collections.abc import AsyncGenerator, Iterator, Sequence, Set
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.routing import Route, WebSocketRoute
from starlette.types import ASGIApp, Receive, Scope, Send

from bast import Bast, Middleware, Settings
from bast._context import context, system
from bast.csrf import CrossSiteGuard
from bast.database import engine as bast_db
from bast.doors import ACTION_DOORS, shown_doors
from bast.errors import ConfigurationError
from bast.graphql import PATH as GRAPHQL_PATH
from bast.graphql import GraphQLApp
from bast.hooks import get_hooks
from bast.realtime import PATH as REALTIME_PATH
from bast.testing import TestClient
from bast.testing.database import create_tables, drop_tables, test_database_url
from bast.testing.websocket import WebSocketRejected, connect
from bast.views import Page, form, page
from tests.subscriptions.conftest import RecordingBroker
from tests.support.mcp import body, build_toolbox, mcp_client, running

BARE = "tests.apps.bare"
QUOTE = {"symbol": "BAST", "quantity": 3}
QUOTE_QUERY = {"query": 'query { quote(symbol: "BAST", quantity: 3) { symbol total } }'}
CROSS_SITE = {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"}


def _bare(
    doors: Sequence[str] | Set[str] | None = None, middleware: list[object] | None = None, **settings: Any
) -> Bast:
    """The kernel-only app (one public action, no database) with the action `doors` given."""
    return Bast(modules=[BARE], features=[], settings=Settings(**settings), doors=doors, middleware=middleware)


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
    assert not [route for route in app.routes if isinstance(route, Route) and isinstance(route.endpoint, GraphQLApp)]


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
    assert _bare(frozenset({"graphql"})).doors == frozenset({"graphql"})


def test_a_generator_is_refused(fresh_process: None) -> None:
    with pytest.raises(ConfigurationError, match=r"Bast\(doors=\.\.\.\): doors must be a list of door names"):
        Bast(modules=[BARE], features=[], settings=Settings(), doors=(door for door in ["rest"]))  # pyright: ignore[reportArgumentType]  # untyped callers: what the check is for


def test_shown_doors_is_in_action_door_order() -> None:
    assert shown_doors({"graphql", "rest"}) == "doors=('rest', 'graphql')"
    assert shown_doors(frozenset()) == "doors=()"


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


def test_features_in_code_with_config_package_read_doors(doors_config: Path, fresh_process: None) -> None:
    app = Bast(modules=[BARE], features=[], settings=Settings(), config_package="doorsconfig")
    assert app.doors == frozenset({"graphql"})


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


async def test_a_real_graphql_websocket_is_refused_while_realtime_connects(
    tmp_path: Path, settings: Settings, fresh_process: None
) -> None:
    async with _subscription_shop(tmp_path, settings, ["rest"]) as app:
        await create_tables(app.database.engine)
        try:
            async with TestClient(app) as client:
                with pytest.raises(WebSocketRejected):
                    async with connect(app, GRAPHQL_PATH, subprotocols=["graphql-transport-ws"]):
                        pass
                async with client.websocket(authenticate=False):
                    pass
        finally:
            await drop_tables(app.database.engine)


# --- every method and form of a path on a door turned off ---------------------------------------------------


@pytest.mark.parametrize("method", ["HEAD", "OPTIONS"])
async def test_rest_off_head_and_options_are_404(method: str, fresh_process: None) -> None:
    async with _client(_bare(["graphql"])) as c:
        assert (await c.request(method, "/api/quote")).status_code == 404


async def test_rest_off_with_a_query_string_is_404(fresh_process: None) -> None:
    async with _client(_bare(["graphql"])) as c:
        response = await c.get("/api/quote?symbol=BAST&quantity=3")
    assert response.status_code == 404 and response.json()["error"]["code"] == "not_found"


async def test_graphql_off_with_the_ide_on_get_is_404(fresh_process: None) -> None:
    async with _client(_bare(["rest"], graphql_ide=True)) as c:
        response = await c.get("/graphql", headers={"Accept": "text/html"})
    assert response.status_code == 404 and response.json()["error"]["code"] == "not_found"


async def test_cors_preflight_to_a_door_turned_off_is_answered_as_for_any_path(fresh_process: None) -> None:
    origin = "https://app.example.com"
    app = _bare(["graphql"], cors_allowed_origins=[origin])
    preflight = {"Origin": origin, "Access-Control-Request-Method": "POST"}
    async with _client(app) as c:
        off = await c.options("/api/quote", headers=preflight)
        unknown = await c.options("/nope", headers=preflight)
        request = await c.post("/api/quote", json=QUOTE, headers={"Origin": origin})
    # CorsLayer answers a preflight before routing, for any path: the request itself is the 404.
    assert off.status_code == unknown.status_code == 204
    assert request.status_code == 404


def test_no_action_doors_with_storage_keeps_the_guard_on_storage(
    settings: Settings, tmp_path: Path, fresh_process: None
) -> None:
    store = settings.model_copy(update={"storage_root": str(tmp_path / "store")})
    app = Bast(features=["storage"], settings=store, doors=[])
    [guard] = [entry for entry in app.middleware if entry.cls is CrossSiteGuard]
    assert guard.doors == frozenset({"storage"})


# --- a views page with path parameters never catches a door turned off --------------------------------------

VIEWS_SECRET = "views-door-switch-secret-key-at-least-32-bytes"


def _pages(ran: list[str]) -> None:
    @page("/{name}")
    async def one(page: Page, name: str) -> Any:  # pyright: ignore[reportUnusedFunction]
        ran.append(f"page /{name}")
        return page.redirect("/")

    @page("/{a}/{b}")
    async def two(page: Page, a: str, b: str) -> Any:  # pyright: ignore[reportUnusedFunction]
        ran.append(f"page /{a}/{b}")
        return page.redirect("/")

    @form("/{name}")
    async def post_one(page: Page, name: str) -> Any:  # pyright: ignore[reportUnusedFunction]
        ran.append(f"form /{name}")
        return page.redirect("/")

    @form("/{a}/{b}")
    async def post_two(page: Page, a: str, b: str) -> Any:  # pyright: ignore[reportUnusedFunction]
        ran.append(f"form /{a}/{b}")
        return page.redirect("/")


def _views(doors: list[str]) -> Bast:
    from pydantic import SecretStr

    return Bast(modules=[BARE], features=["views"], settings=Settings(app_key=SecretStr(VIEWS_SECRET)), doors=doors)


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("path", ["/api", "/api/quote"])
async def test_rest_off_pages_never_catch_api(method: str, path: str, fresh_process: None) -> None:
    ran: list[str] = []
    _pages(ran)
    async with _client(_views(["graphql"])) as c:
        response = await c.request(method, path)
        assert (await c.get("/other")).status_code == 303  # the pages are there
    assert response.status_code == 404 and response.json()["error"]["code"] == "not_found"
    assert ran == ["page /other"]


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_graphql_off_pages_never_catch_graphql(method: str, fresh_process: None) -> None:
    ran: list[str] = []
    _pages(ran)
    async with _client(_views(["rest"])) as c:
        response = await c.request(method, "/graphql")
    assert response.status_code == 404 and response.json()["error"]["code"] == "not_found"
    assert ran == []


# --- GraphQL off with realtime: no GraphQL subscription message is queued ----------------------------------

CAPTURE = "tests.apps.subscriptioncapture"


@asynccontextmanager
async def _capture(tmp_path: Path, settings: Settings, doors: list[str]) -> AsyncGenerator[RecordingBroker]:
    sys.modules.pop(CAPTURE, None)
    configured = settings.model_copy(
        update={"realtime_broker": "memory", "rate_limit_store": "memory", "database_url": test_database_url(tmp_path)}
    )
    app = Bast(modules=[CAPTURE], features=REALTIME_FEATURES, settings=configured, doors=doors)
    engine = app.database.engine
    try:
        await create_tables(engine)
        async with TestClient(app):
            runtime = get_hooks().realtime
            assert runtime is not None and runtime.graphql_schema is None
            broker = RecordingBroker()
            runtime.broker = broker
            yield broker
    finally:
        try:
            await drop_tables(engine)
        finally:
            await engine.dispose()
            bast_db.reset()


async def test_graphql_off_queues_no_subscription_messages(tmp_path: Path, settings: Settings, fresh_process: None) -> None:
    from bast.organizations import Organization

    async with _capture(tmp_path, settings, ["rest"]) as broker:
        async with context(actor=system("setup"), org=None, label="setup"):
            org = Organization(name="acme", slug="acme")
            await org.save()
        note_cls = sys.modules[CAPTURE].Note
        async with context(actor=system("t"), org=org.id, label="t") as ctx:
            note = note_cls(text="a")
            await note.save()
            ctx.emit("alert.raised", {"level": 1})
        assert broker.changes == []


def test_graphql_off_warns_once_naming_the_subscriptions(
    tmp_path: Path, settings: Settings, caplog: pytest.LogCaptureFixture, fresh_process: None
) -> None:
    sys.modules.pop(SUBSCRIPTIONS, None)
    configured = settings.model_copy(
        update={"realtime_broker": "memory", "rate_limit_store": "memory", "database_url": test_database_url(tmp_path)}
    )
    with caplog.at_level(logging.WARNING, logger="bast"):
        Bast(modules=[SUBSCRIPTIONS], features=REALTIME_FEATURES, settings=configured, doors=["rest"])
    warnings = [record.getMessage() for record in caplog.records if "GraphQL door" in record.getMessage()]
    assert len(warnings) == 1
    assert "orderCreated" in warnings[0] and "not served" in warnings[0]
    bast_db.reset()


class _SeeRoute:
    """A middleware recording the route the router matched (what observability names a span by)."""

    seen: list[object] = []

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await self.app(scope, receive, send)
        finally:
            if scope["type"] == "http":
                _SeeRoute.seen.append(getattr(scope.get("route"), "path", None))


@pytest.mark.parametrize(("doors", "path"), [(["graphql"], "/api/quote"), (["graphql"], "/api"), (["rest"], "/graphql")])
async def test_a_closed_door_is_no_matched_route(fresh_process: None, doors: list[str], path: str) -> None:
    """A path of a door turned off is reported like any unknown path: no route template for telemetry."""
    _SeeRoute.seen = []
    app = _bare(doors=doors, middleware=[_SeeRoute])
    async with _client(app) as client:
        unknown = await client.get("/nope")
        closed = await client.post(path)
    assert unknown.status_code == closed.status_code == 404
    assert _SeeRoute.seen == [None, None]
