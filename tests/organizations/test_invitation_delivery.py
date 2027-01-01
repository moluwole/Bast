"""Delivering an invitation (design 17tnw2buww3, 3.3-3.5): the checks before one is created, the delivery hooks
(`hold`, `before_delivery`, `credentials`, `message`, `delivered`) on the served `InviteMember`, the delivery
status a mail receipt moves, and the expiry, from the hand-over or from the "sent" receipt."""

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import update

from bast import run_action
from bast._context import Context, context, system
from bast.actions import _registry_snapshot, spec_for  # pyright: ignore[reportPrivateUsage]
from bast.auth.actions import utcnow
from bast.database import Database
from bast.errors import InvalidInput
from bast.mail.receipts import Receipt, settle
from bast.mail.transport import PermanentMailError
from bast.organizations import (
    AcceptInvitation,
    Credentials,
    DeliveryRefused,
    DeliveryStatus,
    Invitation,
    InvitationMail,
    InviteMember,
    Organization,
)
from bast.settings import Settings
from tests.auth.test_auth_actions import PASSWORD, _owner_org, memory, outbox, run, token_in, user_actor  # pyright: ignore[reportPrivateUsage]

SYSTEM = system("test")
calls: list[str] = []


@pytest.fixture(autouse=True)
def _own_registry() -> Iterator[None]:
    calls.clear()
    with _registry_snapshot():
        yield


async def _invitation() -> Invitation:
    async with context(actor=SYSTEM, org=None):
        [invitation] = await Invitation.where().get()
        return invitation


async def _invite(cls: type[InviteMember] = InviteMember, email: str = "new@example.com", **extra: Any) -> tuple[Any, int, int]:
    owner_id, org_id = await _owner_org()
    result = await run_action(
        spec_for(cls),
        {"email": email, "role": "member", **extra},
        actor=user_actor(owner_id, "owner"),
        organization_id=org_id,
        via="internal",
    )
    return result, owner_id, org_id


# --- Bast's own delivery ----------------------------------------------------------------------------------------


async def test_the_built_in_mail_carries_the_token_and_the_receipt_marks_it_sent(database: Database) -> None:
    result, _, _ = await _invite()
    [message] = outbox()
    assert message.to == ("new@example.com",)
    assert message.subject == "You are invited to join Acme Corp"
    assert "It expires in 7 days." in (message.text or "")
    token = token_in(message.text or "")
    invitation = await _invitation()
    assert invitation.delivery_status == DeliveryStatus.SENT  # the memory transport's receipt, after the commit
    assert invitation.sent_at is not None and invitation.delivery_failure is None
    assert invitation.expires_at is not None
    assert result["expires_at"] == invitation.expires_at.isoformat()
    assert token not in repr(result)
    await run(AcceptInvitation, {"token": token, "password": PASSWORD, "name": "New"})


async def test_a_failed_mail_marks_the_invitation_failed(database: Database) -> None:
    memory().fail_with = PermanentMailError("refused")
    await _invite()
    invitation = await _invitation()
    assert (invitation.delivery_status, invitation.delivery_failure) == (DeliveryStatus.FAILED, "mail")


async def test_a_receipt_for_an_older_delivery_changes_nothing(database: Database) -> None:
    await _invite()
    invitation = await _invitation()
    table = Invitation.__table__
    async with context(actor=SYSTEM, org=None) as ctx:
        await ctx.session.execute(update(table).values(delivery_status=DeliveryStatus.QUEUED))
    await settle(Receipt("invitation", invitation.id, invitation.deliveries - 1), False)
    assert (await _invitation()).delivery_status == DeliveryStatus.QUEUED
    await settle(Receipt("invitation", invitation.id, invitation.deliveries), False)
    assert (await _invitation()).delivery_status == DeliveryStatus.FAILED


@pytest.mark.parametrize("closing", ["accepted_at", "cancelled_at"])
async def test_a_receipt_after_the_invitation_closed_changes_nothing(database: Database, closing: str) -> None:
    from bast.auth.actions import utcnow

    await _invite()
    invitation = await _invitation()
    async with context(actor=SYSTEM, org=None) as ctx:
        await ctx.session.execute(
            update(Invitation.__table__).values(delivery_status=DeliveryStatus.QUEUED, **{closing: utcnow()})
        )
    await settle(Receipt("invitation", invitation.id, invitation.deliveries), True)
    after = await _invitation()
    assert (after.delivery_status, after.sent_at) == (DeliveryStatus.QUEUED, invitation.sent_at)


async def test_expiry_can_start_when_the_mail_is_sent(database: Database, settings: Settings) -> None:
    settings.invitation_expiry_starts = "sent"
    settings.invitation_lifetime = 3600
    result, _, _ = await _invite()
    assert result["expires_at"] is None  # not sent yet when the action answered
    invitation = await _invitation()
    assert invitation.sent_at is not None and invitation.expires_at is not None
    assert invitation.expires_at - invitation.sent_at == timedelta(seconds=3600)
    assert "It expires in 1 hour." in (outbox()[0].text or "")


# --- checks before creating ------------------------------------------------------------------------------------


async def test_a_second_live_invitation_to_the_address_is_refused(database: Database) -> None:
    _, owner_id, org_id = await _invite()
    with pytest.raises(InvalidInput) as raised:
        await run(InviteMember, {"email": "New@Example.com", "role": "admin"}, actor=user_actor(owner_id, "owner"), org=org_id)
    assert raised.value.details == {"email": [{"code": "invitation_open", "message": "An invitation to this address is already open"}]}
    assert len(outbox()) == 1


