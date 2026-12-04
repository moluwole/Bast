"""SQL Server must run with read committed snapshot isolation (RCSI); Bast refuses it otherwise.

Without RCSI a read waits on another transaction's uncommitted write: a request whose actor lookup
reads a row its own action has changed waits on itself forever. The check runs once per engine, on
its first connection, so every process (web app with or without lifespan, worker, scheduler, CLI)
is refused before it runs anything. No other database runs the query. The live test needs SQL
Server (`TEST_DATABASE_URL`); the rest use a fake driver connection.
"""

import asyncio
import logging
import os
import warnings
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import event, make_url, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from bast.database import engine as bast_engine
from bast.database.dialect import _RCSI_QUERY, _require_server_settings  # pyright: ignore[reportPrivateUsage]
from bast.database.engine import Database
from bast.errors import ConfigurationError
from bast.settings import Settings

ENABLE = "ALTER DATABASE [{name}] SET READ_COMMITTED_SNAPSHOT ON WITH ROLLBACK IMMEDIATE"


class FakeCursor:
    def __init__(self, conn: "FakeDriverConnection") -> None:
        self.conn = conn

    def execute(self, statement: str) -> None:
        self.conn.queries.append(statement)

    def fetchone(self) -> tuple[Any, ...] | None:
        return self.conn.row

    def close(self) -> None:
        pass


class FakeDriverConnection:
    """The part of a DBAPI connection the check uses: one cursor, one query, one row."""

    def __init__(self, row: tuple[Any, ...] | None = None) -> None:
        self.row = row
        self.queries: list[str] = []

    def cursor(self) -> FakeCursor:
        return FakeCursor(self)


def test_rcsi_off_is_refused_with_the_command_that_turns_it_on() -> None:
    conn = FakeDriverConnection((0, "appdb"))
    with pytest.raises(ConfigurationError) as refused:
        _require_server_settings("mssql", conn)
    message = str(refused.value)
    assert "READ_COMMITTED_SNAPSHOT" in message
    assert ENABLE.format(name="appdb") in message
    assert conn.queries == [_RCSI_QUERY]


def test_rcsi_on_passes() -> None:
    conn = FakeDriverConnection((1, "appdb"))
    _require_server_settings("mssql", conn)
    assert conn.queries == [_RCSI_QUERY]


def test_database_name_is_quoted_in_the_command() -> None:
    with pytest.raises(ConfigurationError) as refused:
        _require_server_settings("mssql", FakeDriverConnection((0, "odd]name")))
    assert ENABLE.format(name="odd]]name") in str(refused.value)


@pytest.mark.parametrize("dialect", ["postgresql", "mysql", "mariadb", "sqlite", "oracle"])
def test_other_databases_run_no_query(dialect: str) -> None:
    conn = FakeDriverConnection((0, "x"))
    _require_server_settings(dialect, conn)
    assert conn.queries == []


@pytest.mark.parametrize(
    ("url", "listens"),
    [
        ("mssql+aioodbc://u:p@h/db?driver=ODBC+Driver+18+for+SQL+Server", True),
        ("postgresql+asyncpg://u:p@h/db", False),
        ("mysql+asyncmy://u:p@h/db", False),
        ("sqlite+aiosqlite://", False),
    ],
)
def test_only_sql_server_engines_check_on_first_connect(url: str, listens: bool) -> None:
    if url.startswith("mssql"):
        try:
            import pyodbc  # noqa: F401  # pyright: ignore[reportUnusedImport]
        except ImportError:
            pytest.skip("the SQL Server driver needs the system ODBC library")
    database = Database(url, Settings(app_key=SecretStr("k" * 32)))
    assert event.contains(database.engine.sync_engine, "first_connect", bast_engine._check_server_settings) is listens  # pyright: ignore[reportPrivateUsage]


