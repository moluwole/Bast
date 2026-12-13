"""OAuth next to every other feature: the whole flow with realtime, views, cache, notifications, rate_limits
and reports on, the cross-site guard on the real endpoints, and an OAuth token refused at `/realtime` (the GraphQL WebSocket signs in through the same code)."""

import base64
import hashlib
import json
import secrets
import sys
from collections.abc import AsyncIterator, Iterator, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest

from bast import Bast, Settings
from bast.mcp import PATH
from bast.oauth import clients
from bast.oauth.clients import set_fetch
from bast.realtime import PATH as REALTIME
from bast.testing.websocket import connect_realtime
from tests.conftest import ALL_FEATURES
from tests.support.mcp import running
from tests.support.mcp_tokens import MINISHOP, World, built, database_url, define_tools, make_world
from tests.support.oauth import APP_URL, CONSENT_URL, PASSWORD, define_ping

CLIENT_ID = "https://client.example/oauth/client.json"
REDIRECT = "https://client.example/callback"
EVERY_FEATURE = (*ALL_FEATURES, "mcp", "oauth", "realtime", "views", "cache", "notifications", "rate_limits", "reports")
CROSS_SITE = {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"}


async def _document(url: str) -> tuple[int, Mapping[str, str], bytes]:
    document = {"client_id": url, "client_name": "Client", "redirect_uris": [REDIRECT]}
    return 200, {"cache-control": "no-store"}, json.dumps(document).encode()


@pytest.fixture(autouse=True)
def documents() -> Iterator[None]:
    clients.clear_cache()
    set_fetch(_document)
    yield
    set_fetch(None)
    clients.clear_cache()


@pytest.fixture
async def app(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[Bast]:
    sys.modules.pop(MINISHOP, None)
    define_tools()
    define_ping()
    (tmp_path / "templates").mkdir(exist_ok=True)
    changed = settings.model_copy(
        update={
            "database_url": database_url(tmp_path, "oauth-every-feature"),
            "oauth_consent_url": CONSENT_URL,
            "app_url": APP_URL,
            "realtime_broker": "memory",
            "rate_limit_store": "memory",
            "cache_store": "memory",
        }
    )
    async for built_app in built(Bast(modules=[MINISHOP], features=EVERY_FEATURE, settings=changed)):
        yield built_app


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    return verifier, base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


async def _tool(client: httpx2.AsyncClient, token: str) -> httpx2.Response:
    headers = {"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {token}"}
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "token_who", "arguments": {}}}
    return await client.post(PATH, json=message, headers=headers)


async def _connect(client: httpx2.AsyncClient, world: World) -> tuple[dict[str, Any], dict[str, str]]:
    """Ada approves the client from a page on another origin, which the client then trades for tokens
    from its own origin: the tokens and Ada's headers."""
    verifier, challenge = _pkce()
    authorize = await client.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": CLIENT_ID,
            "redirect_uri": REDIRECT,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": APP_URL + PATH,
        },
    )
    assert authorize.status_code == 302
    key = parse_qs(urlsplit(authorize.headers["location"]).query)["request"][0]
    login = await client.post("/api/auth/login", json={"email": "ada@x.io", "password": PASSWORD})
    ada = {"Authorization": f"Bearer {login.json()['access_token']}", "X-Organization": str(world.org_a)}
    page = {**ada, "Origin": "https://app.example.com", "Sec-Fetch-Site": "same-site"}  # the consent page
    assert (await client.post("/api/oauth/requests/read", json={"request": key}, headers=page)).status_code == 200
    approved = await client.post(
        "/api/oauth/requests/approve", json={"request": key, "organization_id": world.org_a}, headers=page
    )
    assert approved.status_code == 200, approved.text
    code = parse_qs(urlsplit(approved.json()["redirect_to"]).query)["code"][0]
    token = await client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": CLIENT_ID,
            "redirect_uri": REDIRECT,
            "code_verifier": verifier,
            "resource": APP_URL + PATH,
        },
        headers=CROSS_SITE,  # the token endpoint is not guarded: a browser-based client calls it cross-site
    )
    assert token.status_code == 200, token.text
    return token.json(), ada


async def test_the_flow_with_every_feature_on(app: Bast) -> None:
    world = await make_world()
    async with running(app), httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=APP_URL) as client:
        tokens, ada = await _connect(client, world)
        assert (await _tool(client, tokens["access_token"])).status_code == 200
        refreshed = await client.post(
            "/oauth/token",
            data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": CLIENT_ID},
            headers=CROSS_SITE,
        )
        assert refreshed.status_code == 200, refreshed.text
        access = refreshed.json()["access_token"]
        assert (await _tool(client, access)).status_code == 200
        listed = await client.post("/api/oauth/connections/list", json={}, headers=ada)
        assert [connection["client_id"] for connection in listed.json()] == [CLIENT_ID]
        ended = await client.post("/api/oauth/connections/disconnect", json={"id": listed.json()[0]["id"]}, headers=ada)
        assert ended.status_code == 200, ended.text
        assert (await _tool(client, access)).status_code == 401


async def test_the_cross_site_guard_on_the_consent_actions(app: Bast) -> None:
    await make_world()
    async with running(app), httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=APP_URL) as client:
        login = await client.post("/api/auth/login", json={"email": "ada@x.io", "password": PASSWORD})
        bearer = {"Authorization": f"Bearer {login.json()['access_token']}"}
        # With Ada's bearer token the guard lets a page on another origin through (the action answers).
        assert (await client.post("/api/oauth/requests/read", json={"request": "x"}, headers={**bearer, **CROSS_SITE})).status_code == 404
        # Without one, or with HTTP authentication a browser adds by itself, it refuses before any action runs.
        for headers in (CROSS_SITE, {**CROSS_SITE, "Authorization": "Basic YTpi"}):
            refused = await client.post("/api/oauth/requests/approve", json={"request": "x", "organization_id": 1}, headers=headers)
            assert refused.status_code == 403
            assert refused.json()["error"]["message"] == "Cross-site request refused"


async def test_an_oauth_token_is_refused_at_realtime(app: Bast) -> None:
    world = await make_world()
    async with running(app), httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=APP_URL) as client:
        tokens, ada = await _connect(client, world)
        async with connect_realtime(app, REALTIME, headers={"Origin": APP_URL}) as socket:  # the door itself works
            jwt = ada["Authorization"].removeprefix("Bearer ")
            assert (await socket.auth(token=jwt, organization=world.org_a))["type"] == "ready"
        for token in (tokens["access_token"], tokens["refresh_token"]):
            async with connect_realtime(app, REALTIME, headers={"Origin": APP_URL}) as socket:
                answer = await socket.auth(token=token)
                assert answer["type"] == "error"
                assert answer["error"]["code"] == "unauthenticated"
