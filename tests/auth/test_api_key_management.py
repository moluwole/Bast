"""Listing, revoking and rotating API keys (`api_keys.manage`)."""

from typing import Any

import pytest

from bast._context import Actor, context, system
from bast.actions import registry
from bast.audit import AuditEntry
from bast.auth import ApiKey, decode_access_token, resolve_request
from bast.auth.actions import CreateApiKey, ListApiKeys, RevokeApiKey
from bast.auth.request import resolve_stored_api_key
from bast.database import Database
from bast.errors import NotFound, PolicyDenied, Unauthenticated
from bast.settings import Settings
from tests.auth.test_auth_actions import register, run, user_actor


async def _owner_org() -> tuple[int, int]:
    result = await register()
    return decode_access_token(result["access_token"]), result["organization_id"]


async def _create_key(user_id: int, org_id: int, name: str, role: str = "agent") -> dict[str, Any]:
    return await run(
        CreateApiKey,
        {"name": name, "role": role},
        actor=user_actor(user_id, "owner"),
        org=org_id,
    )


async def test_list_api_keys_shows_the_organizations_keys_without_secrets(
    database: Database,
) -> None:
    owner_id, org_id = await _owner_org()
    first = await _create_key(owner_id, org_id, "ci")
    second = await _create_key(owner_id, org_id, "deploy", "admin")
    other = await register("other@example.com", "Other Corp")
    other_owner = decode_access_token(other["access_token"])
    foreign = await _create_key(other_owner, other["organization_id"], "foreign")

    rows = await run(ListApiKeys, {}, actor=user_actor(owner_id, "admin"), org=org_id)

    assert [row["id"] for row in rows] == [first["id"], second["id"]]
    assert foreign["id"] not in [row["id"] for row in rows]
    for row, created in zip(rows, (first, second), strict=True):
        assert set(row) == {
            "id",
            "name",
            "prefix",
            "role",
            "last_used_at",
            "created_at",
            "organization_id",
        }
        assert row["name"] == created["name"] and row["prefix"] == created["prefix"]
        assert row["role"] == created["role"] and row["organization_id"] == org_id
        assert row["last_used_at"] is None
        assert "secret_hash" not in row and "api_key" not in row
        assert all(created["api_key"] not in str(value) for value in row.values())


async def test_list_api_keys_needs_a_manager_in_an_organization(
    database: Database,
) -> None:
    owner_id, org_id = await _owner_org()
    with pytest.raises(PolicyDenied):
        await run(ListApiKeys, {}, actor=user_actor(owner_id, "member"), org=org_id)
    with pytest.raises(PolicyDenied):
        await run(ListApiKeys, {}, actor=user_actor(owner_id, "owner"), org=None)


async def test_revoke_deletes_the_key_and_it_is_refused_at_once(database: Database, settings: Settings) -> None:
    owner_id, org_id = await _owner_org()
    key = await _create_key(owner_id, org_id, "ci")
    await resolve_request({"X-API-Key": key["api_key"]}, settings)

    answer = await run(RevokeApiKey, {"id": key["id"]}, actor=user_actor(owner_id, "admin"), org=org_id)

    assert answer == {"ok": True}
    async with context(actor=system("test"), org=None):
        assert await ApiKey.where(id=key["id"]).first() is None
    with pytest.raises(Unauthenticated, match="Invalid API key"):
        await resolve_request({"X-API-Key": key["api_key"]}, settings)
    with pytest.raises(Unauthenticated):
        await resolve_stored_api_key(key["id"])


async def test_revoke_a_key_in_another_organization_is_not_found(database: Database, settings: Settings) -> None:
    owner_id, org_id = await _owner_org()
    other = await register("other@example.com", "Other Corp")
    other_owner = decode_access_token(other["access_token"])
    foreign = await _create_key(other_owner, other["organization_id"], "foreign")

    with pytest.raises(NotFound, match="API key not found"):
        await run(RevokeApiKey, {"id": foreign["id"]}, actor=user_actor(owner_id, "owner"), org=org_id)

    await resolve_request({"X-API-Key": foreign["api_key"]}, settings)


async def test_revoke_unknown_id_is_not_found(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    with pytest.raises(NotFound, match="API key not found"):
        await run(RevokeApiKey, {"id": 999999}, actor=user_actor(owner_id, "owner"), org=org_id)


async def test_admin_cannot_revoke_an_owner_key_but_an_owner_can(database: Database, settings: Settings) -> None:
    owner_id, org_id = await _owner_org()
    key = await _create_key(owner_id, org_id, "root", "owner")

    with pytest.raises(PolicyDenied, match="Only an owner can revoke an owner key"):
        await run(RevokeApiKey, {"id": key["id"]}, actor=user_actor(owner_id, "admin"), org=org_id)
    async with context(actor=system("test"), org=None):
        assert await ApiKey.where(id=key["id"]).first() is not None
    await resolve_request({"X-API-Key": key["api_key"]}, settings)

    assert await run(RevokeApiKey, {"id": key["id"]}, actor=user_actor(owner_id, "owner"), org=org_id) == {
        "ok": True
    }
    async with context(actor=system("test"), org=None):
        assert await ApiKey.where(id=key["id"]).first() is None


async def test_revoke_needs_a_manager(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    key = await _create_key(owner_id, org_id, "ci")

    with pytest.raises(PolicyDenied):
        await run(RevokeApiKey, {"id": key["id"]}, actor=user_actor(owner_id, "member"), org=org_id)
    async with context(actor=system("test"), org=None):
        assert await ApiKey.where(id=key["id"]).first() is not None

    admin_key = Actor(type="api_key", id=str(key["id"]), roles=frozenset({"admin"}))
    assert await run(RevokeApiKey, {"id": key["id"]}, actor=admin_key, org=org_id) == {"ok": True}
    async with context(actor=system("test"), org=None):
        assert await ApiKey.where(id=key["id"]).first() is None


async def test_revoke_is_audited(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    key = await _create_key(owner_id, org_id, "ci")

    with pytest.raises(PolicyDenied):
        await run(RevokeApiKey, {"id": key["id"]}, actor=user_actor(owner_id, "member"), org=org_id)
    await run(RevokeApiKey, {"id": key["id"]}, actor=user_actor(owner_id, "admin"), org=org_id)

    async with context(actor=system("test"), org=None):
        entries = await AuditEntry.where(action="revoke_api_key").order_by("id").get()
    assert [e.outcome for e in entries] == ["denied", "succeeded"]
    assert all(e.organization_id == org_id and e.inputs == {"id": key["id"]} for e in entries)


def test_api_key_management_actions_are_registered() -> None:
    assert registry["revoke_api_key"].path == "/auth/api-keys/revoke"
    assert registry["revoke_api_key"].policy == "api_keys.manage"
    assert registry["list_api_keys"].path == "/auth/api-keys/list"
    assert registry["list_api_keys"].policy == "api_keys.manage"
