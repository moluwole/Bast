"""The invitation mail caps (design 17tnw2buww3, 3.6): `INVITATION_MAILS_PER_ADDRESS_PER_DAY` (default 5) counts every
delivery to one address from one organization, in the rate-limit store, keyed by an HMAC so no address is stored;
`INVITATION_MAILS_PER_ORGANIZATION_PER_DAY` (default 0, none) every delivery of the organization. Over a cap an invite
or a resend is refused (`invitation_mail_limit`) and nothing is saved; in a release the invitation stays held with
`limit`. Cancelling and inviting again counts against the same cap. Without `rate_limits` the address cap is skipped
with a start-up warning, and the organization cap is refused."""

import logging
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from bast import Bast
from bast._context import Context, context, system
from bast.actions import _registry_snapshot  # pyright: ignore[reportPrivateUsage]
from bast.database import engine as bast_db
from bast.errors import ConfigurationError
from bast.organizations import Invitation, InviteMember, release_invitations
from bast.organizations.mail_cap import LIMIT_MESSAGE
from bast.settings import Settings
from bast.testing import TestClient
from bast.testing.database import create_tables, drop_tables, test_database_url
from bast.testing.result import Via
from tests.auth.test_auth_actions import outbox  # pyright: ignore[reportPrivateUsage]

FEATURES = ("database", "auth", "audit", "organizations", "mail", "mcp", "realtime", "rate_limits")
DOORS: tuple[Via, ...] = ("rest", "graphql", "websocket", "internal")
SYSTEM = system("test")


@pytest.fixture(autouse=True)
def _own_registry() -> Iterator[None]:
    with _registry_snapshot():
        yield


@asynccontextmanager
async def _running(settings: Settings, tmp_path: Path, features: tuple[str, ...] = FEATURES, **updates: Any) -> AsyncGenerator[TestClient]:
    configured = settings.model_copy(
        update={
            "database_url": test_database_url(tmp_path), "mail_mailer": "memory", "rate_limit_store": "memory",
            "realtime_broker": "memory", **updates,
        }
    )  # fmt: skip
    app = Bast(modules=[], features=features, settings=configured)
    engine = app.database.engine
    try:
        await create_tables(engine)
        async with TestClient(app) as running:
            yield running
    finally:
        try:
            await drop_tables(engine)
        finally:
            await engine.dispose()
            bast_db.reset()


LIMITED: dict[str, Any] = {"email": [{"code": "limit", "message": LIMIT_MESSAGE}]}
"""The cap's entry: the reason `limit` is its code (17tnw2bvm2r)."""


async def _open(email: str) -> list[Invitation]:
    async with context(actor=SYSTEM, org=None):
        return [row for row in await Invitation.where(email=email).get() if row.cancelled_at is None]


@pytest.mark.parametrize("via", DOORS)
async def test_invite_cancel_and_invite_again_count_against_one_address_cap(
    settings: Settings, tmp_path: Path, fresh_process: None, via: Via
) -> None:
    async with _running(settings, tmp_path, invitation_mails_per_address_per_day=2) as client:
        org = await client.orgs.create("Acme")
        owner = await client.users.create(email="owner@example.test", org=org, role="owner")
        acme = client.as_user(owner, org)
        for _ in range(2):
            invited = (await acme.call("invite_member", {"email": "x@example.test", "role": "member"}, via=via)).ok()
            (await acme.call("cancel_invitation", {"invitation_id": invited["id"]}, via=via)).ok()
        refused = await acme.call("invite_member", {"email": "x@example.test", "role": "member"}, via=via)
        refused.assert_error("invitation_mail_limit", details=LIMITED)
        assert await _open("x@example.test") == []  # nothing saved
        assert len(outbox()) == 2
        # Another address of the same organization has its own allowance.
        (await acme.call("invite_member", {"email": "y@example.test", "role": "member"}, via=via)).ok()


