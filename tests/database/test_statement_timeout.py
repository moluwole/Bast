"""`open_context(statement_timeout=...)`: the database stops any one statement of that context past the bound, on
the dialects that can (the read-only contexts GraphQL subscription delivery opens ask for it, so a timed-out event
does not leave its statement holding a slot and a pool connection). PostgreSQL: `SET LOCAL statement_timeout`.
MySQL: the `MAX_EXECUTION_TIME` hint on each SELECT. MariaDB: `SET STATEMENT max_statement_time ... FOR` each
statement. SQL Server: the ODBC query timeout, whole seconds rounded up. SQLite: none (it runs in-process).

The live tests run on whatever `TEST_DATABASE_URL` names (SQLite by default)."""

import asyncio
import time
from typing import Any, cast

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from bast._context import current_context, open_context, system
from bast.database import Database
from bast.database.session import is_statement_timeout
from bast.database.dialect import (  # pyright: ignore[reportPrivateUsage]
    _bounded_statement,  # pyright: ignore[reportPrivateUsage]
    _odbc_timeout,  # pyright: ignore[reportPrivateUsage]
    _statement_timeout_sql,  # pyright: ignore[reportPrivateUsage]
)
from tests.support.stall import stall

TIMEOUT = 0.5
SLACK = 4.0
"""How far past its bound a stopped statement may end (SQL Server rounds up to whole seconds; a loaded host)."""


def timed(seconds: float | None = TIMEOUT) -> object:
    return open_context(
        # Not read-only: SQL Server counts WAITFOR a write. The bound does not depend on it.
        actor=system("t"), org=None, via="websocket", label="t", defer_events=True, read_only=False,
        audit_writes=False, statement_timeout=seconds,
    )


async def _run(sql: str) -> object:
    result = await current_context().session.execute(text(sql))
    returns_rows: bool = getattr(result, "returns_rows")  # untyped on Result
    return result.scalar() if returns_rows else None  # SQL Server's WAITFOR returns none


async def test_a_stalled_statement_is_stopped_near_the_bound(database: Database) -> None:
    sql = stall(database.engine.dialect, 30)
    if sql is None:
        pytest.skip("SQLite has no statement timeout (documented)")
    started = time.monotonic()
    try:
        async with timed():  # pyright: ignore[reportGeneralTypeIssues]
            # The test fails, not hangs, without the bound.
            await asyncio.wait_for(_run(sql), 20)
    except DBAPIError as refused:  # the database's own refusal: PostgreSQL 57014, MySQL 3024, MariaDB 1969, SQL Server HYT00
        assert is_statement_timeout(refused.orig), refused  # told apart (`translate_error`: Busy)
    except TimeoutError:
        pytest.fail("the stalled statement was not stopped")
    else:  # MySQL's SLEEP() alone answers 1 when interrupted, rather than an error
        assert database.engine.dialect.name in ("mysql", "mariadb")
    assert time.monotonic() - started < TIMEOUT + SLACK


async def test_the_bound_does_not_outlive_its_context(database: Database) -> None:
    """The next context on the same pooled connection, which asks for none, is not bounded."""
    dialect = database.engine.dialect
    short, long = stall(dialect, 30), stall(dialect, TIMEOUT + 1.5)
    if short is None or long is None:
        pytest.skip("SQLite has no statement timeout (documented)")
    for _ in range(2):
        try:
            async with timed():  # pyright: ignore[reportGeneralTypeIssues]
                await asyncio.wait_for(_run(short), 20)
        except DBAPIError:
            pass
        async with timed(None):  # pyright: ignore[reportGeneralTypeIssues]
            await _run(long)  # past the earlier bound: answers
    pool: Any = database.engine.sync_engine.pool
    assert pool.checkedout() == 0


async def test_a_quick_statement_in_a_timed_context_answers(database: Database) -> None:
    async with timed():  # pyright: ignore[reportGeneralTypeIssues]
        assert await _run("SELECT 1") == 1
        assert await _run("SELECT 2") == 2  # every statement of the context, not only its first


@pytest.mark.parametrize(
    ("dialect", "seconds", "expected"),
    [
        ("postgresql", 5.5, "SET LOCAL statement_timeout = 5500"),
        ("postgresql", 0.0001, "SET LOCAL statement_timeout = 1"),  # never 0: that is "no limit"
        ("mysql", 5.5, None),
        ("mssql", 5.5, None),
        ("sqlite", 5.5, None),
    ],
)
def test_the_statement_postgres_runs_at_begin(dialect: str, seconds: float, expected: str | None) -> None:
    assert _statement_timeout_sql(dialect, seconds) == expected


