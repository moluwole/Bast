"""Every table Bast builds is AUTOINCREMENT on SQLite: a deleted row's id is never handed out again."""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from alembic.autogenerate import render_python_code
from alembic.migration import MigrationContext
from alembic.operations import ops
from pydantic import SecretStr
from sqlalchemy.dialects import mssql, mysql, postgresql, sqlite
from sqlalchemy.engine import Dialect
from sqlalchemy.schema import CreateTable

from bast import Bast, Settings
from bast._context import context, system
from bast.auth import ApiKey, User, hash_password, new_api_key
from bast.auth.request import resolve_stored_api_key
from bast.database import Database
from bast.database import engine as bast_db
from bast.errors import Unauthenticated
from bast.models import registry
from bast.models.migrate import render_item
from bast.organizations import Organization
from tests.conftest import ALL_FEATURES

SYSTEM = system("test")
SERVER_DIALECTS = {
    "postgresql": postgresql.dialect(),
    "mysql": mysql.dialect(),
    "mariadb": mysql.dialect(is_mariadb=True),
    "mssql": mssql.dialect(),
}


def _tables() -> list[str]:
    registry.configure(features=frozenset(ALL_FEATURES))
    return ["users", "api_keys"]


def _ddl(name: str, dialect: Dialect) -> str:
    return str(CreateTable(registry.metadata.tables[name]).compile(dialect=dialect))


def test_a_built_table_is_autoincrement_on_sqlite() -> None:
    for name in _tables():
        assert "AUTOINCREMENT" in _ddl(name, sqlite.dialect())
    for table in registry.metadata.tables.values():
        assert table.dialect_options["sqlite"]["autoincrement"] is True


@pytest.mark.parametrize("target", sorted(SERVER_DIALECTS))
def test_other_databases_get_the_same_ddl(target: str) -> None:
    """Every Bast table compiles to the same CREATE TABLE on a server database with the flag as without it."""
    _tables()
    dialect = SERVER_DIALECTS[target]
    for table in registry.metadata.tables.values():
        options = table.dialect_options["sqlite"]
        with_flag = str(CreateTable(table).compile(dialect=dialect))
        options["autoincrement"] = False
        try:
            assert "AUTOINCREMENT" not in str(CreateTable(table).compile(dialect=sqlite.dialect()))  # flag is off
            assert str(CreateTable(table).compile(dialect=dialect)) == with_flag, table.name
        finally:
            options["autoincrement"] = True


def test_a_new_migration_carries_the_flag() -> None:
    _tables()
    context_ = MigrationContext.configure(dialect_name="sqlite")
    create = ops.CreateTableOp.from_table(registry.metadata.tables["users"])
    code = render_python_code(ops.UpgradeOps(ops=[create]), render_item=render_item, migration_context=context_)
    assert "sqlite_autoincrement=True" in code


async def test_a_revoked_key_s_id_is_never_reused(database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        org = Organization(name="A", slug="a")
        await org.save()
        keys = []
        for name in ("a", "b"):
            _, prefix, secret_hash = new_api_key()
            key = ApiKey(name=name, prefix=prefix, secret_hash=secret_hash, role="agent", organization_id=org.id)
            await key.save()
            keys.append(key)
        revoked_id = keys[1].id
        await keys[1].delete()
        _, prefix, secret_hash = new_api_key()
        newest = ApiKey(name="c", prefix=prefix, secret_hash=secret_hash, role="agent", organization_id=org.id)
        await newest.save()
        assert newest.id != revoked_id
        with pytest.raises(Unauthenticated):
            await resolve_stored_api_key(revoked_id)


@pytest.fixture
async def database_without_organizations(tmp_path: Path, fresh_process: None) -> AsyncIterator[None]:
    """An app with `database` and `auth` but not `organizations`: its API keys are app-wide."""
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path}/no_orgs.db",
        app_key=SecretStr("autoincrement-tests-secret-key-at-least-32-bytes"),
    )
    app = Bast(features=["database", "auth"], settings=settings)
    engine = app.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        yield
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


async def test_a_revoked_app_wide_key_s_id_is_never_reused(database_without_organizations: None) -> None:
    assert "organization_id" not in ApiKey.__table__.c
    async with context(actor=SYSTEM, org=None):
        keys = []
        for name in ("a", "b"):
            _, prefix, secret_hash = new_api_key()
            key = ApiKey(name=name, prefix=prefix, secret_hash=secret_hash, role="agent")
            await key.save()
            keys.append(key)
        revoked_id = keys[1].id
        await keys[1].delete()
        _, prefix, secret_hash = new_api_key()
        newest = ApiKey(name="c", prefix=prefix, secret_hash=secret_hash, role="agent")
        await newest.save()
        assert newest.id != revoked_id
        with pytest.raises(Unauthenticated):
            await resolve_stored_api_key(revoked_id)


async def test_a_deleted_user_s_id_is_never_reused(database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        deleted = []
        for n in range(3):
            user = User(email=f"u{n}@example.com", password_hash=hash_password("pw"), name=f"U{n}")
            await user.save()
            deleted.append(user)
        ids = [user.id for user in deleted]
        for user in deleted:
            await user.force_delete()  # the rows are gone (a soft delete would keep them, and their ids)
        again = User(email="again@example.com", password_hash=hash_password("pw"), name="Again")
        await again.save()
        assert again.id > max(ids)
