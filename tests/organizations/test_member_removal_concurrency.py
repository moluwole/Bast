"""Removing members is single-winner, and never leaves an organization without an owner, on every supported database.

Two owners removing each other at once: one succeeds, the other is refused, and one owner remains. The losers
wait on the owner row locks (PostgreSQL, MySQL, MariaDB, SQL Server); on SQLite, which has no row locks, the
write lock serialises the deletes and the owner count read after the delete refuses the second one.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, update

from bast._context import Context, context, current_context, system
from bast.audit import AuditEntry
from bast.database import Database
from bast.errors import Busy, InvalidInput, NotFound
from bast.organizations import Invitation, Membership, RemoveMember
from bast.organizations import actions as organization_actions
from bast.organizations.actions import _delete_membership  # pyright: ignore[reportPrivateUsage]
from tests.auth.test_auth_actions import _owner_org, register, run, user_actor
from tests.organizations.test_members import _member, _roles

SYSTEM = system("test")
LAST_OWNER = "An organization must keep at least one owner"


async def _attempt(user_id: int, actor_id: int, org_id: int) -> Any:
    try:
        return await run(RemoveMember, {"user_id": user_id}, actor=user_actor(actor_id, "owner"), org=org_id)
    except (InvalidInput, NotFound) as refused:
        return refused


async def _race(*attempts: Any) -> list[Any]:
    return list(await asyncio.wait_for(asyncio.gather(*attempts), timeout=20))


async def _invite(org_id: int, email: str) -> int:
    async with context(actor=SYSTEM, org=None):
        invitation = Invitation(
            organization_id=org_id,
            email=email,
            role="member",
            token_hash=f"{org_id}-{email}",
            expires_at=datetime.now(UTC) + timedelta(days=3),
        )
        await invitation.save()
        return invitation.id


async def test_last_owner_cannot_be_removed(database: Database) -> None:
    owner_id, org_id = await _owner_org()

    with pytest.raises(InvalidInput, match=LAST_OWNER) as refused:
        await run(RemoveMember, {"user_id": owner_id}, actor=SYSTEM, org=org_id)

    assert refused.value.details == {"user_id": [{"code": "last_owner", "message": "The last owner cannot be removed"}]}
    assert await _roles(org_id) == {owner_id: "owner"}


async def test_two_owners_removing_each_other_leave_one_owner(database: Database) -> None:
    for round_ in range(5):
        result = await register(f"first{round_}@example.com", f"Org {round_}")
        org_id = result["organization_id"]
        async with context(actor=SYSTEM, org=None):
            [first] = await Membership.where(organization_id=org_id).get()
        second = await _member(org_id, f"second{round_}@example.com", "owner")

        results = await _race(_attempt(second, first.user_id, org_id), _attempt(first.user_id, second, org_id))

        winners = [r for r in results if isinstance(r, dict)]
        losers = [r for r in results if isinstance(r, InvalidInput)]
        assert (len(winners), len(losers)) == (1, 1), results  # different targets: never NotFound
        assert str(losers[0]) == LAST_OWNER, losers
        assert list((await _roles(org_id)).values()) == ["owner"]


async def test_owner_count_ignores_other_organizations(database: Database) -> None:
    person, org_a = await _owner_org()
    other = await register("other@example.com", "Other Org")
    org_b = other["organization_id"]
    async with context(actor=SYSTEM, org=None):
        await Membership(user_id=person, organization_id=org_b, role="owner").save()

    await run(RemoveMember, {"user_id": person}, actor=SYSTEM, org=org_b)
    with pytest.raises(InvalidInput, match=LAST_OWNER):
        await run(RemoveMember, {"user_id": person}, actor=SYSTEM, org=org_a)

    assert person not in await _roles(org_b)
    assert await _roles(org_a) == {person: "owner"}


async def test_concurrent_removals_of_a_member_succeed_once(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    member_id = await _member(org_id, "member@example.com", "member")
    await _invite(org_id, "member@example.com")

    results = await _race(*(_attempt(member_id, owner_id, org_id) for _ in range(3)))

    assert [r for r in results if isinstance(r, dict)] == [{"ok": True, "user_id": member_id}], results
    assert all(str(r) == "Member not found" for r in results if not isinstance(r, dict)), results
    assert await _roles(org_id) == {owner_id: "owner"}
    async with context(actor=SYSTEM, org=None):
        assert await Invitation.where(organization_id=org_id, cancelled_at=None).count() == 0
        entries = await AuditEntry.where(action="remove_member").get()
    assert [e.outcome for e in entries].count("succeeded") == 1


async def test_deleting_a_membership_already_gone_is_not_found(database: Database) -> None:
    _, org_id = await _owner_org()
    member_id = await _member(org_id, "member@example.com", "member")
    async with context(actor=SYSTEM, org=None):
        membership = await Membership.where(organization_id=org_id, user_id=member_id).first()
        assert membership is not None
        ctx = current_context()
        table = Membership.__table__
        await ctx.session.execute(delete(table).where(table.c.id == membership.id))
        with pytest.raises(NotFound, match="Member not found"):
            await _delete_membership(ctx, membership)
        await ctx.session.rollback()  # as the action's own error does; where Bast runs `on_delete`, it has failed already


async def test_an_invitation_accepted_while_removal_cancels_it_is_kept(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner_id, org_id = await _owner_org()
    member_id = await _member(org_id, "member@example.com", "member")
    invitation_id = await _invite(org_id, "member@example.com")
    real_cancel_by_id = organization_actions._cancel_by_id  # pyright: ignore[reportPrivateUsage]
    table = Invitation.__table__

    calls: list[list[int]] = []

    async def accepted_first(ctx: Context, ids: list[int]) -> None:
        # The invitation is accepted after `_cancel_invitations` read its id and before its cancel runs.
        calls.append(ids)
        await ctx.session.execute(update(table).where(table.c.id.in_(ids)).values(accepted_at=datetime.now(UTC)))
        await real_cancel_by_id(ctx, ids)

    monkeypatch.setattr(organization_actions, "_cancel_by_id", accepted_first)

    await run(RemoveMember, {"user_id": member_id}, actor=user_actor(owner_id, "owner"), org=org_id)

    assert calls == [[invitation_id]]
    async with context(actor=SYSTEM, org=None):
        kept = await Invitation.where(id=invitation_id).first_or_fail()
    assert kept.accepted_at is not None and kept.cancelled_at is None


async def test_a_member_made_an_owner_during_removal_is_refused_as_busy(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner_id, org_id = await _owner_org()
    member_id = await _member(org_id, "member@example.com", "member")
    real_scoped = organization_actions._scoped_membership  # pyright: ignore[reportPrivateUsage]
    table = Membership.__table__

    async def promoted_after_read(ctx: Context, organization_id: int, user_id: int) -> Any:
        # Made an owner after the unlocked read chose not to lock the owners, before the target is locked.
        found = await real_scoped(ctx, organization_id, user_id)
        await ctx.session.execute(update(table).where(table.c.user_id == user_id).values(role="owner"))
        return found

    monkeypatch.setattr(organization_actions, "_scoped_membership", promoted_after_read)
    with pytest.raises(Busy):
        await run(RemoveMember, {"user_id": member_id}, actor=user_actor(owner_id, "owner"), org=org_id)

    assert await _roles(org_id) == {owner_id: "owner", member_id: "member"}  # rolled back, promotion included
    monkeypatch.undo()
    async with context(actor=SYSTEM, org=None):
        membership = await Membership.where(organization_id=org_id, user_id=member_id).first()
        assert membership is not None
        await current_context().session.execute(
            update(table).where(table.c.id == membership.id).values(role="owner")
        )
    await run(RemoveMember, {"user_id": member_id}, actor=user_actor(owner_id, "owner"), org=org_id)  # a retry
    assert await _roles(org_id) == {owner_id: "owner"}
