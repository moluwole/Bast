"""The per-user session generation `users.session_generation` (round 2: Shadow NF-1..NF-3, Cody N-2).

Every refresh token and access token carries the generation it was issued in. Signing a user out
everywhere (a password reset, refresh-token reuse) increments it under the user row's lock, in the same
UPDATE as the sign-out's other user writes. A refresh token or an access token of another generation is
refused (the same 401). No clock is involved, so a skewed clock between app hosts changes nothing. Login
issues tokens only under the user row's lock, after checking that the locked row still has the password
hash it verified: a login racing a reset with the old password gets the same 401.
"""

import asyncio
import os
import sys
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import event, update

from bast import Bast, Settings

from bast._context import context, system
from bast.auth import RefreshToken, User, decode_access_token, hash_token
from bast.auth import actions as auth_actions
from bast.auth.actions import Login, Refresh, RequestPasswordReset, ResetPassword
from bast.auth.tokens import decode_access_claims
from bast.database import Database
from bast.database import engine as bast_db
from bast.errors import Unauthenticated
from bast.models import base as model_base
from bast.models import registry
from tests.auth.test_auth_actions import PASSWORD, outbox, register, run, token_in
from tests.conftest import ALL_FEATURES

SYSTEM = system("test")
EMAIL = "owner@example.com"
NEW_PASSWORD = "an entirely new passphrase"


async def _generation(user_id: int) -> int | None:
    async with context(actor=SYSTEM, org=None):
        return (await User.find_or_fail(user_id)).session_generation


async def _reset_token() -> str:
    await run(RequestPasswordReset, {"email": EMAIL})
    [message] = outbox()
    return token_in(message.text or "")


async def _refreshes(refresh_token: str) -> bool:
    try:
        await run(Refresh, {"refresh_token": refresh_token})
    except Unauthenticated:
        return False
    return True


