"""OAuth access tokens on the MCP door (`bast.oauth.step.OAuthTokenStep`).

An access token acts as the person who approved the connection, in the connection's organization, with that
person's rights as they are on each call: the token, the connection, the user and the membership (or app-wide
roles) come back in one query. The step runs first on the MCP door, ahead of the door's own caller steps
(personal tokens, or the app's `mcp_caller_steps`), and hands every other credential to them. REST and GraphQL
never accept an OAuth token. Tokens are issued here by inserting rows as `issue_pair` does
(`tests.support.oauth.connect`); the flow that issues them is tested in tests/oauth/test_token.py.
"""

import sys
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.datastructures import Headers

from bast import Actor, Bast, Settings
from bast._context import context
from bast.actions import ActionSpec
from bast.audit import CREDENTIAL_LENGTH
from bast.auth import User, hash_password, issue_access_token
from bast.auth.actions import ResetPassword
from bast.auth.models import UserRole
from bast.hooks import Caller
from bast.mcp.tokens import new_mcp_token, parse_mcp_token
from bast.oauth import OAuthConnection, OAuthToken
from bast.oauth.material import new_access_token, new_refresh_token, parse_access_token, parse_refresh_token
from bast.oauth.step import client_label
from bast.organizations import Membership
from tests.auth.test_auth_actions import register, run
from tests.auth.test_session_generation import EMAIL, _reset_token  # pyright: ignore[reportPrivateUsage]
from tests.support.caller_counts import count_caller_queries
from tests.support.mcp import body, error, mcp_client, running
from tests.support.mcp_tokens import (
    SYSTEM,
    WHO,
    World,
    bearer,
    built,
    database_url,
    deactivate,
    define_tools,
    entries,
    make_token,
    make_world,
    quick,
)
from tests.support.oauth import APP_URL, CONSENT_URL, connect, define_ping, oauth_shop

ROLESHOP = "tests.apps.roleshop"
LABEL = "ChatGPT (chatgpt.com)"


