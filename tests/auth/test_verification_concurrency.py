"""Confirming an email verification token is single-winner on every supported database.

Two confirms of one token race: exactly one verifies the account, the other is refused. The loser waits on
the winner's row lock (PostgreSQL, MySQL, MariaDB, SQL Server) and then reads the row as used, or fails the
`rowcount` guard (SQLite, which has no row locks); either way the account is signed out once and one
confirmation mail is sent.

A confirmed address change racing a password reset (the user has one unused reset link): both lock the reset
rows before the user's refresh tokens and the user row, so one waits for the other, and exactly one succeeds:
a confirmed change voids the reset link, and a password reset cancels the pending change. With several unused
reset links the two can deadlock; the database detects it, one request fails, and the data stays consistent.
"""

import asyncio
from typing import Any

import pytest

from bast import settings as bast_settings
from bast._context import context, system
from bast.auth import ChangeEmail, ConfirmEmail, EmailVerification, PasswordReset, User, verification
from bast.auth import actions as auth_actions
from bast.auth.actions import Login, Refresh, RequestPasswordReset, ResetPassword
from bast.database import Database
from bast.errors import InvalidInput, Unauthenticated
from bast.settings import Settings
from tests.auth.test_auth_actions import PASSWORD, outbox, register, run, token_in, user_actor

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


NEW_EMAIL = "new@example.com"
NEW_PASSWORD = "an entirely new passphrase"


async def _outcome(coroutine: Any) -> Any:
    try:
        return await coroutine
    except InvalidInput as refused:
        return refused


async def _signs_in(email: str, password: str) -> bool:
    try:
        await run(Login, {"email": email, "password": password})
    except Unauthenticated:
        return False
    return True


@pytest.mark.parametrize("first", ["reset", "confirm"])
async def test_confirmed_change_racing_password_reset(
    database: Database, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    """A confirmed change and a password reset (its token requested before the change) at once.

    "reset": both hold their token row before either goes on. The confirm then waits on the reset row the
    reset holds (to void it); the reset finishes (a sign-out everywhere), then the confirm reads the user's new
    session generation under the user lock and is refused: the reset cancelled the change. Voiding the resets
    after the user lock instead would deadlock here: the confirm would hold the user's refresh tokens and row
    while waiting for the reset row, and the reset would hold that row while waiting for them.

    "confirm": the confirm has voided the reset rows when the reset starts; the reset waits for it, then
    reads its row as used and is refused.

    Either way: no deadlock, exactly one succeeds, and the account has the new address (verified) exactly when
    the confirm succeeded, and the new password exactly when the reset did."""
    registered = await register()
    await run(RequestPasswordReset, {"email": "owner@example.com"})
    reset_token = token_in(outbox()[-1].text or "")
    async with context(actor=SYSTEM, org=None):
        before = await User.where(email="owner@example.com").first_or_fail()
    actor = user_actor(before.id)
    await run(ChangeEmail, {"password": PASSWORD, "new_email": NEW_EMAIL}, actor=actor)
    [link] = [m for m in outbox() if m.to == (NEW_EMAIL,)]
    change_token = token_in(link.text or "")

    def reset() -> Any:
        return _outcome(run(ResetPassword, {"token": reset_token, "password": NEW_PASSWORD}))

    def confirm() -> Any:
        return _outcome(run(ConfirmEmail, {"token": change_token}))

    sqlite = database.engine.dialect.name == "sqlite"
    if first == "reset":
        if not sqlite:  # SQLite has one writer at a time: there one action must finish before the other writes
            both_locked = asyncio.Barrier(2)
            real_locked_by_hash = verification.locked_by_hash
            real_hash = auth_actions.hash_new_password

            async def locked_then_wait(*args: Any) -> Any:
                row = await real_locked_by_hash(*args)
                await asyncio.wait_for(both_locked.wait(), timeout=10)
                return row

            async def hash_once_both_locked(password: str) -> str:
                await asyncio.wait_for(both_locked.wait(), timeout=10)
                return await real_hash(password)

            monkeypatch.setattr(verification, "locked_by_hash", locked_then_wait)
            monkeypatch.setattr(auth_actions, "hash_new_password", hash_once_both_locked)
        tasks = [asyncio.create_task(confirm(), name="confirm"), asyncio.create_task(reset(), name="reset")]
        confirmed, reset_result = await asyncio.wait_for(asyncio.gather(*tasks), timeout=30)
    else:
        if sqlite:
            pytest.skip("SQLite has one writer at a time: the reset cannot start while the confirm holds the write")
        real_sign_out = verification._sign_out_everywhere  # pyright: ignore[reportPrivateUsage]
        started: list[asyncio.Task[Any]] = []

        async def sign_out_once_the_reset_waits(*args: Any, **kwargs: Any) -> bool:
            # The reset rows are voided (and locked): start the reset, and give it time to queue on its row.
            started.append(asyncio.create_task(reset(), name="reset"))
            await asyncio.sleep(0.5)
            return await real_sign_out(*args, **kwargs)

        monkeypatch.setattr(verification, "_sign_out_everywhere", sign_out_once_the_reset_waits)
        confirmed = await asyncio.wait_for(confirm(), timeout=30)
        [reset_task] = started
        reset_result = await asyncio.wait_for(reset_task, timeout=30)

    confirm_won = confirmed == {"ok": True}
    reset_won = reset_result == {"ok": True}
    assert confirm_won or (
        isinstance(confirmed, InvalidInput) and confirmed.message == "Invalid or expired verification token"
    ), confirmed
    assert reset_won or (
        isinstance(reset_result, InvalidInput) and reset_result.message == "Invalid or expired reset token"
    ), reset_result
    assert confirm_won or reset_won, (confirmed, reset_result)
    if not sqlite:
        assert confirm_won is not reset_won, (confirmed, reset_result)  # exactly one: each cancels the other
        assert reset_won is (first == "reset")
    # SQLite has no row locks: a reset that read its row before the confirm committed still succeeds after it
    # (its link went to the old address; the existing SQLite limit of ResetPassword). A reset committed first
    # still cancels the change there, so both succeeding means the confirm went first.
    async with context(actor=SYSTEM, org=None):
        after = await User.find_or_fail(before.id)
        unused_resets = await PasswordReset.where(user_id=before.id, used_at=None).count()
    if confirm_won:
        assert (after.email, after.email_verified) == (NEW_EMAIL, True)
    else:
        assert (after.email, after.email_verified) == (before.email, before.email_verified)
    assert (after.session_generation or 0) == (before.session_generation or 0) + int(confirm_won) + int(reset_won)
    assert unused_resets == 0
    assert await _signs_in(after.email, NEW_PASSWORD if reset_won else PASSWORD)
    assert not await _signs_in(after.email, PASSWORD if reset_won else NEW_PASSWORD)
    with pytest.raises(Unauthenticated):
        await run(Refresh, {"refresh_token": registered["refresh_token"]})
