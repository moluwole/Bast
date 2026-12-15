"""Fixtures for the search tests."""

import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine

from bast import Bast, Settings
from bast.database import Database
from bast.database import engine as bast_db
from bast.database.dialect import dialect_name
from bast.search.tables import create_search_tables, drop_search_tables
from bast.testing.database import full_text_installed
from bast.models import registry
from tests.conftest import ALL_FEATURES

SECRET = SecretStr("search-tests-secret-key-at-least-32-bytes")


@pytest.fixture
async def engine(database: Database) -> AsyncIterator[AsyncEngine]:
    """The test database with the search tables (English), dropped afterwards."""
    engine = database.engine
    async with engine.connect() as conn:
        mssql = dialect_name(conn) == "mssql"
    if mssql and not await full_text_installed(engine):
        pytest.skip("SQL Server's Full-Text Search component is not installed here")
    async with engine.connect() as conn:
        await create_search_tables(conn, "english")
        await conn.commit()
    try:
        yield engine
    finally:
        async with engine.connect() as conn:
            await drop_search_tables(conn)
            await conn.commit()


SEARCHSHOP = "tests.apps.searchshop"


@pytest.fixture
async def searchshop(tmp_path: Path, fresh_process: None) -> AsyncIterator[Bast]:
    """The `searchshop` app (the suite's features and `search`, on the database backend) with its tables and the
    search tables (English), all dropped afterwards."""
    sys.modules.pop(SEARCHSHOP, None)
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/search.db"
    settings = Settings(_env_file=None, database_url=url, app_key=SECRET)  # pyright: ignore[reportCallIssue]
    app = Bast(modules=[SEARCHSHOP], features=(*ALL_FEATURES, "search"), settings=settings)
    engine = app.database.engine
    async with engine.connect() as conn:
        mssql = dialect_name(conn) == "mssql"
    if mssql and not await full_text_installed(engine):
        await engine.dispose()
        bast_db.reset()
        pytest.skip("SQL Server's Full-Text Search component is not installed here")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(registry.metadata.create_all)
            await create_search_tables(conn, "english")
            await conn.commit()
        yield app
    finally:
        async with engine.connect() as conn:
            await drop_search_tables(conn)
            await conn.run_sync(registry.metadata.drop_all)
            await conn.commit()
        await engine.dispose()
        bast_db.reset()
