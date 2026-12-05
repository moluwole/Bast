"""Listing, revoking and rotating API keys (`api_keys.manage`)."""

import json
from typing import Any

import pytest

from bast._context import Actor, Context, context, system
from bast.actions import registry
from bast.audit import AuditEntry
from bast.auth import ApiKey, decode_access_token, resolve_request
from bast.auth import actions as auth_actions
from bast.auth.actions import CreateApiKey, ListApiKeys, RevokeApiKey, RotateApiKey
from bast.auth.request import resolve_stored_api_key
from bast.database import Database
from bast.errors import InvalidInput, NotFound, PolicyDenied, Unauthenticated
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
    assert [(e.outcome, e.actor_type, e.actor_id) for e in entries] == [
        ("denied", "user", str(owner_id)),
        ("succeeded", "user", str(owner_id)),
    ]
    assert all(e.organization_id == org_id and e.inputs == {"id": key["id"]} for e in entries)


async def test_rotate_replaces_the_key(database: Database, settings: Settings) -> None:
    owner_id, org_id = await _owner_org()
    old = await _create_key(owner_id, org_id, "ci", "clerk")

    new = await run(RotateApiKey, {"id": old["id"]}, actor=user_actor(owner_id, "admin"), org=org_id)

    assert set(new) == {"id", "name", "prefix", "role", "api_key"}
    assert new["name"] == "ci" and new["role"] == "clerk"
    assert new["id"] != old["id"] and new["prefix"] != old["prefix"]
    assert new["api_key"].startswith("bast_")
    async with context(actor=system("test"), org=None):
        assert await ApiKey.where(id=old["id"]).first() is None
        row = await ApiKey.where(id=new["id"]).first()
    assert row is not None and row.last_used_at is None
    assert row.organization_id == org_id  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
    with pytest.raises(Unauthenticated):
        await resolve_request({"X-API-Key": old["api_key"]}, settings)
    actor, organization_id = await resolve_request({"X-API-Key": new["api_key"]}, settings)
    assert actor == Actor(type="api_key", id=str(new["id"]), roles=frozenset({"clerk"}))
    assert organization_id == org_id
    with pytest.raises(Unauthenticated):
        await resolve_stored_api_key(old["id"])


async def test_a_rotated_key_never_gets_a_freed_id(database: Database) -> None:
    """The how-to's example: keys 1 and 2, revoke 2, rotate 1: the new key gets an id never handed out before.

    Not asserted to be `second + 1`: MySQL's `auto_increment_increment` and SQL Server's IDENTITY jumps
    may skip ids, and that is fine; reusing one is not."""
    owner_id, org_id = await _owner_org()
    first = await _create_key(owner_id, org_id, "ci", "clerk")
    second = await _create_key(owner_id, org_id, "ops")
    actor = user_actor(owner_id, "admin")
    await run(RevokeApiKey, {"id": second["id"]}, actor=actor, org=org_id)

    rotated = await run(RotateApiKey, {"id": first["id"]}, actor=actor, org=org_id)

    assert rotated["id"] not in (first["id"], second["id"])
    assert rotated["id"] > max(first["id"], second["id"])
    with pytest.raises(Unauthenticated):
        await resolve_stored_api_key(first["id"])
    with pytest.raises(Unauthenticated):
        await resolve_stored_api_key(second["id"])


