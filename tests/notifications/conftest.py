"""A database with the notifications table, on top of the suite's `database` fixture."""

from collections.abc import AsyncIterator

import pytest

from bast import hooks
from bast.database import Database
from bast.models import registry
from tests.conftest import ALL_FEATURES


@pytest.fixture
async def shop(database: Database) -> AsyncIterator[Database]:
    """The `database` fixture with the `notifications` feature's model configured and its table created."""
    features = frozenset((*ALL_FEATURES, "notifications"))
    registry.configure(features=features)
    hooks.get_hooks().features = features
    async with database.engine.begin() as conn:
        await conn.run_sync(registry.metadata.create_all)
    yield database
