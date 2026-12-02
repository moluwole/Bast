"""Async database engine and session factory."""

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from bast.errors import ConfigurationError


class Database:
    def __init__(self, url: str) -> None:
        self.url = url
        self.engine: AsyncEngine = create_async_engine(url)
        self._sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    def session(self) -> AsyncSession:
        return self._sessions()


_database: Database | None = None


def configure(url: str) -> Database:
    global _database
    _database = Database(url)
    return _database


def get_database() -> Database:
    if _database is None:
        raise ConfigurationError("Database is not configured; call bast.db.configure(url)")
    return _database


def reset() -> None:
    """Forget the configured database (used by tests)."""
    global _database
    _database = None
