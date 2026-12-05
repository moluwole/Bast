"""A password reset does not deadlock with a new reset request for the same account.

`ResetPassword` spends the account's other unused reset rows. Through the `user_id` index (`UPDATE ... WHERE
user_id = ?`) InnoDB (MySQL, MariaDB, REPEATABLE READ) takes next-key locks: the matching rows and the gap after
them, where a new reset row of the same account goes. A concurrent `RequestPasswordReset` then checks its foreign
key (a shared lock on the user row) and waits on that gap; the reset, going on to lock the user row, waits on the
request: a deadlock (1213). The ids are read first instead and the update goes by primary key: no gap is locked,
the request's insert goes through, and the reset waits for it to commit before it locks the user row.
"""

import asyncio
from typing import Any

import pytest

from bast._context import context, system
from bast.auth import PasswordReset, User
from bast.auth import actions as auth_actions
from bast.auth.actions import Login, RequestPasswordReset, ResetPassword
from bast.database import Database
from bast.errors import Unauthenticated
from tests.auth.test_auth_actions import PASSWORD, outbox, register, run, token_in

SYSTEM = system("test")
NEW_PASSWORD = "an entirely new passphrase"


async def _signs_in(password: str) -> bool:
    try:
        await run(Login, {"email": "owner@example.com", "password": password})
    except Unauthenticated:
        return False
    return True


@pytest.mark.parametrize("unused_resets", [1, 2])
async def test_reset_racing_a_new_reset_request(
    database: Database, monkeypatch: pytest.MonkeyPatch, unused_resets: int
) -> None:
    """The reset has spent the account's unused reset rows (and holds them) when a new reset request for the same
    account inserts its row; only then does the reset go on to the refresh tokens and the user row.

    Both succeed: the password is the new one, the rows the reset saw are spent, and the requested one is not
    (it was not there to spend)."""
    if database.engine.dialect.name == "sqlite":
        pytest.skip("SQLite has one writer at a time: the request cannot write while the reset holds the write")
    await register()
    for _ in range(unused_resets):
        await run(RequestPasswordReset, {"email": "owner@example.com"})
    reset_token = token_in(outbox()[-1].text or "")
    async with context(actor=SYSTEM, org=None):
        user = await User.where(email="owner@example.com").first_or_fail()

    real_sign_out = auth_actions._sign_out_everywhere  # pyright: ignore[reportPrivateUsage]
    started: list[asyncio.Task[Any]] = []

    async def sign_out_once_the_request_inserts(*args: Any, **kwargs: Any) -> bool:
        # The reset rows are spent (and locked): start the request, and give it time to insert its row.
        started.append(asyncio.create_task(run(RequestPasswordReset, {"email": "owner@example.com"}), name="request"))
        await asyncio.sleep(0.5)
        return await real_sign_out(*args, **kwargs)

    monkeypatch.setattr(auth_actions, "_sign_out_everywhere", sign_out_once_the_request_inserts)
    reset = asyncio.create_task(run(ResetPassword, {"token": reset_token, "password": NEW_PASSWORD}), name="reset")
    results = await asyncio.wait_for(asyncio.gather(reset, return_exceptions=True), timeout=30)
    [request] = started
    requested = await asyncio.wait_for(asyncio.gather(request, return_exceptions=True), timeout=30)

    assert results[0] == {"ok": True}, results[0]
    assert requested[0] == {"ok": True}, requested[0]
    async with context(actor=SYSTEM, org=None):
        rows = await PasswordReset.where(user_id=user.id).order_by("id").get()
    assert len(rows) == unused_resets + 1
    assert [row.used_at is None for row in rows] == [False] * unused_resets + [True]
    assert len(outbox()) == unused_resets + 1  # the earlier links and the new one
    assert await _signs_in(NEW_PASSWORD)
    assert not await _signs_in(PASSWORD)
