"""Listing and removing members through the doors: REST status codes and error bodies, and the GraphQL shape.

The action-level rules are in tests/organizations/test_members.py; these check what a client sees. The app is
the minishop with every feature and `mcp` (as in tests/auth/test_invitation_proof_doors.py).
"""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from bast import Bast, Settings
from bast._context import context
from bast.auth import User, hash_password, issue_access_token
from bast.organizations import Invitation, Membership, Organization
from tests.auth.test_auth_actions import outbox, token_in
from tests.support.mcp_tokens import SYSTEM, built, database_url, token_shop

PASSWORD = "a member's own passphrase"


@pytest.fixture
async def shop(tmp_path: Path, settings: Settings) -> AsyncIterator[Bast]:
    async for app in built(token_shop(settings, database_url(tmp_path, "member-doors"))):
        yield app


@pytest.fixture
async def client(shop: Bast) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=shop), base_url="http://test") as http:
        yield http


class World:
    """An organization with an owner, an admin and a member."""

    def __init__(self, org: int, owner: int, admin: int, member: int) -> None:
        self.org, self.owner, self.admin, self.member = org, owner, admin, member

    def headers(self, user_id: int) -> dict[str, str]:
        return {"Authorization": f"Bearer {issue_access_token(user_id)}", "X-Organization": str(self.org)}


@pytest.fixture
async def world(shop: Bast) -> World:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name="Acme", slug="acme")
        await org.save()
        ids: dict[str, int] = {}
        for role in ("owner", "admin", "member"):
            user = User(email=f"{role}@example.com", password_hash=hash_password(PASSWORD), name=role.title())
            await user.save()
            await Membership(user_id=user.id, organization_id=org.id, role=role).save()
            ids[role] = user.id
        return World(org.id, ids["owner"], ids["admin"], ids["member"])


# --- REST ------------------------------------------------------------------------------------------------


async def _list(client: httpx.AsyncClient, world: World, caller: int) -> httpx.Response:
    return await client.post("/api/auth/members/list", headers=world.headers(caller))


async def _remove(client: httpx.AsyncClient, world: World, caller: int, user_id: int) -> httpx.Response:
    return await client.post("/api/auth/members/remove", json={"user_id": user_id}, headers=world.headers(caller))


async def test_rest_owner_lists_the_members(client: httpx.AsyncClient, world: World) -> None:
    response = await _list(client, world, world.owner)

    assert response.status_code == 200, response.text
    rows = response.json()
    assert [(row["user_id"], row["role"]) for row in rows] == [
        (world.owner, "owner"),
        (world.admin, "admin"),
        (world.member, "member"),
    ]
    assert set(rows[0]) == {"user_id", "name", "email", "role", "status", "joined_at"}
    assert rows[0]["joined_at"].endswith("Z")  # the shape the docs show


async def test_rest_admin_cannot_remove_an_owner(client: httpx.AsyncClient, world: World) -> None:
    response = await _remove(client, world, world.admin, world.owner)

    assert response.status_code == 403, response.text
    assert response.json()["error"]["message"] == "Only an owner can remove an owner"


async def test_rest_removing_yourself_is_refused_with_details(client: httpx.AsyncClient, world: World) -> None:
    response = await _remove(client, world, world.admin, world.admin)

    assert response.status_code == 422, response.text
    assert response.json()["error"] == {
        "code": "validation_error",
        "message": "You cannot remove yourself from the organization",
        "details": {"user_id": [{"code": "cannot_remove_self", "message": "You cannot remove yourself"}]},
    }


async def test_rest_an_unknown_member_is_not_found(client: httpx.AsyncClient, world: World) -> None:
    response = await _remove(client, world, world.owner, 987654)

    assert response.status_code == 404, response.text
    assert response.json()["error"]["message"] == "Member not found"


async def test_rest_removal_succeeds_and_the_removed_members_next_request_is_refused(
    client: httpx.AsyncClient, world: World
) -> None:
    assert (await _list(client, world, world.admin)).status_code == 200

    response = await _remove(client, world, world.owner, world.admin)

    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "user_id": world.admin}
    refused = await _list(client, world, world.admin)
    assert refused.status_code == 403, refused.text
    assert refused.json()["error"]["message"] == "You are not a member of this organization"


