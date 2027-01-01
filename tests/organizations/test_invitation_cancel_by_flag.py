"""Removing or suspending a member cancels invitations by setting `cancelled_at`, no longer by deleting them, so the
list keeps them as history; and both lock the organization row first, before any membership (design 17tnw2buww3,
3.2 and 3.9), the order every invitation flow takes."""

from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from bast._context import context, system
from bast.auth import User, hash_password
from bast.database import Database
from bast.organizations import Invitation, InviteMember, Membership, RemoveMember, SuspendMember
from bast.settings import Settings
from tests.auth.test_auth_actions import PASSWORD, _owner_org, run, user_actor  # pyright: ignore[reportPrivateUsage]

SYSTEM = system("test")


async def _member_with_invitations() -> tuple[Any, int, int]:
    """An owner, an admin member, an invitation the admin sent and one to the admin's own address (sent before the
    admin joined, which is still open): (owner actor, organization id, admin id)."""
    owner_id, org_id = await _owner_org()
    owner = user_actor(owner_id, "owner")
    await run(InviteMember, {"email": "admin@example.com", "role": "admin"}, actor=owner, org=org_id)
    async with context(actor=SYSTEM, org=None):
        admin = User(email="admin@example.com", password_hash=hash_password(PASSWORD), name="Admin")
        await admin.save()
        await Membership(user_id=admin.id, organization_id=org_id, role="admin").save()
    await run(InviteMember, {"email": "friend@example.com", "role": "member"}, actor=user_actor(admin.id, "admin"), org=org_id)
    return owner, org_id, admin.id


async def _cancelled() -> dict[str, bool]:
    async with context(actor=SYSTEM, org=None):
        return {i.email: i.cancelled_at is not None for i in await Invitation.where().get()}


@pytest.mark.parametrize("mode", ["hard", "soft"])
async def test_removing_a_member_cancels_their_invitations_and_keeps_the_rows(
    database: Database, settings: Settings, mode: str
) -> None:
    settings.delete_mode = mode  # pyright: ignore[reportAttributeAccessIssue]
    owner, org_id, admin_id = await _member_with_invitations()
    await run(RemoveMember, {"user_id": admin_id}, actor=owner, org=org_id)
    assert await _cancelled() == {"admin@example.com": True, "friend@example.com": True}


async def test_suspending_a_member_cancels_the_invitations_they_sent_and_keeps_the_rows(database: Database) -> None:
    owner, org_id, admin_id = await _member_with_invitations()
    await run(SuspendMember, {"user_id": admin_id}, actor=owner, org=org_id)
    assert await _cancelled() == {"admin@example.com": False, "friend@example.com": True}


async def test_soft_deleting_a_user_cancels_the_invitations_they_sent(database: Database) -> None:
    _, _, admin_id = await _member_with_invitations()
    async with context(actor=SYSTEM, org=None):
        admin = await User.find_or_fail(admin_id)
        await admin.soft_delete()
    assert (await _cancelled())["friend@example.com"] is True


@pytest.mark.parametrize("action", [RemoveMember, SuspendMember])
async def test_remove_and_suspend_lock_the_organization_first(
    database: Database, monkeypatch: pytest.MonkeyPatch, action: Any
) -> None:
    import bast.organizations.actions as organization_actions

    owner, org_id, admin_id = await _member_with_invitations()
    taken: list[str] = []
    real = organization_actions.for_update

    def recording(statement: Any, table: Any, *, key_share: bool = False) -> Any:
        locked = real(statement, table, key_share=key_share)
        taken.append(table.name)
        if table.name == "organizations":
            assert str(locked.compile(dialect=postgresql.dialect())).endswith("FOR NO KEY UPDATE")
        return locked

    monkeypatch.setattr(organization_actions, "for_update", recording)
    await run(action, {"user_id": admin_id}, actor=owner, org=org_id)
    assert taken[0] == "organizations"
    assert "memberships" in taken