async def test_rotate_is_atomic(database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    owner_id, org_id = await _owner_org()
    old = await _create_key(owner_id, org_id, "ci", "clerk")

    async def failing_delete(ctx: Context, key: ApiKey) -> None:
        raise RuntimeError("delete failed")

    monkeypatch.setattr(auth_actions, "_delete_api_key", failing_delete)
    with pytest.raises(RuntimeError, match="delete failed"):
        await run(RotateApiKey, {"id": old["id"]}, actor=user_actor(owner_id, "admin"), org=org_id)
    monkeypatch.undo()

    async with context(actor=system("test"), org=None):
        rows = await ApiKey.where(organization_id=org_id).get()
    assert [row.id for row in rows] == [old["id"]]
    actor, _ = await resolve_request({"X-API-Key": old["api_key"]}, settings)
    assert actor.id == str(old["id"])


async def test_rotate_twice_with_the_same_id(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    old = await _create_key(owner_id, org_id, "ci")
    admin = user_actor(owner_id, "admin")

    await run(RotateApiKey, {"id": old["id"]}, actor=admin, org=org_id)
    with pytest.raises(NotFound, match="API key not found"):
        await run(RotateApiKey, {"id": old["id"]}, actor=admin, org=org_id)

    async with context(actor=system("test"), org=None):
        assert len(await ApiKey.where(name="ci", organization_id=org_id).get()) == 1


async def test_rotate_a_key_in_another_organization_is_not_found(database: Database, settings: Settings) -> None:
    owner_id, org_id = await _owner_org()
    other = await register("other@example.com", "Other Corp")
    other_owner = decode_access_token(other["access_token"])
    foreign = await _create_key(other_owner, other["organization_id"], "foreign")

    with pytest.raises(NotFound, match="API key not found"):
        await run(RotateApiKey, {"id": foreign["id"]}, actor=user_actor(owner_id, "owner"), org=org_id)

    await resolve_request({"X-API-Key": foreign["api_key"]}, settings)


async def test_admin_cannot_rotate_an_owner_key(database: Database, settings: Settings) -> None:
    owner_id, org_id = await _owner_org()
    key = await _create_key(owner_id, org_id, "root", "owner")

    with pytest.raises(PolicyDenied, match="Only an owner can rotate an owner key"):
        await run(RotateApiKey, {"id": key["id"]}, actor=user_actor(owner_id, "admin"), org=org_id)
    async with context(actor=system("test"), org=None):
        assert await ApiKey.where(id=key["id"]).first() is not None
    await resolve_request({"X-API-Key": key["api_key"]}, settings)

    new = await run(RotateApiKey, {"id": key["id"]}, actor=user_actor(owner_id, "owner"), org=org_id)
    assert new["role"] == "owner" and new["id"] != key["id"]


async def test_rotate_is_audited_without_the_new_key(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    old = await _create_key(owner_id, org_id, "ci")

    new = await run(RotateApiKey, {"id": old["id"]}, actor=user_actor(owner_id, "admin"), org=org_id)

    async with context(actor=system("test"), org=None):
        entries = await AuditEntry.where(action="rotate_api_key").get()
        every = await AuditEntry.query().get()
    assert [(e.outcome, e.actor_type, e.actor_id, e.organization_id) for e in entries] == [
        ("succeeded", "user", str(owner_id), org_id)
    ]
    assert entries[0].inputs == {"id": old["id"]}
    for entry in every:
        dumped = json.dumps(entry.inputs)
        assert new["api_key"] not in dumped and old["api_key"] not in dumped


def test_api_key_management_actions_are_registered() -> None:
    assert registry["revoke_api_key"].path == "/auth/api-keys/revoke"
    assert registry["revoke_api_key"].policy == "api_keys.manage"
    assert registry["list_api_keys"].path == "/auth/api-keys/list"
    assert registry["list_api_keys"].policy == "api_keys.manage"
    assert registry["list_api_keys"].mutates is False
    assert registry["rotate_api_key"].path == "/auth/api-keys/rotate"
    assert registry["rotate_api_key"].policy == "api_keys.manage"


@pytest.mark.parametrize("action", [RevokeApiKey, RotateApiKey])
@pytest.mark.parametrize("key_id", [2**63, 2**70, 0, -1])
async def test_an_id_outside_the_key_range_is_invalid_input(
    database: Database, action: type[RevokeApiKey | RotateApiKey], key_id: int
) -> None:
    owner_id, org_id = await _owner_org()
    with pytest.raises(InvalidInput):
        await run(action, {"id": key_id}, actor=user_actor(owner_id, "owner"), org=org_id)


async def test_an_api_key_caller_needs_a_manager_role(database: Database, settings: Settings) -> None:
    owner_id, org_id = await _owner_org()
    member = await _create_key(owner_id, org_id, "reader", "member")
    admin = await _create_key(owner_id, org_id, "ops", "admin")
    target = await _create_key(owner_id, org_id, "ci")
    member_actor, _ = await resolve_request({"X-API-Key": member["api_key"]}, settings)
    admin_actor, admin_org = await resolve_request({"X-API-Key": admin["api_key"]}, settings)

    with pytest.raises(PolicyDenied):
        await run(RevokeApiKey, {"id": target["id"]}, actor=member_actor, org=org_id)
    assert await run(RevokeApiKey, {"id": target["id"]}, actor=admin_actor, org=admin_org) == {"ok": True}

    async with context(actor=system("test"), org=None):
        assert [row.id for row in await ApiKey.where(organization_id=org_id).order_by("id").get()] == [
            member["id"],
            admin["id"],
        ]
        entry = await AuditEntry.where(action="revoke_api_key", outcome="succeeded").first_or_fail()
    assert (entry.actor_type, entry.actor_id) == ("api_key", str(admin["id"]))


@pytest.mark.parametrize("action", [RevokeApiKey, RotateApiKey])
async def test_revoke_and_rotate_need_an_organization(
    database: Database, action: type[RevokeApiKey | RotateApiKey]
) -> None:
    owner_id, org_id = await _owner_org()
    key = await _create_key(owner_id, org_id, "ci")

    with pytest.raises(PolicyDenied):
        await run(action, {"id": key["id"]}, actor=user_actor(owner_id, "owner"), org=None)
    async with context(actor=system("test"), org=None):
        assert await ApiKey.where(id=key["id"]).first() is not None


@pytest.mark.parametrize("action", [RevokeApiKey, RotateApiKey])
async def test_an_owner_key_in_another_organization_is_not_found_for_an_admin(
    database: Database, settings: Settings, action: type[RevokeApiKey | RotateApiKey]
) -> None:
    owner_id, org_id = await _owner_org()
    other = await register("other@example.com", "Other Corp")
    other_owner = decode_access_token(other["access_token"])
    foreign = await _create_key(other_owner, other["organization_id"], "root", "owner")

    with pytest.raises(NotFound, match="API key not found"):
        await run(action, {"id": foreign["id"]}, actor=user_actor(owner_id, "admin"), org=org_id)
    await resolve_request({"X-API-Key": foreign["api_key"]}, settings)
