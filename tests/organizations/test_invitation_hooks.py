"""The hooks of `InviteMember` and `AcceptInvitation` (design 17tnw2buww3, 2.4): when they run, what they get, and
that a refusal in any of them rolls back everything, Bast's writes included."""

from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import insert, select
from sqlalchemy.dialects import postgresql

from bast import run_action
from bast._context import ANONYMOUS, Actor, Context, context, current_context, system
from bast.actions import ExtraInput, _registry_snapshot, spec_for  # pyright: ignore[reportPrivateUsage]
from bast.audit import AuditEntry
from bast.auth import User, hash_password
from bast.database import Database
from bast.errors import Busy, ConfigurationError, InvalidInput, NotFound, PolicyDenied
from bast.organizations import AcceptInvitation, Invitation, InviteMember, Membership, MembershipStatus
from bast.organizations.actions import InvitationDraft, invitation_rows
from tests.auth.test_auth_actions import PASSWORD, _owner_org, outbox, register, run, token_in, user_actor  # pyright: ignore[reportPrivateUsage]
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


async def test_an_invitation_a_created_hook_closes_is_not_delivered(database: Database) -> None:
    """`deliver` refuses an invitation closed before its delivery (here by the override's own `created`)."""
    from bast.auth.actions import utcnow

    class ClosingInvite(InviteMember, override=True):
        """Invite, then cancel at once."""

        async def created(self, ctx: Context, invitation: Invitation, extra: ExtraInput) -> None:
            invitation.cancelled_at = utcnow()
            await invitation.save()

    owner_id, org_id = await _owner_org()
    with pytest.raises(InvalidInput) as refused:
        await run_action(
            spec_for(ClosingInvite), {"email": "new@example.com", "role": "member"}, actor=user_actor(owner_id, "owner"),
            organization_id=org_id, via="internal",
        )  # fmt: skip
    assert refused.value.details == {"invitation_id": [{"code": "not_open", "message": "Accepted or cancelled"}]}
    assert await _invitations() == []
    assert outbox() == []


@pytest.mark.parametrize("error", [NotFound("No such warehouse"), Busy("Seats are being counted")])
async def test_every_refusal_the_docs_list_rolls_the_invite_back(database: Database, error: Exception) -> None:
    class RefusingInvite(InviteMember, override=True):
        """Refuses with `error`."""

        async def check(self, ctx: Context, draft: InvitationDraft, extra: ExtraInput) -> None:
            raise error

    owner_id, org_id = await _owner_org()
    with pytest.raises(type(error)):
        await run_action(
            spec_for(RefusingInvite), {"email": "x@example.com", "role": "member"}, actor=user_actor(owner_id, "owner"),
            organization_id=org_id, via="internal",
        )  # fmt: skip
    assert await _invitations() == []
    assert outbox() == []


def _record_locks(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool]]:
    """The row locks `InviteMember` takes, by table and `key_share`."""
    import bast.organizations.actions as organization_actions

    taken: list[tuple[str, bool]] = []
    real = organization_actions.for_update

    def recording(statement: Any, table: Any, *, key_share: bool = False) -> Any:
        locked = real(statement, table, key_share=key_share)
        if table.name == "organizations":  # the SQL PostgreSQL gets (SQLite takes no row lock)
            sql = str(locked.compile(dialect=postgresql.dialect()))
            taken.append((table.name, key_share and sql.endswith("FOR NO KEY UPDATE")))
        else:
            taken.append((table.name, key_share))
        return locked

    monkeypatch.setattr(organization_actions, "for_update", recording)
    return taken


