"""`cancel_safely`'s guards for a write cut off between two driver calls with no await between them (17tnw2btr75,
Quinn r4 L1).

A buffered driver can return one statement's rows and go straight on to the next statement, or to the commit,
without the task ever yielding: the cancel's cleanup only gets to run once that next call has begun. The guard
at the next statement (`before_cursor_execute`) and at the commit (`before_commit`) stop the write there, its
connection invalidated, before anything else is sent. The SQLAlchemy events are stood in for by calling their
listeners as SQLAlchemy would, in order, so the gap with no await is exact."""

import asyncio
import os
from pathlib import Path
from typing import Any

import pytest

from bast.database import cancel_safe


class _Connection:
    def __init__(self) -> None:
        self.invalidated = 0

    def invalidate(self) -> None:
        self.invalidated += 1


class _Session:
    def __init__(self, connection: _Connection) -> None:
        self._connection = connection

    def connection(self) -> _Connection:
        return self._connection


def _session(connection: _Connection) -> Any:
    return _Session(connection)


async def _cancel_in_the_first_call(next_call: str) -> tuple[_Connection, list[str]]:
    """A write in its first driver call is cancelled; once that call returns, it goes straight on to
    `next_call` ("statement" or "commit"). The connection, and what the write went on to send."""
    conn = _Connection()
    sent: list[str] = []
    in_call, returns = asyncio.Event(), asyncio.Event()
    stand_in: Any = conn

    async def work() -> None:
        cancel_safe._entering(stand_in)  # pyright: ignore[reportPrivateUsage]  (before_cursor_execute)
        in_call.set()
        await returns.wait()  # the driver's call
        cancel_safe._left()  # pyright: ignore[reportPrivateUsage]  (after_cursor_execute)
        if next_call == "statement":
            cancel_safe._entering(stand_in)  # pyright: ignore[reportPrivateUsage]
        else:
            cancel_safe._before_commit(_session(conn))  # pyright: ignore[reportPrivateUsage]
        sent.append(next_call)

    write = asyncio.ensure_future(cancel_safe.cancel_safely(work))
    await asyncio.wait_for(in_call.wait(), timeout=5)
    write.cancel()
    for _ in range(5):
        await asyncio.sleep(0)  # the cleanup sees the write inside the driver's call: it waits
    assert not write.done()
    returns.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(write, timeout=5)
    return conn, sent


async def test_a_write_cancelled_in_a_statement_sends_no_next_statement_and_its_connection_is_invalidated() -> None:
    conn, sent = await _cancel_in_the_first_call("statement")
    assert sent == []
    assert conn.invalidated == 1


async def test_a_write_cancelled_in_a_statement_does_not_commit_and_its_connection_is_invalidated() -> None:
    conn, sent = await _cancel_in_the_first_call("commit")
    assert sent == []
    assert conn.invalidated == 1


async def test_a_write_not_cancelled_runs_as_it_would() -> None:
    conn = _Connection()
    stand_in: Any = conn

    async def work() -> str:
        cancel_safe._entering(stand_in)  # pyright: ignore[reportPrivateUsage]
        await asyncio.sleep(0)
        cancel_safe._left()  # pyright: ignore[reportPrivateUsage]
        cancel_safe._before_commit(_session(conn))  # pyright: ignore[reportPrivateUsage]
        return "committed"

    assert await cancel_safe.cancel_safely(work) == "committed"
    assert conn.invalidated == 0


_READ_BACK = {
    "postgresql": "SHOW lock_timeout",
    "mssql": "SELECT @@LOCK_TIMEOUT",
    "mysql": "SELECT @@SESSION.innodb_lock_wait_timeout",
    "mariadb": "SELECT @@SESSION.innodb_lock_wait_timeout",
    "sqlite": "PRAGMA busy_timeout",
}


def _seconds(name: str, value: Any) -> float:
    if name in ("mysql", "mariadb"):
        return float(value)
    if name == "postgresql":  # "2500ms", "10s"
        text_value = str(value)
        return float(text_value[:-2]) / 1000 if text_value.endswith("ms") else float(text_value[:-1])
    return float(value) / 1000  # milliseconds


async def test_a_deadline_bounds_each_statements_lock_wait_and_the_connection_is_not_reused_with_it(
    tmp_path: Path,
) -> None:
    """Cody r4 M1: a write with a deadline waits on a lock no longer than the time left, set before each
    statement; the pooled connection it ran on is replaced at its next checkout, so the next write waits as
    configured (`DATABASE_LOCK_TIMEOUT`)."""
    from pydantic import SecretStr
    from sqlalchemy import text

    from bast.database.engine import Database
    from bast.settings import Settings

    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/deadline.db"
    database = Database(url, Settings(app_key=SecretStr("k" * 32), database_lock_timeout=10))
    name = database.engine.dialect.name
    try:
        async def read_wait() -> float:
            async with database.session() as session:
                value = (await session.execute(text(_READ_BACK[name]))).scalar_one()
                await session.rollback()
            return _seconds(name, value)

        assert await read_wait() == 10  # as configured
        loop = asyncio.get_running_loop()
        bounded = await cancel_safe.cancel_safely(read_wait, deadline=loop.time() + 2.5)
        assert 1 <= bounded <= 2.5  # the time left (whole seconds, rounded down, on MySQL)
        assert await read_wait() == 10  # the next write's connection waits as configured again
    finally:
        await database.engine.dispose()


async def test_no_statement_starts_once_the_deadline_has_passed(tmp_path: Path) -> None:
    from pydantic import SecretStr
    from sqlalchemy import text

    from bast.database.engine import Database
    from bast.settings import Settings

    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/deadline.db"
    database = Database(url, Settings(app_key=SecretStr("k" * 32)))
    try:
        async def read() -> None:
            async with database.session() as session:
                await session.execute(text("SELECT 1"))

        with pytest.raises(TimeoutError):
            await cancel_safe.cancel_safely(read, deadline=asyncio.get_running_loop().time())
    finally:
        await database.engine.dispose()
