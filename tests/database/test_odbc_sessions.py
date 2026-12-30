"""What Bast's sessions do with a SQL Server connection that was given up (17tnw2bwgre). Needs no server: SQLAlchemy's own
SQL Server dialect and pool run over the stand-ins of `test_odbc_calls`."""

import asyncio
import sys
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator
from contextlib import AbstractAsyncContextManager
from dataclasses import replace
from functools import partial
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.dialects.mssql.base import MSDialect

from bast._context import Context, RequestJoin, current_context, open_context, system
from bast.database import engine as bast_db, odbc
from bast.database.session import DatabaseSessions, write_session
from bast.hooks import get_hooks, install
from bast.settings import Settings
from tests.database import test_odbc_calls as calls
from tests.database.test_odbc_calls import Connection, Odbc, until

SYSTEM = system("test-odbc-sessions")
_NAMES = (
    "Warning InterfaceError DataError DatabaseError IntegrityError InternalError NotSupportedError SQL_DRIVER_NAME NUMBER "
    "STRING DATETIME BINARY Binary BinaryNull SQL_VARCHAR SQL_WVARCHAR SQL_DECIMAL"
).split()


class Driver(Odbc):
    """The names SQLAlchemy reads from pyodbc, too."""

    version = "5.3.0"
    paramstyle = "qmark"

    def __getattr__(self, name: str) -> Any:
        if name in _NAMES:
            return type(name, (Exception,), {})
        raise AttributeError(name)


class Cursor:
    """aioodbc's cursor, as far as SQLAlchemy meets it: every statement gives one row."""

    rowcount = 1

    def __init__(self, connection: "Aioodbc") -> None:
        self.connection, self.impl = connection, None
        self.description: Any = None

    async def __aenter__(self) -> "Cursor":
        self.impl = await self.connection.execute(self.connection._conn.cursor)
        return self

    async def execute(self, sql: str, *_: Any) -> None:
        await self.connection.execute(self.impl.execute, sql)  # pyright: ignore[reportOptionalMemberAccess]
        self.description = [("one", int, None, None, None, None, None)]

    async def fetchall(self) -> list[tuple[int]]:
        return [(1,)]

    async def close(self) -> None:
        await self.connection.execute(self.impl.close)  # pyright: ignore[reportOptionalMemberAccess]


class Aioodbc(Connection):
    def cursor(self) -> Cursor:
        return Cursor(self)

    async def rollback(self) -> None:
        await self.execute(self._conn.rollback)

    def add_output_converter(self, *args: Any) -> None:
        self.execute(self._conn.add_output_converter, *args)


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[Driver]:
    server = Driver()

    async def connect(*, executor: Any, dsn: str = "", **_: Any) -> Connection:
        return Aioodbc(executor, await asyncio.get_running_loop().run_in_executor(executor, partial(server.connect, dsn)))

    monkeypatch.setitem(sys.modules, "pyodbc", server)
    monkeypatch.setitem(sys.modules, "aioodbc", SimpleNamespace(connect=connect))
    monkeypatch.setattr(MSDialect, "initialize", lambda *_: None)
    monkeypatch.setattr(bast_db, "_check_server_settings", lambda *_: None)
    yield server
    server.release.set()


@pytest.fixture(params=[True, False], ids=["checked", "unchecked"])
async def database(request: pytest.FixtureRequest, server: Driver) -> AsyncIterator[bast_db.Database]:
    """One connection, so that a place that is not given back shows at once; with and without the pool's own check."""
    settings = Settings(
        app_key=SecretStr("k" * 32), database_pool_size=1, database_max_overflow=0, database_pool_timeout=1,
        database_pool_pre_ping=request.param,
    )  # fmt: skip
    before = get_hooks()
    install(replace(before, session=DatabaseSessions(), features=frozenset({"database"}), audit=None))
    yield bast_db.configure("mssql+aioodbc://u:p@h/db?driver=x", settings)
    server.release.set()
    await bast_db.get_database().engine.dispose()
    bast_db.reset()
    install(before)
    await until(lambda: not calls.names())