async def _invite(client: httpx.AsyncClient, world: World, caller: int, email: str, **extra: Any) -> httpx.Response:
    return await client.post(
        "/api/auth/invitations", json={"email": email, "role": "member", **extra}, headers=world.headers(caller)
    )


async def _invitations(world: World) -> list[str]:
    async with context(actor=SYSTEM, org=None):
        return [i.email for i in await Invitation.where(organization_id=world.org, cancelled_at=None).order_by("id").get()]


async def test_rest_removing_an_admin_cancels_the_invitation_they_sent(client: httpx.AsyncClient, world: World) -> None:
    sent = await _invite(client, world, world.admin, "friend@example.com")
    assert sent.status_code == 200, sent.text
    token = token_in(outbox()[-1].text or "")

    removed = await _remove(client, world, world.owner, world.admin)

    assert removed.status_code == 200, removed.text
    assert await _invitations(world) == []
    accepted = await client.post(
        "/api/auth/invitations/accept", json={"token": token, "password": PASSWORD, "name": "Friend"}
    )
    assert accepted.status_code == 422, accepted.text
    assert accepted.json()["error"] == {
        "code": "validation_error",
        "message": "Invalid or expired invitation",
        "details": {"token": [{"code": "invalid_or_expired", "message": "Invalid or expired"}]},
    }


async def test_rest_invite_refuses_a_client_sent_inviter(client: httpx.AsyncClient, world: World) -> None:
    response = await _invite(client, world, world.admin, "friend@example.com", invited_by_id=world.owner)

    assert response.status_code == 422, response.text
    assert response.json()["error"]["details"] == {"invited_by_id": [{"code": "extra_forbidden", "message": "Extra inputs are not permitted"}]}
    assert await _invitations(world) == []
    assert outbox() == []


# --- GraphQL ---------------------------------------------------------------------------------------------


async def _graphql(client: httpx.AsyncClient, world: World, caller: int, query: str, **variables: Any) -> Any:
    response = await client.post(
        "/graphql", json={"query": query, "variables": variables}, headers=world.headers(caller)
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_graphql_list_members_query(client: httpx.AsyncClient, world: World) -> None:
    result = await _graphql(client, world, world.owner, "{ listMembers { userId } }")

    rows = result["data"]["listMembers"]
    assert [row["userId"] for row in rows] == [world.owner, world.admin, world.member]


async def test_graphql_remove_member_mutation(client: httpx.AsyncClient, world: World) -> None:
    mutation = "mutation ($userId: Int!) { removeMember(userId: $userId) { ok userId } }"

    result = await _graphql(client, world, world.owner, mutation, userId=world.member)

    assert result == {"data": {"removeMember": {"ok": True, "userId": world.member}}}
    refused = await _graphql(client, world, world.admin, mutation, userId=world.admin)
    [error] = refused["errors"]
    assert (error["message"], error["extensions"]["code"]) == (
        "You cannot remove yourself from the organization",
        "validation_error",
    )
    assert error["extensions"]["details"] == {"user_id": [{"code": "cannot_remove_self", "message": "You cannot remove yourself"}]}


async def test_graphql_removing_an_admin_cancels_the_invitation_they_sent(
    client: httpx.AsyncClient, world: World
) -> None:
    invite = "mutation ($email: String!) { inviteMember(email: $email, role: \"member\") { id } }"
    sent = await _graphql(client, world, world.admin, invite, email="friend@example.com")
    assert "errors" not in sent, sent
    token = token_in(outbox()[-1].text or "")
    mutation = "mutation ($userId: Int!) { removeMember(userId: $userId) { ok userId } }"

    await _graphql(client, world, world.owner, mutation, userId=world.admin)

    assert await _invitations(world) == []
    accept = "mutation ($token: String!) { acceptInvitation(token: $token, password: \"x\", name: \"Friend\") { ok } }"
    refused = await _graphql(client, world, world.owner, accept, token=token)
    [error] = refused["errors"]
    assert (error["message"], error["extensions"]["details"]) == (
        "Invalid or expired invitation",
        {"token": [{"code": "invalid_or_expired", "message": "Invalid or expired"}]},
    )
