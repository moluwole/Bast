"""Auth without organizations: app-wide roles (`UserRole`), global API keys, `AssignRole`."""

import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from bast import Actor, Bast, Settings, policy
from bast import context as bast_context
from bast._context import system
from bast.audit import AuditEntry
from bast.auth.models import User, UserRole
from bast.database import engine as bast_db
from bast.models import registry

APP_MODULE = "tests.apps.roleshop"
SECRET = SecretStr("global-roles-tests-secret-key-at-least-32-bytes")
PASSWORD = "correct horse battery"

Grant = Callable[[int, str], Awaitable[None]]


@pytest.fixture
async def client(tmp_path: Path, fresh_process: None) -> AsyncIterator[httpx.AsyncClient]:
    sys.modules.pop(APP_MODULE, None)
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/global_roles.db"
    app = Bast(
        modules=[APP_MODULE], features=["database", "auth", "audit"], settings=Settings(database_url=url, app_key=SECRET)
    )
    engine = app.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            yield c
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


@pytest.fixture
def grant(client: httpx.AsyncClient) -> Grant:
    async def _grant(user_id: int, role: str) -> None:
        async with bast_context(actor=system("test"), org=None):
            await UserRole(user_id=user_id, role=role).save()

    return _grant


async def _register(client: httpx.AsyncClient, email: str) -> tuple[int, dict[str, str]]:
    r = await client.post("/api/auth/register", json={"email": email, "password": PASSWORD, "name": "Someone"})
    assert r.status_code == 200, r.text
    assert set(r.json()) == {"access_token", "refresh_token", "token_type"}
    user_id = await _user_id(email)
    return user_id, {"Authorization": f"Bearer {r.json()['access_token']}"}


async def _user_id(email: str) -> int:
    async with bast_context(actor=system("test"), org=None):
        user = await User.where(email=email).first()
        assert user is not None
        return user.id


async def test_register_without_organizations_creates_user_without_roles(client: httpx.AsyncClient) -> None:
    user_id, headers = await _register(client, "a@example.com")
    async with bast_context(actor=system("test"), org=None):
        assert await UserRole.where(user_id=user_id).get() == []
    r = await client.post("/api/publish", headers=headers)
    assert r.status_code == 403


async def test_global_role_reaches_policies(client: httpx.AsyncClient, grant: Grant) -> None:
    user_id, headers = await _register(client, "b@example.com")
    assert (await client.post("/api/publish", headers=headers)).status_code == 403
    await grant(user_id, "editor")
    r = await client.post("/api/publish", headers=headers)
    assert r.status_code == 200, r.text
    assert r.json() == {"actor_type": "user", "roles": ["editor"]}


async def test_admin_cannot_grant_owner(client: httpx.AsyncClient, grant: Grant) -> None:
    admin_id, admin = await _register(client, "admin@example.com")
    target_id, _ = await _register(client, "target@example.com")
    await grant(admin_id, "admin")
    r = await client.post("/api/auth/roles", json={"user_id": target_id, "role": "owner"}, headers=admin)
    assert r.status_code == 403
    r = await client.post("/api/auth/roles", json={"user_id": target_id, "role": "editor"}, headers=admin)
    assert r.status_code == 200, r.text
    again = await client.post("/api/auth/roles", json={"user_id": target_id, "role": "editor"}, headers=admin)
    assert again.status_code == 200  # idempotent
    async with bast_context(actor=system("test"), org=None):
        assert [row.role for row in await UserRole.where(user_id=target_id).get()] == ["editor"]


async def test_assign_role_is_for_managers_only(client: httpx.AsyncClient, grant: Grant) -> None:
    user_id, headers = await _register(client, "plain@example.com")
    assert (await client.post("/api/auth/roles", json={"user_id": user_id, "role": "editor"}, headers=headers)).status_code == 403
    await grant(user_id, "owner")
    ok = await client.post("/api/auth/roles", json={"user_id": user_id, "role": "owner"}, headers=headers)
    assert ok.status_code == 200
    bad = await client.post("/api/auth/roles", json={"user_id": user_id, "role": "Bad Role"}, headers=headers)
    assert bad.status_code == 422
    assert bad.json()["error"]["details"] == {
        "role": [{"code": "not_a_role_name", "message": "Must be a role name: a letter, then letters, digits, '_' or '-' (at most 64)"}]
    }
    missing = await client.post("/api/auth/roles", json={"user_id": 99999, "role": "editor"}, headers=headers)
    assert missing.status_code == 404


