"""Suspending and reinstating members (`SuspendMember`, `ReinstateMember`), and the status `ListMembers` shows."""

from typing import Any

import pytest

from bast import events
from bast._context import ANONYMOUS, Actor, context, system
from bast.audit import AuditEntry
from bast.database import Database
from bast.errors import InvalidInput, NotFound, PolicyDenied
from bast.hooks import CallerDenied
from bast.organizations import (
    AcceptInvitation,
    InviteMember,
    ListMembers,
    Membership,
    ReinstateMember,
    SuspendMember,
)
from bast.organizations.request import resolve_stored_member
from tests.auth.test_auth_actions import PASSWORD, _owner_org, outbox, register, run, token_in, user_actor
from tests.organizations.test_members import _member

SYSTEM = system("test")


async def _status(org_id: int, user_id: int) -> str | None:
    async with context(actor=SYSTEM, org=None):
        membership = await Membership.where(user_id=user_id, organization_id=org_id).first()
    return None if membership is None else membership.status


def _key_actor(role: str) -> Actor:
    return Actor(type="api_key", id="7", roles=frozenset({role}))


class _Seen:
    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []

    def __enter__(self) -> "_Seen":
        self._stop = events.observe(lambda name, payload: self.events.append((name, payload)))
        return self

    def __exit__(self, *_: object) -> None:
        self._stop()

    def named(self, name: str) -> list[Any]:
        return [payload for seen, payload in self.events if seen == name]


