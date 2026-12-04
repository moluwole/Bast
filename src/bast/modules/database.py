"""The `database` feature: the async engine, every context's session, and record parameters."""

import logging
from typing import TYPE_CHECKING, Final, override

from bast.errors import ConfigurationError
from bast.hooks import Hooks
from bast.modules import Module
from bast.settings import Settings

if TYPE_CHECKING:
    from bast.app import Bast

logger = logging.getLogger("bast.database")

# The async driver a DATABASE_URL scheme names: (import name, install extra; None when no extra installs it).
DRIVERS: Final[dict[str, tuple[str, str | None]]] = {
    "postgresql+asyncpg": ("asyncpg", "postgres"),
    "sqlite+aiosqlite": ("aiosqlite", "sqlite"),
    "mysql+asyncmy": ("asyncmy", "mysql"),
    "mysql+aiomysql": ("aiomysql", None),  # Bast[mysql] installs asyncmy
    "mariadb+asyncmy": ("asyncmy", "mysql"),
    "mssql+aioodbc": ("aioodbc", "mssql"),
    "oracle+oracledb": ("oracledb", "oracle"),
}


UNBOUNDED_LOCK_WAITS: Final[dict[str, str]] = {"postgresql": "PostgreSQL", "mssql": "SQL Server"}
"""Databases whose lock waits never end by default: a start-up warning when `DATABASE_LOCK_TIMEOUT` is unset."""


class DatabaseModule(Module):
    @override
    def drivers(self, settings: Settings) -> tuple[tuple[str, str | None], ...]:
        if settings.database_url is None:
            return ()
        driver = DRIVERS.get(settings.database_url.split("://", 1)[0])
        return () if driver is None else (driver,)

    @override
    def check(self, settings: Settings) -> None:
        if settings.database_url is None:
            raise ConfigurationError(
                "DATABASE_URL is not set: the 'database' feature needs it (set it in the environment or .env)"
            )

    @override
    def install(self, app: "Bast", hooks: Hooks) -> None:
        from bast.database import DatabaseRecords, DatabaseSessions, configure

        url = app.settings.database_url
        assert url is not None  # check() refused a missing one
        app.database = configure(url, app.settings)  # connects on first use
        dialect = app.database.engine.dialect.name
        if dialect in UNBOUNDED_LOCK_WAITS and app.settings.database_lock_timeout is None:
            logger.warning(
                "DATABASE_LOCK_TIMEOUT is not set: on %s a statement waits for a lock with no limit, so a stuck "
                "transaction can hang requests. Set it (in seconds) to bound lock waits",
                UNBOUNDED_LOCK_WAITS[dialect],
            )
        hooks.session = DatabaseSessions()
        hooks.records = DatabaseRecords()


MODULE: Final = DatabaseModule(
    name="database",
    packages=(("sqlalchemy", "database"), ("alembic", "database")),
    imports=("bast.database", "bast.models"),
    driven_by="DATABASE_URL",
)
