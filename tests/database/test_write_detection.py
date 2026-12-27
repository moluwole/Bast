"""Raw SQL write detection (17tnw2bpq0n): what counts as a write, and where it is noticed.

A read-only context (an action with `mutates = False`) cannot write through its session by any
route: the ORM, `session.execute`, the session's connection (`execute`, `exec_driver_sql`), a write
hidden in a `WITH`. Textual SQL is classified fail-safe: only what is recognisably a read is one."""

import os
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import Dialect, insert, select, text
from sqlalchemy.dialects import mssql, mysql, postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from bast._context import Context, context, open_context, system
from bast.actions import Action, spec_for
from bast.audit import AuditEntry
from bast.database import BastSession, Database
from bast.database.session import READ_ONLY_KEY
from bast.database._writes import _TSQL_STATEMENT_WORDS, is_write_sql  # pyright: ignore[reportPrivateUsage]
from bast.database.dialect import _locked, for_update  # pyright: ignore[reportPrivateUsage]
from bast.errors import ConfigurationError
from bast.pipeline import run_action
from tests.support.shop_models import Country

DIALECTS = ["postgresql", "mysql", "mariadb", "sqlite", "mssql", "oracle"]
"""Every database Bast supports, and one it does not know (read under every database's rules at once)."""

READS = [
    "SELECT 1",
    "  select * from t where id = 1",
    "with x as (select 1) select * from x",
    "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r WHERE n < 3) SELECT n FROM r",
    "SELECT 'insert into t values (1)' AS s",
    "SELECT 'it''s; delete' AS s",
    'SELECT "update", "delete" FROM t',
    "SELECT 1 -- delete from t",
    "SELECT /* drop table t */ 1",
    "SELECT replace(name, 'a', 'b'), copy, share, lock FROM t",
    "SELECT updated_at, deleted, inserted_by, into_x FROM t",
    "VALUES (1), (2)",
    "TABLE t",
    "SHOW transaction_read_only",
    "EXPLAIN SELECT * FROM t",
    "EXPLAIN QUERY PLAN SELECT * FROM t",
    "SAVEPOINT sa_savepoint_1",
    "RELEASE SAVEPOINT sa_savepoint_1",
    "ROLLBACK TO SAVEPOINT sa_savepoint_1",
    "SAVE TRANSACTION sa_savepoint_1",
    "ROLLBACK TRANSACTION sa_savepoint_1",
    "ROLLBACK TO sa_savepoint_1",
    "ROLLBACK WORK TO SAVEPOINT sa_savepoint_1",
    "RELEASE sa_savepoint_1",
    "(SELECT 1) UNION (SELECT 2)",
    "SELECT prénom FROM clients",
    "SELECT 1;",
    "SELECT 1; -- done",
]

