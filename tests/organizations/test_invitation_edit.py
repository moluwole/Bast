"""`EditInvitation`: the role of an invitation somebody already sent, changed with no second mail and no new link
(17tnw2bwm45). Nobody can do by editing what they could not do by cancelling the invitation and inviting again."""

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select, update

import bast.organizations.actions as organization_actions
from bast import Action, events, policy
from bast._context import Actor, Context, context, system
from bast.actions import ExtraInput, _registry_snapshot  # pyright: ignore[reportPrivateUsage]
from bast.audit import AuditEntry
from bast.auth.actions import utcnow
from bast.auth.tokens import decode_access_token
from bast.change_log import ChangeEntry
from bast.database import Database
from bast.errors import Busy, InvalidInput, NotFound, PolicyDenied
from bast.organizations import (
    AcceptInvitation,
    DeliveryStatus,
    EditInvitation,
    Invitation,
    InvitationDraft,
    InviteMember,
    Membership,
    Organization,
    ResendInvitation,
    change_invitation_role,
)
from tests.auth.test_auth_actions import PASSWORD, _owner_org, outbox, register, run, token_in, user_actor  # pyright: ignore[reportPrivateUsage]
from tests.auth.test_member_policies import CALLERS, GRANT, _lead, _let_leads_in  # pyright: ignore[reportPrivateUsage]
from tests.organizations.test_one_owner import _owned_org, _owner_taken, one_owner  # noqa: F401  # pyright: ignore[reportPrivateUsage, reportUnusedImport]

SYSTEM = system("test")
EVENT = "invitation.role_changed"
heard: list[tuple[str, Any]] = []


@pytest.fixture(autouse=True)
def _own_registry() -> Iterator[None]:
    heard.clear()
    stop = events.observe(lambda name, payload: heard.append((name, payload)))
    try:
        with _registry_snapshot():
            yield
    finally:
        stop()


async def _setup(role: str = "member") -> tuple[Actor, int, Any]:
    owner_id, org_id = await _owner_org()
    owner = user_actor(owner_id, "owner")
    invited = await run(InviteMember, {"email": "new@example.com", "role": role}, actor=owner, org=org_id)
    return owner, org_id, invited["id"]


async def _set(**values: Any) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        await ctx.session.execute(update(Invitation.__table__).values(**values))


async def _row() -> dict[str, Any]:
    """The one invitation's columns, but for `updated_at`."""
    table = Invitation.__table__
    async with context(actor=SYSTEM, org=None) as ctx:
        found = (await ctx.session.execute(select(table))).mappings().one()
        return {name: value for name, value in found.items() if name != "updated_at"}


def _role_events() -> list[Any]:
    return [payload for name, payload in heard if name == EVENT]


# --- what an edit does, and leaves alone -----------------------------------------------------------------------


async def test_the_mailed_link_keeps_working_and_gives_the_new_role(database: Database) -> None:
    owner, org_id, invitation_id = await _setup()
    token = token_in(outbox()[-1].text or "")
    before = await _row()

    edited = await run(EditInvitation, {"invitation_id": invitation_id, "role": "Editor"}, actor=owner, org=org_id)

    assert edited == {"ok": True, "role": "editor"}
    assert await _row() == {**before, "role": "editor"}  # token, expiry, delivery and sender untouched
    assert len(outbox()) == 1  # nobody is told
    await run(AcceptInvitation, {"token": token, "password": PASSWORD, "name": "New"})
    async with context(actor=SYSTEM, org=None):
        assert await Membership.where(organization_id=org_id, role="editor").count() == 1


@pytest.mark.parametrize(
    "values",
    [
        {"delivery_status": DeliveryStatus.HELD, "expires_at": None},
        {"delivery_status": DeliveryStatus.QUEUED},
        {"delivery_status": DeliveryStatus.FAILED, "delivery_failure": "mail"},
        {"expires_at": utcnow() - timedelta(days=1)},
    ],
    ids=["held", "queued", "failed", "expired"],
)
async def test_every_open_state_is_edited_and_stays_as_it_is(database: Database, values: dict[str, Any]) -> None:
    owner, org_id, invitation_id = await _setup()
    await _set(**values)
    before = await _row()
    await run(EditInvitation, {"invitation_id": invitation_id, "role": "editor"}, actor=owner, org=org_id)
    assert await _row() == {**before, "role": "editor"}


