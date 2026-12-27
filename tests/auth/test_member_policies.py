"""An app's own "members.invite", "members.manage", "api_keys.create", "api_keys.manage" and "roles.assign"
(17tnw2bwm43), and the two policies that keep a looser one safe: "roles.grant" (which role may be handed out) and
"members.act_on" (who may be removed, suspended or reinstated). With their defaults a caller below admin reaches only
the roles they hold, and Bast's own rules about owners hold whatever an app's policy says."""

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import update

from bast import policy
from bast._context import Actor, context, system
from bast.auth import ApiKey, CreateApiKey, ListApiKeys, RevokeApiKey, RotateApiKey, User, new_api_key
from bast.auth.actions import utcnow
from bast.database import Database
from bast.errors import ConfigurationError, PolicyDenied
from bast.organizations import (
    CancelInvitation,
    Invitation,
    InviteMember,
    ListInvitations,
    ListMembers,
    Membership,
    MembershipStatus,
    ReinstateMember,
    RemoveMember,
    ResendInvitation,
    SuspendMember,
)
from tests.auth.test_auth_actions import _owner_org, outbox, run, user_actor  # pyright: ignore[reportPrivateUsage]

SYSTEM = system("test")
REPLACEABLE = ("members.invite", "members.manage", "api_keys.create", "api_keys.manage", "roles.assign")
GRANT = "Your role cannot grant this role"
ACT_ON = "Your role cannot act on this member"


def _leads(actor: Actor, record: object | None) -> bool:
    return any(actor.has_role(role) for role in ("owner", "admin", "team_lead"))


def _anyone(actor: Actor, record: object | None) -> bool:
    return True


def _let_leads_in(*names: str) -> None:
    for name in names or REPLACEABLE:
        policy(name)(_leads)


async def _member(org_id: int, name: str, role: str, status: str = MembershipStatus.ACTIVE) -> int:
    async with context(actor=SYSTEM, org=None):
        user = User(email=f"{name}@example.com", password_hash="unusable", name=name.title())
        await user.save()
        await Membership(user_id=user.id, organization_id=org_id, role=role, status=status).save()
        return user.id


async def _key(org_id: int, role: str) -> int:
    _, prefix, secret_hash = new_api_key()
    async with context(actor=SYSTEM, org=None):
        key = ApiKey(name="k", organization_id=org_id, prefix=prefix, secret_hash=secret_hash, role=role)
        await key.save()
        return key.id


async def _status(user_id: int) -> str | None:
    async with context(actor=SYSTEM, org=None):
        found = await Membership.where(user_id=user_id).first()
        return None if found is None else found.status


async def _open_invitations() -> set[str]:
    async with context(actor=SYSTEM, org=None):
        return {i.email for i in await Invitation.where(cancelled_at=None).get()}


CALLERS = pytest.mark.parametrize("kind", ["user", "api_key", "agent"])


async def _lead(org_id: int, kind: str) -> Actor:
    """A caller whose only role is `team_lead`: a user, an API key or an agent."""
    if kind == "user":
        return user_actor(await _member(org_id, "lead", "team_lead"), "team_lead")
    if kind == "api_key":
        return Actor(type="api_key", id=str(await _key(org_id, "team_lead")), roles=frozenset({"team_lead"}))
    return Actor(type="agent", id="helper", roles=frozenset({"team_lead"}))


# --- which names an app may replace -------------------------------------------------------------------------------


@pytest.mark.parametrize("name", [*REPLACEABLE, "roles.grant", "members.act_on"])
def test_an_app_replaces_the_policy_once(name: str) -> None:
    policy(name)(_leads)
    with pytest.raises(ConfigurationError, match="already registered"):
        policy(name)(_anyone)


@pytest.mark.parametrize("name", ["email.verified", "invitations.deliver"])
def test_a_fixed_policy_is_not_replaceable(name: str) -> None:
    with pytest.raises(ConfigurationError, match="already registered"):
        policy(name)(_leads)


# --- the defaults, with nothing replaced --------------------------------------------------------------------------


