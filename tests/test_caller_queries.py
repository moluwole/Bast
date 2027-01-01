"""What resolving the caller costs: one lookup (one connection, one transaction) and one query.

Counts follow ruling R1: the checkouts, transactions and SQL statements issued while the active
context is a caller lookup (`caller.resolve`, `auth.resolve` or `organizations.resolve`); what the
action's own context does afterwards is not counted (see `tests.support.caller_counts`).
"""

import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select, update
from starlette.datastructures import Headers

from bast import Bast, Settings
from bast import doors as bast_doors
from bast import hooks as bast_hooks
from bast._context import ANONYMOUS, Actor, caller_lookup, context, current_context, system
from bast.actions import ActionSpec
from bast.actions import registry as action_registry
from bast.auth import ApiKey, User, hash_password, issue_access_token, new_api_key, resolve_request
from bast.auth.models import UserRole
from bast.auth.request import STORED_ACTOR_LOOKUP_LABEL, AuthStep, lookup
from bast.database import Database
from bast.database import engine as bast_db
from bast.doors import resolve_caller, run_caller_steps, user_check_deferred
from bast.errors import ConfigurationError, InvalidInput, MissingContextError, Unauthenticated
from bast.hooks import Caller, get_hooks
from bast.models import registry
from bast.organizations import Membership, Organization
from bast.organizations import request as organization_request
from bast.organizations.request import resolve_stored_member
from tests.conftest import ALL_FEATURES
from tests.support import shop_actions as _shop_actions  # noqa: F401  # registers once, outside any snapshot
from tests.support.caller_counts import CallerCounts, count_caller_queries
from tests.support.membership_statements import caller_executions, sqlite_plan

SYSTEM = system("test")
SECRET = SecretStr("caller-queries-tests-secret-key-at-least-32-bytes")
PASSWORD = "correct horse battery"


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


@pytest.fixture
async def app_all(tmp_path: Path) -> AsyncIterator[Bast]:
    """tests/apps/minishop.py with every feature on (organizations included)."""
    sys.modules.pop("tests.apps.minishop", None)
    settings = Settings(database_url=_url(tmp_path, "all"), app_key=SECRET)
    app = Bast(modules=["tests.apps.minishop"], features=ALL_FEATURES, settings=settings)
    async for built in _built(app):
        yield built


@pytest.fixture
async def app_no_orgs(tmp_path: Path, fresh_process: None) -> AsyncIterator[Bast]:
    """tests/apps/roleshop.py: database, auth and audit, no organizations (app-wide roles)."""
    sys.modules.pop("tests.apps.roleshop", None)
    app = Bast(
        modules=["tests.apps.roleshop"],
        features=["database", "auth", "audit"],
        settings=Settings(database_url=_url(tmp_path, "no_orgs"), app_key=SECRET),
    )
    async for built in _built(app):
        yield built


def _client(app: Bast) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def count_during(
    app: Bast, request: Callable[[], Awaitable[httpx.Response]]
) -> tuple[httpx.Response, CallerCounts]:
    with count_caller_queries(app.database.engine) as counts:
        response = await request()
    return response, counts


def bearer(user_id: int) -> dict[str, str]:
    return {"Authorization": f"Bearer {issue_access_token(user_id)}"}


async def make_user(email: str, *, active: bool = True, roles: tuple[str, ...] = ()) -> int:
    async with context(actor=SYSTEM, org=None):
        user = User(email=email, password_hash=hash_password(PASSWORD), name="Someone", is_active=active)
        await user.save()
        for role in roles:
            await UserRole(user_id=user.id, role=role).save()
        return user.id


@dataclass
class World:
    org: int
    other_org: int
    member: int  # owner of `org`
    inactive_member: int  # inactive, but still an admin of `org`
    outsider: int  # active, member of nothing
    key: str  # API key of `org`, role "agent"


async def make_world() -> World:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name="A", slug="a")
        other = Organization(name="B", slug="b")
        await org.save()
        await other.save()
        member = User(email="member@x.io", password_hash=hash_password(PASSWORD), name="Member")
        inactive = User(email="gone@x.io", password_hash=hash_password(PASSWORD), name="Gone", is_active=False)
        outsider = User(email="outsider@x.io", password_hash=hash_password(PASSWORD), name="Outsider")
        for user in (member, inactive, outsider):
            await user.save()
        await Membership(user_id=member.id, organization_id=org.id, role="owner").save()
        await Membership(user_id=inactive.id, organization_id=org.id, role="admin").save()
        plain, prefix, secret_hash = new_api_key()
        await ApiKey(name="ci", prefix=prefix, secret_hash=secret_hash, role="agent", organization_id=org.id).save()
        return World(org.id, other.id, member.id, inactive.id, outsider.id, plain)


@pytest.fixture
async def world(app_all: Bast) -> World:
    return await make_world()


def spec(name: str) -> ActionSpec:
    return action_registry[name]


# --- organizations off: the user and their app-wide roles in one query ----------------------------