@pytest.mark.parametrize(
    ("statement", "mariadb", "expected"),
    [
        ("SELECT a FROM t", False, "SELECT /*+ MAX_EXECUTION_TIME(5500) */ a FROM t"),
        ("  select a FROM t", False, "SELECT /*+ MAX_EXECUTION_TIME(5500) */ a FROM t"),
        ("SELECT a FROM t", True, "SET STATEMENT max_statement_time=5.5 FOR SELECT a FROM t"),
        ("SAVEPOINT sa_1", False, "SAVEPOINT sa_1"),  # only a SELECT is bounded: all a read-only context reads
        ("SAVEPOINT sa_1", True, "SAVEPOINT sa_1"),
        ("SELECTED", False, "SELECTED"),
        # MySQL takes the hint only in the top-level SELECT: a CTE or a parenthesised query goes unbounded.
        ("WITH x AS (SELECT 1) SELECT * FROM x", False, "WITH x AS (SELECT 1) SELECT * FROM x"),
        (
            "WITH x AS (SELECT 1) SELECT * FROM x", True,
            "SET STATEMENT max_statement_time=5.5 FOR WITH x AS (SELECT 1) SELECT * FROM x",
        ),
        ("(SELECT 1) UNION (SELECT 2)", True, "SET STATEMENT max_statement_time=5.5 FOR (SELECT 1) UNION (SELECT 2)"),
    ],
)
def test_how_mysql_and_mariadb_bound_a_statement(statement: str, mariadb: bool, expected: str) -> None:
    assert _bounded_statement(statement, mariadb, 5.5) == expected


def test_sql_server_counts_whole_seconds_rounded_up() -> None:
    assert [_odbc_timeout(seconds) for seconds in (0.1, 1.0, 5.5)] == [1, 1, 6]


async def test_a_context_joining_the_request_cannot_bound_its_statements(database: Database) -> None:
    """Its transaction began before it: PostgreSQL and SQL Server could not bound it, MySQL would."""
    from bast.errors import ConfigurationError

    with pytest.raises(ConfigurationError, match="cannot bound its statements"):
        async with open_context(
            actor=system("t"), org=None, via="internal", label="t", defer_events=True, read_only=True,
            audit_writes=False, join_request="continue", statement_timeout=TIMEOUT,
        ):
            pass


def test_the_pyodbc_connection_is_found_under_both_adapters() -> None:
    from types import ModuleType

    from bast.database.session import _odbc_connection  # pyright: ignore[reportPrivateUsage]

    fake = ModuleType("pyodbc")
    exec("class Connection:\n    timeout = 0\n", fake.__dict__)
    driver = fake.Connection()

    class Aioodbc:
        _conn = driver

    class Adapter:
        _connection = Aioodbc()

    assert _odbc_connection(Adapter()) is driver
    assert _odbc_connection(driver) is driver
    assert _odbc_connection(object()) is None  # unknown: left unbounded, never an error


@pytest.mark.parametrize(
    ("args", "pgcode", "expected"),
    [((3024, "x"), None, True), ((1969, "x"), None, True), (("HYT00", "x"), None, True), ((), "57014", True),
     ((1205, "x"), None, False), ((), "55P03", False)],
)
def test_a_statement_timeout_is_told_apart(args: tuple[object, ...], pgcode: str | None, expected: bool) -> None:
    error = Exception(*args)
    error.pgcode = pgcode  # pyright: ignore[reportAttributeAccessIssue]
    assert is_statement_timeout(error) is expected


@pytest.mark.parametrize(
    "sql",
    [
        "SET LOCAL statement_timeout = 0; SELECT 1",  # a second statement after Bast's own text
        "SET LOCAL statement_timeout = 0 -- x",
        "SET LOCAL statement_timeout = '0'",
        "SET LOCAL statement_timeout = 0",  # Bast's own form, but sent by the app: lifts the bound
    ],
)
async def test_only_bast_s_own_bound_statement_skips_the_write_check(database: Database, sql: str) -> None:
    """In a read-only context every SET is refused as a write, but the one Bast sends itself when the context's
    transaction begins: an app statement that merely starts like it is refused too."""
    from bast.errors import ConfigurationError

    with pytest.raises(ConfigurationError, match="read-only"):
        async with open_context(
            actor=system("t"), org=None, via="websocket", label="t", defer_events=True, read_only=True,
            audit_writes=False,
        ):
            await _run(sql)


def test_the_exemption_matches_exactly_what_postgres_is_sent() -> None:
    from bast.database.dialect import _STATEMENT_TIMEOUT_SQL  # pyright: ignore[reportPrivateUsage]

    sent = _statement_timeout_sql("postgresql", 5.5)
    assert sent is not None and _STATEMENT_TIMEOUT_SQL.fullmatch(sent)
    assert not _STATEMENT_TIMEOUT_SQL.fullmatch(sent + "; SELECT 1")


def test_translate_error_answers_a_stopped_statement_busy() -> None:
    """In every context (a request's action too): a statement the database stopped at a time limit is retryable."""
    from sqlalchemy.exc import OperationalError

    from bast.database.session import DatabaseSessions
    from bast.errors import Busy

    stopped = Exception(3024, "Query execution was interrupted, maximum statement execution time exceeded")
    translated = DatabaseSessions.translate_error(cast(Any, None), OperationalError("SELECT 1", {}, stopped))
    assert isinstance(translated, Busy)
    other = Exception(1146, "Table doesn't exist")
    assert DatabaseSessions.translate_error(cast(Any, None), OperationalError("SELECT 1", {}, other)) is None