async def test_global_api_key_carries_its_role(client: httpx.AsyncClient, grant: Grant) -> None:
    owner_id, owner = await _register(client, "owner@example.com")
    await grant(owner_id, "owner")
    r = await client.post("/api/auth/api-keys", json={"name": "ci", "role": "editor"}, headers=owner)
    assert r.status_code == 200, r.text
    key = r.json()["api_key"]
    called = await client.post("/api/publish", headers={"X-API-Key": key})
    assert called.status_code == 200, called.text
    assert called.json() == {"actor_type": "api_key", "roles": ["editor"]}


async def test_creating_api_keys_needs_a_global_manager(client: httpx.AsyncClient) -> None:
    _, headers = await _register(client, "nobody@example.com")
    r = await client.post("/api/auth/api-keys", json={"name": "ci", "role": "editor"}, headers=headers)
    assert r.status_code == 403


async def test_admin_cannot_create_an_owner_api_key(client: httpx.AsyncClient, grant: Grant) -> None:
    admin_id, admin = await _register(client, "keyadmin@example.com")
    await grant(admin_id, "admin")
    r = await client.post("/api/auth/api-keys", json={"name": "ci", "role": "owner"}, headers=admin)
    assert r.status_code == 403
    r = await client.post("/api/auth/api-keys", json={"name": "ci", "role": "admin"}, headers=admin)
    assert r.status_code == 200, r.text


async def test_inactive_user_with_a_global_role_is_refused(client: httpx.AsyncClient, grant: Grant) -> None:
    user_id, headers = await _register(client, "gone@example.com")
    await grant(user_id, "editor")
    assert (await client.post("/api/publish", headers=headers)).status_code == 200
    async with bast_context(actor=system("test"), org=None):
        user = await User.where(id=user_id).first()
        assert user is not None
        user.is_active = False
        await user.save()
    r = await client.post("/api/publish", headers=headers)
    assert r.status_code == 401


@pytest.mark.parametrize("key_role", ["owner", "admin"])
async def test_global_manager_api_key_can_assign_roles(client: httpx.AsyncClient, grant: Grant, key_role: str) -> None:
    owner_id, owner = await _register(client, "keyowner@example.com")
    target_id, _ = await _register(client, "keytarget@example.com")
    await grant(owner_id, "owner")
    r = await client.post("/api/auth/api-keys", json={"name": "ops", "role": key_role}, headers=owner)
    assert r.status_code == 200, r.text
    key = {"X-API-Key": r.json()["api_key"]}
    r = await client.post("/api/auth/roles", json={"user_id": target_id, "role": "editor"}, headers=key)
    assert r.status_code == 200, r.text
    async with bast_context(actor=system("test"), org=None):
        assert [row.role for row in await UserRole.where(user_id=target_id).get()] == ["editor"]


