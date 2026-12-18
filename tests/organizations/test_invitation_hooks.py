"""The hooks of `InviteMember` and `AcceptInvitation` (design 17tnw2buww3, 2.4): when they run, what they get, and
that a refusal in any of them rolls back everything, Bast's writes included."""

from collections.abc import Iterator
from typing import Any

import pytest

from bast import run_action
from bast._context import ANONYMOUS, Actor, Context, context, current_context, system
from bast.actions import ExtraInput, _registry_snapshot, spec_for  # pyright: ignore[reportPrivateUsage]
from bast.audit import AuditEntry
from bast.auth import User, hash_password
from bast.database import Database
from bast.errors import ConfigurationError, InvalidInput, PolicyDenied
from bast.organizations import AcceptInvitation, Invitation, InviteMember, Membership, MembershipStatus
from bast.organizations.actions import InvitationDraft, invitation_rows
from tests.auth.test_auth_actions import PASSWORD, _owner_org, outbox, run, token_in, user_actor  # pyright: ignore[reportPrivateUsage]
from tests.support.invitation_models import InvitationNote
from tests.support.shop_models import Customer

SYSTEM = system("test")
calls: list[tuple[str, Any]] = []


@pytest.fixture(autouse=True)
def _own_registry() -> Iterator[None]:
    calls.clear()
    with _registry_snapshot():
        yield


async def _invite(owner_id: int, org_id: int, email: str = "new@example.com", role: str = "member") -> str:
    await run(InviteMember, {"email": email, "role": role}, actor=user_actor(owner_id, "owner"), org=org_id)
    return token_in(outbox()[-1].text or "")


async def _invitations() -> list[Invitation]:
    async with context(actor=SYSTEM, org=None):
        return await Invitation.where().get()


# --- InviteMember -----------------------------------------------------------------------------------------------


class _Seats(ExtraInput):
    warehouse_ids: list[int] = []


def _invite_override() -> type[InviteMember]:
    class SeatInvite(InviteMember, override=True):
        """Invite, checking seats."""

        Extra = _Seats

        async def check(self, ctx: Context, draft: InvitationDraft, extra: ExtraInput) -> None:
            calls.append(("check", (ctx.organization_id, draft, extra)))
            if draft.email.startswith("full"):
                raise InvalidInput("No seats left", details={"email": "No seats left"})

        async def created(self, ctx: Context, invitation: Invitation, extra: ExtraInput) -> None:
            calls.append(("created", (invitation.id, invitation.email, len(outbox()))))
            assert isinstance(extra, _Seats)
            for warehouse in extra.warehouse_ids:
                await _note(ctx, invitation, f"warehouse {warehouse}")
            if invitation.email.startswith("late"):
                raise PolicyDenied("Not today")

    return SeatInvite


async def _note(ctx: Context, invitation: Invitation, text: str) -> None:
    """Write an `InvitationNote` in the invitation's organization (the inviting context already acts there)."""
    assert ctx.organization_id == invitation.organization_id
    await InvitationNote(invitation_id=invitation.id, text=text).save()


async def test_invite_hooks_run_in_order_with_the_draft_and_the_extra(database: Database) -> None:
    cls = _invite_override()
    owner_id, org_id = await _owner_org()
    payload = {"email": "new@example.com", "role": "member", "warehouse_ids": [7]}
    await run_action(spec_for(cls), payload, actor=user_actor(owner_id, "owner"), organization_id=org_id, via="internal")

    [invitation] = await _invitations()
    assert [name for name, _ in calls] == ["check", "created"]
    organization, draft, extra = calls[0][1]
    assert organization == org_id
    assert draft == InvitationDraft(organization_id=org_id, email="new@example.com", role="member", invited_by_id=owner_id)
    assert extra == _Seats(warehouse_ids=[7])
    assert calls[1][1] == (invitation.id, "new@example.com", 0)  # saved, and the mail not yet sent
    assert len(outbox()) == 1
    async with context(actor=SYSTEM, org=org_id):
        assert [note.text for note in await InvitationNote.where().get()] == ["warehouse 7"]


