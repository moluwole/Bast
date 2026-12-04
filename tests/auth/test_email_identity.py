"""An email address is one exact value on every database (Shadow M1, Cody M-3).

SQL Server's default comparison (`Latin1_General_100_CS_AS_SC`) treats full-width and half-width
letters, hiragana and katakana, a soft hyphen and no character, `ß` and `ss`, and canonically
equivalent spellings as equal. A unique or indexed string column there now uses a binary collation,
so none of these variants finds the stored address or collides with it. Account mail goes to the
stored address, never to the one typed in the request.
"""

from typing import Any

import pytest

from bast._context import context, system
from bast.auth import User
from bast.auth import actions as auth_actions
from bast.auth.actions import RequestPasswordReset
from bast.database import Database
from tests.auth.test_auth_actions import outbox, register, run

SYSTEM = system("test")

VARIANTS = [
    pytest.param("owner@example.com", "ｏwner@example.com", id="full-width"),
    pytest.param("owner@example.com", "own­er@example.com", id="soft-hyphen"),
    pytest.param("あいう@example.com", "アイウ@example.com", id="kana"),
    pytest.param("strasse@example.com", "straße@example.com", id="sharp-s"),
    pytest.param("ownér@example.com", "ownér@example.com", id="canonical-equivalent"),
]


@pytest.mark.parametrize(("stored", "variant"), VARIANTS)
async def test_a_variant_of_a_stored_email_is_another_address(database: Database, stored: str, variant: str) -> None:
    async with context(actor=SYSTEM, org=None):
        await User(email=stored, password_hash="x", name="Owner").save()

    assert await run(RequestPasswordReset, {"email": variant}) == {"ok": True}
    assert outbox() == []  # nothing mailed: not to the variant, not to the stored address

    async with context(actor=SYSTEM, org=None):
        assert await User.where(email=variant).first() is None
        await User(email=variant, password_hash="x", name="Variant").save()  # no unique-key collision
    async with context(actor=SYSTEM, org=None):
        assert sorted(user.email for user in await User.query().get()) == sorted([stored, variant])


async def test_reset_mail_goes_to_the_stored_address_not_the_one_typed(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever the lookup equates (a database collation, say), the mail goes to `user.email`."""
    await register("owner@example.com")
    find = auth_actions.user_by_email

    async def lenient(email: str) -> Any:
        return await find("owner@example.com" if email.startswith("owner") else email)

    monkeypatch.setattr(auth_actions, "user_by_email", lenient)
    assert await run(RequestPasswordReset, {"email": "OWNER+typed@example.com"}) == {"ok": True}
    [message] = outbox()
    assert message.to == ("owner@example.com",)
