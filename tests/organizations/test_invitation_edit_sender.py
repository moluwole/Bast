"""Who an edited invitation counts as sent by, and the rules of `InviteMember` an edit must not slip past
(17tnw2bwm45): whoever last decided what an invitation gives answers for it, as if they had cancelled it and invited
again."""

from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import update

import bast.organizations.actions as organization_actions
from bast._context import Actor, Context, context, system
from bast.actions import Action, ExtraInput, _registry_snapshot  # pyright: ignore[reportPrivateUsage]
from bast.auth.actions import utcnow
from bast.database import Database
from bast.errors import Busy, InvalidInput, PolicyDenied
from bast.organizations import (
    AcceptInvitation,
    DeliveryStatus,
    EditInvitation,
    Invitation,
    InvitationDraft,
    InviteMember,
    RemoveMember,
    ResendInvitation,
    SuspendMember,
    change_invitation_role,
    release_invitations,
)
from tests.auth.test_auth_actions import PASSWORD, _owner_org, outbox, run, token_in, user_actor  # pyright: ignore[reportPrivateUsage]
from tests.auth.test_member_policies import _member  # pyright: ignore[reportPrivateUsage]
from tests.organizations.test_invitation_edit import _row, _set  # pyright: ignore[reportPrivateUsage]

SYSTEM = system("test")


@pytest.fixture(autouse=True)
def _own_registry() -> Iterator[None]:
    with _registry_snapshot():
        yield


async def _two_admins() -> tuple[Actor, int, int, int, Any]:
    """The owner, the organization, the admin who sent the one invitation, another admin, and the invitation's id."""
    owner_id, org_id = await _owner_org()
    sender, editor = await _member(org_id, "sender", "admin"), await _member(org_id, "editor", "admin")
    invited = await run(
        InviteMember, {"email": "new@example.com", "role": "viewer"}, actor=user_actor(sender, "admin"), org=org_id
    )
    return user_actor(owner_id, "owner"), org_id, sender, editor, invited["id"]


# --- the sender -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("ending", [SuspendMember, RemoveMember])
@pytest.mark.parametrize("payload", [{"role": "admin"}, {}], ids=["role", "only the app's fields"])
async def test_the_invitation_ends_with_who_edited_it(database: Database, payload: dict[str, Any], ending: type[Action]) -> None:
    owner, org_id, sender, editor, invitation_id = await _two_admins()
    token = token_in(outbox()[-1].text or "")
    await run(EditInvitation, {"invitation_id": invitation_id, **payload}, actor=user_actor(editor, "admin"), org=org_id)
    assert (await _row())["invited_by_id"] == editor

    await run(ending, {"user_id": sender}, actor=owner, org=org_id)
    assert (await _row())["cancelled_at"] is None  # no longer theirs
    await run(ending, {"user_id": editor}, actor=owner, org=org_id)
    assert (await _row())["cancelled_at"] is not None
    with pytest.raises(InvalidInput, match="Invalid or expired invitation"):
        await run(AcceptInvitation, {"token": token, "password": PASSWORD, "name": "New"})


async def test_the_function_makes_its_caller_the_sender(database: Database) -> None:
    _, org_id, _, editor, invitation_id = await _two_admins()
    async with context(actor=user_actor(editor, "admin"), org=org_id) as ctx:
        invitation, _ = await change_invitation_role(ctx, invitation_id, "viewer")
        assert invitation.invited_by_id == editor
    assert (await _row())["invited_by_id"] == editor


async def test_an_api_key_leaves_no_sender_as_on_an_invite(database: Database) -> None:
    _, org_id, _, _, invitation_id = await _two_admins()
    key = Actor(type="api_key", id="1", roles=frozenset({"admin"}))
    await run(EditInvitation, {"invitation_id": invitation_id, "role": "member"}, actor=key, org=org_id)
    assert (await _row())["invited_by_id"] is None


async def test_a_refused_edit_leaves_the_sender(database: Database) -> None:
    class Refused(EditInvitation, override=True):
        """Refuse once the row is written."""

        async def edited(self, ctx: Context, invitation: Invitation, previous_role: str, extra: ExtraInput) -> None:
            raise PolicyDenied("Not yours")

    _, org_id, _, editor, invitation_id = await _two_admins()
    before = await _row()
    with pytest.raises(PolicyDenied, match="Not yours"):
        await run(Refused, {"invitation_id": invitation_id, "role": "admin"}, actor=user_actor(editor, "admin"), org=org_id)
    assert await _row() == before


async def test_a_resend_leaves_the_sender(database: Database) -> None:
    _, org_id, sender, editor, invitation_id = await _two_admins()
    await _set(last_delivered_at=None)
    await run(ResendInvitation, {"invitation_id": invitation_id}, actor=user_actor(editor, "admin"), org=org_id)
    assert (await _row())["invited_by_id"] == sender


