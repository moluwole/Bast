"""An app's own "members.invite", "members.manage", "roles.grant" and "members.act_on" on every door (17tnw2bwm43):
the app of the worked example in docs/policies.md, where a team lead may invite and manage plain members only.

Bast's member actions are not MCP tools, so the tool door is asked through subclasses the app marks as tools."""

from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest

from bast import Actor, Bast, Context, policy
from bast._context import context, system
from bast.audit import AuditEntry
from bast.auth import User
from bast.auth.actions import Email, Role
from bast.database import engine as bast_db
from bast.errors import PolicyDenied
from bast.mcp import tokens as _tokens  # noqa: F401  # pyright: ignore[reportUnusedImport]  # its model, before any test's registry snapshot
from bast.organizations import Invitation, InviteMember, Membership, Organization, RemoveMember, SuspendMember
from bast.settings import Settings
from bast.testing import ALL_DOORS, TestClient, Via
from bast.testing.database import create_tables, drop_tables, test_database_url

FEATURES = ("database", "auth", "audit", "organizations", "mail", "mcp", "realtime")
SYSTEM = system("test")
EVERY_DOOR = pytest.mark.parametrize("via", ALL_DOORS)


class RoleTooHigh(PolicyDenied):
    code = "role_too_high"
    default_message = "Ask an admin for this role"


class NotYourTeam(PolicyDenied):
    code = "not_your_team"
    default_message = "This person is not in your team"


def _declare() -> None:
    def managers_and_leads(actor: Actor, record: object | None) -> bool:
        return any(actor.has_role(role) for role in ("owner", "admin", "team_lead"))

    policy("members.invite")(managers_and_leads)
    policy("members.manage")(managers_and_leads)

    @policy("roles.grant")
    def grant(actor: Actor, role: str | None) -> bool:
        if actor.has_role("owner") or actor.has_role("admin") or role == "member":
            return True
        raise RoleTooHigh()

    @policy("members.act_on")
    def act_on(actor: Actor, membership: Membership | None) -> bool:
        if actor.has_role("owner") or actor.has_role("admin"):
            return True
        if membership is not None and membership.role == "member":
            return True
        raise NotYourTeam()

    class InviteTool(InviteMember):  # pyright: ignore[reportUnusedClass]
        """Invite someone."""

        tool = True
        path = "/tools/invite"

    class RenameThenInvite(InviteMember):  # pyright: ignore[reportUnusedClass]
        """Rename the organization, then invite someone."""

        tool = True
        path = "/tools/rename-then-invite"

        async def handle(self, ctx: Context, email: Email, role: Role) -> dict[str, Any]:
            organization = await Organization.find_or_fail(ctx.organization_id or 0)
            organization.name = "Renamed"
            await organization.save()
            return await super().handle(ctx, email, role)

    class SuspendTool(SuspendMember):  # pyright: ignore[reportUnusedClass]
        """Suspend someone."""

        tool = True
        path = "/tools/suspend"

    class RemoveTool(RemoveMember):  # pyright: ignore[reportUnusedClass]
        """Remove someone."""

        tool = True
        path = "/tools/remove"


@pytest.fixture
async def client(settings: Settings, tmp_path: Path, fresh_process: None) -> AsyncGenerator[TestClient]:
    _declare()
    configured = settings.model_copy(
        update={
            "database_url": test_database_url(tmp_path),
            "mail_mailer": "memory",
            "rate_limit_store": "memory",
            "realtime_broker": "memory",
        }
    )
    app = Bast(modules=[], features=FEATURES, settings=configured)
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


def _action(name: str, via: Via) -> str:
    return {"invite_member": "invite_tool", "suspend_member": "suspend_tool", "remove_member": "remove_tool"}[name] if via == "tool" else name


async def _people(client: TestClient) -> tuple[Organization, dict[str, User]]:
    org = await client.orgs.create("Acme")
    people = {
        role: await client.users.create(email=f"{role}@example.test", org=org, role=role)
        for role in ("owner", "admin", "team_lead", "member")
    }
    return org, people


async def _count(model: Any, **where: Any) -> int:
    async with context(actor=SYSTEM, org=None):
        return await model.where(**where).count()


@EVERY_DOOR
async def test_the_replaced_policies_let_a_team_lead_invite_and_manage_members(client: TestClient, via: Via) -> None:
    org, people = await _people(client)
    lead = client.as_user(people["team_lead"], org)
    invited = (await lead.call(_action("invite_member", via), {"email": "new@example.test", "role": "member"}, via=via)).ok()
    assert invited["role"] == "member"
    (await lead.call(_action("suspend_member", via), {"user_id": people["member"].id}, via=via)).ok()
    assert await _count(Membership, user_id=people["member"].id, status="suspended") == 1
    (await lead.call(_action("remove_member", via), {"user_id": people["member"].id}, via=via)).ok()
    assert await _count(Membership, user_id=people["member"].id) == 0


