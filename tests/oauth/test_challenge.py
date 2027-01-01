"""The MCP door's sign-in challenge (`bast.oauth.step.needs_sign_in`), with the `oauth` feature on.

Before the SDK, for every MCP request: no credentials at all, or an OAuth access token that is unknown, has the
wrong secret or is expired, is answered 401 with `WWW-Authenticate` pointing at the protected-resource
metadata, so the client signs in (or refreshes). Every other failure is a tool error, as without the feature.
"""

from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.datastructures import Headers

from bast import Actor, Bast, Settings
from bast.actions import ActionSpec
from bast.auth import issue_access_token
from bast.hooks import Caller
from bast.mcp import PATH
from bast.oauth.material import new_access_token
from bast.oauth.metadata import challenge
from bast.oauth.step import needs_sign_in
from bast.rest import error_body
from tests.support.mcp import body, error, mcp_client, running
from tests.support.mcp_tokens import World, bearer, built, database_url, deactivate, make_token, make_world
from tests.support.oauth import PING, connect, oauth_shop

PROTOCOL = "2026-07-28"
_META: dict[str, Any] = {"io.modelcontextprotocol/protocolVersion": PROTOCOL, "io.modelcontextprotocol/clientCapabilities": {}}


def _request(method: str) -> tuple[dict[str, Any], dict[str, str]]:
    """A raw POST of `method`: the JSON-RPC body and its headers."""
    headers = {"Accept": "application/json, text/event-stream"}
    if method == "initialize":
        params: dict[str, Any] = {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "challenge-tests", "version": "1"},
        }
    else:
        headers |= {"MCP-Protocol-Version": PROTOCOL, "Mcp-Method": method}
        params = {"_meta": _META}
        if method == "tools/call":
            params |= {"name": "token_who", "arguments": {}}
            headers["Mcp-Name"] = "token_who"
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, headers


@pytest.fixture
async def shop(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[Bast]:
    async for app in built(oauth_shop(settings, database_url(tmp_path, "oauth-challenge"))):
        yield app


@pytest.fixture
async def world(shop: Bast) -> World:
    return await make_world()


async def _post(app: Bast, method: str, credentials: dict[str, str]) -> httpx.Response:
    payload, headers = _request(method)
    async with running(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.post(PATH, json=payload, headers=headers | credentials)


METHODS = ["initialize", "tools/list", "tools/call"]


@pytest.mark.parametrize("method", METHODS)
async def test_challenge(shop: Bast, world: World, method: str) -> None:
    expected = challenge(shop.settings)
    expired = await connect(world.ada, world.org_a, expires_in=-timedelta(microseconds=1))
    for credentials in ({}, bearer(new_access_token()[0]), bearer(expired.access)):
        answered = await _post(shop, method, credentials)
        assert answered.status_code == 401, (credentials, answered.text)
        assert answered.headers["www-authenticate"] == expected
        assert answered.json() == error_body("unauthenticated", "Sign in required")

    personal = await make_token(world.ada, world.org_a)
    access = {"Authorization": f"Bearer {issue_access_token(world.ada)}", "X-Organization": str(world.org_a)}
    good = await connect(world.ada, world.org_a)
    for credentials in (bearer(personal), {"X-API-Key": world.key}, access, bearer(good.access), bearer("nope")):
        answered = await _post(shop, method, credentials)
        assert answered.status_code == 200, (credentials, answered.text)


async def test_valid_token_of_a_deactivated_user_is_a_tool_error(shop: Bast, world: World) -> None:
    """Not a 401: the account checks are the caller step's, and refreshing applies them too (no loop)."""
    connected = await connect(world.ada, world.org_a)
    await deactivate(world.ada)
    answered = await _post(shop, "tools/call", bearer(connected.access))
    assert answered.status_code == 200, answered.text
    assert "Invalid OAuth token" in answered.text
    async with running(shop), mcp_client(shop, bearer(connected.access)) as client:
        result = await client.call_tool("token_who", {})
    assert (error(result)["code"], error(result)["message"]) == ("unauthenticated", "Invalid OAuth token")


async def test_anonymous_public_tool_needs_sign_in(shop: Bast) -> None:
    """With the feature on, an anonymous client cannot use the door at all: clients sign in only on a 401."""
    payload, headers = _request("tools/call")
    payload["params"] |= {"name": PING}
    headers["Mcp-Name"] = PING
    async with running(shop):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=shop), base_url="http://test") as client:
            answered = await client.post(PATH, json=payload, headers=headers)
    assert answered.status_code == 401


async def test_needs_sign_in(shop: Bast, world: World) -> None:
    good = await connect(world.ada, world.org_a)
    assert await needs_sign_in(Headers({})) is True
    assert await needs_sign_in(Headers(bearer(new_access_token()[0]))) is True
    assert await needs_sign_in(Headers(bearer(good.access))) is False
    assert await needs_sign_in(Headers(bearer(good.refresh))) is False  # not an access token: the step refuses it
    assert await needs_sign_in(Headers({"X-API-Key": "anything"})) is False
    assert await needs_sign_in(Headers({"Authorization": "Basic abc"})) is False
    await deactivate(world.ada)
    assert await needs_sign_in(Headers(bearer(good.access))) is False  # account checks are not done here


@pytest.fixture
async def plain_shop(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[Bast]:
    async for app in built(oauth_shop(settings, database_url(tmp_path, "oauth-off"), oauth=False)):
        yield app


async def test_feature_off_door_unchanged(plain_shop: Bast) -> None:
    async with running(plain_shop), mcp_client(plain_shop) as client:
        result = await client.call_tool(PING, {})
    assert body(result) == {"pong": True, "actor": "anonymous"}
    answered = await _post(plain_shop, "tools/call", {})
    assert answered.status_code == 200, answered.text
    assert "www-authenticate" not in answered.headers


class IdpStep:
    """An app's own MCP caller step: `X-Idp: <user id>` is that user."""

    async def resolve(self, spec: ActionSpec, headers: Headers, caller: Caller) -> Caller:
        user = headers.get("x-idp")
        return caller if user is None else Caller(Actor(type="user", id=user), None)


@pytest.fixture
async def idp_shop(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[Bast]:
    app = oauth_shop(settings, database_url(tmp_path, "oauth-idp-door"), mcp_caller_steps=[IdpStep()])
    async for ready in built(app):
        yield ready


@pytest.mark.parametrize("method", METHODS)
async def test_custom_header_alone_gets_the_challenge(idp_shop: Bast, method: str) -> None:
    """Controller ruling: with `oauth` on, the door answers 401 to any request carrying neither
    `Authorization` nor `X-API-Key`, even when the app's own `mcp_caller_steps` would accept another header.
    Such an app sends its credential as one of those two headers, or turns `oauth` off."""
    world = await make_world()
    answered = await _post(idp_shop, method, {"X-Idp": str(world.bo)})
    assert answered.status_code == 401, answered.text
    assert answered.headers["www-authenticate"] == challenge(idp_shop.settings)
