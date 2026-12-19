"""Logout ends that sign-in's access token at once (17tnw2bv5tg).

Every sign-in has a session id (`RefreshToken.session_id`, made by Login and Register, kept by every Refresh), carried
by its access tokens as the `sid` claim. The account check (one query, every door) refuses a token whose session has no
unrevoked refresh token left, so after `logout` that access token is refused while the user's other sessions keep
working. A token with no `sid` (issued before the claim, or by `issue_access_token` without `session=`) has no session:
no logout ends it, only its expiry. On tests/apps/testing_auth_app.py (`who_am_i`, policy `authenticated`)."""

import sys
from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Any, Final

import jwt
import pytest
from sqlalchemy import update

from bast import Bast
from bast._context import context, system
from bast.auth import RefreshToken, hash_token
from bast.auth.tokens import AUTH_KEY_LABEL
from bast.database import engine as bast_db
from bast.keys import derived_key
from bast.settings import Settings
from bast.testing import TestClient
from bast.testing.database import create_tables, drop_tables, test_database_url
from bast.testing.result import Via

APP: Final = "tests.apps.testing_auth_app"
WITHOUT_ORGANIZATIONS: Final = ("database", "auth", "audit", "mcp", "realtime")
WITH_ORGANIZATIONS: Final = (*WITHOUT_ORGANIZATIONS, "organizations")
DOORS: Final[tuple[Via, ...]] = ("rest", "graphql", "tool", "websocket", "internal")
SEED: Final = system("seed")
PASSWORD: Final = "password-for-tests"  # `client.users.create`'s

type AppFactory = Callable[..., AbstractAsyncContextManager[TestClient]]


@pytest.fixture
def auth_app(tmp_path: Path, settings: Settings, fresh_process: None) -> AppFactory:
    """Build and run the app: `async with auth_app(features) as client`."""

    @asynccontextmanager
    async def build(features: tuple[str, ...] = WITHOUT_ORGANIZATIONS, **overrides: Any) -> AsyncGenerator[TestClient]:
        sys.modules.pop(APP, None)
        configured = settings.model_copy(
            update={"database_url": test_database_url(tmp_path), "realtime_broker": "memory", **overrides}
        )
        app = Bast(modules=[APP], features=features, settings=configured)
        engine = app.database.engine
        try:
            await create_tables(engine)
            async with TestClient(app) as client:
                yield client
        finally:
            try:
                await drop_tables(engine)
            finally:
                await engine.dispose()
                bast_db.reset()

    return build


async def _row(refresh_token: str) -> RefreshToken:
    async with context(actor=SEED, org=None):
        return await RefreshToken.where(token_hash=hash_token(refresh_token)).first_or_fail()


def _sid(access_token: str) -> object:
    key = derived_key(AUTH_KEY_LABEL)
    assert key is not None
    return jwt.decode(access_token, key, algorithms=["HS256"]).get("sid")


async def _login(client: TestClient, email: str) -> dict[str, Any]:
    return (await client.anonymous().call("login", {"email": email, "password": PASSWORD})).ok()


async def _refresh(client: TestClient, refresh_token: str) -> dict[str, Any]:
    return (await client.anonymous().call("refresh", {"refresh_token": refresh_token})).ok()


# --- the rows record their sign-in's session ---------------------------------------------------------


async def test_login_starts_a_session_its_row_and_access_token_share(auth_app: AppFactory) -> None:
    async with auth_app() as client:
        user = await client.users.create()
        tokens = await _login(client, user.email)
        row = await _row(tokens["refresh_token"])
        assert isinstance(row.session_id, str) and len(row.session_id) == 22
        assert _sid(tokens["access_token"]) == row.session_id


async def test_register_starts_a_session(auth_app: AppFactory) -> None:
    async with auth_app() as client:
        answer = (
            await client.anonymous().call("register_without_organizations", {"email": "new@x.io", "password": PASSWORD, "name": "New"})
        ).ok()
        row = await _row(answer["refresh_token"])
        assert row.session_id is not None
        assert _sid(answer["access_token"]) == row.session_id


async def test_two_sign_ins_of_one_user_are_two_sessions(auth_app: AppFactory) -> None:
    async with auth_app() as client:
        user = await client.users.create()
        first, second = await _login(client, user.email), await _login(client, user.email)
        assert (await _row(first["refresh_token"])).session_id != (await _row(second["refresh_token"])).session_id


async def test_a_rotation_keeps_the_session(auth_app: AppFactory) -> None:
    async with auth_app() as client:
        user = await client.users.create()
        first = await _login(client, user.email)
        rotated = await _refresh(client, first["refresh_token"])
        session = (await _row(first["refresh_token"])).session_id
        assert (await _row(rotated["refresh_token"])).session_id == session
        assert _sid(rotated["access_token"]) == session


async def test_a_row_from_before_the_column_starts_a_session_at_its_first_rotation(auth_app: AppFactory) -> None:
    async with auth_app() as client:
        user = await client.users.create()
        first = await _login(client, user.email)
        table = RefreshToken.__table__
        async with context(actor=SEED, org=None) as ctx:
            await ctx.session.execute(update(table).values(session_id=None))
        rotated = await _refresh(client, first["refresh_token"])
        started = (await _row(rotated["refresh_token"])).session_id
        assert started is not None
        assert _sid(rotated["access_token"]) == started
        again = await _refresh(client, rotated["refresh_token"])
        assert (await _row(again["refresh_token"])).session_id == started
