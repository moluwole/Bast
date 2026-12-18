"""Actor references (`bast.actors`): what a queued job stores about who queued it, and looking
that actor up again when the job runs, so a user deactivated or removed from the organization, or
an API key deleted, in between is refused.

Every lookup is one checkout and one query, in a read-only context of its own
("jobs.resolve_actor"), never in a transaction the caller has open.
"""

import os
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from bast import Bast, Settings
from bast._context import ANONYMOUS, Actor, context, system
from bast.actors import ActorRef, builtin_actor, ref_of, resolve_actor
from bast.auth import ApiKey, User, hash_password, new_api_key
from bast.auth.models import UserRole
from bast.database import Database
from bast.database import engine as bast_db
from bast.errors import ConfigurationError, PolicyDenied, Unauthenticated
from bast.hooks import Hooks, get_hooks
from bast.models import registry
from bast.organizations import Membership, Organization
from tests.support.caller_counts import CallerCounts, count_caller_queries

SYSTEM = system("test")
SECRET = SecretStr("actor-refs-tests-secret-key-at-least-32-bytes")
LOOKUP = "jobs.resolve_actor"


# --- references ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ref",
    [
        ActorRef(type="user", id="7", organization_id=3),
        ActorRef(type="user", id="7", organization_id=None),
        ActorRef(type="api_key", id="12", organization_id=3),
        ActorRef(type="system", id="schedule:weekly-sales", organization_id=None),
        ActorRef(type="anonymous", id=None, organization_id=None),
        ActorRef(type="agent", id="a-1", organization_id=4),
    ],
)
def test_each_ref_type_round_trips_through_json(ref: ActorRef) -> None:
    import json

    assert ActorRef.from_dict(json.loads(json.dumps(ref.to_dict()))) == ref


def test_ref_of_keeps_who_not_the_roles() -> None:
    actor = Actor(type="user", id="7", roles=frozenset({"owner"}))
    assert ref_of(actor, 3) == ActorRef(type="user", id="7", organization_id=3)
    assert ref_of(SYSTEM, None).to_dict() == {"type": "system", "id": "test", "organization_id": None}


@pytest.mark.parametrize(
    "data",
    [
        {"type": "admin", "id": "7", "organization_id": None},  # unknown type
        {"type": "USER", "id": "7", "organization_id": None},
        {"type": None, "id": "7", "organization_id": None},
        {"type": "user", "id": 7, "organization_id": None},  # id is a string
        {"type": "user", "id": "7", "organization_id": "3"},
        {"type": "user", "id": "7", "organization_id": True},
        {"type": "user", "id": "7"},  # a key missing
        {"type": "user", "id": "7", "organization_id": None, "roles": ["owner"]},  # roles are never stored
        ["user", "7", None],
        None,
    ],
)
def test_from_dict_rejects_what_is_not_a_reference(data: Any) -> None:
    with pytest.raises(ValueError):
        ActorRef.from_dict(data)


# --- no `auth`: only system and anonymous actors ------------------------------------------------


async def test_without_auth_system_and_anonymous_refs_come_back() -> None:
    assert get_hooks().actors is None
    assert await resolve_actor(ActorRef(type="system", id="nightly", organization_id=None)) == system("nightly")
    assert await resolve_actor(ActorRef(type="anonymous", id=None, organization_id=None)) == ANONYMOUS


@pytest.mark.parametrize("actor_type", ["user", "api_key", "agent"])
async def test_without_auth_an_account_ref_is_a_configuration_error(actor_type: Any) -> None:
    with pytest.raises(ConfigurationError, match="'auth'"):
        await resolve_actor(ActorRef(type=actor_type, id="1", organization_id=None))


@pytest.mark.parametrize("ref_type,ref_id", [("system", "nightly"), ("anonymous", None)])
async def test_without_auth_a_ref_with_an_organization_is_a_configuration_error(
    ref_type: Any, ref_id: str | None
) -> None:
    with pytest.raises(ConfigurationError, match="organizations are not enabled"):
        await resolve_actor(ActorRef(type=ref_type, id=ref_id, organization_id=3))


def test_a_system_ref_without_a_name_is_a_configuration_error() -> None:
    with pytest.raises(ConfigurationError):
        builtin_actor(ActorRef(type="system", id=None, organization_id=None))


