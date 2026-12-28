"""`EditInvitation.check` and `edited`: an app's own rule and rows on an edit (17tnw2bwm45), and the doors an override of
it is served on."""

from collections.abc import AsyncGenerator, Iterator
from pathlib import Path
from typing import Any

import pytest

import bast.organizations.actions as organization_actions
from bast import Bast, events, policy, record_event
from bast._context import Actor, Context, context, system
from bast.actions import ExtraInput, _registry_snapshot, registry  # pyright: ignore[reportPrivateUsage]
from bast.audit import AuditEntry
from bast.auth.actions import utcnow
from bast.change_log import ChangeEntry
from bast.database import Database
from bast.database import engine as bast_db
from bast.errors import Busy, InvalidInput, NotFound, PolicyDenied
from bast.mcp import tokens as _tokens  # noqa: F401  # pyright: ignore[reportUnusedImport]  # its model, before any test's registry snapshot
from bast.organizations import EditInvitation, Invitation
from bast.settings import Settings
from bast.testing import TestClient, Via
from bast.testing.database import create_tables, drop_tables, test_database_url
from tests.auth.test_auth_actions import run
from tests.organizations.test_invitation_edit import _row, _set, _setup  # pyright: ignore[reportPrivateUsage]
from tests.support.invitation_models import InvitationNote

SYSTEM = system("test")
FEATURES = ("database", "auth", "audit", "organizations", "mail", "mcp", "realtime")
calls: list[tuple[Any, ...]] = []


@pytest.fixture(autouse=True)
def _own_registry() -> Iterator[None]:
    calls.clear()
    with _registry_snapshot():
        yield


def _override(*, check: Exception | None = None, edited: Exception | None = None, note: bool = True) -> type[EditInvitation]:
    """An override that keeps a note beside the invitation, refusing in either hook."""
    refuse_check, refuse_edited = check, edited

    class NotedEdit(EditInvitation, override=True):
        """Edit an invitation and its note."""

        class Extra(ExtraInput):
            text: str | None = None

        async def check(self, ctx: Context, invitation: Invitation, role: str, extra: ExtraInput) -> None:
            calls.append(("check", ctx.organization_id, invitation.role, role, extra.model_dump()))
            if refuse_check is not None:
                raise refuse_check

        async def edited(self, ctx: Context, invitation: Invitation, previous_role: str, extra: ExtraInput) -> None:
            calls.append(("edited", ctx.organization_id, previous_role, invitation.role, extra.model_dump()))
            if note:
                await InvitationNote(invitation_id=invitation.id, text=extra.model_dump()["text"] or "none").save()
            if refuse_edited is not None:
                raise refuse_edited

    return NotedEdit


async def _notes(org_id: int) -> list[str]:
    async with context(actor=SYSTEM, org=org_id):
        return [note.text for note in await InvitationNote.where().get()]


# --- when they run, and with what ------------------------------------------------------------------------------


async def test_the_hooks_see_the_old_and_the_new_role(database: Database) -> None:
    cls = _override()
    owner, org_id, invitation_id = await _setup()
    payload = {"invitation_id": invitation_id, "role": "editor", "text": "for the fair"}
    assert await run(cls, payload, actor=owner, org=org_id) == {"ok": True, "role": "editor"}
    extra = {"text": "for the fair"}
    assert calls == [("check", org_id, "member", "editor", extra), ("edited", org_id, "member", "editor", extra)]
    assert await _notes(org_id) == ["for the fair"]


async def test_the_apps_fields_are_edited_without_a_role(database: Database) -> None:
    cls = _override()
    owner, org_id, invitation_id = await _setup()
    await run(cls, {"invitation_id": invitation_id, "text": "only this"}, actor=owner, org=org_id)
    assert [(name, old, new) for name, _, old, new, _ in calls] == [
        ("check", "member", "member"), ("edited", "member", "member"),
    ]  # fmt: skip
    assert await _notes(org_id) == ["only this"]


