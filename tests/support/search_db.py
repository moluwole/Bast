"""Helpers for search tests that write entries to the test database (`TEST_DATABASE_URL`, SQLite by default)."""

import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from bast._dialects import MYSQL_FAMILY
from bast.database.dialect import dialect_name
from bast.search.tables import entries


async def full_text_installed(conn: AsyncConnection) -> bool:
    return await conn.scalar(text("SELECT FULLTEXTSERVICEPROPERTY('IsFullTextInstalled')")) == 1


async def insert_entry(engine: AsyncEngine, record_id: int = 1, **texts: str) -> int:
    """One entry with `texts`, committed (MySQL's and SQL Server's full-text indexes see only committed rows)."""
    async with engine.begin() as conn:
        result = await conn.execute(entries.insert().values(model="Contract", record_id=record_id, **texts))
        key = result.inserted_primary_key
        assert key is not None
        entry_id = int(key[0])
        if dialect_name(conn) in {*MYSQL_FAMILY, "mssql"}:  # the indexer writes text_all (Task 5)
            joined = "\n".join(texts.get(f"text_{n}") or "" for n in range(1, 5))
            await conn.execute(text("UPDATE search_entries SET text_all = :t WHERE id = :id"), {"t": joined, "id": entry_id})
    return entry_id


async def wait_for_population(conn: AsyncConnection) -> None:
    """On SQL Server, wait for the full-text index to take in the committed rows (it fills in the background)."""
    if dialect_name(conn) != "mssql":
        return
    for _ in range(100):
        await asyncio.sleep(0.1)  # change tracking starts after the commit; idle (0) is not yet "done" before it
        if await conn.scalar(text("SELECT FULLTEXTCATALOGPROPERTY('bast_search', 'PopulateStatus')")) == 0:
            return
    raise AssertionError("SQL Server's full-text index was not filled within 10 seconds")
