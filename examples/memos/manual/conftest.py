"""The plugin's job, done by hand: build the app on a throwaway database and run a `TestClient` on it."""

import os

# Before `app` is imported: importing it builds the module-level app from the environment.
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ["APP_KEY"] = "test-key-for-the-memos-tests-at-least-32-bytes"
os.environ["REALTIME_BROKER"] = "memory"
os.environ["APP_ENV"] = "test"  # a test suite: the sign-in protections check is for deployed apps

from collections.abc import AsyncIterator  # noqa: E402
from pathlib import Path  # noqa: E402

import pytest  # noqa: E402
from pydantic import SecretStr  # noqa: E402

from app import create_app  # noqa: E402
from bast import Bast, Settings, database  # noqa: E402
from bast.testing import TestClient  # noqa: E402
from bast.testing.database import create_tables, drop_tables  # noqa: E402


@pytest.fixture
async def app(tmp_path: Path) -> AsyncIterator[Bast]:
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]  # a developer's own .env must not reach the tests
        database_url=f"sqlite+aiosqlite:///{tmp_path}/test.db",
        app_key=SecretStr("test-key-for-the-memos-tests-at-least-32-bytes"),
        queue_driver="memory",
        mail_mailer="memory",
        realtime_broker="memory",
        app_env="test",  # a test suite: skips the sign-in protections check deployed apps get
    )
    built = create_app(settings)
    await create_tables(built.database.engine)
    yield built
    await drop_tables(built.database.engine)
    await built.database.engine.dispose()
    database.reset()


@pytest.fixture
async def client(app: Bast) -> AsyncIterator[TestClient]:
    async with TestClient(app) as running:
        yield running