WRITES = [
    "",
    "   ",
    "-- just a comment",
    ";",
    "INSERT INTO t VALUES (1)",
    "update t set a = 1",
    "DELETE FROM t",
    "MERGE INTO t USING s ON t.id = s.id WHEN MATCHED THEN DELETE",
    "REPLACE INTO t VALUES (1)",
    "CREATE TABLE t (id INTEGER)",
    "DROP TABLE t",
    "TRUNCATE t",
    "SET search_path = evil",
    "CALL p()",
    "EXEC sp_x",
    "COPY t FROM '/tmp/x'",
    "ATTACH DATABASE 'x.db' AS x",
    "VACUUM INTO 'x.db'",
    "WITH x AS (INSERT INTO t VALUES (1) RETURNING id) SELECT * FROM x",
    "with x as (update t set a = 1 returning id) select * from x",
    "WITH x AS (DELETE FROM t RETURNING *) SELECT count(*) FROM x",
    "WITH x AS (SELECT 1) INSERT INTO t SELECT * FROM x",
    "EXPLAIN ANALYZE DELETE FROM t",
    "SELECT * INTO t2 FROM t",
    "SELECT * FROM t FOR UPDATE",
    "SELECT * FROM t FOR NO KEY UPDATE",
    "SELECT * FROM t FOR SHARE",
    "SELECT * FROM t FOR KEY SHARE",
    "SELECT * FROM t LOCK IN SHARE MODE",
    "SELECT 'unterminated; DELETE FROM t",
    "SELECT /* unterminated DELETE FROM t",
    # A second statement, whatever it starts with:
    "SELECT 1; DELETE FROM t",
    "SELECT 1; EXEC sp_x",
    "SELECT 1; SET GLOBAL x = 1",
    "SELECT 1; COPY t FROM PROGRAM 'x'",
    "SELECT 1; CALL p()",
    "BEGIN; CALL p()",
    "ROLLBACK TO SAVEPOINT x; CALL p()",
    # Ending or starting the transaction itself: what follows would run outside it (and its READ ONLY).
    "COMMIT",
    "COMMIT WORK",
    "END",
    "ABORT",
    "ROLLBACK",
    "ROLLBACK TRANSACTION",
    "START TRANSACTION READ WRITE",
    "START TRANSACTION READ ONLY",
    "SET TRANSACTION READ WRITE",
    # Transaction control is a read only as itself, never as a block around other statements:
    "BEGIN EXEC sp_x END",
    "BEGIN TRY EXEC sp_x END TRY BEGIN CATCH END CATCH",
    "BEGIN CALL p() END",
    "END IF",
    "SAVEPOINT a b",
]

# (dialect, sql): reads under that database's own rules.
DIALECT_READS = [
    ("postgresql", "SELECT $$drop table t$$"),
    ("postgresql", "SELECT $q$ insert $q$ AS s"),
    ("postgresql", "SELECT E'\\'update' AS s"),
    ("postgresql", "SELECT 'C:\\' AS p FROM t"),
    ("postgresql", "SELECT data #>> '{a}' FROM t"),
    ("postgresql", "SELECT a[1], b[2] FROM t"),
    ("mysql", 'SELECT "update; delete" AS s'),
    ("mysql", "SELECT truncate(x, 2), insert('abc', 1, 1, 'x') FROM t"),
    ("mysql", "SELECT `insert` FROM t"),
    ("mysql", "SELECT 'it''s' AS s"),
    ("mssql", "SELECT a FROM t ORDER BY a OFFSET 1 ROWS FETCH NEXT 5 ROWS ONLY"),
    ("sqlite", "SELECT pragma FROM t"),
    ("sqlite", "EXPLAIN QUERY PLAN SELECT * FROM t"),
    ("mariadb", "SELECT 1 # delete from t"),
    ("mssql", "SELECT [drop] FROM t"),
    ("mssql", "SELECT CASE WHEN a = 1 THEN 'x' ELSE 'y' END FROM t"),
    ("postgresql", "SELECT 1 /**/ FROM t"),
    ("postgresql", "SELECT key, share FROM settings ORDER BY key, share"),
    ("postgresql", 'SELECT "SET_CONFIG" FROM t'),  # a column: quoted, case counts
    ("mssql", "SELECT [a]]b; delete] FROM t"),
    ("mssql", "SELECT 'C:\\' AS p FROM t"),
    # A lock hint's name that is not a hint, and hints that hold no lock to the end of the transaction:
    ("mssql", "SELECT 'WITH (UPDLOCK)' AS s FROM t"),
    ("mssql", "SELECT 1 FROM t -- WITH (UPDLOCK)"),
    ("mssql", "SELECT 1 /* WITH (XLOCK) */ FROM t"),
    ("mssql", 'SELECT [updlock], "holdlock", t.serializable FROM t'),
    ("mssql", "SELECT updlocked FROM t"),
    ("mssql", "SELECT a FROM t WITH (NOLOCK)"),
    ("mssql", "SELECT a FROM t WITH (ROWLOCK, READPAST, NOWAIT)"),
    ("mssql", "SELECT a FROM t WITH (TABLOCK)"),
    ("postgresql", "SELECT updlock, holdlock, serializable FROM t"),
    ("mysql", "SELECT updlock, holdlock, serializable FROM t"),
    ("sqlite", "SELECT updlock, holdlock, serializable FROM t"),
    ("sqlite", "SELECT [drop], `insert` FROM t"),
    ("sqlite", "PRAGMA table_info(t)"),
    ("sqlite", "PRAGMA main.table_info(t)"),
    ("sqlite", "PRAGMA user_version"),
    ("sqlite", "PRAGMA foreign_keys"),
    ("sqlite", "PRAGMA integrity_check(10)"),
    ("sqlite", "BEGIN"),
    ("sqlite", "BEGIN IMMEDIATE"),
    ("sqlite", "BEGIN DEFERRED TRANSACTION"),
    ("postgresql", "SELECT pg_advisory_xact_lock(1)"),
]

