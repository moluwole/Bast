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
from datetime import datetime
from typing import Any, Final

import jwt
import pytest
from sqlalchemy import update

from bast import Bast
from bast._context import context, system
from bast.auth import RefreshToken, User, access_subject, hash_token, issue_access_token
from bast.auth.tokens import AUTH_KEY_LABEL
from bast.database import engine as bast_db
from bast.events import CREDENTIALS_CHANGED
from bast.keys import derived_key
from bast.settings import Settings
from bast.testing import TestClient
from bast.testing.asserts import captured_events
from bast.testing.database import create_tables, drop_tables, test_database_url
from bast.testing.result import Result, Via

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


# --- logout ends that sign-in's access token, on every door ------------------------------------------

FEATURE_SETS: Final = pytest.mark.parametrize(
    "features", [WITHOUT_ORGANIZATIONS, WITH_ORGANIZATIONS], ids=["organizations-off", "organizations-on"]
)
REFUSED: Final = "Invalid or expired access token"


async def _who(client: TestClient, access_token: str, via: Via) -> Result:
    return await client.with_headers({"Authorization": f"Bearer {access_token}"}).call("who_am_i", via=via)


async def _logout(client: TestClient, refresh_token: str) -> None:
    assert (await client.anonymous().call("logout", {"refresh_token": refresh_token})).ok() == {"ok": True}


def _refused(result: Result) -> None:
    assert (result.error, result.message) == ("unauthenticated", REFUSED), result


@FEATURE_SETS
@pytest.mark.parametrize("via", DOORS)
async def test_after_logout_the_access_token_is_refused(auth_app: AppFactory, features: tuple[str, ...], via: Via) -> None:
    async with auth_app(features) as client:
        user = await client.users.create()
        tokens = await _login(client, user.email)
        assert (await _who(client, tokens["access_token"], via)).ok()["id"] == str(user.id)
        await _logout(client, tokens["refresh_token"])
        _refused(await _who(client, tokens["access_token"], via))


@FEATURE_SETS
@pytest.mark.parametrize("via", DOORS)
async def test_the_user_s_other_session_keeps_working(auth_app: AppFactory, features: tuple[str, ...], via: Via) -> None:
    async with auth_app(features) as client:
        user = await client.users.create()
        ended, kept = await _login(client, user.email), await _login(client, user.email)
        await _logout(client, ended["refresh_token"])
        assert (await _who(client, kept["access_token"], via)).ok()["id"] == str(user.id)
        rotated = await _refresh(client, kept["refresh_token"])
        assert (await _who(client, rotated["access_token"], via)).ok()["id"] == str(user.id)


@FEATURE_SETS
async def test_a_rotated_pair_works_and_its_logout_ends_every_access_token_of_the_session(
    auth_app: AppFactory, features: tuple[str, ...]
) -> None:
    async with auth_app(features) as client:
        user = await client.users.create()
        first = await _login(client, user.email)
        rotated = await _refresh(client, first["refresh_token"])
        for token in (first["access_token"], rotated["access_token"]):  # both within their TTL, same session
            assert (await _who(client, token, "rest")).ok()["id"] == str(user.id)
        await _logout(client, rotated["refresh_token"])
        for token in (first["access_token"], rotated["access_token"]):
            _refused(await _who(client, token, "rest"))


@FEATURE_SETS
async def test_a_refresh_after_logout_is_refused_and_the_access_token_stays_refused(
    auth_app: AppFactory, features: tuple[str, ...]
) -> None:
    async with auth_app(features) as client:
        user = await client.users.create()
        tokens = await _login(client, user.email)
        await _logout(client, tokens["refresh_token"])
        refused = await client.anonymous().call("refresh", {"refresh_token": tokens["refresh_token"]})
        assert refused.error == "unauthenticated", refused
        _refused(await _who(client, tokens["access_token"], "rest"))