async def test_orgs_off_bearer_resolves_in_one_lookup_query(app_no_orgs: Bast) -> None:
    editor = await make_user("editor@x.io", roles=("editor", "reviewer"))
    async with _client(app_no_orgs) as client:
        response, counts = await count_during(app_no_orgs, lambda: client.post("/api/publish", headers=bearer(editor)))
    assert response.status_code == 200, response.text
    assert response.json() == {"actor_type": "user", "roles": ["editor", "reviewer"]}
    assert (counts.caller_checkouts, counts.caller_transactions, counts.caller_statements) == (1, 1, 1)
    assert counts.lookups == ["caller.resolve"]


async def test_orgs_off_user_without_roles_is_one_query_and_forbidden(app_no_orgs: Bast) -> None:
    plain = await make_user("plain@x.io")
    async with _client(app_no_orgs) as client:
        response, counts = await count_during(app_no_orgs, lambda: client.post("/api/publish", headers=bearer(plain)))
    assert response.status_code == 403
    assert (counts.caller_checkouts, counts.caller_statements) == (1, 1)


async def test_orgs_off_inactive_user_with_roles_is_401(app_no_orgs: Bast) -> None:
    gone = await make_user("gone@x.io", active=False, roles=("editor",))
    async with _client(app_no_orgs) as client:
        response, counts = await count_during(app_no_orgs, lambda: client.post("/api/publish", headers=bearer(gone)))
    assert response.status_code == 401
    assert counts.caller_statements == 1


# --- organizations on: the user and their membership in one query ---------------------------------


async def test_orgs_on_bearer_and_header_resolve_in_one_lookup_query(app_all: Bast, world: World) -> None:
    headers = {**bearer(world.member), "X-Organization": str(world.org)}
    async with _client(app_all) as client:
        response, counts = await count_during(app_all, lambda: client.get("/api/orders", headers=headers))
    assert response.status_code == 200, response.text
    assert (counts.caller_checkouts, counts.caller_transactions, counts.caller_statements) == (1, 1, 1)
    assert counts.lookups == ["caller.resolve"]


async def test_orgs_on_bearer_and_header_resolve_the_membership_role(app_all: Bast, world: World) -> None:
    headers = Headers({**bearer(world.member), "X-Organization": str(world.org)})
    caller = await resolve_caller(spec("list_orders"), headers, app_all.settings)
    assert caller == Caller(Actor(type="user", id=str(world.member), roles=frozenset({"owner"})), world.org)


async def test_bearer_without_org_header_orgs_on_is_one_query_user_only(app_all: Bast, world: World) -> None:
    """Review Focus 2: the active user, no roles, no organization, in one query."""
    headers = Headers(bearer(world.member))
    with count_caller_queries(app_all.database.engine) as counts:
        caller = await resolve_caller(spec("me"), headers, app_all.settings)
    assert caller == Caller(Actor(type="user", id=str(world.member), roles=frozenset()), None)
    assert (counts.caller_checkouts, counts.caller_statements) == (1, 1)
    async with _client(app_all) as client:
        response, counts = await count_during(app_all, lambda: client.post("/api/me", headers=bearer(world.member)))
    assert response.status_code == 200, response.text
    assert (counts.caller_checkouts, counts.caller_statements) == (1, 1)


async def test_non_member_is_denied_after_one_query(app_all: Bast, world: World) -> None:
    headers = {**bearer(world.outsider), "X-Organization": str(world.org)}
    async with _client(app_all) as client:
        response, counts = await count_during(app_all, lambda: client.get("/api/orders", headers=headers))
    assert response.status_code == 403
    assert (counts.caller_checkouts, counts.caller_statements) == (1, 1)


async def test_the_membership_query_is_built_once_and_bound_per_request(app_all: Bast, world: World) -> None:
    """The organization step's query is one statement, built once and run with each request's values: building
    it (and hashing it for the compiled cache) per request was most of what the step cost in Python."""
    async with context(actor=SYSTEM, org=None):
        await Membership(user_id=world.outsider, organization_id=world.other_org, role="viewer").save()
    with caller_executions(app_all.database.engine) as executed:
        callers = [
            await resolve_caller(spec("list_orders"), Headers({**bearer(user), "X-Organization": str(org)}), app_all.settings)
            for user, org in ((world.member, world.org), (world.outsider, world.other_org))
        ]
    assert [(caller.actor.id, caller.actor.roles, caller.organization_id) for caller in callers] == [
        (str(world.member), frozenset({"owner"}), world.org),
        (str(world.outsider), frozenset({"viewer"}), world.other_org),
    ]
    assert len(executed) == 2
    (first, first_values), (second, second_values) = executed
    assert first is second
    assert (first_values, second_values) == (
        {"user_id": world.member, "organization": world.org},
        {"user_id": world.outsider, "organization": world.other_org},
    )


@pytest.mark.parametrize(("kind", "by_key"), [("account", False), ("account", True), ("member", False)])
def test_every_membership_statement_is_built_once(app_all: Bast, kind: str, by_key: bool) -> None:
    """A bearer user's header claim (`account`), a caller already bound to an organization or a stored actor
    (`account` by key), and a user the `auth` step already checked (`member`)."""
    statement = organization_request._statement(kind, by_key)  # pyright: ignore[reportPrivateUsage]
    assert organization_request._statement(kind, by_key) is statement  # pyright: ignore[reportPrivateUsage]