# (dialect, sql): writes under that database's own rules (text another database would hide is live here).
DIALECT_WRITES = [
    ("postgresql", "SELECT (ARRAY[1,2])[(WITH x AS (INSERT INTO t DEFAULT VALUES RETURNING 1) SELECT 1)]"),
    ("postgresql", "SELECT 1; DO $$ BEGIN DELETE FROM t; END $$"),
    ("postgresql", "SELECT `x; DELETE FROM t; SELECT ` FROM t"),
    ("postgresql", "BEGIN"),
    # Block comments nest on PostgreSQL and SQL Server: an inner `/*` is never taken at its word.
    ("postgresql", "SELECT 1 /* /* */ ' */ ; DELETE FROM t; --'"),
    ("mssql", "SELECT 1 /* /* */ ' */ DELETE FROM t --'"),
    ("oracle", "SELECT 1 /* /* */ ' */ DELETE FROM t --'"),
    # `/*/`: PostgreSQL reads a nested opener there (its `*` is not also the start of `*/`).
    ("postgresql", "SELECT 1 /* /*/ ' */ */ , set_config('default_transaction_read_only','on',false) --'"),
    ("mssql", "SELECT 1 /* /*/ ' */ */ DELETE FROM t --'"),
    ("oracle", "SELECT 1 /* /*/ ' */ */ DELETE FROM t --'"),
    # A quoted function name is the same function.
    ("postgresql", 'SELECT "set_config"(\'default_transaction_read_only\', \'on\', false)'),
    ("postgresql", 'SELECT pg_catalog."pg_advisory_lock"(1)'),
    ("postgresql", 'SELECT U&"set\\005fconfig"(\'x.y\', \'1\', false)'),
    ("oracle", 'SELECT "set_config"(\'x.y\', \'1\', false)'),
    # Built-ins that run SQL given as a string: the string is never read.
    ("postgresql", "SELECT query_to_xml('SELECT set_config(''x.y'',''1'',false)', true, false, '')"),
    ("postgresql", "SELECT * FROM ts_stat('SELECT to_tsvector(''x'')')"),
    ("postgresql", "SELECT pg_notify('channel', 'payload')"),
    ("postgresql", "SELECT set_config('app.org', '1', true)"),  # accepted: the third argument is not read
    # Session state that outlives the transaction (a pooled connection's next user gets it):
    ("postgresql", "SELECT set_config('default_transaction_read_only', 'on', false)"),
    ("postgresql", "SELECT pg_advisory_lock(1)"),
    ("postgresql", "SELECT pg_try_advisory_lock_shared(1)"),
    ("postgresql", "SELECT * FROM dblink('remote', 'DELETE FROM t') AS x(a int)"),
    ("mssql", "SELECT 1 END CONVERSATION @h"),
    ("mssql", "SELECT 1 MOVE CONVERSATION @h TO @g"),
    ("mysql", "SELECT 1 /*! ; DELETE FROM t */"),
    ("mariadb", "WITH x AS (SELECT 1) /*M!100000 DELETE FROM t */"),
    ("mysql", "WITH x AS (SELECT 1) #'\n DELETE FROM t #'"),
    ("postgresql", "SELECT 'x\\'; DELETE FROM t; -- '"),
    ("mysql", "SELECT 1--1; DELETE FROM t"),
    ("mysql", "SELECT 1 --\u00a0 FROM t FOR UPDATE"),
    # Read as a server with `NO_BACKSLASH_ESCAPES` / `ANSI_QUOTES` would, too (fail-safe: an inline
    # backslash-escaped literal with a write word in it is refused on MySQL):
    ("mysql", "WITH x AS (SELECT 1 WHERE 'a'='\\') DELETE FROM t WHERE 'x'=' OR 'y'=''"),
    ("mariadb", "SELECT 'it\\'s; delete' AS s"),
    ("mysql", "SELECT 'x\\'; DELETE FROM t; -- '"),
    ("mysql", "SELECT 1 AS $a$; DELETE FROM t; SELECT 1 AS $a$"),
    ("mysql", "SELECT [x; DELETE FROM t; ] FROM t"),
    ("mssql", "SELECT 1 EXEC sp_x"),
    ("mssql", "SELECT 1\nEXEC sp_x"),
    ("mssql", "SELECT 1 EXEC('DELETE t')"),
    ("mssql", "SELECT 1 DBCC CHECKDB"),
    ("mssql", "SELECT * FROM OPENQUERY(srv, 'DELETE FROM t')"),
    # A lock held to the end of the transaction, in each way SQL Server takes a hint:
    ("mssql", "SELECT a FROM t with (updlock, rowlock) WHERE a = 1"),
    ("mssql", "SELECT a FROM t (UPDLOCK)"),
    ("mssql", "SELECT a FROM t AS x WITH (INDEX(1), XLOCK)"),
    ("mssql", "SELECT a FROM t WITH (INDEX(1) UPDLOCK)"),
    ("mssql", "SELECT a FROM t WITH (TABLOCK, HOLDLOCK)"),
    ("mssql", "SELECT a FROM t WITH (TABLOCKX)"),
    ("mssql", "SELECT a FROM t WITH (REPEATABLEREAD)"),
    ("mssql", "SELECT a FROM t WITH (SERIALIZABLE)"),
    ("mssql", "WITH x AS (SELECT a FROM t WITH/**/(UPDLOCK)) SELECT a FROM x"),
    ("sqlite", "PRAGMA user_version = 3"),
    ("sqlite", "PRAGMA journal_mode(WAL)"),
    ("sqlite", "PRAGMA optimize"),
    ("sqlite", "PRAGMA incremental_vacuum"),
    ("sqlite", "PRAGMA wal_checkpoint"),
    ("sqlite", "PRAGMA main.wal_checkpoint(PASSIVE)"),
    ("sqlite", "EXPLAIN PRAGMA user_version = 1"),
    # A database Bast does not know: anything any of the four would run is looked at.
    ("oracle", "SELECT 'x\\'; DELETE FROM t; -- '"),
    ("oracle", "SELECT 1 AS $a$; DELETE FROM t; SELECT 1 AS $a$"),
]


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("sql", READS)
def test_a_read_is_a_read(sql: str, dialect: str) -> None:
    assert is_write_sql(sql, dialect) is False


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("sql", WRITES)
def test_anything_not_recognisably_a_read_is_a_write(sql: str, dialect: str) -> None:
    assert is_write_sql(sql, dialect) is True


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("sql", READS)
def test_any_statement_after_a_read_makes_it_a_write(sql: str, dialect: str) -> None:
    assert is_write_sql(sql + "\n; CALL p()", dialect) is True