@pytest.mark.parametrize(("email", "error"), [("full@example.com", InvalidInput), ("late@example.com", PolicyDenied)])
async def test_a_refusal_in_an_invite_hook_saves_and_sends_nothing(
    database: Database, email: str, error: type[Exception]
) -> None:
    cls = _invite_override()
    owner_id, org_id = await _owner_org()
    with pytest.raises(error):
        await run_action(
            spec_for(cls),
            {"email": email, "role": "member", "warehouse_ids": [7]},
            actor=user_actor(owner_id, "owner"),
            organization_id=org_id,
            via="internal",
        )
    assert await _invitations() == []
    assert outbox() == []
    async with context(actor=SYSTEM, org=org_id):
        assert await InvitationNote.where().get() == []


async def test_bast_checks_run_before_the_check_hook(database: Database) -> None:
    cls = _invite_override()
    owner_id, org_id = await _owner_org()
    with pytest.raises(PolicyDenied):  # an admin cannot grant "owner": refused before the hook
        await run_action(
            spec_for(cls), {"email": "x@example.com", "role": "owner"}, actor=user_actor(owner_id, "admin"),
            organization_id=org_id, via="internal",
        )  # fmt: skip
    assert calls == []


# --- AcceptInvitation -------------------------------------------------------------------------------------------


class _Locations(ExtraInput):
    all_locations: bool = True


def _accept_override() -> type[AcceptInvitation]:
    class LocationAccept(AcceptInvitation, override=True):
        """Accept, copying location access."""

        Extra = _Locations

        async def check(self, ctx: Context, invitation: Invitation, user: User, extra: ExtraInput) -> None:
            calls.append(("check", (ctx.organization_id, invitation.id, user.id, user.email)))
            if extra == _Locations(all_locations=False):
                raise InvalidInput("Pick a location", details={"all_locations": "Pick one"})

        async def new_account(self, ctx: Context, invitation: Invitation, user: User, extra: ExtraInput) -> None:
            calls.append(("new_account", (user.id, user.email)))
            user.name = user.name + " (invited)"

        async def accepted(
            self, scoped: Context | None, invitation: Invitation, user: User, membership: Membership, extra: ExtraInput
        ) -> None:
            calls.append(("accepted", (scoped is not None, membership.role, membership.status)))
            if scoped is None:
                return
            assert current_context() is scoped
            calls.append(("scoped", (scoped.organization_id, scoped.actor)))
            await Customer(name=user.name, email=user.email).save()
            if user.email.startswith("late"):
                raise InvalidInput("Too late", details={"token": "Too late"})

    return LocationAccept


async def _accept(cls: type[AcceptInvitation], payload: dict[str, Any], actor: Actor = ANONYMOUS) -> Any:
    return await run_action(spec_for(cls), payload, actor=actor, organization_id=None, via="internal")


async def test_accept_hooks_for_a_new_account(database: Database) -> None:
    cls = _accept_override()
    owner_id, org_id = await _owner_org()
    token = await _invite(owner_id, org_id)

    result = await _accept(cls, {"token": token, "password": PASSWORD, "name": "Newcomer"})

    assert result["ok"] is True
    assert [name for name, _ in calls] == ["check", "new_account", "accepted", "scoped"]
    assert calls[0][1][0] is None  # no organization yet
    assert calls[0][1][2:] == (None, "new@example.com")  # the account Bast is about to create, unsaved
    assert calls[1][1] == (None, "new@example.com")
    assert calls[2][1] == (True, "member", MembershipStatus.ACTIVE)
    async with context(actor=SYSTEM, org=None):
        user = await User.where(email="new@example.com").first()
        assert user is not None and user.name == "Newcomer (invited)"
    assert calls[3][1] == (org_id, Actor(type="user", id=str(user.id), roles=frozenset({"member"})))
    async with context(actor=SYSTEM, org=org_id):
        [customer] = await Customer.where().get()
        assert (customer.email, customer.organization_id) == ("new@example.com", org_id)


async def test_accept_hooks_for_an_existing_account(database: Database) -> None:
    cls = _accept_override()
    owner_id, org_id = await _owner_org()
    async with context(actor=SYSTEM, org=None):
        existing = User(email="known@example.com", password_hash=hash_password(PASSWORD), name="Known")
        await existing.save()
    token = await _invite(owner_id, org_id, "known@example.com", "admin")

    await _accept(cls, {"token": token, "password": PASSWORD})

    assert [name for name, _ in calls] == ["check", "accepted", "scoped"]  # no new account
    assert calls[0][1][2] == existing.id
    assert calls[1][1] == (True, "admin", MembershipStatus.ACTIVE)