async def test_a_resend_after_an_edit_mails_the_new_role(database: Database) -> None:
    owner, org_id, invitation_id = await _setup()
    await _set(expires_at=utcnow() - timedelta(days=1), last_delivered_at=utcnow() - timedelta(days=8))
    await run(EditInvitation, {"invitation_id": invitation_id, "role": "editor"}, actor=owner, org=org_id)
    await run(ResendInvitation, {"invitation_id": invitation_id}, actor=owner, org=org_id)
    assert " as editor." in (outbox()[-1].text or "")


@pytest.mark.parametrize("payload", [{}, {"role": None}, {"role": "member"}], ids=["left out", "null", "the same"])
async def test_the_same_role_changes_nothing_and_raises_no_event(database: Database, payload: dict[str, Any]) -> None:
    owner, org_id, invitation_id = await _setup()
    before = await _row()
    edited = await run(EditInvitation, {"invitation_id": invitation_id, **payload}, actor=owner, org=org_id)
    assert edited == {"ok": True, "role": "member"}
    assert await _row() == before
    assert _role_events() == []


async def test_the_event_has_both_roles_and_the_audit_entry_the_new_one(database: Database) -> None:
    owner, org_id, invitation_id = await _setup()
    await run(EditInvitation, {"invitation_id": invitation_id, "role": "editor"}, actor=owner, org=org_id)
    assert _role_events() == [
        {"organization_id": org_id, "invitation_id": invitation_id, "role": "editor", "previous_role": "member"}
    ]
    async with context(actor=SYSTEM, org=None):
        entry = await AuditEntry.where(action="edit_invitation").first_or_fail()
        assert (entry.outcome, entry.organization_id, entry.actor_id) == ("succeeded", org_id, owner.id)
        assert entry.inputs == {"invitation_id": invitation_id, "role": "editor"}
        assert await ChangeEntry.where().count() == 0  # nothing automatic


# --- which invitations -----------------------------------------------------------------------------------------


async def test_a_missing_or_foreign_invitation_is_not_found(database: Database) -> None:
    _, _, invitation_id = await _setup()
    other = await register("other@example.com", "Other Org")
    stranger = user_actor(decode_access_token(other["access_token"]), "owner")
    for wanted in (invitation_id, 99999):
        with pytest.raises(NotFound, match="Invitation not found"):
            await run(EditInvitation, {"invitation_id": wanted, "role": "editor"}, actor=stranger, org=other["organization_id"])
    assert (await _row())["role"] == "member"


@pytest.mark.parametrize(("column", "code"), [("accepted_at", "already_accepted"), ("cancelled_at", "cancelled")])
async def test_an_accepted_or_cancelled_invitation_is_refused(database: Database, column: str, code: str) -> None:
    owner, org_id, invitation_id = await _setup()
    await _set(**{column: utcnow()})
    with pytest.raises(InvalidInput) as refused:
        await run(EditInvitation, {"invitation_id": invitation_id, "role": "editor"}, actor=owner, org=org_id)
    details: Any = refused.value.details
    assert details["invitation_id"][0]["code"] == code
    assert (await _row())["role"] == "member"


# --- who may give which role -----------------------------------------------------------------------------------


@CALLERS
async def test_roles_grant_is_asked_for_the_old_and_the_new_role(database: Database, kind: str) -> None:
    owner, org_id, invitation_id = await _setup("team_lead")
    _let_leads_in()
    lead = await _lead(org_id, kind)
    with pytest.raises(PolicyDenied, match=GRANT):  # the new role is not theirs to give
        await run(EditInvitation, {"invitation_id": invitation_id, "role": "admin"}, actor=lead, org=org_id)
    await run(EditInvitation, {"invitation_id": invitation_id, "role": "admin"}, actor=owner, org=org_id)
    with pytest.raises(PolicyDenied, match=GRANT):  # nor the old one to take back
        await run(EditInvitation, {"invitation_id": invitation_id, "role": "team_lead"}, actor=lead, org=org_id)
    assert (await _row())["role"] == "admin"


async def test_with_no_role_the_current_one_is_still_checked(database: Database) -> None:
    """Nobody edits the app's own fields on an invitation they may not grant."""
    _, org_id, invitation_id = await _setup("admin")
    _let_leads_in()
    lead = await _lead(org_id, "user")
    with pytest.raises(PolicyDenied, match=GRANT):
        await run(EditInvitation, {"invitation_id": invitation_id}, actor=lead, org=org_id)


