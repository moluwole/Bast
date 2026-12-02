import os
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from bast import db as bast_db
from bast.models import registry


@pytest.fixture
async def database(tmp_path: Path) -> AsyncIterator[bast_db.Database]:
    """Configure the Database and create every registered model's table; drop them afterwards."""
    url = os.environ.get("BAST_TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/test.db"
    database = bast_db.configure(url)
    registry.configure()
    try:
        async with database.engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        yield database
    finally:
        async with database.engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await database.engine.dispose()
        bast_db.reset()
