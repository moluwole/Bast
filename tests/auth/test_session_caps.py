"""Remember-me and the caps on a whole sign-in (design 17tnw2buww3, 4.3): `Login(remember=...)`, `SESSION_MAX_AGE`
and `REMEMBER_SESSION_MAX_AGE` set `RefreshToken.session_expires_at`, and `credential` records what signed the user
in. `Refresh` copies both, and a rotated token expires at `min(now + REFRESH_TOKEN_TTL, session_expires_at)`:
rotation never extends a sign-in. With no cap (the default) a sign-in slides as before."""

from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import update

from bast import Bast
from bast._context import context, system
from bast.actions import _registry_snapshot  # pyright: ignore[reportPrivateUsage]
from bast.auth import RefreshToken, hash_token
from bast.database import engine as bast_db
from bast.settings import Settings
from bast.testing import TestClient
from bast.testing.database import create_tables, drop_tables, test_database_url
from bast.testing.result import Via

FEATURES = ("database", "auth", "audit", "mcp", "realtime")
DOORS: tuple[Via, ...] = ("rest", "graphql", "websocket", "internal")
SYSTEM = system("test")
PASSWORD = "a-long-password-1"
TTL = 86_400


@pytest.fixture(autouse=True)
def _own_registry() -> Iterator[None]:
    with _registry_snapshot():
        yield


@asynccontextmanager
async def _running(settings: Settings, tmp_path: Path, **updates: Any) -> AsyncGenerator[TestClient]:
    configured = settings.model_copy(
        update={"database_url": test_database_url(tmp_path), "realtime_broker": "memory", "refresh_token_ttl": TTL, **updates}
    )
    app = Bast(modules=[], features=FEATURES, settings=configured)
    engine = app.database.engine
    try:
        await create_tables(engine)
        async with TestClient(app) as running:
            yield running
    finally:
        try:
            await drop_tables(engine)
        finally:
            await engine.dispose()
            bast_db.reset()


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def _row(refresh_token: str) -> RefreshToken:
    async with context(actor=SYSTEM, org=None):
        row = await RefreshToken.where(token_hash=hash_token(refresh_token)).first()
        assert row is not None
        return row


async def _login(client: TestClient, email: str, via: Via = "rest", **extra: Any) -> dict[str, Any]:
    return (await client.anonymous().call("login", {"email": email, "password": PASSWORD, **extra}, via=via)).ok()


def _near(value: datetime | None, expected: datetime) -> bool:
    return value is not None and abs((_aware(value) - expected).total_seconds()) < 30


@pytest.mark.parametrize("via", DOORS)
async def test_without_caps_a_sign_in_slides_as_before(
    settings: Settings, tmp_path: Path, fresh_process: None, via: Via
) -> None:
    async with _running(settings, tmp_path) as client:
        user = await client.users.create(password=PASSWORD)
        tokens = await _login(client, user.email, via)
        row = await _row(tokens["refresh_token"])
        assert row.session_expires_at is None
        assert row.credential == "password"
        assert _near(row.expires_at, datetime.now(UTC) + timedelta(seconds=TTL))


@pytest.mark.parametrize("via", DOORS)
async def test_session_max_age_caps_a_sign_in_without_remember(
    settings: Settings, tmp_path: Path, fresh_process: None, via: Via
) -> None:
    async with _running(settings, tmp_path, session_max_age=3600, remember_session_max_age=7200) as client:
        user = await client.users.create(password=PASSWORD)
        row = await _row((await _login(client, user.email, via))["refresh_token"])
        cap = datetime.now(UTC) + timedelta(seconds=3600)
        assert _near(row.session_expires_at, cap)
        assert _near(row.expires_at, cap)  # never past the cap


@pytest.mark.parametrize("via", DOORS)
async def test_remember_uses_the_remember_cap(settings: Settings, tmp_path: Path, fresh_process: None, via: Via) -> None:
    async with _running(settings, tmp_path, session_max_age=3600, remember_session_max_age=7200) as client:
        user = await client.users.create(password=PASSWORD)
        row = await _row((await _login(client, user.email, via, remember=True))["refresh_token"])
        assert _near(row.session_expires_at, datetime.now(UTC) + timedelta(seconds=7200))


