"""At most one owner per organization (`ORGANIZATION_OWNERS="one"`, 17tnw2bv7we): the database refuses a second
live owner (`uq_memberships_one_owner`), and Bast's flows refuse it first with `owner_taken`. With the default
`"many"` nothing changes. On the test database (SQLite file, or `TEST_DATABASE_URL`)."""

import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import ValidationError
from sqlalchemy import Index as SAIndex
from sqlalchemy.dialects import mssql, mysql, postgresql, sqlite
from sqlalchemy.schema import CreateIndex, DropIndex

from bast import Bast
from bast import settings as bast_settings
from bast._context import context, system
from bast.auth.models import User
from bast.database import Database
from bast.database import engine as bast_db
from bast.errors import InvalidInput
from bast.hooks import get_hooks, install
from bast.modules import install_modules
from bast.models import registry
from bast.organizations import Membership
from bast.organizations.models import ONE_OWNER_INDEX
from tests.conftest import ALL_FEATURES

SYSTEM = system("test")


def _membership_index_names() -> set[str]:
    return {str(index.name) for index in Membership.__table__.indexes}


def test_the_setting_defaults_to_many_and_takes_only_one_or_many() -> None:
    assert bast_settings.Settings().organization_owners == "many"
    assert bast_settings.Settings(organization_owners="one").organization_owners == "one"
    with pytest.raises(ValidationError):
        bast_settings.Settings(organization_owners="two")  # pyright: ignore[reportArgumentType]


def test_configuring_one_owner_adds_the_index_and_many_takes_it_away() -> None:
    features = frozenset({"database", "auth", "organizations"})
    try:
        registry.configure(features=features, organization_owners="one")
        assert registry.configured_organization_owners() == "one"
        assert ONE_OWNER_INDEX in _membership_index_names()
        registry.configure(features=features, organization_owners="many")
        assert registry.configured_organization_owners() == "many"
        assert ONE_OWNER_INDEX not in _membership_index_names()
    finally:
        registry.configure(features=features)


def test_the_registry_refuses_an_unknown_owners_mode() -> None:
    from bast.errors import ConfigurationError

    with pytest.raises(ConfigurationError, match="organization_owners"):
        registry.configure(features=frozenset({"database", "auth", "organizations"}), organization_owners="two")


# --- the index's DDL on each database -----------------------------------------------------------------

DIALECTS = {
    "postgresql": postgresql.dialect(),
    "sqlite": sqlite.dialect(),
    "mysql": mysql.dialect(),
    "mariadb": mysql.dialect(is_mariadb=True),
    "mssql": mssql.dialect(),
}
FEATURES = frozenset({"database", "auth", "organizations"})


@pytest.fixture
def one_owner_index() -> Iterator[SAIndex]:
    registry.configure(features=FEATURES, organization_owners="one")
    try:
        yield next(index for index in Membership.__table__.indexes if index.name == ONE_OWNER_INDEX)
    finally:
        registry.configure(features=FEATURES)


def _sql(statement: object, database: str) -> str:
    return " ".join(str(statement.compile(dialect=DIALECTS[database])).split())  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("database", "expected"),
    [
        (
            "postgresql",
            "CREATE UNIQUE INDEX uq_memberships_one_owner ON memberships (organization_id) "
            "WHERE role = 'owner' AND is_deleted = false",
        ),
        (
            "sqlite",
            "CREATE UNIQUE INDEX uq_memberships_one_owner ON memberships (organization_id) "
            "WHERE role = 'owner' AND is_deleted = 0",
        ),
        (
            "mssql",
            "CREATE UNIQUE INDEX uq_memberships_one_owner ON memberships (organization_id) "
            "WHERE role = 'owner' AND is_deleted = 0",
        ),
        (
            "mysql",
            "CREATE UNIQUE INDEX uq_memberships_one_owner ON memberships "
            "((CASE WHEN role = 'owner' AND is_deleted = 0 THEN organization_id END))",
        ),
        (
            "mariadb",
            "ALTER TABLE memberships ADD COLUMN uq_memberships_one_owner BIGINT "
            "AS (CASE WHEN role = 'owner' AND is_deleted = 0 THEN organization_id END) VIRTUAL INVISIBLE, "
            "ADD UNIQUE INDEX uq_memberships_one_owner (uq_memberships_one_owner)",
        ),
    ],
)
def test_each_database_gets_its_form_of_the_index(one_owner_index: SAIndex, database: str, expected: str) -> None:
    assert _sql(CreateIndex(one_owner_index), database) == expected


