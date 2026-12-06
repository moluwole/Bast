"""The cross-site guard as `Bast(...)` installs it: on by default, on the REST, GraphQL and storage doors only."""

import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

from bast import Action, Bast, Context, Middleware, Settings
from bast import app as bast_app
from bast.cors import CorsLayer
from bast.csrf import CrossSiteGuard
from bast.database import engine as bast_db
from bast.errors import ConfigurationError
from bast.hooks import Caller, Hooks
from bast.mcp import PATH as MCP_PATH
from bast.models import registry
from bast.storage import disk
from tests.conftest import ALL_FEATURES
from tests.support import shop_actions as _shop_actions  # noqa: F401  # registers once, outside any snapshot
from tests.support.mcp import build_toolbox, running
from tests.test_caller_queries import World, bearer, make_world
from tests.test_cors import (  # pyright: ignore[reportPrivateUsage]
    BARE,
    _client,
    _FeatStamp,
    _Stamp,
    _with_feature_middleware,
)

EVIL = "https://evil.example"
SPA = "https://spa.example"
CROSS_SITE = {"Origin": EVIL, "Sec-Fetch-Site": "cross-site"}
REFUSED_BODY = {"error": {"code": "forbidden", "message": "Cross-site request refused", "details": None}}
QUOTE = {"symbol": "BAST", "quantity": 3}
SECRET = SecretStr("csrf-app-tests-secret-key-at-least-32-bytes")


def _bare(*, middleware: list[object] | None = None, **settings: Any) -> Bast:
    """The kernel-only app (one public action, no database)."""
    return Bast(modules=[BARE], features=[], settings=Settings(**settings), middleware=middleware)


def _signup_app(**settings: Any) -> tuple[Bast, list[str]]:
    """The kernel app plus a public, mutating action with a visible side effect: each run appends to the list."""
    signed_up: list[str] = []

    class SignUp(Action):
        """Put a name on the list (anyone may)."""

        policy = "public"

        async def handle(self, ctx: Context, name: str) -> dict[str, int]:
            signed_up.append(name)
            return {"count": len(signed_up)}

    return _bare(**settings), signed_up


def _url(tmp_path: Path) -> str:
    return os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/csrf.db"


@pytest.fixture
async def shop(tmp_path: Path) -> AsyncIterator[Bast]:
    """tests/apps/minishop.py with every feature on, its tables created."""
    sys.modules.pop("tests.apps.minishop", None)
    app = Bast(
        modules=["tests.apps.minishop"],
        features=ALL_FEATURES,
        settings=Settings(database_url=_url(tmp_path), app_key=SECRET, graphql_ide=True),
    )
    engine = app.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        yield app
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


@pytest.fixture
async def world(shop: Bast) -> World:
    return await make_world()


# --- REST ---------------------------------------------------------------------------------------------------


async def test_rest_cross_site_post_refused_and_action_not_run(shop: Bast, world: World) -> None:
    """A `no-cors` fetch from another site: a JSON body sent as `text/plain`, no credentials."""
    body = b'{"name": "Mallory", "email": "m@x.io"}'
    member = {**bearer(world.member), "X-Organization": str(world.org)}
    async with _client(shop) as client:
        refused = await client.post(
            "/api/customers", content=body, headers={**CROSS_SITE, "Content-Type": "text/plain"}
        )
        listed = await client.get("/api/customers", headers=member)
    assert refused.status_code == 403 and refused.json() == REFUSED_BODY
    assert listed.status_code == 200, listed.text
    assert listed.json()["items"] == []


async def test_rest_bearer_and_api_key_cross_site_pass(shop: Bast, world: World) -> None:
    body = {"name": "Ada", "email": "ada@x.io"}
    member = {**bearer(world.member), "X-Organization": str(world.org)}
    async with _client(shop) as client:
        with_token = await client.post("/api/customers", json=body, headers={**CROSS_SITE, **member})
        with_key = await client.post("/api/customers", json=body, headers={**CROSS_SITE, "X-API-Key": world.key})
    assert with_token.status_code == 201, with_token.text
    assert with_key.status_code == 201, with_key.text


async def test_rest_same_origin_and_server_calls_pass(fresh_process: None) -> None:
    app = _bare(app_url="https://shop.example")
    async with _client(app) as client:
        same_origin = await client.post(
            "/api/quote", json=QUOTE, headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"}
        )
        app_origin = await client.post("/api/quote", json=QUOTE, headers={"Origin": "https://shop.example"})
        server = await client.post("/api/quote", json=QUOTE)
    for response in (same_origin, app_origin, server):
        assert response.status_code == 200, response.text
        assert response.json() == {"symbol": "BAST", "total": "7.50"}


