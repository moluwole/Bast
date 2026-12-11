"""Fixtures for `bast.testing`'s own tests: the test app (tests/apps/testing_app.py) on a fresh
database, and a running `TestClient` onto it; and the acting tests' app (tests/apps/testing_auth_app.py)
with `auth` and `organizations` (`auth_client`), or `auth` alone (`plain_auth_client`)."""

import sys
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from bast import Bast, Settings
from bast.database import engine as bast_db
from bast.testing import TestClient
from bast.testing.database import create_tables, drop_tables, test_database_url

APP_MODULE = "tests.apps.testing_app"
AUTH_APP_MODULE = "tests.apps.testing_auth_app"


@asynccontextmanager
async def built_app(module: str, features: Sequence[str], tmp_path: Path, settings: Settings) -> AsyncIterator[Bast]:
    """`module` built as an app with `features`, its tables created on a fresh database and dropped after."""
    sys.modules.pop(module, None)
    url = test_database_url(tmp_path)
    built = Bast(modules=[module], features=tuple(features), settings=settings.model_copy(update={"database_url": url}))
    engine = built.database.engine
    try:
        await create_tables(engine)
        yield built
    finally:
        try:
            await drop_tables(engine)
        finally:
            await engine.dispose()
            bast_db.reset()


@pytest.fixture
async def app(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[Bast]:
    async with built_app(APP_MODULE, ("database", "mcp", "realtime"), tmp_path, settings) as built:
        yield built


@pytest.fixture
async def client(app: Bast) -> AsyncIterator[TestClient]:
    async with TestClient(app) as c:
        yield c


@pytest.fixture
async def auth_client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    features = ("database", "auth", "organizations", "mcp", "realtime")
    async with built_app(AUTH_APP_MODULE, features, tmp_path, settings) as built, TestClient(built) as c:
        yield c


@pytest.fixture
async def plain_auth_client(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    async with built_app(AUTH_APP_MODULE, ("database", "auth", "mcp", "realtime"), tmp_path, settings) as built, TestClient(built) as c:
        yield c



@pytest.fixture
async def subscribing(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[TestClient]:
    """The subscription shop (tests/apps/subscriptionshop.py) with real users: something to subscribe to."""
    features = ("database", "auth", "organizations", "audit", "realtime")
    configured = settings.model_copy(update={"realtime_broker": "memory", "rate_limit_store": "memory"})
    async with built_app("tests.apps.subscriptionshop", features, tmp_path, configured) as built, TestClient(built) as c:
        yield c