@pytest.mark.parametrize(("dialect", "sql"), DIALECT_READS)
def test_a_read_under_its_own_databases_rules(dialect: str, sql: str) -> None:
    assert is_write_sql(sql, dialect) is False


@pytest.mark.parametrize(("dialect", "sql"), DIALECT_WRITES)
def test_a_write_under_its_own_databases_rules(dialect: str, sql: str) -> None:
    assert is_write_sql(sql, dialect) is True


@pytest.mark.parametrize("word", sorted(_TSQL_STATEMENT_WORDS))
def test_a_tsql_statement_needs_no_semicolon(word: str) -> None:
    assert is_write_sql(f"SELECT 1 {word} x", "mssql") is True


LOCK_FORMS = [(False, False, False), (True, False, False), (False, True, False), (False, False, True)]
LOCK_FORM_IDS = ["plain", "key_share", "nowait", "skip_locked"]


@pytest.mark.parametrize("dialect", [mssql.dialect(), postgresql.dialect(), mysql.dialect()], ids=lambda d: d.name)
@pytest.mark.parametrize(("key_share", "nowait", "skip_locked"), LOCK_FORMS, ids=LOCK_FORM_IDS)
def test_every_row_lock_bast_builds_is_a_write(dialect: Dialect, key_share: bool, nowait: bool, skip_locked: bool) -> None:
    table = Country.__table__  # pyright: ignore[reportAttributeAccessIssue]
    locked = _locked(select(Country).limit(1), table, key_share=key_share, nowait=nowait, skip_locked=skip_locked)
    assert is_write_sql(str(select(Country).limit(1).compile(dialect=dialect)), dialect.name) is False
    assert is_write_sql(str(locked.compile(dialect=dialect)), dialect.name) is True


