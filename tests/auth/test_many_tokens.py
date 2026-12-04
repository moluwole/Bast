"""Signing out a user with thousands of live refresh tokens works on every database (Cody I-2).

SQL Server takes at most 2100 parameters a statement: one `UPDATE ... WHERE id IN (...)` over every
live id failed there for a user with that many tokens, and the revocation (and with it the reset or
the reuse detection that ran it) was lost. The ids go in batches of at most 1000.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import event, insert

from bast._context import context, system
from bast.auth import RefreshToken, decode_access_token, hash_token
from bast.auth.actions import REVOKE_BATCH, Refresh, RequestPasswordReset, ResetPassword
from bast.database import Database
from bast.errors import Unauthenticated
from tests.auth.test_auth_actions import outbox, register, run, token_in

SYSTEM = system("test")
MANY = 5_000


async def _many_tokens(user_id: int) -> None:
    table = RefreshToken.__table__
    now = datetime.now(UTC)
    rows = [
        {
            "user_id": user_id,
            "token_hash": hash_token(f"bulk-{n}"),
            "expires_at": now + timedelta(days=1),
            "created_at": now,
            "updated_at": now,
        }
        for n in range(MANY)
    ]
    async with context(actor=SYSTEM, org=None) as ctx:
        for start in range(0, MANY, 500):
            await ctx.session.execute(insert(table), rows[start : start + 500])


class _Updates:
    def __init__(self, database: Database) -> None:
        self.engine = database.engine.sync_engine
        self.parameters: list[int] = []

    def _seen(self, conn: Any, cursor: Any, statement: str, parameters: Any, context_: Any, executemany: bool) -> None:
        if " ".join(statement.split()).upper().startswith("UPDATE REFRESH_TOKENS"):
            self.parameters.append(len(parameters) if isinstance(parameters, list | tuple | dict) else 0)

    def __enter__(self) -> "_Updates":
        event.listen(self.engine, "before_cursor_execute", self._seen)
        return self

    def __exit__(self, *exc: object) -> None:
        event.remove(self.engine, "before_cursor_execute", self._seen)


async def _live(user_id: int) -> int:
    async with context(actor=SYSTEM, org=None):
        return len([t for t in await RefreshToken.where(user_id=user_id).get() if t.revoked_at is None])


@pytest.mark.parametrize("path", ["reset", "reuse"])
async def test_signing_out_a_user_with_thousands_of_tokens_revokes_them_all(database: Database, path: str) -> None:
    first = await register()
    user_id = decode_access_token(first["access_token"])
    await _many_tokens(user_id)
    with _Updates(database) as updates:
        if path == "reset":
            await run(RequestPasswordReset, {"email": "owner@example.com"})
            reset_token = token_in(outbox()[0].text or "")
            assert await run(ResetPassword, {"token": reset_token, "password": "an entirely new passphrase"}) == {"ok": True}
        else:
            await run(Refresh, {"refresh_token": first["refresh_token"]})
            with pytest.raises(Unauthenticated):
                await run(Refresh, {"refresh_token": first["refresh_token"]})
    assert await _live(user_id) == 0
    assert updates.parameters and max(updates.parameters) <= REVOKE_BATCH + 3, updates.parameters  # the ids, revoked_at, reason, updated_at


async def test_expired_tokens_are_left_alone(database: Database) -> None:
    first = await register()
    user_id = decode_access_token(first["access_token"])
    async with context(actor=SYSTEM, org=None):
        token = await RefreshToken.where(user_id=user_id).first_or_fail()
        token.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await token.save()
    await run(RequestPasswordReset, {"email": "owner@example.com"})
    await run(ResetPassword, {"token": token_in(outbox()[0].text or ""), "password": "an entirely new passphrase"})
    async with context(actor=SYSTEM, org=None):
        assert (await RefreshToken.where(user_id=user_id).first_or_fail()).revoked_at is None