async def test_the_hooks_run_under_the_locks_around_the_write(database: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    steps: list[str] = []
    real_lock, real_write = organization_actions.for_update, organization_actions._write_role  # pyright: ignore[reportPrivateUsage]

    def lock(statement: Any, table: Any, **options: Any) -> Any:
        steps.append(table.name)
        return real_lock(statement, table, **options)

    async def write(ctx: Context, invitation: Invitation, role: str) -> str:
        steps.append("write")
        return await real_write(ctx, invitation, role)

    class Ordered(EditInvitation, override=True):
        """Notes when its hooks run."""

        async def check(self, ctx: Context, invitation: Invitation, role: str, extra: ExtraInput) -> None:
            steps.append("check")

        async def edited(self, ctx: Context, invitation: Invitation, previous_role: str, extra: ExtraInput) -> None:
            steps.append("edited")

    owner, org_id, invitation_id = await _setup()
    monkeypatch.setattr(organization_actions, "for_update", lock)
    monkeypatch.setattr(organization_actions, "_write_role", write)
    await run(Ordered, {"invitation_id": invitation_id, "role": "editor"}, actor=owner, org=org_id)
    assert steps == ["organizations", "invitations", "check", "write", "edited"]


@pytest.mark.parametrize(
    "refusal", [PolicyDenied("Not yours"), InvalidInput("Not now"), NotFound("No such site"), Busy("Being counted")]
)
@pytest.mark.parametrize("hook", ["check", "edited"])
async def test_a_refusal_in_either_hook_saves_nothing(database: Database, hook: str, refusal: Exception) -> None:
    cls = _override(**{hook: refusal})
    owner, org_id, invitation_id = await _setup()
    before = await _row()
    heard: list[str] = []
    stop = events.observe(lambda name, payload: heard.append(name))
    try:
        with pytest.raises(type(refusal)) as raised:
            await run(cls, {"invitation_id": invitation_id, "role": "editor"}, actor=owner, org=org_id)
    finally:
        stop()
    assert raised.value is refusal
    assert calls[-1][0] == hook
    assert await _row() == before
    assert await _notes(org_id) == []
    assert "invitation.role_changed" not in heard


async def test_an_app_records_both_roles_in_the_change_log(database: Database) -> None:
    class LoggedEdit(EditInvitation, override=True):
        """Edit, with an entry in the change log."""

        async def edited(self, ctx: Context, invitation: Invitation, previous_role: str, extra: ExtraInput) -> None:
            await record_event(
                "invitation.edited", invitation, before={"role": previous_role}, after={"role": invitation.role}
            )

    owner, org_id, invitation_id = await _setup()
    await run(LoggedEdit, {"invitation_id": invitation_id, "role": "editor"}, actor=owner, org=org_id)
    async with context(actor=SYSTEM, org=org_id):
        entry = await ChangeEntry.where(action="invitation.edited").first_or_fail()
    assert entry.changes == {"before": {"role": "member"}, "after": {"role": "editor"}}


# --- Bast's own answers come first -----------------------------------------------------------------------------


@pytest.mark.parametrize("column", ["accepted_at", "cancelled_at"])
async def test_a_closed_invitation_is_refused_before_the_hooks(database: Database, column: str) -> None:
    cls = _override()
    owner, org_id, invitation_id = await _setup()
    await _set(**{column: utcnow()})
    with pytest.raises(InvalidInput):
        await run(cls, {"invitation_id": invitation_id}, actor=owner, org=org_id)
    assert calls == []


async def test_roles_grant_is_asked_before_the_hooks(database: Database) -> None:
    cls = _override()
    owner, org_id, invitation_id = await _setup()

    @policy("roles.grant")
    def nobody(actor: Actor, role: str | None) -> bool:  # pyright: ignore[reportUnusedFunction]
        raise PolicyDenied("Not this role")

    with pytest.raises(PolicyDenied, match="Not this role"):
        await run(cls, {"invitation_id": invitation_id, "role": "editor"}, actor=owner, org=org_id)
    assert calls == []


async def test_the_builtin_runs_no_hook(database: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    async def refusing(self: Any, *args: Any) -> None:
        raise AssertionError("the built-in ran its hook")

    owner, org_id, invitation_id = await _setup()
    for hook in ("check", "edited"):
        monkeypatch.setattr(EditInvitation, hook, refusing)
    await run(EditInvitation, {"invitation_id": invitation_id, "role": "editor"}, actor=owner, org=org_id)


# --- the doors -------------------------------------------------------------------------------------------------


@pytest.fixture
async def client(settings: Settings, tmp_path: Path, fresh_process: None) -> AsyncGenerator[TestClient]:
    _override(note=False)  # the note's model is not mapped in this app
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


@pytest.mark.parametrize("via", ["rest", "graphql", "websocket"])
async def test_every_door_edits_with_the_apps_fields(client: TestClient, via: Via) -> None:
    org = await client.orgs.create("Acme")
    owner = client.as_user(await client.users.create(email="owner@example.test", org=org, role="owner"), org)
    member = client.as_user(await client.users.create(email="member@example.test", org=org, role="member"), org)
    invited = (await owner.call("invite_member", {"email": "new@example.test", "role": "member"})).ok()
    payload = {"invitation_id": invited["id"], "role": "editor", "text": "hello"}

    refused = await member.call("edit_invitation", payload, via=via)
    assert refused.failed_with("forbidden"), refused
    assert calls == []

    assert (await owner.call("edit_invitation", payload, via=via)).ok() == {"ok": True, "role": "editor"}
    assert [call[-1] for call in calls] == [{"text": "hello"}] * 2
    assert (await _row())["role"] == "editor"
    async with context(actor=SYSTEM, org=None):
        entries = await AuditEntry.where(action="edit_invitation").order_by("id").get()
    assert [(entry.via, entry.outcome) for entry in entries] == [(via, "denied"), (via, "succeeded")]


async def test_it_is_no_mcp_tool(client: TestClient) -> None:
    assert registry["edit_invitation"].tool is False
