"""Async database engine and session factory."""

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from bast.errors import ConfigurationError


class BastSession(Session):
    """The session class behind every Bast session; tenancy checks listen on its flushes."""


class Database:
    """The app's database: one async SQLAlchemy engine for `url`, and the sessions made from it."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.engine: AsyncEngine = create_async_engine(url)
        self._sessions = async_sessionmaker(
            self.engine, expire_on_commit=False, sync_session_class=BastSession
        )

    def session(self, bind: AsyncConnection | None = None) -> AsyncSession:
        """A new session; bound to `bind` (one connection kept across its transactions) if given."""
        return self._sessions() if bind is None else self._sessions(bind=bind)


_database: Database | None = None


def configure(url: str) -> Database:
    """Set up the database at `url` (an async SQLAlchemy URL) and return it.

    The `database` feature calls this from `DATABASE_URL` when the app is built.
    """
    global _database
    _database = Database(url)
    return _database


def get_database() -> Database:
    """The configured database; `ConfigurationError` if `configure()` has not been called."""
    if _database is None:
        raise ConfigurationError("Database is not configured; call bast.database.configure(url)")
    return _database


def reset() -> None:
    """Forget the configured database (used by tests)."""
    global _database
    _database = None
