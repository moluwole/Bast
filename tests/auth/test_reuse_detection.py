"""What counts as refresh-token reuse (round 3, Cody's probe; it predates this branch).

A revoked token says why it was revoked: rotated (Refresh), logout, or sign_out (a reset or reuse
detection revoking the family). Only a token revoked by rotation, of the user's current session
generation and not yet expired, is reuse: someone else rotated it, so the family is revoked and the
generation moves on. Anything else is a plain 401, with no sign-out: a thief replaying a pre-reset token
cannot keep signing the victim out, and a client that refreshes a token it logged out does not end the
user's other sessions.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import update

from bast._context import context, system
from bast.auth import RefreshToken, decode_access_token, hash_token
from bast.auth.actions import Login, Logout, Refresh, ResetPassword
from bast.database import Database
from bast.errors import Unauthenticated
from tests.auth.test_auth_actions import PASSWORD, register, run
from tests.auth.test_session_generation import EMAIL, NEW_PASSWORD, _generation, _refreshes, _reset_token

SYSTEM = system("test")


async def _stored(refresh_token: str) -> Any:
    async with context(actor=SYSTEM, org=None):
        return await RefreshToken.where(token_hash=hash_token(refresh_token)).first_or_fail()


@pytest.mark.parametrize("rotated_first", [False, True])
async def test_replaying_a_pre_reset_token_leaves_the_new_session_alone(database: Database, rotated_first: bool) -> None:
    old = await register()
    user_id = decode_access_token(old["access_token"])
    if rotated_first:  # the old token was rotated before the reset (revoked as "rotated", generation 0)
        await run(Refresh, {"refresh_token": old["refresh_token"]})
    await run(ResetPassword, {"token": await _reset_token(), "password": NEW_PASSWORD})
    fresh = await run(Login, {"email": EMAIL, "password": NEW_PASSWORD})
    assert await _generation(user_id) == 1
    for _ in range(3):
        assert not await _refreshes(old["refresh_token"])
    assert await _generation(user_id) == 1  # no sign-out
    assert await _refreshes(fresh["refresh_token"])


async def test_refreshing_a_logged_out_token_does_not_sign_out_other_devices(database: Database) -> None:
    phone = await register()
    user_id = decode_access_token(phone["access_token"])
    laptop = await run(Login, {"email": EMAIL, "password": PASSWORD})
    await run(Logout, {"refresh_token": phone["refresh_token"]})
    assert (await _stored(phone["refresh_token"])).revoked_reason == "logout"
    assert not await _refreshes(phone["refresh_token"])
    assert await _generation(user_id) == 0
    assert await _refreshes(laptop["refresh_token"])


async def test_genuine_reuse_still_revokes_the_family_and_moves_the_generation_on(database: Database) -> None:
    first = await register()
    user_id = decode_access_token(first["access_token"])
    rotated = await run(Refresh, {"refresh_token": first["refresh_token"]})
    assert (await _stored(first["refresh_token"])).revoked_reason == "rotated"
    with pytest.raises(Unauthenticated):
        await run(Refresh, {"refresh_token": first["refresh_token"]})
    assert await _generation(user_id) == 1
    assert (await _stored(rotated["refresh_token"])).revoked_reason == "sign_out"
    assert not await _refreshes(rotated["refresh_token"])


async def test_an_expired_rotated_token_is_not_reuse(database: Database) -> None:
    first = await register()
    user_id = decode_access_token(first["access_token"])
    rotated = await run(Refresh, {"refresh_token": first["refresh_token"]})
    async with context(actor=SYSTEM, org=None):
        token = await RefreshToken.where(token_hash=hash_token(first["refresh_token"])).first_or_fail()
        token.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await token.save()
    assert not await _refreshes(first["refresh_token"])
    assert await _generation(user_id) == 0
    assert await _refreshes(rotated["refresh_token"])


async def _forget_the_reason(refresh_token: str) -> None:
    """As a token rotated before the upgrade that added `revoked_reason`: revoked, with no reason stored."""
    table = RefreshToken.__table__
    async with context(actor=SYSTEM, org=None) as ctx:
        await ctx.session.execute(
            update(table).where(table.c.token_hash == hash_token(refresh_token)).values(revoked_reason=None)
        )


async def test_a_revoked_token_with_no_reason_in_the_current_generation_is_reuse(database: Database) -> None:
    """Shadow N-1: a NULL reason (rotated before the upgrade) counts as rotated, so replaying it signs out."""
    first = await register()
    user_id = decode_access_token(first["access_token"])
    rotated = await run(Refresh, {"refresh_token": first["refresh_token"]})
    await _forget_the_reason(first["refresh_token"])
    assert (await _stored(first["refresh_token"])).revoked_reason is None
    with pytest.raises(Unauthenticated):
        await run(Refresh, {"refresh_token": first["refresh_token"]})
    assert await _generation(user_id) == 1
    assert (await _stored(rotated["refresh_token"])).revoked_reason == "sign_out"
    assert not await _refreshes(rotated["refresh_token"])


async def test_a_revoked_token_with_no_reason_from_an_older_generation_is_a_plain_refusal(database: Database) -> None:
    old = await register()
    user_id = decode_access_token(old["access_token"])
    await run(Refresh, {"refresh_token": old["refresh_token"]})
    await _forget_the_reason(old["refresh_token"])
    await run(ResetPassword, {"token": await _reset_token(), "password": NEW_PASSWORD})
    fresh = await run(Login, {"email": EMAIL, "password": NEW_PASSWORD})
    assert await _generation(user_id) == 1
    assert not await _refreshes(old["refresh_token"])
    assert await _generation(user_id) == 1  # no sign-out
    assert await _refreshes(fresh["refresh_token"])