@pytest.mark.parametrize(
    ("database", "expected"),
    [
        ("postgresql", "DROP INDEX uq_memberships_one_owner"),
        ("sqlite", "DROP INDEX uq_memberships_one_owner"),
        ("mssql", "DROP INDEX uq_memberships_one_owner ON memberships"),
        ("mysql", "DROP INDEX uq_memberships_one_owner ON memberships"),
        (
            "mariadb",
            "ALTER TABLE memberships DROP INDEX uq_memberships_one_owner, DROP COLUMN uq_memberships_one_owner",
        ),
    ],
)
def test_each_database_drops_its_form_of_the_index(one_owner_index: SAIndex, database: str, expected: str) -> None:
    assert _sql(DropIndex(one_owner_index), database) == expected


@pytest.mark.parametrize("database", ["mysql", "mariadb"])
def test_any_other_partial_unique_index_is_still_refused_on_mysql_and_mariadb(database: str) -> None:
    from sqlalchemy import Column, Integer, MetaData, Table
    from sqlalchemy.exc import CompileError

    from bast.models.ddl import add_table_schema
    from bast.models.table_schema import Index, TableSchema

    table = Table("things", MetaData(), Column("id", Integer, primary_key=True), Column("code", Integer))
    schema = TableSchema(indexes=(Index("code", unique=True, where="code > 0"),))
    add_table_schema("Thing", table, schema, lambda columns, _: columns, tenant=False)
    (index,) = table.indexes
    with pytest.raises(CompileError, match="no partial indexes"):
        _sql(CreateIndex(index), database)


# --- the database itself refuses a second live owner --------------------------------------------------


class _StandIn:
    """What the modules' `install` reads and sets on an app (as the suite's `database` fixture has it)."""

    def __init__(self, settings: bast_settings.Settings) -> None:
        self.settings = settings
        self.database: Database | None = None
        self.config_package: str | None = None


async def _database(tmp_path: Path, settings: bast_settings.Settings, owners: str) -> AsyncIterator[Database]:
    """The suite's `database` fixture, with the memberships table built for `owners`."""
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/test.db"
    stand_in = _StandIn(settings.model_copy(update={"database_url": url, "organization_owners": owners}))
    previous = get_hooks()
    install_modules(frozenset(ALL_FEATURES), cast(Bast, stand_in))
    assert stand_in.database is not None
    database = stand_in.database
    try:
        registry.configure(features=frozenset(ALL_FEATURES), organization_owners=owners)
        async with database.engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        yield database
    finally:
        async with database.engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await database.engine.dispose()
        bast_db.reset()
        install(previous)
        registry.configure(features=frozenset(ALL_FEATURES))


@pytest.fixture
async def one_owner(tmp_path: Path, settings: bast_settings.Settings) -> AsyncIterator[Database]:
    async for database in _database(tmp_path, settings, "one"):
        yield database


@pytest.fixture
async def many_owners(tmp_path: Path, settings: bast_settings.Settings) -> AsyncIterator[Database]:
    async for database in _database(tmp_path, settings, "many"):
        yield database


async def _users(count: int) -> list[int]:
    ids: list[int] = []
    async with context(actor=SYSTEM, org=None):
        for n in range(count):
            user = User(email=f"u{n}@example.com", password_hash="x", name=f"U{n}")
            await user.save()
            ids.append(user.id)
    return ids


async def _organizations(count: int) -> list[int]:
    from bast.organizations import Organization

    ids: list[int] = []
    async with context(actor=SYSTEM, org=None):
        for n in range(count):
            organization = Organization(name=f"Org {n}", slug=f"org-{n}")
            await organization.save()
            ids.append(organization.id)
    return ids