async def test_only_an_owner_makes_or_keeps_an_owner_invitation(database: Database) -> None:
    @policy("roles.grant")
    def anything(actor: Actor, role: str | None) -> bool:  # pyright: ignore[reportUnusedFunction]
        return True

    owner, org_id, invitation_id = await _setup()
    admin = Actor(type="user", id=owner.id, roles=frozenset({"admin"}))
    refused = "Only an owner can grant the owner role"
    with pytest.raises(PolicyDenied, match=refused):
        await run(EditInvitation, {"invitation_id": invitation_id, "role": "owner"}, actor=admin, org=org_id)
    await run(EditInvitation, {"invitation_id": invitation_id, "role": "owner"}, actor=owner, org=org_id)
    with pytest.raises(PolicyDenied, match=refused):
        await run(EditInvitation, {"invitation_id": invitation_id}, actor=admin, org=org_id)
    # Lowering it is what cancelling and inviting again already lets an admin do.
    await run(EditInvitation, {"invitation_id": invitation_id, "role": "member"}, actor=admin, org=org_id)
    assert (await _row())["role"] == "member"


async def test_a_second_owner_is_refused_with_one_owner_per_organization(one_owner: Database) -> None:  # noqa: F811
    owner_id, org_id = await _owned_org()
    owner = user_actor(owner_id, "owner")
    invited = await run(InviteMember, {"email": "heir@example.com", "role": "member"}, actor=owner, org=org_id)
    with pytest.raises(InvalidInput) as refused:
        await run(EditInvitation, {"invitation_id": invited["id"], "role": "owner"}, actor=owner, org=org_id)
    _owner_taken(refused.value, "role")


async def test_the_apps_own_rule_on_inviting_is_asked_with_the_new_role(database: Database) -> None:
    """Invite as a viewer, then edit to manager: the ceiling in `InviteMember.check` holds there too."""
    drafts: list[tuple[str, int | None, int | None]] = []

    class Ceiling(InviteMember, override=True):  # pyright: ignore[reportUnusedClass]
        """Invite, but no managers."""

        async def check(self, ctx: Context, draft: InvitationDraft, extra: ExtraInput) -> None:
            drafts.append((draft.role, draft.invitation_id, draft.invited_by_id))
            if draft.role == "manager":
                raise PolicyDenied("Managers are not invited")

    owner_id, org_id = await _owner_org()
    owner = user_actor(owner_id, "owner")
    invited = await run(Ceiling, {"email": "new@example.com", "role": "viewer"}, actor=owner, org=org_id)
    with pytest.raises(PolicyDenied, match="Managers are not invited"):
        await run(EditInvitation, {"invitation_id": invited["id"], "role": "manager"}, actor=owner, org=org_id)
    await run(EditInvitation, {"invitation_id": invited["id"]}, actor=owner, org=org_id)
    assert drafts == [("viewer", None, owner_id), ("manager", invited["id"], owner_id), ("viewer", invited["id"], owner_id)]
    assert (await _row())["role"] == "viewer"


# --- locks and lost races -------------------------------------------------------------------------------------


