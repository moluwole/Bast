"""`DATABASE_LOCK_TIMEOUT`: how long a statement may wait on a lock, set on every new connection (off by default).

Postgres `lock_timeout`, SQL Server `LOCK_TIMEOUT`, MySQL/MariaDB `innodb_lock_wait_timeout` (whole
seconds, rounded up), SQLite `busy_timeout`. The live test reads the value back on whatever
`TEST_DATABASE_URL` names (SQLite by default), after a rollback too (a Postgres SET inside a
transaction that rolls back would be undone).
"""

import os
from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy import text

from bast.database import engine as bast_engine
from bast.database.dialect import _lock_timeout_statements  # pyright: ignore[reportPrivateUsage]
from bast.database.engine import Database
from bast.errors import ConfigurationError
from bast.settings import MAX_LOCK_TIMEOUT, Settings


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
    assert _lock_timeout_statements(dialect, 2.5) == statements


def test_mysql_waits_at_least_a_second() -> None:
    assert _lock_timeout_statements("mysql", 0.2) == ["SET SESSION innodb_lock_wait_timeout = 1"]


def test_off_by_default_and_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    assert Settings().database_lock_timeout is None
    monkeypatch.setenv("DATABASE_LOCK_TIMEOUT", "4")
    assert Settings().database_lock_timeout == 4


@pytest.mark.parametrize("value", [0, -1, float("inf"), float("nan"), MAX_LOCK_TIMEOUT + 1])
def test_refused_values(value: float) -> None:
    """Positive, finite, and no longer than every supported database accepts (SQL Server's LOCK_TIMEOUT
    and Postgres' lock_timeout are 32-bit milliseconds)."""
    with pytest.raises(ConfigurationError, match=r"DATABASE_LOCK_TIMEOUT must be a finite number of seconds above 0 and at most 2147483"):
        Settings(database_lock_timeout=value)


def test_the_longest_accepted_value() -> None:
    assert Settings(database_lock_timeout=MAX_LOCK_TIMEOUT).database_lock_timeout == MAX_LOCK_TIMEOUT
    assert _lock_timeout_statements("mssql", MAX_LOCK_TIMEOUT) == [f"SET LOCK_TIMEOUT {MAX_LOCK_TIMEOUT * 1000}"]
    assert MAX_LOCK_TIMEOUT * 1000 <= 2**31 - 1


def test_milliseconds_are_rounded() -> None:
    assert _lock_timeout_statements("postgresql", 1.2344) == ["SET lock_timeout = 1234"]
    assert _lock_timeout_statements("sqlite", 0.0001) == ["PRAGMA busy_timeout = 1"]  # never 0: that is "no limit"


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
    database = Database(url, Settings(app_key=SecretStr("k" * 32), database_lock_timeout=2.5))
    name = database.engine.dialect.name
    try:
        for _ in range(2):  # the second time on the same pooled connection, after the first rolled back
            async with database.session() as session:
                value = (await session.execute(text(READ_BACK[name]))).scalar_one()
                await session.rollback()
            assert value == EXPECTED[name]
    finally:
        await database.engine.dispose()