async def test_an_owner_suspends_a_member_and_reinstates_them(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    member_id = await _member(org_id, "member@example.com", "member")
    actor = user_actor(owner_id, "owner")

    suspended = await run(SuspendMember, {"user_id": member_id}, actor=actor, org=org_id)
    assert suspended == {"ok": True, "user_id": member_id, "status": "suspended"}
    assert await _status(org_id, member_id) == "suspended"
    with pytest.raises(CallerDenied):
        await resolve_stored_member(member_id, org_id)

    reinstated = await run(ReinstateMember, {"user_id": member_id}, actor=actor, org=org_id)
    assert reinstated == {"ok": True, "user_id": member_id, "status": "active"}
    assert await _status(org_id, member_id) == "active"
    assert (await resolve_stored_member(member_id, org_id)).roles == frozenset({"member"})


async def test_an_admin_suspends_members_and_admins(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    admin_id = await _member(org_id, "admin@example.com", "admin")
    other_admin = await _member(org_id, "admin2@example.com", "admin")
    member_id = await _member(org_id, "member@example.com", "member")
    actor = user_actor(admin_id, "admin")

    await run(SuspendMember, {"user_id": member_id}, actor=actor, org=org_id)
    await run(SuspendMember, {"user_id": other_admin}, actor=actor, org=org_id)

    assert (await _status(org_id, member_id), await _status(org_id, other_admin)) == ("suspended", "suspended")


@pytest.mark.parametrize("by", ["owner", "admin", "api_key"])
async def test_an_owner_cannot_be_suspended(database: Database, by: str) -> None:
    owner_id, org_id = await _owner_org()
    second_owner = await _member(org_id, "second@example.com", "owner")
    actor = {
        "owner": user_actor(owner_id, "owner"),
        "admin": user_actor(await _member(org_id, "admin@example.com", "admin"), "admin"),
        "api_key": _key_actor("owner"),
    }[by]

    with pytest.raises(InvalidInput, match="An owner cannot be suspended") as caught:
        await run(SuspendMember, {"user_id": second_owner}, actor=actor, org=org_id)

    assert caught.value.details == {"user_id": [{"code": "owner_not_suspendable", "message": "An owner cannot be suspended"}]}
    assert await _status(org_id, second_owner) == "active"


@pytest.mark.parametrize("role", ["owner", "admin"])
async def test_you_cannot_suspend_yourself(database: Database, role: str) -> None:
    owner_id, org_id = await _owner_org()
    caller = owner_id if role == "owner" else await _member(org_id, "admin@example.com", "admin")

    with pytest.raises(InvalidInput, match="You cannot suspend yourself") as caught:
        await run(SuspendMember, {"user_id": caller}, actor=user_actor(caller, role), org=org_id)

    assert caught.value.details == {"user_id": [{"code": "cannot_suspend_self", "message": "You cannot suspend yourself"}]}
    assert await _status(org_id, caller) == "active"


@pytest.mark.parametrize("action", [SuspendMember, ReinstateMember])
async def test_an_unknown_or_foreign_member_is_not_found(database: Database, action: Any) -> None:
    owner_id, org_id = await _owner_org()
    other = await register("other@example.com", "Other Org")
    foreign = await _member(other["organization_id"], "foreign@example.com", "member")

    for user_id in (987654, foreign):
        with pytest.raises(NotFound, match="Member not found"):
            await run(action, {"user_id": user_id}, actor=user_actor(owner_id, "owner"), org=org_id)
    assert await _status(other["organization_id"], foreign) == "active"


@pytest.mark.parametrize("action", [SuspendMember, ReinstateMember])
async def test_a_member_or_anonymous_caller_cannot_change_a_status(database: Database, action: Any) -> None:
    owner_id, org_id = await _owner_org()
    member_id = await _member(org_id, "member@example.com", "member")
    other_id = await _member(org_id, "other@example.com", "member")

    with pytest.raises(PolicyDenied):
        await run(action, {"user_id": other_id}, actor=user_actor(member_id, "member"), org=org_id)
    with pytest.raises(PolicyDenied):
        await run(action, {"user_id": other_id}, actor=ANONYMOUS, org=org_id)
    with pytest.raises(PolicyDenied):
        await run(action, {"user_id": other_id}, actor=user_actor(owner_id, "owner"), org=None)


async def test_suspending_emits_member_suspended_and_reinstating_member_reinstated(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    member_id = await _member(org_id, "member@example.com", "member")
    actor = user_actor(owner_id, "owner")

    with _Seen() as seen:
        await run(SuspendMember, {"user_id": member_id}, actor=actor, org=org_id)
        await run(ReinstateMember, {"user_id": member_id}, actor=actor, org=org_id)

    assert seen.named("member.suspended") == [{"organization_id": org_id, "user_id": member_id, "role": "member"}]
    assert seen.named("member.reinstated") == [{"organization_id": org_id, "user_id": member_id, "role": "member"}]


async def test_suspending_twice_or_reinstating_an_active_member_succeeds_and_emits_nothing(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    member_id = await _member(org_id, "member@example.com", "member")
    actor = user_actor(owner_id, "owner")
    await run(SuspendMember, {"user_id": member_id}, actor=actor, org=org_id)

    with _Seen() as seen:
        again = await run(SuspendMember, {"user_id": member_id}, actor=actor, org=org_id)
        await run(ReinstateMember, {"user_id": member_id}, actor=actor, org=org_id)
        active = await run(ReinstateMember, {"user_id": member_id}, actor=actor, org=org_id)

    assert again["status"] == "suspended" and active["status"] == "active"
    assert len(seen.named("member.suspended")) == 0
    assert len(seen.named("member.reinstated")) == 1


async def test_a_refused_suspension_emits_nothing(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    with _Seen() as seen, pytest.raises(InvalidInput):
        await run(SuspendMember, {"user_id": owner_id}, actor=_key_actor("owner"), org=org_id)

    assert seen.named("member.suspended") == []


async def test_suspension_is_audited(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    member_id = await _member(org_id, "member@example.com", "member")

    await run(SuspendMember, {"user_id": member_id}, actor=user_actor(owner_id, "owner"), org=org_id)

    async with context(actor=SYSTEM, org=None):
        [entry] = await AuditEntry.where(action="suspend_member").get()
    assert (entry.outcome, entry.actor_id, entry.organization_id) == ("succeeded", str(owner_id), org_id)
    assert entry.inputs == {"user_id": member_id}


async def test_list_members_shows_each_members_status(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    member_id = await _member(org_id, "member@example.com", "member")
    await run(SuspendMember, {"user_id": member_id}, actor=user_actor(owner_id, "owner"), org=org_id)

    rows = await run(ListMembers, {}, actor=user_actor(owner_id, "owner"), org=org_id)

    assert [(row["user_id"], row["status"]) for row in rows] == [(owner_id, "active"), (member_id, "suspended")]


async def test_a_suspended_member_who_accepts_a_new_invitation_stays_suspended(database: Database) -> None:
    """An invitation sent before the address joined stays open (inviting a member, suspended or not, is refused);
    accepting it leaves the suspension as it is."""
    owner_id, org_id = await _owner_org()
    actor = user_actor(owner_id, "owner")
    await run(InviteMember, {"email": "member@example.com", "role": "admin"}, actor=actor, org=org_id)
    token = token_in(outbox()[-1].text or "")
    member_id = await _member(org_id, "member@example.com", "member")
    await run(SuspendMember, {"user_id": member_id}, actor=actor, org=org_id)
    with pytest.raises(InvalidInput):
        await run(InviteMember, {"email": "member@example.com", "role": "admin"}, actor=actor, org=org_id)

    await run(AcceptInvitation, {"token": token, "password": PASSWORD})

    assert await _status(org_id, member_id) == "suspended"


async def test_removing_a_suspended_member_works(database: Database) -> None:
    from bast.organizations import RemoveMember

    owner_id, org_id = await _owner_org()
    member_id = await _member(org_id, "member@example.com", "member")
    actor = user_actor(owner_id, "owner")
    await run(SuspendMember, {"user_id": member_id}, actor=actor, org=org_id)

    await run(RemoveMember, {"user_id": member_id}, actor=actor, org=org_id)

    assert await _status(org_id, member_id) is None


async def test_suspending_cancels_the_invitations_the_member_sent_so_they_cannot_rejoin_as_someone_else(
    database: Database,
) -> None:
    from bast.organizations import Invitation

    owner_id, org_id = await _owner_org()
    admin_id = await _member(org_id, "admin@example.com", "admin")
    admin = user_actor(admin_id, "admin")
    await run(InviteMember, {"email": "alt@example.com", "role": "admin"}, actor=admin, org=org_id)
    alt_token = token_in(outbox()[-1].text or "")
    await run(InviteMember, {"email": "friend@example.com", "role": "member"}, actor=user_actor(owner_id, "owner"), org=org_id)
    friend_token = token_in(outbox()[-1].text or "")

    await run(SuspendMember, {"user_id": admin_id}, actor=user_actor(owner_id, "owner"), org=org_id)

    with pytest.raises(InvalidInput, match="Invalid or expired invitation"):
        await run(AcceptInvitation, {"token": alt_token, "password": PASSWORD, "name": "Alt"})
    joined = await run(AcceptInvitation, {"token": friend_token, "password": PASSWORD, "name": "Friend"})
    assert joined["organization_id"] == org_id  # another member's invitation is untouched
    async with context(actor=SYSTEM, org=None):
        rows = await Invitation.where(organization_id=org_id).get()
        assert [i.email for i in rows if i.cancelled_at is None] == ["friend@example.com"]


async def test_a_suspended_owner_does_not_count_as_the_owner_that_must_remain(database: Database) -> None:
    """`users:grant --organization` changes a role in place, so a suspended member can become a suspended owner:
    the last active owner must still not be removable on the strength of that row."""
    from bast.organizations import RemoveMember

    owner_id, org_id = await _owner_org()
    second = await _member(org_id, "second@example.com", "member")
    await run(SuspendMember, {"user_id": second}, actor=user_actor(owner_id, "owner"), org=org_id)
    async with context(actor=SYSTEM, org=None):
        membership = await Membership.where(user_id=second, organization_id=org_id).first()
        assert membership is not None
        membership.role = "owner"  # as users:grant --organization does
        await membership.save()
    key = _key_actor("owner")

    with pytest.raises(InvalidInput, match="An organization must keep at least one owner"):
        await run(RemoveMember, {"user_id": owner_id}, actor=key, org=org_id)
    await run(RemoveMember, {"user_id": second}, actor=key, org=org_id)  # the suspended owner goes; one is left

    assert await _status(org_id, owner_id) == "active"
    assert await _status(org_id, second) is None