async def test_without_an_override_invite_runs_no_hook_and_still_locks_the_organization(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The built-in locks the organization too (design 17tnw2buww3, 3.2): two invitations to one address queue
    there, so only one is ever open."""
    taken = _record_locks(monkeypatch)
    owner_id, org_id = await _owner_org()

    await run(InviteMember, {"email": "new@example.com", "role": "member"}, actor=user_actor(owner_id, "owner"), org=org_id)

    assert calls == []
    assert ("organizations", True) in taken
    [invitation] = await _invitations()
    assert (invitation.email, invitation.role) == ("new@example.com", "member")
    assert len(outbox()) == 1


async def test_an_override_locks_the_organization_without_blocking_tenant_inserts(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FOR NO KEY UPDATE on PostgreSQL (`key_share`): invites to one organization queue behind each other (a
    seat count stays right), while a tenant row's foreign-key check (FOR KEY SHARE) is not blocked."""
    cls = _invite_override()
    taken = _record_locks(monkeypatch)
    owner_id, org_id = await _owner_org()

    await run_action(
        spec_for(cls), {"email": "new@example.com", "role": "member"}, actor=user_actor(owner_id, "owner"),
        organization_id=org_id, via="internal",
    )  # fmt: skip

    assert ("organizations", True) in taken
    assert ("organizations", False) not in taken


# --- AcceptInvitation -------------------------------------------------------------------------------------------


class _Locations(ExtraInput):
    all_locations: bool = True


async def _unspent_row(ctx: Context, invitation: Invitation) -> bool:
    """The invitation's row, read in the action's transaction, is not yet accepted (Bast spends it by statement)."""
    table = Invitation.__table__
    return (await ctx.session.scalar(select(table.c.accepted_at).where(table.c.id == invitation.id))) is None


def _accept_override() -> type[AcceptInvitation]:
    class LocationAccept(AcceptInvitation, override=True):
        """Accept, copying location access."""

        Extra = _Locations

        async def check(self, ctx: Context, invitation: Invitation, user: User, extra: ExtraInput) -> None:
            calls.append(("check", (ctx.organization_id, invitation.id, user.id, user.email)))
            calls.append(("unspent at check", await _unspent_row(ctx, invitation)))
            if extra == _Locations(all_locations=False):
                raise InvalidInput("Pick a location", details={"all_locations": "Pick one"})

        async def new_account(self, ctx: Context, invitation: Invitation, user: User, extra: ExtraInput) -> None:
            calls.append(("new_account", (user.id, user.email)))
            calls.append(("unspent at new_account", await _unspent_row(ctx, invitation)))
            if user.name == "Refused":
                raise PolicyDenied("No new accounts today")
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
    # check and new_account run before Bast spends the invitation
    assert [name for name, _ in calls] == [
        "check", "unspent at check", "new_account", "unspent at new_account", "accepted", "scoped",
    ]  # fmt: skip
    assert calls[1][1] is True and calls[3][1] is True
    hooks = [args for name, args in calls if not name.startswith("unspent")]
    assert hooks[0][0] is None  # no organization yet
    assert hooks[0][2:] == (None, "new@example.com")  # the account Bast is about to create, unsaved
    assert hooks[1] == (None, "new@example.com")
    assert hooks[2] == (True, "member", MembershipStatus.ACTIVE)
    async with context(actor=SYSTEM, org=None):
        user = await User.where(email="new@example.com").first()
        assert user is not None and user.name == "Newcomer (invited)"
    assert hooks[3] == (org_id, Actor(type="user", id=str(user.id), roles=frozenset({"member"})))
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

    assert [name for name, _ in calls] == ["check", "unspent at check", "accepted", "scoped"]  # no new account
    assert calls[0][1][2] == existing.id
    assert calls[2][1] == (True, "admin", MembershipStatus.ACTIVE)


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


async def test_a_refused_new_account_creates_nothing(database: Database) -> None:
    cls = _accept_override()
    owner_id, org_id = await _owner_org()
    token = await _invite(owner_id, org_id)

    with pytest.raises(PolicyDenied):
        await _accept(cls, {"token": token, "password": PASSWORD, "name": "Refused"})

    [invitation] = await _invitations()
    assert invitation.accepted_at is None
    async with context(actor=SYSTEM, org=None):
        assert await User.where(email="new@example.com").first() is None
        assert len(await Membership.where(organization_id=org_id).get()) == 1  # the owner's only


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
    token = await _invite(owner_id, org_id, "paused@example.com")  # before the address is a member: then it is refused
    async with context(actor=SYSTEM, org=None):
        member = User(email="paused@example.com", password_hash=hash_password(PASSWORD), name="Paused")
        await member.save()
        await Membership(
            user_id=member.id, organization_id=org_id, role="member", status=MembershipStatus.SUSPENDED
        ).save()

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

    other = (await register("other@example.com", "Other Org"))["organization_id"]
    # Another organization's row naming the same invitation id. Saving it is refused (the same-organization check,
    # 17tnw2bux86), so it is written as a statement, as a row stored before that check or by raw SQL would be.
    async with context(actor=SYSTEM, org=other):
        table = InvitationNote.__table__
        await current_context().session.execute(
            insert(table).values(invitation_id=first.id, text="elsewhere", organization_id=other)
        )
    async with context(actor=SYSTEM, org=other):
        assert [note.text for note in await InvitationNote.query().get()] == ["elsewhere"]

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
