"""`LookupInvitation`: what an invitation link is for, read with its token before accepting (17tnw2bwpbn). A live
token's holder sees what the invitation says, and learns nothing about the account beyond what accepting already
tells; every other token gets accept's one refusal."""

from collections.abc import Awaitable, Callable, Iterator
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import update

import bast.organizations.lookup as lookup_module
from bast._context import ANONYMOUS, Actor, context, system
from bast.actions import _registry_snapshot  # pyright: ignore[reportPrivateUsage]
from bast.auth import User, hash_password
from bast.auth.actions import utcnow
from bast.database import Database
from bast.errors import InvalidInput
from bast.organizations import (
    AcceptInvitation,
    CancelInvitation,
    DeliveryStatus,
    Invitation,
    InviteMember,
    LookupInvitation,
    Membership,
    Organization,
)
from tests.auth.test_auth_actions import PASSWORD, _owner_org, outbox, run, token_in, user_actor  # pyright: ignore[reportPrivateUsage]

SYSTEM = system("test")
EMAIL = "clara@example.com"


@pytest.fixture(autouse=True)
def _own_registry() -> Iterator[None]:
    with _registry_snapshot():
        yield


async def _invited(role: str = "clerk") -> tuple[Actor, int, str]:
    """An organization ("Acme Corp") with an open invitation to `EMAIL`: its owner, its id and the mailed token."""
    owner_id, org_id = await _owner_org()
    owner = user_actor(owner_id, "owner")
    await run(InviteMember, {"email": EMAIL, "role": role}, actor=owner, org=org_id)
    return owner, org_id, token_in(outbox()[-1].text or "")


async def _set(**values: Any) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        await ctx.session.execute(update(Invitation.__table__).values(**values))


async def _account(**values: Any) -> int:
    async with context(actor=SYSTEM, org=None):
        user = User(email=EMAIL, password_hash=hash_password(PASSWORD), name="Clara", **values)
        await user.save()
        return user.id


async def _rows() -> tuple[list[dict[str, Any]], int, int]:
    async with context(actor=SYSTEM, org=None) as ctx:
        invitations = (await ctx.session.execute(Invitation.__table__.select())).mappings().all()
        return [dict(row) for row in invitations], await User.where().count(), await Membership.where().count()


# --- a live token -------------------------------------------------------------------------------------------------


async def test_a_live_token_answers_what_the_invitation_says(database: Database) -> None:
    _, _, token = await _invited()
    [stored], _, _ = await _rows()

    found = await run(LookupInvitation, {"token": token})

    assert found == {
        "organization": "Acme Corp",
        "email": EMAIL,
        "role": "clerk",
        "expires_at": stored["expires_at"],
        "has_account": False,
        "details": {},
    }
    assert isinstance(found["expires_at"], datetime)


async def test_looking_writes_nothing_and_the_link_still_accepts(database: Database) -> None:
    _, org_id, token = await _invited()
    before = await _rows()

    await run(LookupInvitation, {"token": token})
    await run(LookupInvitation, {"token": token})

    assert await _rows() == before
    accepted = await run(AcceptInvitation, {"token": token, "password": PASSWORD, "name": "Clara"})
    assert accepted == {"ok": True, "organization_id": org_id}


async def test_has_account_follows_the_account(database: Database) -> None:
    _, _, token = await _invited()
    assert (await run(LookupInvitation, {"token": token}))["has_account"] is False
    await _account()
    assert (await run(LookupInvitation, {"token": token}))["has_account"] is True


async def test_the_answer_is_the_same_whoever_is_signed_in(database: Database) -> None:
    owner, _, token = await _invited()
    clara = user_actor(await _account())
    answers = [await run(LookupInvitation, {"token": token}, actor=actor) for actor in (ANONYMOUS, owner, clara)]
    assert answers[0] == answers[1] == answers[2]


# --- every state, against accept ----------------------------------------------------------------------------------


async def _nothing(owner: Actor, org_id: int, token: str) -> None: ...


async def _registered(owner: Actor, org_id: int, token: str) -> None:
    await _account()


async def _disabled(owner: Actor, org_id: int, token: str) -> None:
    await _account(is_active=False)


async def _deleted_account(owner: Actor, org_id: int, token: str) -> None:
    """A soft-deleted account, by flag: the invitation itself stays open."""
    user_id = await _account()
    async with context(actor=SYSTEM, org=None) as ctx:
        await ctx.session.execute(update(User.__table__).where(User.__table__.c.id == user_id).values(is_deleted=True))


async def _held(owner: Actor, org_id: int, token: str) -> None:
    await _set(delivery_status=DeliveryStatus.HELD)


async def _awaiting_receipt(owner: Actor, org_id: int, token: str) -> None:
    await _set(expires_at=None)


async def _expired(owner: Actor, org_id: int, token: str) -> None:
    await _set(expires_at=utcnow() - timedelta(seconds=1))


