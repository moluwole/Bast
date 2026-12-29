"""On SQL Server itself: a cancelled call stops its statement, keeps no lock, and leaves the pool usable (17tnw2bwgre)."""

import asyncio
import os
import time
from collections.abc import AsyncGenerator

import anyio
import pytest
from sqlalchemy import make_url, text

from bast.database.engine import Database
from bast.settings import Settings

URL = os.environ.get("TEST_DATABASE_URL") or "sqlite://"
pytestmark = pytest.mark.skipif(make_url(URL).get_backend_name() != "mssql", reason="needs SQL Server")

SLOW = "UPDATE cancelled_rows SET name = 'changed' WHERE id = 1; WAITFOR DELAY '00:00:30'"


@pytest.fixture
async def database() -> AsyncGenerator[Database]:
    database = Database(URL, Settings(database_lock_timeout=None))
    async with database.engine.begin() as conn:
        await conn.execute(text("DROP TABLE IF EXISTS cancelled_rows"))
        await conn.execute(text("CREATE TABLE cancelled_rows (id INT PRIMARY KEY, name VARCHAR(20))"))
        await conn.execute(text("INSERT INTO cancelled_rows VALUES (1, 'first')"))
    yield database
    async with database.engine.begin() as conn:
        await conn.execute(text("DROP TABLE cancelled_rows"))
    await database.engine.dispose()


async def write(database: Database, sql: str, sent: asyncio.Event | None = None) -> None:
    async with database.session() as session:
        await session.execute(text("SELECT 1"))
        if sent is not None:
            sent.set()
        await session.execute(text(sql))
        await session.commit()


async def row_is_free(database: Database) -> None:
    """Fails with a lock timeout when somebody still holds the row."""
    async with database.engine.begin() as conn:
        await conn.execute(text("SET LOCK_TIMEOUT 2000"))
        name = await conn.execute(text("SELECT name FROM cancelled_rows WITH (UPDLOCK, READCOMMITTEDLOCK) WHERE id = 1"))
        assert name.scalar_one() == "first"
        await conn.execute(text("SET LOCK_TIMEOUT -1"))


async def test_a_cancelled_statement_is_stopped_and_its_lock_released(database: Database) -> None:
    sent = asyncio.Event()
    task = asyncio.create_task(write(database, SLOW, sent))
    await sent.wait()
    await asyncio.sleep(0.5)  # well inside the statement's 30 seconds
    began = time.monotonic()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert time.monotonic() - began < 4  # the server stopped it: not the limit of 5 seconds, nor the statement's 30
    await row_is_free(database)


async def test_a_cancel_that_is_repeated_leaves_no_lock(database: Database) -> None:
    for sql in (SLOW, "UPDATE cancelled_rows SET name = 'changed' WHERE id = 1"):
        async with anyio.create_task_group() as group:  # cancels again on every turn of the loop

            async def call(sql: str = sql) -> None:
                async with database.session() as session:
                    await session.execute(text(sql))
                    await anyio.sleep_forever()

            group.start_soon(call)
            await asyncio.sleep(0.5)
            group.cancel_scope.cancel()
        await row_is_free(database)


async def test_cancels_at_any_moment_leave_the_pool_usable(database: Database) -> None:
    for turn in range(40):
        tasks = [asyncio.create_task(write(database, "WAITFOR DELAY '00:00:10'")) for _ in range(4)]
        await asyncio.sleep(0.004 * turn)
        for task in tasks:
            task.cancel()
        assert all(isinstance(end, asyncio.CancelledError) for end in await asyncio.gather(*tasks, return_exceptions=True))
    await asyncio.gather(*(row_is_free(database) for _ in range(5)))