@FEATURE_SETS
@pytest.mark.parametrize("via", DOORS)
async def test_a_token_without_a_session_is_not_ended_by_a_logout(
    auth_app: AppFactory, features: tuple[str, ...], via: Via
) -> None:
    async with auth_app(features) as client:
        user = await client.users.create()
        tokens = await _login(client, user.email)
        async with context(actor=SEED, org=None):
            found = await User.find_or_fail(user.id)
            unbound = issue_access_token(access_subject(found), generation=found.session_generation or 0)
        await _logout(client, tokens["refresh_token"])
        assert (await _who(client, unbound, via)).ok()["id"] == str(user.id)


async def test_a_session_whose_refresh_token_merely_expired_still_serves_its_access_token(auth_app: AppFactory) -> None:
    """A session ends only when no unrevoked refresh token of it is left: expiry is not looked at (ruling Q2)."""
    async with auth_app() as client:
        user = await client.users.create()
        tokens = await _login(client, user.email)
        table = RefreshToken.__table__
        async with context(actor=SEED, org=None) as ctx:
            await ctx.session.execute(update(table).values(expires_at=datetime(2000, 1, 1)))
        assert (await _who(client, tokens["access_token"], "rest")).ok()["id"] == str(user.id)


async def test_a_session_id_of_another_user_does_not_serve(auth_app: AppFactory) -> None:
    """The join is on the user and the session: a token naming someone else's live session is refused."""
    async with auth_app() as client:
        ada, bob = await client.users.create(), await client.users.create()
        bobs = await _login(client, bob.email)
        session = (await _row(bobs["refresh_token"])).session_id
        assert session is not None
        async with context(actor=SEED, org=None):
            found = await User.find_or_fail(ada.id)
            forged = issue_access_token(access_subject(found), generation=found.session_generation or 0, session=session)
        _refused(await _who(client, forged, "rest"))


# --- what logout answers, and the event it emits -----------------------------------------------------


async def test_logout_emits_credentials_changed_for_the_user_once(auth_app: AppFactory) -> None:
    async with auth_app() as client:
        user = await client.users.create()
        tokens = await _login(client, user.email)
        with captured_events() as events:
            await _logout(client, tokens["refresh_token"])
            await _logout(client, tokens["refresh_token"])  # already revoked: nothing more
        payload = events.assert_emitted(CREDENTIALS_CHANGED, count=1)
        assert payload == {"actor_type": "user", "actor_id": str(user.id)}


async def test_logout_of_an_unknown_token_answers_ok_and_emits_nothing(auth_app: AppFactory) -> None:
    async with auth_app() as client:
        with captured_events() as events:
            await _logout(client, "not-a-refresh-token-anyone-was-given")
        events.assert_not_emitted(CREDENTIALS_CHANGED)


async def test_logout_of_a_rotated_token_answers_ok_and_ends_nothing(auth_app: AppFactory) -> None:
    """A rotated token is revoked already: logging it out finds no live row, so the session goes on."""
    async with auth_app() as client:
        user = await client.users.create()
        first = await _login(client, user.email)
        rotated = await _refresh(client, first["refresh_token"])
        with captured_events() as events:
            await _logout(client, first["refresh_token"])
        events.assert_not_emitted(CREDENTIALS_CHANGED)
        assert (await _who(client, rotated["access_token"], "rest")).ok()["id"] == str(user.id)


async def test_a_session_id_nobody_was_given_does_not_serve(auth_app: AppFactory) -> None:
    """A well-formed `sid` that no refresh token has is refused, like a logged-out one."""
    from bast.auth.tokens import new_session_id

    async with auth_app() as client:
        user = await client.users.create()
        async with context(actor=SEED, org=None):
            found = await User.find_or_fail(user.id)
            forged = issue_access_token(
                access_subject(found), generation=found.session_generation or 0, session=new_session_id()
            )
        _refused(await _who(client, forged, "rest"))


async def test_a_capped_sign_in_keeps_its_session_and_its_cap_across_a_rotation(auth_app: AppFactory) -> None:
    async with auth_app(session_max_age=3600) as client:
        user = await client.users.create()
        first = await _login(client, user.email)
        rotated = await _refresh(client, first["refresh_token"])
        before, after = await _row(first["refresh_token"]), await _row(rotated["refresh_token"])
        assert before.session_expires_at is not None
        assert (after.session_id, after.session_expires_at) == (before.session_id, before.session_expires_at)
        assert _sid(rotated["access_token"]) == before.session_id