async def cut_off_in_a_close(server: Driver, execute: Callable[..., Coroutine[Any, Any, Any]] | None = None) -> None:
    """The app cuts off its own statement, just while the driver closes the cursor: SQLAlchemy takes the connection for
    healthy after that."""
    execute = execute or current_context().session.execute
    await execute(text("select 1"))  # the connection is made and set up
    server.started.clear()
    server.release.clear()
    server.hanging = {"cursor.close"}
    task = asyncio.create_task(execute(text("select 1")))
    await until(server.started.is_set)
    server.hanging = set()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def given_up(server: Driver, number: int = 0) -> bool:
    return server.connections[number].closed


def commits(server: Driver) -> int:
    """Those of the app: Bast commits once as it sets up a connection."""
    return server.calls.count("commit") - server.calls.count("SET LOCK_TIMEOUT 10000")


def opened(bound: float | None = None, join: RequestJoin | None = None) -> AbstractAsyncContextManager[Context]:
    return open_context(
        actor=SYSTEM, org=None, via="internal", label="test", defer_events=False, read_only=False, audit_writes=False,
        statement_timeout=bound, join_request=join,
    )  # fmt: skip


async def works(database: bast_db.Database) -> None:
    """The pool has its place back, and the next caller is served."""
    assert database.engine.pool.checkedout() == 0  # pyright: ignore[reportAttributeAccessIssue]
    async with opened():
        assert (await current_context().session.execute(text("select 1"))).scalar_one() == 1


@pytest.mark.parametrize("bound", [None, 30.0], ids=["no limit", "a statement limit"])
@pytest.mark.parametrize("ended", [True, False], ids=["closed meanwhile", "still running"])
async def test_a_commit_after_the_connection_was_given_up_says_so(
    server: Driver, database: bast_db.Database, monkeypatch: pytest.MonkeyPatch, bound: float | None, ended: bool
) -> None:
    monkeypatch.setattr(odbc, "STOP_GRACE", 0.05)
    with pytest.raises(Exception, match="given up"):
        async with opened(bound):
            await current_context().session.execute(text("insert"))
            await cut_off_in_a_close(server)
            await asyncio.sleep(0.1)  # past the limit
            if ended:
                server.release.set()
                await until(lambda: given_up(server))
    assert commits(server) == 0
    await works(database)


@pytest.mark.parametrize("ended", [True, False], ids=["closed meanwhile", "still running"])
@pytest.mark.parametrize(
    ("in_request", "bound"), [(True, None), (False, None), (False, 30.0)], ids=["in a request", "alone", "a statement limit"]
)
async def test_an_error_after_the_connection_was_given_up_stays_the_error(
    server: Driver,
    database: bast_db.Database,
    monkeypatch: pytest.MonkeyPatch,
    bound: float | None,
    ended: bool,
    in_request: bool,
) -> None:
    """And what follows in the same request (the audit entry, a follow-up) has a connection that works."""
    monkeypatch.setattr(odbc, "STOP_GRACE", 0.05)
    sink: Any = object()  # an audit log: the request then keeps one connection for the entry too
    install(replace(get_hooks(), audit=sink))

    async def refused() -> None:
        with pytest.raises(LookupError, match="refused"):
            async with opened(bound, "finish" if in_request else None):
                await cut_off_in_a_close(server)
                await asyncio.sleep(0.1)  # past the limit
                if ended:
                    server.release.set()
                    await until(lambda: given_up(server))
                raise LookupError("refused")
        async with write_session() as session:
            assert (await session.execute(text("insert the entry"))).scalar_one() == 1
            await session.commit()

    if in_request:
        async with DatabaseSessions().request():
            await refused()
    else:
        await refused()
    assert commits(server) == 1 and server.overlaps == []
    await works(database)


async def test_a_follow_up_in_a_request_runs_while_the_cancelled_call_ends(server: Driver, database: bast_db.Database) -> None:
    """Nothing hangs past a limit here: the follow-up does not wait, so it takes another connection."""

    class Refused(Exception):
        follow_ups = (object(),)

    sink: Any = object()
    install(replace(get_hooks(), audit=sink))
    async with DatabaseSessions().request():
        with pytest.raises(Refused):
            async with opened(join="finish"):
                await cut_off_in_a_close(server)
                raise Refused
        assert not given_up(server)
        async with opened(join="follow_up"):
            await current_context().session.execute(text("sign out everywhere"))
    assert commits(server) == 1 and "sign out everywhere" in server.calls
    server.release.set()
    await until(lambda: given_up(server))
    await works(database)


