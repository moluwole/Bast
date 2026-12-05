"""The token check: a caller step on the MCP door only (`bast.mcp.tokens.PersonalTokenStep`).

A personal token acts as its user, in the organization it is bound to, with that user's rights as they are
on each call: the token, the user and the membership (or app-wide roles) come back in one query. Any other
credential is handed to the REST caller steps unchanged. REST and GraphQL never accept a personal token.
An app may replace the MCP door's caller steps (`Bast(..., mcp_caller_steps=...)`); a caller those steps
return still passes REST's organization rules.
"""

import os
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.datastructures import Headers

from bast import Action, Actor, Bast, Context, Settings, policy
from bast._context import context, system
from bast.actions import ActionSpec
from bast.audit import AuditEntry
from bast.auth import User, hash_password, issue_access_token
from bast.auth.actions import Login, Refresh, ResetPassword
from bast.auth.models import UserRole
from bast.database import engine as bast_db
from bast.errors import ConfigurationError, Unauthenticated
from bast.hooks import Caller, CallerStep
from bast.mcp.door import call_tool
from bast.mcp.tokens import McpToken, new_mcp_token
from bast.models import registry
from bast.organizations import Membership, Organization
from tests.auth.test_auth_actions import register, run
from tests.auth.test_session_generation import EMAIL, NEW_PASSWORD, _generation, _reset_token  # pyright: ignore[reportPrivateUsage]
from tests.conftest import ALL_FEATURES
from tests.support.caller_counts import count_caller_queries
from tests.support.mcp import body, error, mcp_client, running

SYSTEM = system("test")
MINISHOP = "tests.apps.minishop"
ROLESHOP = "tests.apps.roleshop"
WHO = "/token-tests/who"


# --- the tools: who is calling, and a mutating one ------------------------------------------------------


def _signed_in(actor: Actor, record: Any | None) -> bool:
    return actor.type != "anonymous"


def _define_tools() -> None:
    """Tools for the test apps, registered inside the test's registry snapshots."""
    policy("token_tests.user")(_signed_in)

    class TokenWho(Action):
        """Who is calling, with which roles, in which organization."""

        policy = "token_tests.user"
        mutates = False
        tool = True
        path = WHO

        async def handle(self, ctx: Context) -> dict[str, Any]:
            actor = ctx.actor
            return {"type": actor.type, "id": actor.id, "roles": sorted(actor.roles), "organization_id": ctx.organization_id}

    class TokenWrite(Action):
        """Change something, as the caller."""

        policy = "token_tests.user"
        tool = True

        async def handle(self, ctx: Context) -> dict[str, bool]:
            return {"ok": True}

    del TokenWho, TokenWrite


def _url(tmp_path: Path, name: str) -> str:
    return os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/{name}.db"


async def _built(app: Bast) -> AsyncIterator[Bast]:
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


def _shop(settings: Settings, url: str, **options: Any) -> Bast:
    sys.modules.pop(MINISHOP, None)
    _define_tools()
    return Bast(
        modules=[MINISHOP],
        features=(*ALL_FEATURES, "mcp"),
        settings=settings.model_copy(update={"database_url": url}),
        **options,
    )


@pytest.fixture
async def shop(tmp_path: Path, settings: Settings) -> AsyncIterator[Bast]:
    """tests/apps/minishop.py with every feature and `mcp` (the memory mailer of the test settings)."""
    async for built in _built(_shop(settings, _url(tmp_path, "tokens"))):
        yield built


# --- the world ----------------------------------------------------------------------------------------


@dataclass
class World:
    org_a: int
    org_b: int
    ada: int  # owner of A, member of B
    bo: int  # member of A
    key: str  # an API key of A


async def make_world() -> World:
    from bast.auth import ApiKey, new_api_key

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
        await ApiKey(name="ci", prefix=prefix, secret_hash=secret_hash, role="agent", organization_id=a.id).save()
        return World(a.id, b.id, ada.id, bo.id, plain)


