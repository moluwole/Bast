"""`bast.append_only_lifted` (17tnw2bwru7): saved rows of an append-only table can be changed inside the block, on that
connection, and the triggers are back after it, whatever happened in it. On the test database (SQLite file, or
`TEST_DATABASE_URL`)."""

import logging
import os
from collections.abc import AsyncIterator, Callable, Iterator

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from bast import AppendOnly, append_only_lifted, field
from bast._context import context, system
from bast._dialects import MYSQL_FAMILY
from bast.database import Database
from bast.errors import ConfigurationError
from bast.models import registry
from bast.models.append_only import append_only_triggers
from bast.models.ddl import trigger_names
from bast.models.table_schema import statements
from tests.conftest import ALL_FEATURES

pytestmark = pytest.mark.filterwarnings("ignore:This declarative base already contains a class")

NAMES = {"alr_entries_bast_no_update", "alr_entries_bast_no_delete"}


@pytest.fixture
def models() -> Iterator[None]:
    with registry._registry_snapshot():  # pyright: ignore[reportPrivateUsage]

        class AlrEntry(AppendOnly):
            memo: str = field(max_length=20)

            class Meta:
                global_model = True

        registry.configure(features=frozenset(ALL_FEATURES))
        yield


@pytest.fixture
async def db(models: None, database: Database) -> AsyncIterator[Database]:
    async with context(actor=system("t"), org=None):
        await registry.models["AlrEntry"](memo="a").save()
    yield database


async def _in_transaction(db: Database, work: Callable[[sa.Connection], None]) -> None:
    async with db.engine.begin() as conn:
        await conn.run_sync(work)


async def _memos(db: Database) -> list[str]:
    async with db.engine.connect() as conn:
        return [str(row[0]) for row in await conn.execute(sa.text("SELECT memo FROM alr_entries ORDER BY id"))]


async def _assert_protected(db: Database) -> None:
    async with db.engine.connect() as conn:
        assert NAMES <= await conn.run_sync(lambda sync: trigger_names(sync, "alr_entries"))
    for statement in ("UPDATE alr_entries SET memo = 'raw'", "DELETE FROM alr_entries"):
        with pytest.raises(DBAPIError, match="alr_entries is append-only"):
            await _in_transaction(db, lambda conn, sql=statement: _execute(conn, sql))


def _execute(conn: sa.Connection, sql: str) -> None:
    conn.execute(sa.text(sql))


async def test_rows_can_be_changed_and_deleted_inside_the_block_only(db: Database) -> None:
    async with context(actor=system("t"), org=None):
        await registry.models["AlrEntry"](memo="wrong").save()

    def work(conn: sa.Connection) -> None:
        with append_only_lifted(conn, "alr_entries"):
            conn.execute(sa.text("UPDATE alr_entries SET memo = 'b' WHERE memo = 'a'"))
            conn.execute(sa.text("DELETE FROM alr_entries WHERE memo = 'wrong'"))

    await _in_transaction(db, work)
    assert await _memos(db) == ["b"]
    await _assert_protected(db)


async def test_an_error_in_the_block_undoes_it_and_is_raised(db: Database) -> None:
    def work(conn: sa.Connection) -> None:
        with append_only_lifted(conn, "alr_entries"):
            conn.execute(sa.text("UPDATE alr_entries SET memo = 'b'"))
            raise LookupError("stopped")

    with pytest.raises(LookupError, match="stopped"):
        await _in_transaction(db, work)
    assert await _memos(db) == ["a"]
    await _assert_protected(db)


async def test_an_error_the_caller_catches_before_committing_leaves_the_table_protected(db: Database) -> None:
    def work(conn: sa.Connection) -> None:
        try:
            with append_only_lifted(conn, "alr_entries"):
                conn.execute(sa.text("UPDATE alr_entries SET memo = 'b'"))
                conn.execute(sa.text("UPDATE no_such_table SET memo = 'b'"))
        except DBAPIError:
            pass

    await _in_transaction(db, work)
    assert await _memos(db) == ["a"]
    await _assert_protected(db)


async def test_a_rollback_after_the_block_leaves_the_table_protected(db: Database) -> None:
    def work(conn: sa.Connection) -> None:
        with append_only_lifted(conn, "alr_entries"):
            conn.execute(sa.text("UPDATE alr_entries SET memo = 'b'"))
        raise LookupError("later")

    with pytest.raises(LookupError):
        await _in_transaction(db, work)
    # MySQL and MariaDB commit when the triggers are put back.
    assert await _memos(db) == (["b"] if db.engine.dialect.name in MYSQL_FAMILY else ["a"])
    await _assert_protected(db)


