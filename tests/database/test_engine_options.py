"""Connection options: pool settings for server databases, pre-ping, strict MySQL, URL-driven drivers.

The database-backed tests run on whatever `TEST_DATABASE_URL` names (SQLite by default) and skip
on databases they do not concern."""

from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from bast.database import Database, engine as engine_module
from bast.database.dialect import dialect_name
from bast.database.engine import engine_options
from bast.errors import ConfigurationError
from bast.settings import Settings

POOL_KEYS = {"pool_size", "max_overflow", "pool_recycle", "pool_pre_ping", "pool_timeout"}

SERVER_URLS = [
    "postgresql+asyncpg://u:p@h/db",
    "mysql+asyncmy://u:p@h/db",
    "mysql+aiomysql://u:p@h/db",
    "mariadb+asyncmy://u:p@h/db",
    "mssql+aioodbc://u:p@h/db?driver=ODBC+Driver+18+for+SQL+Server",
    "oracle+oracledb://u:p@h/?service_name=x",
]


def test_pool_settings_have_the_agreed_defaults() -> None:
    settings = Settings()
    assert settings.database_pool_size == 5
    assert settings.database_max_overflow == 10
    assert settings.database_pool_recycle == 1800
    assert settings.database_pool_pre_ping is True


@pytest.mark.parametrize("url", SERVER_URLS)
def test_pool_options_applied_to_server_databases(url: str) -> None:
    settings = Settings(
        database_pool_size=7, database_max_overflow=3, database_pool_recycle=60, database_pool_pre_ping=False
    )
    options = engine_options(make_url(url), settings)
    assert options["pool_size"] == 7
    assert options["max_overflow"] == 3
    assert options["pool_recycle"] == 60
    assert options["pool_pre_ping"] is False


def test_pool_options_reach_the_engine_pool() -> None:
    settings = Settings(database_pool_size=7, database_max_overflow=3, database_pool_pre_ping=True)
    database = Database("postgresql+asyncpg://u:p@127.0.0.1:1/db", settings)
    pool: Any = database.engine.pool
    assert pool.size() == 7
    assert pool._max_overflow == 3  # pyright: ignore[reportUnknownMemberType]
    assert pool._pre_ping is True  # pyright: ignore[reportUnknownMemberType]


@pytest.mark.parametrize("url", ["sqlite+aiosqlite://", "sqlite+aiosqlite:///some.db"])
def test_sqlite_keeps_its_pool(url: str) -> None:
    options = engine_options(make_url(url), Settings(database_pool_size=7))
    assert not POOL_KEYS & options.keys()
    Database(url, Settings(database_pool_size=7))  # builds: SQLite's pool takes no size options


@pytest.mark.parametrize(
    "url", ["mysql+asyncmy://u@h/db", "mysql+aiomysql://u@h/db", "mariadb+asyncmy://u@h/db", "postgresql+asyncpg://u@h/db"]
)
def test_options_never_set_init_command(url: str) -> None:
    """Strict mode is a connect listener, so a URL's own `init_command` is never overridden."""
    assert "connect_args" not in engine_options(make_url(url), Settings())


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("database_pool_size", 0),
        ("database_max_overflow", -1),
        ("database_pool_recycle", -2),
    ],
)
def test_pool_settings_refuse_nonsense(field: str, value: int) -> None:
    options: dict[str, Any] = {field: value}
    with pytest.raises(ConfigurationError, match=field.upper()):
        Settings(**options)


def test_pool_settings_accept_the_edges() -> None:
    settings = Settings(database_pool_size=1, database_max_overflow=0, database_pool_recycle=-1)
    assert (settings.database_pool_size, settings.database_max_overflow, settings.database_pool_recycle) == (1, 0, -1)


async def test_urls_own_init_command_and_strict_mode_both_apply(database: Database) -> None:
    if dialect_name(database.engine) not in ("mysql", "mariadb"):
        pytest.skip("MySQL/MariaDB only")
    own = "SET time_zone = '+01:00', SESSION sql_mode = ''"  # a user's command, even one emptying the mode
    url = make_url(database.url).update_query_dict({"init_command": own}).render_as_string(hide_password=False)
    engine = Database(url, Settings()).engine
    try:
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT @@SESSION.time_zone")) == "+01:00"
            assert await conn.scalar(text("SELECT @@SESSION.sql_mode")) == "STRICT_ALL_TABLES"
    finally:
        await engine.dispose()


