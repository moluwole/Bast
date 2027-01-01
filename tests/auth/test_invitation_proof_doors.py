"""Proof of control when accepting an invitation, through every door (ClickUp 17tnw2bq3qq).

The action-level rules (tests/auth/test_invitation_proof.py) hold the same over REST, GraphQL and the MCP
tool door: the token alone is refused for an existing account, being signed in as it (an access token, or a
personal MCP token) is proof, and so is its password. The app is the minishop with every feature and `mcp`;
`AcceptInvitation` is not a tool, so the tool door serves a test-only subclass marked as one.
"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.datastructures import Headers

from bast import Bast, Settings
from bast._context import context
from bast.auth import ApiKey, User, hash_password, issue_access_token, new_api_key, new_opaque_token
from bast.mcp.door import call_tool
from bast.organizations import AcceptInvitation, Invitation, Membership, Organization
from tests.support.mcp import body, error
from tests.support.mcp_tokens import SYSTEM, bearer, built, database_url, make_token, token_shop

PASSWORD = "alice's own passphrase"
ALICE = "alice@example.com"
MISSING_PROOF = "This invitation is for an existing account: sign in as that account, or send its password"
MISSING_DETAILS = {"password": [{"code": "proof_required", "message": "Sign in as the invited account, or send its password"}]}
INCORRECT = "Incorrect password"
INCORRECT_DETAILS = {"password": [{"code": "wrong_password", "message": "Incorrect password"}]}
TOOL = "accept_invitation_tool"
MUTATION = """
mutation ($token: String!, $password: String) {
  acceptInvitation(token: $token, password: $password) { ok organizationId }
}
"""


def _define() -> None:
    class AcceptInvitationTool(AcceptInvitation):
        """AcceptInvitation served as a tool (test only: the built-in is not one)."""

        tool = True
        path = "/test/invitations/accept-tool"

    del AcceptInvitationTool


@pytest.fixture
async def shop(tmp_path: Path, settings: Settings) -> AsyncIterator[Bast]:
    _define()
    async for app in built(token_shop(settings, database_url(tmp_path, "invitation-doors"))):
        yield app


@pytest.fixture
async def client(shop: Bast) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=shop), base_url="http://test") as http:
        yield http


class World:
    """Alice's existing account, and an organization that invited her address (one unspent token)."""

    def __init__(self, alice: int, org: int, token: str) -> None:
        self.alice, self.org, self.token = alice, org, token


async def _member_elsewhere(user_id: int, slug: str) -> int:
    """A home organization `user_id` owns (a personal MCP token is issued for one of the user's organizations)."""
    async with context(actor=SYSTEM, org=None):
        home = Organization(name=slug, slug=slug)
        await home.save()
        await Membership(user_id=user_id, organization_id=home.id, role="owner").save()
        return home.id


@pytest.fixture
async def world(shop: Bast) -> World:
    plaintext, token_hash = new_opaque_token()
    async with context(actor=SYSTEM, org=None):
        org = Organization(name="Inviting Org", slug="inviting-org")
        await org.save()
        alice = User(email=ALICE, password_hash=hash_password(PASSWORD), name="Alice")
        await alice.save()
        await Invitation(
            organization_id=org.id,
            email=ALICE,
            role="admin",
            token_hash=token_hash,
            expires_at=datetime.now(UTC) + timedelta(days=1),
        ).save()
        return World(alice.id, org.id, plaintext)


async def _membership_role(world: World) -> str | None:
    async with context(actor=SYSTEM, org=None):
        membership = await Membership.where(user_id=world.alice, organization_id=world.org).first()
        return None if membership is None else membership.role


async def _unspent(world: World) -> bool:
    async with context(actor=SYSTEM, org=None):
        invitation = await Invitation.where(organization_id=world.org).first_or_fail()
        return invitation.accepted_at is None and await _membership_role(world) is None


def _alice_bearer(world: World) -> dict[str, str]:
    return {"Authorization": f"Bearer {issue_access_token(world.alice)}"}


# --- REST ------------------------------------------------------------------------------------------------


