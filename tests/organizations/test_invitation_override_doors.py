"""An `InviteMember` / `AcceptInvitation` override through the doors (design 17tnw2buww3, 2.1 to 2.4): its `Extra`
fields are input on REST and GraphQL, a hook's refusal is the door's usual answer, a secret-typed Extra field is
redacted in the audit row, and the switch turns the override off with the built-in. Neither action is an MCP tool.
"""

from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from bast import Bast, Context, Settings
from bast._context import context
from bast.actions import ExtraInput, _registry_snapshot  # pyright: ignore[reportPrivateUsage]
from bast.audit import AuditEntry
from bast.auth import User, hash_password, issue_access_token
from bast.auth.actions import Password
from bast.errors import InvalidInput
from bast.organizations import AcceptInvitation, Invitation, InviteMember, Membership, Organization
from bast.organizations.actions import InvitationDraft
from tests.auth.test_auth_actions import outbox, token_in
from tests.support.mcp_tokens import SYSTEM, built, database_url, token_shop

PASSWORD = "a member's own passphrase"
DOOR_CODE = "door-code-4471"
seen: list[tuple[str, Any]] = []


def _declare() -> None:
    class DoorInvite(InviteMember, override=True):  # pyright: ignore[reportUnusedClass]
        """Invite with warehouses and a door code."""

        class Extra(ExtraInput):
            warehouse_ids: list[int] = []
            door_code: Password | None = None

        async def check(self, ctx: Context, draft: InvitationDraft, extra: ExtraInput) -> None:
            if draft.email.startswith("full"):
                raise InvalidInput("No seats left", details={"email": "No seats left"})

        async def created(self, ctx: Context, invitation: Invitation, extra: ExtraInput) -> None:
            seen.append(("created", extra.model_dump()))

    class DoorAccept(AcceptInvitation, override=True):  # pyright: ignore[reportUnusedClass]
        """Accept with a location choice."""

        class Extra(ExtraInput):
            all_locations: bool = True

        async def check(self, ctx: Context, invitation: Invitation, user: User, extra: ExtraInput) -> None:
            seen.append(("accept check", extra.model_dump()))


@pytest.fixture(autouse=True)
def _overrides() -> Iterator[None]:
    seen.clear()
    with _registry_snapshot():
        _declare()
        yield


async def _app(tmp_path: Path, settings: Settings, **options: Any) -> AsyncIterator[Bast]:
    async for app in built(token_shop(settings, database_url(tmp_path, "invite-override-doors"), **options)):
        yield app


@pytest.fixture
async def shop(tmp_path: Path, settings: Settings) -> AsyncIterator[Bast]:
    async for app in _app(tmp_path, settings):
        yield app


@pytest.fixture
async def client(shop: Bast) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=shop), base_url="http://test") as http:
        yield http


async def _owner() -> dict[str, str]:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name="Acme", slug="acme")
        await org.save()
        owner = User(email="owner@example.com", password_hash=hash_password(PASSWORD), name="Owner")
        await owner.save()
        await Membership(user_id=owner.id, organization_id=org.id, role="owner").save()
    return {"Authorization": f"Bearer {issue_access_token(owner.id)}", "X-Organization": str(org.id)}


async def test_rest_invite_takes_the_extra_fields(client: httpx.AsyncClient) -> None:
    headers = await _owner()
    payload = {"email": "new@example.com", "role": "member", "warehouse_ids": [3, 4]}
    response = await client.post("/api/auth/invitations", json=payload, headers=headers)

    assert response.status_code == 200, response.text
    assert seen == [("created", {"warehouse_ids": [3, 4], "door_code": None})]
    assert len(outbox()) == 1


async def test_rest_invite_refused_by_the_hook_is_a_422_and_sends_nothing(client: httpx.AsyncClient) -> None:
    headers = await _owner()
    response = await client.post(
        "/api/auth/invitations", json={"email": "full@example.com", "role": "member"}, headers=headers
    )

    assert response.status_code == 422, response.text
    assert response.json()["error"]["details"] == {"email": [{"code": "invalid", "message": "No seats left"}]}
    assert outbox() == []


async def test_rest_refuses_a_field_neither_the_builtin_nor_the_extra_has(client: httpx.AsyncClient) -> None:
    headers = await _owner()
    payload = {"email": "new@example.com", "role": "member", "warehouse_ids": [1]}
    response = await client.post("/api/auth/invitations", json={**payload, "seats": 3}, headers=headers)
    assert response.status_code == 422, response.text
    assert outbox() == []
    assert (await client.post("/api/auth/invitations", json=payload, headers=headers)).status_code == 200


async def test_graphql_invite_refused_by_the_hook_sends_nothing(client: httpx.AsyncClient) -> None:
    headers = await _owner()
    mutation = 'mutation { inviteMember(email: "full@example.com", role: "member", warehouseIds: [1]) { id } }'
    result = (await client.post("/graphql", json={"query": mutation}, headers=headers)).json()

    [error] = result["errors"]
    assert error["extensions"]["details"] == {"email": [{"code": "invalid", "message": "No seats left"}]}
    assert outbox() == []


async def test_a_secret_typed_extra_field_is_redacted_in_the_audit_row(client: httpx.AsyncClient) -> None:
    headers = await _owner()
    payload = {"email": "new@example.com", "role": "member", "door_code": DOOR_CODE}
    assert (await client.post("/api/auth/invitations", json=payload, headers=headers)).status_code == 200

    async with context(actor=SYSTEM, org=None):
        [entry] = await AuditEntry.where(action="invite_member").get()
    assert entry.inputs["email"] == "n***@example.com"  # masked by the default audit_redaction
    assert DOOR_CODE not in str(entry.inputs)


async def test_graphql_invite_takes_the_extra_fields(client: httpx.AsyncClient) -> None:
    headers = await _owner()
    mutation = 'mutation ($ids: [Int!]) { inviteMember(email: "new@example.com", role: "member", warehouseIds: $ids) { id } }'
    result = (await client.post("/graphql", json={"query": mutation, "variables": {"ids": [9]}}, headers=headers)).json()

    assert "errors" not in result, result
    assert seen == [("created", {"warehouse_ids": [9], "door_code": None})]


async def test_rest_accept_takes_the_extra_fields(client: httpx.AsyncClient) -> None:
    headers = await _owner()
    await client.post("/api/auth/invitations", json={"email": "new@example.com", "role": "member"}, headers=headers)
    token = token_in(outbox()[-1].text or "")

    response = await client.post(
        "/api/auth/invitations/accept",
        json={"token": token, "password": PASSWORD, "name": "New", "all_locations": False},
    )

    assert response.status_code == 200, response.text
    assert ("accept check", {"all_locations": False}) in seen


async def test_the_switch_turns_the_overrides_off_on_the_doors(tmp_path: Path, settings: Settings) -> None:
    off = {"invite_member": False, "accept_invitation": False}
    async for app in _app(tmp_path, settings, organization_actions=off):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            headers = await _owner()
            invite = await http.post(
                "/api/auth/invitations", json={"email": "new@example.com", "role": "member"}, headers=headers
            )
            accept = await http.post("/api/auth/invitations/accept", json={"token": "x", "password": PASSWORD})
        assert (invite.status_code, accept.status_code) == (404, 404)
        assert seen == []
