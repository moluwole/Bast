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
from bast.auth import ConfirmEmail, EmailVerification, User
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


async def test_concurrent_registrations_both_mail_a_link(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two new accounts registering at once both get a link. Superseding earlier links reads their ids first and
    updates by primary key: an UPDATE through the `user_id` index that matched nothing would leave a gap lock on
    MySQL and MariaDB, and the two registrations' inserts into that gap would deadlock (1213)."""
    monkeypatch.setattr(bast_settings, "_settings", settings.model_copy(update={"email_verification": "required"}))
    if database.engine.dialect.name != "sqlite":
        # Both registrations reach the insert of their link only once both have superseded earlier links: the
        # interleaving in which gap locks taken by the supersede step would deadlock the inserts. (SQLite has
        # one writer at a time, so there the first registration must finish before the second can write.)
        both_superseded = asyncio.Barrier(2)
        save = EmailVerification.save

        async def save_once_both_superseded(self: EmailVerification) -> None:
            await asyncio.wait_for(both_superseded.wait(), timeout=10)
            await save(self)

        monkeypatch.setattr(EmailVerification, "save", save_once_both_superseded)

    results = await asyncio.wait_for(
        asyncio.gather(
            *(
                asyncio.create_task(register(f"user{i}@example.com", f"Org {i}"), name=f"register-{i}")
                for i in range(2)
            ),
            return_exceptions=True,
        ),
        timeout=30,
    )

    assert all(isinstance(r, dict) and r["verification"] == "sent" for r in results), results
    assert sorted(m.to for m in outbox()) == [("user0@example.com",), ("user1@example.com",)]