_ACCOUNT_STATEMENT = (
    "SELECT users.is_active, users.is_deleted, users.id, users.session_generation, memberships.role, memberships.organization_id "
    "FROM users LEFT OUTER JOIN organizations ON organizations.id = :organization "
    "AND organizations.is_deleted = false LEFT OUTER JOIN memberships ON memberships.user_id = users.id "
    "AND memberships.organization_id = organizations.id AND memberships.status = :status_1 "
    "AND memberships.is_deleted = false WHERE users.id = :user_id"
)
_MEMBER_STATEMENT = (
    "SELECT memberships.role, memberships.organization_id "
    "FROM memberships JOIN organizations ON organizations.id = memberships.organization_id "
    "AND organizations.is_deleted = false WHERE memberships.user_id = :user_id "
    "AND memberships.organization_id = :organization AND memberships.status = :status_1 "
    "AND memberships.is_deleted = false"
)


@pytest.mark.parametrize(
    ("kind", "by_key", "expected"),
    [("account", False, _ACCOUNT_STATEMENT), ("account", True, _ACCOUNT_STATEMENT), ("member", False, _MEMBER_STATEMENT)],
)
def test_the_membership_statements_require_a_live_organization_and_membership(
    app_all: Bast, kind: str, by_key: bool, expected: str
) -> None:
    """Still one statement (one round trip): the membership is joined to its organization, which must be live, and
    must be active and live itself (17tnw2bu95x). The account outer-joins the live organization, then the live
    membership, flat, so a deleted organization or membership reads as no membership, and the account is still
    checked first."""
    statement = organization_request._statement(kind, by_key)  # pyright: ignore[reportPrivateUsage]
    assert " ".join(str(statement).split()) == expected


@pytest.mark.parametrize("by_key", [False, True])
def test_the_account_statement_probes_the_membership_by_its_unique_key_on_sqlite(app_all: Bast, by_key: bool) -> None:
    """SQLite cannot flatten a join nested on the right of a LEFT JOIN: it would MATERIALIZE every live membership of
    the organization per request. The flat joins probe one membership by (user_id, organization_id)."""
    statement = organization_request._statement("account", by_key)  # pyright: ignore[reportPrivateUsage]
    plan = sqlite_plan(statement, user_id=1, organization=1)
    assert not any("MATERIALIZE" in step or step.startswith("SCAN") for step in plan), plan
    assert any(step.startswith("SEARCH memberships USING") and "user_id=?" in step for step in plan), plan


@pytest.mark.parametrize("by_key", [False, True])
def test_the_account_statement_with_a_session_probes_the_refresh_token_by_its_index_on_sqlite(
    app_all: Bast, by_key: bool
) -> None:
    """The session's refresh token is one probe of `ix_refresh_tokens_user_id_session_id` (17tnw2bv5tg)."""
    statement = organization_request._statement("account", by_key, with_a_session=True)  # pyright: ignore[reportPrivateUsage]
    plan = sqlite_plan(statement, user_id=1, organization=1, session="s" * 22)
    assert not any("MATERIALIZE" in step or step.startswith("SCAN") for step in plan), plan
    assert any(
        step.startswith("SEARCH refresh_tokens USING INDEX ix_refresh_tokens_user_id_session_id") for step in plan
    ), plan


def test_the_orgs_off_account_statement_with_a_session_probes_the_refresh_token_by_its_index_on_sqlite(
    app_no_orgs: Bast,
) -> None:
    from sqlalchemy import bindparam

    from bast.auth.request import with_session

    users, user_roles = User.__table__, UserRole.__table__
    from_, extra = with_session(users.outerjoin(user_roles, user_roles.c.user_id == users.c.id), users, bindparam("session"))
    statement = select(users.c.id, *extra).select_from(from_).where(users.c.id == bindparam("user_id"))
    plan = sqlite_plan(statement, user_id=1, session="s" * 22)
    assert not any(step.startswith("SCAN") for step in plan), plan
    assert any(
        step.startswith("SEARCH refresh_tokens USING INDEX ix_refresh_tokens_user_id_session_id") for step in plan
    ), plan


async def test_a_member_of_a_soft_deleted_organization_is_denied_after_one_query(app_all: Bast, world: World) -> None:
    async with context(actor=SYSTEM, org=None):
        await (await Organization.find_or_fail(world.org)).soft_delete()
    headers = {**bearer(world.member), "X-Organization": str(world.org)}
    async with _client(app_all) as client:
        response, counts = await count_during(app_all, lambda: client.get("/api/orders", headers=headers))
        key_response, key_counts = await count_during(app_all, lambda: client.get("/api/orders", headers={"X-API-Key": world.key}))
    assert (response.status_code, key_response.status_code) == (403, 403)
    assert (counts.caller_checkouts, counts.caller_statements) == (1, 1)
    assert (key_counts.caller_checkouts, key_counts.caller_statements) == (1, 1)


async def test_a_stored_member_binds_its_values_to_one_statement(app_all: Bast, world: World) -> None:
    async with context(actor=SYSTEM, org=None):
        await Membership(user_id=world.outsider, organization_id=world.other_org, role="viewer").save()
    with caller_executions(app_all.database.engine, label=STORED_ACTOR_LOOKUP_LABEL) as executed:
        actors = [
            await resolve_stored_member(world.member, world.org),
            await resolve_stored_member(world.outsider, world.other_org),
        ]
    assert [actor.roles for actor in actors] == [frozenset({"owner"}), frozenset({"viewer"})]
    (first, first_values), (second, second_values) = executed
    assert first is second
    assert (first_values, second_values) == (
        {"user_id": world.member, "organization": world.org},
        {"user_id": world.outsider, "organization": world.other_org},
    )