# --- helpers ------------------------------------------------------------------------------------


@contextmanager
def counted(database: Database) -> Iterator[CallerCounts]:
    with count_caller_queries(database.engine) as counts:
        yield counts


def assert_one_lookup_query(counts: CallerCounts) -> None:
    assert (counts.caller_checkouts, counts.caller_transactions, counts.caller_statements) == (1, 1, 1)
    assert counts.lookups == [LOOKUP]


async def make_user(email: str, *, active: bool = True, roles: tuple[str, ...] = ()) -> int:
    async with context(actor=SYSTEM, org=None):
        user = User(email=email, password_hash=hash_password("correct horse"), name="Someone", is_active=active)
        await user.save()
        for role in roles:
            await UserRole(user_id=user.id, role=role).save()
        return user.id


async def set_active(user_id: int, active: bool) -> None:
    async with context(actor=SYSTEM, org=None):
        user = await User.find(user_id)
        user.is_active = active
        await user.save()


def user_ref(user_id: int, org: int | None = None) -> ActorRef:
    return ActorRef(type="user", id=str(user_id), organization_id=org)


# --- `auth` without `organizations`: app-wide roles ---------------------------------------------


@pytest.fixture
async def no_orgs(tmp_path: Path, fresh_process: None) -> AsyncIterator[Database]:
    """tests/apps/roleshop.py: database, auth and audit, no organizations (app-wide roles)."""
    sys.modules.pop("tests.apps.roleshop", None)
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/no_orgs.db"
    app = Bast(
        modules=["tests.apps.roleshop"],
        features=["database", "auth", "audit"],
        settings=Settings(database_url=url, app_key=SECRET),
    )
    engine = app.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        yield app.database
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


async def test_orgs_off_an_active_user_gets_their_app_wide_roles(no_orgs: Database) -> None:
    editor = await make_user("editor@x.io", roles=("editor", "reviewer"))
    with counted(no_orgs) as counts:
        actor = await resolve_actor(user_ref(editor))
    assert actor == Actor(type="user", id=str(editor), roles=frozenset({"editor", "reviewer"}))
    assert_one_lookup_query(counts)


async def test_orgs_off_a_deactivated_user_is_unauthenticated(no_orgs: Database) -> None:
    editor = await make_user("editor@x.io", roles=("editor",))
    assert (await resolve_actor(user_ref(editor))).roles == {"editor"}
    await set_active(editor, False)
    with counted(no_orgs) as counts, pytest.raises(Unauthenticated):
        await resolve_actor(user_ref(editor))
    assert_one_lookup_query(counts)


async def test_orgs_off_a_deleted_user_is_unauthenticated(no_orgs: Database) -> None:
    with pytest.raises(Unauthenticated):
        await resolve_actor(user_ref(999_999))


async def test_orgs_off_a_role_taken_away_is_gone(no_orgs: Database) -> None:
    editor = await make_user("editor@x.io", roles=("editor",))
    async with context(actor=SYSTEM, org=None):
        for row in await UserRole.where(user_id=editor).get():
            await row.delete()
    assert await resolve_actor(user_ref(editor)) == Actor(type="user", id=str(editor), roles=frozenset())