async def test_one_missing_trigger_is_put_back_too(db: Database) -> None:
    def work(conn: sa.Connection) -> None:
        for statement in _drops(conn, "no_delete"):
            conn.exec_driver_sql(statement)
        with append_only_lifted(conn, "alr_entries"):
            conn.execute(sa.text("UPDATE alr_entries SET memo = 'b'"))

    await _in_transaction(db, work)
    assert await _memos(db) == ["b"]
    await _assert_protected(db)


def _drops(conn: sa.Connection, which: str) -> list[str]:
    name = conn.dialect.name
    if name == "postgresql":
        return [f"DROP TRIGGER alr_entries_bast_{which} ON alr_entries"]
    [trigger] = [t for t in append_only_triggers("alr_entries") if t.name.endswith(which)]
    return list(statements("test", trigger.drop, "drop")[name])


async def test_a_table_with_none_of_them_is_left_as_it_is_with_a_warning(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    def work(conn: sa.Connection) -> None:
        for which in ("no_update", "no_delete"):
            for statement in _drops(conn, which):
                conn.exec_driver_sql(statement)
        with caplog.at_level(logging.WARNING, logger="bast.models"), append_only_lifted(conn, "alr_entries"):
            conn.execute(sa.text("UPDATE alr_entries SET memo = 'b'"))

    await _in_transaction(db, work)
    assert "alr_entries has no append-only triggers" in caplog.text
    assert await _memos(db) == ["b"]
    async with db.engine.connect() as conn:
        assert not await conn.run_sync(lambda sync: trigger_names(sync, "alr_entries"))


async def test_a_failed_put_back_is_logged_with_the_way_out_and_the_first_error_is_raised(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    if db.engine.dialect.name not in MYSQL_FAMILY:
        pytest.skip("the other databases undo the drop with the block")

    def work(conn: sa.Connection) -> None:
        with append_only_lifted(conn, "alr_entries"):
            conn.connection.dbapi_connection.close()  # pyright: ignore[reportOptionalMemberAccess]
            raise LookupError("first")

    with caplog.at_level(logging.ERROR, logger="bast.models"), pytest.raises(LookupError, match="first"):
        async with db.engine.connect() as conn:
            await conn.run_sync(work)
    assert "alr_entries" in caplog.text and "migration:create" in caplog.text


async def test_a_role_with_insert_and_select_only_cannot_lift(db: Database) -> None:
    if db.engine.dialect.name != "postgresql":
        pytest.skip("roles are made on PostgreSQL here")
    role = f"alr_app_{os.getpid()}"
    async with db.engine.begin() as conn:
        await conn.execute(sa.text(f"CREATE ROLE {role} LOGIN PASSWORD 'alr'"))
        schema = (await conn.execute(sa.text("SELECT current_schema()"))).scalar_one()
        await conn.execute(sa.text(f'GRANT USAGE ON SCHEMA "{schema}" TO {role}'))
        await conn.execute(sa.text(f"GRANT INSERT, SELECT ON alr_entries TO {role}"))
    engine = create_async_engine(db.engine.url.set(username=role, password="alr"))
    try:

        def work(conn: sa.Connection) -> None:
            with append_only_lifted(conn, "alr_entries"):
                pytest.fail("the block ran")

        with pytest.raises(DBAPIError, match="must be owner"):
            async with engine.begin() as conn:
                await conn.run_sync(work)
    finally:
        await engine.dispose()
        async with db.engine.begin() as conn:
            await conn.execute(sa.text(f"DROP OWNED BY {role}"))
            await conn.execute(sa.text(f"DROP ROLE {role}"))
    await _assert_protected(db)


@pytest.mark.parametrize("then_fails", [False, True])
async def test_a_commit_in_the_block_is_refused_and_leaves_the_table_protected(db: Database, then_fails: bool) -> None:
    """It ends the transaction the triggers' drop was undone with, so they are put back at once."""

    def work(conn: sa.Connection) -> None:
        with append_only_lifted(conn, "alr_entries"):
            conn.execute(sa.text("UPDATE alr_entries SET memo = 'b'"))
            conn.commit()
            if then_fails:
                raise LookupError("stopped")

    expected = LookupError if then_fails else ConfigurationError
    with pytest.raises(expected, match="stopped" if then_fails else "commit"):
        await _in_transaction(db, work)
    assert await _memos(db) == ["b"]
    await _assert_protected(db)


async def test_a_commit_in_the_block_on_a_plain_connection_is_refused_too(db: Database) -> None:
    def work(conn: sa.Connection) -> None:
        with append_only_lifted(conn, "alr_entries"):
            conn.commit()
            conn.execute(sa.text("UPDATE alr_entries SET memo = 'b'"))

    with pytest.raises(ConfigurationError, match="commit"):
        async with db.engine.connect() as conn:
            await conn.run_sync(work)
    assert await _memos(db) == ["a"]
    await _assert_protected(db)