@pytest.fixture
async def world(shop: Bast) -> World:
    return await make_world()


async def make_token(
    user_id: int, organization_id: int | None, *, name: str = "laptop", expires_at: datetime | None = None
) -> str:
    """A personal token stored as `CreateMcpToken` stores one; its plaintext."""
    plaintext, prefix, secret_hash = new_mcp_token()
    async with context(actor=SYSTEM, org=None):
        token = McpToken(user_id=user_id, name=name, prefix=prefix, secret_hash=secret_hash, expires_at=expires_at)
        if organization_id is not None:
            token.organization_id = organization_id  # pyright: ignore[reportAttributeAccessIssue]
        await token.save()
    return plaintext


def bearer(token: str, org: int | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if org is not None:
        headers["X-Organization"] = str(org)
    return headers


async def who(app: Bast, headers: dict[str, str]) -> Any:
    """`token_who` through the SDK's own client: the result, or the error body for a tool error."""
    async with running(app), mcp_client(app, headers) as client:
        result = await client.call_tool("token_who", {})
    return error(result) if result.is_error else body(result)


async def quick(app: Bast, headers: dict[str, str], tool: str = "token_who") -> Any:
    """`tool` through the door's call handler, no transport: the result, or the error body."""
    result = await call_tool(tool, {}, Headers(headers), app.settings)
    return error(result) if result.is_error else body(result)


def as_user(user_id: int, roles: tuple[str, ...], org: int | None) -> dict[str, Any]:
    return {"type": "user", "id": str(user_id), "roles": sorted(roles), "organization_id": org}


async def deactivate(user_id: int) -> None:
    async with context(actor=SYSTEM, org=None):
        user = await User.find_or_fail(user_id)
        user.is_active = False
        await user.save()


async def entries(action: str) -> list[AuditEntry]:
    async with context(actor=SYSTEM, org=None):
        return await AuditEntry.where(action=action).order_by("id").get()


# --- a token acts as its user, in its organization -------------------------------------------------------


async def test_token_acts_as_its_user_in_its_organization(shop: Bast, world: World) -> None:
    token = await make_token(world.ada, world.org_a)
    assert await who(shop, bearer(token)) == as_user(world.ada, ("owner",), world.org_a)


async def test_header_naming_the_tokens_organization_is_fine(shop: Bast, world: World) -> None:
    token = await make_token(world.ada, world.org_a)
    assert await who(shop, bearer(token, world.org_a)) == as_user(world.ada, ("owner",), world.org_a)


async def test_token_with_another_organizations_header_is_denied(shop: Bast, world: World) -> None:
    """Review Focus 2: Ada is a member of B too, but her token is bound to A."""
    token = await make_token(world.ada, world.org_a)
    refused = await who(shop, bearer(token, world.org_b))
    assert refused["code"] == "forbidden"
    assert refused["message"] == "This token belongs to another organization"
    written = await quick(shop, bearer(token, world.org_b), "token_write")
    assert written["code"] == "forbidden"
    [entry] = await entries("token_write")
    assert (entry.outcome, entry.via, entry.error) == ("denied", "tool", "PolicyDenied")
    assert (entry.actor_type, entry.actor_id) == ("user", str(world.ada))


async def test_bad_organization_header_is_a_validation_error(shop: Bast, world: World) -> None:
    token = await make_token(world.ada, world.org_a)
    assert (await quick(shop, bearer(token) | {"X-Organization": "A"}))["code"] == "validation_error"
    org = str(world.org_a).encode()
    raw = [(b"authorization", f"Bearer {token}".encode()), (b"x-organization", org), (b"X-Organization", org)]
    doubled = await call_tool("token_who", {}, Headers(raw=raw), shop.settings)
    assert error(doubled)["code"] == "validation_error"


async def test_one_query_resolves_a_token(shop: Bast, world: World) -> None:
    token = await make_token(world.ada, world.org_a)
    for headers in (bearer(token), bearer(token, world.org_a)):
        with count_caller_queries(shop.database.engine) as counts:
            assert await quick(shop, headers) == as_user(world.ada, ("owner",), world.org_a)
        assert (counts.caller_checkouts, counts.caller_transactions, counts.caller_statements) == (1, 1, 1), counts
        assert counts.lookups == ["caller.resolve"]


async def test_bad_tokens_are_unauthenticated(shop: Bast, world: World) -> None:
    good = await make_token(world.ada, world.org_a)
    unknown_prefix = new_mcp_token()[0]
    wrong_secret = good[: -1] + ("A" if good[-1] != "A" else "B")
    expired = await make_token(world.ada, world.org_a, expires_at=datetime.now(UTC) - timedelta(microseconds=1))
    for token in (unknown_prefix, wrong_secret, expired):
        refused = await quick(shop, bearer(token))
        assert (refused["code"], refused["message"]) == ("unauthenticated", "Invalid MCP token"), token
    later = await make_token(world.ada, world.org_a, expires_at=datetime.now(UTC) + timedelta(minutes=5))
    assert (await quick(shop, bearer(later)))["id"] == str(world.ada)


async def test_bad_token_on_a_mutating_tool_is_audited_denied(shop: Bast, world: World) -> None:
    refused = await quick(shop, bearer(new_mcp_token()[0]), "token_write")
    assert refused["code"] == "unauthenticated"
    [entry] = await entries("token_write")
    assert (entry.outcome, entry.via, entry.error, entry.actor_type) == ("denied", "tool", "Unauthenticated", "anonymous")


# --- rights as they are on each call ---------------------------------------------------------------------


async def test_revoked_token_stops_on_the_next_call(shop: Bast, world: World) -> None:
    token = await make_token(world.ada, world.org_a)
    assert (await quick(shop, bearer(token)))["id"] == str(world.ada)
    async with context(actor=SYSTEM, org=None):
        for row in await McpToken.where(user_id=world.ada).get():
            await row.delete()
    assert (await quick(shop, bearer(token)))["code"] == "unauthenticated"


async def test_deactivated_user_loses_access_on_the_next_call(shop: Bast, world: World) -> None:
    token = await make_token(world.ada, world.org_a)
    assert (await quick(shop, bearer(token)))["id"] == str(world.ada)
    await deactivate(world.ada)
    refused = await quick(shop, bearer(token))
    assert (refused["code"], refused["message"]) == ("unauthenticated", "Invalid MCP token")


async def test_user_who_leaves_the_organization_loses_access(shop: Bast, world: World) -> None:
    token = await make_token(world.ada, world.org_a)
    assert (await quick(shop, bearer(token)))["id"] == str(world.ada)
    async with context(actor=SYSTEM, org=world.org_a):
        await (await Membership.where(user_id=world.ada).first_or_fail()).delete()
    for headers in (bearer(token), bearer(token, world.org_a)):
        refused = await quick(shop, headers)
        assert (refused["code"], refused["message"]) == ("forbidden", "You are not a member of this organization")


async def test_role_changes_apply_on_the_next_call(shop: Bast, world: World) -> None:
    token = await make_token(world.ada, world.org_a)
    assert (await quick(shop, bearer(token)))["roles"] == ["owner"]
    async with context(actor=SYSTEM, org=world.org_a):
        membership = await Membership.where(user_id=world.ada).first_or_fail()
        membership.role = "member"
        await membership.save()
    assert (await quick(shop, bearer(token)))["roles"] == ["member"]


# --- other credentials, other doors ---------------------------------------------------------------------


async def test_access_tokens_and_api_keys_still_work_on_mcp(shop: Bast, world: World) -> None:
    access = {"Authorization": f"Bearer {issue_access_token(world.bo)}", "X-Organization": str(world.org_a)}
    assert await who(shop, access) == as_user(world.bo, ("member",), world.org_a)
    keyed = await quick(shop, {"X-API-Key": world.key})
    assert (keyed["type"], keyed["roles"], keyed["organization_id"]) == ("api_key", ["agent"], world.org_a)
    assert (await quick(shop, {"Authorization": "Bearer nope"}))["message"] == "Invalid or expired access token"
    anonymous = await quick(shop, {})
    assert anonymous["code"] == "forbidden"  # the policy refuses an anonymous caller, as on REST
    token = await make_token(world.ada, world.org_a)
    both = await quick(shop, bearer(token) | {"X-API-Key": world.key})
    assert both["code"] == "validation_error"


async def test_personal_token_is_refused_on_rest_and_graphql(shop: Bast, world: World) -> None:
    """Review Focus 1: a personal token is accepted on the MCP door only."""
    token = await make_token(world.ada, world.org_a)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=shop), base_url="http://test") as client:
        rest = await client.post(f"/api{WHO}", json={}, headers=bearer(token, world.org_a))
        graphql = await client.post("/graphql", json={"query": "{ tokenWho }"}, headers=bearer(token, world.org_a))
        access = await client.post(f"/api{WHO}", json={}, headers=bearer(issue_access_token(world.ada), world.org_a))
    assert access.status_code == 200, access.text  # the route itself serves a signed-in member
    assert rest.status_code == 401 and rest.json()["error"]["code"] == "unauthenticated"
    [graphql_error] = graphql.json()["errors"]
    assert graphql_error["extensions"]["code"] == "unauthenticated", graphql.text


