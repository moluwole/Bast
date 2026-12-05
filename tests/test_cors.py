"""CORS settings and origin rules."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from bast import Bast
from bast.cors import CorsLayer, cors_config, parse_origin
from bast.errors import ConfigurationError
from bast.rest import unhandled_exception_handler
from bast.settings import Settings
from bast.mcp import PATH as MCP_PATH
from bast.storage import disk
from tests.support.mcp import build_toolbox, running


def test_closed_by_default() -> None:
    assert cors_config(Settings()) is None


@pytest.mark.parametrize(
    "origin,expected",
    [
        ("https://app.example.com", True),
        ("HTTPS://App.Example.com:443", True),
        ("https://app.example.com:8443", False),
        ("http://app.example.com", False),
        ("https://pr-1.preview.example.com", True),
        ("https://a.b.preview.example.com", False),
        ("https://preview.example.com", False),
        ("http://localhost:5173", True),
        ("null", False),
        ("https://app.example.com/", False),
        ("https://app.example.com:", False),
    ],
)
def test_allows(origin: str, expected: bool) -> None:
    config = cors_config(
        Settings(cors_allowed_origins=["https://app.example.com", "https://*.preview.example.com", "http://localhost:5173"])
    )
    assert config is not None and config.allows(origin) is expected


@pytest.mark.parametrize(
    "entry",
    [
        "app.example.com",
        "ftp://a.example.com",
        "https://a.example.com/",
        "https://a.example.com/x",
        "https://a.example.com?q=1",
        "https://u@a.example.com",
        "https://a.*.example.com",
        "https://*example.com",
        "https://*.com",
        "*.example.com",
        "https://*",
        "https://a.example.com:",
    ],
)
def test_bad_origin_entries_refused(entry: str) -> None:
    with pytest.raises(ConfigurationError, match="CORS_ALLOWED_ORIGINS") as caught:
        cors_config(Settings(cors_allowed_origins=[entry]))
    assert entry in str(caught.value)


def test_star_allows_any_http_origin_and_warns(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="bast"):
        config = cors_config(Settings(cors_allowed_origins=["*"]))
    assert config is not None and config.allows("https://anything.example") and not config.allows("null")
    assert "every origin" in caplog.text


def test_organization_header_always_allowed() -> None:
    config = cors_config(
        Settings(cors_allowed_origins=["*"], cors_allowed_headers=["Authorization"], organization_header="X-Tenant")
    )
    assert config is not None
    assert config.headers == {"authorization", "x-tenant"}
    assert config.allow_headers == "Authorization, X-Tenant"


def test_defaults() -> None:
    config = cors_config(Settings(cors_allowed_origins=["*"]))
    assert config is not None
    assert config.allow_methods == "GET, POST, PUT, PATCH, DELETE"
    assert config.allow_headers == "Authorization, Content-Type, X-Organization"
    assert config.expose_headers == "Retry-After" and config.max_age == "600"


def test_lists_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "https://a.example.com, https://*.b.example.com,")
    monkeypatch.setenv("CORS_ALLOWED_METHODS", "get,post")
    settings = Settings(_env_file=None)
    assert settings.cors_allowed_origins == ["https://a.example.com", "https://*.b.example.com"]
    config = cors_config(settings)
    assert config is not None and config.methods == {"GET", "POST"} and config.allow_methods == "GET, POST"
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "")
    assert cors_config(Settings(_env_file=None)) is None


def test_json_list_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", ' ["https://a.example.com","https://b.example.com"]')
    assert Settings(_env_file=None).cors_allowed_origins == ["https://a.example.com", "https://b.example.com"]


@pytest.mark.parametrize("value", ['["https://a.example.com",', '["a", 1]', '[["a"]]', "[null]"])
def test_bad_json_list_refused(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_max_age_cannot_be_negative() -> None:
    with pytest.raises(ValidationError):
        Settings(cors_max_age=-1)


@pytest.mark.parametrize(
    "value,expected",
    [
        ("https://a.example.com", ("https", "a.example.com", 443)),
        ("HTTP://A.Example.com", ("http", "a.example.com", 80)),
        ("http://localhost:5173", ("http", "localhost", 5173)),
        ("null", None),
        ("", None),
        ("ftp://a.example.com", None),
        ("https://a.example.com/x", None),
        ("https://u@a.example.com", None),
        ("https://a.example.com#f", None),
        ("https://a.example.com:notaport", None),
    ],
)
def test_parse_origin(value: str, expected: tuple[str, str, int] | None) -> None:
    assert parse_origin(value) == expected


# --- the layer, on every door ----------------------------------------------------------------------------

ORIGIN = "https://app.example.com"
BARE = "tests.apps.bare"
PREFLIGHT = {"Origin": ORIGIN, "Access-Control-Request-Method": "POST"}


def _cors_app(*modules: str, **settings: Any) -> Bast:
    return Bast(
        modules=[BARE, *modules], features=[], settings=Settings(cors_allowed_origins=[ORIGIN], graphql_ide=True, **settings)
    )


@asynccontextmanager
async def _client(app: ASGIApp, *, raise_app_exceptions: bool = True) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=raise_app_exceptions)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


def _cors_headers(response: httpx.Response) -> dict[str, str]:
    return {name: value for name, value in response.headers.items() if name.startswith("access-control-")}


def _vary(response: httpx.Response) -> list[str]:
    return [item.strip().lower() for item in response.headers.get("vary", "").split(",") if item.strip()]


async def test_preflight_allowed_rest(fresh_process: None) -> None:
    headers = {**PREFLIGHT, "Access-Control-Request-Headers": "authorization , X-ORGANIZATION, content-type"}
    async with _client(_cors_app()) as client:
        response = await client.options("/api/quote", headers=headers)
    assert response.status_code == 204 and response.content == b""
    assert response.headers["access-control-allow-origin"] == ORIGIN
    assert response.headers["access-control-allow-methods"] == "GET, POST, PUT, PATCH, DELETE"
    assert response.headers["access-control-allow-headers"] == "Authorization, Content-Type, X-Organization"
    assert response.headers["access-control-max-age"] == "600"
    assert "access-control-allow-credentials" not in response.headers
    assert _vary(response) == ["origin", "access-control-request-method", "access-control-request-headers"]


@pytest.mark.parametrize(
    "headers",
    [
        {**PREFLIGHT, "Origin": "https://evil.example"},
        {**PREFLIGHT, "Access-Control-Request-Method": "CONNECT"},
        {**PREFLIGHT, "Access-Control-Request-Headers": "Authorization, X-Other"},
    ],
    ids=["origin", "method", "header"],
)
async def test_preflight_refused(fresh_process: None, headers: dict[str, str]) -> None:
    async with _client(_cors_app()) as client:
        response = await client.options("/api/quote", headers=headers)
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "forbidden"
    assert "access-control-allow-origin" not in response.headers
    assert not [name for name in _cors_headers(response) if name.startswith("access-control-allow-")]
    assert _vary(response) == ["origin", "access-control-request-method", "access-control-request-headers"]


async def test_options_without_preflight_headers_is_405(fresh_process: None) -> None:
    async with _client(_cors_app()) as client:
        response = await client.options("/api/quote", headers={"Origin": ORIGIN})
    assert response.status_code == 405
    assert response.headers["access-control-allow-origin"] == ORIGIN


async def test_actual_request_gets_headers_rest(fresh_process: None) -> None:
    async with _client(_cors_app()) as client:
        response = await client.post("/api/quote", json={"symbol": "BAST", "quantity": 3}, headers={"Origin": ORIGIN})
    assert response.status_code == 200 and response.json() == {"symbol": "BAST", "total": "7.50"}
    assert response.headers["access-control-allow-origin"] == ORIGIN
    assert response.headers["access-control-expose-headers"] == "Retry-After"
    assert "origin" in _vary(response)


async def test_graphql_and_graphiql_get_headers(fresh_process: None) -> None:
    query = {"query": 'query { quote(symbol: "BAST", quantity: 3) }'}
    async with _client(_cors_app()) as client:
        posted = await client.post("/graphql", json=query, headers={"Origin": ORIGIN})
        ide = await client.get("/graphql", headers={"Origin": ORIGIN, "Accept": "text/html"})
        preflight = await client.options(
            "/graphql", headers={**PREFLIGHT, "Access-Control-Request-Headers": "Content-Type"}
        )
    assert posted.status_code == 200 and posted.json()["data"]["quote"]["total"] == "7.50"
    assert ide.status_code == 200
    assert posted.headers["access-control-allow-origin"] == ide.headers["access-control-allow-origin"] == ORIGIN
    assert preflight.status_code == 204 and preflight.headers["access-control-allow-origin"] == ORIGIN


async def test_health_gets_headers(fresh_process: None) -> None:
    async with _client(_cors_app()) as client:
        response = await client.get("/health", headers={"Origin": ORIGIN})
    assert response.status_code == 200 and response.headers["access-control-allow-origin"] == ORIGIN


async def test_errors_get_headers(fresh_process: None) -> None:
    app = _cors_app("tests.apps.cors_boom")
    async with _client(app, raise_app_exceptions=False) as client:
        missing = await client.get("/api/nope", headers={"Origin": ORIGIN})
        wrong_method = await client.delete("/health", headers={"Origin": ORIGIN})
        failed = await client.post("/api/boom", json={}, headers={"Origin": ORIGIN})
    assert (missing.status_code, wrong_method.status_code, failed.status_code) == (404, 405, 500)
    for response in (missing, wrong_method, failed):
        assert response.headers["access-control-allow-origin"] == ORIGIN
        assert "origin" in _vary(response)
    assert failed.json()["error"]["code"] == "internal_error"


async def test_disallowed_origin_gets_vary_only(fresh_process: None) -> None:
    async with _client(_cors_app()) as client:
        response = await client.get("/health", headers={"Origin": "https://evil.example"})
    assert response.status_code == 200
    assert _cors_headers(response) == {}
    assert "origin" in _vary(response)


async def test_no_origin_response_untouched(fresh_process: None) -> None:
    async with _client(_cors_app()) as client:
        response = await client.post("/api/quote", json={"symbol": "BAST", "quantity": 1})
    assert response.status_code == 200
    assert _cors_headers(response) == {}
    assert "origin" not in _vary(response)


async def test_closed_app_unchanged(fresh_process: None) -> None:
    app = Bast(modules=[BARE], features=[], settings=Settings())
    async with _client(app) as client:
        response = await client.options("/api/quote", headers=PREFLIGHT)
        served = await client.get("/health", headers={"Origin": ORIGIN})
    assert response.status_code == 405 and _cors_headers(response) == {}
    assert _cors_headers(served) == {} and "origin" not in _vary(served)
    assert app._asgi is app._starlette  # pyright: ignore[reportPrivateUsage]


class _Inner:
    """A fake inner ASGI app: records the paths it is called with and answers 200 with `headers`."""

    def __init__(self, headers: list[tuple[bytes, bytes]] | None = None) -> None:
        self.paths: list[str] = []
        self.headers = headers or []

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.paths.append(scope["path"])
        start: Message = {"type": "http.response.start", "status": 200, "headers": [*self.headers]}
        await send(start)
        await send({"type": "http.response.body", "body": b"ok"})


def _layer(inner: ASGIApp) -> CorsLayer:
    config = cors_config(Settings(cors_allowed_origins=[ORIGIN]))
    assert config is not None
    return CorsLayer(inner, config)


async def test_mcp_paths_skipped() -> None:
    inner = _Inner()
    async with _client(_layer(inner)) as client:
        preflight = await client.options("/mcp", headers=PREFLIGHT)
        posted = await client.post("/mcp/x", headers={"Origin": ORIGIN})
        near = await client.get("/mcpx", headers={"Origin": ORIGIN})
    assert inner.paths == ["/mcp", "/mcp/x", "/mcpx"]
    assert preflight.status_code == 200 and posted.status_code == 200
    assert _cors_headers(preflight) == _cors_headers(posted) == {}
    assert "vary" not in preflight.headers and "vary" not in posted.headers
    assert near.headers["access-control-allow-origin"] == ORIGIN


async def test_real_mcp_door_keeps_its_own_origin_check(settings: Settings, fresh_process: None) -> None:
    """With CORS open to every origin, `/mcp` still refuses a foreign `Origin` itself, with no CORS header."""
    toolbox = build_toolbox(settings.model_copy(update={"cors_allowed_origins": ["*"]}))
    assert isinstance(toolbox._asgi, CorsLayer)  # pyright: ignore[reportPrivateUsage]
    async with running(toolbox), _client(toolbox) as client:
        preflight = await client.options(MCP_PATH, headers={**PREFLIGHT, "Origin": "https://evil.example"})
        got = await client.get(MCP_PATH, headers={"Origin": "https://evil.example"})
    assert got.status_code == 403 and got.json()["error"]["message"] == "Origin not allowed"
    assert preflight.status_code != 204
    assert _cors_headers(preflight) == _cors_headers(got) == {}


async def test_non_http_scope_passes_through() -> None:
    seen: list[str] = []

    async def record(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append(scope["type"])

    async def receive() -> Message:
        return {"type": "lifespan.startup"}

    async def send(message: Message) -> None:
        return None

    await _layer(record)({"type": "lifespan"}, receive, send)
    assert seen == ["lifespan"]


async def test_server_error_gets_headers_and_still_raises() -> None:
    """Starlette's ServerErrorMiddleware sends the 500 and then re-raises: the 500 carries the headers and the
    layer lets the error through to the server."""

    async def boom(request: Request) -> Response:
        raise RuntimeError("boom")

    app = _layer(Starlette(routes=[Route("/boom", boom)], exception_handlers={Exception: unhandled_exception_handler}))
    async with _client(app, raise_app_exceptions=False) as client:
        failed = await client.get("/boom", headers={"Origin": ORIGIN})
    assert failed.status_code == 500 and failed.headers["access-control-allow-origin"] == ORIGIN
    async with _client(app) as client:
        with pytest.raises(RuntimeError, match="boom"):
            await client.get("/boom", headers={"Origin": ORIGIN})


async def test_start_message_without_headers_gets_them() -> None:
    """`headers` is optional in an ASGI start message: the layer adds the CORS headers all the same."""

    async def bare(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 200})
        await send({"type": "http.response.body", "body": b"ok"})

    async with _client(_layer(bare)) as client:
        response = await client.get("/x", headers={"Origin": ORIGIN})
    assert response.status_code == 200 and response.headers["access-control-allow-origin"] == ORIGIN
    assert _vary(response) == ["origin"]


@pytest.mark.parametrize(
    "vary,expected",
    [(b"Accept-Encoding", "Accept-Encoding, Origin"), (b"origin", "origin"), (b"Accept, ORIGIN", "Accept, ORIGIN")],
)
async def test_existing_vary_merged(vary: bytes, expected: str) -> None:
    async with _client(_layer(_Inner([(b"vary", vary)]))) as client:
        response = await client.get("/x", headers={"Origin": ORIGIN})
    assert response.headers.get_list("vary") == [expected]
    assert response.headers["access-control-allow-origin"] == ORIGIN


@pytest.fixture
def store_settings(settings: Settings, tmp_path: Path) -> Settings:
    return settings.model_copy(
        update={"storage_root": str(tmp_path / "store"), "app_url": "http://testserver", "cors_allowed_origins": [ORIGIN]}
    )


async def test_storage_links_get_headers(store_settings: Settings, fresh_process: None) -> None:
    app = Bast(features=["storage"], settings=store_settings)
    upload = await disk().upload_link("up/a.txt", content_type="text/plain", max_bytes=100)
    await disk().put("reports/q1.csv", b"a,b\n", content_type="text/csv")
    download = await disk().download_link("reports/q1.csv")
    async with _client(app) as client:
        upload_preflight = {
            "Origin": ORIGIN,
            "Access-Control-Request-Method": "PUT",
            "Access-Control-Request-Headers": "Content-Type",
        }
        preflight = await client.options(upload.url, headers=upload_preflight)
        got = await client.get(download, headers={"Origin": ORIGIN})
    assert preflight.status_code == 204 and preflight.headers["access-control-allow-origin"] == ORIGIN
    assert got.status_code == 200 and got.content == b"a,b\n"
    assert got.headers["access-control-allow-origin"] == ORIGIN
    assert got.headers["x-content-type-options"] == "nosniff"


def test_bad_entry_fails_build(fresh_process: None) -> None:
    with pytest.raises(ConfigurationError, match="CORS_ALLOWED_ORIGINS"):
        Bast(modules=[BARE], features=[], settings=Settings(cors_allowed_origins=["nope"]))
