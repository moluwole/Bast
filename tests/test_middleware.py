"""Request-layer middleware: ASGI middleware classes around every request, registered like `features`."""

import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from bast import Bast, ConfigurationError, Middleware, Settings
from bast import app as bast_app
from bast.csrf import CrossSiteGuard
from bast.hooks import Hooks

BARE = "tests.apps.bare"
QUOTE = {"symbol": "BAST", "quantity": 3}

entered: list[str] = []
"""The name of each `Tag` a request passed through, in the order it entered them."""


class Tag:
    """Appends `name` to `entered` on entry; adds header `x-tag-<name>` to the response."""

    def __init__(self, app: Any, name: str = "tag") -> None:
        self.app = app
        self.name = name

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        entered.append(self.name)

        async def tagged(message: Any) -> None:
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", []), (f"x-tag-{self.name}".encode(), b"1")]}
            await send(message)

        await self.app(scope, receive, tagged)


class Plain(Tag):
    """A Tag needing no options: an entry given as the class itself."""

    def __init__(self, app: Any) -> None:
        super().__init__(app, "plain")


class Boom:
    """Raises inside every HTTP request."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            raise RuntimeError("middleware broke")
        await self.app(scope, receive, send)


class Unbuildable:
    def __init__(self, app: Any) -> None:
        raise RuntimeError("cannot build")


@pytest.fixture(autouse=True)
def _cleared(fresh_process: None) -> Iterator[None]:
    entered.clear()
    yield
    entered.clear()


def build(**kwargs: Any) -> Bast:
    kwargs.setdefault("features", [])
    return Bast(modules=[BARE], settings=Settings(), **kwargs)


@asynccontextmanager
async def client_for(app: Bast) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def with_feature_middleware(monkeypatch: pytest.MonkeyPatch, *entries: Middleware) -> None:
    """Have the modules' install add `entries` to `Hooks.middleware`, as a feature module would."""
    install = bast_app.install_modules

    def installing(features: frozenset[str], app: Bast) -> Hooks:
        hooks = install(features, app)
        hooks.middleware = (*hooks.middleware, *entries)
        return hooks

    monkeypatch.setattr(bast_app, "install_modules", installing)


async def test_class_entry_wraps_every_request() -> None:
    app = build(middleware=[Plain])
    async with client_for(app) as c:
        health = await c.get("/health")
        quote = await c.post("/api/quote", json=QUOTE)
    assert health.status_code == 200 and health.headers["x-tag-plain"] == "1"
    assert quote.status_code == 200 and quote.headers["x-tag-plain"] == "1"
    assert app.middleware[0].cls is CrossSiteGuard  # the built-in feature middleware, on by default
    assert app.middleware[1:] == (Middleware(Plain),)


async def test_first_listed_is_outermost() -> None:
    app = build(middleware=[Middleware(Tag, name="a"), Middleware(Tag, name="b")])
    async with client_for(app) as c:
        await c.get("/health")
    assert entered == ["a", "b"]


async def test_feature_middleware_is_outside_the_apps(monkeypatch: pytest.MonkeyPatch) -> None:
    with_feature_middleware(monkeypatch, Middleware(Tag, name="feature"))
    app = build(middleware=[Middleware(Tag, name="app")])
    async with client_for(app) as c:
        await c.get("/health")
    assert entered == ["feature", "app"]
    # the built-in cross-site guard is the innermost feature middleware, outside the app's
    assert app.middleware[0] == Middleware(Tag, name="feature") and app.middleware[1].cls is CrossSiteGuard
    assert app.middleware[2:] == (Middleware(Tag, name="app"),)


async def test_doors_match_paths_exactly() -> None:
    app = build(middleware=[Middleware(Tag, name="r", doors=("rest",))])
    async with client_for(app) as c:
        assert (await c.post("/api/quote", json=QUOTE)).headers.get("x-tag-r") == "1"
        for response in [
            await c.get("/health"),
            await c.post("/graphql", json={"query": "{ __typename }"}),
            await c.get("/apix"),
            await c.get("/nowhere"),
        ]:
            assert "x-tag-r" not in response.headers
    assert entered == ["r"]


async def test_rest_door_includes_the_exact_api_path() -> None:
    app = build(middleware=[Middleware(Tag, name="r", doors=("rest",))])
    async with client_for(app) as c:
        assert (await c.get("/api")).headers.get("x-tag-r") == "1"


