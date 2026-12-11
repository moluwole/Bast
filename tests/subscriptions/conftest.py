"""Fixtures for the subscription capture tests: the capture app on a fresh database with `realtime`, and a
broker that records what it is given instead of delivering it."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from bast import Settings
from bast.hooks import get_hooks
from bast.testing import TestClient
from tests.testing.conftest import built_app

CAPTURE = "tests.apps.subscriptioncapture"


class RecordingBroker:
    """Stands in for the realtime broker: keeps every message published."""

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    async def start(self) -> None:
        pass

    async def publish(self, message: dict[str, Any]) -> None:
        self.messages.append(message)

    async def close(self) -> None:
        pass


@pytest.fixture
async def capture(tmp_path: Path, settings: Settings, fresh_process: None) -> AsyncIterator[RecordingBroker]:
    configured = settings.model_copy(update={"realtime_broker": "memory", "rate_limit_store": "memory"})
    async with built_app(CAPTURE, ("database", "auth", "organizations", "audit", "realtime"), tmp_path, configured) as app, TestClient(app):
        runtime = get_hooks().realtime
        assert runtime is not None
        broker = RecordingBroker()
        runtime.broker = broker
        yield broker