async def test_sign_out_everywhere_keeps_personal_tokens(shop: Bast) -> None:
    """Owner decision Q1: a password reset and refresh-token reuse sign the user out of their sessions,
    not out of their personal tokens."""
    registered = await register()
    access = registered["access_token"]
    async with context(actor=SYSTEM, org=None):
        user = await User.where(email=EMAIL).first_or_fail()
        [membership] = await Membership.where(user_id=user.id).get()
    org = membership.organization_id
    token = await make_token(user.id, org)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=shop), base_url="http://test") as client:
        assert (await client.post(f"/api{WHO}", json={}, headers=bearer(access, org))).status_code == 200

        await run(ResetPassword, {"token": await _reset_token(), "password": NEW_PASSWORD})
        assert await _generation(user.id) == 1
        assert (await client.post(f"/api{WHO}", json={}, headers=bearer(access, org))).status_code == 401
        assert await quick(shop, bearer(token)) == as_user(user.id, ("owner",), org)

        session = await run(Login, {"email": EMAIL, "password": NEW_PASSWORD})
        await run(Refresh, {"refresh_token": session["refresh_token"]})
        with pytest.raises(Unauthenticated):
            await run(Refresh, {"refresh_token": session["refresh_token"]})  # reuse: signed out everywhere
        assert await _generation(user.id) == 2
        assert (await client.post(f"/api{WHO}", json={}, headers=bearer(session["access_token"], org))).status_code == 401
    assert await quick(shop, bearer(token)) == as_user(user.id, ("owner",), org)