async def test_first_connect_refusal_reaches_the_caller(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The ConfigurationError raised in the listener is what `connect()` raises (not wrapped)."""
    database = Database(f"sqlite+aiosqlite:///{tmp_path}/x.db", Settings(app_key=SecretStr("k" * 32)))

    def refuse(dbapi_connection: Any, record: Any) -> None:
        raise ConfigurationError("READ_COMMITTED_SNAPSHOT is off (test)")

    event.listen(database.engine.sync_engine, "first_connect", refuse)
    try:
        with pytest.raises(ConfigurationError, match="READ_COMMITTED_SNAPSHOT"):
            async with database.engine.connect():
                pass
    finally:
        await database.engine.dispose()


@pytest.mark.skipif(
    make_url(os.environ.get("TEST_DATABASE_URL") or "sqlite://").get_backend_name() != "mssql",
    reason="needs SQL Server",
)
async def test_live_sql_server_without_rcsi_is_refused_and_with_it_starts() -> None:
    """A throwaway database, created with RCSI off (SQL Server's default), then turned on."""
    url = make_url(os.environ["TEST_DATABASE_URL"])
    name = f"bast_rcsi_{uuid4().hex[:8]}"
    admin = create_async_engine(url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    settings = Settings(app_key=SecretStr("k" * 32))
    try:
        async with admin.connect() as conn:
            await conn.execute(text(f"CREATE DATABASE [{name}]"))
        database = Database(url.set(database=name).render_as_string(hide_password=False), settings)
        try:
            with pytest.raises(ConfigurationError, match="READ_COMMITTED_SNAPSHOT"):
                await database.check_server()  # what the app, the worker and the scheduler run at start-up
            with pytest.raises(ConfigurationError) as refused:
                async with database.session() as session:
                    await session.execute(text("SELECT 1"))
            assert ENABLE.format(name=name) in str(refused.value)
            # The refused connection was closed, not leaked: SQLAlchemy closes a connection whose connect
            # event failed. SQL Server may list a closing session for a moment (CI saw one), so wait for it.
            assert await _no_user_sessions_on(admin, name) == [], "a connection to the refused database is still open"
            async with admin.connect() as conn:
                await conn.execute(text(ENABLE.format(name=name)))
            async with database.session() as session:  # the check runs again: the first connect failed
                assert (await session.execute(text("SELECT 1"))).scalar_one() == 1
        finally:
            await database.engine.dispose()
    finally:
        await _drop_database(admin, name)
        await admin.dispose()


async def _user_sessions_on(admin: AsyncEngine, name: str) -> list[tuple[object, ...]]:
    async with admin.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT session_id, program_name, status FROM sys.dm_exec_sessions "
                "WHERE database_id = DB_ID(:name) AND is_user_process = 1"
            ),
            {"name": name},
        )
        return [tuple(row) for row in rows]


async def _no_user_sessions_on(admin: AsyncEngine, name: str, wait: float = 5.0) -> list[tuple[object, ...]]:
    """The user sessions still on database `name` once they are gone, or after `wait` seconds (then the
    caller's assertion fails, listing them)."""
    loop = asyncio.get_running_loop()
    end = loop.time() + wait
    while (sessions := await _user_sessions_on(admin, name)) and loop.time() < end:
        await asyncio.sleep(0.1)
    return sessions


async def _drop_database(admin: AsyncEngine, name: str) -> None:
    """Drop the throwaway database even if a session is still on it; a failure only warns (the test's own
    outcome stands, and a leftover `bast_rcsi_*` database harms nothing)."""
    try:
        async with admin.connect() as conn:
            await conn.execute(
                text(
                    f"IF DB_ID('{name}') IS NOT NULL BEGIN "
                    f"ALTER DATABASE [{name}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; DROP DATABASE [{name}] END"
                )
            )
    except Exception as exc:  # pragma: no cover - teardown only
        warnings.warn(f"could not drop the throwaway database {name}: {exc}", stacklevel=1)


async def test_the_app_worker_and_scheduler_stop_at_start_up_when_the_check_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None, caplog: pytest.LogCaptureFixture
) -> None:
    """QA H5: the server-settings check (RCSI off) stops the process before it serves anything, with its
    message, instead of failing every request with a 500. `panther run` through the app's lifespan; the
    worker and the scheduler through the command wrapper they share."""
    import click

    from bast import Bast, cli

    app = Bast(
        features=("database",),
        settings=Settings(database_url=f"sqlite+aiosqlite:///{tmp_path}/x.db", app_key=SecretStr("k" * 32)),
    )
    checked: list[bool] = []

    async def refuse(self: Database) -> None:
        checked.append(True)
        raise ConfigurationError("READ_COMMITTED_SNAPSHOT is off (test): ALTER DATABASE ...")

    monkeypatch.setattr(Database, "check_server", refuse)
    with pytest.raises(ConfigurationError, match="READ_COMMITTED_SNAPSHOT"):  # the ASGI server reports it
        async with app._lifespan(app._starlette):  # pyright: ignore[reportPrivateUsage]
            pytest.fail("the app started")

    async def work() -> None:
        pytest.fail("the worker started")

    with pytest.raises(click.ClickException, match="READ_COMMITTED_SNAPSHOT"):
        await cli._closing(app, work())  # pyright: ignore[reportPrivateUsage]
    assert checked == [True, True]