@pytest.fixture
async def shop(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[Bast]:
    async for app in built(oauth_shop(settings, database_url(tmp_path, "oauth-step"))):
        yield app


@pytest.fixture
async def world(shop: Bast) -> World:
    return await make_world()


async def who(app: Bast, headers: dict[str, str]) -> Any:
    """`token_who` through the SDK's own client: the result, or the error body for a tool error."""
    async with running(app), mcp_client(app, headers) as client:
        result = await client.call_tool("token_who", {})
    return error(result) if result.is_error else body(result)


def as_user(user_id: int, roles: tuple[str, ...], org: int | None) -> dict[str, Any]:
    return {"type": "user", "id": str(user_id), "roles": sorted(roles), "organization_id": org}


# --- the label and the token kinds -----------------------------------------------------------------------


def test_client_label() -> None:
    assert client_label("ChatGPT", "https://chatgpt.com/oauth/client.json") == LABEL
    assert client_label("Claude", "https://claude.ai:443/oauth/mcp-client") == "Claude (claude.ai)"
    long = client_label("x" * 300, "https://chatgpt.com/oauth/client.json")
    assert len(long) == CREDENTIAL_LENGTH
    assert long.endswith(" (chatgpt.com)")


def test_client_label_keeps_the_host() -> None:
    """A client cannot push its own host out of the label with a long name: the name is cut, never the host."""
    spoof = client_label("ChatGPT (chatgpt.com)" + " " * 179, "https://evil.example/client.json")
    assert spoof.endswith("(evil.example)")
    assert len(spoof) <= CREDENTIAL_LENGTH
    named = client_label("n" * 200, "https://evil.example/client.json")
    assert named.endswith(" (evil.example)") and len(named) <= CREDENTIAL_LENGTH
    huge_host = client_label("ChatGPT", f"https://{'a' * 300}.example/client.json")
    assert huge_host.startswith("ChatGPT (") and huge_host.endswith(")") and len(huge_host) <= CREDENTIAL_LENGTH


def test_token_kinds_do_not_cross() -> None:
    """Task 2's deferred check: an OAuth token is not a personal MCP token, and the reverse."""
    access, refresh, personal = new_access_token()[0], new_refresh_token()[0], new_mcp_token()[0]
    assert parse_mcp_token(access) is None
    assert parse_mcp_token(refresh) is None
    assert parse_access_token(personal) is None
    assert parse_refresh_token(personal) is None
    assert parse_access_token(access) is not None


# --- an access token acts as the person, in the connection's organization -------------------------------


async def test_oauth_token_acts_as_user(shop: Bast, world: World) -> None:
    connected = await connect(world.ada, world.org_a)
    assert await who(shop, bearer(connected.access)) == as_user(world.ada, ("owner",), world.org_a)
    assert await quick(shop, bearer(connected.access, world.org_a)) == as_user(world.ada, ("owner",), world.org_a)


async def test_one_query_resolves_an_oauth_token(shop: Bast, world: World) -> None:
    connected = await connect(world.ada, world.org_a)
    for headers in (bearer(connected.access), bearer(connected.access, world.org_a)):
        with count_caller_queries(shop.database.engine) as counts:
            assert await quick(shop, headers) == as_user(world.ada, ("owner",), world.org_a)
        assert (counts.caller_checkouts, counts.caller_transactions, counts.caller_statements) == (1, 1, 1), counts
        assert counts.lookups == ["caller.resolve"]


async def test_wrong_organization_header(shop: Bast, world: World) -> None:
    """Ada is a member of B too, but the connection is to A."""
    connected = await connect(world.ada, world.org_a)
    refused = await quick(shop, bearer(connected.access, world.org_b))
    assert (refused["code"], refused["message"]) == ("forbidden", "This token belongs to another organization")
    assert (await quick(shop, bearer(connected.access) | {"X-Organization": "A"}))["code"] == "validation_error"


async def test_bad_tokens_are_unauthenticated(shop: Bast, world: World) -> None:
    good = await connect(world.ada, world.org_a)
    expired = await connect(world.ada, world.org_a, expires_in=-timedelta(microseconds=1))
    unknown = new_access_token()[0]
    wrong_secret = good.access[:-1] + ("A" if good.access[-1] != "A" else "B")
    for token in (unknown, wrong_secret, expired.access, good.refresh):
        refused = await quick(shop, bearer(token))
        assert (refused["code"], refused["message"]) == ("unauthenticated", "Invalid OAuth token"), token
    both = await quick(shop, bearer(good.access) | {"X-API-Key": world.key})
    assert both["code"] == "validation_error"
    assert (await quick(shop, bearer(good.access)))["id"] == str(world.ada)


# --- rights as they are on each call ---------------------------------------------------------------------


async def _deactivated(world: World, connection_id: int) -> None:
    await deactivate(world.ada)


async def _left(world: World, connection_id: int) -> None:
    async with context(actor=SYSTEM, org=world.org_a):
        await (await Membership.where(user_id=world.ada).first_or_fail()).delete()


async def _rejoined(world: World, connection_id: int) -> None:
    async with context(actor=SYSTEM, org=world.org_a):
        await (await Membership.where(user_id=world.ada).first_or_fail()).delete()
        await Membership(user_id=world.ada, organization_id=world.org_a, role="owner").save()


async def _role_changed(world: World, connection_id: int) -> None:
    async with context(actor=SYSTEM, org=world.org_a):
        membership = await Membership.where(user_id=world.ada).first_or_fail()
        membership.role = "member"
        await membership.save()


async def _disconnected(world: World, connection_id: int) -> None:
    async with context(actor=SYSTEM, org=None):
        await (await OAuthConnection.find_or_fail(connection_id)).delete()


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (_deactivated, ("unauthenticated", "Invalid OAuth token")),
        (_left, ("forbidden", "You are not a member of this organization")),
        (_rejoined, ("forbidden", "You are not a member of this organization")),
        (_role_changed, None),
        (_disconnected, ("unauthenticated", "Invalid OAuth token")),
    ],
    ids=["deactivated", "left", "rejoined", "role-changed", "disconnected"],
)
async def test_every_call_rechecks(shop: Bast, world: World, change: Any, expected: tuple[str, str] | None) -> None:
    connected = await connect(world.ada, world.org_a)
    assert (await quick(shop, bearer(connected.access)))["roles"] == ["owner"]
    await change(world, connected.connection_id)
    answer = await quick(shop, bearer(connected.access))
    if expected is None:
        assert answer == as_user(world.ada, ("member",), world.org_a)
    else:
        assert (answer["code"], answer["message"]) == expected
    async with context(actor=SYSTEM, org=None):
        # A refusal deletes nothing; a connection's tokens go with it.
        left = 0 if change is _disconnected else 2
        assert await OAuthToken.where(connection_id=connected.connection_id).count() == left