# --- an app without organizations -------------------------------------------------------------------------


@pytest.fixture
async def roleshop(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[Bast]:
    """tests/apps/roleshop.py (database, auth, audit: app-wide roles) with `mcp`."""
    sys.modules.pop(ROLESHOP, None)
    _define_tools()
    app = Bast(
        modules=[ROLESHOP],
        features=["database", "auth", "audit", "mcp"],
        settings=settings.model_copy(update={"database_url": _url(tmp_path, "roles")}),
    )
    async for built in _built(app):
        yield built


async def test_without_organizations_token_carries_app_wide_roles(roleshop: Bast) -> None:
    async with context(actor=SYSTEM, org=None):
        ada = User(email="ada@x.io", password_hash=hash_password("correct horse battery"), name="Ada")
        await ada.save()
        for role in ("editor", "admin"):
            await UserRole(user_id=ada.id, role=role).save()
        plain = User(email="cy@x.io", password_hash=hash_password("correct horse battery"), name="Cy")
        await plain.save()
    token = await make_token(ada.id, None)
    assert await who(roleshop, bearer(token)) == as_user(ada.id, ("admin", "editor"), None)
    no_roles = await make_token(plain.id, None)
    assert await quick(roleshop, bearer(no_roles)) == as_user(plain.id, (), None)
    with count_caller_queries(roleshop.database.engine) as counts:
        await quick(roleshop, bearer(token))
    assert counts.caller_statements == 1
    assert (await quick(roleshop, bearer(token, 1)))["code"] == "validation_error"  # as REST
    async with context(actor=SYSTEM, org=None):
        await (await UserRole.where(user_id=ada.id, role="admin").first_or_fail()).delete()
    assert (await quick(roleshop, bearer(token)))["roles"] == ["editor"]
    await deactivate(ada.id)
    assert (await quick(roleshop, bearer(token)))["code"] == "unauthenticated"


# --- the app's own MCP caller steps ---------------------------------------------------------------------


class StubStep:
    """An identity provider's step: `X-Idp: ok` is the user `user_id`, acting where `organization_id` says."""

    def __init__(self, user_id: int, organization_id: int | None = None, roles: frozenset[str] = frozenset()) -> None:
        self.user_id = user_id
        self.organization_id = organization_id
        self.roles = roles

    async def resolve(self, spec: ActionSpec, headers: Headers, caller: Caller) -> Caller:
        if headers.get("x-idp") != "ok":
            return caller
        return Caller(Actor(type="user", id=str(self.user_id), roles=self.roles), self.organization_id)


@pytest.fixture
def steps() -> list[CallerStep]:
    """The app's MCP caller steps, filled in by the test once the world exists (the step reads them per call)."""
    return []


class Delegate:
    """The app's MCP caller step: runs the test's steps (filled in once the world exists)."""

    def __init__(self, steps: list[CallerStep]) -> None:
        self.steps = steps

    async def resolve(self, spec: ActionSpec, headers: Headers, caller: Caller) -> Caller:
        for step in self.steps:
            caller = await step.resolve(spec, headers, caller)
        return caller


@pytest.fixture
async def idp_shop(tmp_path: Path, settings: Settings, steps: list[CallerStep]) -> AsyncIterator[Bast]:
    app = _shop(settings, _url(tmp_path, "idp"), mcp_caller_steps=[Delegate(steps)])
    async for built in _built(app):
        yield built


async def test_app_can_replace_the_mcp_caller_steps(idp_shop: Bast, steps: list[CallerStep]) -> None:
    world = await make_world()
    steps.append(StubStep(world.bo))
    assert await who(idp_shop, {"X-Idp": "ok"}) == as_user(world.bo, (), None)
    assert await quick(idp_shop, {"X-Idp": "ok", "X-Organization": str(world.org_a)}) == as_user(
        world.bo, ("member",), world.org_a
    )
    token = await make_token(world.ada, world.org_a)
    assert (await quick(idp_shop, bearer(token)))["code"] == "forbidden"  # the token step is replaced: anonymous
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=idp_shop), base_url="http://test") as client:
        idp_on_rest = await client.post(f"/api{WHO}", json={}, headers={"X-Idp": "ok"})
        access = bearer(issue_access_token(world.ada), world.org_a)
        rest = await client.post(f"/api{WHO}", json={}, headers=access)
    assert idp_on_rest.status_code == 403  # REST is unaffected: anonymous, refused by the policy
    assert rest.json() == as_user(world.ada, ("owner",), world.org_a)