@pytest.mark.parametrize("failures", [1, 2])
async def test_a_connection_of_the_app_that_could_not_be_replaced_still_commits_later(
    server: Driver, database: bast_db.Database, monkeypatch: pytest.MonkeyPatch, failures: int
) -> None:
    """SQLAlchemy must not be left in the middle of a begin: each later commit would then do nothing, without a word."""
    monkeypatch.setattr(odbc, "STOP_GRACE", 0.05)
    async with database.engine.connect() as connection:
        await cut_off_in_a_close(server, connection.execute)
        await asyncio.sleep(0.1)  # past the limit
        await connection.rollback()
        connect = server.connect
        server.connect = lambda dsn, **_: (_ for _ in ()).throw(Odbc.OperationalError("08001", "unreachable"))
        for _ in range(failures):
            with pytest.raises(DBAPIError, match="unreachable"):
                await connection.begin()
        server.connect = connect
        await connection.execute(text("insert"))
        await connection.commit()
    assert commits(server) == 1


async def test_a_connection_the_app_discarded_that_could_not_be_replaced_still_commits_later(
    server: Driver, database: bast_db.Database
) -> None:
    async with database.engine.connect() as connection:
        await connection.invalidate()
        connect = server.connect
        server.connect = lambda dsn, **_: (_ for _ in ()).throw(Odbc.OperationalError("08001", "unreachable"))
        with pytest.raises(DBAPIError, match="unreachable"):
            await connection.begin()
        server.connect = connect
        await connection.execute(text("insert"))
        await connection.commit()
    assert commits(server) == 1


async def drop_in_a_close(server: Driver, connection: Aioodbc) -> None:
    """The driver reports a dropped connection, aioodbc closes it, and the app's cancel lands in that close."""
    server.started.clear()
    server.release.clear()
    server.hanging = {"close"}
    task = asyncio.create_task(connection.close())
    await until(server.started.is_set)
    server.hanging = set()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def driver_connection() -> Aioodbc:
    raw = await (await current_context().session.connection()).get_raw_connection()
    connection: Any = raw.driver_connection
    return connection


@pytest.mark.parametrize("ended", [True, False], ids=["closed meanwhile", "still closing"])
@pytest.mark.parametrize("bound", [None, 30.0], ids=["no limit", "a statement limit"])
async def test_a_commit_on_a_connection_whose_close_was_cancelled_says_so(
    server: Driver, database: bast_db.Database, bound: float | None, ended: bool
) -> None:
    with pytest.raises(DBAPIError):
        async with opened(bound):
            await current_context().session.execute(text("insert"))
            await drop_in_a_close(server, await driver_connection())
            if ended:
                server.release.set()
                await until(lambda: given_up(server))
    assert commits(server) == 0
    server.release.set()
    await works(database)


@pytest.mark.parametrize("in_request", [True, False], ids=["in a request", "alone"])
async def test_an_error_on_a_connection_whose_close_was_cancelled_stays_the_error(
    server: Driver, database: bast_db.Database, monkeypatch: pytest.MonkeyPatch, in_request: bool
) -> None:
    """At once: nothing waits for the close."""
    monkeypatch.setattr(odbc, "STOP_GRACE", 60)
    sink: Any = object()
    install(replace(get_hooks(), audit=sink))

    async def refused() -> None:
        with pytest.raises(LookupError, match="refused"):
            async with opened(None if in_request else 30.0, "finish" if in_request else None):
                await current_context().session.execute(text("select 1"))
                await drop_in_a_close(server, await driver_connection())
                raise LookupError("refused")
        async with write_session() as session:
            await session.execute(text("insert the entry"))
            await session.commit()

    if in_request:
        async with DatabaseSessions().request():
            await refused()
    else:
        await refused()
    assert commits(server) == 1
    server.release.set()
    await works(database)