async def test_rest_cross_site_post_to_public_action_refused_and_not_run(fresh_process: None) -> None:
    """An action anyone may call: before the guard nothing stopped a cross-site page from running it."""
    app, signed_up = _signup_app()
    async with _client(app) as client:
        refused = await client.post(
            "/api/sign-up", content=b'{"name": "mallory"}', headers={**CROSS_SITE, "Content-Type": "text/plain"}
        )
        assert refused.status_code == 403 and refused.json() == REFUSED_BODY
        assert signed_up == []
        served = await client.post("/api/sign-up", json={"name": "ada"})
    assert served.status_code == 200, served.text
    assert signed_up == ["ada"]


class _ProxyUserStep:
    """A caller step of the app's own that trusts identity an HTTP-auth proxy put in front of the app vouches
    for, and never reads `Authorization`: the browser attaches Basic/Digest/Negotiate/NTLM by itself."""

    async def resolve(self, spec: Any, headers: Any, caller: Caller) -> Caller:
        return caller


def _with_caller_step(monkeypatch: pytest.MonkeyPatch) -> None:
    install = bast_app.install_modules

    def installing(features: frozenset[str], app: Bast) -> Hooks:
        hooks = install(features, app)
        hooks.callers = (*hooks.callers, _ProxyUserStep())
        return hooks

    monkeypatch.setattr(bast_app, "install_modules", installing)