async def _raw(database: Database, sql: str, **values: Any) -> None:
    """One statement on its own connection and transaction, past every check of Bast's."""
    from sqlalchemy import text

    async with database.engine.begin() as conn:
        await conn.execute(text(sql), values)


INSERT = (
    "INSERT INTO memberships (user_id, organization_id, role, status, is_deleted, created_at, updated_at) "
    "VALUES (:user, :org, :role, 'active', :deleted, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
)


async def test_the_database_refuses_a_second_live_owner(one_owner: Database) -> None:
    from sqlalchemy.exc import IntegrityError

    users = await _users(6)
    first, second = await _organizations(2)
    await _raw(one_owner, INSERT, user=users[0], org=first, role="owner", deleted=False)
    await _raw(one_owner, INSERT, user=users[1], org=first, role="admin", deleted=False)
    await _raw(one_owner, INSERT, user=users[2], org=first, role="owner", deleted=True)
    await _raw(one_owner, INSERT, user=users[3], org=first, role="owner", deleted=True)
    await _raw(one_owner, INSERT, user=users[4], org=second, role="owner", deleted=False)
    with pytest.raises(IntegrityError):
        await _raw(one_owner, INSERT, user=users[5], org=first, role="owner", deleted=False)
    with pytest.raises(IntegrityError):
        await _raw(one_owner, "UPDATE memberships SET role = 'owner' WHERE user_id = :user", user=users[1])
    with pytest.raises(IntegrityError):
        await _raw(one_owner, "UPDATE memberships SET is_deleted = :no WHERE user_id = :user", no=False, user=users[2])


async def test_with_many_owners_the_database_takes_a_second_owner(many_owners: Database) -> None:
    users = await _users(2)
    (org,) = await _organizations(1)
    await _raw(many_owners, INSERT, user=users[0], org=org, role="owner", deleted=False)
    await _raw(many_owners, INSERT, user=users[1], org=org, role="owner", deleted=False)


# --- Bast's flows refuse a second owner first, with `owner_taken` ---------------------------------------


def _owner_taken(error: InvalidInput, field: str) -> None:
    assert str(error) == "This organization already has an owner"
    assert error.details is not None
    assert [detail["code"] for detail in error.details[field]] == ["owner_taken"]


async def _owned_org() -> tuple[int, int]:
    """A registered owner and their new organization (`Register` makes the first owner)."""
    from tests.auth.test_auth_actions import _owner_org  # pyright: ignore[reportPrivateUsage]

    return await _owner_org()  # pyright: ignore[reportPrivateUsage]


async def _user(email: str) -> int:
    async with context(actor=SYSTEM, org=None):
        user = User(email=email, password_hash="x", name="New")
        await user.save()
        return user.id


async def test_registering_makes_the_one_owner(one_owner: Database) -> None:
    owner_id, org_id = await _owned_org()
    async with context(actor=SYSTEM, org=None):
        owners = await Membership.where(organization_id=org_id, role="owner").get()
    assert [m.user_id for m in owners] == [owner_id]


async def test_saving_a_second_owner_membership_is_refused(one_owner: Database) -> None:
    _, org_id = await _owned_org()
    other = await _user("other@example.com")
    with pytest.raises(InvalidInput) as refused:
        async with context(actor=SYSTEM, org=None):
            await Membership(user_id=other, organization_id=org_id, role="owner").save()
    _owner_taken(refused.value, "role")
    async with context(actor=SYSTEM, org=None):
        assert await Membership.where(user_id=other).first() is None


async def test_changing_a_members_role_to_owner_is_refused_and_the_owner_saves_itself(one_owner: Database) -> None:
    owner_id, org_id = await _owned_org()
    other = await _user("other@example.com")
    async with context(actor=SYSTEM, org=None):
        await Membership(user_id=other, organization_id=org_id, role="admin").save()
    with pytest.raises(InvalidInput) as refused:
        async with context(actor=SYSTEM, org=None):
            membership = await Membership.where(user_id=other, organization_id=org_id).first_or_fail()
            membership.role = "owner"
            await membership.save()
    _owner_taken(refused.value, "role")
    async with context(actor=SYSTEM, org=None):
        owner = await Membership.where(user_id=owner_id, organization_id=org_id).first_or_fail()
        owner.role = "owner"
        await owner.save()  # the owner's own row is no second owner


