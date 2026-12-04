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

from bast.database import Database
from bast.database.dialect import dialect_name
from bast.database.engine import engine_options
from bast.settings import Settings

POOL_KEYS = {"pool_size", "max_overflow", "pool_recycle", "pool_pre_ping"}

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


@pytest.mark.parametrize("url", ["mysql+asyncmy://u@h/db", "mysql+aiomysql://u@h/db", "mariadb+asyncmy://u@h/db"])
def test_mysql_family_connects_with_strict_sql_mode(url: str) -> None:
    init = engine_options(make_url(url), Settings())["connect_args"]["init_command"]
    assert "STRICT_ALL_TABLES" in init
    assert "@@SESSION.sql_mode" in init  # the server's other modes are kept, not replaced


@pytest.mark.parametrize("url", ["postgresql+asyncpg://u@h/db", "sqlite+aiosqlite://", "mssql+aioodbc://u@h/db"])
def test_other_databases_get_no_sql_mode(url: str) -> None:
    assert "connect_args" not in engine_options(make_url(url), Settings())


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
    if dialect not in ("postgresql", "mysql", "mariadb"):
        pytest.skip("needs a server database")
    pid_sql = "SELECT pg_backend_pid()" if dialect == "postgresql" else "SELECT CONNECTION_ID()"
    async with database.session() as session:
        pid = (await session.execute(text(pid_sql))).scalar_one()
    admin = create_async_engine(database.url, poolclass=NullPool)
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
        assert (await session.execute(text(pid_sql))).scalar_one() != pid