async def test_mysql_session_is_strict(database: Database) -> None:
    async with database.engine.connect() as conn:
        if dialect_name(conn) not in ("mysql", "mariadb"):
            pytest.skip("strict sql_mode is MySQL/MariaDB only")
        session_modes = set((await conn.scalar(text("SELECT @@SESSION.sql_mode")) or "").split(","))
        server_modes = set((await conn.scalar(text("SELECT @@GLOBAL.sql_mode")) or "").split(",")) - {""}
        assert "STRICT_ALL_TABLES" in session_modes
        assert server_modes <= session_modes  # appended, not replaced
        await conn.execute(text("CREATE TEMPORARY TABLE strict_probe (v VARCHAR(3))"))
        with pytest.raises(DBAPIError, match="too long"):
            await conn.execute(text("INSERT INTO strict_probe (v) VALUES ('abcdef')"))


async def test_dropped_connection_is_replaced(database: Database) -> None:
    dialect = dialect_name(database.engine)
    if dialect not in ("postgresql", "mysql", "mariadb", "mssql"):
        pytest.skip("needs a server database")
    # The server's id of the session (to kill it), and one of the connection (to tell a new one
    # apart): the same on Postgres and MySQL; SQL Server reuses session ids at once, not connection ids.
    pid_sql = {"postgresql": "SELECT pg_backend_pid()", "mssql": "SELECT @@SPID"}.get(dialect, "SELECT CONNECTION_ID()")
    identity_sql = (
        "SELECT CONVERT(varchar(36), connection_id) FROM sys.dm_exec_connections WHERE session_id = @@SPID"
        if dialect == "mssql"
        else pid_sql
    )
    async with database.session() as session:
        pid = (await session.execute(text(pid_sql))).scalar_one()
        identity = (await session.execute(text(identity_sql))).scalar_one()
    # Autocommit: SQL Server refuses KILL inside a transaction.
    admin = create_async_engine(database.url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as conn:
            if dialect == "postgresql":
                await conn.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
            else:
                await conn.execute(text(f"KILL {int(pid)}"))
    finally:
        await admin.dispose()
    async with database.session() as session:  # the pooled connection is dead; pre-ping replaces it
        assert (await session.execute(text("SELECT 1"))).scalar_one() == 1
        assert (await session.execute(text(identity_sql))).scalar_one() != identity


def test_aioodbc_gets_a_thread_for_every_pooled_connection() -> None:
    """QA H1: on the shared default executor a burst queued on one row lock starved the lock holder."""
    from bast.database.engine import ODBC_THREADS_MARGIN, odbc_threads

    options = engine_options(make_url("mssql+aioodbc://u:p@h/db"), Settings(database_pool_size=3, database_max_overflow=7))
    assert options["connect_args"]["async_creator_fn"].__self__.limit == 3 + 7 + ODBC_THREADS_MARGIN
    assert odbc_threads({}).limit == 5 + 10 + ODBC_THREADS_MARGIN  # an engine made without options
    assert odbc_threads({"max_overflow": -1}).limit is None  # a pool without a limit
    assert "connect_args" not in engine_options(make_url("postgresql+asyncpg://u:p@h/db"), Settings())


def test_create_engine_runs_sql_server_calls_on_threads_of_their_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """The way the migrations and an app's own engines are made, not only `engine_options`."""
    made: list[dict[str, Any]] = []

    def note(url: Any, **options: Any) -> None:
        made.append(options["connect_args"])

    monkeypatch.setattr(engine_module, "create_async_engine", note)

    async def own(**options: Any) -> None: ...

    url = "mssql+aioodbc://u:p@h/db"
    engine_module.create_engine(url, pool_size=2, max_overflow=1, pool_timeout=7)
    threads = made[0]["async_creator_fn"].__self__
    assert (threads.limit, threads.wait) == (2 + 1 + engine_module.ODBC_THREADS_MARGIN, 7)
    engine_module.create_engine(url, connect_args={"async_creator_fn": own})
    assert made[1] == {"async_creator_fn": own}
    engine_module.create_engine(url, connect_args={"async_creator_fn": own, "executor": None})  # its own to choose
    assert made[2] == {"async_creator_fn": own, "executor": None}


def test_create_engine_refuses_a_thread_pool_for_sql_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """At once, not at the first connection."""
    monkeypatch.setattr(engine_module, "create_async_engine", lambda *_, **__: pytest.fail("made an engine"))  # pyright: ignore
    with pytest.raises(ConfigurationError, match="each SQL Server connection on a thread of its own"):
        engine_module.create_engine("mssql+aioodbc://u:p@h/db", connect_args={"executor": None, "timeout": 5})