# --- other doors, other credentials ----------------------------------------------------------------------


async def test_refused_on_rest_and_graphql(shop: Bast, world: World) -> None:
    connected = await connect(world.ada, world.org_a)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=shop), base_url="http://test") as client:
        rest = await client.post(f"/api{WHO}", json={}, headers=bearer(connected.access, world.org_a))
        graphql = await client.post("/graphql", json={"query": "{ tokenWho }"}, headers=bearer(connected.access, world.org_a))
    assert rest.status_code == 401 and rest.json()["error"]["code"] == "unauthenticated"
    [graphql_error] = graphql.json()["errors"]
    assert graphql_error["extensions"]["code"] == "unauthenticated", graphql.text


async def test_other_credentials_still_work(shop: Bast, world: World) -> None:
    personal = await make_token(world.ada, world.org_a)
    assert await quick(shop, bearer(personal)) == as_user(world.ada, ("owner",), world.org_a)
    access = {"Authorization": f"Bearer {issue_access_token(world.bo)}", "X-Organization": str(world.org_a)}
    assert await quick(shop, access) == as_user(world.bo, ("member",), world.org_a)
    keyed = await quick(shop, {"X-API-Key": world.key})
    assert (keyed["type"], keyed["organization_id"]) == ("api_key", world.org_a)


async def test_sign_out_everywhere_leaves_connection(shop: Bast) -> None:
    """Signing out everywhere (a password reset) does not disconnect MCP clients."""
    await register()
    async with context(actor=SYSTEM, org=None):
        user = await User.where(email=EMAIL).first_or_fail()
        [membership] = await Membership.where(user_id=user.id).get()
    org = membership.organization_id
    connected = await connect(user.id, org)
    assert await quick(shop, bearer(connected.access)) == as_user(user.id, ("owner",), org)
    await run(ResetPassword, {"token": await _reset_token(), "password": "a brand new password"})
    assert await quick(shop, bearer(connected.access)) == as_user(user.id, ("owner",), org)


# --- the audit log -----------------------------------------------------------------------------------


async def test_audit_names_client(shop: Bast, world: World) -> None:
    connected = await connect(world.ada, world.org_a)
    assert await quick(shop, bearer(connected.access), "token_write") == {"ok": True}
    [entry] = await entries("token_write")
    assert (entry.outcome, entry.via, entry.credential) == ("succeeded", "tool", LABEL)
    assert (entry.actor_type, entry.actor_id, entry.organization_id) == ("user", str(world.ada), world.org_a)


async def test_audit_of_a_refusal_names_client(shop: Bast, world: World) -> None:
    connected = await connect(world.ada, world.org_a)
    assert (await quick(shop, bearer(connected.access, world.org_b), "token_write"))["code"] == "forbidden"
    await deactivate(world.ada)
    assert (await quick(shop, bearer(connected.access), "token_write"))["code"] == "unauthenticated"
    assert (await quick(shop, bearer(new_access_token()[0]), "token_write"))["code"] == "unauthenticated"
    denied, refused, unknown = await entries("token_write")
    assert (denied.outcome, denied.error, denied.credential, denied.actor_id) == ("denied", "PolicyDenied", LABEL, str(world.ada))
    assert (refused.outcome, refused.error, refused.credential) == ("denied", "Unauthenticated", LABEL)
    assert (unknown.error, unknown.credential, unknown.actor_type) == ("Unauthenticated", None, "anonymous")


