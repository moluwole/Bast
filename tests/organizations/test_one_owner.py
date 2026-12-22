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