async def test_custom_steps_cannot_act_outside_the_users_organizations(idp_shop: Bast, steps: list[CallerStep]) -> None:
    """Unit 1 security review I4: a caller the app's steps return still passes REST's organization rules."""
    world = await make_world()
    async with context(actor=SYSTEM, org=None):
        outsider = User(email="out@x.io", password_hash=hash_password("correct horse battery"), name="Out")
        await outsider.save()
    steps.append(StubStep(outsider.id, world.org_a, frozenset({"owner"})))
    named = await quick(idp_shop, {"X-Idp": "ok"})
    assert (named["code"], named["message"]) == ("forbidden", "You are not a member of this organization")
    by_header = await quick(idp_shop, {"X-Idp": "ok", "X-Organization": str(world.org_a)})
    assert by_header["code"] == "forbidden"
    written = await quick(idp_shop, {"X-Idp": "ok"}, "token_write")
    assert written["code"] == "forbidden"
    # A member gets the membership's role in the organization the step names, not the step's roles.
    steps[:] = [StubStep(world.bo, world.org_a, frozenset({"owner"}))]
    assert await quick(idp_shop, {"X-Idp": "ok"}) == as_user(world.bo, ("member",), world.org_a)
    # The step's organization and the header must agree.
    mismatch = await quick(idp_shop, {"X-Idp": "ok", "X-Organization": str(world.org_b)})
    assert mismatch["code"] == "forbidden"
    # A deactivated member is refused as on REST.
    await deactivate(world.bo)
    assert (await quick(idp_shop, {"X-Idp": "ok"}))["code"] == "unauthenticated"