# --- the app's own MCP caller steps ------------------------------------------------------------------


class IdpStep:
    """An identity provider's step: `X-Idp: <user id>` is that user, in no organization."""

    async def resolve(self, spec: ActionSpec, headers: Headers, caller: Caller) -> Caller:
        user = headers.get("x-idp")
        if user is None:
            return caller
        return Caller(Actor(type="user", id=user), None)


@pytest.fixture
async def idp_shop(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[Bast]:
    app = oauth_shop(settings, database_url(tmp_path, "oauth-idp"), mcp_caller_steps=[IdpStep()])
    async for ready in built(app):
        yield ready


async def test_custom_mcp_caller_steps(idp_shop: Bast) -> None:
    """The OAuth step runs ahead of the app's own steps; the app's steps still resolve other credentials on a
    tool call. (At the door itself, a request carrying neither `Authorization` nor `X-API-Key` is answered 401
    before any caller step runs: tests/oauth/test_challenge.py, test_custom_header_alone_gets_the_challenge.)"""
    world = await make_world()
    connected = await connect(world.ada, world.org_a)
    assert await who(idp_shop, bearer(connected.access)) == as_user(world.ada, ("owner",), world.org_a)
    # The app's step still handles other credentials, and REST's organization rules still apply to it.
    assert await quick(idp_shop, {"X-Idp": str(world.bo)}) == as_user(world.bo, (), None)
    assert await quick(idp_shop, {"X-Idp": str(world.bo), "X-Organization": str(world.org_a)}) == as_user(
        world.bo, ("member",), world.org_a
    )
    outsider = await quick(idp_shop, {"X-Idp": str(world.bo), "X-Organization": str(world.org_b)})
    assert (outsider["code"], outsider["message"]) == ("forbidden", "You are not a member of this organization")
    personal = await make_token(world.ada, world.org_a)
    assert (await quick(idp_shop, bearer(personal)))["code"] == "forbidden"  # replaced: anonymous, as without oauth


# --- an app without organizations ----------------------------------------------------------------------


@pytest.fixture
async def roleshop(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[Bast]:
    """tests/apps/roleshop.py (database, auth, audit: app-wide roles) with `mcp` and `oauth`."""
    sys.modules.pop(ROLESHOP, None)
    define_tools()
    define_ping()
    changed = settings.model_copy(
        update={"database_url": database_url(tmp_path, "oauth-roles"), "oauth_consent_url": CONSENT_URL, "app_url": APP_URL}
    )
    app = Bast(modules=[ROLESHOP], features=["database", "auth", "audit", "mcp", "oauth"], settings=changed)
    async for ready in built(app):
        yield ready


async def test_without_organizations_token_carries_app_wide_roles(roleshop: Bast) -> None:
    async with context(actor=SYSTEM, org=None):
        ada = User(email="ada@x.io", password_hash=hash_password("correct horse battery"), name="Ada")
        await ada.save()
        for role in ("editor", "admin"):
            await UserRole(user_id=ada.id, role=role).save()
        cy = User(email="cy@x.io", password_hash=hash_password("correct horse battery"), name="Cy")
        await cy.save()
    connected = await connect(ada.id, None)
    assert await quick(roleshop, bearer(connected.access)) == as_user(ada.id, ("admin", "editor"), None)
    no_roles = await connect(cy.id, None)
    assert await quick(roleshop, bearer(no_roles.access)) == as_user(cy.id, (), None)
    with count_caller_queries(roleshop.database.engine) as counts:
        await quick(roleshop, bearer(connected.access))
    assert counts.caller_statements == 1
    assert (await quick(roleshop, bearer(connected.access, 1)))["code"] == "validation_error"  # as REST
    async with context(actor=SYSTEM, org=None):
        await (await UserRole.where(user_id=ada.id, role="admin").first_or_fail()).delete()
    assert (await quick(roleshop, bearer(connected.access)))["roles"] == ["editor"]
    await deactivate(ada.id)
    refused = await quick(roleshop, bearer(connected.access))
    assert (refused["code"], refused["message"]) == ("unauthenticated", "Invalid OAuth token")
