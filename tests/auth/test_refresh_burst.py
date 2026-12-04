"""A burst of parallel refreshes of one token, on the REST door, at the default pool settings (QA H1, H2).

Exactly one rotates the token (200); every other one is refused (401) and takes the reuse path, so the
user's family is revoked, the winner's new token included. Nothing fails with a 500, nothing hangs, and
the app answers normally afterwards.

On SQL Server the burst used to hang the whole app for good: aioodbc ran every blocking ODBC call on the
event loop's shared default executor (min(32, cpus + 4) threads). The requests waiting for the token's row
lock held every thread, so the lock holder never got one to commit and release it. Each SQL Server engine
now has an executor of its own with a thread for every connection the pool can open.
"""

import asyncio
import os
import sys
import time
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from bast import Bast, Settings
from bast._context import context, system
from bast.auth import RefreshToken, decode_access_token
from bast.database import engine as bast_db
from bast.models import registry
from tests.conftest import ALL_FEATURES

APP_MODULE = "tests.apps.minishop"
PASSWORD = "correct horse battery staple"
SYSTEM = system("test")


@pytest.fixture
async def client(tmp_path: Path, fresh_process: None) -> AsyncIterator[httpx.AsyncClient]:
    url = os.environ.get("TEST_DATABASE_URL") or ""
    if not url or url.startswith("sqlite"):
        pytest.skip("server databases (row locks): SQLite has one writer and no reuse path for a racing loser")
    sys.modules.pop(APP_MODULE, None)
    settings = Settings(database_url=url, app_key=SecretStr("refresh-burst-tests-secret-key-32-bytes"))
    assert (settings.database_pool_size, settings.database_max_overflow) == (5, 10)  # the defaults
    app = Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=settings)
    engine = app.database.engine
    async with engine.begin() as conn:
        await conn.run_sync(registry.metadata.create_all)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=httpx.Timeout(180)
        ) as c:
            yield c
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


@pytest.mark.parametrize("burst", [40, 100])
async def test_a_burst_of_same_token_refreshes_has_one_winner_and_revokes_the_family(
    client: httpx.AsyncClient, burst: int
) -> None:
    registered = await client.post(
        "/api/auth/register",
        json={"email": "ada@example.com", "password": PASSWORD, "name": "Ada", "organization_name": "Acme"},
    )
    assert registered.status_code in (200, 201), registered.text
    first = registered.json()
    user_id = decode_access_token(first["access_token"])

    started = time.monotonic()
    replies = await asyncio.wait_for(
        asyncio.gather(
            *(client.post("/api/auth/refresh", json={"refresh_token": first["refresh_token"]}) for _ in range(burst))
        ),
        timeout=150,
    )
    elapsed = time.monotonic() - started

    codes = sorted(reply.status_code for reply in replies)
    assert codes == [200] + [401] * (burst - 1), (codes, elapsed)
    winner = next(reply.json() for reply in replies if reply.status_code == 200)
    async with context(actor=SYSTEM, org=None):
        tokens = await RefreshToken.where(user_id=user_id).get()
    assert len(tokens) == 2 and all(token.revoked_at is not None for token in tokens)
    assert (await client.post("/api/auth/refresh", json={"refresh_token": winner["refresh_token"]})).status_code == 401
    login = await client.post("/api/auth/login", json={"email": "ada@example.com", "password": PASSWORD})
    assert login.status_code == 200, login.text  # the app still answers
