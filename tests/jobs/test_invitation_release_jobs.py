"""`release_invitations` with the `jobs` feature (design 17tnw2buww3, 3.4): after the caller's commit, one
`invitations.deliver` job per held invitation, as the system actor "invitations" in its organization; each delivers
its invitation once, and the mail then goes out as a `mail.send` job whose receipt marks the invitation sent."""

from collections.abc import Iterator

import pytest

import bast.organizations.delivery_job  # noqa: F401  # pyright: ignore[reportUnusedImport]  (registers invitations.deliver before an app is built)
from bast import run_action
from bast._context import Context, context, system
from bast.actions import _registry_snapshot, spec_for  # pyright: ignore[reportPrivateUsage]
from bast.auth.actions import Register
from bast.auth.tokens import decode_access_token
from bast.jobs import run_pending
from bast.organizations import DeliveryStatus, Invitation, InviteMember, release_invitations
from tests.auth.test_auth_actions import PASSWORD, user_actor  # pyright: ignore[reportPrivateUsage]
from tests.jobs.conftest import Build, queued
from tests.jobs.test_mail_send import memory, run_mail

FEATURES = ("database", "auth", "organizations", "audit", "jobs", "mail")
SYSTEM = system("test")


@pytest.fixture(autouse=True)
def _own_registry() -> Iterator[None]:
    setup["complete"] = False
    with _registry_snapshot():
        yield


setup: dict[str, bool] = {"complete": False}  # the app's "Complete Setup": `hold` answers True until it is done


def _holding() -> type[InviteMember]:
    class Holding(InviteMember, override=True):
        """Invite, holding every mail until the app's setup is complete and it releases them."""

        async def hold(self, ctx: Context, invitation: Invitation) -> bool:
            return not setup["complete"]

    return Holding


async def _statuses() -> list[str]:
    async with context(actor=SYSTEM, org=None):
        return [invitation.delivery_status for invitation in await Invitation.where().order_by("id").get()]


async def test_a_release_queues_one_job_per_held_invitation(build: Build) -> None:
    await build(FEATURES, mail_mailer="memory")
    holding = _holding()
    registered = await run_action(
        spec_for(Register),
        {"email": "owner@example.com", "password": PASSWORD, "name": "Owner", "organization_name": "Acme"},
        actor=SYSTEM, organization_id=None, via="internal",
    )  # fmt: skip
    owner = user_actor(decode_access_token(registered["access_token"]), "owner")
    org_id = registered["organization_id"]
    for email in ("a@example.com", "b@example.com"):
        await run_action(spec_for(holding), {"email": email, "role": "member"}, actor=owner, organization_id=org_id, via="internal")
    setup["complete"] = True
    async with context(actor=owner, org=org_id) as ctx:
        release_invitations(ctx)
        release_invitations(ctx)  # twice: still one delivery each

    jobs = [envelope for envelope in await queued() if envelope.name == "invitations.deliver"]
    assert len(jobs) == 4
    assert {(e.actor.type, e.actor.id, e.organization_id) for e in jobs} == {("system", "invitations", org_id)}
    assert await run_pending() == 4
    assert await _statuses() == [DeliveryStatus.QUEUED, DeliveryStatus.QUEUED]
    assert await run_mail() == 2
    assert sorted(message.to[0] for message, _ in memory().sent) == ["a@example.com", "b@example.com"]
    assert await _statuses() == [DeliveryStatus.SENT, DeliveryStatus.SENT]