async def test_a_refused_accept_check_leaves_the_invitation_unspent(database: Database) -> None:
    cls = _accept_override()
    owner_id, org_id = await _owner_org()
    token = await _invite(owner_id, org_id)

    with pytest.raises(InvalidInput):
        await _accept(cls, {"token": token, "password": PASSWORD, "name": "N", "all_locations": False})

    [invitation] = await _invitations()
    assert invitation.accepted_at is None
    async with context(actor=SYSTEM, org=None):
        assert await User.where(email="new@example.com").first() is None


async def test_a_refusal_in_accepted_rolls_back_bast_writes_too(database: Database) -> None:
    cls = _accept_override()
    owner_id, org_id = await _owner_org()
    token = await _invite(owner_id, org_id, "late@example.com")

    with pytest.raises(InvalidInput):
        await _accept(cls, {"token": token, "password": PASSWORD, "name": "Late"})

    [invitation] = await _invitations()
    assert invitation.accepted_at is None
    async with context(actor=SYSTEM, org=None):
        assert await User.where(email="late@example.com").first() is None
        assert len(await Membership.where(organization_id=org_id).get()) == 1  # the owner's only
    async with context(actor=SYSTEM, org=org_id):
        assert await Customer.where().get() == []


async def test_accepted_gets_no_scope_for_a_membership_that_is_not_active(database: Database) -> None:
    cls = _accept_override()
    owner_id, org_id = await _owner_org()
    async with context(actor=SYSTEM, org=None):
        member = User(email="paused@example.com", password_hash=hash_password(PASSWORD), name="Paused")
        await member.save()
        await Membership(
            user_id=member.id, organization_id=org_id, role="member", status=MembershipStatus.SUSPENDED
        ).save()
    token = await _invite(owner_id, org_id, "paused@example.com")

    await _accept(cls, {"token": token, "password": PASSWORD})

    assert calls[-1] == ("accepted", (False, "member", MembershipStatus.SUSPENDED))


async def test_the_audit_entry_records_the_invitations_organization(database: Database) -> None:
    cls = _accept_override()
    owner_id, org_id = await _owner_org()
    token = await _invite(owner_id, org_id)

    await _accept(cls, {"token": token, "password": PASSWORD, "name": "Newcomer"})

    async with context(actor=SYSTEM, org=None):
        [entry] = await AuditEntry.where(action="accept_invitation").get()
    assert (entry.outcome, entry.organization_id) == ("succeeded", org_id)


async def test_without_an_override_no_hook_runs_and_the_audit_is_unchanged(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    token = await _invite(owner_id, org_id)

    await run(AcceptInvitation, {"token": token, "password": PASSWORD, "name": "Plain"})

    async with context(actor=SYSTEM, org=None):
        [entry] = await AuditEntry.where(action="accept_invitation").get()
    assert entry.organization_id is None
    assert calls == []


# --- invitation_rows ---------------------------------------------------------------------------------------------


async def test_invitation_rows_reads_only_that_invitations_rows(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    await _invite(owner_id, org_id, "a@example.com")
    await _invite(owner_id, org_id, "b@example.com")
    first, second = sorted(await _invitations(), key=lambda row: row.id)
    async with context(actor=SYSTEM, org=org_id):
        await InvitationNote(invitation_id=first.id, text="first").save()
        await InvitationNote(invitation_id=second.id, text="second").save()

    async with context(actor=ANONYMOUS, org=None):  # as `check` runs: in no organization
        rows = await invitation_rows(first, InvitationNote)
    assert [row.text for row in rows] == ["first"]


async def test_invitation_rows_refuses_a_model_that_does_not_belong_to_invitations(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    await _invite(owner_id, org_id)
    [invitation] = await _invitations()
    async with context(actor=ANONYMOUS, org=None):
        with pytest.raises(ConfigurationError, match="belongs to Invitation"):
            await invitation_rows(invitation, Customer)
        with pytest.raises(ConfigurationError, match="tenant model"):
            await invitation_rows(invitation, Membership)