async def _rest(
    client: httpx.AsyncClient, payload: dict[str, Any], headers: dict[str, str] | None = None
) -> httpx.Response:
    return await client.post("/api/auth/invitations/accept", json=payload, headers=headers or {})


async def test_rest_token_alone_is_refused(client: httpx.AsyncClient, world: World) -> None:
    response = await _rest(client, {"token": world.token})
    assert response.status_code == 422, response.text
    assert response.json()["error"] == {
        "code": "validation_error",
        "message": MISSING_PROOF,
        "details": MISSING_DETAILS,
    }
    assert await _unspent(world)


async def test_rest_wrong_password_is_refused(client: httpx.AsyncClient, world: World) -> None:
    response = await _rest(client, {"token": world.token, "password": "not the password"})
    assert response.status_code == 422, response.text
    assert response.json()["error"] == {"code": "validation_error", "message": INCORRECT, "details": INCORRECT_DETAILS}
    assert await _unspent(world)


async def test_rest_password_accepts(client: httpx.AsyncClient, world: World) -> None:
    response = await _rest(client, {"token": world.token, "password": PASSWORD})
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "organization_id": world.org}
    assert await _membership_role(world) == "admin"


async def test_rest_signed_in_as_alice_accepts(client: httpx.AsyncClient, world: World) -> None:
    response = await _rest(client, {"token": world.token}, _alice_bearer(world))
    assert response.status_code == 200, response.text
    assert await _membership_role(world) == "admin"


async def test_rest_new_account_with_a_short_password_is_refused(client: httpx.AsyncClient, world: World) -> None:
    plaintext, token_hash = new_opaque_token()
    async with context(actor=SYSTEM, org=None):
        await Invitation(
            organization_id=world.org,
            email="new@example.com",
            role="member",
            token_hash=token_hash,
            expires_at=datetime.now(UTC) + timedelta(days=1),
        ).save()
    response = await _rest(client, {"token": plaintext, "password": "short", "name": "New"})
    assert response.status_code == 422, response.text
    assert response.json()["error"]["details"] == {"password": [{"code": "password_too_short", "message": "Must be at least 12 characters"}]}
    async with context(actor=SYSTEM, org=None):
        assert await User.where(email="new@example.com").count() == 0


async def test_rest_another_users_bearer_is_not_proof(client: httpx.AsyncClient, world: World) -> None:
    async with context(actor=SYSTEM, org=None):
        bob = User(email="bob@example.com", password_hash=hash_password(PASSWORD), name="Bob")
        await bob.save()
    response = await _rest(client, {"token": world.token}, {"Authorization": f"Bearer {issue_access_token(bob.id)}"})
    assert response.status_code == 422, response.text
    assert response.json()["error"]["message"] == MISSING_PROOF
    assert await _unspent(world)


async def test_rest_api_key_is_not_proof(client: httpx.AsyncClient, world: World) -> None:
    """The REST door takes an API key in `X-API-Key` (not as a bearer); an API key is no one's sign-in."""
    plain, prefix, secret_hash = new_api_key()
    async with context(actor=SYSTEM, org=None):
        await ApiKey(name="ci", prefix=prefix, secret_hash=secret_hash, role="admin", organization_id=world.org).save()
    response = await _rest(client, {"token": world.token}, {"X-API-Key": plain})
    assert response.status_code == 422, response.text
    assert response.json()["error"]["message"] == MISSING_PROOF
    assert await _unspent(world)


async def test_rest_signed_out_token_is_not_proof(client: httpx.AsyncClient, world: World) -> None:
    """An access token from before a sign-out everywhere (the session generation moved on) proves nothing."""
    stale = _alice_bearer(world)
    async with context(actor=SYSTEM, org=None):
        alice = await User.find_or_fail(world.alice)
        alice.session_generation = (alice.session_generation or 0) + 1  # what every sign-out everywhere does
        await alice.save()
    response = await _rest(client, {"token": world.token}, stale)
    assert response.status_code != 200, response.text
    assert await _unspent(world)


# --- GraphQL ---------------------------------------------------------------------------------------------


async def _graphql(client: httpx.AsyncClient, variables: dict[str, Any], headers: dict[str, str] | None = None) -> Any:
    response = await client.post("/graphql", json={"query": MUTATION, "variables": variables}, headers=headers or {})
    assert response.status_code == 200, response.text
    return response.json()