async def test_member_of_another_org_is_denied(app_all: Bast, world: World) -> None:
    headers = {**bearer(world.member), "X-Organization": str(world.other_org)}
    async with _client(app_all) as client:
        response = await client.get("/api/orders", headers=headers)
    assert response.status_code == 403


async def test_inactive_user_with_malformed_org_header_is_still_401(app_all: Bast, world: World) -> None:
    """Review Focus 1: an inactive user (with a valid membership) and a malformed organization
    header is 401, not 422: the user is checked before the header is."""
    async with _client(app_all) as client:
        for value in ("abc", "", "1.5"):
            headers = {**bearer(world.inactive_member), "X-Organization": value}
            response = await client.get("/api/orders", headers=headers)
            assert response.status_code == 401, (value, response.text)
        duplicated = [
            ("Authorization", bearer(world.inactive_member)["Authorization"]),
            ("X-Organization", str(world.org)),
            ("x-organization", str(world.org)),
        ]
        response = await client.get("/api/orders", headers=duplicated)
        assert response.status_code == 401, response.text
        # An active user with the same headers is still refused for the header.
        response = await client.get("/api/orders", headers={**bearer(world.member), "X-Organization": "abc"})
        assert response.status_code == 422


async def test_inactive_member_with_valid_org_header_is_401(app_all: Bast, world: World) -> None:
    headers = {**bearer(world.inactive_member), "X-Organization": str(world.org)}
    async with _client(app_all) as client:
        response, counts = await count_during(app_all, lambda: client.get("/api/orders", headers=headers))
    assert response.status_code == 401
    assert counts.caller_statements == 1


async def test_deleted_user_with_org_header_is_401_not_denied(app_all: Bast, world: World) -> None:
    """Review Focus 5: a token for a user id that no longer exists is 401, not CallerDenied."""
    gone = await make_user("deleted@x.io")
    headers = {**bearer(gone), "X-Organization": str(world.org)}
    async with context(actor=SYSTEM, org=None):
        await (await User.find_or_fail(gone)).delete()
    async with _client(app_all) as client:
        response = await client.get("/api/orders", headers=headers)
        assert response.status_code == 401, response.text
        no_header = await client.post("/api/me", headers=bearer(gone))
        assert no_header.status_code == 401


async def test_api_key_is_one_query(app_all: Bast, world: World) -> None:
    async with _client(app_all) as client:
        key = {"X-API-Key": world.key}
        response, counts = await count_during(app_all, lambda: client.get("/api/orders", headers=key))
    assert response.status_code == 200, response.text
    assert (counts.caller_checkouts, counts.caller_statements) == (1, 1)


async def test_anonymous_request_opens_no_lookup(app_all: Bast, world: World) -> None:
    async with _client(app_all) as client:
        response, counts = await count_during(app_all, lambda: client.post("/api/ping", json={}))
    assert response.status_code == 200, response.text
    assert (counts.caller_checkouts, counts.caller_statements) == (0, 0)


async def test_public_action_with_bearer_and_header_is_one_user_query(app_all: Bast, world: World) -> None:
    """R14: the organization header is stripped for a public action, so only the user is checked."""
    headers = {**bearer(world.member), "X-Organization": str(world.other_org)}
    async with _client(app_all) as client:
        response, counts = await count_during(app_all, lambda: client.post("/api/ping", json={}, headers=headers))
    assert response.status_code == 200, response.text
    assert response.json() == {"reply": "pong", "organization_id": None, "actor": "user"}
    assert (counts.caller_checkouts, counts.caller_statements) == (1, 1)


# --- a step run on its own ------------------------------------------------------------------------


@pytest.fixture
async def own_world(database: Database) -> World:
    return await make_world()


async def test_step_alone_opens_its_own_lookup(database: Database, own_world: World, settings: Settings) -> None:
    """Review Focus 4: with no shared lookup open, the steps open their own, as before."""
    with count_caller_queries(database.engine) as counts:
        actor, org = await resolve_request({**bearer(own_world.member), "X-Organization": str(own_world.org)}, settings)
    assert (actor.roles, org) == (frozenset({"owner"}), own_world.org)
    assert counts.lookups == ["organizations.resolve"]
    assert (counts.caller_checkouts, counts.caller_statements) == (1, 1)

    with count_caller_queries(database.engine) as counts:
        actor, org = await resolve_request(bearer(own_world.member), settings)
    assert (actor.roles, org) == (frozenset(), None)
    assert counts.lookups == ["auth.resolve"]

    with count_caller_queries(database.engine) as counts:
        actor, org = await resolve_request({"X-API-Key": own_world.key}, settings)
    assert (actor.type, org) == ("api_key", own_world.org)
    assert counts.lookups == ["auth.resolve"]
    with pytest.raises(MissingContextError):
        current_context()