def test_a_long_statement_is_classified_without_being_kept() -> None:
    long_read = "SELECT " + ", ".join(f"c{i}" for i in range(2000)) + " FROM t"
    assert is_write_sql(long_read, "postgresql") is False
    assert is_write_sql(long_read + "; DELETE FROM t", "postgresql") is True


# --- every route through a context's session is checked ------------------------------------------

READ_ONLY_MESSAGE = "This context is read-only"

POSTGRES = os.environ.get("TEST_DATABASE_URL", "").startswith("postgresql")
SQLITE = os.environ.get("TEST_DATABASE_URL", "sqlite").startswith("sqlite")


def _read_only() -> Any:
    return open_context(
        actor=system("reader"), org=None, via="internal", label="reader", defer_events=False, read_only=True, audit_writes=True
    )


@pytest.fixture
async def countries(database: Database) -> AsyncIterator[str]:
    """The countries table's name, with one row in it."""
    async with context(actor=system("seed"), org=None, label="seed"):
        await Country(name="Ghana", code="GH").save()
    yield Country.__table__.name  # pyright: ignore[reportAttributeAccessIssue]


async def _session_write_cte(session: AsyncSession, table: str) -> None:
    await session.execute(text(f"WITH x AS (INSERT INTO {table} (name, code) VALUES ('Togo', 'TG') RETURNING id) SELECT id FROM x"))


async def _connection_text(session: AsyncSession, table: str) -> None:
    conn = await session.connection()
    await conn.execute(text(f"INSERT INTO {table} (name, code) VALUES ('Togo', 'TG')"))


async def _connection_driver_sql(session: AsyncSession, table: str) -> None:
    conn = await session.connection()
    await conn.exec_driver_sql(f"DELETE FROM {table}")


async def _connection_core_insert(session: AsyncSession, table: str) -> None:
    conn = await session.connection()
    await conn.execute(insert(Country.__table__).values(name="Togo", code="TG"))  # pyright: ignore[reportAttributeAccessIssue]


async def _connection_core_cte(session: AsyncSession, table: str) -> None:
    countries = Country.__table__  # pyright: ignore[reportAttributeAccessIssue]
    added = insert(countries).values(name="Togo", code="TG").returning(countries.c.id).cte("added")
    conn = await session.connection()
    await conn.execute(select(added.c.id))


WRITE_ROUTES: dict[str, Callable[[AsyncSession, str], Awaitable[None]]] = {
    "session.execute of a write CTE": _session_write_cte,
    "connection.execute of text": _connection_text,
    "connection.exec_driver_sql": _connection_driver_sql,
    "connection.execute of a Core insert": _connection_core_insert,
    "connection.execute of a select from an insert CTE": _connection_core_cte,
}