async def test_custom_steps_cannot_put_an_anonymous_caller_in_an_organization(
    idp_shop: Bast, steps: list[CallerStep]
) -> None:
    world = await make_world()

    class Anonymous:
        async def resolve(self, spec: ActionSpec, headers: Headers, caller: Caller) -> Caller:
            return Caller(caller.actor, world.org_a)

    steps.append(Anonymous())
    assert (await quick(idp_shop, {}))["code"] == "unauthenticated"


def test_mcp_caller_steps_need_mcp(settings: Settings, fresh_process: None) -> None:
    with pytest.raises(ConfigurationError, match=r"mcp_caller_steps needs the 'mcp' feature"):
        Bast(features=("database",), settings=settings, mcp_caller_steps=[StubStep(1)])


async def test_custom_steps_deactivated_user_cannot_enter_by_header(idp_shop: Bast, steps: list[CallerStep]) -> None:
    """Review round 1: a user the app's steps name in no organization has their account checked when the
    header picks the organization (REST's AuthStep would have checked it; a custom step has not)."""
    world = await make_world()
    steps.append(StubStep(world.bo))
    await deactivate(world.bo)
    for headers in ({"X-Idp": "ok", "X-Organization": str(world.org_a)}, {"X-Idp": "ok"}):
        refused = await quick(idp_shop, headers)
        assert (refused["code"], refused["message"]) == ("unauthenticated", "Invalid or expired access token"), headers
    bad_header = await quick(idp_shop, {"X-Idp": "ok", "X-Organization": "A"})
    assert bad_header["code"] == "unauthenticated"  # the account is refused before the header, as on REST


class ExternalStep:
    """An identity provider's step naming a user by its own subject, not a local user id."""

    def __init__(self, organization_id: int | None = None) -> None:
        self.organization_id = organization_id

    async def resolve(self, spec: ActionSpec, headers: Headers, caller: Caller) -> Caller:
        return Caller(Actor(type="user", id="auth0|abc", roles=frozenset({"owner"})), self.organization_id)


async def test_custom_steps_non_local_user_is_refused_in_an_organization(
    idp_shop: Bast, steps: list[CallerStep]
) -> None:
    world = await make_world()
    steps.append(ExternalStep())
    by_header = await quick(idp_shop, {"X-Organization": str(world.org_a)})
    assert (by_header["code"], by_header["message"]) == ("forbidden", "You are not a member of this organization")
    steps[:] = [ExternalStep(world.org_a)]
    named = await quick(idp_shop, {})
    assert (named["code"], named["message"]) == ("forbidden", "You are not a member of this organization")
    steps[:] = [ExternalStep()]
    outside = await quick(idp_shop, {})  # outside any organization the step's identity stands as it is
    assert outside == {"type": "user", "id": "auth0|abc", "roles": ["owner"], "organization_id": None}