async def test_public_auth_step_checks_the_user_itself(database: Database, own_world: World, settings: Settings) -> None:
    """Ruling R2: called directly (not by the doors' fold), the exported `AuthStep` never returns a
    caller whose account is unchecked, even with organizations on."""
    assert "organizations" in get_hooks().features
    step = AuthStep(settings)
    with pytest.raises(Unauthenticated):
        await step.resolve_headers(bearer(own_world.inactive_member), Caller())
    with pytest.raises(Unauthenticated):
        await step.resolve(action_registry["login"], Headers(bearer(own_world.inactive_member)), Caller())
    with pytest.raises(Unauthenticated):
        await step.resolve_headers(bearer(10_000_000), Caller())  # a deleted (never existing) user
    caller = await step.resolve_headers(bearer(own_world.member), Caller())
    assert caller == Caller(Actor(type="user", id=str(own_world.member)), None)
    assert caller.pending_user_id is None
    assert not user_check_deferred()


async def test_resolve_request_never_returns_a_pending_caller(
    database: Database, own_world: World, settings: Settings
) -> None:
    for headers in (bearer(own_world.inactive_member), {**bearer(own_world.inactive_member), "X-Organization": "x"}):
        with pytest.raises(Unauthenticated):
            await resolve_request(headers, settings)


async def test_lookup_joins_the_shared_one_only_while_it_is_open(database: Database) -> None:
    async with lookup("auth.resolve") as first:
        assert first.label == "auth.resolve"
    async with caller_lookup():
        async with lookup("auth.resolve") as a:
            assert a.label == "caller.resolve" and a.read_only
            assert current_context() is a
        with pytest.raises(MissingContextError):
            current_context()  # between lookups no context is active, as between two own lookups
        async with lookup("organizations.resolve") as b:
            assert b is a
            assert b.session is a.session
    async with lookup("auth.resolve") as after:
        assert after is not a
    with pytest.raises(MissingContextError):
        current_context()


async def test_caller_lookup_without_a_database_is_a_no_op() -> None:
    assert get_hooks().session is None
    async with caller_lookup():
        with pytest.raises(MissingContextError):
            current_context()


@pytest.mark.parametrize("name", ["login", "count_orders"])
async def test_no_caller_step_is_the_anonymous_caller(name: str, settings: Settings) -> None:
    """With no caller step installed (no auth), every request is anonymous in no organization,
    public or not, and an organization header is still refused when organizations are off."""
    assert not get_hooks().callers
    spec = action_registry[name]
    assert await resolve_caller(spec, Headers({"authorization": "Bearer x"}), settings) == Caller()
    with pytest.raises(InvalidInput):
        await resolve_caller(spec, Headers({settings.organization_header: "1"}), settings)


async def test_shared_lookup_refuses_writes(database: Database) -> None:
    class Writer:
        async def resolve(self, spec: Any, headers: Any, caller: Caller) -> Caller:
            async with lookup("auth.resolve"):
                await Organization(name="sneaky", slug="sneaky").save()
            return caller

    hooks = get_hooks()
    hooks.callers = (*hooks.callers, Writer())
    with pytest.raises(ConfigurationError, match="read-only"):
        await run_caller_steps(spec("count_orders"), Headers({}))
    async with context(actor=SYSTEM, org=None):
        assert await Organization.where(slug="sneaky").first() is None


# --- a caller whose user still needs checking never reaches an action -----------------------------


