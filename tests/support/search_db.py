"""Helpers for search tests that write entries to the test database (`TEST_DATABASE_URL`, SQLite by default)."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from bast._dialects import MYSQL_FAMILY
from bast.database.dialect import dialect_name
from bast.search.tables import entries


async def insert_entry(engine: AsyncEngine, record_id: int = 1, **texts: str) -> int:
    """One entry with `texts`, committed (MySQL's and SQL Server's full-text indexes see only committed rows)."""
    async with engine.begin() as conn:
        result = await conn.execute(entries.insert().values(model="Contract", record_id=record_id, **texts))
        key = result.inserted_primary_key
        assert key is not None
        entry_id = int(key[0])
        if dialect_name(conn) in {*MYSQL_FAMILY, "mssql"}:  # the indexer writes text_all
            joined = "\n".join(texts.get(f"text_{n}") or "" for n in range(1, 5))
            await conn.execute(text("UPDATE search_entries SET text_all = :t WHERE id = :id"), {"t": joined, "id": entry_id})
    return entry_id
