"""A refusal's follow-up on the REST door needs no second connection (Shadow H1, Cody I-1).

The request's own session has just been rolled back when the follow-up runs, so the follow-up runs on
it: a pool of one connection serves a flood of reused-token refreshes, every replay is refused at once,
no follow-up times out, and each family is revoked. Before, the follow-up waited for a second pooled
connection while the request held the first, and a pool-sized flood starved every revocation.
"""

import asyncio
import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from bast import Bast, Settings, pipeline
from bast._context import context, system
from bast.audit import AuditEntry
from bast.auth import RefreshToken, decode_access_token
from bast.database import engine as bast_db
from bast.models import registry
from tests.conftest import ALL_FEATURES

APP_MODULE = "tests.apps.minishop"
PASSWORD = "correct horse battery staple"
SYSTEM = system("test")
FLOOD = 4
"""Concurrent replays: more than the pool (one connection, no overflow) holds."""


@pytest.fixture
async def client(tmp_path: Path, fresh_process: None, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    # A follow-up that waits for a second connection fails within these few seconds, not 30.
    monkeypatch.setattr(pipeline, "FOLLOW_UP_TIMEOUT", 5.0)
    monkeypatch.setattr(pipeline, "FOLLOW_UP_FLOOR", 5.0)
    sys.modules.pop(APP_MODULE, None)
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/pool.db"
    settings = Settings(
        database_url=url,
        app_key=SecretStr("refusal-pool-tests-secret-key-32-bytes"),
        database_pool_size=1,
        database_max_overflow=0,
    )
    app = Bast(modules=[APP_MODULE], features=ALL_FEATURES, settings=settings)
    engine = app.database.engine
    async with engine.begin() as conn:
        await conn.run_sync(registry.metadata.create_all)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(registry.metadata.drop_all)
        await engine.dispose()
        bast_db.reset()


async def _rotated_account(client: httpx.AsyncClient, n: int) -> tuple[int, str]:
    """A new account whose first refresh token has been rotated (so presenting it again is reuse)."""
    registered = await client.post(
        "/api/auth/register",
        json={"email": f"user{n}@example.com", "password": PASSWORD, "name": "N", "organization_name": f"Org {n}"},
    )
    assert registered.status_code in (200, 201), registered.text
    first: dict[str, Any] = registered.json()
    rotated = await client.post("/api/auth/refresh", json={"refresh_token": first["refresh_token"]})
    assert rotated.status_code == 200, rotated.text
    return decode_access_token(first["access_token"]), first["refresh_token"]


async def test_a_pool_sized_flood_of_replays_is_refused_promptly_and_revokes_every_family(
    client: httpx.AsyncClient,
) -> None:
    accounts = [await _rotated_account(client, n) for n in range(FLOOD)]

    replies = await asyncio.gather(
        *(client.post("/api/auth/refresh", json={"refresh_token": token}) for _, token in accounts)
    )

    assert [reply.status_code for reply in replies] == [401] * FLOOD
    # No wall clock (it flaked under CI load): a follow-up that waited for a second connection would run
    # out of its 5 s budget and be audited as failed with TimeoutError, and its family would survive.
    async with context(actor=SYSTEM, org=None):
        live = [t for t in await RefreshToken.query().get() if t.revoked_at is None]
        audit = [(e.action, e.outcome, e.error) for e in await AuditEntry.query().order_by("id").get()]
    assert live == [], "a family survived its reuse detection"
    revocations = [entry for entry in audit if entry[0] == "auth.revoke_refresh_tokens"]
    assert revocations == [("auth.revoke_refresh_tokens", "succeeded", None)] * FLOOD


async def test_in_a_flood_the_thief_is_refused_even_while_the_family_cleanup_is_delayed(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The victim's replay sets the session marker, so the thief's rotated token is refused at once,
    whether or not the family revocation (cleanup) has run."""
    from bast.auth import actions as auth_actions

    accounts = [await _rotated_account(client, n) for n in range(FLOOD)]
    victim = await client.post(
        "/api/auth/register",
        json={"email": "victim@example.com", "password": PASSWORD, "name": "V", "organization_name": "Victim"},
    )
    stolen = victim.json()["refresh_token"]
    thief = (await client.post("/api/auth/refresh", json={"refresh_token": stolen})).json()

    async def cleanup_delayed(ctx: Any, user_id: int) -> None:
        return None

    monkeypatch.setattr(auth_actions, "_revoke_refresh_tokens", cleanup_delayed)
    replies = await asyncio.gather(
        *(client.post("/api/auth/refresh", json={"refresh_token": token}) for _, token in accounts),
        client.post("/api/auth/refresh", json={"refresh_token": stolen}),
    )
    assert [reply.status_code for reply in replies] == [401] * (FLOOD + 1)
    refused = await client.post("/api/auth/refresh", json={"refresh_token": thief["refresh_token"]})
    assert refused.status_code == 401