async def test_pending_caller_never_reaches_run_action(
    app_all: Bast, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the organizations step to finish it, the auth step's deferred user check would leave
    the caller pending: the doors refuse it rather than run the action unchecked."""
    hooks = get_hooks()
    monkeypatch.setattr(hooks, "callers", tuple(step for step in hooks.callers if type(step).__name__ == "AuthStep"))
    with pytest.raises(ConfigurationError):
        await resolve_caller(spec("me"), Headers(bearer(world.member)), app_all.settings)

    reached: list[str] = []

    async def spy(*args: Any, **kwargs: Any) -> Any:
        reached.append("run_action")
        raise AssertionError("a pending caller reached run_action")

    monkeypatch.setattr(bast_doors, "run_action", spy)  # every door runs actions through `run_served`
    async with _client(app_all) as client:
        response = await client.post("/api/me", headers=bearer(world.member))
    assert response.status_code == 500
    assert reached == []


async def test_pending_caller_from_any_step_is_refused(database: Database) -> None:
    class Pending:
        async def resolve(self, spec: Any, headers: Any, caller: Caller) -> Caller:
            return Caller(Actor(type="user", id="1"), None, pending_user_id=1, pending_generation=0)

    get_hooks().callers = (Pending(),)
    with pytest.raises(ConfigurationError):
        await run_caller_steps(spec("count_orders"), Headers({}))
    assert Caller() == Caller(ANONYMOUS, None)


def test_a_pending_caller_needs_the_token_s_generation() -> None:
    """A caller step that defers the account check must pass the access token's session generation: without
    it the later check could not refuse a token from before a sign-out (round 3)."""
    with pytest.raises(ConfigurationError, match="pending_generation"):
        Caller(Actor(type="user", id="1"), None, pending_user_id=1)
    assert Caller(Actor(type="user", id="1"), None, pending_user_id=1, pending_generation=0).pending_generation == 0
    assert Caller().pending_generation is None


async def test_unauthenticated_from_shared_lookup_leaves_no_context(app_all: Bast, world: World) -> None:
    with pytest.raises(Unauthenticated):
        headers = Headers({**bearer(world.inactive_member), "X-Organization": "x"})
        await resolve_caller(spec("list_orders"), headers, app_all.settings)
    with pytest.raises(MissingContextError):
        current_context()


# --- a custom step that drops the pending user cannot skip the account check (17tnw2bpq0j) ------


class DropsPending:
    """A custom caller step that rebuilds the caller and loses `pending_user_id` (and its generation)."""

    async def resolve(self, spec: Any, headers: Any, caller: Caller) -> Caller:
        return Caller(caller.actor, caller.organization_id, credential=caller.credential)


async def _sign_out_everywhere(user_id: int) -> None:
    """Move the user to session generation 1: every access token of generation 0 is signed out."""
    async with context(actor=SYSTEM, org=None) as ctx:
        users = User.__table__
        await ctx.session.execute(update(users).where(users.c.id == user_id).values(session_generation=1))


def _with_step_after_auth(monkeypatch: pytest.MonkeyPatch, step: Any) -> None:
    hooks = get_hooks()
    names = [type(each).__name__ for each in hooks.callers]
    at = names.index("AuthStep") + 1
    monkeypatch.setattr(hooks, "callers", (*hooks.callers[:at], step, *hooks.callers[at:]))


@pytest.mark.parametrize("with_header", [False, True])
async def test_dropping_the_pending_user_still_refuses_an_inactive_account(
    app_all: Bast, world: World, monkeypatch: pytest.MonkeyPatch, with_header: bool
) -> None:
    _with_step_after_auth(monkeypatch, DropsPending())
    headers = {**bearer(world.inactive_member), **({"X-Organization": str(world.org)} if with_header else {})}
    with pytest.raises(Unauthenticated):
        await resolve_caller(spec("list_orders"), Headers(headers), app_all.settings)


async def test_dropping_the_pending_user_still_refuses_a_signed_out_token(
    app_all: Bast, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The token's session generation is remembered with the user: a token from before a sign-out everywhere
    is refused even though the step dropped the generation along with the pending user."""
    await _sign_out_everywhere(world.member)
    _with_step_after_auth(monkeypatch, DropsPending())
    for extra in ({}, {"X-Organization": str(world.org)}):
        headers = Headers({"Authorization": f"Bearer {issue_access_token(world.member, generation=0)}", **extra})
        with pytest.raises(Unauthenticated):
            await resolve_caller(spec("list_orders"), headers, app_all.settings)
    fresh = Headers({"Authorization": f"Bearer {issue_access_token(world.member, generation=1)}"})
    caller = await resolve_caller(spec("list_orders"), fresh, app_all.settings)
    assert caller.actor.id == str(world.member)


async def test_dropping_the_pending_user_lets_a_usable_account_through(
    app_all: Bast, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_step_after_auth(monkeypatch, DropsPending())
    headers = Headers({**bearer(world.member), "X-Organization": str(world.org)})
    caller = await resolve_caller(spec("list_orders"), headers, app_all.settings)
    assert (caller.actor.roles, caller.organization_id, caller.pending_user_id) == (frozenset({"owner"}), world.org, None)


async def test_a_step_dropping_the_pending_user_after_the_check_costs_no_query(
    app_all: Bast, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The organizations step confirmed the account: the fold does not check it again."""
    hooks = get_hooks()
    monkeypatch.setattr(hooks, "callers", (*hooks.callers, DropsPending()))
    headers = Headers({**bearer(world.member), "X-Organization": str(world.org)})
    with count_caller_queries(app_all.database.engine) as counts:
        await resolve_caller(spec("list_orders"), headers, app_all.settings)
    assert counts.caller_statements == 1


async def test_a_confirmation_for_another_generation_does_not_count(
    app_all: Bast, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A step that swaps the pending generation for the current one and has that confirmed cannot launder
    the stale token: the fold checks the generation the token carried."""

    class FreshensGeneration:
        async def resolve(self, spec: Any, headers: Any, caller: Caller) -> Caller:
            if caller.pending_user_id is None:
                return caller
            return Caller(caller.actor, None, pending_user_id=caller.pending_user_id, pending_generation=1)

    await _sign_out_everywhere(world.member)
    _with_step_after_auth(monkeypatch, FreshensGeneration())
    headers = Headers({"Authorization": f"Bearer {issue_access_token(world.member, generation=0)}"})
    with pytest.raises(Unauthenticated):
        await resolve_caller(spec("list_orders"), headers, app_all.settings)


async def test_a_step_that_checks_the_account_itself_costs_one_more_query_and_never_skips_it(
    app_all: Bast, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A custom step that drops the pending user after checking the account its own way, without telling the
    fold (`bast.hooks.user_confirmed`), is checked again: one more query, never a skipped check."""

    class ChecksQuietly(DropsPending):
        async def resolve(self, spec: Any, headers: Any, caller: Caller) -> Caller:
            async with lookup("auth.resolve") as ctx:
                users = User.__table__
                await ctx.session.execute(select(users.c.is_active).where(users.c.id == caller.pending_user_id))
            return await super().resolve(spec, headers, caller)

    _with_step_after_auth(monkeypatch, ChecksQuietly())
    with count_caller_queries(app_all.database.engine) as counts:
        caller = await resolve_caller(spec("list_orders"), Headers(bearer(world.member)), app_all.settings)
    assert caller.actor.id == str(world.member)
    assert (counts.caller_checkouts, counts.caller_statements) == (1, 2)  # its own and the fold's; no header: org step runs none


async def test_the_fold_s_record_of_pending_users_ends_with_it(app_all: Bast, world: World) -> None:
    """Whether the fold returns or a step raises, its record is gone: `user_confirmed` outside a fold is a
    no-op, and a fold inside a fold keeps its own record."""

    class Raises:
        async def resolve(self, spec: Any, headers: Any, caller: Caller) -> Caller:
            raise Unauthenticated("no")

    class Nested:
        async def resolve(self, spec: Any, headers: Any, caller: Caller) -> Caller:
            outer = bast_hooks._user_checks.get()  # pyright: ignore[reportPrivateUsage]
            assert outer is not None and outer.pending
            inner = await run_caller_steps(spec, headers, [AuthStep(app_all.settings)] + _org_steps())
            assert inner.pending_user_id is None
            assert bast_hooks._user_checks.get() is outer  # pyright: ignore[reportPrivateUsage]
            return caller

    def _org_steps() -> list[Any]:
        return [step for step in get_hooks().callers if type(step).__name__ == "OrganizationStep"]

    with pytest.raises(Unauthenticated):
        await run_caller_steps(spec("list_orders"), Headers({}), [Raises()])
    assert bast_hooks._user_checks.get() is None  # pyright: ignore[reportPrivateUsage]
    steps = [AuthStep(app_all.settings), Nested(), *_org_steps()]
    await run_caller_steps(spec("list_orders"), Headers(bearer(world.member)), steps)
    assert bast_hooks._user_checks.get() is None  # pyright: ignore[reportPrivateUsage]


async def test_the_mcp_organization_rules_step_confirms_the_pending_user(app_all: Bast, world: World) -> None:
    """On the MCP door's replaced steps, `OrganizationRulesStep` checks a pending user itself: the fold sees
    it and adds no query."""
    from bast.organizations.request import OrganizationRulesStep

    steps = [AuthStep(app_all.settings), DropsPending(), OrganizationRulesStep(app_all.settings)]
    steps_kept = [AuthStep(app_all.settings), OrganizationRulesStep(app_all.settings)]
    headers = Headers({**bearer(world.member), "X-Organization": str(world.org)})
    with count_caller_queries(app_all.database.engine) as counts:
        caller = await run_caller_steps(spec("list_orders"), headers, steps_kept)
    assert (caller.actor.roles, caller.organization_id) == (frozenset({"owner"}), world.org)
    assert counts.caller_statements == 1
    inactive = Headers(bearer(world.inactive_member))
    with pytest.raises(Unauthenticated):
        await run_caller_steps(spec("list_orders"), inactive, steps)


async def test_rest_answers_401_for_a_deactivated_user_behind_a_dropping_step(
    app_all: Bast, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_step_after_auth(monkeypatch, DropsPending())
    async with _client(app_all) as client:
        for extra in ({}, {"X-Organization": str(world.org)}):
            response = await client.post("/api/me", headers={**bearer(world.inactive_member), **extra})
            assert response.status_code == 401
        response = await client.post("/api/me", headers=bearer(10_000_000))  # a deleted (never existing) user
        assert response.status_code == 401


async def test_an_api_key_behind_a_dropping_step_is_unaffected(
    app_all: Bast, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_step_after_auth(monkeypatch, DropsPending())
    with count_caller_queries(app_all.database.engine) as counts:
        caller = await resolve_caller(spec("list_orders"), Headers({"X-API-Key": world.key}), app_all.settings)
    assert (caller.actor.type, caller.organization_id) == ("api_key", world.org)
    assert counts.caller_statements == 1


async def test_a_pending_user_dropped_inside_a_composite_step_is_still_checked(app_all: Bast, world: World) -> None:
    """Shadow F1: the MCP door's `PersonalTokenStep` folds the REST steps inside itself. A step dropping the
    pending user in there never hands it back to the doors' fold, which must still check the token's
    session generation."""
    from bast.mcp.tokens import PersonalTokenStep
    from bast.organizations.request import OrganizationStep

    await _sign_out_everywhere(world.member)
    settings = app_all.settings
    inner = [AuthStep(settings), DropsPending(), OrganizationStep(settings)]
    steps = [PersonalTokenStep(settings, inner=inner)]
    stale = {"Authorization": f"Bearer {issue_access_token(world.member, generation=0)}"}
    for extra in ({}, {"X-Organization": str(world.org)}):
        with pytest.raises(Unauthenticated):
            await resolve_caller(spec("list_orders"), Headers({**stale, **extra}), settings, steps)
    fresh = Headers({"Authorization": f"Bearer {issue_access_token(world.member, generation=1)}"})
    assert (await resolve_caller(spec("list_orders"), fresh, settings, steps)).actor.id == str(world.member)


# --- a token's session (`sid`, 17tnw2bv5tg): checked in the same one query -------------------------


async def signed_in(app: Bast, email: str) -> tuple[dict[str, str], str]:
    """Sign `email` in through the REST door: the headers its access token (with a session) is sent in, and its
    refresh token."""
    async with _client(app) as client:
        response = await client.post("/api/auth/login", json={"email": email, "password": PASSWORD})
    assert response.status_code == 200, response.text
    tokens = response.json()
    return {"Authorization": f"Bearer {tokens['access_token']}"}, tokens["refresh_token"]


async def log_out(app: Bast, refresh_token: str) -> None:
    async with _client(app) as client:
        response = await client.post("/api/auth/logout", json={"refresh_token": refresh_token})
    assert response.status_code == 200 and response.json() == {"ok": True}, response.text


async def test_orgs_off_a_session_token_is_one_query_and_refused_after_logout_in_one(app_no_orgs: Bast) -> None:
    await make_user("editor@x.io", roles=("editor", "reviewer"))
    headers, refresh_token = await signed_in(app_no_orgs, "editor@x.io")
    async with _client(app_no_orgs) as client:
        response, counts = await count_during(app_no_orgs, lambda: client.post("/api/publish", headers=headers))
        assert response.status_code == 200, response.text
        assert response.json()["roles"] == ["editor", "reviewer"]  # the session's join does not repeat a role
        assert (counts.caller_checkouts, counts.caller_transactions, counts.caller_statements) == (1, 1, 1)
        await log_out(app_no_orgs, refresh_token)
        response, counts = await count_during(app_no_orgs, lambda: client.post("/api/publish", headers=headers))
    assert response.status_code == 401
    assert counts.caller_statements == 1


async def test_orgs_on_a_session_token_without_a_header_is_one_query_and_refused_after_logout(
    app_all: Bast, world: World
) -> None:
    headers, refresh_token = await signed_in(app_all, "member@x.io")
    async with _client(app_all) as client:
        response, counts = await count_during(app_all, lambda: client.post("/api/me", headers=headers))
        assert response.status_code == 200, response.text
        assert (counts.caller_checkouts, counts.caller_statements) == (1, 1)
        await log_out(app_all, refresh_token)
        response, counts = await count_during(app_all, lambda: client.post("/api/me", headers=headers))
    assert response.status_code == 401
    assert counts.caller_statements == 1


async def test_orgs_on_a_session_token_with_a_header_is_one_query_and_refused_after_logout(
    app_all: Bast, world: World
) -> None:
    headers, refresh_token = await signed_in(app_all, "member@x.io")
    headers = {**headers, "X-Organization": str(world.org)}
    async with _client(app_all) as client:
        response, counts = await count_during(app_all, lambda: client.get("/api/orders", headers=headers))
        assert response.status_code == 200, response.text
        assert (counts.caller_checkouts, counts.caller_transactions, counts.caller_statements) == (1, 1, 1)
        await log_out(app_all, refresh_token)
        response, counts = await count_during(app_all, lambda: client.get("/api/orders", headers=headers))
    assert response.status_code == 401
    assert counts.caller_statements == 1


async def test_the_membership_query_with_a_session_is_built_once_and_bound_per_request(app_all: Bast, world: World) -> None:
    async with context(actor=SYSTEM, org=None):
        await Membership(user_id=world.outsider, organization_id=world.other_org, role="viewer").save()
    signed = [
        ({**(await signed_in(app_all, email))[0], "X-Organization": str(org)}, user)
        for email, org, user in (("member@x.io", world.org, world.member), ("outsider@x.io", world.other_org, world.outsider))
    ]
    with caller_executions(app_all.database.engine) as executed:
        callers = [await resolve_caller(spec("list_orders"), Headers(headers), app_all.settings) for headers, _ in signed]
    assert [caller.actor.id for caller in callers] == [str(world.member), str(world.outsider)]
    assert len(executed) == 2
    (first, first_values), (second, second_values) = executed
    assert first is second
    assert first_values["user_id"] == world.member and second_values["user_id"] == world.outsider
    assert first_values["session"] != second_values["session"]


async def test_the_organization_rules_step_refuses_a_logged_out_session_in_one_query(app_all: Bast, world: World) -> None:
    """The MCP door's replaced steps (`OrganizationRulesStep`) check the session in their one query too."""
    from bast.organizations.request import OrganizationRulesStep

    steps = [AuthStep(app_all.settings), OrganizationRulesStep(app_all.settings)]
    bearer_headers, refresh_token = await signed_in(app_all, "member@x.io")
    for extra in ({}, {"X-Organization": str(world.org)}):
        with count_caller_queries(app_all.database.engine) as counts:
            await run_caller_steps(spec("list_orders"), Headers({**bearer_headers, **extra}), steps)
        assert counts.caller_statements == 1
    await log_out(app_all, refresh_token)
    for extra in ({}, {"X-Organization": str(world.org)}):
        with count_caller_queries(app_all.database.engine) as counts, pytest.raises(Unauthenticated):
            await run_caller_steps(spec("list_orders"), Headers({**bearer_headers, **extra}), steps)
        assert counts.caller_statements == 1


async def test_a_step_dropping_the_pending_user_still_refuses_a_logged_out_session(
    app_all: Bast, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_step_after_auth(monkeypatch, DropsPending())
    headers, refresh_token = await signed_in(app_all, "member@x.io")
    async with _client(app_all) as client:
        assert (await client.post("/api/me", headers=headers)).status_code == 200
        await log_out(app_all, refresh_token)
        for extra in ({}, {"X-Organization": str(world.org)}):
            response = await client.post("/api/me", headers={**headers, **extra})
            assert response.status_code == 401, response.text