@pytest.mark.parametrize(
    "values", [{"cancelled_at": utcnow()}, {"accepted_at": utcnow()}, {"expires_at": utcnow() - timedelta(seconds=1)}]
)
async def test_a_closed_invitation_does_not_block_a_new_one(database: Database, values: dict[str, Any]) -> None:
    _, owner_id, org_id = await _invite()
    async with context(actor=SYSTEM, org=None) as ctx:
        await ctx.session.execute(update(Invitation.__table__).values(**values))
    await run(InviteMember, {"email": "new@example.com", "role": "member"}, actor=user_actor(owner_id, "owner"), org=org_id)
    assert len(outbox()) == 2


async def test_inviting_a_member_is_refused(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    with pytest.raises(InvalidInput) as raised:
        await run(InviteMember, {"email": "owner@example.com", "role": "member"}, actor=user_actor(owner_id, "owner"), org=org_id)
    assert raised.value.details == {"email": [{"code": "already_member", "message": "This address is already a member of the organization"}]}
    assert outbox() == []


# --- the delivery hooks ----------------------------------------------------------------------------------------


def _hooked(*, hold: bool = False, refuse: bool = False, refuse_late: bool = False) -> type[InviteMember]:
    class Hooked(InviteMember, override=True):
        """Invite, with every delivery hook."""

        async def hold(self, ctx: Context, invitation: Invitation) -> bool:
            calls.append("hold")
            return hold

        async def before_delivery(self, ctx: Context, invitation: Invitation) -> None:
            calls.append("before_delivery")
            if refuse:
                raise DeliveryRefused("limit")

        async def credentials(self, ctx: Context, invitation: Invitation, credentials: Credentials) -> None:
            calls.append("credentials")
            credentials.add("code", "ABC-123")

        async def message(
            self, ctx: Context, invitation: Invitation, organization: Organization, credentials: Credentials
        ) -> InvitationMail:
            calls.append("message")
            if refuse_late:
                raise DeliveryRefused("over_quota", "The mail quota is spent")
            assert repr(credentials) == "Credentials(token, code)"
            link = f"https://app.example.com/join?token={credentials.token}"
            return InvitationMail(f"Join {organization.name}", f"{link}\ncode {credentials.get('code')}", html="<p>hi</p>")

        async def delivered(self, ctx: Context, invitation: Invitation) -> None:
            calls.append("delivered")
            assert invitation.delivery_status == DeliveryStatus.QUEUED

    return Hooked


async def test_the_delivery_hooks_run_in_order_and_build_the_mail(database: Database) -> None:
    await _invite(_hooked())
    assert calls == ["hold", "before_delivery", "credentials", "message", "delivered"]
    [message] = outbox()
    assert (message.to, message.subject, message.html) == (("new@example.com",), "Join Acme Corp", "<p>hi</p>")
    assert "code ABC-123" in (message.text or "")
    token = (message.text or "").split("token=")[1].split()[0]
    await run(AcceptInvitation, {"token": token, "password": PASSWORD, "name": "New"})


async def test_a_held_invitation_sends_nothing_and_has_no_expiry(database: Database) -> None:
    result, _, _ = await _invite(_hooked(hold=True))
    assert calls == ["hold"]
    assert outbox() == []
    assert result["expires_at"] is None
    invitation = await _invitation()
    assert (invitation.delivery_status, invitation.deliveries, invitation.expires_at) == (DeliveryStatus.HELD, 0, None)


async def test_a_refused_delivery_refuses_the_invitation(database: Database) -> None:
    with pytest.raises(DeliveryRefused) as raised:
        await _invite(_hooked(refuse=True))
    assert isinstance(raised.value, InvalidInput)
    assert raised.value.reason == "limit"
    assert raised.value.details == {"email": [{"code": "limit", "message": "The invitation could not be delivered now"}]}
    assert outbox() == []
    async with context(actor=SYSTEM, org=None):
        assert await Invitation.where().get() == []


async def test_a_later_hook_refusing_keeps_its_reason_as_the_entry_code(database: Database) -> None:
    with pytest.raises(InvalidInput) as raised:
        await _invite(_hooked(refuse_late=True))
    assert not isinstance(raised.value, DeliveryRefused)  # an ordinary refusal past `before_delivery`
    assert raised.value.details == {"email": [{"code": "over_quota", "message": "The mail quota is spent"}]}
    assert outbox() == []


async def test_a_hook_answering_the_wrong_type_is_an_error(database: Database) -> None:
    class Wrong(InviteMember, override=True):
        """Invite, holding with a truthy value that is not True."""

        async def hold(self, ctx: Context, invitation: Invitation) -> bool:
            return 1  # pyright: ignore[reportReturnType]

    with pytest.raises(TypeError):
        await _invite(Wrong)
    assert outbox() == []


def test_credentials_refuse_the_token_name_and_a_second_secret_of_one_name() -> None:
    credentials = Credentials("t0ken")
    credentials.add("code", "x")
    for name in ("token", "code", ""):
        with pytest.raises(ValueError):
            credentials.add(name, "y")
    assert "t0ken" not in repr(credentials) and "x" not in str(credentials)
    with pytest.raises(KeyError):
        credentials.get("missing")
