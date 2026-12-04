"""The dedicated ODBC executor of a SQL Server engine (QA H1) is shut down with the engine (Cody N-5):
disposing the engine, resetting or reconfiguring the database leaves no `bast-odbc` thread behind, and
an engine used again after dispose gets fresh threads."""

import asyncio
import os
import threading

import pytest
from sqlalchemy import make_url, text

from bast.database import engine as bast_engine
from bast.database.engine import OdbcExecutor
from bast.settings import Settings

URL = os.environ.get("TEST_DATABASE_URL") or "sqlite://"


def _odbc_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name.startswith("bast-odbc") and t.is_alive()]


async def _settle() -> None:
    for _ in range(50):
        if not _odbc_threads():
            return
        await asyncio.sleep(0.05)


async def test_the_executor_shuts_down_and_starts_again_on_use() -> None:
    executor = OdbcExecutor(3)
    loop = asyncio.get_running_loop()
    assert await loop.run_in_executor(executor, lambda: 41 + 1) == 42
    assert _odbc_threads()
    executor.shutdown(wait=False)
    await _settle()
    assert not _odbc_threads()
    assert await loop.run_in_executor(executor, lambda: "again") == "again"  # used again: fresh threads
    executor.shutdown(wait=True)
    assert not _odbc_threads()


@pytest.mark.skipif(make_url(URL).get_backend_name() != "mssql", reason="needs SQL Server")
async def test_no_odbc_threads_remain_after_dispose_reset_or_reconfigure() -> None:
    settings = Settings()
    database = bast_engine.configure(URL, settings)
    async with database.engine.connect() as conn:
        assert (await conn.execute(text("SELECT 1"))).scalar_one() == 1
    assert _odbc_threads()
    await database.engine.dispose()
    await _settle()
    assert not _odbc_threads()

    async with database.engine.connect() as conn:  # used again after dispose
        assert (await conn.execute(text("SELECT 1"))).scalar_one() == 1
    replacement = bast_engine.configure(URL, settings)  # reconfigured: the old engine's threads go
    await _settle()
    assert not _odbc_threads()
    async with replacement.engine.connect() as conn:
        await conn.execute(text("SELECT 1"))
    bast_engine.reset()
    await _settle()
    assert not _odbc_threads()
    await replacement.engine.dispose()
