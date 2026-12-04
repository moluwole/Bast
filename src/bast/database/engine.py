"""Async database engine and session factory."""

from typing import Any, Final

from sqlalchemy import event
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from bast._dialects import MYSQL_FAMILY
from bast.database.dialect import lock_timeout_statements, require_server_settings
from bast.errors import ConfigurationError
from bast.settings import Settings, get_settings

STRICT_SQL_MODE: Final = (
    "SET SESSION sql_mode = CONCAT_WS(',', NULLIF(@@SESSION.sql_mode, ''), 'STRICT_ALL_TABLES')"
)
"""Run by a `connect` listener on every new MySQL/MariaDB connection: the server's own modes stay, strictness is appended,
so an overlong value is refused instead of silently truncated."""


def engine_options(url: URL, settings: Settings) -> dict[str, Any]:
    """The `create_async_engine` options for `url`: pool sizing and pre-ping for server databases
    (SQLite keeps its own pool). MySQL/MariaDB strictness is a `connect` listener on the engine (`Database`)."""
    backend = url.get_backend_name()
    if backend == "sqlite":
        return {}
    options: dict[str, Any] = {
        "pool_size": settings.database_pool_size,
        "max_overflow": settings.database_max_overflow,
        "pool_recycle": settings.database_pool_recycle,
        "pool_pre_ping": settings.database_pool_pre_ping,
    }
    return options


def _set_strict_sql_mode(dbapi_connection: Any, _record: Any) -> None:
    """`connect` listener: runs on every new MySQL/MariaDB DBAPI connection, after any `init_command` of the URL."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute(STRICT_SQL_MODE)
    finally:
        cursor.close()


def _check_server_settings(dbapi_connection: Any, _record: Any) -> None:
    """`first_connect` listener (SQL Server only): ConfigurationError when RCSI is off."""
    require_server_settings("mssql", dbapi_connection)


class _LockTimeout:
    """`connect` listener (`DATABASE_LOCK_TIMEOUT` set): bounds lock waits on every new connection, and commits,
    so a rollback cannot undo it (a Postgres SET is transactional)."""

    def __init__(self, statements: list[str]) -> None:
        self.statements = statements

    def __call__(self, dbapi_connection: Any, _record: Any) -> None:
        cursor = dbapi_connection.cursor()
        try:
            for statement in self.statements:
                cursor.execute(statement)
        finally:
            cursor.close()
        dbapi_connection.commit()


class BastSession(Session):
    """The session class behind every Bast session; tenancy checks listen on its flushes."""


class Database:
    def __init__(self, url: str, settings: Settings | None = None) -> None:
        self.url = url
        options = engine_options(make_url(url), settings or get_settings())
        self.engine: AsyncEngine = create_async_engine(url, **options)
        if self.engine.dialect.name in MYSQL_FAMILY:
            event.listen(self.engine.sync_engine, "connect", _set_strict_sql_mode)
        timeout = (settings or get_settings()).database_lock_timeout
        if timeout is not None:
            statements = lock_timeout_statements(self.engine.dialect.name, timeout)
            event.listen(self.engine.sync_engine, "connect", _LockTimeout(statements))
        if self.engine.dialect.name == "mssql":
            # Once per engine, on its first connection (again if that fails): every process that uses
            # the database (web app, worker, scheduler, CLI) is refused before it runs anything.
            event.listen(self.engine.sync_engine, "first_connect", _check_server_settings)
        self._sessions = async_sessionmaker(
            self.engine, expire_on_commit=False, sync_session_class=BastSession
        )

    def session(self, bind: AsyncConnection | None = None) -> AsyncSession:
        """A new session; bound to `bind` (one connection kept across its transactions) if given."""
        return self._sessions() if bind is None else self._sessions(bind=bind)


_database: Database | None = None


def configure(url: str, settings: Settings | None = None) -> Database:
    global _database
    _database = Database(url, settings)
    return _database


def get_database() -> Database:
    if _database is None:
        raise ConfigurationError("Database is not configured; call bast.database.configure(url)")
    return _database


def reset() -> None:
    """Forget the configured database (used by tests)."""
    global _database
    _database = None