@pytest.mark.parametrize(
    "authorization", ["Basic YWRhOnNlY3JldA==", 'Digest username="ada"', "Negotiate YIIB", "NTLM TlRMTVNTUAAB"]
)
async def test_browser_http_auth_cross_site_refused_and_not_run(
    authorization: str, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    """Behind an HTTP-auth proxy the browser adds `Authorization` to a cross-site form post by itself."""
    _with_caller_step(monkeypatch)
    app, signed_up = _signup_app()
    headers = {**CROSS_SITE, "Content-Type": "text/plain", "Authorization": authorization}
    async with _client(app) as client:
        refused = await client.post("/api/sign-up", content=b'{"name": "mallory"}', headers=headers)
        assert refused.status_code == 403 and refused.json() == REFUSED_BODY
        assert signed_up == []
        bearer_call = await client.post(
            "/api/sign-up", json={"name": "ada"}, headers={**CROSS_SITE, "Authorization": "bearer anything"}
        )
    assert bearer_call.status_code == 200, bearer_call.text  # the app's caller steps judge a bearer token
    assert signed_up == ["ada"]


async def test_no_caller_steps_no_credential_exemption(fresh_process: None) -> None:
    """A kernel app checks no credential, so with `CORS_ALLOWED_ORIGINS=*` (a preflight for `Authorization`
    approved for any page) a junk bearer token must not carry a cross-site request past the guard."""
    app, signed_up = _signup_app(cors_allowed_origins=["*"])
    async with _client(app) as client:
        refused = await client.post(
            "/api/sign-up", json={"name": "mallory"}, headers={**CROSS_SITE, "Authorization": "Bearer junk"}
        )
        keyed = await client.post(
            "/api/sign-up", json={"name": "mallory"}, headers={**CROSS_SITE, "X-API-Key": "junk"}
        )
        server = await client.post("/api/sign-up", json={"name": "ada"}, headers={"Authorization": "Bearer junk"})
    assert refused.status_code == 403 and refused.json() == REFUSED_BODY
    assert keyed.status_code == 403
    assert server.status_code == 200, server.text
    assert signed_up == ["ada"]
    (guard,) = [entry for entry in app.middleware if entry.cls is CrossSiteGuard]
    assert guard.options["config"].exempt_credentials is False


async def test_caller_steps_keep_credential_exemption(shop: Bast, world: World) -> None:
    """With `auth` installed a bearer token is checked, so a valid one passes cross-site."""
    (guard,) = [entry for entry in shop.middleware if entry.cls is CrossSiteGuard]
    assert guard.options["config"].exempt_credentials is True
    member = {**bearer(world.member), "X-Organization": str(world.org)}
    async with _client(shop) as client:
        created = await client.post(
            "/api/customers", json={"name": "Ada", "email": "ada@x.io"}, headers={**CROSS_SITE, **member}
        )
    assert created.status_code == 201, created.text


async def test_protection_off_serves_cross_site_post(fresh_process: None) -> None:
    app, signed_up = _signup_app(csrf_protection=False)
    async with _client(app) as client:
        served = await client.post(
            "/api/sign-up", content=b'{"name": "mallory"}', headers={**CROSS_SITE, "Content-Type": "text/plain"}
        )
    assert served.status_code == 200, served.text
    assert signed_up == ["mallory"]


async def test_trusted_origin_served_and_other_refused(fresh_process: None) -> None:
    app, signed_up = _signup_app(csrf_trusted_origins=["https://partner.example"])
    async with _client(app) as client:
        partner = await client.post(
            "/api/sign-up",
            json={"name": "ada"},
            headers={"Origin": "https://partner.example", "Sec-Fetch-Site": "cross-site"},
        )
        other = await client.post(
            "/api/sign-up",
            json={"name": "mallory"},
            headers={"Origin": "https://other.example", "Sec-Fetch-Site": "cross-site"},
        )
    assert partner.status_code == 200, partner.text
    assert other.status_code == 403 and other.json() == REFUSED_BODY
    assert signed_up == ["ada"]


async def test_app_middleware_never_sees_a_refusal(fresh_process: None) -> None:
    _Stamp.seen = []
    app = _bare(middleware=[_Stamp])
    async with _client(app) as client:
        refused = await client.post("/api/quote", json=QUOTE, headers=CROSS_SITE)
        assert refused.status_code == 403 and refused.json() == REFUSED_BODY
        assert "x-stamped" not in refused.headers and _Stamp.seen == []
        served = await client.post("/api/quote", json=QUOTE)
    assert served.headers["x-stamped"] == "yes" and _Stamp.seen == ["POST"]


# --- GraphQL ------------------------------------------------------------------------------------------------


async def test_graphql_cross_site_mutation_refused(shop: Bast, world: World) -> None:
    mutation = {"query": 'mutation { createCustomer(name: "Mallory", email: "m@x.io") { id } }'}
    member = {**bearer(world.member), "X-Organization": str(world.org)}
    async with _client(shop) as client:
        refused = await client.post("/graphql", json=mutation, headers=CROSS_SITE)
        listed = await client.get("/api/customers", headers=member)
    assert refused.status_code == 403 and refused.json() == REFUSED_BODY
    assert listed.json()["items"] == []


async def test_graphql_cross_site_public_mutation_refused_and_not_run(fresh_process: None) -> None:
    app, signed_up = _signup_app()
    mutation = {"query": 'mutation { signUp(name: "mallory") }'}
    async with _client(app) as client:
        refused = await client.post("/graphql", json=mutation, headers=CROSS_SITE)
        assert refused.status_code == 403 and refused.json() == REFUSED_BODY
        assert signed_up == []
        served = await client.post("/graphql", json={"query": 'mutation { signUp(name: "ada") }'})
    assert served.status_code == 200, served.text
    assert "errors" not in served.json() and signed_up == ["ada"]


async def test_graphql_bearer_mutation_cross_site_passes(shop: Bast, world: World) -> None:
    mutation = {"query": 'mutation { createCustomer(name: "Ada", email: "ada@x.io") { id } }'}
    member = {**bearer(world.member), "X-Organization": str(world.org)}
    async with _client(shop) as client:
        created = await client.post("/graphql", json=mutation, headers={**CROSS_SITE, **member})
        listed = await client.get("/api/customers", headers=member)
    assert created.status_code == 200, created.text
    assert "errors" not in created.json(), created.text
    assert [item["name"] for item in listed.json()["items"]] == ["Ada"]


async def test_graphiql_get_unaffected(fresh_process: None) -> None:
    app = _bare(graphql_ide=True)
    async with _client(app) as client:
        ide = await client.get("/graphql", headers={**CROSS_SITE, "Accept": "text/html"})
    assert ide.status_code == 200 and "text/html" in ide.headers["content-type"]


# --- storage ------------------------------------------------------------------------------------------------


async def test_storage_upload_cross_site_refused(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    store = settings.model_copy(update={"storage_root": str(tmp_path / "store"), "app_url": "http://testserver"})
    app = Bast(features=["storage"], settings=store)
    upload = await disk().upload_link("up/a.txt", content_type="text/plain", max_bytes=100)
    async with _client(app) as client:
        refused = await client.put(upload.url, content=b"hello", headers={**upload.headers, **CROSS_SITE})
    assert refused.status_code == 403 and refused.json() == REFUSED_BODY
    assert not await disk().exists("up/a.txt")


# --- what the guard does not cover -------------------------------------------------------------------------


async def test_mcp_and_health_not_guarded(settings: Settings, fresh_process: None) -> None:
    toolbox = build_toolbox(settings)
    async with running(toolbox), _client(toolbox) as client:
        mcp = await client.post(MCP_PATH, json={}, headers=CROSS_SITE)
        health = await client.post("/health", headers=CROSS_SITE)
    assert mcp.status_code == 403 and mcp.json()["error"]["message"] == "Origin not allowed"
    assert health.status_code == 405
    assert health.content != b"" and "Cross-site" not in health.text


async def _token(request: Request) -> Response:
    return PlainTextResponse("issued")


async def test_non_door_route_not_guarded(monkeypatch: pytest.MonkeyPatch, fresh_process: None) -> None:
    """A route a feature module mounts outside the doors (`Hooks.routes`, as storage and MCP mount theirs), such
    as an OAuth token endpoint browser clients call cross-origin with a form body."""
    install = bast_app.install_modules

    def installing(features: frozenset[str], app: Bast) -> Hooks:
        hooks = install(features, app)
        hooks.routes = (*hooks.routes, Route("/oauth/token", _token, methods=["POST"]))
        return hooks

    monkeypatch.setattr(bast_app, "install_modules", installing)
    app = _bare()
    async with _client(app) as client:
        response = await client.post(
            "/oauth/token", data={"grant_type": "authorization_code", "code": "x"}, headers=CROSS_SITE
        )
    assert response.status_code == 200 and response.text == "issued"


# --- order, CORS, root_path ---------------------------------------------------------------------------------


async def test_refusal_carries_cors_headers_for_allowed_origin(fresh_process: None) -> None:
    """The duplicate `Sec-Fetch-Site` is refused before `Origin` is trusted; CORS still marks the refusal
    readable by the allowed SPA."""
    app = _bare(cors_allowed_origins=[SPA])
    headers = [("Origin", SPA), ("Sec-Fetch-Site", "same-origin"), ("Sec-Fetch-Site", "same-origin")]
    async with _client(app) as client:
        response = await client.post("/api/quote", json=QUOTE, headers=headers)
    assert response.status_code == 403 and response.json() == REFUSED_BODY
    assert response.headers["access-control-allow-origin"] == SPA


async def test_root_path_still_guarded(fresh_process: None) -> None:
    transport = httpx.ASGITransport(app=_bare(), root_path="/v2")
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        refused = await client.post("/v2/api/quote", json=QUOTE, headers=CROSS_SITE)
        served = await client.post("/v2/api/quote", json=QUOTE)
    assert refused.status_code == 403 and refused.json() == REFUSED_BODY
    assert served.status_code == 200


def test_guard_order_and_presence(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, tmp_path: Path, fresh_process: None
) -> None:
    """CORS outermost; the guard the last feature entry, right before the app's own middleware."""
    _with_feature_middleware(monkeypatch, Middleware(_FeatStamp))
    app = _bare(cors_allowed_origins=[SPA], middleware=[_Stamp])
    classes = [entry.cls for entry in app.middleware]
    assert classes.count(CrossSiteGuard) == 1
    guard = classes.index(CrossSiteGuard)
    assert classes[0] is CorsLayer and classes.index(_FeatStamp) < guard
    assert classes[guard + 1 :] == [_Stamp]  # the app's own, and nothing else, inside it
    assert app.middleware[guard].doors == frozenset({"rest", "graphql"})

    without_cors = _bare()
    assert [entry.cls for entry in without_cors.middleware].count(CrossSiteGuard) == 1
    assert CorsLayer not in [entry.cls for entry in without_cors.middleware]

    store = settings.model_copy(update={"storage_root": str(tmp_path / "store")})
    with_storage = Bast(features=["storage"], settings=store)
    (guarded,) = [entry for entry in with_storage.middleware if entry.cls is CrossSiteGuard]
    assert guarded.doors == frozenset({"rest", "graphql", "storage"})

    off = _bare(csrf_protection=False)
    assert CrossSiteGuard not in [entry.cls for entry in off.middleware]


def test_bad_trusted_origin_fails_build(fresh_process: None) -> None:
    """Like a bad CORS entry, before any of the app's modules is imported."""
    sys.modules.pop(BARE, None)
    with pytest.raises(ConfigurationError, match="CSRF_TRUSTED_ORIGINS"):
        _bare(csrf_trusted_origins=["nope"])
    assert BARE not in sys.modules
