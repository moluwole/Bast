"""Fixtures for the subscription tests: the capture app on a fresh database with `realtime`, either with a
broker that records what it is given instead of delivering it (`capture`), or served as it is (`served`); and
the subscription shop (tests/apps/subscriptionshop.py), served with the memory broker (`shop`)."""

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from bast import Settings
from bast.hooks import get_hooks
from bast.testing import TestClient
from tests.testing.conftest import built_app

CAPTURE = "tests.apps.subscriptioncapture"
SHOP = "tests.apps.subscriptionshop"
FEATURES = ("database", "auth", "organizations", "audit", "realtime")

type AppFactory = Callable[..., AbstractAsyncContextManager[TestClient]]


class RecordingBroker:
    """Stands in for the realtime broker: keeps every message published."""

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    @property
    def changes(self) -> list[dict[str, Any]]:
        """The subscription messages carried by every broker message so far, in order: the entries of each
        `graphql.batch` (one per commit), and any other message as it is."""
        found: list[dict[str, Any]] = []
        for message in self.messages:
            found.extend(message["messages"] if message.get("kind") == "graphql.batch" else [message])
        return found

    async def start(self) -> None:
        pass

    async def publish(self, message: dict[str, Any]) -> None:
        self.messages.append(message)

    async def close(self) -> None:
        pass


@pytest.fixture
async def capture(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[RecordingBroker]:
    configured = settings.model_copy(update={"realtime_broker": "memory", "rate_limit_store": "memory"})
    async with built_app(CAPTURE, FEATURES, tmp_path, configured) as app, TestClient(app):
        runtime = get_hooks().realtime
        assert runtime is not None
        broker = RecordingBroker()
        runtime.broker = broker
        yield broker


@pytest.fixture
def served(tmp_path: Path, settings: Settings, fresh_process: None) -> AppFactory:
    """Build and run the capture app with the memory broker: `async with served(**settings overrides) as client`
    (`features=` to change them)."""

    @asynccontextmanager
    async def build(*, features: tuple[str, ...] = FEATURES, **overrides: Any) -> AsyncIterator[TestClient]:
        configured = settings.model_copy(update={"realtime_broker": "memory", "rate_limit_store": "memory", **overrides})
        async with built_app(CAPTURE, features, tmp_path, configured) as app, TestClient(app) as client:
            yield client

    return build


@pytest.fixture
def shop(tmp_path: Path, settings: Settings, fresh_process: None) -> AppFactory:
    """Build and run the subscription shop with the memory broker: `async with shop(**settings overrides) as
    client` (`features=` to change them)."""

    @asynccontextmanager
    async def build(*, features: tuple[str, ...] = FEATURES, **overrides: Any) -> AsyncIterator[TestClient]:
        configured = settings.model_copy(update={"realtime_broker": "memory", "rate_limit_store": "memory", **overrides})
        async with built_app(SHOP, features, tmp_path, configured) as app, TestClient(app) as client:
            yield client

    return build