async def test_check_server_connects_only_where_a_first_connect_check_exists(tmp_path: Path) -> None:
    database = Database(f"sqlite+aiosqlite:///{tmp_path}/x.db", Settings(app_key=SecretStr("k" * 32)))
    connected: list[bool] = []
    event.listen(database.engine.sync_engine, "connect", lambda *args: connected.append(True))  # pyright: ignore[reportUnknownLambdaType]
    try:
        await database.check_server()
    finally:
        await database.engine.dispose()
    assert connected == []


async def test_an_unreachable_sql_server_does_not_stop_start_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Cody N-3: only a refusal (ConfigurationError: RCSI off, TLS) stops start-up. A database that cannot
    be reached behaves as on every other database: the process starts, and requests fail until it is back."""
    from sqlalchemy.exc import OperationalError

    database = Database(f"sqlite+aiosqlite:///{tmp_path}/x.db", Settings(app_key=SecretStr("k" * 32)))
    monkeypatch.setattr(type(database.engine.dialect), "name", "mssql")

    def unreachable(*args: Any, **kwargs: Any) -> Any:
        raise OperationalError("connect", {}, Exception("08001", "TCP Provider: Error code 0x2749"))

    monkeypatch.setattr(type(database.engine), "connect", unreachable)
    with caplog.at_level(logging.WARNING, logger="bast.database"):
        await database.check_server()  # no exception
    assert any("could not connect" in r.getMessage().lower() for r in caplog.records)


async def test_the_worker_closes_its_work_and_names_no_redis_on_a_database_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    import click

    from bast import Bast, cli

    app = Bast(
        features=("database",),
        settings=Settings(database_url=f"sqlite+aiosqlite:///{tmp_path}/x.db", app_key=SecretStr("k" * 32)),
    )

    async def refuse(self: Database) -> None:
        raise ConfigurationError("READ_COMMITTED_SNAPSHOT is off (test)")

    monkeypatch.setattr(Database, "check_server", refuse)

    async def work() -> None:
        pytest.fail("the worker started")

    pending = work()
    with pytest.raises(click.ClickException) as refused:
        await cli._closing(app, pending)  # pyright: ignore[reportPrivateUsage]
    assert "Redis" not in refused.value.message
    assert pending.cr_frame is None  # closed, never awaited: no "coroutine was never awaited" warning
    failure = cli._queue_failure(  # pyright: ignore[reportPrivateUsage]
        __import__("sqlalchemy.exc", fromlist=["OperationalError"]).OperationalError("x", {}, Exception("boom")),
        "app:app",
        "The worker stopped",
    )
    assert "Redis" not in failure.message and "database" in failure.message


def test_panther_run_stops_with_one_clean_line_when_the_server_check_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    """QA: `panther run` printed a lifespan traceback (two for TLS); it now checks before serving, as the
    worker and scheduler do, and prints the refusal as one error line."""
    from click.testing import CliRunner

    from bast import cli

    (tmp_path / "rcsiapp.py").write_text(
        "from pydantic import SecretStr\nfrom bast import Bast, Settings\n"
        f"app = Bast(features=('database',), settings=Settings(database_url='sqlite+aiosqlite:///{tmp_path}/x.db', "
        "app_key=SecretStr('k' * 32)))\n"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))

    async def refuse(self: Database) -> None:
        raise ConfigurationError("READ_COMMITTED_SNAPSHOT is off (test)")

    served: list[bool] = []

    class FakeGranian:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def serve(self) -> None:
            served.append(True)

    monkeypatch.setattr(Database, "check_server", refuse)
    monkeypatch.setattr(cli, "Granian", FakeGranian)
    cli._apps.clear()  # pyright: ignore[reportPrivateUsage]
    try:
        result = CliRunner().invoke(cli.main, ["--app", "rcsiapp:app", "run"])
    finally:
        cli._apps.clear()  # pyright: ignore[reportPrivateUsage]
    assert result.exit_code == 1, result.output
    assert served == []
    assert result.output.strip() == "Error: READ_COMMITTED_SNAPSHOT is off (test)"
    assert "Traceback" not in result.output


def test_a_bare_os_error_names_both_urls() -> None:
    """Cody minor 5: an OSError can come from the database or from Redis."""
    from sqlalchemy.exc import OperationalError

    from bast import cli

    failure = cli._queue_failure(ConnectionRefusedError("refused"), "app:app", "The worker stopped")  # pyright: ignore[reportPrivateUsage]
    assert "database or Redis URL" in failure.message
    failure = cli._queue_failure(OperationalError("x", {}, Exception("boom")), "app:app", "The worker stopped")  # pyright: ignore[reportPrivateUsage]
    assert "the database URL" in failure.message and "Redis" not in failure.message