@pytest.mark.parametrize("route", list(WRITE_ROUTES))
async def test_a_read_only_context_refuses_a_write_by_any_route(countries: str, route: str) -> None:
    opened: list[Context] = []
    with pytest.raises(ConfigurationError, match=READ_ONLY_MESSAGE):
        async with _read_only() as ctx:
            opened.append(ctx)
            await WRITE_ROUTES[route](ctx.session, countries)
    assert opened[0].write_refused
    async with context(actor=system("check"), org=None):
        assert [c.code for c in await Country.query().get()] == ["GH"]


async def test_a_read_only_context_still_reads_through_its_connection(countries: str) -> None:
    async with _read_only() as ctx:
        conn = await ctx.session.connection()
        assert (await conn.execute(text(f"SELECT code FROM {countries}"))).scalar_one() == "GH"
        assert (await conn.exec_driver_sql(f"SELECT count(*) FROM {countries}")).scalar_one() == 1
        async with ctx.session.begin_nested():  # a savepoint is not a write
            assert [c.code for c in await Country.query().get()] == ["GH"]
        assert not ctx.write_refused


class LockACountry(Action):
    """Lock every country, though it says it only reads."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context) -> None:
        await ctx.session.execute(for_update(select(Country), Country.__table__))  # pyright: ignore[reportAttributeAccessIssue]


@pytest.mark.skipif(SQLITE, reason="SQLite has no row locks: `for_update` adds nothing to the read")
async def test_a_read_only_action_cannot_lock_a_row(countries: str) -> None:
    with pytest.raises(ConfigurationError, match="read-only"):
        await run_action(spec_for(LockACountry), {}, actor=system("reader"), organization_id=None, via="internal")


@pytest.mark.parametrize(("key_share", "nowait", "skip_locked"), LOCK_FORMS, ids=LOCK_FORM_IDS)
async def test_a_context_that_locked_a_row_has_written(countries: str, key_share: bool, nowait: bool, skip_locked: bool) -> None:
    async with context(actor=system("plain"), org=None) as ctx:
        await Country.query().get()
        assert ctx.wrote is False
        await Country.query().for_update(key_share=key_share, nowait=nowait, skip_locked=skip_locked).get()
        assert ctx.wrote is True


async def test_a_write_through_the_connection_is_audited(countries: str) -> None:
    async with context(actor=system("raw"), org=None, label="raw") as ctx:
        conn = await ctx.session.connection()
        await conn.exec_driver_sql(f"UPDATE {countries} SET name = 'Gold Coast'")
    async with context(actor=system("check"), org=None):
        entries = await AuditEntry.query().get()
    assert [(e.action, e.outcome) for e in entries if e.action == "raw"] == [("raw", "succeeded")]


@pytest.mark.skipif(not POSTGRES, reason="a write inside WITH is PostgreSQL syntax")
async def test_a_write_cte_in_a_plain_context_is_audited(countries: str) -> None:
    async with context(actor=system("raw"), org=None, label="raw") as ctx:
        await _session_write_cte(ctx.session, countries)
    async with context(actor=system("check"), org=None):
        entries = await AuditEntry.query().get()
    assert [(e.action, e.outcome) for e in entries if e.action == "raw"] == [("raw", "succeeded")]


# --- PostgreSQL: the database itself refuses (a READ ONLY transaction) ---------------------------

postgres_only = pytest.mark.skipif(not POSTGRES, reason="PostgreSQL enforces READ ONLY transactions")


async def _transaction_read_only(session: AsyncSession) -> str:
    return (await session.execute(text("SHOW transaction_read_only"))).scalar_one()


@postgres_only
async def test_a_read_only_context_runs_a_read_only_transaction(countries: str) -> None:
    for _ in range(3):  # the flag never stays on a pooled connection
        async with _read_only() as ctx:
            assert await _transaction_read_only(ctx.session) == "on"
        async with context(actor=system("plain"), org=None) as ctx:
            assert await _transaction_read_only(ctx.session) == "off"


@postgres_only
async def test_a_function_that_writes_is_refused_by_the_database(countries: str) -> None:
    async with context(actor=system("seed"), org=None, label="seed") as ctx:
        await ctx.session.execute(text("CREATE SEQUENCE IF NOT EXISTS t_write_detection"))
    try:
        opened: list[Context] = []
        with pytest.raises(ConfigurationError, match=READ_ONLY_MESSAGE):
            async with _read_only() as ctx:
                opened.append(ctx)
                await ctx.session.execute(text("SELECT nextval('t_write_detection')"))
        assert opened[0].write_refused
    finally:
        async with context(actor=system("seed"), org=None, label="seed") as ctx:
            await ctx.session.execute(text("DROP SEQUENCE IF EXISTS t_write_detection"))


@postgres_only
async def test_a_read_only_context_inside_a_writing_transaction_is_made_read_only(countries: str) -> None:
    """A read-only context joining a transaction that began read-write (`SET TRANSACTION READ ONLY`)."""
    from bast.database import DatabaseSessions

    sessions = DatabaseSessions()
    async with sessions.request():
        async with open_context(
            actor=system("lookup"), org=None, via="internal", label="lookup", defer_events=False,
            read_only=True, audit_writes=False, join_request="continue",
        ) as lookup:
            assert await _transaction_read_only(lookup.session) == "off"  # a writing action could follow
        async with open_context(
            actor=system("reader"), org=None, via="internal", label="reader", defer_events=False,
            read_only=True, audit_writes=False, join_request="finish",
        ) as ctx:
            assert ctx.session is lookup.session  # the lookup's transaction, still open
            assert await _transaction_read_only(ctx.session) == "on"


async def test_no_execution_option_turns_the_check_off(countries: str) -> None:
    with pytest.raises(ConfigurationError, match=READ_ONLY_MESSAGE):
        async with _read_only() as ctx:
            conn = await ctx.session.connection()
            await conn.exec_driver_sql(f"DELETE FROM {countries}", execution_options={"bast_internal": True})


async def test_a_request_session_is_not_kept_once_it_is_closed(database: Database) -> None:
    """The connection -> session map holds neither: a pinned request session (bound to the very
    connection it is keyed by) is released with the request."""
    import gc

    from bast.database import DatabaseSessions
    from bast.database import session as session_module

    # The pool's connection is opened first, outside any context: a driver connection opened inside one
    # keeps a copy of the task's context variables (and so that context) for as long as it is pooled.
    async with database.engine.connect() as conn:
        await conn.exec_driver_sql("SELECT 1")
    sessions = DatabaseSessions()
    async with sessions.request():
        async with open_context(
            actor=system("reader"), org=None, via="internal", label="reader", defer_events=False,
            read_only=True, audit_writes=False, join_request="finish",
        ) as ctx:
            await ctx.session.execute(text("SELECT 1"))
    del ctx
    gc.collect()
    assert len(session_module._sessions) == 0  # pyright: ignore[reportPrivateUsage]


def _record_statements(database: Database) -> tuple[list[str], Callable[[], None]]:
    from sqlalchemy import event

    sent: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *_: Any) -> None:
        sent.append(statement)

    engine = database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    return sent, lambda: event.remove(engine, "before_cursor_execute", record)


@postgres_only
async def test_a_savepoint_in_a_read_only_context_sends_no_extra_statement(database: Database, countries: str) -> None:
    sent, stop = _record_statements(database)
    try:
        async with _read_only() as ctx:
            async with ctx.session.begin_nested():
                assert await _transaction_read_only(ctx.session) == "on"
    finally:
        stop()
    assert not [statement for statement in sent if "SET TRANSACTION" in statement.upper()]


@postgres_only
async def test_a_read_only_refusal_outside_a_read_only_context_is_left_alone(countries: str) -> None:
    """PostgreSQL's 25006 becomes Bast's refusal only for a read-only context's own transaction."""
    from sqlalchemy.exc import DBAPIError

    with pytest.raises(DBAPIError):
        async with context(actor=system("plain"), org=None) as ctx:
            await ctx.session.execute(text("SET TRANSACTION READ ONLY"))
            await ctx.session.execute(text(f"DELETE FROM {countries}"))


