"""Helpers for rate-limit tests that go through the doors: an app with the `rate_limits` feature and a
client for it, a user to sign in as, and a small limited action."""

import os
from collections.abc import AsyncIterator, Awaitable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import httpx
import pytest
from pydantic import SecretStr

from bast import Action, Bast, Context, RateLimit, Settings
from bast._context import context, system
from bast.auth import User, hash_password
from bast.database import engine as bast_db
from bast.models import registry

SYSTEM = system("test")
SECRET = SecretStr("rate-limits-end-to-end-secret-key-32-bytes")
FEATURES = ("database", "auth", "audit", "rate_limits")
EMAIL = "ada@x.io"
PASSWORD = "correct horse battery"
WRONG = {"email": EMAIL, "password": "not the right password"}
PROXY = "127.0.0.1"


class Make(Protocol):
    def __call__(
        self,
        features: tuple[str, ...] = FEATURES,
        action_middleware: tuple[object, ...] = (),
        config_package: str | None = None,
        **settings: Any,
    ) -> Awaitable[httpx.AsyncClient]: ...


@dataclass
class Served:
    """`await serve(...)` makes an app and returns a client for it; `apps` lists the apps made."""

    make: Make
    apps: list[Bast] = field(default_factory=list[Bast])

    def __call__(
        self,
        features: tuple[str, ...] = FEATURES,
        action_middleware: tuple[object, ...] = (),
        config_package: str | None = None,
        **settings: Any,
    ) -> Awaitable[httpx.AsyncClient]:
        return self.make(features, action_middleware, config_package, **settings)


@pytest.fixture
async def serve(tmp_path: Path, fresh_process: None) -> AsyncIterator[Served]:
    """`await serve(features=..., action_middleware=..., config_package=..., **settings)`: an app (no modules:
    Bast's own actions and any the test defined) with its tables made, the memory store unless the settings
    name another, and a client whose transport reports address `PROXY`. Tables dropped and clients closed
    afterwards."""
    clients: list[httpx.AsyncClient] = []

    async def make(
        features: tuple[str, ...] = FEATURES,
        action_middleware: tuple[object, ...] = (),
        config_package: str | None = None,
        **settings: Any,
    ) -> httpx.AsyncClient:
        url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/rate_limits_e2e.db"
        options: dict[str, Any] = {"database_url": url, "app_key": SECRET, "rate_limit_store": "memory", **settings}
        app = Bast(
            features=features,
            settings=Settings(**options),
            action_middleware=action_middleware,
            config_package=config_package,
        )
        async with app.database.engine.begin() as conn:
            await conn.run_sync(registry.metadata.create_all)
        served.apps.append(app)
        transport = httpx.ASGITransport(app=app, client=(PROXY, 50000))
        client = httpx.AsyncClient(transport=transport, base_url="http://test")
        clients.append(client)
        return client

    served = Served(make)
    try:
        yield served
    finally:
        for client in clients:
            await client.aclose()
        for app in served.apps:
            async with app.database.engine.begin() as conn:
                await conn.run_sync(registry.metadata.drop_all)
            await app.database.engine.dispose()
        bast_db.reset()


async def make_user(email: str = EMAIL) -> None:
    async with context(actor=SYSTEM, org=None):
        await User(email=email, password_hash=hash_password(PASSWORD), name="Ada").save()


def define_ping(*limits: RateLimit) -> None:
    """`rl_ping` (POST /api/rl/ping), public, read-only: `limits`, else two calls a minute per address."""

    class RlPing(Action):
        """Answer, at most twice a minute per address."""

        policy = "public"
        mutates = False
        path = "/rl/ping"
        rate_limits = limits or (RateLimit("2/minute", by="ip"),)

        async def handle(self, ctx: Context) -> dict[str, bool]:
            return {"ok": True}

    del RlPing