async def test_doors_match_the_route_path_under_a_root_path() -> None:
    app = build(middleware=[Middleware(Tag, name="r", doors=("rest",))])
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False, root_path="/prefix")
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        quote = await c.post("/prefix/api/quote", json=QUOTE)
        health = await c.get("/prefix/health")
    assert quote.status_code == 200 and quote.headers.get("x-tag-r") == "1"
    assert health.status_code == 200 and "x-tag-r" not in health.headers


async def test_feature_door_is_matched_when_served() -> None:
    app = build(features=["mcp"], middleware=[Middleware(Tag, name="m", doors=("mcp",))])
    async with client_for(app) as c:
        assert (await c.get("/mcp")).headers.get("x-tag-m") == "1"
        assert "x-tag-m" not in (await c.get("/health")).headers


async def test_health_door_is_matched_exactly() -> None:
    app = build(middleware=[Middleware(Tag, name="h", doors=("health",))])
    async with client_for(app) as c:
        assert (await c.get("/health")).headers.get("x-tag-h") == "1"
        assert "x-tag-h" not in (await c.get("/healthz")).headers
        assert "x-tag-h" not in (await c.post("/api/quote", json=QUOTE)).headers


async def test_storage_door_is_matched_by_prefix(tmp_path: Path) -> None:
    settings = Settings(app_key=SecretStr("middleware-tests-secret-key-at-least-32-bytes"), storage_root=str(tmp_path))
    app = Bast(
        modules=[BARE], features=["storage"], settings=settings, middleware=[Middleware(Tag, name="s", doors=("storage",))]
    )
    async with client_for(app) as c:
        assert (await c.get("/storage/local/a.txt")).headers.get("x-tag-s") == "1"  # refused unsigned, but seen
        assert "x-tag-s" not in (await c.get("/storagex")).headers
        assert "x-tag-s" not in (await c.get("/health")).headers


@pytest.mark.parametrize("doors", [("rest", 1), (["rest"],)])
def test_non_string_door_is_refused(doors: tuple[Any, ...]) -> None:
    with pytest.raises(ConfigurationError, match="Tag"):
        Middleware(Tag, doors=doors)


class ScopeTypes:
    def __init__(self, app: Any, seen: list[str]) -> None:
        self.app = app
        self.seen = seen

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        self.seen.append(scope["type"])
        await self.app(scope, receive, send)


async def test_lifespan_reaches_unscoped_only() -> None:
    unscoped: list[str] = []
    scoped: list[str] = []
    app = build(
        middleware=[Middleware(ScopeTypes, seen=unscoped), Middleware(ScopeTypes, doors=("health",), seen=scoped)]
    )
    sent: list[str] = []
    messages = iter([{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}])

    async def receive() -> dict[str, str]:
        return next(messages)

    async def send(message: dict[str, str]) -> None:
        sent.append(message["type"])

    await app({"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send)
    assert sent == ["lifespan.startup.complete", "lifespan.shutdown.complete"]
    assert unscoped == ["lifespan"] and scoped == []
    async with client_for(app) as c:
        await c.get("/health")
    assert unscoped == ["lifespan", "http"] and scoped == ["http"]


def test_unknown_door_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="'soap'"):
        build(middleware=[Middleware(Tag, doors=("soap",))])


def test_unserved_door_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="'mcp'"):
        build(middleware=[Middleware(Tag, doors=("mcp",))])


def test_non_class_entry_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="42"):
        build(middleware=[42])


def test_non_callable_cls_is_refused() -> None:
    with pytest.raises(ConfigurationError, match="'nope'"):
        build(middleware=[Middleware("nope")])  # pyright: ignore[reportArgumentType]


def test_failing_constructor_raises_at_build() -> None:
    with pytest.raises(ConfigurationError, match="Unbuildable.*failed to build: cannot build") as raised:
        build(middleware=[Unbuildable])
    assert isinstance(raised.value.__cause__, RuntimeError)


def test_failing_feature_constructor_raises_at_build(monkeypatch: pytest.MonkeyPatch) -> None:
    with_feature_middleware(monkeypatch, Middleware(Unbuildable))
    with pytest.raises(ConfigurationError, match="Unbuildable.*failed to build: cannot build") as raised:
        build()
    assert isinstance(raised.value.__cause__, RuntimeError)


def test_failing_scoped_constructor_names_the_entry() -> None:
    with pytest.raises(ConfigurationError, match="Unbuildable.*failed to build: cannot build"):
        build(middleware=[Middleware(Unbuildable, doors=("rest",))])


