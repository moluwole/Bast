"""Fixtures for the search tests."""

from collections.abc import AsyncIterator

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from bast.database import Database
from bast.database.dialect import dialect_name
from bast.search.tables import create_search_tables, drop_search_tables
from tests.support.search_db import full_text_installed


@pytest.fixture
async def engine(database: Database) -> AsyncIterator[AsyncEngine]:
    """The test database with the search tables (English), dropped afterwards."""
    engine = database.engine
    async with engine.connect() as conn:
        if dialect_name(conn) == "mssql" and not await full_text_installed(conn):
            pytest.skip("SQL Server's Full-Text Search component is not installed here")
        await create_search_tables(conn, "english")
        await conn.commit()
    try:
        yield engine
    finally:
        async with engine.connect() as conn:
            await drop_search_tables(conn)
            await conn.commit()
