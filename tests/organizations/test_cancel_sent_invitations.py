"""`cancel_invitations_sent_by`: an app's own suspend action cancels the open invitations a member sent, in the
organization in context only, as `SuspendMember` does (17tnw2bwm44)."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import update

import bast.organizations
import bast.organizations.actions as organization_actions
from bast._context import Context, context, current_context, system
from bast.auth import User
from bast.database import Database
from bast.errors import InvalidInput, PolicyDenied
from bast.organizations import AcceptInvitation, Invitation, InviteMember, SuspendMember
from tests.auth.test_auth_actions import PASSWORD, _owner_org, outbox, register, run, token_in, user_actor  # pyright: ignore[reportPrivateUsage]
from tests.organizations.test_members import _member  # pyright: ignore[reportPrivateUsage]

SYSTEM = system("test")


async def _cancel(org_id: int | None, user_id: Any) -> int:
    async with context(actor=SYSTEM, org=org_id) as ctx:
        return await bast.organizations.cancel_invitations_sent_by(ctx, user_id)


async def _sent(org_id: int, email: str, sender: int | None, **fields: Any) -> None:
    async with context(actor=SYSTEM, org=None):
        values = {"role": "member", "expires_at": datetime.now(UTC) + timedelta(days=1), "delivery_status": "sent"} | fields
        await Invitation(
            organization_id=org_id, email=email, token_hash=uuid.uuid4().hex, invited_by_id=sender, **values
        ).save()


async def _cancelled() -> set[str]:
    async with context(actor=SYSTEM, org=None):
        return {i.email for i in await Invitation.where().get() if i.cancelled_at is not None}


async def test_only_the_open_invitations_they_sent_in_this_organization_are_cancelled(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    other_org = (await register("second@example.com", "Second"))["organization_id"]
    admin_id = await _member(org_id, "admin@example.com", "admin")
    await _sent(org_id, "one@example.com", admin_id)
    await _sent(org_id, "two@example.com", admin_id)
    await _sent(org_id, "accepted@example.com", admin_id, accepted_at=datetime.now(UTC))
    await _sent(org_id, "by-owner@example.com", owner_id)
    await _sent(org_id, "by-key@example.com", None)
    await _sent(org_id, "admin@example.com", owner_id)  # to them, not from them
    await _sent(other_org, "elsewhere@example.com", admin_id)

    assert await _cancel(org_id, admin_id) == 2
    assert await _cancelled() == {"one@example.com", "two@example.com"}
    assert await _cancel(org_id, admin_id) == 0  # nothing is left to cancel


async def test_held_and_expired_invitations_are_cancelled_too(database: Database) -> None:
    _, org_id = await _owner_org()
    admin_id = await _member(org_id, "admin@example.com", "admin")
    await _sent(org_id, "held@example.com", admin_id, delivery_status="held", expires_at=None)
    await _sent(org_id, "expired@example.com", admin_id, expires_at=datetime.now(UTC) - timedelta(days=1))
    assert await _cancel(org_id, admin_id) == 2


async def test_a_cancelled_invitation_cannot_be_accepted(database: Database) -> None:
    _, org_id = await _owner_org()
    admin_id = await _member(org_id, "admin@example.com", "admin")
    await run(InviteMember, {"email": "alt@example.com", "role": "member"}, actor=user_actor(admin_id, "admin"), org=org_id)
    token = token_in(outbox()[-1].text or "")
    assert await _cancel(org_id, admin_id) == 1
    with pytest.raises(InvalidInput, match="Invalid or expired invitation"):
        await run(AcceptInvitation, {"token": token, "password": PASSWORD, "name": "Alt"})


async def test_without_an_organization_it_is_refused(database: Database) -> None:
    _, org_id = await _owner_org()
    admin_id = await _member(org_id, "admin@example.com", "admin")
    await _sent(org_id, "one@example.com", admin_id)
    with pytest.raises(PolicyDenied, match="needs an organization"):
        await _cancel(None, admin_id)
    assert await _cancelled() == set()


async def test_an_unknown_user_has_nothing_to_cancel(database: Database) -> None:
    _, org_id = await _owner_org()
    assert await _cancel(org_id, 987654) == 0


@pytest.mark.parametrize("wrong", [uuid.uuid4(), "7", True, None])
async def test_anything_but_a_primary_key_is_refused(database: Database, wrong: Any) -> None:
    """A public id would match no row, and leave the invitations open without a word."""
    _, org_id = await _owner_org()
    with pytest.raises(TypeError, match="primary key"):
        await _cancel(org_id, wrong)


async def test_one_accepted_meanwhile_stays_and_is_not_counted(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, org_id = await _owner_org()
    admin_id = await _member(org_id, "admin@example.com", "admin")
    await _sent(org_id, "one@example.com", admin_id)
    await _sent(org_id, "late@example.com", admin_id)
    real = organization_actions._cancel_by_id  # pyright: ignore[reportPrivateUsage]
    table = Invitation.__table__

    async def accepted_first(ctx: Context, ids: list[int]) -> int:
        late = update(table).where(table.c.email == "late@example.com")
        await ctx.session.execute(late.values(accepted_at=datetime.now(UTC)))
        return await real(ctx, ids)

    monkeypatch.setattr(organization_actions, "_cancel_by_id", accepted_first)
    assert await _cancel(org_id, admin_id) == 1
    assert await _cancelled() == {"one@example.com"}


async def test_the_count_covers_every_batch(database: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(organization_actions, "REVOKE_BATCH", 2)
    _, org_id = await _owner_org()
    admin_id = await _member(org_id, "admin@example.com", "admin")
    for number in range(5):
        await _sent(org_id, f"n{number}@example.com", admin_id)
    assert await _cancel(org_id, admin_id) == 5


def _recorded(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The tables locked, and "cancel" for the cancelling, in the order an action reaches them."""
    taken: list[str] = []
    real_lock, real_cancel = organization_actions.for_update, organization_actions._cancel_by_id  # pyright: ignore[reportPrivateUsage]

    def locking(statement: Any, table: Any, *, key_share: bool = False) -> Any:
        taken.append(table.name)
        return real_lock(statement, table, key_share=key_share)

    async def cancelling(ctx: Context, ids: list[int]) -> int:
        taken.append("cancel")
        return await real_cancel(ctx, ids)

    monkeypatch.setattr(organization_actions, "for_update", locking)
    monkeypatch.setattr(organization_actions, "_cancel_by_id", cancelling)
    return taken