async def test_with_nothing_replaced_someone_below_admin_reaches_none_of_the_actions(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    owner = user_actor(owner_id, "owner")
    target, key_id = await _member(org_id, "target", "team_lead"), await _key(org_id, "team_lead")
    invited = await run(InviteMember, {"email": "a@example.com", "role": "team_lead"}, actor=owner, org=org_id)
    lead = await _lead(org_id, "user")
    calls: list[tuple[Any, dict[str, Any]]] = [
        (InviteMember, {"email": "b@example.com", "role": "team_lead"}),
        (ResendInvitation, {"invitation_id": invited["id"]}),
        (CancelInvitation, {"invitation_id": invited["id"]}),
        (ListInvitations, {}),
        (ListMembers, {}),
        (RemoveMember, {"user_id": target}),
        (SuspendMember, {"user_id": target}),
        (ReinstateMember, {"user_id": target}),
        (CreateApiKey, {"name": "k", "role": "team_lead"}),
        (ListApiKeys, {}),
        (RotateApiKey, {"id": key_id}),
        (RevokeApiKey, {"id": key_id}),
    ]
    for action, inputs in calls:
        with pytest.raises(PolicyDenied):
            await run(action, inputs, actor=lead, org=org_id)


async def test_an_admin_keeps_every_right_over_any_role_but_owner(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    owner = user_actor(owner_id, "owner")
    admin = user_actor(await _member(org_id, "admin", "admin"), "admin")
    for role in ("admin", "auditor"):
        target = await _member(org_id, f"target-{role}", role)
        await run(SuspendMember, {"user_id": target}, actor=admin, org=org_id)
        await run(ReinstateMember, {"user_id": target}, actor=admin, org=org_id)
        await run(RemoveMember, {"user_id": target}, actor=admin, org=org_id)
        await run(InviteMember, {"email": f"{role}@new.example", "role": role}, actor=admin, org=org_id)
        made = await run(CreateApiKey, {"name": "k", "role": role}, actor=admin, org=org_id)
        rotated = await run(RotateApiKey, {"id": made["id"]}, actor=admin, org=org_id)
        await run(RevokeApiKey, {"id": rotated["id"]}, actor=admin, org=org_id)
    by_owner = await run(InviteMember, {"email": "o@new.example", "role": "owner"}, actor=owner, org=org_id)
    assert await run(CancelInvitation, {"invitation_id": by_owner["id"]}, actor=admin, org=org_id) == {"ok": True}


async def test_an_admin_reinstates_a_suspended_owner_as_before(database: Database) -> None:
    _, org_id = await _owner_org()
    admin = user_actor(await _member(org_id, "admin", "admin"), "admin")
    second = await _member(org_id, "second", "owner", MembershipStatus.SUSPENDED)
    await run(ReinstateMember, {"user_id": second}, actor=admin, org=org_id)
    assert await _status(second) == MembershipStatus.ACTIVE


# --- only the gate replaced: a caller below admin reaches the roles they hold ---------------------------------------


@CALLERS
async def test_a_caller_below_admin_grants_only_a_role_they_hold(database: Database, kind: str) -> None:
    _, org_id = await _owner_org()
    _let_leads_in()
    lead = await _lead(org_id, kind)
    for role in ("admin", "member", "auditor"):
        with pytest.raises(PolicyDenied) as invited:
            await run(InviteMember, {"email": "x@example.com", "role": role}, actor=lead, org=org_id)
        assert invited.value.message == GRANT
        with pytest.raises(PolicyDenied) as made:
            await run(CreateApiKey, {"name": "k", "role": role}, actor=lead, org=org_id)
        assert made.value.message == GRANT
    with pytest.raises(PolicyDenied) as owner_role:
        await run(InviteMember, {"email": "x@example.com", "role": "owner"}, actor=lead, org=org_id)
    assert owner_role.value.message == "Only an owner can grant the owner role"
    assert await _open_invitations() == set() and outbox() == []

    await run(InviteMember, {"email": "x@example.com", "role": "team_lead"}, actor=lead, org=org_id)
    await run(CreateApiKey, {"name": "k", "role": "team_lead"}, actor=lead, org=org_id)


@CALLERS
async def test_a_caller_below_admin_resends_and_cancels_only_invitations_to_a_role_they_hold(
    database: Database, kind: str
) -> None:
    owner_id, org_id = await _owner_org()
    owner = user_actor(owner_id, "owner")
    ids = {
        role: (await run(InviteMember, {"email": f"{role}@new.example", "role": role}, actor=owner, org=org_id))["id"]
        for role in ("owner", "admin", "team_lead")
    }
    async with context(actor=SYSTEM, org=None) as ctx:
        await ctx.session.execute(update(Invitation.__table__).values(last_delivered_at=utcnow() - timedelta(hours=1)))
    _let_leads_in()
    lead = await _lead(org_id, kind)
    mailed = len(outbox())
    for role in ("owner", "admin"):
        for action in (ResendInvitation, CancelInvitation):
            with pytest.raises(PolicyDenied):
                await run(action, {"invitation_id": ids[role]}, actor=lead, org=org_id)
    assert len(outbox()) == mailed

    await run(ResendInvitation, {"invitation_id": ids["team_lead"]}, actor=lead, org=org_id)
    await run(CancelInvitation, {"invitation_id": ids["team_lead"]}, actor=lead, org=org_id)
    assert await _open_invitations() == {"owner@new.example", "admin@new.example"}


@CALLERS
async def test_a_caller_below_admin_rotates_and_revokes_only_keys_with_a_role_they_hold(
    database: Database, kind: str
) -> None:
    _, org_id = await _owner_org()
    keys = {role: await _key(org_id, role) for role in ("owner", "admin", "member", "team_lead")}
    _let_leads_in()
    lead = await _lead(org_id, kind)
    for role in ("owner", "admin", "member"):
        for action in (RotateApiKey, RevokeApiKey):
            with pytest.raises(PolicyDenied):
                await run(action, {"id": keys[role]}, actor=lead, org=org_id)
    async with context(actor=SYSTEM, org=None):
        assert {key.id for key in await ApiKey.query().get()} >= set(keys.values())

    rotated = await run(RotateApiKey, {"id": keys["team_lead"]}, actor=lead, org=org_id)
    assert rotated["role"] == "team_lead"
    assert await run(RevokeApiKey, {"id": rotated["id"]}, actor=lead, org=org_id) == {"ok": True}


@CALLERS
async def test_a_caller_below_admin_acts_only_on_members_with_a_role_they_hold(database: Database, kind: str) -> None:
    _, org_id = await _owner_org()
    people = {role: await _member(org_id, f"a-{role}", role) for role in ("owner", "admin", "member")}
    away = await _member(org_id, "away", "admin", MembershipStatus.SUSPENDED)
    peer = await _member(org_id, "peer", "team_lead")
    _let_leads_in()
    lead = await _lead(org_id, kind)
    for role in ("admin", "member"):
        for action in (RemoveMember, SuspendMember):
            with pytest.raises(PolicyDenied) as refused:
                await run(action, {"user_id": people[role]}, actor=lead, org=org_id)
            assert refused.value.message == ACT_ON
    with pytest.raises(PolicyDenied) as owner:
        await run(RemoveMember, {"user_id": people["owner"]}, actor=lead, org=org_id)
    assert owner.value.message == "Only an owner can remove an owner"
    with pytest.raises(PolicyDenied):
        await run(ReinstateMember, {"user_id": away}, actor=lead, org=org_id)
    assert [await _status(user_id) for user_id in people.values()] == ["active"] * 3
    assert await _status(away) == MembershipStatus.SUSPENDED

    await run(SuspendMember, {"user_id": peer}, actor=lead, org=org_id)
    await run(ReinstateMember, {"user_id": peer}, actor=lead, org=org_id)
    await run(RemoveMember, {"user_id": peer}, actor=lead, org=org_id)
    assert await _status(peer) is None


async def test_a_refused_suspension_leaves_the_members_invitations_open(database: Database) -> None:
    _, org_id = await _owner_org()
    admin_id = await _member(org_id, "admin", "admin")
    await run(InviteMember, {"email": "x@example.com", "role": "member"}, actor=user_actor(admin_id, "admin"), org=org_id)
    _let_leads_in()
    lead = await _lead(org_id, "user")
    with pytest.raises(PolicyDenied):
        await run(SuspendMember, {"user_id": admin_id}, actor=lead, org=org_id)
    assert await _open_invitations() == {"x@example.com"}


# --- the app's own "roles.grant" and "members.act_on" ---------------------------------------------------------------


async def test_an_apps_grant_rule_gets_the_role_and_replaces_the_default(database: Database) -> None:
    _, org_id = await _owner_org()
    _let_leads_in("members.invite")
    asked: list[object] = []

    @policy("roles.grant")
    async def grant(actor: Actor, role: str | None) -> bool:
        asked.append(role)
        return actor.has_role("team_lead") and role == "member"

    lead = await _lead(org_id, "user")
    await run(InviteMember, {"email": "x@example.com", "role": "member"}, actor=lead, org=org_id)
    with pytest.raises(PolicyDenied):
        await run(InviteMember, {"email": "y@example.com", "role": "team_lead"}, actor=lead, org=org_id)
    # It is asked about admins and owners too, so an app can guard a role it ranks above admin.
    admin = user_actor(await _member(org_id, "admin", "admin"), "admin")
    with pytest.raises(PolicyDenied):
        await run(InviteMember, {"email": "z@example.com", "role": "auditor"}, actor=admin, org=org_id)
    assert asked == ["member", "team_lead", "auditor"]


async def test_an_apps_act_on_rule_gets_the_membership(database: Database) -> None:
    _, org_id = await _owner_org()
    mine, theirs = await _member(org_id, "mine", "member"), await _member(org_id, "theirs", "member")
    _let_leads_in("members.manage")

    @policy("members.act_on")
    def own_team(actor: Actor, membership: Membership | None) -> bool:
        return membership is not None and membership.role == "member" and membership.user_id == mine

    lead = await _lead(org_id, "user")
    await run(RemoveMember, {"user_id": mine}, actor=lead, org=org_id)
    with pytest.raises(PolicyDenied):
        await run(RemoveMember, {"user_id": theirs}, actor=lead, org=org_id)


async def test_no_app_rule_loosens_the_owner_rules(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    owner_key = await _key(org_id, "owner")
    _let_leads_in()
    policy("roles.grant")(_anyone)
    policy("members.act_on")(_anyone)
    lead = await _lead(org_id, "user")
    await _member(org_id, "second", "owner")
    refused: list[tuple[Any, dict[str, Any]]] = [
        (InviteMember, {"email": "x@example.com", "role": "owner"}),
        (CreateApiKey, {"name": "k", "role": "owner"}),
        (RotateApiKey, {"id": owner_key}),
        (RevokeApiKey, {"id": owner_key}),
        (RemoveMember, {"user_id": owner_id}),
    ]
    for action, inputs in refused:
        with pytest.raises(PolicyDenied, match="Only an owner"):
            await run(action, inputs, actor=lead, org=org_id)


# --- an app's own subclass, with a policy of its own ---------------------------------------------------------------


async def test_an_apps_own_subclass_asks_both_policies_too(database: Database) -> None:
    policy("support.act")(lambda actor, record: actor.has_role("support"))

    class SupportInvite(InviteMember):
        """Invite someone, for the support team."""

        policy = "support.act"
        path = "/support/invite"

    class SupportSuspend(SuspendMember):
        """Suspend someone, for the support team."""

        policy = "support.act"
        path = "/support/suspend"

    _, org_id = await _owner_org()
    support = user_actor(await _member(org_id, "sam", "support"), "support")
    member = await _member(org_id, "mia", "member")
    invite = {"email": "new@example.com", "role": "member"}

    with pytest.raises(PolicyDenied, match=GRANT):
        await run(SupportInvite, invite, actor=support, org=org_id)
    with pytest.raises(PolicyDenied, match=ACT_ON):
        await run(SupportSuspend, {"user_id": member}, actor=support, org=org_id)
    assert await _open_invitations() == set()
    assert await _status(member) == MembershipStatus.ACTIVE

    policy("roles.grant")(lambda actor, role: actor.has_role("support") and role == "member")
    policy("members.act_on")(lambda actor, target: actor.has_role("support"))
    await run(SupportInvite, invite, actor=support, org=org_id)
    await run(SupportSuspend, {"user_id": member}, actor=support, org=org_id)
    assert await _open_invitations() == {"new@example.com"}
    assert await _status(member) == MembershipStatus.SUSPENDED