async def test_another_organization_has_its_own_allowance_and_the_store_holds_no_address(
    settings: Settings, tmp_path: Path, fresh_process: None
) -> None:
    from bast.hooks import get_hooks

    async with _running(settings, tmp_path, invitation_mails_per_address_per_day=1) as client:
        a, b = await client.orgs.create("A"), await client.orgs.create("B")
        ann = await client.users.create(email="ann@example.test", org=a, role="owner")
        bob = await client.users.create(email="bob@example.test", org=b, role="owner")
        (await client.as_user(ann, a).call("invite_member", {"email": "x@example.test", "role": "member"})).ok()
        (await client.as_user(bob, b).call("invite_member", {"email": "x@example.test", "role": "member"})).ok()
        limiter = get_hooks().rate_limiter
        assert limiter is not None
        keys = list(limiter.store._entries)  # pyright: ignore[reportAttributeAccessIssue,reportUnknownMemberType,reportUnknownArgumentType]
        assert keys and not [key for key in keys if "example" in key]


async def test_a_resend_over_the_cap_is_refused(settings: Settings, tmp_path: Path, fresh_process: None) -> None:
    async with _running(settings, tmp_path, invitation_mails_per_address_per_day=1, invitation_resend_cooldown=0) as client:
        org = await client.orgs.create("Acme")
        owner = await client.users.create(email="owner@example.test", org=org, role="owner")
        acme = client.as_user(owner, org)
        invited = (await acme.call("invite_member", {"email": "x@example.test", "role": "member"})).ok()
        resent = await acme.call("resend_invitation", {"invitation_id": invited["id"]})
        resent.assert_error("invitation_mail_limit", details=LIMITED)
        assert len(outbox()) == 1


async def test_a_release_leaves_an_invitation_over_the_cap_held_with_limit(
    settings: Settings, tmp_path: Path, fresh_process: None
) -> None:
    setup = {"complete": False}

    class Holding(InviteMember, override=True):
        """Invite, holding every mail until setup is complete."""

        async def hold(self, ctx: Context, invitation: Invitation) -> bool:
            return not setup["complete"]

    async with _running(settings, tmp_path, invitation_mails_per_organization_per_day=2) as client:
        org = await client.orgs.create("Acme")
        owner = await client.users.create(email="owner@example.test", org=org, role="owner")
        acme = client.as_user(owner, org)
        for email in ("a@example.test", "b@example.test", "c@example.test"):
            (await acme.call("invite_member", {"email": email, "role": "member"})).ok()
        assert outbox() == []
        setup["complete"] = True
        async with context(actor=SYSTEM, org=org.id) as ctx:
            release_invitations(ctx)
        assert [mail.to[0] for mail in outbox()] == ["a@example.test", "b@example.test"]
        [held] = await _open("c@example.test")
        assert (held.delivery_status, held.delivery_failure) == ("held", "limit")
    del Holding


async def test_without_rate_limits_the_address_cap_is_skipped_with_a_warning(
    settings: Settings, tmp_path: Path, fresh_process: None, caplog: pytest.LogCaptureFixture
) -> None:
    features = tuple(f for f in FEATURES if f != "rate_limits")
    with caplog.at_level(logging.WARNING):
        async with _running(settings, tmp_path, features, invitation_mails_per_address_per_day=1) as client:
            org = await client.orgs.create("Acme")
            owner = await client.users.create(email="owner@example.test", org=org, role="owner")
            acme = client.as_user(owner, org)
            for _ in range(3):
                invited = (await acme.call("invite_member", {"email": "x@example.test", "role": "member"})).ok()
                (await acme.call("cancel_invitation", {"invitation_id": invited["id"]})).ok()
    assert any("INVITATION_MAILS_PER_ADDRESS_PER_DAY" in record.getMessage() for record in caplog.records)


def test_an_organization_cap_without_rate_limits_is_refused_at_start_up(
    settings: Settings, tmp_path: Path, fresh_process: None
) -> None:
    features = tuple(f for f in FEATURES if f != "rate_limits")
    configured = settings.model_copy(
        update={"database_url": test_database_url(tmp_path), "invitation_mails_per_organization_per_day": 5}
    )
    with pytest.raises(ConfigurationError, match="INVITATION_MAILS_PER_ORGANIZATION_PER_DAY"):
        Bast(modules=[], features=features, settings=configured)
    bast_db.reset()


def test_the_caps_default_to_five_per_address_and_none_per_organization() -> None:
    fresh = Settings()
    assert (fresh.invitation_mails_per_address_per_day, fresh.invitation_mails_per_organization_per_day) == (5, 0)
