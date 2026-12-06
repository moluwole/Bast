"""Fixtures for the realtime door's tests: the realtime shop (tests/apps/realtimeshop.py) with every feature
it needs, on a fresh database, the memory broker, and a running `TestClient`."""

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from bast import Bast, Settings
from bast.testing import TestClient
from tests.testing.conftest import built_app

SHOP = "tests.apps.realtimeshop"
FEATURES = ("database", "auth", "organizations", "audit", "realtime")

type ShopFactory = Callable[..., AbstractAsyncContextManager[TestClient]]


@pytest.fixture
def shop(tmp_path: Path, settings: Settings, fresh_process: None) -> ShopFactory:
    """Build and run the shop: `async with shop(features=..., **settings overrides) as client`."""

    @asynccontextmanager
    async def build(*, features: tuple[str, ...] = FEATURES, **overrides: Any) -> AsyncIterator[TestClient]:
        configured = settings.model_copy(update={"realtime_broker": "memory", "rate_limit_store": "memory", **overrides})
        async with built_app(SHOP, features, tmp_path, configured) as app, TestClient(app) as client:
            yield client

    return build


@pytest.fixture
async def client(shop: ShopFactory) -> AsyncIterator[TestClient]:
    async with shop() as running:
        yield running


def app_of(client: TestClient) -> Bast:
    return client.app
