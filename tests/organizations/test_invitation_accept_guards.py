"""The accept guards of design 17tnw2buww3, 3.7: a cancelled or held invitation, and one with no expiry yet, is refused
with the one "Invalid or expired invitation" answer, and the spend itself re-asserts the token, the cancel, the
expiry and the role, so a cancel, resend or edit that commits between accept's read and its spend wins (SQLite has no row locks)."""

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import update

from bast._context import context, system
from bast.auth import User
from bast.auth.actions import utcnow
from bast.database import Database
from bast.errors import InvalidInput
from bast.organizations import AcceptInvitation, Invitation, InviteMember, Membership
from bast.organizations import actions as organization_actions
from bast.organizations.models import DeliveryStatus
from tests.auth.test_auth_actions import PASSWORD, _owner_org, outbox, run, token_in, user_actor  # pyright: ignore[reportPrivateUsage]

SYSTEM = system("test")


async def _invite() -> str:
    owner_id, org_id = await _owner_org()
    await run(InviteMember, {"email": "new@example.com", "role": "member"}, actor=user_actor(owner_id, "owner"), org=org_id)
    return token_in(outbox()[-1].text or "")


async def _set(**values: Any) -> None:
    table = Invitation.__table__
    async with context(actor=SYSTEM, org=None) as ctx:
        await ctx.session.execute(update(table).values(**values))


async def _accept(token: str) -> Any:
    return await run(AcceptInvitation, {"token": token, "password": PASSWORD, "name": "New"})


def _refused(error: InvalidInput) -> None:
    assert error.message == "Invalid or expired invitation"
    assert error.details == {"token": [{"code": "invalid_or_expired", "message": "Invalid or expired"}]}


async def test_a_new_invitation_has_a_delivery_status(database: Database) -> None:
    await _invite()
    async with context(actor=SYSTEM, org=None):
        [invitation] = await Invitation.where().get()
    assert invitation.delivery_status == DeliveryStatus.SENT  # the memory transport's receipt, after the commit
    assert invitation.cancelled_at is None
    assert invitation.deliveries == 1
    assert invitation.last_delivered_at is not None


@pytest.mark.parametrize(
    "values",
    [
        {"cancelled_at": utcnow()},
        {"delivery_status": DeliveryStatus.HELD},
        {"expires_at": None},
    ],
    ids=["cancelled", "held", "no-expiry"],
)
async def test_accept_refuses_a_cancelled_held_or_unexpiring_invitation(database: Database, values: dict[str, Any]) -> None:
    token = await _invite()
    await _set(**values)
    with pytest.raises(InvalidInput) as raised:
        await _accept(token)
    _refused(raised.value)


@pytest.mark.parametrize(
    "values",
    [
        {"cancelled_at": utcnow()},
        {"token_hash": "0" * 64},
        {"expires_at": utcnow() - timedelta(seconds=1)},
        {"role": "admin"},
    ],
    ids=["cancelled", "resent", "expired", "edited"],
)
async def test_the_spend_refuses_a_change_committed_after_the_read(
    database: Database, values: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    token = await _invite()
    real_spend = organization_actions._spend  # pyright: ignore[reportPrivateUsage]

    async def raced(ctx: Any, invitation: Invitation, now: Any) -> None:
        # What a cancel or a resend that committed between the read and the spend leaves in the row.
        table = Invitation.__table__
        await ctx.session.execute(update(table).where(table.c.id == invitation.id).values(**values))
        await real_spend(ctx, invitation, now)

    monkeypatch.setattr(organization_actions, "_spend", raced)
    with pytest.raises(InvalidInput) as raised:
        await _accept(token)
    _refused(raised.value)


async def test_an_accept_that_loses_to_an_edit_writes_nothing_and_the_link_still_works(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SQLite has no row locks: accept can read a role that an edit replaces, and commits, before accept's first write.
    It never makes a member with the old role; the next try reads the new one."""
    if database.engine.dialect.name != "sqlite":
        pytest.skip("accept holds the invitation's row lock here: test_invitation_accept_races.py")
    token = await _invite()
    real_spend = organization_actions._spend  # pyright: ignore[reportPrivateUsage]

    async def raced(ctx: Any, invitation: Invitation, now: Any) -> None:
        await _set(role="viewer")  # committed by a connection of its own
        await real_spend(ctx, invitation, now)

    with monkeypatch.context() as patched:
        patched.setattr(organization_actions, "_spend", raced)
        with pytest.raises(InvalidInput) as raised:
            await _accept(token)
    _refused(raised.value)
    async with context(actor=SYSTEM, org=None):
        [invitation] = await Invitation.where().get()
        assert invitation.accepted_at is None
        assert await User.where(email="new@example.com").count() == 0
        assert await Membership.where(role__in=["member", "viewer"]).count() == 0

    await _accept(token)
    async with context(actor=SYSTEM, org=None):
        assert await Membership.where(role="viewer").count() == 1
