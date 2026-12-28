"""`CancelInvitation.check`: an app's own rule on cancelling an invitation (17tnw2bwp08). It runs after every check of
Bast's, with the organization and the invitation locked, and a refusal saves nothing."""

from collections.abc import AsyncGenerator, Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update

import bast.organizations.actions as organization_actions
from bast import Bast
from bast._context import Actor, Context, context, system
from bast.actions import ExtraInput, _registry_snapshot  # pyright: ignore[reportPrivateUsage]
from bast.auth import User
from bast.auth.actions import utcnow
from bast.auth.tokens import decode_access_token
from bast.database import Database
from bast.database import engine as bast_db
from bast.errors import Busy, InvalidInput, NotFound, PolicyDenied
from bast.mcp import tokens as _tokens  # noqa: F401  # pyright: ignore[reportUnusedImport]  # its model, before any test's registry snapshot
from bast.organizations import (
    AcceptInvitation,
    CancelInvitation,
    Invitation,
    InviteMember,
    Organization,
    SuspendMember,
    cancel_invitations_sent_by,
)
from bast.settings import Settings
from bast.testing import TestClient, Via
from bast.testing.database import create_tables, drop_tables, test_database_url
from tests.auth.test_auth_actions import PASSWORD, _owner_org, outbox, register, run, token_in, user_actor  # pyright: ignore[reportPrivateUsage]
from tests.organizations.test_members import _member  # pyright: ignore[reportPrivateUsage]
from tests.support.invitation_models import InvitationNote

SYSTEM = system("test")
FEATURES = ("database", "auth", "audit", "organizations", "mail", "mcp", "realtime")
calls: list[dict[str, Any]] = []


@pytest.fixture(autouse=True)
def _own_registry() -> Iterator[None]:
    calls.clear()
    with _registry_snapshot():
        yield


def _override(refusal: Exception | None = None, *, note: bool = True) -> type[CancelInvitation]:
    """An override that writes a row of the app's own (`note`), then refuses with `refusal`, if any."""

    class CheckedCancel(CancelInvitation, override=True):
        """Cancel, asking the app's own rule."""

        class Extra(ExtraInput):
            reason: str = ""

        async def check(self, ctx: Context, invitation: Invitation, extra: ExtraInput) -> None:
            table = Invitation.__table__
            stored = await ctx.session.scalar(select(table.c.cancelled_at).where(table.c.id == invitation.id))
            calls.append(
                {
                    "organization": ctx.organization_id,
                    "actor": ctx.actor.id,
                    "email": invitation.email,
                    "cancelled": invitation.cancelled_at is not None,
                    "stored_cancelled": stored is not None,
                    "extra": extra.model_dump(),
                }
            )
            if note:
                await InvitationNote(invitation_id=invitation.id, text="asked").save()
            if refusal is not None:
                raise refusal

    return CheckedCancel


async def _setup(role: str = "member") -> tuple[Actor, int, Any]:
    owner_id, org_id = await _owner_org()
    owner = user_actor(owner_id, "owner")
    invited = await run(InviteMember, {"email": "new@example.com", "role": role}, actor=owner, org=org_id)
    return owner, org_id, invited["id"]


async def _set(**values: Any) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        await ctx.session.execute(update(Invitation.__table__).values(**values))


async def _cancelled() -> list[bool]:
    async with context(actor=SYSTEM, org=None):
        return [invitation.cancelled_at is not None for invitation in await Invitation.where().get()]


async def _notes(org_id: int) -> int:
    async with context(actor=SYSTEM, org=org_id):
        return await InvitationNote.where().count()


# --- when it runs, and with what -------------------------------------------------------------------------------


async def test_the_check_gets_the_invitation_before_it_is_cancelled(database: Database) -> None:
    cls = _override()
    owner, org_id, invitation_id = await _setup()

    payload = {"invitation_id": invitation_id, "reason": "left the project"}
    assert await run(cls, payload, actor=owner, org=org_id) == {"ok": True}

    assert calls == [
        {
            "organization": org_id,
            "actor": owner.id,
            "email": "new@example.com",
            "cancelled": False,
            "stored_cancelled": False,
            "extra": {"reason": "left the project"},
        }
    ]
    assert await _cancelled() == [True]
    assert await _notes(org_id) == 1  # what it wrote is saved with the cancel