def test_option_values_are_not_shown() -> None:
    entry = Middleware(Tag, doors=("mcp",), secret_key="S3CR3T")  # mcp is not served: the build fails
    assert repr(entry) == "Middleware(Tag, doors=('mcp',), secret_key=...)"
    with pytest.raises(ConfigurationError) as raised:
        build(middleware=[entry])
    assert "S3CR3T" not in str(raised.value)
    assert "secret_key=..." in str(raised.value)


@pytest.mark.parametrize("entries", [Plain, Middleware(Plain), lambda app: app, 42])
def test_single_entry_not_in_a_list_is_refused(entries: Any) -> None:
    with pytest.raises(ConfigurationError, match="middleware must be a list"):
        build(middleware=entries)


async def test_error_in_middleware_is_a_json_500() -> None:
    app = build(middleware=[Boom])
    async with client_for(app) as c:
        r = await c.get("/health")
    assert r.status_code == 500
    assert r.json()["error"]["code"] == "internal_error"


async def test_feature_middleware_sees_the_500(monkeypatch: pytest.MonkeyPatch) -> None:
    with_feature_middleware(monkeypatch, Middleware(Tag, name="feature"))
    app = build(middleware=[Boom])
    async with client_for(app) as c:
        r = await c.get("/health")
    assert r.status_code == 500 and r.headers["x-tag-feature"] == "1"


# --- config/app.py ------------------------------------------------------------------------------------

CONFIG_APP = '''
features = []


class FromConfig:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        async def tagged(message):
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", []), (b"x-config", b"1")]}
            await send(message)

        await self.app(scope, receive, tagged)


async def from_config(call, call_next):
    return await call_next()


middleware = [FromConfig]
action_middleware = [from_config]
'''


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """`config/app.py` in a temporary working directory; `config` modules never outlive the test."""
    saved = {name: m for name, m in sys.modules.items() if name == "config" or name.startswith("config.")}
    for name in saved:
        del sys.modules[name]
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "__init__.py").write_text("")
    (tmp_path / "config" / "app.py").write_text(CONFIG_APP)
    monkeypatch.chdir(tmp_path)
    try:
        yield
    finally:
        for name in [n for n in sys.modules if n == "config" or n.startswith("config.")]:
            del sys.modules[name]
        sys.modules.update(saved)


def _action_names(app: Bast) -> list[str]:
    return [getattr(entry, "__name__", "") for entry in app._action_entries]  # pyright: ignore[reportPrivateUsage]


async def test_config_lists_are_read(config: None) -> None:
    app = Bast(modules=[BARE], settings=Settings())
    async with client_for(app) as c:
        assert (await c.get("/health")).headers.get("x-config") == "1"
    assert _action_names(app) == ["from_config"]


async def test_given_empty_list_skips_config(config: None) -> None:
    app = Bast(modules=[BARE], settings=Settings(), middleware=[])
    async with client_for(app) as c:
        assert "x-config" not in (await c.get("/health")).headers
    assert [entry.cls for entry in app.middleware] == [CrossSiteGuard]  # only the built-in guard
    # Each list is independent: the action list is still read from config.
    assert _action_names(app) == ["from_config"]


async def test_features_in_code_without_config_package_read_no_config(config: None) -> None:
    app = build()
    async with client_for(app) as c:
        assert "x-config" not in (await c.get("/health")).headers
    assert [entry.cls for entry in app.middleware] == [CrossSiteGuard] and _action_names(app) == []


async def test_config_package_given_with_features_is_read(config: None) -> None:
    app = build(config_package="config")
    async with client_for(app) as c:
        assert (await c.get("/health")).headers.get("x-config") == "1"


def test_config_middleware_must_be_a_list(tmp_path: Path, config: None) -> None:
    (tmp_path / "config" / "app.py").write_text("features = []\nmiddleware = 'oops'\n")
    with pytest.raises(ConfigurationError, match="middleware"):
        Bast(modules=[BARE], settings=Settings())


def test_no_middleware_means_no_change() -> None:
    """No middleware at all (the built-in cross-site guard off too): the app is served unwrapped."""
    app = Bast(modules=[BARE], features=[], settings=Settings(csrf_protection=False))
    assert app.middleware == ()
    assert app._asgi is app._starlette  # pyright: ignore[reportPrivateUsage]
