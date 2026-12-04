"""The per-user session marker `users.sessions_valid_after` (Shadow H1, H2).

Refresh refuses every token issued at or before it. A password reset and reuse detection set it to
now, in the transaction of their other writes, with the user row locked: a token issued while they ran
(rotated during the reset's password hash, say, on MySQL and MariaDB under REPEATABLE READ, where the
reset's revocation reads an older snapshot) is refused all the same. The family revocation stays, as
cleanup.
"""

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import event

from bast._context import context, system
from bast.auth import RefreshToken, User, decode_access_token, hash_token
from bast.auth import actions as auth_actions
from bast.auth.actions import Refresh, RequestPasswordReset, ResetPassword
from bast.database import Database
from bast.errors import Unauthenticated
from tests.auth.test_auth_actions import outbox, register, run, token_in

SYSTEM = system("test")
NEW_PASSWORD = "an entirely new passphrase"


async def _marker(user_id: int) -> Any:
    async with context(actor=SYSTEM, org=None):
        return (await User.find_or_fail(user_id)).sessions_valid_after


async def _reset_token() -> str:
    await run(RequestPasswordReset, {"email": "owner@example.com"})
    [message] = outbox()
    return token_in(message.text or "")


async def test_a_token_rotated_during_the_reset_s_password_hash_cannot_refresh(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shadow's H2 reproduction: the attacker rotates the stolen token while argon2 hashes the new
    password (another connection, committed). The reset's own revocation may miss that token (MySQL and
    MariaDB read their snapshot); the marker refuses it."""
    stolen = await register()
    reset_token = await _reset_token()
    real_hash = auth_actions.hash_new_password
    attacker: dict[str, Any] = {}

    async def hash_while_the_attacker_rotates(password: str) -> str:
        attacker.update(await run(Refresh, {"refresh_token": stolen["refresh_token"]}))
        return await real_hash(password)

    monkeypatch.setattr(auth_actions, "hash_new_password", hash_while_the_attacker_rotates)
    assert await run(ResetPassword, {"token": reset_token, "password": NEW_PASSWORD}) == {"ok": True}

    assert attacker["refresh_token"]
    with pytest.raises(Unauthenticated):
        await run(Refresh, {"refresh_token": attacker["refresh_token"]})
    with pytest.raises(Unauthenticated):
        await run(Refresh, {"refresh_token": stolen["refresh_token"]})


async def test_a_reset_sets_the_marker_and_a_new_login_still_refreshes(database: Database) -> None:
    first = await register()
    user_id = decode_access_token(first["access_token"])
    assert await _marker(user_id) is None
    await run(ResetPassword, {"token": await _reset_token(), "password": NEW_PASSWORD})
    marker = await _marker(user_id)
    assert marker is not None
    async with context(actor=SYSTEM, org=None):
        token = await RefreshToken.where(token_hash=hash_token(first["refresh_token"])).first_or_fail()
    assert token.created_at <= marker

    from bast.auth.actions import Login

    fresh = await run(Login, {"email": "owner@example.com", "password": NEW_PASSWORD})
    assert set(await run(Refresh, {"refresh_token": fresh["refresh_token"]})) >= {"refresh_token"}


async def test_the_reset_bumps_the_marker_and_the_password_in_one_update_by_primary_key(database: Database) -> None:
    first = await register()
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
    assert "sessions_valid_after" in updates[0] and "password_hash" in updates[0]
    assert "WHERE users.id =" in updates[0]
    assert await _marker(decode_access_token(first["access_token"])) is not None


@pytest.mark.parametrize(("offset", "refreshes"), [(timedelta(0), False), (timedelta(microseconds=-1), True)])
async def test_refresh_refuses_a_token_issued_at_or_before_the_marker(
    database: Database, offset: timedelta, refreshes: bool
) -> None:
    first = await register()
    user_id = decode_access_token(first["access_token"])
    async with context(actor=SYSTEM, org=None):
        token = await RefreshToken.where(token_hash=hash_token(first["refresh_token"])).first_or_fail()
        user = await User.find_or_fail(user_id)
        user.sessions_valid_after = token.created_at + offset
        await user.save()
    if refreshes:
        assert "refresh_token" in await run(Refresh, {"refresh_token": first["refresh_token"]})
    else:
        with pytest.raises(Unauthenticated):
            await run(Refresh, {"refresh_token": first["refresh_token"]})
        async with context(actor=SYSTEM, org=None):  # a plain refusal: nothing revoked, no reuse path
            assert (await RefreshToken.where(user_id=user_id).get())[0].revoked_at is None


async def test_reuse_detection_sets_the_marker_so_the_thief_is_refused_without_the_cleanup(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    victim = await register()
    user_id = decode_access_token(victim["access_token"])
    thief = await run(Refresh, {"refresh_token": victim["refresh_token"]})

    async def cleanup_delayed(ctx: Any, user_id: int) -> None:
        return None  # the family revocation has not happened (yet)

    monkeypatch.setattr(auth_actions, "_revoke_refresh_tokens", cleanup_delayed)
    with pytest.raises(Unauthenticated):
        await run(Refresh, {"refresh_token": victim["refresh_token"]})  # the victim replays: reuse detected
    assert await _marker(user_id) is not None
    async with context(actor=SYSTEM, org=None):
        live = [t for t in await RefreshToken.where(user_id=user_id).get() if t.revoked_at is None]
    assert len(live) == 1  # the thief's token: not revoked
    with pytest.raises(Unauthenticated):
        await run(Refresh, {"refresh_token": thief["refresh_token"]})