def _graphql_error(result: Any) -> tuple[str, Any, Any]:
    [first] = result["errors"]
    extensions: dict[str, Any] = first.get("extensions") or {}
    return first["message"], extensions.get("code"), extensions.get("details")


async def test_graphql_token_alone_is_refused(client: httpx.AsyncClient, world: World) -> None:
    result = await _graphql(client, {"token": world.token})
    assert _graphql_error(result) == (MISSING_PROOF, "validation_error", MISSING_DETAILS)
    assert await _unspent(world)


async def test_graphql_wrong_password_is_refused(client: httpx.AsyncClient, world: World) -> None:
    result = await _graphql(client, {"token": world.token, "password": "not the password"})
    assert _graphql_error(result) == (INCORRECT, "validation_error", INCORRECT_DETAILS)
    assert await _unspent(world)


async def test_graphql_password_accepts(client: httpx.AsyncClient, world: World) -> None:
    result = await _graphql(client, {"token": world.token, "password": PASSWORD})
    assert result == {"data": {"acceptInvitation": {"ok": True, "organizationId": world.org}}}
    assert await _membership_role(world) == "admin"


async def test_graphql_signed_in_as_alice_accepts(client: httpx.AsyncClient, world: World) -> None:
    result = await _graphql(client, {"token": world.token}, _alice_bearer(world))
    assert result == {"data": {"acceptInvitation": {"ok": True, "organizationId": world.org}}}
    assert await _membership_role(world) == "admin"


# --- MCP tool door ---------------------------------------------------------------------------------------


async def _tool(shop: Bast, arguments: dict[str, Any], headers: dict[str, str] | None = None) -> tuple[bool, Any]:
    result = await call_tool(TOOL, arguments, Headers(headers or {}), shop.settings)
    return bool(result.is_error), error(result) if result.is_error else body(result)


async def test_tool_token_alone_is_refused(shop: Bast, world: World) -> None:
    failed, answer = await _tool(shop, {"token": world.token})
    assert failed
    assert answer == {"code": "validation_error", "message": MISSING_PROOF, "details": MISSING_DETAILS}
    assert await _unspent(world)


async def test_tool_wrong_password_is_refused(shop: Bast, world: World) -> None:
    failed, answer = await _tool(shop, {"token": world.token, "password": "not the password"})
    assert failed
    assert answer == {"code": "validation_error", "message": INCORRECT, "details": INCORRECT_DETAILS}
    assert await _unspent(world)


async def test_tool_password_accepts(shop: Bast, world: World) -> None:
    assert await _tool(shop, {"token": world.token, "password": PASSWORD}) == (
        False,
        {"ok": True, "organization_id": world.org},
    )
    assert await _membership_role(world) == "admin"


async def test_tool_with_alices_personal_token_accepts(shop: Bast, world: World) -> None:
    """A personal MCP token is Alice signed in: no password needed."""
    personal = await make_token(world.alice, await _member_elsewhere(world.alice, "alice-home"), name="Alice's Claude")
    assert await _tool(shop, {"token": world.token}, bearer(personal)) == (
        False,
        {"ok": True, "organization_id": world.org},
    )
    assert await _membership_role(world) == "admin"


async def test_tool_with_alices_access_token_accepts(shop: Bast, world: World) -> None:
    assert await _tool(shop, {"token": world.token}, _alice_bearer(world)) == (
        False,
        {"ok": True, "organization_id": world.org},
    )
    assert await _membership_role(world) == "admin"


async def test_tool_with_another_users_personal_token_is_refused(shop: Bast, world: World) -> None:
    async with context(actor=SYSTEM, org=None):
        other = User(email="other@example.com", password_hash=hash_password(PASSWORD), name="Other")
        await other.save()
    personal = await make_token(other.id, await _member_elsewhere(other.id, "other-home"), name="Other's Claude")
    failed, answer = await _tool(shop, {"token": world.token}, bearer(personal))
    assert failed and answer["message"] == MISSING_PROOF
    assert await _unspent(world)
