import os
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from bast import db as bast_db


@pytest.fixture
async def database(tmp_path: Path) -> AsyncIterator[bast_db.Database]:
    """Configure the Database for a test. Task 3 adds create_all/drop_all of model metadata."""
    url = os.environ.get("BAST_TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/test.db"
    database = bast_db.configure(url)
    try:
        yield database
    finally:
        await database.engine.dispose()
        bast_db.reset()
