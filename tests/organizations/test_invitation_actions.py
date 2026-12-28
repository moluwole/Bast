"""`ResendInvitation`, `CancelInvitation` and `ListInvitations` (design 17tnw2buww3, 3.8): each reads an invitation
of the caller's organization only (another's is "Invitation not found"); a resend runs the delivery again with a new
token and a new expiry after a cooldown; a cancel closes the invitation; the list shows each one's delivery state."""

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import update

from bast._context import Actor, context, system
from bast.auth.actions import utcnow
from bast.database import Database
from bast.errors import Busy, InvalidInput, NotFound, PolicyDenied
from bast.organizations import (
    AcceptInvitation,
    CancelInvitation,
    DeliveryStatus,
    Invitation,
    InviteMember,
    ListInvitations,
    ResendInvitation,
)
from bast.settings import Settings
from tests.auth.test_auth_actions import PASSWORD, _owner_org, outbox, register, run, token_in, user_actor  # pyright: ignore[reportPrivateUsage]
from bast.auth.tokens import decode_access_token

SYSTEM = system("test")


async def _setup() -> tuple[Actor, int, Any]:
    owner_id, org_id = await _owner_org()
    owner = user_actor(owner_id, "owner")
    result = await run(InviteMember, {"email": "new@example.com", "role": "member"}, actor=owner, org=org_id)
    return owner, org_id, result["id"]


async def _set(**values: Any) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        await ctx.session.execute(update(Invitation.__table__).values(**values))


async def _row() -> Invitation:
    async with context(actor=SYSTEM, org=None):
        [invitation] = await Invitation.where().get()
        return invitation


def _accept(token: str) -> Any:
    return run(AcceptInvitation, {"token": token, "password": PASSWORD, "name": "New"})


# --- resend ----------------------------------------------------------------------------------------------------


async def test_a_resend_waits_for_the_cooldown_then_mints_a_new_token(database: Database) -> None:
    owner, org_id, invitation_id = await _setup()
    first = token_in(outbox()[-1].text or "")
    with pytest.raises(Busy) as raised:
        await run(ResendInvitation, {"invitation_id": invitation_id}, actor=owner, org=org_id)
    assert 1 <= raised.value.retry_after <= 60
    await _set(last_delivered_at=utcnow() - timedelta(seconds=61))
    result = await run(ResendInvitation, {"invitation_id": invitation_id}, actor=owner, org=org_id)
    assert set(result) == {"ok", "expires_at"}
    assert len(outbox()) == 2
    second = token_in(outbox()[-1].text or "")
    assert first != second
    assert (await _row()).deliveries == 2
    with pytest.raises(InvalidInput):
        await _accept(first)  # the old link stopped working
    await _accept(second)


async def test_an_expired_invitation_is_resent_with_a_new_expiry(database: Database) -> None:
    owner, org_id, invitation_id = await _setup()
    await _set(expires_at=utcnow() - timedelta(days=1), last_delivered_at=utcnow() - timedelta(days=8))
    await run(ResendInvitation, {"invitation_id": invitation_id}, actor=owner, org=org_id)
    expires_at = (await _row()).expires_at
    assert expires_at is not None and expires_at > utcnow() + timedelta(days=6)
    await _accept(token_in(outbox()[-1].text or ""))


@pytest.mark.parametrize(
    ("column", "entry"),
    [
        ("accepted_at", {"code": "already_accepted", "message": "Already accepted"}),
        ("cancelled_at", {"code": "cancelled", "message": "Cancelled"}),
    ],
)
async def test_a_closed_invitation_is_not_resent(database: Database, column: str, entry: dict[str, str]) -> None:
    owner, org_id, invitation_id = await _setup()
    await _set(**{column: utcnow()}, last_delivered_at=utcnow() - timedelta(days=1))
    with pytest.raises(InvalidInput) as refused:
        await run(ResendInvitation, {"invitation_id": invitation_id}, actor=owner, org=org_id)
    assert refused.value.details == {"invitation_id": [entry]}
    assert len(outbox()) == 1


async def test_another_organizations_invitation_is_not_found(database: Database) -> None:
    _, _, invitation_id = await _setup()
    other = await register("other@example.com", "Other Org")
    stranger = user_actor(decode_access_token(other["access_token"]), "owner")
    for action in (ResendInvitation, CancelInvitation):
        with pytest.raises(NotFound) as raised:
            await run(action, {"invitation_id": invitation_id}, actor=stranger, org=other["organization_id"])
        assert raised.value.message == "Invitation not found"
    with pytest.raises(NotFound):
        await run(ResendInvitation, {"invitation_id": 99999}, actor=stranger, org=other["organization_id"])


async def test_a_member_may_not_resend_cancel_or_list(database: Database) -> None:
    owner, org_id, invitation_id = await _setup()
    member = user_actor(int(owner.id), "member")
    for action, payload in ((ResendInvitation, {"invitation_id": invitation_id}), (CancelInvitation, {"invitation_id": invitation_id}), (ListInvitations, {})):
        with pytest.raises(PolicyDenied):
            await run(action, payload, actor=member, org=org_id)