async def test_remember_without_a_remember_cap_falls_back_to_session_max_age(
    settings: Settings, tmp_path: Path, fresh_process: None
) -> None:
    async with _running(settings, tmp_path, session_max_age=3600) as client:
        user = await client.users.create(password=PASSWORD)
        row = await _row((await _login(client, user.email, remember=True))["refresh_token"])
        assert _near(row.session_expires_at, datetime.now(UTC) + timedelta(seconds=3600))  # remember never lifts a cap


async def test_remember_with_no_cap_at_all_is_uncapped(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    async with _running(settings, tmp_path) as client:
        user = await client.users.create(password=PASSWORD)
        row = await _row((await _login(client, user.email, remember=True))["refresh_token"])
        assert row.session_expires_at is None


async def test_refresh_copies_the_cap_and_the_credential_and_never_extends(
    settings: Settings, tmp_path: Path, fresh_process: None
) -> None:
    async with _running(settings, tmp_path, session_max_age=3600) as client:
        user = await client.users.create(password=PASSWORD)
        first = await _login(client, user.email)
        before = await _row(first["refresh_token"])
        refreshed = (await client.anonymous().call("refresh", {"refresh_token": first["refresh_token"]})).ok()
        after = await _row(refreshed["refresh_token"])
        assert after.session_expires_at is not None and before.session_expires_at is not None
        assert _aware(after.session_expires_at) == _aware(before.session_expires_at)
        assert after.credential == "password"
        assert _aware(after.expires_at) <= _aware(after.session_expires_at)


async def test_a_rotation_near_the_cap_expires_at_the_cap(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    async with _running(settings, tmp_path) as client:
        user = await client.users.create(password=PASSWORD)
        tokens = await _login(client, user.email)
        cap = datetime.now(UTC) + timedelta(minutes=5)
        await _set(tokens["refresh_token"], session_expires_at=cap)
        refreshed = (await client.anonymous().call("refresh", {"refresh_token": tokens["refresh_token"]})).ok()
        row = await _row(refreshed["refresh_token"])
        assert _near(row.expires_at, cap) and _near(row.session_expires_at, cap)


async def test_a_sign_in_past_its_cap_cannot_refresh(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    async with _running(settings, tmp_path) as client:
        user = await client.users.create(password=PASSWORD)
        tokens = await _login(client, user.email)
        await _set(tokens["refresh_token"], session_expires_at=datetime.now(UTC) - timedelta(seconds=1))
        refused = await client.anonymous().call("refresh", {"refresh_token": tokens["refresh_token"]})
        refused.assert_error("unauthenticated")


async def test_a_token_from_before_the_migration_slides_uncapped(
    settings: Settings, tmp_path: Path, fresh_process: None
) -> None:
    async with _running(settings, tmp_path, session_max_age=3600) as client:
        user = await client.users.create(password=PASSWORD)
        tokens = await _login(client, user.email)
        await _set(tokens["refresh_token"], session_expires_at=None, credential=None)  # as a pre-migration row
        refreshed = (await client.anonymous().call("refresh", {"refresh_token": tokens["refresh_token"]})).ok()
        row = await _row(refreshed["refresh_token"])
        assert row.session_expires_at is None and row.credential is None
        assert _near(row.expires_at, datetime.now(UTC) + timedelta(seconds=TTL))


async def test_register_is_capped_by_session_max_age(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    async with _running(settings, tmp_path, session_max_age=3600) as client:
        registered = await client.anonymous().call(
            "register_without_organizations", {"email": "new@example.test", "password": PASSWORD, "name": "New"}
        )
        row = await _row(registered.ok()["refresh_token"])
        assert _near(row.session_expires_at, datetime.now(UTC) + timedelta(seconds=3600))
        assert row.credential == "password"


async def _set(refresh_token: str, **values: Any) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        table = RefreshToken.__table__
        await ctx.session.execute(update(table).where(table.c.token_hash == hash_token(refresh_token)).values(**values))