async def _cancelled(owner: Actor, org_id: int, token: str) -> None:
    async with context(actor=SYSTEM, org=None):
        invitation = await Invitation.where().first_or_fail()
    await run(CancelInvitation, {"invitation_id": invitation.id}, actor=owner, org=org_id)


async def _accepted(owner: Actor, org_id: int, token: str) -> None:
    await run(AcceptInvitation, {"token": token, "password": PASSWORD, "name": "Clara"})


async def _resent(owner: Actor, org_id: int, token: str) -> None:
    from bast.organizations import ResendInvitation

    await _set(last_delivered_at=utcnow() - timedelta(hours=1))  # past the cooldown
    async with context(actor=SYSTEM, org=None):
        invitation = await Invitation.where().first_or_fail()
    await run(ResendInvitation, {"invitation_id": invitation.id}, actor=owner, org=org_id)


async def _unknown(owner: Actor, org_id: int, token: str) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        await ctx.session.execute(Invitation.__table__.delete())


async def _organization_deleted(owner: Actor, org_id: int, token: str) -> None:
    async with context(actor=SYSTEM, org=None):
        await (await Organization.find_or_fail(org_id)).soft_delete()


type _State = Callable[[Actor, int, str], Awaitable[None]]
LIVE: dict[str, tuple[_State, bool]] = {"open": (_nothing, False), "open, registered": (_registered, True)}
NO_ACCOUNT_TO_USE: dict[str, _State] = {"account disabled": _disabled, "account deleted": _deleted_account}
DEAD: dict[str, _State] = {
    "held": _held,
    "awaiting its receipt": _awaiting_receipt,
    "expired": _expired,
    "cancelled": _cancelled,
    "accepted": _accepted,
    "resent": _resent,
    "unknown": _unknown,
    "organization deleted": _organization_deleted,
}


async def _refusal(action: Any, token: str) -> tuple[str, Any]:
    with pytest.raises(InvalidInput) as raised:
        await run(action, {"token": token})
    return str(raised.value), raised.value.details


@pytest.mark.parametrize("state", LIVE)
async def test_a_live_token_is_one_accept_would_take(database: Database, state: str) -> None:
    """Accept, sent the token alone, gets past the invitation to asking for the account's proof or a new account's
    fields: which of the two is what `has_account` says."""
    reach, registered = LIVE[state]
    owner, org_id, token = await _invited()
    await reach(owner, org_id, token)

    found = await run(LookupInvitation, {"token": token})
    _, details = await _refusal(AcceptInvitation, token)

    asked = {name: entries[0]["code"] for name, entries in details.items()}
    assert asked == ({"password": "proof_required"} if registered else {"password": "missing", "name": "missing"})
    assert found["has_account"] is registered


@pytest.mark.parametrize("state", {**NO_ACCOUNT_TO_USE, **DEAD})
async def test_a_refused_token_is_refused_exactly_as_accept_refuses_it(database: Database, state: str) -> None:
    owner, org_id, token = await _invited()
    await {**NO_ACCOUNT_TO_USE, **DEAD}[state](owner, org_id, token)

    refused = await _refusal(LookupInvitation, token)

    assert refused == await _refusal(AcceptInvitation, token)
    code = "account_disabled" if state in NO_ACCOUNT_TO_USE else "invalid_or_expired"
    assert refused[1]["token"][0]["code"] == code
    assert not any(told in str(refused) for told in (EMAIL, "clerk", "Acme"))


@pytest.mark.parametrize("state", DEAD)
async def test_a_dead_token_of_a_disabled_account_tells_nothing_of_the_account(database: Database, state: str) -> None:
    owner, org_id, token = await _invited()
    await DEAD[state](owner, org_id, token)
    async with context(actor=SYSTEM, org=None) as ctx:
        if await User.where(email=EMAIL).first() is None:
            await User(email=EMAIL, password_hash=hash_password(PASSWORD), name="Clara").save()
        await ctx.session.execute(update(User.__table__).where(User.__table__.c.email == EMAIL).values(is_active=False))

    _, details = await _refusal(LookupInvitation, token)
    assert details["token"][0]["code"] == "invalid_or_expired"


async def test_an_organization_deleted_between_the_reads_is_refused(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, org_id, token = await _invited()
    real = lookup_module._open_invitation  # pyright: ignore[reportPrivateUsage]

    async def deleted_after(*args: Any) -> Invitation:
        found = await real(*args)
        async with context(actor=SYSTEM, org=None):
            await (await Organization.find_or_fail(org_id)).soft_delete()
        return found

    monkeypatch.setattr(lookup_module, "_open_invitation", deleted_after)
    message, details = await _refusal(LookupInvitation, token)
    assert (message, details["token"][0]["code"]) == ("Invalid or expired invitation", "invalid_or_expired")
