"""Listing, revoking and rotating API keys (`api_keys.manage`)."""

from typing import Any

import pytest

from bast.actions import registry
from bast.auth import decode_access_token
from bast.auth.actions import CreateApiKey, ListApiKeys
from bast.database import Database
from bast.errors import PolicyDenied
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


def test_api_key_management_actions_are_registered() -> None:
    assert registry["list_api_keys"].path == "/auth/api-keys/list"
    assert registry["list_api_keys"].policy == "api_keys.manage"