# --- the app's own rules on inviting --------------------------------------------------------------------------


async def test_the_apps_rule_sees_the_editor_and_its_own_defaults(database: Database) -> None:
    seen: list[tuple[int | None, dict[str, Any]]] = []

    class Tagged(InviteMember, override=True):  # pyright: ignore[reportUnusedClass]
        """Invite with a tag."""

        class Extra(ExtraInput):
            tag: str = "none"

        async def check(self, ctx: Context, draft: InvitationDraft, extra: ExtraInput) -> None:
            seen.append((draft.invited_by_id, extra.model_dump()))

    owner_id, org_id = await _owner_org()
    editor = await _member(org_id, "editor", "admin")
    invited = await run(
        Tagged, {"email": "new@example.com", "role": "viewer", "tag": "vip"}, actor=user_actor(owner_id, "owner"), org=org_id
    )
    await run(EditInvitation, {"invitation_id": invited["id"], "role": "member"}, actor=user_actor(editor, "admin"), org=org_id)
    assert seen == [(owner_id, {"tag": "vip"}), (editor, {"tag": "none"})]


def _holding_admins() -> None:
    class Approved(InviteMember, override=True):  # pyright: ignore[reportUnusedClass]
        """Invite; an admin's invitation waits for approval."""

        async def hold(self, ctx: Context, invitation: Invitation) -> bool:
            return invitation.role == "admin"


async def _invite(role: str) -> tuple[Actor, int, Any]:
    owner_id, org_id = await _owner_org()
    owner = user_actor(owner_id, "owner")
    cls = organization_actions.served_invite_member()
    return owner, org_id, (await run(cls, {"email": "new@example.com", "role": role}, actor=owner, org=org_id))["id"]


async def test_a_mailed_invitation_is_not_edited_to_a_role_the_app_holds_back(database: Database) -> None:
    """Its link is out already: the new role would be given with no approval."""
    _holding_admins()
    owner, org_id, invitation_id = await _invite("viewer")
    before = await _row()
    with pytest.raises(InvalidInput) as refused:
        await run(EditInvitation, {"invitation_id": invitation_id, "role": "admin"}, actor=owner, org=org_id)
    details: Any = refused.value.details
    assert details["role"][0]["code"] == "held"
    assert await _row() == before
    await run(EditInvitation, {"invitation_id": invitation_id, "role": "member"}, actor=owner, org=org_id)
    assert (await _row())["role"] == "member"


async def test_an_app_that_catches_the_refusal_keeps_the_old_role(database: Database) -> None:
    _holding_admins()
    owner, org_id, invitation_id = await _invite("viewer")
    before = await _row()
    async with context(actor=owner, org=org_id) as ctx:
        with pytest.raises(InvalidInput):
            await change_invitation_role(ctx, invitation_id, "admin")
    assert await _row() == before


async def test_a_held_invitation_is_edited_and_its_release_mails_the_new_role(database: Database) -> None:
    held = True

    class Later(InviteMember, override=True):  # pyright: ignore[reportUnusedClass]
        """Invite once the app is ready."""

        async def hold(self, ctx: Context, invitation: Invitation) -> bool:
            return held

    owner, org_id, invitation_id = await _invite("viewer")
    await run(EditInvitation, {"invitation_id": invitation_id, "role": "member"}, actor=owner, org=org_id)
    assert (await _row())["delivery_status"] == DeliveryStatus.HELD
    assert outbox() == []
    held = False
    async with context(actor=owner, org=org_id) as ctx:
        release_invitations(ctx)
    assert " as member." in (outbox()[-1].text or "")


@pytest.mark.parametrize(
    "values", [{"role": "admin"}, {"accepted_at": utcnow()}, {"cancelled_at": utcnow()}], ids=["edited", "accepted", "cancelled"]
)
async def test_a_resend_that_lost_a_race_mails_nothing(
    database: Database, monkeypatch: pytest.MonkeyPatch, values: dict[str, Any]
) -> None:
    """The resender was checked for the role it read; the mail must not hand out another (SQLite: no row locks)."""
    owner, org_id, invitation_id = await _invite("viewer")
    await _set(last_delivered_at=None)
    before, real = await _row(), organization_actions.deliver

    async def raced(ctx: Context, *args: Any) -> None:
        await ctx.session.execute(update(Invitation.__table__).values(**values))
        await real(ctx, *args)

    monkeypatch.setattr(organization_actions, "deliver", raced)
    with pytest.raises(Busy, match="The invitation changed while being sent; try again"):
        await run(ResendInvitation, {"invitation_id": invitation_id}, actor=owner, org=org_id)
    assert await _row() == before
    assert len(outbox()) == 1
