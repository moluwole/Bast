"""`DB_LOCK_TIMEOUT`: how long a statement may wait on a lock, set on every new connection (off by default).

Postgres `lock_timeout`, SQL Server `LOCK_TIMEOUT`, MySQL/MariaDB `innodb_lock_wait_timeout` (whole
seconds, rounded up), SQLite `busy_timeout`. The live test reads the value back on whatever
`TEST_DATABASE_URL` names (SQLite by default), after a rollback too (a Postgres SET inside a
transaction that rolls back would be undone).
"""

import os
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy import text

from bast.database import engine as bast_engine
from bast.database.dialect import lock_timeout_statements
from bast.database.engine import Database
from bast.settings import Settings


@pytest.mark.parametrize(
    ("dialect", "statements"),
    [
        ("postgresql", ["SET lock_timeout = 2500"]),
        ("mssql", ["SET LOCK_TIMEOUT 2500"]),
        ("mysql", ["SET SESSION innodb_lock_wait_timeout = 3"]),
        ("mariadb", ["SET SESSION innodb_lock_wait_timeout = 3"]),
        ("sqlite", ["PRAGMA busy_timeout = 2500"]),
        ("oracle", []),
    ],
)
def test_statements_per_dialect(dialect: str, statements: list[str]) -> None:
    assert lock_timeout_statements(dialect, 2.5) == statements


def test_mysql_waits_at_least_a_second() -> None:
    assert lock_timeout_statements("mysql", 0.2) == ["SET SESSION innodb_lock_wait_timeout = 1"]


def test_off_by_default_and_positive() -> None:
    assert Settings().db_lock_timeout is None
    assert Settings(db_lock_timeout="4").db_lock_timeout == 4  # pyright: ignore[reportArgumentType]
    with pytest.raises(ValidationError):
        Settings(db_lock_timeout=0)


def test_no_listener_when_off(tmp_path: Path) -> None:
    database = Database(f"sqlite+aiosqlite:///{tmp_path}/x.db", Settings(app_key=SecretStr("k" * 32)))
    listeners = list(database.engine.sync_engine.pool.dispatch.connect)
    assert not any(isinstance(listener, bast_engine._LockTimeout) for listener in listeners)  # pyright: ignore[reportPrivateUsage]


READ_BACK = {
    "postgresql": "SHOW lock_timeout",
    "mssql": "SELECT @@LOCK_TIMEOUT",
    "mysql": "SELECT @@SESSION.innodb_lock_wait_timeout",
    "mariadb": "SELECT @@SESSION.innodb_lock_wait_timeout",
    "sqlite": "PRAGMA busy_timeout",
}
EXPECTED = {"postgresql": "2500ms", "mssql": 2500, "mysql": 3, "mariadb": 3, "sqlite": 2500}


async def test_every_connection_gets_the_timeout(tmp_path: Path) -> None:
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/lock.db"
    database = Database(url, Settings(app_key=SecretStr("k" * 32), db_lock_timeout=2.5))
    name = database.engine.dialect.name
    try:
        for _ in range(2):  # the second time on the same pooled connection, after the first rolled back
            async with database.session() as session:
                value = (await session.execute(text(READ_BACK[name]))).scalar_one()
                await session.rollback()
            assert value == EXPECTED[name]
    finally:
        await database.engine.dispose()