@postgres_only
async def test_an_apps_own_read_only_option_is_kept(database: Database, countries: str) -> None:
    """A connection Bast made read-only for one transaction, then used with the app's own
    `postgresql_readonly`, stays read-only for the app."""
    for _ in range(3):
        async with _read_only() as ctx:
            assert await _transaction_read_only(ctx.session) == "on"
        async with database.engine.connect() as conn:
            conn = await conn.execution_options(postgresql_readonly=True)
            assert (await conn.exec_driver_sql("SHOW transaction_read_only")).scalar_one() == "on"
    # On one connection: the app's option set, a read-only session's transaction on it, then the app's next.
    async with database.engine.connect() as conn:
        conn = await conn.execution_options(postgresql_readonly=True)
        session = AsyncSession(bind=conn, sync_session_class=BastSession)
        session.info[READ_ONLY_KEY] = True
        assert await _transaction_read_only(session) == "on"
        await session.commit()
        await session.close()
        async with conn.begin():
            assert (await conn.exec_driver_sql("SHOW transaction_read_only")).scalar_one() == "on"


@postgres_only
@pytest.mark.parametrize("escape", ["COMMIT", "ROLLBACK", "END", "START TRANSACTION READ WRITE"])
async def test_a_read_only_context_cannot_end_its_own_transaction(countries: str, escape: str) -> None:
    with pytest.raises(ConfigurationError, match=READ_ONLY_MESSAGE):
        async with _read_only() as ctx:
            conn = await ctx.session.connection()
            await conn.exec_driver_sql(escape)