async def test_add_member_refuses_a_second_owner_new_or_restored(one_owner: Database) -> None:
    from bast.organizations import add_member

    owner_id, org_id = await _owned_org()
    other = await _user("other@example.com")
    with pytest.raises(InvalidInput) as refused:
        async with context(actor=SYSTEM, org=None):
            await add_member(other, org_id, "owner")
    _owner_taken(refused.value, "role")

    async with context(actor=SYSTEM, org=None):  # a removed (soft-deleted) admin
        membership, _ = await add_member(other, org_id, "admin")
        membership.is_deleted = True
        await membership.save()
    with pytest.raises(InvalidInput) as refused:
        async with context(actor=SYSTEM, org=None):
            await add_member(other, org_id, "owner")  # restored as an owner beside the live one
    _owner_taken(refused.value, "role")
    async with context(actor=SYSTEM, org=None):
        assert (await Membership.with_deleted().where(user_id=other).first_or_fail()).is_deleted
        assert (await Membership.where(user_id=owner_id).first_or_fail()).role == "owner"


async def test_inviting_an_owner_is_refused(one_owner: Database) -> None:
    from bast.organizations import Invitation, InviteMember
    from tests.auth.test_auth_actions import outbox, run, user_actor

    owner_id, org_id = await _owned_org()
    with pytest.raises(InvalidInput) as refused:
        await run(InviteMember, {"email": "new@example.com", "role": "owner"}, actor=user_actor(owner_id, "owner"), org=org_id)
    _owner_taken(refused.value, "role")
    assert outbox() == [] or all("new@example.com" not in m.to for m in outbox())
    async with context(actor=SYSTEM, org=None):
        assert await Invitation.where(organization_id=org_id).count() == 0


async def test_accepting_an_owner_invitation_made_before_is_refused_and_it_stays_open(one_owner: Database) -> None:
    from datetime import UTC, datetime, timedelta

    from bast.auth.tokens import hash_token
    from bast.organizations import AcceptInvitation, Invitation
    from tests.auth.test_auth_actions import PASSWORD, run

    _, org_id = await _owned_org()
    async with context(actor=SYSTEM, org=None):  # an owner invitation from before ORGANIZATION_OWNERS=one
        invitation = Invitation(
            organization_id=org_id,
            email="heir@example.com",
            role="owner",
            token_hash=hash_token("heir-token"),
            expires_at=datetime.now(UTC) + timedelta(days=1),
            delivery_status="sent",
        )
        await invitation.save()
    with pytest.raises(InvalidInput) as refused:
        await run(AcceptInvitation, {"token": "heir-token", "password": PASSWORD, "name": "Heir"})
    _owner_taken(refused.value, "token")
    async with context(actor=SYSTEM, org=None):
        again = await Invitation.where(id=invitation.id).first_or_fail()
        assert again.accepted_at is None and again.cancelled_at is None
        assert await User.where(email="heir@example.com").first() is None


async def test_users_grant_refuses_a_second_owner_and_regrants_the_owner(one_owner: Database) -> None:
    from types import SimpleNamespace

    from bast import cli

    owner_id, org_id = await _owned_org()
    await _user("other@example.com")
    async with context(actor=SYSTEM, org=None):
        from bast.organizations import Organization

        slug = (await Organization.where(id=org_id).first_or_fail()).slug
        email = (await User.where(id=owner_id).first_or_fail()).email
    app = cast(Bast, SimpleNamespace(database=one_owner))
    with pytest.raises(InvalidInput) as refused:
        await cli._grant(app, "other@example.com", "owner", slug)  # pyright: ignore[reportPrivateUsage]
    _owner_taken(refused.value, "role")
    assert await cli._grant(app, email, "owner", slug) == f"Granted owner to {email} in {slug}"  # pyright: ignore[reportPrivateUsage]


