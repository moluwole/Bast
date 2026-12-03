import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from pydantic import SecretStr

from bast import db as bast_db
from bast import settings as bast_settings
from bast import actions, events, mail, policies
from bast import auth as _auth  # noqa: F401  # registers the built-in auth actions before any snapshot
from bast.models import registry


@pytest.fixture(autouse=True)
def _isolated_working_directory(tmp_path: Path) -> Iterator[None]:
    """Run every test in an empty directory, so a developer's own `.env` never reaches the suite.

    Tests that need files in the repository must use absolute paths. Deliberately not built on
    `monkeypatch`: autouse fixtures start in name order, and pulling `monkeypatch` in ahead of
    `policy_registry` would undo a test's own monkeypatching after that fixture's snapshot is restored."""
    previous = Path.cwd()
    os.chdir(tmp_path)
    try:
        yield
    finally:
        os.chdir(previous)


@pytest.fixture(autouse=True)
def settings(monkeypatch: pytest.MonkeyPatch) -> bast_settings.Settings:
    """Known settings for every test, independent of the environment."""
    test_settings = bast_settings.Settings(
        database_url="sqlite+aiosqlite://", app_key=SecretStr("test-secret-key-at-least-32-bytes-long")
    )
    monkeypatch.setattr(bast_settings, "_settings", test_settings)
    monkeypatch.setattr(mail, "_configured", None)
    return test_settings


@pytest.fixture
async def database(tmp_path: Path) -> AsyncIterator[bast_db.Database]:
    """Configure the Database and create every registered model's table; drop them afterwards."""
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/test.db"
    database = bast_db.configure(url)
    try:
        registry.configure()
        async with database.engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        yield database
    finally:
        async with database.engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await database.engine.dispose()
        bast_db.reset()


@pytest.fixture(autouse=True)
def policy_registry() -> Iterator[None]:
    """Policy, event-handler and action registrations made by a test never leak into the next one (built-ins survive)."""
    with (
        policies._registry_snapshot(),  # pyright: ignore[reportPrivateUsage]
        events._registry_snapshot(),  # pyright: ignore[reportPrivateUsage]
        actions._registry_snapshot(),  # pyright: ignore[reportPrivateUsage]
    ):
        yield
