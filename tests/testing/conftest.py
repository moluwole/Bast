"""Fixtures for `bast.testing`'s own tests: the test app (tests/apps/testing_app.py) on a fresh
database, and a running `TestClient` onto it."""

import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from bast import Bast, Settings
from bast.database import engine as bast_db
from bast.models import registry
from bast.testing import TestClient

APP_MODULE = "tests.apps.testing_app"


@pytest.fixture
async def app(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[Bast]:
    sys.modules.pop(APP_MODULE, None)
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/testing_app.db"
    built = Bast(modules=[APP_MODULE], features=("database", "mcp"), settings=settings.model_copy(update={"database_url": url}))
    engine = built.database.engine
    try:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        yield built
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


@pytest.fixture
async def client(app: Bast) -> AsyncIterator[TestClient]:
    async with TestClient(app) as c:
        yield c


async def make(client: TestClient, name: str = "sprocket") -> dict[str, Any]:
    """Create a gizmo (over REST) and answer it as REST renders it."""
    created: dict[str, Any] = (await client.call("create_gizmo", {"name": name})).ok()
    return created