async def test_with_many_owners_an_owner_invites_a_second_owner(many_owners: Database) -> None:
    from bast.organizations import AcceptInvitation, InviteMember
    from tests.auth.test_auth_actions import PASSWORD, outbox, run, token_in, user_actor

    owner_id, org_id = await _owned_org()
    await run(InviteMember, {"email": "co@example.com", "role": "owner"}, actor=user_actor(owner_id, "owner"), org=org_id)
    await run(AcceptInvitation, {"token": token_in(outbox()[-1].text or ""), "password": PASSWORD, "name": "Co"})
    async with context(actor=SYSTEM, org=None):
        assert await Membership.where(organization_id=org_id, role="owner").count() == 2


# --- a race that slips past the check meets the index, and gets the same answer --------------------------


@pytest.fixture
def unchecked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bast's check reads no owner, as a write racing another owner's would: the index is what refuses."""
    from bast.organizations import actions, models

    async def no_owner_seen(organization_id: int, *, besides: int | None = None, field: str = "role") -> None:
        return None

    monkeypatch.setattr(models, "check_owner_free", no_owner_seen)
    monkeypatch.setattr(actions, "check_owner_free", no_owner_seen)


async def test_a_racing_new_owner_meets_the_index_and_gets_owner_taken(one_owner: Database, unchecked: None) -> None:
    _, org_id = await _owned_org()
    other = await _user("other@example.com")
    with pytest.raises(InvalidInput) as refused:
        async with context(actor=SYSTEM, org=None):
            await Membership(user_id=other, organization_id=org_id, role="owner").save()
    _owner_taken(refused.value, "role")
    assert refused.value.database is not None
    assert [refused.value.__cause__, refused.value.__context__] == [None, None]


async def test_a_racing_restore_as_owner_meets_the_index_and_gets_owner_taken(one_owner: Database, unchecked: None) -> None:
    from bast.organizations import add_member

    _, org_id = await _owned_org()
    other = await _user("other@example.com")
    async with context(actor=SYSTEM, org=None):
        membership, _ = await add_member(other, org_id, "admin")
        membership.is_deleted = True
        await membership.save()
    with pytest.raises(InvalidInput) as refused:
        async with context(actor=SYSTEM, org=None):
            await add_member(other, org_id, "owner")
    _owner_taken(refused.value, "role")


async def test_a_racing_accept_meets_the_index_and_gets_owner_taken(one_owner: Database, unchecked: None) -> None:
    from datetime import UTC, datetime, timedelta

    from bast.auth.tokens import hash_token
    from bast.organizations import AcceptInvitation, Invitation
    from tests.auth.test_auth_actions import PASSWORD, run

    _, org_id = await _owned_org()
    async with context(actor=SYSTEM, org=None):
        await Invitation(
            organization_id=org_id,
            email="heir@example.com",
            role="owner",
            token_hash=hash_token("heir-token"),
            expires_at=datetime.now(UTC) + timedelta(days=1),
            delivery_status="sent",
        ).save()
    with pytest.raises(InvalidInput) as refused:
        await run(AcceptInvitation, {"token": "heir-token", "password": PASSWORD, "name": "Heir"})
    _owner_taken(refused.value, "role")
    async with context(actor=SYSTEM, org=None):
        assert await User.where(email="heir@example.com").first() is None  # rolled back whole


async def test_with_many_owners_another_refused_membership_keeps_the_generic_answer(many_owners: Database) -> None:
    _, org_id = await _owned_org()
    other = await _user("other@example.com")
    async with context(actor=SYSTEM, org=None):
        await Membership(user_id=other, organization_id=org_id, role="member").save()
    with pytest.raises(InvalidInput) as refused:  # the (user, organization) key, past Membership.save's own check
        async with context(actor=SYSTEM, org=None):
            await _raw_membership_save(other, org_id)
    assert "owner" not in str(refused.value)


async def _raw_membership_save(user_id: int, org_id: int) -> None:
    from bast.models.base import Model

    membership = Membership(user_id=user_id, organization_id=org_id, role="admin")
    await Model.save(membership)  # the plain model save: the unique key refuses it


# --- review round 1 ---------------------------------------------------------------------------------------


async def _owner_invitation(org_id: int, email: str, token: str, **fields: Any) -> int:
    from datetime import UTC, datetime, timedelta

    from bast.auth.tokens import hash_token
    from bast.organizations import Invitation

    values: dict[str, Any] = {"expires_at": datetime.now(UTC) + timedelta(days=1), "delivery_status": "sent", **fields}
    async with context(actor=SYSTEM, org=None):
        invitation = Invitation(organization_id=org_id, email=email, role="owner", token_hash=hash_token(token), **values)
        await invitation.save()
        return invitation.id


async def test_a_missing_organization_is_not_owner_taken(one_owner: Database) -> None:
    other = await _user("other@example.com")
    with pytest.raises(InvalidInput) as refused:
        async with context(actor=SYSTEM, org=None):
            await Membership(user_id=other, role="member").save()  # pyright: ignore[reportCallIssue]
    assert "owner" not in str(refused.value)


async def test_resending_an_owner_invitation_is_refused(one_owner: Database) -> None:
    from bast.organizations import ResendInvitation
    from tests.auth.test_auth_actions import outbox, run, user_actor

    owner_id, org_id = await _owned_org()
    invitation_id = await _owner_invitation(org_id, "heir@example.com", "heir-token")
    with pytest.raises(InvalidInput) as refused:
        await run(ResendInvitation, {"invitation_id": invitation_id}, actor=user_actor(owner_id, "owner"), org=org_id)
    _owner_taken(refused.value, "role")
    assert all("heir@example.com" not in message.to for message in outbox())


async def test_a_released_owner_invitation_stays_held_with_owner_taken(one_owner: Database) -> None:
    from bast.organizations import Invitation
    from bast.organizations.actions import deliver_held
    from tests.auth.test_auth_actions import outbox

    _, org_id = await _owned_org()
    invitation_id = await _owner_invitation(org_id, "heir@example.com", "heir-token", delivery_status="held", expires_at=None)
    async with context(actor=SYSTEM, org=org_id) as ctx:
        assert await deliver_held(ctx, invitation_id) == {"delivered": False}
    async with context(actor=SYSTEM, org=None):
        invitation = await Invitation.where(id=invitation_id).first_or_fail()
        assert (invitation.delivery_status, invitation.delivery_failure) == ("held", "owner_taken")
    assert all("heir@example.com" not in message.to for message in outbox())


async def test_a_live_member_accepts_an_owner_invitation_and_keeps_their_role(one_owner: Database) -> None:
    from bast.organizations import AcceptInvitation, Invitation
    from tests.auth.test_auth_actions import PASSWORD, run

    _, org_id = await _owned_org()
    async with context(actor=SYSTEM, org=None):
        user = User(email="clerk@example.com", password_hash="x", name="Clerk")
        await user.save()
        await Membership(user_id=user.id, organization_id=org_id, role="clerk").save()
    from bast.auth.passwords import hash_password

    async with context(actor=SYSTEM, org=None):
        stored = await User.where(id=user.id).first_or_fail()
        stored.password_hash = hash_password(PASSWORD)
        await stored.save()
    invitation_id = await _owner_invitation(org_id, "clerk@example.com", "clerk-token")
    await run(AcceptInvitation, {"token": "clerk-token", "password": PASSWORD})
    async with context(actor=SYSTEM, org=None):
        assert (await Membership.where(user_id=user.id).first_or_fail()).role == "clerk"
        assert (await Invitation.where(id=invitation_id).first_or_fail()).accepted_at is not None


def test_the_search_suite_keeps_one_owner_on() -> None:
    from bast.testing.search import _isolated  # pyright: ignore[reportPrivateUsage]

    features = frozenset(ALL_FEATURES)
    try:
        registry.configure(features=features, organization_owners="one")
        with _isolated():
            pass
        assert registry.configured_organization_owners() == "one"
        assert ONE_OWNER_INDEX in _membership_index_names()
    finally:
        registry.configure(features=features)