async def test_the_organization_then_the_invitation_are_locked_before_the_check(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    steps: list[str] = []
    real = organization_actions.for_update

    def recording(statement: Any, table: Any, **options: Any) -> Any:
        steps.append(table.name)
        return real(statement, table, **options)

    class OrderedCancel(CancelInvitation, override=True):
        """Notes when its check runs."""

        async def check(self, ctx: Context, invitation: Invitation, extra: ExtraInput) -> None:
            steps.append("check")

    owner, org_id, invitation_id = await _setup()
    monkeypatch.setattr(organization_actions, "for_update", recording)
    await run(OrderedCancel, {"invitation_id": invitation_id}, actor=owner, org=org_id)
    assert steps == ["organizations", "invitations", "check"]


@pytest.mark.parametrize(
    "refusal", [PolicyDenied("Not yours"), InvalidInput("Not now"), NotFound("No such site"), Busy("Being counted")]
)
async def test_a_refusal_saves_nothing_and_the_link_still_works(database: Database, refusal: Exception) -> None:
    cls = _override(refusal)
    owner, org_id, invitation_id = await _setup()
    token = token_in(outbox()[-1].text or "")

    with pytest.raises(type(refusal)) as raised:
        await run(cls, {"invitation_id": invitation_id}, actor=owner, org=org_id)

    assert raised.value is refusal
    assert len(calls) == 1
    assert await _cancelled() == [False]
    assert await _notes(org_id) == 0  # the hook's own row went with it
    await run(AcceptInvitation, {"token": token, "password": PASSWORD, "name": "New"})


async def test_a_cancelled_invitation_is_checked_again(database: Database) -> None:
    """As `roles.grant` is: a caller the app refuses gets the same answer before and after someone else's cancel."""
    cls = _override(PolicyDenied("Not yours"))
    owner, org_id, invitation_id = await _setup()
    await _set(cancelled_at=utcnow())

    with pytest.raises(PolicyDenied, match="Not yours"):
        await run(cls, {"invitation_id": invitation_id}, actor=owner, org=org_id)
    assert [call["cancelled"] for call in calls] == [True]


# --- Bast's own answers come first -----------------------------------------------------------------------------


async def test_a_missing_or_foreign_invitation_is_not_found_before_the_check(database: Database) -> None:
    cls = _override(PolicyDenied("Not yours"))
    _, _, invitation_id = await _setup()
    other = await register("other@example.com", "Other Org")
    stranger = user_actor(decode_access_token(other["access_token"]), "owner")
    for wanted in (invitation_id, 99999):
        with pytest.raises(NotFound, match="Invitation not found"):
            await run(cls, {"invitation_id": wanted}, actor=stranger, org=other["organization_id"])
    assert calls == []


async def test_an_accepted_invitation_is_refused_before_the_check(database: Database) -> None:
    cls = _override(PolicyDenied("Not yours"))
    owner, org_id, invitation_id = await _setup()
    await _set(accepted_at=utcnow())
    with pytest.raises(InvalidInput) as refused:
        await run(cls, {"invitation_id": invitation_id}, actor=owner, org=org_id)
    assert refused.value.details == {"invitation_id": [{"code": "already_accepted", "message": "Already accepted"}]}
    assert calls == []


async def test_roles_grant_is_asked_before_the_check(database: Database) -> None:
    from bast import policy

    cls = _override(PolicyDenied("Not yours"))
    owner, org_id, invitation_id = await _setup()

    @policy("roles.grant")
    def nobody(actor: Actor, role: str | None) -> bool:  # pyright: ignore[reportUnusedFunction]
        raise PolicyDenied("Not this role")

    with pytest.raises(PolicyDenied, match="Not this role"):
        await run(cls, {"invitation_id": invitation_id}, actor=owner, org=org_id)
    assert calls == []


# --- what does not run it --------------------------------------------------------------------------------------


async def test_the_builtin_runs_no_hook(database: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    async def refusing(self: Any, ctx: Context, invitation: Invitation, extra: ExtraInput) -> None:
        raise AssertionError("the built-in ran its hook")

    owner, org_id, invitation_id = await _setup()
    monkeypatch.setattr(CancelInvitation, "check", refusing)
    assert await run(CancelInvitation, {"invitation_id": invitation_id}, actor=owner, org=org_id) == {"ok": True}


async def test_losing_access_cancels_invitations_without_the_check(database: Database) -> None:
    """An app's refusal cannot keep open the invitations of someone who is suspended."""
    _override(PolicyDenied("Not yours"))
    owner_id, org_id = await _owner_org()
    owner = user_actor(owner_id, "owner")
    admin_id = await _member(org_id, "admin@example.com", "admin")
    for email in ("one@example.com", "two@example.com"):
        await run(InviteMember, {"email": email, "role": "member"}, actor=user_actor(admin_id, "admin"), org=org_id)
        if email.startswith("one"):
            async with context(actor=SYSTEM, org=org_id) as ctx:
                assert await cancel_invitations_sent_by(ctx, admin_id) == 1
    await run(SuspendMember, {"user_id": admin_id}, actor=owner, org=org_id)

    assert await _cancelled() == [True, True]
    assert calls == []


# --- the doors -------------------------------------------------------------------------------------------------


@pytest.fixture
async def client(settings: Settings, tmp_path: Path, fresh_process: None) -> AsyncGenerator[TestClient]:
    """An app with a refusing override, and a plain subclass offered as an MCP tool."""
    _override(PolicyDenied("Not yours"), note=False)  # the note's model is not mapped in this app

    class CancelTool(CancelInvitation):  # pyright: ignore[reportUnusedClass]
        """Cancel an invitation."""

        tool = True
        path = "/tools/cancel"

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


async def _invited(client: TestClient) -> tuple[Organization, User, Any]:
    org = await client.orgs.create("Acme")
    owner = await client.users.create(email="owner@example.test", org=org, role="owner")
    invited = (await client.as_user(owner, org).call("invite_member", {"email": "new@example.test", "role": "member"})).ok()
    return org, owner, invited["id"]


@pytest.mark.parametrize("via", ["rest", "graphql"])
async def test_the_doors_answer_with_the_checks_refusal(client: TestClient, via: Via) -> None:
    org, owner, invitation_id = await _invited(client)
    payload = {"invitation_id": invitation_id, "reason": "mistake"}
    refused = await client.as_user(owner, org).call("cancel_invitation", payload, via=via)
    assert (refused.failed_with("forbidden"), refused.message) == (True, "Not yours"), refused
    assert [call["extra"] for call in calls] == [{"reason": "mistake"}]
    assert await _cancelled() == [False]


async def test_a_plain_subclass_offered_as_a_tool_does_not_run_the_check(client: TestClient) -> None:
    """The override is no MCP tool (nor is the built-in), and a subclass without `override=True` is an action of its
    own: the docs tell an app that offers one to apply its rule there too."""
    from bast.actions import registry

    assert registry["cancel_invitation"].tool is False
    org, owner, invitation_id = await _invited(client)
    (await client.as_user(owner, org).call("cancel_tool", {"invitation_id": invitation_id}, via="tool")).ok()
    assert calls == []
    assert await _cancelled() == [True]
