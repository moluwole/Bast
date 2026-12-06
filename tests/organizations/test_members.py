"""Listing and removing the members of an organization."""

import pytest

from bast._context import ANONYMOUS, context, system
from bast.auth import User, hash_password
from bast.database import Database
from bast.errors import PolicyDenied
from bast.organizations import ListMembers, Membership
from tests.auth.test_auth_actions import PASSWORD, _owner_org, register, run, user_actor

SYSTEM = system("test")


async def _member(org_id: int, email: str, role: str) -> int:
    """A user with a membership in the organization; returns the user id."""
    async with context(actor=SYSTEM, org=None):
        user = User(email=email, password_hash=hash_password(PASSWORD), name=email.split("@")[0].title())
        await user.save()
        await Membership(user_id=user.id, organization_id=org_id, role=role).save()
        return user.id


async def test_list_members_returns_the_organizations_members_oldest_first(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    admin_id = await _member(org_id, "admin@example.com", "admin")
    member_id = await _member(org_id, "member@example.com", "member")
    other = await register("other@example.com", "Other Org")
    await _member(other["organization_id"], "stranger@example.com", "member")

    rows = await run(ListMembers, {}, actor=user_actor(owner_id, "owner"), org=org_id)

    assert [row["user_id"] for row in rows] == [owner_id, admin_id, member_id]
    assert [row["role"] for row in rows] == ["owner", "admin", "member"]
    assert [row["email"] for row in rows] == ["owner@example.com", "admin@example.com", "member@example.com"]
    assert rows[1]["name"] == "Admin"
    assert all(set(row) == {"user_id", "name", "email", "role", "joined_at"} for row in rows)


async def test_list_members_requires_owner_or_admin(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    with pytest.raises(PolicyDenied):
        await run(ListMembers, {}, actor=user_actor(owner_id, "member"), org=org_id)
    with pytest.raises(PolicyDenied):
        await run(ListMembers, {}, actor=ANONYMOUS, org=org_id)
    assert len(await run(ListMembers, {}, actor=user_actor(owner_id, "admin"), org=org_id)) == 1


async def test_list_members_needs_an_organization(database: Database) -> None:
    owner_id, _ = await _owner_org()
    with pytest.raises(PolicyDenied):
        await run(ListMembers, {}, actor=user_actor(owner_id, "owner"), org=None)