async def test_a_long_expanded_in_list_is_read_by_its_compiled_shape(
    countries: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`IN` expanded at execution makes a new, long text per list size: the statement's compiled
    form (one per shape, short, cached) is what is read."""
    from bast.database import session as session_module

    seen: list[int] = []
    real = session_module.is_write_sql

    def spy(sql: str, dialect: str) -> bool:
        seen.append(len(sql))
        return real(sql, dialect)

    monkeypatch.setattr(session_module, "is_write_sql", spy)
    async with _read_only() as ctx:
        rows = (await ctx.session.execute(select(Country).where(Country.id.in_(range(1, 2001))))).scalars().all()
    assert [row.name for row in rows] == ["Ghana"]
    assert seen and max(seen) < 1000


@postgres_only
async def test_a_read_only_context_stays_read_only_after_a_mid_way_commit(countries: str) -> None:
    """`commit(ctx)` (chunked commits) ends one READ ONLY transaction; the next one is READ ONLY too,
    and nothing of it reaches the next context on the pool."""
    from bast.hooks import get_hooks

    provider = get_hooks().session
    assert provider is not None
    async with context(actor=system("seed"), org=None, label="seed") as ctx:
        await ctx.session.execute(text("CREATE SEQUENCE IF NOT EXISTS t_mid_way_commit"))
    try:
        with pytest.raises(ConfigurationError, match=READ_ONLY_MESSAGE):
            async with _read_only() as ctx:
                assert await _transaction_read_only(ctx.session) == "on"
                await provider.commit(ctx)
                await provider.commit(ctx)
                assert await _transaction_read_only(ctx.session) == "on"
                await ctx.session.execute(text("SELECT nextval('t_mid_way_commit')"))
        async with context(actor=system("plain"), org=None) as ctx:
            assert await _transaction_read_only(ctx.session) == "off"
    finally:
        async with context(actor=system("seed"), org=None, label="seed") as ctx:
            await ctx.session.execute(text("DROP SEQUENCE IF EXISTS t_mid_way_commit"))
