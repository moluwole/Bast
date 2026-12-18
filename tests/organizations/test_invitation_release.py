"""Held invitations and `release_invitations` (design 17tnw2buww3, 3.4), without the `jobs` feature: after the
caller's commit, each invitation still held in its organization is delivered by the internal `deliver_invitation`, in
a transaction of its own, so one failure does not stop the rest, a rollback releases nothing, and two releases (or a
release and a resend) deliver an invitation once."""

from collections.abc import Iterator
from typing import Any

import pytest

from bast import run_action
from bast._context import Context, context, system
from bast.actions import _registry_snapshot, spec_for  # pyright: ignore[reportPrivateUsage]
from bast.audit import AuditEntry
from bast.database import Database
from bast.errors import ConfigurationError
from bast.organizations import (
    DeliveryRefused,
    DeliveryStatus,
    Invitation,
    InviteMember,
    ResendInvitation,
    release_invitations,
)
from tests.auth.test_auth_actions import _owner_org, outbox, run, user_actor  # pyright: ignore[reportPrivateUsage]

SYSTEM = system("test")
refusing: set[str] = set()
breaking: set[str] = set()


@pytest.fixture(autouse=True)
def _own_registry() -> Iterator[None]:
    refusing.clear()
    breaking.clear()
    with _registry_snapshot():
        yield


def _holding() -> type[InviteMember]:
    class Holding(InviteMember, override=True):
        """Invite, holding every mail until the app releases them."""

        async def hold(self, ctx: Context, invitation: Invitation) -> bool:
            return True

        async def before_delivery(self, ctx: Context, invitation: Invitation) -> None:
            if invitation.email in breaking:
                raise RuntimeError("provider config missing")
            if invitation.email in refusing:
                raise DeliveryRefused("limit")

    return Holding


async def _held(*emails: str) -> tuple[int, int]:
    cls = _holding()
    owner_id, org_id = await _owner_org()
    for email in emails:
        await run_action(
            spec_for(cls), {"email": email, "role": "member"}, actor=user_actor(owner_id, "owner"), organization_id=org_id,
            via="internal",
        )  # fmt: skip
    assert outbox() == []
    return owner_id, org_id


async def _release(owner_id: int, org_id: int, *, times: int = 1) -> None:
    before = len(outbox())
    async with context(actor=user_actor(owner_id, "owner"), org=org_id) as ctx:
        for _ in range(times):
            release_invitations(ctx)
        assert len(outbox()) == before  # nothing before the commit


async def _rows() -> dict[str, Invitation]:
    async with context(actor=SYSTEM, org=None):
        return {invitation.email: invitation for invitation in await Invitation.where().get()}


async def test_a_release_delivers_every_held_invitation_after_the_commit(database: Database) -> None:
    owner_id, org_id = await _held("a@example.com", "b@example.com")
    await _release(owner_id, org_id)
    assert sorted(message.to[0] for message in outbox()) == ["a@example.com", "b@example.com"]
    rows = await _rows()
    assert {row.delivery_status for row in rows.values()} == {DeliveryStatus.SENT}
    assert all(row.expires_at is not None for row in rows.values())
    async with context(actor=SYSTEM, org=None):
        entries = await AuditEntry.where(action="deliver_invitation").get()
    assert [(e.outcome, e.actor_type, e.actor_id, e.organization_id) for e in entries] == [
        ("succeeded", "system", "invitations", org_id)
    ] * 2


async def test_a_rolled_back_release_delivers_nothing(database: Database) -> None:
    owner_id, org_id = await _held("a@example.com")
    with pytest.raises(RuntimeError):
        async with context(actor=user_actor(owner_id, "owner"), org=org_id) as ctx:
            release_invitations(ctx)
            raise RuntimeError("setup failed")
    assert outbox() == []
    assert (await _rows())["a@example.com"].delivery_status == DeliveryStatus.HELD


async def test_two_releases_deliver_each_invitation_once(database: Database) -> None:
    owner_id, org_id = await _held("a@example.com")
    await _release(owner_id, org_id, times=2)
    await _release(owner_id, org_id)
    assert len(outbox()) == 1
    assert (await _rows())["a@example.com"].deliveries == 1


async def test_one_failing_delivery_does_not_stop_the_rest(database: Database) -> None:
    owner_id, org_id = await _held("a@example.com", "broken@example.com", "c@example.com")
    breaking.add("broken@example.com")
    await _release(owner_id, org_id)
    assert sorted(message.to[0] for message in outbox()) == ["a@example.com", "c@example.com"]
    broken = (await _rows())["broken@example.com"]
    assert (broken.delivery_status, broken.deliveries) == (DeliveryStatus.HELD, 0)
    breaking.clear()
    await _release(owner_id, org_id)  # calling it again is the recovery
    assert len(outbox()) == 3


async def test_a_refused_delivery_stays_held_with_its_reason_and_the_next_release_retries(database: Database) -> None:
    owner_id, org_id = await _held("a@example.com", "capped@example.com")
    refusing.add("capped@example.com")
    await _release(owner_id, org_id)
    capped = (await _rows())["capped@example.com"]
    assert (capped.delivery_status, capped.delivery_failure, capped.expires_at) == (DeliveryStatus.HELD, "limit", None)
    assert [message.to[0] for message in outbox()] == ["a@example.com"]
    refusing.clear()
    await _release(owner_id, org_id)
    capped = (await _rows())["capped@example.com"]
    assert (capped.delivery_status, capped.delivery_failure) == (DeliveryStatus.SENT, None)


async def test_a_resend_delivers_a_held_invitation_and_a_release_then_skips_it(database: Database) -> None:
    owner_id, org_id = await _held("a@example.com")
    invitation_id: Any = (await _rows())["a@example.com"].id
    await run(ResendInvitation, {"invitation_id": invitation_id}, actor=user_actor(owner_id, "owner"), org=org_id)
    await _release(owner_id, org_id)
    assert len(outbox()) == 1


async def test_a_release_outside_an_organization_is_refused(database: Database) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        with pytest.raises(ConfigurationError):
            release_invitations(ctx)


async def test_only_a_system_actor_runs_deliver_invitation(database: Database) -> None:
    from bast.errors import PolicyDenied
    from bast.organizations.actions import DeliverInvitation

    owner_id, org_id = await _held("a@example.com")
    invitation_id = (await _rows())["a@example.com"].id
    with pytest.raises(PolicyDenied):
        await run(DeliverInvitation, {"invitation_id": invitation_id}, actor=user_actor(owner_id, "owner"), org=org_id)
    assert outbox() == []