async def _create_key(client: httpx.AsyncClient, headers: dict[str, str], name: str, role: str) -> dict[str, Any]:
    r = await client.post("/api/auth/api-keys", json={"name": name, "role": role}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


async def test_global_keys_can_be_listed_revoked_and_rotated(client: httpx.AsyncClient, grant: Grant) -> None:
    owner_id, owner = await _register(client, "keymgr@example.com")
    await grant(owner_id, "owner")
    first = await _create_key(client, owner, "first", "editor")
    second = await _create_key(client, owner, "second", "editor")

    listed = await client.post("/api/auth/api-keys/list", headers=owner)
    assert listed.status_code == 200, listed.text
    assert [row["id"] for row in listed.json()] == [first["id"], second["id"]]
    assert all("organization_id" not in row and "secret_hash" not in row for row in listed.json())

    revoked = await client.post("/api/auth/api-keys/revoke", json={"id": first["id"]}, headers=owner)
    assert revoked.status_code == 200, revoked.text
    refused = await client.post("/api/publish", headers={"X-API-Key": first["api_key"]})
    assert refused.status_code == 401
    assert refused.json()["error"]["code"] == "unauthenticated"

    rotated = await client.post("/api/auth/api-keys/rotate", json={"id": second["id"]}, headers=owner)
    assert rotated.status_code == 200, rotated.text
    assert (await client.post("/api/publish", headers={"X-API-Key": second["api_key"]})).status_code == 401
    ok = await client.post("/api/publish", headers={"X-API-Key": rotated.json()["api_key"]})
    assert ok.status_code == 200, ok.text
    assert ok.json() == {"actor_type": "api_key", "roles": ["editor"]}


async def test_global_admin_cannot_revoke_or_rotate_an_owner_key(client: httpx.AsyncClient, grant: Grant) -> None:
    owner_id, owner = await _register(client, "keyowner2@example.com")
    admin_id, admin = await _register(client, "keyadmin2@example.com")
    await grant(owner_id, "owner")
    await grant(admin_id, "admin")
    key = await _create_key(client, owner, "root", "owner")

    for verb in ("revoke", "rotate"):
        r = await client.post(f"/api/auth/api-keys/{verb}", json={"id": key["id"]}, headers=admin)
        assert r.status_code == 403, r.text
    assert (await client.post("/api/auth/roles", json={"user_id": owner_id, "role": "owner"}, headers={"X-API-Key": key["api_key"]})).status_code == 200
    r = await client.post("/api/auth/api-keys/revoke", json={"id": key["id"]}, headers=owner)
    assert r.status_code == 200, r.text


async def test_managing_keys_needs_a_global_manager(client: httpx.AsyncClient) -> None:
    _, headers = await _register(client, "nokeys@example.com")
    for verb, body in (("list", None), ("revoke", {"id": 1}), ("rotate", {"id": 1})):
        r = await client.post(f"/api/auth/api-keys/{verb}", json=body, headers=headers)
        assert r.status_code == 403, (verb, r.text)


async def test_an_id_outside_the_key_range_is_a_validation_error(client: httpx.AsyncClient, grant: Grant) -> None:
    owner_id, owner = await _register(client, "bigid@example.com")
    await grant(owner_id, "owner")
    for verb in ("revoke", "rotate"):
        r = await client.post(f"/api/auth/api-keys/{verb}", json={"id": 2**63}, headers=owner)
        assert r.status_code == 422, (verb, r.text)
        assert r.json()["error"]["code"] == "validation_error"


async def test_global_revoke_is_audited(client: httpx.AsyncClient, grant: Grant) -> None:
    owner_id, owner = await _register(client, "audited@example.com")
    await grant(owner_id, "owner")
    key = await _create_key(client, owner, "gone", "editor")
    assert (await client.post("/api/auth/api-keys/revoke", json={"id": key["id"]}, headers=owner)).status_code == 200
    async with bast_context(actor=system("test"), org=None):
        entries = await AuditEntry.where(action="revoke_api_key").get()
    assert [(e.outcome, e.actor_type, e.actor_id, e.organization_id) for e in entries] == [
        ("succeeded", "user", str(owner_id), None)
    ]
    assert entries[0].inputs == {"id": key["id"]}


async def test_global_rotate_is_audited_without_the_new_key(client: httpx.AsyncClient, grant: Grant) -> None:
    owner_id, owner = await _register(client, "rotaudit@example.com")
    await grant(owner_id, "owner")
    key = await _create_key(client, owner, "turn", "editor")
    rotated = await client.post("/api/auth/api-keys/rotate", json={"id": key["id"]}, headers=owner)
    assert rotated.status_code == 200, rotated.text
    async with bast_context(actor=system("test"), org=None):
        entries = await AuditEntry.where(action="rotate_api_key").get()
    assert [(e.outcome, e.actor_type, e.actor_id, e.organization_id) for e in entries] == [
        ("succeeded", "user", str(owner_id), None)
    ]
    assert entries[0].inputs == {"id": key["id"]}
    assert rotated.json()["api_key"] not in str(entries[0].inputs)


async def test_a_key_revoked_through_graphql_is_refused_over_rest(client: httpx.AsyncClient, grant: Grant) -> None:
    owner_id, owner = await _register(client, "gql@example.com")
    await grant(owner_id, "owner")
    key = await _create_key(client, owner, "gql", "editor")
    assert (await client.post("/api/publish", headers={"X-API-Key": key["api_key"]})).status_code == 200

    r = await client.post(
        "/graphql",
        json={"query": "mutation ($id: Int!) { revokeApiKey(id: $id) { ok } }", "variables": {"id": key["id"]}},
        headers=owner,
    )
    assert r.status_code == 200, r.text
    assert "errors" not in r.json() and r.json()["data"]["revokeApiKey"] == {"ok": True}
    refused = await client.post("/api/publish", headers={"X-API-Key": key["api_key"]})
    assert refused.status_code == 401


def test_user_role_table_absent_with_organizations(settings: Settings, fresh_process: None) -> None:
    app = Bast(features=["database", "auth", "organizations"], settings=settings)
    assert "user_roles" not in registry.metadata.tables
    assert "organization_id" in registry.metadata.tables["api_keys"].c
    assert "/api/auth/roles" not in {getattr(route, "path", None) for route in app.routes}


def test_global_tables_without_organizations(settings: Settings, fresh_process: None) -> None:
    Bast(features=["database", "auth"], settings=settings)
    assert "user_roles" in registry.metadata.tables
    assert "organization_id" not in registry.metadata.tables["api_keys"].c
    assert "organizations" not in registry.metadata.tables


def test_auth_alone_is_a_valid_feature_set(settings: Settings, fresh_process: None) -> None:
    assert Bast(features=["database", "auth"], settings=settings).features == {"database", "auth"}


def test_assign_role_route_exists_without_organizations(settings: Settings, fresh_process: None) -> None:
    app = Bast(features=["database", "auth"], settings=settings)
    assert "/api/auth/roles" in {getattr(route, "path", None) for route in app.routes}


def _register_field(app: Bast) -> str:
    sdl = str(app.graphql_schema)
    return next(line for line in sdl.splitlines() if line.strip().startswith("register("))


def test_register_input_without_organizations_has_no_organization_name(settings: Settings, fresh_process: None) -> None:
    app = Bast(features=["database", "auth"], settings=settings)
    field = _register_field(app)
    assert "organizationName" not in field and "email: String!" in field
    assert [s.name for s in app.specs if s.path == "/auth/register"] == ["register_without_organizations"]


def test_register_input_with_organizations_is_the_0001_one(settings: Settings, fresh_process: None) -> None:
    app = Bast(features=["database", "auth", "organizations"], settings=settings)
    assert "organizationName: String!" in _register_field(app)
    assert [s.name for s in app.specs if s.path == "/auth/register"] == ["register"]


async def test_missing_organization_name_is_a_validation_error_with_organizations(
    tmp_path: Path, fresh_process: None
) -> None:
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/with_orgs.db"
    app = Bast(features=["database", "auth", "organizations"], settings=Settings(database_url=url, app_key=SECRET))
    engine = app.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.post("/api/auth/register", json={"email": "o@example.com", "password": PASSWORD, "name": "O"})
            assert r.status_code == 422
            assert r.json()["error"]["code"] == "validation_error"
            details = r.json()["error"]["details"]
            assert details == {"organization_name": [{"code": "missing", "message": "Field required"}]}
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


async def test_an_apps_own_assign_policy_still_grants_only_a_role_the_caller_holds(
    client: httpx.AsyncClient, grant: Grant
) -> None:
    """`roles.assign` opened to a role below admin (17tnw2bwm43): `roles.grant` decides which roles it may give."""

    @policy("roles.assign")
    def leads(actor: Actor, record: object | None) -> bool:
        return actor.has_role("team_lead")

    lead_id, lead = await _register(client, "lead@example.com")
    target_id, _ = await _register(client, "assignee@example.com")
    await grant(lead_id, "team_lead")
    for user_id in (lead_id, target_id):
        for role in ("owner", "admin", "editor"):
            r = await client.post("/api/auth/roles", json={"user_id": user_id, "role": role}, headers=lead)
            assert r.status_code == 403, r.text
    r = await client.post("/api/auth/roles", json={"user_id": target_id, "role": "team_lead"}, headers=lead)
    assert r.status_code == 200, r.text
    async with bast_context(actor=system("test"), org=None):
        assert [(row.user_id, row.role) for row in await UserRole.query().order_by("id").get()] == [
            (lead_id, "team_lead"),
            (target_id, "team_lead"),
        ]
