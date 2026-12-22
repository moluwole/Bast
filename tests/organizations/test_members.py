"""Listing and removing the members of an organization."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import event, insert

from bast import events
from bast._context import ANONYMOUS, Actor, context, current_context, system
from bast.audit import AuditEntry
from bast.auth import ApiKey, User, hash_password, new_api_key
from bast.auth.actions import REVOKE_BATCH
from bast.database import Database
from bast.errors import InvalidInput, NotFound, PolicyDenied
from bast.hooks import Caller, CallerDenied
from bast.organizations import (
    AcceptInvitation,
    Invitation,
    InviteMember,
    ListMembers,
    Membership,
    OrganizationStep,
    RemoveMember,
)
from bast.organizations.actions import _cancel_by_id  # pyright: ignore[reportPrivateUsage]
from bast.organizations.request import resolve_stored_member
from bast.settings import get_settings
from tests.auth.test_auth_actions import PASSWORD, _owner_org, outbox, register, run, token_in, user_actor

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
    assert all(set(row) == {"user_id", "name", "email", "role", "status", "joined_at"} for row in rows)


async def test_list_members_requires_owner_or_admin(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    with pytest.raises(PolicyDenied):
        await run(ListMembers, {}, actor=user_actor(owner_id, "member"), org=org_id)
    with pytest.raises(PolicyDenied):
        await run(ListMembers, {}, actor=ANONYMOUS, org=org_id)
    assert len(await run(ListMembers, {}, actor=user_actor(owner_id, "admin"), org=org_id)) == 1


async def test_listing_members_is_audited(database: Database) -> None:
    """The list holds every member's email: a read by a leaked admin key, say, must leave a trace."""
    owner_id, org_id = await _owner_org()

    await run(ListMembers, {}, actor=user_actor(owner_id, "owner"), org=org_id)

    async with context(actor=SYSTEM, org=None):
        entries = await AuditEntry.where(action="list_members").get()
    [entry] = entries
    assert (entry.outcome, entry.actor_type, entry.actor_id) == ("succeeded", "user", str(owner_id))
    assert entry.organization_id == org_id


async def test_list_members_needs_an_organization(database: Database) -> None:
    owner_id, _ = await _owner_org()
    with pytest.raises(PolicyDenied):
        await run(ListMembers, {}, actor=user_actor(owner_id, "owner"), org=None)


async def test_list_members_refuses_a_plain_member_with_no_organization(database: Database) -> None:
    owner_id, _ = await _owner_org()
    with pytest.raises(PolicyDenied):
        await run(ListMembers, {}, actor=user_actor(owner_id, "member"), org=None)


async def test_list_members_of_a_user_in_two_organizations_shows_each_organizations_own_role(
    database: Database,
) -> None:
    owner_id, org_id = await _owner_org()
    other = await register("other@example.com", "Other Org")
    other_org = other["organization_id"]
    shared = await _member(org_id, "shared@example.com", "member")
    async with context(actor=SYSTEM, org=None):
        await Membership(user_id=shared, organization_id=other_org, role="admin").save()

    here = await run(ListMembers, {}, actor=user_actor(owner_id, "owner"), org=org_id)
    there = await run(ListMembers, {}, actor=user_actor(owner_id, "owner"), org=other_org)

    [row] = [row for row in here if row["user_id"] == shared]
    assert row["role"] == "member"
    assert isinstance(row["joined_at"], datetime)
    [other_row] = [row for row in there if row["user_id"] == shared]
    assert other_row["role"] == "admin"
    assert [r["user_id"] for r in here].count(shared) == 1


# --- RemoveMember ----------------------------------------------------------------------------------


async def _roles(org_id: int) -> dict[int, str]:
    async with context(actor=SYSTEM, org=None):
        found = await Membership.where(organization_id=org_id).get()
    return {m.user_id: m.role for m in found}