async def test_a_new_account_needs_a_password_and_a_name(database: Database) -> None:
    await _setup()
    token = token_in(outbox()[-1].text or "")
    needed = [{"code": "missing", "message": "Required to create the account"}]
    with pytest.raises(InvalidInput) as raised:
        await run(AcceptInvitation, {"token": token})
    assert raised.value.details == {"password": needed, "name": needed}
    with pytest.raises(InvalidInput) as raised:
        await run(AcceptInvitation, {"token": token, "password": PASSWORD})
    assert raised.value.details == {"name": needed}


# --- cancel ----------------------------------------------------------------------------------------------------


async def test_a_cancelled_invitation_cannot_be_accepted_and_frees_the_address(database: Database) -> None:
    owner, org_id, invitation_id = await _setup()
    token = token_in(outbox()[-1].text or "")
    assert await run(CancelInvitation, {"invitation_id": invitation_id}, actor=owner, org=org_id) == {"ok": True}
    assert (await _row()).cancelled_at is not None
    with pytest.raises(InvalidInput):
        await _accept(token)
    assert await run(CancelInvitation, {"invitation_id": invitation_id}, actor=owner, org=org_id) == {"ok": True}
    await run(InviteMember, {"email": "new@example.com", "role": "member"}, actor=owner, org=org_id)


async def test_an_accepted_invitation_cannot_be_cancelled(database: Database) -> None:
    owner, org_id, invitation_id = await _setup()
    await _accept(token_in(outbox()[-1].text or ""))
    with pytest.raises(InvalidInput):
        await run(CancelInvitation, {"invitation_id": invitation_id}, actor=owner, org=org_id)


# --- list ------------------------------------------------------------------------------------------------------


async def test_the_list_shows_each_invitation_newest_first_without_a_secret(database: Database) -> None:
    owner, org_id, invitation_id = await _setup()
    await run(InviteMember, {"email": "second@example.com", "role": "admin"}, actor=owner, org=org_id)
    listed = await run(ListInvitations, {}, actor=owner, org=org_id)
    assert [row["email"] for row in listed] == ["second@example.com", "new@example.com"]
    row = listed[1]
    assert row["id"] == invitation_id
    assert set(row) == {
        "id", "email", "role", "delivery_status", "delivery_failure", "sent_at", "expires_at", "accepted_at",
        "cancelled_at", "invited_by",
    }  # fmt: skip
    assert (row["delivery_status"], row["delivery_failure"]) == (DeliveryStatus.SENT, None)
    assert row["invited_by"] is not None
    other = await register("other@example.com", "Other Org")
    stranger = user_actor(decode_access_token(other["access_token"]), "owner")
    assert await run(ListInvitations, {}, actor=stranger, org=other["organization_id"]) == []


async def test_a_queued_invitation_with_no_receipt_reads_as_stale(database: Database, settings: Settings) -> None:
    owner, org_id, _ = await _setup()
    await _set(delivery_status=DeliveryStatus.QUEUED, last_delivered_at=utcnow() - timedelta(seconds=3601))
    [row] = await run(ListInvitations, {}, actor=owner, org=org_id)
    assert (row["delivery_status"], row["delivery_failure"]) == (DeliveryStatus.FAILED, "stale")
    settings.invitation_receipt_timeout = 7200
    [row] = await run(ListInvitations, {}, actor=owner, org=org_id)
    assert (row["delivery_status"], row["delivery_failure"]) == (DeliveryStatus.QUEUED, None)