async def test_a_token_rotated_during_the_reset_s_password_hash_cannot_refresh(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shadow's H2 reproduction (MySQL/MariaDB REPEATABLE READ): the rotated token is refused."""
    stolen = await register()
    reset_token = await _reset_token()
    real_hash = auth_actions.hash_new_password
    attacker: dict[str, Any] = {}

    async def hash_while_the_attacker_rotates(password: str) -> str:
        attacker.update(await run(Refresh, {"refresh_token": stolen["refresh_token"]}))
        return await real_hash(password)

    monkeypatch.setattr(auth_actions, "hash_new_password", hash_while_the_attacker_rotates)
    assert await run(ResetPassword, {"token": reset_token, "password": NEW_PASSWORD}) == {"ok": True}
    assert not await _refreshes(attacker["refresh_token"])
    assert not await _refreshes(stolen["refresh_token"])


async def test_a_login_with_the_old_password_racing_the_reset_gets_no_session(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shadow NF-1: the reset commits while argon2 verifies the old password; that login is refused."""
    await register()
    reset_token = await _reset_token()
    real_verify = auth_actions._verify  # pyright: ignore[reportPrivateUsage]
    done: dict[str, Any] = {}

    async def verify_while_the_victim_resets(password: str, password_hash: str) -> bool:
        ok = await real_verify(password, password_hash)
        if not done:
            done["reset"] = await run(ResetPassword, {"token": reset_token, "password": NEW_PASSWORD})
        return ok

    monkeypatch.setattr(auth_actions, "_verify", verify_while_the_victim_resets)
    with pytest.raises(Unauthenticated):
        await run(Login, {"email": EMAIL, "password": PASSWORD})
    monkeypatch.setattr(auth_actions, "_verify", real_verify)
    assert done["reset"] == {"ok": True}
    with pytest.raises(Unauthenticated):
        await run(Login, {"email": EMAIL, "password": PASSWORD})
    assert "refresh_token" in await run(Login, {"email": EMAIL, "password": NEW_PASSWORD})


async def test_a_skewed_issuer_clock_changes_nothing(database: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """Shadow NF-2: the thief's rotation runs on a host whose clock is 50 ms ahead; no clock decides."""
    stolen = await register()
    reset_token = await _reset_token()
    real_hash, real_now = auth_actions.hash_new_password, model_base._utcnow  # pyright: ignore[reportPrivateUsage]
    attacker: dict[str, Any] = {}

    async def hash_then_rotate_on_a_fast_host(password: str) -> str:
        hashed = await real_hash(password)
        attacker.update(await run(Refresh, {"refresh_token": stolen["refresh_token"]}))
        table = RefreshToken.__table__
        async with context(actor=system("skew"), org=None) as ctx:
            await ctx.session.execute(
                update(table)
                .where(table.c.token_hash == hash_token(attacker["refresh_token"]))
                .values(created_at=real_now() + timedelta(milliseconds=50))
            )
        return hashed

    monkeypatch.setattr(auth_actions, "hash_new_password", hash_then_rotate_on_a_fast_host)
    assert await run(ResetPassword, {"token": reset_token, "password": NEW_PASSWORD}) == {"ok": True}
    assert not await _refreshes(attacker["refresh_token"])


async def test_a_rotation_between_the_cleanup_and_the_user_lock_gets_no_session(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shadow's second skew case: the thief tries to rotate after the cleanup read its ids and before the
    user lock (the reuse-detection follow-up has the same shape). The cleanup has locked the stolen token,
    so the rotation waits for the reset to commit, then finds the token revoked: refused, and no token it
    could have got refreshes."""
    if database.engine.dialect.name == "sqlite":
        pytest.skip("SQLite has one writer: no rotation can run while the reset's transaction has written")
    stolen = await register()
    reset_token = await _reset_token()
    real_locked = auth_actions.locked_user
    attacker: list[asyncio.Task[Any]] = []

    async def rotate_first(ctx: Any, user_id: int) -> Any:
        if not attacker:
            attacker.append(asyncio.create_task(_attempt(stolen["refresh_token"])))
            await asyncio.sleep(0.3)  # the rotation reaches the database and queues on the token's lock
        return await real_locked(ctx, user_id)

    monkeypatch.setattr(auth_actions, "locked_user", rotate_first)
    assert await run(ResetPassword, {"token": reset_token, "password": NEW_PASSWORD}) == {"ok": True}
    monkeypatch.setattr(auth_actions, "locked_user", real_locked)
    outcome = await asyncio.wait_for(attacker[0], timeout=30)
    assert isinstance(outcome, Unauthenticated), outcome


async def _attempt(refresh_token: str) -> Any:
    try:
        return await run(Refresh, {"refresh_token": refresh_token})
    except Unauthenticated as refused:
        return refused


async def test_tokens_carry_the_generation_and_a_reset_moves_it_on(database: Database) -> None:
    first = await register()
    user_id = decode_access_token(first["access_token"])
    assert decode_access_claims(first["access_token"]) == (user_id, 0)
    async with context(actor=SYSTEM, org=None):
        stored = await RefreshToken.where(token_hash=hash_token(first["refresh_token"])).first_or_fail()
    assert stored.generation == 0
    await run(ResetPassword, {"token": await _reset_token(), "password": NEW_PASSWORD})
    assert await _generation(user_id) == 1
    fresh = await run(Login, {"email": EMAIL, "password": NEW_PASSWORD})
    assert decode_access_claims(fresh["access_token"]) == (user_id, 1)
    rotated = await run(Refresh, {"refresh_token": fresh["refresh_token"]})
    assert decode_access_claims(rotated["access_token"]) == (user_id, 1)


async def test_the_reset_bumps_the_generation_and_the_password_in_one_update_by_primary_key(database: Database) -> None:
    await register()
    token = await _reset_token()
    updates: list[str] = []

    def seen(conn: Any, cursor: Any, statement: str, parameters: Any, context_: Any, executemany: bool) -> None:
        if " ".join(statement.split()).upper().startswith("UPDATE USERS"):
            updates.append(" ".join(statement.split()))

    engine = database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", seen)
    try:
        await run(ResetPassword, {"token": token, "password": NEW_PASSWORD})
    finally:
        event.remove(engine, "before_cursor_execute", seen)
    assert len(updates) == 1, updates
    assert "session_generation" in updates[0] and "password_hash" in updates[0]
    assert "WHERE users.id =" in updates[0]


async def test_a_refresh_token_of_another_generation_is_refused_without_the_reuse_path(database: Database) -> None:
    first = await register()
    user_id = decode_access_token(first["access_token"])
    async with context(actor=SYSTEM, org=None):
        user = await User.find_or_fail(user_id)
        user.session_generation = 3
        await user.save()
    assert not await _refreshes(first["refresh_token"])
    async with context(actor=SYSTEM, org=None):  # a plain refusal: nothing revoked
        assert (await RefreshToken.where(user_id=user_id).get())[0].revoked_at is None
        assert (await User.find_or_fail(user_id)).session_generation == 3


async def test_reuse_detection_moves_the_generation_so_the_thief_is_refused_without_the_cleanup(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    victim = await register()
    user_id = decode_access_token(victim["access_token"])
    thief = await run(Refresh, {"refresh_token": victim["refresh_token"]})

    async def cleanup_delayed(ctx: Any, user_id: int) -> None:
        return None

    monkeypatch.setattr(auth_actions, "_revoke_refresh_tokens", cleanup_delayed)
    with pytest.raises(Unauthenticated):
        await run(Refresh, {"refresh_token": victim["refresh_token"]})
    assert await _generation(user_id) == 1
    assert not await _refreshes(thief["refresh_token"])


@pytest.fixture
async def client(tmp_path: Path, fresh_process: None) -> AsyncIterator[httpx.AsyncClient]:
    sys.modules.pop("tests.apps.minishop", None)
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/generation.db"
    settings = Settings(
        database_url=url, app_key=SecretStr("generation-tests-secret-key-32-bytes"), mail_mailer="memory"
    )
    app = Bast(modules=["tests.apps.minishop"], features=ALL_FEATURES, settings=settings)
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


async def test_an_access_token_issued_before_a_reset_is_refused_right_after_it(client: httpx.AsyncClient) -> None:
    """Shadow NF-3: the access token stops working on the next request, not when its TTL ends; with and
    without an organization header (the two account checks)."""
    registered = await client.post(
        "/api/auth/register",
        json={"email": EMAIL, "password": PASSWORD, "name": "Owner", "organization_name": "Acme"},
    )
    first = registered.json()
    bearer = {"Authorization": f"Bearer {first['access_token']}"}
    in_org = {**bearer, "X-Organization": str(first["organization_id"])}
    assert (await client.post("/api/me", headers=bearer)).status_code == 200
    assert (await client.post("/api/me", headers=in_org)).status_code == 200

    assert (await client.post("/api/auth/password-reset/request", json={"email": EMAIL})).status_code == 200
    token = token_in(outbox()[-1].text or "")
    reset = await client.post("/api/auth/password-reset/confirm", json={"token": token, "password": NEW_PASSWORD})
    assert reset.status_code == 200, reset.text

    assert (await client.post("/api/me", headers=bearer)).status_code == 401
    assert (await client.post("/api/me", headers=in_org)).status_code == 401
    fresh = (await client.post("/api/auth/login", json={"email": EMAIL, "password": NEW_PASSWORD})).json()
    assert (await client.post("/api/me", headers={"Authorization": f"Bearer {fresh['access_token']}"})).status_code == 200
