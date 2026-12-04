"""Async database engine and session factory."""

from typing import Any, Final

from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from bast.errors import ConfigurationError
from bast.settings import Settings, get_settings

MYSQL_FAMILY: Final = frozenset({"mysql", "mariadb"})

STRICT_SQL_MODE: Final = (
    "SET SESSION sql_mode = CONCAT_WS(',', NULLIF(@@SESSION.sql_mode, ''), 'STRICT_ALL_TABLES')"
)
"""Run on every new MySQL/MariaDB connection: the server's own modes stay, strictness is appended,
so an overlong value is refused instead of silently truncated."""


def engine_options(url: URL, settings: Settings) -> dict[str, Any]:
    """The `create_async_engine` options for `url`: pool sizing and pre-ping for server databases
    (SQLite keeps its own pool), and a strict `sql_mode` for every new MySQL/MariaDB connection."""
    backend = url.get_backend_name()
    if backend == "sqlite":
        return {}
    options: dict[str, Any] = {
        "pool_size": settings.database_pool_size,
        "max_overflow": settings.database_max_overflow,
        "pool_recycle": settings.database_pool_recycle,
        "pool_pre_ping": settings.database_pool_pre_ping,
    }
    if backend in MYSQL_FAMILY:
        options["connect_args"] = {"init_command": STRICT_SQL_MODE}
    return options


class BastSession(Session):
    """The session class behind every Bast session; tenancy checks listen on its flushes."""


class Database:
    def __init__(self, url: str, settings: Settings | None = None) -> None:
        self.url = url
        options = engine_options(make_url(url), settings or get_settings())
        self.engine: AsyncEngine = create_async_engine(url, **options)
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
