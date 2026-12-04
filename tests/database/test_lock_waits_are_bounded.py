"""The test suite never hangs on a lock: on Postgres and SQL Server, whose default is to wait forever,
every connection in the test process waits at most `LOCK_TIMEOUT_MS` (tests/conftest.py), so a test
that blocks on a held lock fails, named, instead of stalling the job. (MySQL and MariaDB time out on
their own, after `innodb_lock_wait_timeout`; SQLite has no row locks.)"""

import asyncio
import os
import time

import pytest
from sqlalchemy import make_url, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from tests.conftest import LOCK_TIMEOUT_MS

URL = os.environ.get("TEST_DATABASE_URL") or "sqlite://"


@pytest.mark.skipif(
    make_url(URL).get_backend_name() not in ("postgresql", "mssql"), reason="Postgres and SQL Server only"
)
async def test_a_statement_blocked_on_a_held_lock_fails_within_the_timeout() -> None:
    engine = create_async_engine(URL, poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE TABLE lock_probe (id INTEGER PRIMARY KEY, v INTEGER)"))
            await conn.execute(text("INSERT INTO lock_probe (id, v) VALUES (1, 0)"))
        async with engine.connect() as holder:
            await holder.begin()
            await holder.execute(text("UPDATE lock_probe SET v = 1 WHERE id = 1"))  # held until rollback
            started = time.monotonic()
            with pytest.raises(DBAPIError) as refused:
                async with engine.connect() as waiter:
                    await asyncio.wait_for(
                        waiter.execute(text("UPDATE lock_probe SET v = 2 WHERE id = 1")),
                        timeout=LOCK_TIMEOUT_MS / 1000 + 20,  # the test fails, not hangs, without the bound
                    )
            waited = time.monotonic() - started
            await holder.rollback()
        # The lock timeout, not some other error: Postgres SQLSTATE 55P03 (lock_not_available), SQL Server 1222.
        if engine.dialect.name == "postgresql":
            assert getattr(refused.value.orig, "pgcode", None) == "55P03", refused.value
        else:
            assert "(1222)" in str(refused.value.orig), refused.value
        assert LOCK_TIMEOUT_MS / 1000 - 1 <= waited < LOCK_TIMEOUT_MS / 1000 + 5, waited
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DROP TABLE lock_probe"))
        await engine.dispose()