async def test_owner_removes_a_member(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    member_id = await _member(org_id, "member@example.com", "member")

    result = await run(RemoveMember, {"user_id": member_id}, actor=user_actor(owner_id, "owner"), org=org_id)

    assert result == {"ok": True, "user_id": member_id}
    assert await _roles(org_id) == {owner_id: "owner"}
    async with context(actor=SYSTEM, org=None):
        user = await User.find_or_fail(member_id)
    assert user.is_active


async def test_owner_removes_an_admin_and_another_owner(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    admin_id = await _member(org_id, "admin@example.com", "admin")
    second_owner = await _member(org_id, "second@example.com", "owner")
    actor = user_actor(owner_id, "owner")

    await run(RemoveMember, {"user_id": admin_id}, actor=actor, org=org_id)
    await run(RemoveMember, {"user_id": second_owner}, actor=actor, org=org_id)

    assert await _roles(org_id) == {owner_id: "owner"}


async def test_admin_removes_a_member_and_an_admin_but_not_an_owner(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    admin_id = await _member(org_id, "admin@example.com", "admin")
    other_admin = await _member(org_id, "admin2@example.com", "admin")
    member_id = await _member(org_id, "member@example.com", "member")
    actor = user_actor(admin_id, "admin")

    await run(RemoveMember, {"user_id": member_id}, actor=actor, org=org_id)
    await run(RemoveMember, {"user_id": other_admin}, actor=actor, org=org_id)
    with pytest.raises(PolicyDenied, match="Only an owner can remove an owner"):
        await run(RemoveMember, {"user_id": owner_id}, actor=actor, org=org_id)

    assert await _roles(org_id) == {owner_id: "owner", admin_id: "admin"}


async def test_a_member_cannot_remove_anyone(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    member_id = await _member(org_id, "member@example.com", "member")
    with pytest.raises(PolicyDenied):
        await run(RemoveMember, {"user_id": owner_id}, actor=user_actor(member_id, "member"), org=org_id)
    with pytest.raises(PolicyDenied):
        await run(RemoveMember, {"user_id": member_id}, actor=ANONYMOUS, org=org_id)
    with pytest.raises(PolicyDenied):
        await run(RemoveMember, {"user_id": member_id}, actor=user_actor(owner_id, "owner"), org=None)
    assert set(await _roles(org_id)) == {owner_id, member_id}


@pytest.mark.parametrize("role", ["owner", "admin"])
async def test_you_cannot_remove_yourself(database: Database, role: str) -> None:
    owner_id, org_id = await _owner_org()
    caller = owner_id if role == "owner" else await _member(org_id, "admin@example.com", "admin")
    await _member(org_id, "second@example.com", "owner")  # so an owner is not also the last one

    with pytest.raises(InvalidInput, match="You cannot remove yourself from the organization") as caught:
        await run(RemoveMember, {"user_id": caller}, actor=user_actor(caller, role), org=org_id)

    assert caught.value.details == {"user_id": [{"code": "cannot_remove_self", "message": "You cannot remove yourself"}]}
    assert caller in await _roles(org_id)


async def test_an_unknown_or_foreign_member_is_not_found(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    other = await register("other@example.com", "Other Org")
    foreign = await _member(other["organization_id"], "foreign@example.com", "member")
    async with context(actor=SYSTEM, org=None):
        stranger = User(email="stranger@example.com", password_hash=hash_password(PASSWORD), name="S")
        await stranger.save()
    actor = user_actor(owner_id, "owner")

    for user_id in (987654, stranger.id, foreign):
        with pytest.raises(NotFound, match="Member not found"):
            await run(RemoveMember, {"user_id": user_id}, actor=actor, org=org_id)

    assert foreign in await _roles(other["organization_id"])


async def test_removal_cancels_unaccepted_invitations_to_their_address_here_only(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    other = await register("other@example.com", "Other Org")
    other_org = other["organization_id"]
    member_id = await _member(org_id, "member@example.com", "member")
    later = datetime.now(UTC) + timedelta(days=3)

    async def invite(org: int, email: str, accepted: bool = False, expires: datetime = later) -> None:
        async with context(actor=SYSTEM, org=None):
            await Invitation(
                organization_id=org,
                email=email,
                role="member",
                token_hash=f"{org}-{email}-{accepted}-{expires.timestamp()}",
                expires_at=expires,
                accepted_at=datetime.now(UTC) if accepted else None,
            ).save()

    await invite(org_id, "member@example.com")
    await invite(org_id, "member@example.com", expires=datetime.now(UTC) - timedelta(days=1))  # expired, unaccepted
    await invite(org_id, "member@example.com", accepted=True)
    await invite(org_id, "someone-else@example.com")
    await invite(other_org, "member@example.com")

    await run(RemoveMember, {"user_id": member_id}, actor=user_actor(owner_id, "owner"), org=org_id)

    async with context(actor=SYSTEM, org=None):
        left = [i for i in await Invitation.query().order_by("id").get() if i.cancelled_at is None]
    assert [(i.organization_id, i.email, i.accepted_at is not None) for i in left] == [
        (org_id, "member@example.com", True),
        (org_id, "someone-else@example.com", False),
        (other_org, "member@example.com", False),
    ]


async def test_a_removed_member_is_refused_in_that_organization_only(database: Database) -> None:
    owner_id, org_a = await _owner_org()
    other = await register("other@example.com", "Other Org")
    org_b = other["organization_id"]
    target = await _member(org_a, "target@example.com", "member")
    async with context(actor=SYSTEM, org=None):
        await Membership(user_id=target, organization_id=org_b, role="admin").save()
    step = OrganizationStep(get_settings())
    header = get_settings().organization_header
    caller = Caller(Actor(type="user", id=str(target)), None)
    before = await step.resolve_headers({header: str(org_a)}, caller)
    assert before.organization_id == org_a

    await run(RemoveMember, {"user_id": target}, actor=user_actor(owner_id, "owner"), org=org_a)

    with pytest.raises(CallerDenied):
        await step.resolve_headers({header: str(org_a)}, caller)
    with pytest.raises(CallerDenied):
        await resolve_stored_member(target, org_a)
    still = await step.resolve_headers({header: str(org_b)}, caller)
    assert still.actor.roles == frozenset({"admin"})
    assert (await resolve_stored_member(target, org_b)).roles == frozenset({"admin"})


async def test_removal_is_audited(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    member_id = await _member(org_id, "member@example.com", "member")

    await run(RemoveMember, {"user_id": member_id}, actor=user_actor(owner_id, "owner"), org=org_id)
    with pytest.raises(PolicyDenied):
        await run(RemoveMember, {"user_id": owner_id}, actor=user_actor(member_id, "member"), org=org_id)

    async with context(actor=SYSTEM, org=None):
        entries = await AuditEntry.where(action="remove_member").order_by("id").get()
    done, refused = entries
    assert (done.outcome, done.actor_type, done.actor_id) == ("succeeded", "user", str(owner_id))
    assert done.organization_id == org_id
    assert done.inputs == {"user_id": member_id}
    assert (refused.outcome, refused.error) == ("denied", "PolicyDenied")
    assert refused.actor_id == str(member_id)


def _key_actor(role: str) -> Actor:
    """An API key, as the request layer makes it (`bast.auth.request`): no user id, the key's one role."""
    return Actor(type="api_key", id="1", roles=frozenset({role}))


async def test_an_admin_api_key_cannot_remove_an_owner(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    member_id = await _member(org_id, "member@example.com", "member")

    with pytest.raises(PolicyDenied, match="Only an owner can remove an owner"):
        await run(RemoveMember, {"user_id": owner_id}, actor=_key_actor("admin"), org=org_id)
    await run(RemoveMember, {"user_id": member_id}, actor=_key_actor("admin"), org=org_id)

    assert await _roles(org_id) == {owner_id: "owner"}


async def test_an_owner_api_key_removes_an_owner_but_not_the_last(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    second_owner = await _member(org_id, "second@example.com", "owner")
    key = _key_actor("owner")

    await run(RemoveMember, {"user_id": second_owner}, actor=key, org=org_id)
    with pytest.raises(InvalidInput, match="An organization must keep at least one owner") as caught:
        await run(RemoveMember, {"user_id": owner_id}, actor=key, org=org_id)

    assert caught.value.details == {"user_id": [{"code": "last_owner", "message": "The last owner cannot be removed"}]}
    assert await _roles(org_id) == {owner_id: "owner"}


@pytest.mark.parametrize("role", ["owner", "admin", "member"])
async def test_removal_emits_member_removed_with_the_role_removed(database: Database, role: str) -> None:
    """The membership is deleted and the audit entry records only the input: the event keeps the role."""
    owner_id, org_id = await _owner_org()
    target = await _member(org_id, "target@example.com", role)
    seen: list[tuple[str, Any]] = []
    stop = events.observe(lambda name, payload: seen.append((name, payload)))
    try:
        await run(RemoveMember, {"user_id": target}, actor=user_actor(owner_id, "owner"), org=org_id)
    finally:
        stop()

    assert [p for name, p in seen if name == "member.removed"] == [
        {"organization_id": org_id, "user_id": target, "role": role}
    ]


async def test_a_refused_removal_emits_nothing(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    seen: list[str] = []
    stop = events.observe(lambda name, payload: seen.append(name))
    try:
        with pytest.raises(InvalidInput):
            await run(RemoveMember, {"user_id": owner_id}, actor=_key_actor("owner"), org=org_id)
    finally:
        stop()

    assert "member.removed" not in seen


async def test_api_keys_survive_removal(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    member_id = await _member(org_id, "member@example.com", "member")
    _, prefix, secret_hash = new_api_key()
    async with context(actor=SYSTEM, org=None):
        await ApiKey(name="ci", prefix=prefix, secret_hash=secret_hash, role="agent", organization_id=org_id).save()

    await run(RemoveMember, {"user_id": member_id}, actor=user_actor(owner_id, "owner"), org=org_id)

    async with context(actor=SYSTEM, org=None):
        assert await ApiKey.where(organization_id=org_id).count() == 1


async def test_an_invitation_accepted_after_its_id_was_read_is_not_cancelled(database: Database) -> None:
    _, org_id = await _owner_org()
    async with context(actor=SYSTEM, org=None):
        invitation = Invitation(
            organization_id=org_id,
            email="late@example.com",
            role="member",
            token_hash="late",
            expires_at=datetime.now(UTC) + timedelta(days=1),
            accepted_at=datetime.now(UTC),  # accepted between the read of the ids and the cancel
        )
        await invitation.save()
        await _cancel_by_id(current_context(), [invitation.id])
    async with context(actor=SYSTEM, org=None):
        assert (await Invitation.where(id=invitation.id).first_or_fail()).cancelled_at is None


async def _invite(org_id: int, email: str, actor: Actor) -> str:
    """Invite `email` into the organization as `actor` through InviteMember; returns the mailed token."""
    await run(InviteMember, {"email": email, "role": "member"}, actor=actor, org=org_id)
    return token_in(outbox()[-1].text or "")


async def _invited(org_id: int) -> list[str]:
    """The addresses of the organization's invitations that are not cancelled (removal cancels; the rows stay)."""
    async with context(actor=SYSTEM, org=None):
        rows = await Invitation.where(organization_id=org_id).order_by("id").get()
        return [i.email for i in rows if i.cancelled_at is None]


async def test_removal_cancels_the_invitations_the_member_sent(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    admin_id = await _member(org_id, "admin@example.com", "admin")
    admin = user_actor(admin_id, "admin")
    token = await _invite(org_id, "friend@example.com", admin)
    await _invite(org_id, "stale@example.com", admin)
    async with context(actor=SYSTEM, org=None):  # expired, never accepted: cancelled too
        stale = await Invitation.where(email="stale@example.com").first_or_fail()
        stale.expires_at = datetime.now(UTC) - timedelta(days=1)
        await stale.save()

    await run(RemoveMember, {"user_id": admin_id}, actor=user_actor(owner_id, "owner"), org=org_id)

    assert await _invited(org_id) == []
    with pytest.raises(InvalidInput, match="Invalid or expired invitation"):
        await run(AcceptInvitation, {"token": token, "password": PASSWORD, "name": "Friend"})
    async with context(actor=SYSTEM, org=None):
        assert await Membership.where(user_id=admin_id, organization_id=org_id).count() == 0


async def test_removal_keeps_invitations_others_sent_and_accepted_ones(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    owner = user_actor(owner_id, "owner")
    admin_id = await _member(org_id, "admin@example.com", "admin")
    other_admin_id = await _member(org_id, "other-admin@example.com", "admin")
    admin = user_actor(admin_id, "admin")
    await _invite(org_id, "from-owner@example.com", owner)
    await _invite(org_id, "from-other-admin@example.com", user_actor(other_admin_id, "admin"))
    joined = await _invite(org_id, "joined@example.com", admin)
    await run(AcceptInvitation, {"token": joined, "password": PASSWORD, "name": "Joined"})
    await _invite(org_id, "pending@example.com", admin)

    await run(RemoveMember, {"user_id": admin_id}, actor=owner, org=org_id)

    assert await _invited(org_id) == ["from-owner@example.com", "from-other-admin@example.com", "joined@example.com"]
    async with context(actor=SYSTEM, org=None):
        accepted = await Invitation.where(email="joined@example.com").first_or_fail()
    assert accepted.accepted_at is not None
    assert accepted.invited_by_id == admin_id


async def test_removal_keeps_the_invitations_the_member_sent_in_another_organization(database: Database) -> None:
    owner_id, org_a = await _owner_org()
    other = await register("other@example.com", "Other Org")
    org_b = other["organization_id"]
    admin_id = await _member(org_a, "admin@example.com", "admin")
    async with context(actor=SYSTEM, org=None):
        await Membership(user_id=admin_id, organization_id=org_b, role="admin").save()
    await _invite(org_a, "friend@example.com", user_actor(admin_id, "admin"))
    token = await _invite(org_b, "friend@example.com", user_actor(admin_id, "admin"))

    await run(RemoveMember, {"user_id": admin_id}, actor=user_actor(owner_id, "owner"), org=org_a)

    assert await _invited(org_a) == []
    assert await _invited(org_b) == ["friend@example.com"]
    result = await run(AcceptInvitation, {"token": token, "password": PASSWORD, "name": "Friend"})
    assert result == {"ok": True, "organization_id": org_b}


async def test_invite_member_records_the_inviting_user(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    await _invite(org_id, "by-user@example.com", user_actor(owner_id, "owner"))

    async with context(actor=SYSTEM, org=None):
        invitation = await Invitation.where(organization_id=org_id).first_or_fail()
    assert invitation.invited_by_id == owner_id


@pytest.mark.parametrize(
    "caller",
    [_key_actor("owner"), Actor(type="agent", id="7", roles=frozenset({"owner"})), system("seed")],
    ids=["api_key", "agent", "system"],
)
async def test_invite_member_records_no_inviter_for_a_caller_with_no_user_id(database: Database, caller: Actor) -> None:
    _, org_id = await _owner_org()
    await _invite(org_id, "no-user@example.com", caller)

    async with context(actor=SYSTEM, org=None):
        invitation = await Invitation.where(organization_id=org_id).first_or_fail()
    assert (invitation.email, invitation.invited_by_id) == ("no-user@example.com", None)


async def test_removal_leaves_invitations_with_no_inviter_unless_to_their_address(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    admin_id = await _member(org_id, "admin@example.com", "admin")
    later = datetime.now(UTC) + timedelta(days=3)
    async with context(actor=SYSTEM, org=None):  # from before the inviter was recorded: no `invited_by_id`
        for email in ("legacy@example.com", "admin@example.com"):
            await Invitation(
                organization_id=org_id, email=email, role="member", token_hash=f"legacy-{email}", expires_at=later
            ).save()
    await _invite(org_id, "keyed@example.com", _key_actor("owner"))  # an API key's: no inviter either

    await run(RemoveMember, {"user_id": admin_id}, actor=user_actor(owner_id, "owner"), org=org_id)

    assert await _invited(org_id) == ["legacy@example.com", "keyed@example.com"]


class _Cancels:
    """The parameter count of every UPDATE on `invitations` while it is open (removal cancels by UPDATE)."""

    def __init__(self, database: Database) -> None:
        self.engine = database.engine.sync_engine
        self.parameters: list[int] = []

    def _seen(self, conn: Any, cursor: Any, statement: str, parameters: Any, context_: Any, executemany: bool) -> None:
        if " ".join(statement.split()).upper().startswith("UPDATE INVITATIONS"):
            self.parameters.append(len(parameters) if isinstance(parameters, list | tuple | dict) else 0)

    def __enter__(self) -> "_Cancels":
        event.listen(self.engine, "before_cursor_execute", self._seen)
        return self

    def __exit__(self, *exc: object) -> None:
        event.remove(self.engine, "before_cursor_execute", self._seen)


async def test_removal_cancels_more_invitations_than_one_batch(database: Database) -> None:
    """As tests/auth/test_many_tokens.py does for refresh tokens: more ids than one statement takes (SQL Server's
    2100-parameter cap), both kinds (to their address, and sent by them), all cancelled, REVOKE_BATCH at a time."""
    owner_id, org_id = await _owner_org()
    admin_id = await _member(org_id, "admin@example.com", "admin")
    many = REVOKE_BATCH * 2 + 10
    table = Invitation.__table__
    now = datetime.now(UTC)
    rows = [
        {
            "organization_id": org_id,
            "email": "admin@example.com" if n % 2 else f"guest-{n}@example.com",
            "role": "member",
            "token_hash": f"bulk-{n}",
            "expires_at": now + timedelta(days=1),
            "invited_by_id": None if n % 2 else admin_id,
            "created_at": now,
            "updated_at": now,
        }
        for n in range(many)
    ]
    async with context(actor=SYSTEM, org=None) as ctx:
        for start in range(0, many, 500):
            await ctx.session.execute(insert(table), rows[start : start + 500])
    assert len(await _invited(org_id)) == many

    with _Cancels(database) as cancels:
        await run(RemoveMember, {"user_id": admin_id}, actor=user_actor(owner_id, "owner"), org=org_id)

    assert await _invited(org_id) == []
    assert len(cancels.parameters) == 3, cancels.parameters
    assert max(cancels.parameters) == REVOKE_BATCH + 2, cancels.parameters  # the ids, cancelled_at, updated_at
