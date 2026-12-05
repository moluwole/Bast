"""Confirming an email verification token is single-winner on every supported database.

Two confirms of one token race: exactly one verifies the account, the other is refused. The loser waits on
the winner's row lock (PostgreSQL, MySQL, MariaDB, SQL Server) and then reads the row as used, or fails the
`rowcount` guard (SQLite, which has no row locks); either way the account is signed out once and one
confirmation mail is sent.
"""

import asyncio
from typing import Any

import pytest

from bast import settings as bast_settings
from bast._context import context, system
from bast.auth import ConfirmEmail, User
from bast.database import Database
from bast.errors import InvalidInput
from bast.settings import Settings
from tests.auth.test_auth_actions import outbox, register, run, token_in

SYSTEM = system("test")


async def _confirm(token: str) -> Any:
    try:
        return await run(ConfirmEmail, {"token": token})
    except InvalidInput as refused:
        return refused


async def test_concurrent_confirms_one_wins(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bast_settings, "_settings", settings.model_copy(update={"email_verification": "optional"}))
    await register()
    token = token_in(outbox()[0].text or "")
    async with context(actor=SYSTEM, org=None):
        before = await User.where(email="owner@example.com").first_or_fail()

    results = await asyncio.wait_for(
        asyncio.gather(*(asyncio.create_task(_confirm(token), name=f"confirm-{i}") for i in range(2))), timeout=20
    )

    assert not any(isinstance(r, Exception) and not isinstance(r, InvalidInput) for r in results), results
    winners = [r for r in results if r == {"ok": True}]
    losers = [r for r in results if isinstance(r, InvalidInput)]
    assert (len(winners), len(losers)) == (1, 1), results
    assert losers[0].message == "Invalid or expired verification token"
    async with context(actor=SYSTEM, org=None):
        after = await User.where(email="owner@example.com").first_or_fail()
    assert after.email_verified is True
    assert (after.session_generation or 0) == (before.session_generation or 0) + 1  # signed out once
    assert len(outbox()) == 2  # the link, and one confirmation (the loser's rolled back)