@EVERY_DOOR
async def test_the_replaced_policies_still_refuse_a_plain_member(client: TestClient, via: Via) -> None:
    org, people = await _people(client)
    member = client.as_user(people["member"], org)
    for name, inputs in (
        ("invite_member", {"email": "new@example.test", "role": "member"}),
        ("remove_member", {"user_id": people["team_lead"].id}),
    ):
        refused = await member.call(_action(name, via), inputs, via=via)
        assert refused.error == "forbidden", refused


@EVERY_DOOR
async def test_the_apps_own_refusal_keeps_its_code_and_message_and_nothing_is_written(client: TestClient, via: Via) -> None:
    org, people = await _people(client)
    (await client.as_user(people["admin"], org).call("invite_member", {"email": "kept@example.test", "role": "member"})).ok()
    lead = client.as_user(people["team_lead"], org)
    cases: tuple[tuple[str, dict[str, Any], type[PolicyDenied]], ...] = (
        ("invite_member", {"email": "new@example.test", "role": "admin"}, RoleTooHigh),
        ("suspend_member", {"user_id": people["admin"].id}, NotYourTeam),
        ("remove_member", {"user_id": people["admin"].id}, NotYourTeam),
    )
    for name, inputs, refusal in cases:
        refused = await lead.call(_action(name, via), inputs, via=via)
        assert (refused.error, refused.message) == (refusal.code, refusal.default_message)
        async with context(actor=SYSTEM, org=None):
            entry = await AuditEntry.query().order_by("-id").first()
        assert entry is not None and (entry.outcome, entry.via) == ("denied", via)
    assert await _count(Membership, user_id=people["admin"].id, status="active") == 1
    # Neither a new invitation, nor the admin's own cancelled by the refused suspension or removal.
    assert await _count(Invitation) == await _count(Invitation, email="kept@example.test", cancelled_at=None) == 1


@EVERY_DOOR
async def test_a_refusal_rolls_back_what_the_action_wrote_before_it(client: TestClient, via: Via) -> None:
    org, people = await _people(client)
    lead = client.as_user(people["team_lead"], org)
    refused = await lead.call("rename_then_invite", {"email": "new@example.test", "role": "admin"}, via=via)
    assert refused.error == RoleTooHigh.code, refused
    assert await _count(Organization, name="Renamed") == 0
    (await lead.call("rename_then_invite", {"email": "new@example.test", "role": "member"}, via=via)).ok()
    assert await _count(Organization, name="Renamed") == 1


@pytest.mark.parametrize("via", ["rest", "graphql", "websocket", "internal"])
async def test_resend_cancel_and_the_lists_follow_the_replaced_policies(client: TestClient, via: Via) -> None:
    org, people = await _people(client)
    admin, lead = client.as_user(people["admin"], org), client.as_user(people["team_lead"], org)
    ids = {
        role: (await admin.call("invite_member", {"email": f"{role}@new.example", "role": role})).ok()["id"]
        for role in ("admin", "member")
    }
    for name in ("resend_invitation", "cancel_invitation"):
        refused = await lead.call(name, {"invitation_id": ids["admin"]}, via=via)
        assert refused.error == RoleTooHigh.code, refused
    busy = await lead.call("resend_invitation", {"invitation_id": ids["member"]}, via=via)
    assert busy.error == "busy", busy  # allowed; only the cooldown stops it
    (await lead.call("cancel_invitation", {"invitation_id": ids["member"]}, via=via)).ok()
    assert len((await lead.call("list_invitations", {}, via=via)).ok()) == 2
    assert len((await lead.call("list_members", {}, via=via)).ok()) == 4
    denied = await client.as_user(people["member"], org).call("list_members", {}, via=via)
    assert denied.error == "forbidden", denied


@EVERY_DOOR
async def test_an_api_key_below_admin_goes_through_the_same_rules(client: TestClient, via: Via) -> None:
    org, people = await _people(client)
    key = client.as_api_key(await client.api_keys.create(org=org, role="team_lead"))
    (await key.call(_action("invite_member", via), {"email": "new@example.test", "role": "member"}, via=via)).ok()
    invited = await key.call(_action("invite_member", via), {"email": "x@example.test", "role": "admin"}, via=via)
    assert invited.error == RoleTooHigh.code, invited
    removed = await key.call(_action("remove_member", via), {"user_id": people["admin"].id}, via=via)
    assert removed.error == NotYourTeam.code, removed