async def test_the_organization_is_locked_then_the_invitation(database: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """And nothing is read before the first lock: on MySQL and MariaDB a read fixes what the later ones see, so a seat
    count in `InviteMember.check` would miss what the wait was for."""
    owner, org_id, invitation_id = await _setup()
    locked: list[str] = []
    real, real_key = organization_actions.for_update, organization_actions.key_of

    def recording(statement: Any, table: Any, **options: Any) -> Any:
        locked.append(table.name)
        return real(statement, table, **options)

    async def reading_key(model: Any, value: Any) -> int | None:  # a query, with public ids
        locked.append("key")
        return await real_key(model, value)

    monkeypatch.setattr(organization_actions, "for_update", recording)
    monkeypatch.setattr(organization_actions, "key_of", reading_key)
    await run(EditInvitation, {"invitation_id": invitation_id, "role": "editor"}, actor=owner, org=org_id)
    assert locked == ["organizations", "key", "invitations"]


@pytest.mark.parametrize("payload", [{"role": "editor"}, {}], ids=["role", "no role"])
@pytest.mark.parametrize(
    "values",
    [{"accepted_at": utcnow()}, {"cancelled_at": utcnow()}, {"role": "viewer"}],
    ids=["accepted", "cancelled", "edited"],
)
async def test_an_edit_that_lost_a_race_is_refused(
    database: Database, monkeypatch: pytest.MonkeyPatch, values: dict[str, Any], payload: dict[str, Any]
) -> None:
    """What an accept, a cancel or another edit that committed since the read leaves in the row (SQLite: no row locks)."""
    owner, org_id, invitation_id = await _setup()
    real = organization_actions._write_role  # pyright: ignore[reportPrivateUsage]

    async def raced(ctx: Context, invitation: Invitation, role: str) -> str:
        await ctx.session.execute(update(Invitation.__table__).values(**values))
        return await real(ctx, invitation, role)

    monkeypatch.setattr(organization_actions, "_write_role", raced)
    with pytest.raises(Busy, match="The invitation changed while being edited; try again"):
        await run(EditInvitation, {"invitation_id": invitation_id, **payload}, actor=owner, org=org_id)
    assert _role_events() == []


# --- `change_invitation_role`: the same, inside an app's own action ---------------------------------------------


async def test_an_apps_own_action_changes_the_role_with_its_other_work(database: Database) -> None:
    owner, org_id, invitation_id = await _setup()

    class MoveInvitee(Action):
        """Change an invitee's role and rename the organization, together."""

        policy = "members.invite"

        async def handle(self, ctx: Context, invitation: Invitation, fail: bool = False) -> dict[str, Any]:
            invitation, previous = await change_invitation_role(ctx, invitation.id, "Editor")
            organization = await Organization.find_or_fail(invitation.organization_id)
            organization.name = "Renamed"
            await organization.save()
            if fail:
                raise InvalidInput("Not today")
            return {"role": invitation.role, "previous": previous}

    with pytest.raises(InvalidInput, match="Not today"):
        await run(MoveInvitee, {"invitation_id": invitation_id, "fail": True}, actor=owner, org=org_id)
    assert (await _row())["role"] == "member"  # rolled back with the action
    assert _role_events() == []

    moved = await run(MoveInvitee, {"invitation_id": invitation_id}, actor=owner, org=org_id)
    assert moved == {"role": "editor", "previous": "member"}
    assert (await _row())["role"] == "editor"
    assert [event["previous_role"] for event in _role_events()] == ["member"]


async def test_the_function_checks_the_caller_as_the_action_does(database: Database) -> None:
    owner, org_id, invitation_id = await _setup()
    _let_leads_in()
    lead = await _lead(org_id, "user")
    with pytest.raises(PolicyDenied, match=GRANT):
        async with context(actor=lead, org=org_id) as ctx:
            await change_invitation_role(ctx, invitation_id, "team_lead")  # the old role, member, is not theirs
    with pytest.raises(PolicyDenied, match="Only an owner"):
        async with context(actor=Actor(type="user", id=owner.id, roles=frozenset({"admin"})), org=org_id) as ctx:
            await change_invitation_role(ctx, invitation_id, "owner")
    with pytest.raises(PolicyDenied):  # no organization
        async with context(actor=owner, org=None) as ctx:
            await change_invitation_role(ctx, invitation_id, "editor")
    assert (await _row())["role"] == "member"


async def test_the_function_does_not_run_the_overrides_hooks(database: Database) -> None:
    class RefusingEdit(EditInvitation, override=True):  # pyright: ignore[reportUnusedClass]
        """Refuse every edit."""

        async def check(self, ctx: Context, invitation: Invitation, role: str, extra: ExtraInput) -> None:
            raise PolicyDenied("Never")

    owner, org_id, invitation_id = await _setup()
    async with context(actor=owner, org=org_id) as ctx:
        await change_invitation_role(ctx, invitation_id, "editor")
    assert (await _row())["role"] == "editor"


@pytest.mark.parametrize("role", ["*", "", "not a role", "x" * 65])
async def test_the_function_refuses_what_is_no_role_name(database: Database, role: str) -> None:
    """Stored, "*" would be a member with every role."""
    owner, org_id, invitation_id = await _setup()
    with pytest.raises(InvalidInput) as refused:
        async with context(actor=owner, org=org_id) as ctx:
            await change_invitation_role(ctx, invitation_id, role)
    details: Any = refused.value.details
    assert details["role"][0]["code"] == "not_a_role_name"
    assert (await _row())["role"] == "member"


@pytest.mark.parametrize("wrong", ["1", None, True])
async def test_the_function_takes_the_primary_key_only(database: Database, wrong: Any) -> None:
    owner, org_id, _ = await _setup()
    with pytest.raises(TypeError, match="primary key"):
        async with context(actor=owner, org=org_id) as ctx:
            await change_invitation_role(ctx, wrong, "editor")
