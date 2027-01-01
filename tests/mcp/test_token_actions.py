"""Create, list and revoke personal MCP tokens: REST and GraphQL actions, never tools."""

import os
import re
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from bast import Bast, Settings
from bast import settings as bast_settings
from bast._context import context, system
from bast.actions import registry as action_registry
from bast.audit import AuditEntry
from bast.auth import ApiKey, User, hash_password, issue_access_token, new_api_key
from bast.auth.tokens import hash_token
from bast.database import engine as bast_db
from bast.mcp import actions as _token_actions  # noqa: F401  # pyright: ignore[reportUnusedImport]  # registers once, outside any snapshot
from bast.mcp.tokens import McpToken
from bast.models import registry
from bast.organizations import Membership, Organization
from tests.conftest import ALL_FEATURES

SYSTEM = system("test")
SECRET = SecretStr("mcp-token-actions-secret-key-at-least-32-bytes")
SHAPE = re.compile(r"bast_mcp_[A-Za-z0-9]{8}_[A-Za-z0-9]{32}")


@pytest.fixture
async def shop(tmp_path: Path) -> AsyncIterator[Bast]:
    """tests/apps/minishop.py with every feature and `mcp`."""
    sys.modules.pop("tests.apps.minishop", None)
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/tokens.db"
    app = Bast(
        modules=["tests.apps.minishop"],
        features=(*ALL_FEATURES, "mcp"),
        settings=Settings(database_url=url, app_key=SECRET),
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


@dataclass
class World:
    org_a: int
    org_b: int
    ada: int  # member of A and B
    bo: int  # member of A
    key: str  # API key of A


async def make_world() -> World:
    async with context(actor=SYSTEM, org=None):
        a = Organization(name="A", slug="a")
        b = Organization(name="B", slug="b")
        await a.save()
        await b.save()
        ada = User(email="ada@x.io", password_hash=hash_password("correct horse battery"), name="Ada")
        bo = User(email="bo@x.io", password_hash=hash_password("correct horse battery"), name="Bo")
        await ada.save()
        await bo.save()
        await Membership(user_id=ada.id, organization_id=a.id, role="owner").save()
        await Membership(user_id=ada.id, organization_id=b.id, role="member").save()
        await Membership(user_id=bo.id, organization_id=a.id, role="member").save()
        plain, prefix, secret_hash = new_api_key()
        await ApiKey(name="ci", prefix=prefix, secret_hash=secret_hash, role="owner", organization_id=a.id).save()
        return World(a.id, b.id, ada.id, bo.id, plain)


@pytest.fixture
async def world(shop: Bast) -> World:
    return await make_world()


def user(user_id: int, org: int | None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {issue_access_token(user_id)}"}
    if org is not None:
        headers["X-Organization"] = str(org)
    return headers


def client(app: Bast) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def create(app: Bast, headers: dict[str, str], **fields: Any) -> httpx.Response:
    async with client(app) as http:
        return await http.post("/api/auth/mcp-tokens", json={"name": "laptop", **fields}, headers=headers)


async def listed(app: Bast, headers: dict[str, str]) -> list[dict[str, Any]]:
    async with client(app) as http:
        response = await http.post("/api/auth/mcp-tokens/list", json={}, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def revoke(app: Bast, headers: dict[str, str], token_id: int) -> httpx.Response:
    async with client(app) as http:
        return await http.post("/api/auth/mcp-tokens/revoke", json={"id": token_id}, headers=headers)


async def rows(**where: Any) -> list[McpToken]:
    async with context(actor=SYSTEM, org=None):
        return await McpToken.where(**where).order_by("id").get()


async def test_create_shows_the_token_once(shop: Bast, world: World) -> None:
    headers = user(world.ada, world.org_a)
    response = await create(shop, headers)
    assert response.status_code == 200, response.text
    made = response.json()
    assert SHAPE.fullmatch(made["token"])
    assert made["name"] == "laptop" and about(made["expires_at"], 90)
    assert made["organization_id"] == world.org_a
    [row] = await rows(id=made["id"])
    assert row.secret_hash == hash_token(made["token"])
    assert row.prefix == made["prefix"] == made["token"].split("_")[2]
    [shown] = await listed(shop, headers)
    assert "token" not in shown and "secret_hash" not in shown
    assert made["token"] not in str(shown)


async def test_create_needs_a_signed_in_member(shop: Bast, world: World) -> None:
    anonymous = await create(shop, {})
    keyed = await create(shop, {"X-API-Key": world.key})
    no_org = await create(shop, user(world.ada, None))
    for response in (anonymous, keyed):
        assert response.json()["error"]["code"] == "forbidden", response.text
    assert no_org.json()["error"]["code"] == "organization_required", no_org.text
    assert await rows() == []


async def test_token_is_bound_to_the_creating_organization(shop: Bast, world: World) -> None:
    made = (await create(shop, user(world.ada, world.org_b))).json()
    [row] = await rows(id=made["id"])
    assert row.organization_id == world.org_b  # pyright: ignore[reportAttributeAccessIssue]
    assert row.user_id == world.ada


async def test_expiry(shop: Bast, world: World) -> None:
    headers = user(world.ada, world.org_a)
    made = (await create(shop, headers, expires_in_days=30)).json()
    expires = datetime.fromisoformat(made["expires_at"])
    assert expires.tzinfo is not None and expires.utcoffset() == timedelta(0)
    assert abs(expires - (datetime.now(UTC) + timedelta(days=30))) < timedelta(seconds=1)
    for days in (1, 3650):
        made = await create(shop, headers, name=f"for {days} days", expires_in_days=days)
        assert made.status_code == 200, made.text
        expires = datetime.fromisoformat(made.json()["expires_at"])
        assert abs(expires - (datetime.now(UTC) + timedelta(days=days))) < timedelta(seconds=1)
    for bad in (0, 3651):
        assert (await create(shop, headers, expires_in_days=bad)).json()["error"]["code"] == "validation_error"
    for bad in ("never", 1.5):
        refused = await create(shop, headers, name="odd", expires_in_days=bad)
        assert refused.json()["error"]["code"] == "validation_error"


def about(when: str | datetime | None, days: int) -> bool:
    """`when` is about `days` days from now (within a second)."""
    assert when is not None, "every new token expires"
    moment = datetime.fromisoformat(when) if isinstance(when, str) else when
    return abs(moment - (datetime.now(UTC) + timedelta(days=days))) < timedelta(seconds=1)


async def test_omitted_expiry_is_the_default(shop: Bast, world: World) -> None:
    """Shadow M1: there is no "never expires"; a token made without `expires_in_days`, or with null, lasts
    `MCP_TOKEN_DEFAULT_TTL_DAYS` days (90)."""
    headers = user(world.ada, world.org_a)
    omitted = (await create(shop, headers, name="omitted")).json()
    null = (await create(shop, headers, name="null", expires_in_days=None)).json()
    for made in (omitted, null):
        assert about(made["expires_at"], 90), made
        [row] = await rows(id=made["id"])
        assert about(row.expires_at, 90)
    # Against what create returned, not the clock: a slow runner cannot fail it, and an extra token or a
    # different expiry shows in the message.
    made_expiry = {made["id"]: datetime.fromisoformat(made["expires_at"]) for made in (omitted, null)}
    items = await listed(shop, headers)
    listed_expiry = {item["id"]: datetime.fromisoformat(item["expires_at"]) for item in items}
    created = [{"id": made["id"], "expires_at": made["expires_at"]} for made in (omitted, null)]
    assert listed_expiry == made_expiry, f"listed {items}, created {created}"


async def test_default_expiry_follows_the_setting(shop: Bast, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A changed `MCP_TOKEN_DEFAULT_TTL_DAYS` changes the default; an explicit `expires_in_days` still wins."""
    monkeypatch.setattr(bast_settings, "_settings", shop.settings.model_copy(update={"mcp_token_default_ttl_days": 7}))
    headers = user(world.ada, world.org_a)
    assert about((await create(shop, headers, name="default")).json()["expires_at"], 7)
    assert about((await create(shop, headers, name="explicit", expires_in_days=30)).json()["expires_at"], 30)


async def test_token_names_are_unique_per_user_in_an_organization(shop: Bast, world: World) -> None:
    ada_a, ada_b, bo_a = user(world.ada, world.org_a), user(world.ada, world.org_b), user(world.bo, world.org_a)
    first = (await create(shop, ada_a)).json()
    refused = await create(shop, ada_a)
    assert refused.status_code == 422, refused.text
    error = refused.json()["error"]
    assert (error["code"], error["details"]) == ("validation_error", {"name": [{"code": "name_taken", "message": "You already have a token with this name"}]})
    assert [row.id for row in await rows(user_id=world.ada, name="laptop")] == [first["id"]]
    # The same name in another organization, and another user's, is fine.
    assert (await create(shop, ada_b)).status_code == 200
    assert (await create(shop, bo_a)).status_code == 200
    # Revoked, the name is free again.
    assert (await revoke(shop, ada_a, first["id"])).json() == {"ok": True}
    again = await create(shop, ada_a)
    assert again.status_code == 200, again.text
    assert len(await rows(name="laptop")) == 3


async def test_list_shows_only_my_tokens_in_this_organization(shop: Bast, world: World) -> None:
    a, b = user(world.ada, world.org_a), user(world.ada, world.org_b)
    mine = [(await create(shop, a, name=name)).json()["id"] for name in ("one", "two")]
    await create(shop, b, name="other-org")
    await create(shop, user(world.bo, world.org_a), name="bos")
    found = await listed(shop, a)
    assert [item["id"] for item in found] == mine
    assert set(found[0]) == {"id", "name", "prefix", "created_at", "expires_at"}


async def test_revoke_my_token(shop: Bast, world: World) -> None:
    ada, bo = user(world.ada, world.org_a), user(world.bo, world.org_a)
    mine = (await create(shop, ada)).json()["id"]
    theirs = (await create(shop, bo)).json()["id"]
    refused = await revoke(shop, ada, theirs)
    assert refused.json()["error"]["code"] == "not_found"
    assert [row.id for row in await rows(id=theirs)] == [theirs]
    assert (await revoke(shop, ada, mine)).json() == {"ok": True}
    assert await listed(shop, ada) == []
    assert await rows(id=mine) == []


async def test_revoke_only_in_the_tokens_organization(shop: Bast, world: World) -> None:
    """Ada, acting in organization B, cannot revoke her own organization-A token."""
    in_a = (await create(shop, user(world.ada, world.org_a))).json()["id"]
    refused = await revoke(shop, user(world.ada, world.org_b), in_a)
    assert refused.json()["error"]["code"] == "not_found", refused.text
    assert [row.id for row in await rows(id=in_a)] == [in_a]


async def test_token_actions_are_audited(shop: Bast, world: World) -> None:
    headers = user(world.ada, world.org_a)
    made = (await create(shop, headers, name="audited")).json()
    await revoke(shop, headers, made["id"])
    async with context(actor=SYSTEM, org=None):
        created = await AuditEntry.where(action="create_mcp_token").get()
        revoked = await AuditEntry.where(action="revoke_mcp_token").get()
    [c], [r] = created, revoked
    assert (c.outcome, r.outcome) == ("succeeded", "succeeded")
    assert c.inputs["name"] == "audited"
    assert r.inputs["id"] == made["id"]
    assert made["token"] not in str(c.inputs) + str(r.inputs)


def test_token_actions_are_never_tools(shop: Bast) -> None:
    for name in ("create_mcp_token", "list_mcp_tokens", "revoke_mcp_token"):
        assert action_registry[name].tool is False


def test_list_does_not_mutate(shop: Bast) -> None:
    assert action_registry["list_mcp_tokens"].mutates is False


# --- an app without organizations -------------------------------------------------------------------------


@pytest.fixture
async def roleshop(tmp_path: Path, fresh_process: None) -> AsyncIterator[Bast]:
    """tests/apps/roleshop.py (database, auth, audit: no organizations) with `mcp`."""
    sys.modules.pop("tests.apps.roleshop", None)
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/roles.db"
    app = Bast(
        modules=["tests.apps.roleshop"],
        features=["database", "auth", "audit", "mcp"],
        settings=Settings(database_url=url, app_key=SECRET),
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


async def _two_users() -> tuple[int, int]:
    async with context(actor=SYSTEM, org=None):
        ada = User(email="ada@x.io", password_hash=hash_password("correct horse battery"), name="Ada")
        bo = User(email="bo@x.io", password_hash=hash_password("correct horse battery"), name="Bo")
        await ada.save()
        await bo.save()
        return ada.id, bo.id


async def test_without_organizations_create_list_and_revoke_my_own_tokens(roleshop: Bast) -> None:
    ada_id, bo_id = await _two_users()
    ada, bo = user(ada_id, None), user(bo_id, None)
    made = await create(roleshop, ada)
    assert made.status_code == 200, made.text
    assert "organization_id" not in made.json()
    assert SHAPE.fullmatch(made.json()["token"])
    theirs = (await create(roleshop, bo)).json()["id"]
    assert [item["id"] for item in await listed(roleshop, ada)] == [made.json()["id"]]
    refused = await revoke(roleshop, ada, theirs)
    assert refused.json()["error"]["code"] == "not_found", refused.text
    assert [row.id for row in await rows(id=theirs)] == [theirs]
    assert (await revoke(roleshop, ada, made.json()["id"])).json() == {"ok": True}
    assert await listed(roleshop, ada) == []
    assert [item["id"] for item in await listed(roleshop, bo)] == [theirs]


async def test_without_organizations_token_names_are_unique_per_user(roleshop: Bast) -> None:
    ada_id, bo_id = await _two_users()
    ada = user(ada_id, None)
    assert (await create(roleshop, ada)).status_code == 200
    refused = await create(roleshop, ada)
    assert refused.json()["error"]["code"] == "validation_error", refused.text
    assert set(refused.json()["error"]["details"]) == {"name"}
    assert len(await rows(user_id=ada_id)) == 1
    assert (await create(roleshop, user(bo_id, None))).status_code == 200


# --- the per-user cap -------------------------------------------------------------------------------------

CAP = 3
CAP_MESSAGE = f"You already have the maximum of {CAP} personal MCP tokens; revoke one first"


def set_cap(app: Bast, monkeypatch: pytest.MonkeyPatch, cap: int = CAP) -> None:
    monkeypatch.setattr(bast_settings, "_settings", app.settings.model_copy(update={"mcp_token_max_per_user": cap}))


async def fill(app: Bast, headers: dict[str, str], count: int = CAP) -> list[int]:
    ids: list[int] = []
    for n in range(count):
        response = await create(app, headers, name=f"t{n}")
        assert response.status_code == 200, response.text
        ids.append(response.json()["id"])
    return ids


async def expire_one(token_id: int) -> None:
    async with context(actor=SYSTEM, org=None):
        token = await McpToken.find_or_fail(token_id)
        token.expires_at = datetime.now(UTC) - timedelta(minutes=1)
        await token.save()


def assert_capped(response: httpx.Response) -> None:
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert error["message"] == CAP_MESSAGE
    assert not error.get("details")


async def test_create_is_refused_at_the_cap(shop: Bast, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    set_cap(shop, monkeypatch)
    headers = user(world.ada, world.org_a)
    await fill(shop, headers)
    assert_capped(await create(shop, headers, name="one-too-many"))
    assert len(await rows(user_id=world.ada)) == CAP


async def test_revoking_frees_a_slot(shop: Bast, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    set_cap(shop, monkeypatch)
    headers = user(world.ada, world.org_a)
    ids = await fill(shop, headers)
    assert_capped(await create(shop, headers, name="extra"))
    assert (await revoke(shop, headers, ids[0])).json() == {"ok": True}
    assert (await create(shop, headers, name="extra")).status_code == 200


async def test_expired_tokens_do_not_count(shop: Bast, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    set_cap(shop, monkeypatch)
    headers = user(world.ada, world.org_a)
    ids = await fill(shop, headers)
    assert_capped(await create(shop, headers, name="extra"))
    await expire_one(ids[0])
    assert (await create(shop, headers, name="extra")).status_code == 200
    assert_capped(await create(shop, headers, name="again"))


async def test_tokens_without_expiry_count(shop: Bast, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A row with no `expires_at` is live (the column is nullable), so it counts."""
    from tests.support.mcp_tokens import make_token

    set_cap(shop, monkeypatch)
    for n in range(CAP):
        await make_token(world.ada, world.org_a, name=f"forever{n}")
    assert_capped(await create(shop, user(world.ada, world.org_a), name="extra"))


async def test_the_cap_is_per_organization(shop: Bast, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    set_cap(shop, monkeypatch)
    await fill(shop, user(world.ada, world.org_b))
    headers = user(world.ada, world.org_a)
    assert (await create(shop, headers, name="in-a")).status_code == 200
    await fill(shop, headers, CAP - 1)  # t0, t1: A now holds in-a, t0, t1
    assert_capped(await create(shop, headers, name="extra"))
    assert_capped(await create(shop, user(world.ada, world.org_b), name="extra"))


async def test_other_users_tokens_do_not_count(shop: Bast, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    set_cap(shop, monkeypatch)
    await fill(shop, user(world.bo, world.org_a))
    assert (await create(shop, user(world.ada, world.org_a), name="mine")).status_code == 200


async def test_without_organizations_the_cap_is_per_user(roleshop: Bast, monkeypatch: pytest.MonkeyPatch) -> None:
    set_cap(roleshop, monkeypatch)
    ada_id, bo_id = await _two_users()
    ada, bo = user(ada_id, None), user(bo_id, None)
    ids = await fill(roleshop, ada)
    assert_capped(await create(roleshop, ada, name="extra"))
    assert len(await rows(user_id=ada_id)) == CAP
    assert (await create(roleshop, bo, name="bos")).status_code == 200  # another user's count is separate
    await expire_one(ids[0])
    assert (await create(roleshop, ada, name="extra")).status_code == 200  # an expired token does not count
    assert (await revoke(roleshop, ada, ids[1])).json() == {"ok": True}
    assert (await create(roleshop, ada, name="after-revoke")).status_code == 200


# --- creating a token clears the caller's own expired ones --------------------------------------------------


async def test_an_expired_tokens_name_can_be_reused(shop: Bast, world: World) -> None:
    headers = user(world.ada, world.org_a)
    old = (await create(shop, headers, name="laptop")).json()["id"]
    await expire_one(old)
    again = await create(shop, headers, name="laptop")
    assert again.status_code == 200, again.text
    [row] = await rows(name="laptop")  # the expired one is gone (SQLite may hand its id to the new row)
    assert row.prefix == again.json()["prefix"]


async def test_create_deletes_only_the_callers_expired_rows_in_this_organization(shop: Bast, world: World) -> None:
    from tests.support.mcp_tokens import make_token

    past = datetime.now(UTC) - timedelta(days=1)
    await make_token(world.ada, world.org_a, name="mine", expires_at=past)
    await make_token(world.ada, world.org_a, name="forever", expires_at=None)
    await make_token(world.ada, world.org_b, name="other-org", expires_at=past)
    await make_token(world.bo, world.org_a, name="bos", expires_at=past)
    assert (await create(shop, user(world.ada, world.org_a), name="fresh")).status_code == 200
    assert sorted(r.name for r in await rows()) == ["bos", "forever", "fresh", "other-org"]


async def test_without_organizations_create_deletes_own_expired_rows(roleshop: Bast) -> None:
    ada_id, bo_id = await _two_users()
    ada = user(ada_id, None)
    old = (await create(roleshop, ada, name="old")).json()["id"]
    theirs = (await create(roleshop, user(bo_id, None), name="old")).json()["id"]
    await expire_one(old)
    await expire_one(theirs)
    assert (await create(roleshop, ada, name="old")).status_code == 200
    assert [r.id for r in await rows(id=theirs)] == [theirs]
    assert await rows(id=old) == []


# --- the cap over GraphQL, and at 1 -----------------------------------------------------------------------


async def test_graphql_create_at_the_cap_is_refused(shop: Bast, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    set_cap(shop, monkeypatch)
    headers = user(world.ada, world.org_a)
    await fill(shop, headers)
    async with client(shop) as http:
        response = await http.post(
            "/graphql", json={"query": 'mutation { createMcpToken(name: "gql") { id } }'}, headers=headers
        )
    body = response.json()
    assert body["data"] is None or body["data"].get("createMcpToken") is None, body
    [err] = body["errors"]
    assert err["extensions"]["code"] == "validation_error"
    assert err["message"] == CAP_MESSAGE
    assert len(await rows(user_id=world.ada)) == CAP


async def test_a_cap_of_one(shop: Bast, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    set_cap(shop, monkeypatch, 1)
    headers = user(world.ada, world.org_a)
    assert (await create(shop, headers, name="first")).status_code == 200
    refused = await create(shop, headers, name="second")
    assert refused.status_code == 422
    assert refused.json()["error"]["message"] == "You already have the maximum of 1 personal MCP tokens; revoke one first"