async def test_it_locks_the_organization_itself_first(database: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    _, org_id = await _owner_org()
    admin_id = await _member(org_id, "admin@example.com", "admin")
    await _sent(org_id, "one@example.com", admin_id)
    taken = _recorded(monkeypatch)
    await _cancel(org_id, admin_id)
    assert taken == ["organizations", "cancel"]


async def test_suspending_cancels_before_it_locks_the_membership(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner_id, org_id = await _owner_org()
    admin_id = await _member(org_id, "admin@example.com", "admin")
    await _sent(org_id, "one@example.com", admin_id)
    taken = _recorded(monkeypatch)
    await run(SuspendMember, {"user_id": admin_id}, actor=user_actor(owner_id, "owner"), org=org_id)
    assert taken.index("organizations") < taken.index("cancel") < taken.index("memberships")
    assert await _cancelled() == {"one@example.com"}


async def test_a_refused_suspend_cancels_nothing(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    admin_id = await _member(org_id, "admin@example.com", "admin")
    await _sent(org_id, "one@example.com", owner_id)
    with pytest.raises(InvalidInput, match="An owner cannot be suspended"):
        await run(SuspendMember, {"user_id": owner_id}, actor=user_actor(admin_id, "admin"), org=org_id)
    assert await _cancelled() == set()


async def test_someone_who_is_no_longer_a_member_still_has_theirs_cancelled(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    async with context(actor=SYSTEM, org=None):
        gone = User(email="gone@example.com", password_hash="x", name="Gone")
        await gone.save()
    await _sent(org_id, "one@example.com", gone.id)
    await _sent(org_id, "by-owner@example.com", owner_id)
    assert await _cancel(org_id, gone.id) == 1
    assert await _cancelled() == {"one@example.com"}


async def test_deleting_the_account_still_cancels_in_every_organization(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    other_org = (await register("second@example.com", "Second"))["organization_id"]
    admin_id = await _member(org_id, "admin@example.com", "admin")
    await _sent(org_id, "here@example.com", admin_id)
    await _sent(other_org, "elsewhere@example.com", admin_id)
    await _sent(org_id, "by-owner@example.com", owner_id)
    async with context(actor=SYSTEM, org=None):
        await (await User.find_or_fail(admin_id)).soft_delete()
    assert await _cancelled() == {"here@example.com", "elsewhere@example.com"}


async def test_it_takes_part_in_the_callers_transaction(database: Database) -> None:
    _, org_id = await _owner_org()
    admin_id = await _member(org_id, "admin@example.com", "admin")
    await _sent(org_id, "one@example.com", admin_id)
    with pytest.raises(RuntimeError):
        async with context(actor=SYSTEM, org=org_id):
            await bast.organizations.cancel_invitations_sent_by(current_context(), admin_id)
            raise RuntimeError("the app's own step failed")
    assert await _cancelled() == set()


def test_the_public_names() -> None:
    assert {"InvitationMailLimit", "cancel_invitations_sent_by"} <= set(bast.organizations.__all__)
    from bast.organizations.mail_cap import InvitationMailLimit

    assert bast.organizations.InvitationMailLimit is InvitationMailLimit