async def test_orgs_off_an_api_key_gets_its_role(no_orgs: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        _, prefix, secret_hash = new_api_key()
        key = ApiKey(name="ci", prefix=prefix, secret_hash=secret_hash, role="editor")
        await key.save()
    ref = ActorRef(type="api_key", id=str(key.id), organization_id=None)
    with counted(no_orgs) as counts:
        actor = await resolve_actor(ref)
    assert actor == Actor(type="api_key", id=str(key.id), roles=frozenset({"editor"}))
    assert_one_lookup_query(counts)
    async with context(actor=SYSTEM, org=None):
        await key.delete()
    with pytest.raises(Unauthenticated):
        await resolve_actor(ref)


@pytest.mark.parametrize("actor_type", ["user", "api_key", "system", "anonymous"])
async def test_orgs_off_a_ref_with_an_organization_is_a_configuration_error(
    no_orgs: Database, actor_type: Any
) -> None:
    with counted(no_orgs) as counts, pytest.raises(ConfigurationError):
        await resolve_actor(ActorRef(type=actor_type, id=None if actor_type == "anonymous" else "1", organization_id=3))
    assert counts.caller_statements == 0


async def test_orgs_off_system_and_anonymous_refs_need_no_query(no_orgs: Database) -> None:
    with counted(no_orgs) as counts:
        assert await resolve_actor(ActorRef(type="system", id="nightly", organization_id=None)) == system("nightly")
        assert await resolve_actor(ActorRef(type="anonymous", id=None, organization_id=None)) == ANONYMOUS
    assert counts.caller_statements == 0


@pytest.mark.parametrize("bad_id", [None, "", "abc", "-1", "1.0", "1" * 19])
async def test_an_id_that_is_not_a_record_id_is_unauthenticated(no_orgs: Database, bad_id: str | None) -> None:
    with counted(no_orgs) as counts, pytest.raises(Unauthenticated):
        await resolve_actor(ActorRef(type="user", id=bad_id, organization_id=None))
    assert counts.caller_statements == 0


# --- `auth` with `organizations`: membership roles ----------------------------------------------


async def make_org(name: str) -> int:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name=name, slug=name.lower())
        await org.save()
        return org.id


async def add_member(user_id: int, org: int, role: str) -> None:
    async with context(actor=SYSTEM, org=None):
        await Membership(user_id=user_id, organization_id=org, role=role).save()


async def make_key(org: int, role: str = "agent") -> int:
    async with context(actor=SYSTEM, org=None):
        _, prefix, secret_hash = new_api_key()
        key = ApiKey(name="ci", prefix=prefix, secret_hash=secret_hash, role=role, organization_id=org)
        await key.save()
        return key.id


async def test_orgs_on_a_member_gets_the_membership_role(database: Database) -> None:
    org = await make_org("A")
    member = await make_user("member@x.io")
    await add_member(member, org, "owner")
    with counted(database) as counts:
        actor = await resolve_actor(user_ref(member, org))
    assert actor == Actor(type="user", id=str(member), roles=frozenset({"owner"}))
    assert_one_lookup_query(counts)


async def test_orgs_on_a_user_in_no_organization_has_no_roles(database: Database) -> None:
    user = await make_user("user@x.io")
    await add_member(user, await make_org("A"), "owner")
    with counted(database) as counts:
        actor = await resolve_actor(user_ref(user))
    assert actor == Actor(type="user", id=str(user), roles=frozenset())
    assert_one_lookup_query(counts)


async def test_orgs_on_a_deactivated_member_is_unauthenticated(database: Database) -> None:
    org = await make_org("A")
    member = await make_user("member@x.io")
    await add_member(member, org, "admin")
    await set_active(member, False)
    with counted(database) as counts, pytest.raises(Unauthenticated):
        await resolve_actor(user_ref(member, org))
    assert_one_lookup_query(counts)
    with pytest.raises(Unauthenticated):
        await resolve_actor(user_ref(member))


async def test_orgs_on_a_user_removed_from_the_organization_is_denied(database: Database) -> None:
    org = await make_org("A")
    member = await make_user("member@x.io")
    await add_member(member, org, "owner")
    assert (await resolve_actor(user_ref(member, org))).roles == {"owner"}
    async with context(actor=SYSTEM, org=None):
        membership = await Membership.where(user_id=member, organization_id=org).first()
        assert membership is not None
        await membership.delete()
    with counted(database) as counts, pytest.raises(PolicyDenied):
        await resolve_actor(user_ref(member, org))
    assert_one_lookup_query(counts)


async def test_orgs_on_a_member_of_another_organization_is_denied(database: Database) -> None:
    org, other = await make_org("A"), await make_org("B")
    member = await make_user("member@x.io")
    await add_member(member, org, "owner")
    with pytest.raises(PolicyDenied):
        await resolve_actor(user_ref(member, other))


async def test_orgs_on_a_deleted_user_is_unauthenticated(database: Database) -> None:
    org = await make_org("A")
    with pytest.raises(Unauthenticated):
        await resolve_actor(user_ref(999_999, org))