async def test_an_admin_may_not_resend_an_invitation_with_a_role_only_an_owner_grants(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    owner = user_actor(owner_id, "owner")
    invited = await run(InviteMember, {"email": "boss@example.com", "role": "owner"}, actor=owner, org=org_id)
    await _set(expires_at=utcnow() - timedelta(days=1), last_delivered_at=utcnow() - timedelta(days=8))
    admin = user_actor(owner_id, "admin")
    with pytest.raises(PolicyDenied):
        await run(ResendInvitation, {"invitation_id": invited["id"]}, actor=admin, org=org_id)
    assert len(outbox()) == 1
    await run(ResendInvitation, {"invitation_id": invited["id"]}, actor=owner, org=org_id)
    assert len(outbox()) == 2


async def test_an_expired_invitation_is_not_resent_beside_a_newer_open_one(database: Database) -> None:
    owner, org_id, expired_id = await _setup()
    await _set(expires_at=utcnow() - timedelta(days=1), last_delivered_at=utcnow() - timedelta(days=8))
    await run(InviteMember, {"email": "new@example.com", "role": "admin"}, actor=owner, org=org_id)
    with pytest.raises(InvalidInput) as refused:
        await run(ResendInvitation, {"invitation_id": expired_id}, actor=owner, org=org_id)
    assert refused.value.details == {"email": [{"code": "invitation_open", "message": "An invitation to this address is already open"}]}
    assert len(outbox()) == 2


async def test_an_invitation_is_not_resent_to_an_address_that_became_a_member(database: Database) -> None:
    from bast.organizations import Membership

    owner, org_id, invitation_id = await _setup()
    await _set(last_delivered_at=utcnow() - timedelta(days=1))
    joined = await register("new@example.com", "Elsewhere")  # the address joins by another path
    async with context(actor=SYSTEM, org=None):
        await Membership(user_id=decode_access_token(joined["access_token"]), organization_id=org_id, role="member").save()
    with pytest.raises(InvalidInput) as refused:
        await run(ResendInvitation, {"invitation_id": invitation_id}, actor=owner, org=org_id)
    assert refused.value.details == {"email": [{"code": "already_member", "message": "This address is already a member of the organization"}]}
    assert len(outbox()) == 1


async def test_a_second_cancel_keeps_the_first_cancelled_at(database: Database) -> None:
    owner, org_id, invitation_id = await _setup()
    await run(CancelInvitation, {"invitation_id": invitation_id}, actor=owner, org=org_id)
    first = (await _row()).cancelled_at
    await run(CancelInvitation, {"invitation_id": invitation_id}, actor=owner, org=org_id)
    assert (await _row()).cancelled_at == first


@pytest.mark.parametrize("column", ["accepted_at", "cancelled_at"])
async def test_a_closed_invitation_never_reads_as_stale(database: Database, column: str) -> None:
    owner, org_id, _ = await _setup()
    await _set(
        **{column: utcnow()}, delivery_status=DeliveryStatus.QUEUED, last_delivered_at=utcnow() - timedelta(days=1)
    )
    [row] = await run(ListInvitations, {}, actor=owner, org=org_id)
    assert (row["delivery_status"], row["delivery_failure"]) == (DeliveryStatus.QUEUED, None)


async def test_a_queued_invitation_just_inside_the_timeout_is_not_stale(database: Database) -> None:
    owner, org_id, _ = await _setup()
    await _set(delivery_status=DeliveryStatus.QUEUED, last_delivered_at=utcnow() - timedelta(seconds=3590))
    [row] = await run(ListInvitations, {}, actor=owner, org=org_id)
    assert (row["delivery_status"], row["delivery_failure"]) == (DeliveryStatus.QUEUED, None)


def test_the_receipt_timeout_defaults_past_the_mail_jobs_max_age_with_jobs(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    import bast.organizations.actions as actions

    assert actions._receipt_timeout() == 3600  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(actions, "get_hooks", lambda: SimpleNamespace(jobs=object()))
    assert actions._receipt_timeout() == settings.mail_job_max_age + 600  # pyright: ignore[reportPrivateUsage]
    settings.invitation_receipt_timeout = 120
    assert actions._receipt_timeout() == 120  # pyright: ignore[reportPrivateUsage]


async def test_a_resend_runs_the_overrides_check_with_the_caller_as_inviter(database: Database) -> None:
    from bast.actions import _registry_snapshot  # pyright: ignore[reportPrivateUsage]
    from bast.organizations import InvitationDraft

    with _registry_snapshot():

        class OwnersInviteManagers(InviteMember, override=True):
            """Only an owner invites an admin."""

            async def check(self, ctx: Any, draft: InvitationDraft, extra: Any) -> None:
                if draft.role == "admin" and "owner" not in ctx.actor.roles:
                    raise PolicyDenied("Only an owner invites an admin")

        owner_id, org_id = await _owner_org()
        owner, admin = user_actor(owner_id, "owner"), user_actor(owner_id, "admin")
        invited = await run(OwnersInviteManagers, {"email": "m@example.com", "role": "admin"}, actor=owner, org=org_id)
        await _set(expires_at=utcnow() - timedelta(days=1), last_delivered_at=utcnow() - timedelta(days=8))
        with pytest.raises(PolicyDenied):
            await run(ResendInvitation, {"invitation_id": invited["id"]}, actor=admin, org=org_id)
        assert len(outbox()) == 1
        await run(ResendInvitation, {"invitation_id": invited["id"]}, actor=owner, org=org_id)
        assert len(outbox()) == 2


async def test_a_seat_count_in_check_can_leave_out_the_invitation_being_resent(database: Database) -> None:
    from bast.actions import _registry_snapshot  # pyright: ignore[reportPrivateUsage]
    from bast.organizations import InvitationDraft

    with _registry_snapshot():

        class OneSeat(InviteMember, override=True):
            """One pending invitation at most: a seat."""

            async def check(self, ctx: Any, draft: InvitationDraft, extra: Any) -> None:
                pending = [
                    row for row in await Invitation.where(organization_id=draft.organization_id).get()
                    if row.accepted_at is None and row.cancelled_at is None and row.id != draft.invitation_id
                ]  # fmt: skip
                if pending:
                    raise InvalidInput("No seats left", details={"email": "No seats left"})

        owner_id, org_id = await _owner_org()
        owner = user_actor(owner_id, "owner")
        invited = await run(OneSeat, {"email": "a@example.com", "role": "member"}, actor=owner, org=org_id)
        with pytest.raises(InvalidInput):
            await run(OneSeat, {"email": "b@example.com", "role": "member"}, actor=owner, org=org_id)
        await _set(last_delivered_at=utcnow() - timedelta(days=1))
        await run(ResendInvitation, {"invitation_id": invited["id"]}, actor=owner, org=org_id)
        assert len(outbox()) == 2
