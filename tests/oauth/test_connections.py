"""List and disconnect the OAuth clients a person has connected: ordinary actions, never tools."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
import pytest

from bast import Bast, Settings
from bast._context import context, system
from bast.auth import User, hash_password, issue_access_token
from bast.oauth import TOKEN_PATH, OAuthConnection, OAuthToken
from tests.support.mcp_tokens import World, bearer, built, database_url, make_world, quick
from tests.support.oauth import APP_URL, CHATGPT, FEATURES, PASSWORD, connect, oauth_app, oauth_shop
from tests.support.oauth import built as oauth_built

SYSTEM = system("test")
CLAUDE = "https://claude.ai/oauth/mcp-client"


@pytest.fixture
async def shop(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[Bast]:
    async for app in built(oauth_shop(settings, database_url(tmp_path, "oauth-connections"))):
        yield app


@pytest.fixture
async def world(shop: Bast) -> World:
    return await make_world()


def user(user_id: int, org: int | None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {issue_access_token(user_id)}"}
    if org is not None:
        headers["X-Organization"] = str(org)
    return headers


def client(app: Bast) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=APP_URL)


async def listed(app: Bast, headers: dict[str, str]) -> list[dict[str, Any]]:
    async with client(app) as http:
        response = await http.post("/api/oauth/connections/list", json={}, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def disconnect(app: Bast, headers: dict[str, str], connection_id: int) -> httpx.Response:
    async with client(app) as http:
        return await http.post("/api/oauth/connections/disconnect", json={"id": connection_id}, headers=headers)


async def connection_rows() -> list[OAuthConnection]:
    async with context(actor=SYSTEM, org=None):
        return await OAuthConnection.where().order_by("id").get()


async def token_rows() -> list[OAuthToken]:
    async with context(actor=SYSTEM, org=None):
        return await OAuthToken.where().order_by("id").get()


async def test_list_shows_only_own_connections_in_the_current_organization(shop: Bast, world: World) -> None:
    mine = await connect(world.ada, world.org_a)
    await connect(world.ada, world.org_b, client_name="Claude", client_id=CLAUDE)  # another organization
    await connect(world.bo, world.org_a)  # someone else's
    [shown] = await listed(shop, user(world.ada, world.org_a))
    assert set(shown) == {"id", "client_name", "client_id", "organization_id", "created_at", "last_used_at"}
    assert shown["id"] == mine.connection_id
    assert (shown["client_name"], shown["client_id"]) == ("ChatGPT", CHATGPT)
    assert shown["organization_id"] == world.org_a
    assert shown["created_at"] is not None and shown["last_used_at"] is None
    [other] = await listed(shop, user(world.ada, world.org_b))
    assert other["client_name"] == "Claude" and other["organization_id"] == world.org_b


async def test_list_never_shows_a_token(shop: Bast, world: World) -> None:
    connected = await connect(world.ada, world.org_a)
    [shown] = await listed(shop, user(world.ada, world.org_a))
    text = str(shown)
    for secret in (connected.access, connected.refresh, *(t.secret_hash for t in await token_rows()), *(t.prefix for t in await token_rows())):
        assert secret not in text
    assert not {"token", "tokens", "secret_hash", "prefix", "code_hash"} & set(shown)


async def test_needs_a_signed_in_member(shop: Bast, world: World) -> None:
    connected = await connect(world.ada, world.org_a)
    async with client(shop) as http:
        for path, body in (("list", {}), ("disconnect", {"id": connected.connection_id})):
            refused = [({}, "forbidden"), ({"X-API-Key": world.key}, "forbidden"), (user(world.ada, None), "organization_required")]
            for headers, code in refused:
                response = await http.post(f"/api/oauth/connections/{path}", json=body, headers=headers)
                assert response.json()["error"]["code"] == code, (path, headers, response.text)
    assert len(await connection_rows()) == 1


async def test_disconnect_deletes_the_connection_and_its_tokens(shop: Bast, world: World) -> None:
    gone = await connect(world.ada, world.org_a)
    kept = await connect(world.ada, world.org_a, client_name="Claude", client_id=CLAUDE)
    response = await disconnect(shop, user(world.ada, world.org_a), gone.connection_id)
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True}
    assert [c.id for c in await connection_rows()] == [kept.connection_id]
    assert {t.connection_id for t in await token_rows()} == {kept.connection_id}
    assert [c["id"] for c in await listed(shop, user(world.ada, world.org_a))] == [kept.connection_id]


async def test_not_ones_own_is_not_found(shop: Bast, world: World) -> None:
    ada_a = await connect(world.ada, world.org_a)
    ada_b = await connect(world.ada, world.org_b)
    for caller, target in ((user(world.bo, world.org_a), ada_a), (user(world.ada, world.org_a), ada_b)):
        response = await disconnect(shop, caller, target.connection_id)
        assert response.status_code == 404, response.text
        assert response.json()["error"]["code"] == "not_found"
        # The action's own refusal, not a 404 from a route that is not there.
        assert response.json()["error"]["message"] == "Connection not found"
    unknown = await disconnect(shop, user(world.ada, world.org_a), 99999)
    assert unknown.json()["error"]["code"] == "not_found"
    assert unknown.json()["error"]["message"] == "Connection not found"
    assert len(await connection_rows()) == 2 and len(await token_rows()) == 4


async def test_after_disconnect_the_tokens_stop_working(shop: Bast, world: World) -> None:
    connected = await connect(world.ada, world.org_a)
    assert (await quick(shop, bearer(connected.access)))["id"] == str(world.ada)
    assert (await disconnect(shop, user(world.ada, world.org_a), connected.connection_id)).status_code == 200
    refused = await quick(shop, bearer(connected.access))
    assert (refused["code"], refused["message"]) == ("unauthenticated", "Invalid OAuth token")
    async with client(shop) as http:
        r = await http.post(
            TOKEN_PATH,
            content=urlencode({"grant_type": "refresh_token", "refresh_token": connected.refresh, "client_id": CHATGPT}),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
    assert r.status_code == 400, r.text
    assert r.json()["error"] == "invalid_grant"


# --- without the `organizations` feature -----------------------------------------------------------


@pytest.fixture
async def plain(tmp_path: Path, fresh_process: None) -> AsyncIterator[Bast]:
    features = tuple(f for f in FEATURES if f != "organizations")
    async for ready in oauth_built(oauth_app(tmp_path, features=features)):
        yield ready


async def test_without_organizations(plain: Bast) -> None:
    async with context(actor=SYSTEM, org=None):
        ada = User(email="ada@x.io", password_hash=hash_password(PASSWORD), name="Ada")
        bo = User(email="bo@x.io", password_hash=hash_password(PASSWORD), name="Bo")
        await ada.save()
        await bo.save()
    first = await connect(ada.id, None)
    second = await connect(ada.id, None, client_name="Claude", client_id=CLAUDE)
    theirs = await connect(bo.id, None)
    shown = await listed(plain, user(ada.id, None))
    assert [c["id"] for c in shown] == [first.connection_id, second.connection_id]
    assert all("organization_id" not in c for c in shown)
    assert (await disconnect(plain, user(bo.id, None), first.connection_id)).json()["error"]["code"] == "not_found"
    assert (await disconnect(plain, user(ada.id, None), first.connection_id)).json() == {"ok": True}
    assert [c.id for c in await connection_rows()] == [second.connection_id, theirs.connection_id]
    assert {t.connection_id for t in await token_rows()} == {second.connection_id, theirs.connection_id}