async def test_orgs_on_an_api_key_gets_its_role_in_its_organization(database: Database) -> None:
    org = await make_org("A")
    key = await make_key(org)
    with counted(database) as counts:
        actor = await resolve_actor(ActorRef(type="api_key", id=str(key), organization_id=org))
    assert actor == Actor(type="api_key", id=str(key), roles=frozenset({"agent"}))
    assert_one_lookup_query(counts)


async def test_orgs_on_a_deleted_api_key_is_unauthenticated(database: Database) -> None:
    org = await make_org("A")
    key = await make_key(org)
    async with context(actor=SYSTEM, org=None):
        await (await ApiKey.find(key)).delete()
    with counted(database) as counts, pytest.raises(Unauthenticated):
        await resolve_actor(ActorRef(type="api_key", id=str(key), organization_id=org))
    assert_one_lookup_query(counts)


@pytest.mark.parametrize("claimed", ["other", None])
async def test_orgs_on_a_key_used_with_another_organization_is_denied(database: Database, claimed: str | None) -> None:
    org, other = await make_org("A"), await make_org("B")
    key = await make_key(org)
    claimed_org = other if claimed == "other" else None
    with counted(database) as counts, pytest.raises(PolicyDenied):
        await resolve_actor(ActorRef(type="api_key", id=str(key), organization_id=claimed_org))
    assert_one_lookup_query(counts)


async def test_orgs_on_system_refs_need_no_query_outside_an_organization(database: Database) -> None:
    with counted(database) as counts:
        assert await resolve_actor(ActorRef(type="system", id="nightly", organization_id=None)) == system("nightly")
    assert counts.caller_statements == 0


async def test_orgs_on_system_refs_in_an_organization_check_it_is_live_in_one_query(database: Database) -> None:
    """A system actor in an organization (a scheduled or `queue_as` job) costs one ids-only query: a soft-deleted
    organization refuses it as a member who left is refused (17tnw2bu95x). One that does not exist is left as it was."""
    org = await make_org("A")
    with counted(database) as counts:
        assert await resolve_actor(ActorRef(type="system", id="nightly", organization_id=org)) == system("nightly")
    assert_one_lookup_query(counts)
    assert await resolve_actor(ActorRef(type="system", id="nightly", organization_id=org + 100)) == system("nightly")
    async with context(actor=SYSTEM, org=None):
        await (await Organization.find_or_fail(org)).soft_delete()
    with pytest.raises(PolicyDenied):
        await resolve_actor(ActorRef(type="system", id="nightly", organization_id=org))


async def test_lookup_runs_in_its_own_read_only_context_not_the_callers(database: Database) -> None:
    """Resolved while another context has a transaction open, the lookup takes a connection and
    transaction of its own: it reads what is committed, never the caller's uncommitted writes."""
    org = await make_org("A")
    member = await make_user("member@x.io")
    await add_member(member, org, "owner")
    async with context(actor=SYSTEM, org=None):
        membership = await Membership.where(user_id=member, organization_id=org).first()
        assert membership is not None
        await membership.delete()  # not committed while the lookup runs
        with counted(database) as counts:
            actor = await resolve_actor(user_ref(member, org))
    assert actor.roles == {"owner"}
    assert_one_lookup_query(counts)
    with pytest.raises(PolicyDenied):
        await resolve_actor(user_ref(member, org))


class _App:
    def __init__(self) -> None:
        self.settings = Settings(app_key=SECRET)


def test_auth_installs_the_resolver_and_organizations_wraps_it() -> None:
    from bast.auth.request import AuthActorResolver
    from bast.modules import module
    from bast.organizations.request import OrganizationActorResolver

    hooks = Hooks(features=frozenset({"database", "auth", "organizations"}))
    module("auth").install(_App(), hooks)  # pyright: ignore[reportArgumentType]
    auth_resolver = hooks.actors
    assert isinstance(auth_resolver, AuthActorResolver)
    module("organizations").install(_App(), hooks)  # pyright: ignore[reportArgumentType]
    assert isinstance(hooks.actors, OrganizationActorResolver)
    assert hooks.actors.inner is auth_resolver


def test_organizations_without_a_resolver_to_wrap_is_a_configuration_error() -> None:
    from bast.modules import module

    with pytest.raises(ConfigurationError):
        module("organizations").install(_App(), Hooks())  # pyright: ignore[reportArgumentType]
