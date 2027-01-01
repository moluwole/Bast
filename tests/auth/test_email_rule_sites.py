"""A new address (Register, InviteMember, ChangeEmail's `new_email`) must pass Bast's default rule (`clean_email`) and the
mail rule; an address already on an account keeps signing in and getting reset mail under today's rule."""

from typing import Any

import pytest

from bast.actions import Action, spec_for
from bast.auth import ChangeEmail, Login, Register, RequestPasswordReset, User, decode_access_token, hash_password
from bast._context import ANONYMOUS, Actor, context, system
from bast.database import Database
from bast.errors import InvalidInput
from bast.organizations import InviteMember
from bast.pipeline import run_action
from tests.auth.test_auth_actions import outbox

SYSTEM = system("test")
PASSWORD = "correct horse battery staple"
# Accepted by the mail rule alone, refused by Bast's default rule.
NEWLY_REFUSED = ["a@intranet", "a@x.c0", "a@x.c", "a@exa_mple.com", "a@-x.com", "a@x-.com", "a@example.com.", "josé@example.com", "ſam@x.com", "ıd@x.com"]
# Accepted by Bast's default rule, refused by the mail rule.
UNMAILABLE = ['"ab"@example.com', "a@[127.0.0.1]"]


async def run(action: type[Action], payload: dict[str, Any], *, actor: Actor = ANONYMOUS, org: int | None = None) -> Any:
    return await run_action(spec_for(action), payload, actor=actor, organization_id=org, via="internal")


def owner(user_id: int) -> Actor:
    return Actor(type="user", id=str(user_id), roles=frozenset({"owner"}))


async def register(email: str) -> dict[str, Any]:
    return await run(Register, {"email": email, "password": PASSWORD, "name": "Owner", "organization_name": "Acme"})


@pytest.mark.parametrize("email", NEWLY_REFUSED + UNMAILABLE)
async def test_register_refuses_the_address(database: Database, email: str) -> None:
    with pytest.raises(InvalidInput):
        await register(email)
    async with context(actor=SYSTEM, org=None):
        assert await User.with_deleted().get() == []


@pytest.mark.parametrize("email", ["a@localhost", "Ada@Bücher.DE", "a@xn--bcher-kva.de", " A@X.COM "])
async def test_register_accepts_and_lower_cases(database: Database, email: str) -> None:
    await register(email)
    async with context(actor=SYSTEM, org=None):
        assert [user.email for user in await User.where().get()] == [email.strip().lower()]


@pytest.mark.parametrize("email", NEWLY_REFUSED + UNMAILABLE)
async def test_an_invitation_refuses_the_address(database: Database, email: str) -> None:
    result = await register("owner@example.com")
    actor, org = owner(decode_access_token(result["access_token"])), result["organization_id"]
    with pytest.raises(InvalidInput):
        await run(InviteMember, {"email": email, "role": "member"}, actor=actor, org=org)


@pytest.mark.parametrize("email", NEWLY_REFUSED + UNMAILABLE)
async def test_change_email_refuses_the_new_address(database: Database, email: str) -> None:
    result = await register("owner@example.com")
    actor = owner(decode_access_token(result["access_token"]))
    with pytest.raises(InvalidInput):
        await run(ChangeEmail, {"password": PASSWORD, "new_email": email}, actor=actor)


async def test_an_existing_account_at_a_now_refused_address_signs_in_and_gets_reset_mail(database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        await User(email="a@intranet", password_hash=hash_password(PASSWORD), name="Old").save()
    assert "access_token" in await run(Login, {"email": "A@Intranet", "password": PASSWORD})
    assert await run(RequestPasswordReset, {"email": "a@intranet"}) == {"ok": True}
    assert [message.to for message in outbox()] == [("a@intranet",)]
