"""`LookupInvitation`: what an invitation link is for, read with its token before accepting (17tnw2bwpbn). A live
token's holder sees what the invitation says, and learns nothing about the account beyond what accepting already
tells; every other token gets accept's one refusal."""

from collections.abc import Awaitable, Callable, Iterator
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import update

import bast.organizations.lookup as lookup_module
from bast._context import ANONYMOUS, Actor, Context, context, system
from bast.actions import Action, ExtraInput, _registry_snapshot  # pyright: ignore[reportPrivateUsage]
from bast.auth import User, hash_password
from bast.auth.actions import utcnow
from bast.database import Database
from bast.errors import Busy, ConfigurationError, InvalidInput, NotFound, PolicyDenied
from bast.organizations import (
    AcceptInvitation,
    CancelInvitation,
    DeliveryStatus,
    EditInvitation,
    Invitation,
    InviteMember,
    LookupInvitation,
    Membership,
    Organization,
    invitation_rows,
)
from tests.auth.test_auth_actions import PASSWORD, _owner_org, outbox, run, token_in, user_actor  # pyright: ignore[reportPrivateUsage]
from tests.support.invitation_models import InvitationNote

SYSTEM = system("test")
EMAIL = "clara@example.com"


@pytest.fixture(autouse=True)
def _own_registry() -> Iterator[None]:
    with _registry_snapshot():
        yield


async def _invited(role: str = "clerk") -> tuple[Actor, int, str]:
    """An organization ("Acme Corp") with an open invitation to `EMAIL`: its owner, its id and the mailed token."""
    owner_id, org_id = await _owner_org()
    owner = user_actor(owner_id, "owner")
    await run(InviteMember, {"email": EMAIL, "role": role}, actor=owner, org=org_id)
    return owner, org_id, token_in(outbox()[-1].text or "")


async def _set(**values: Any) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        await ctx.session.execute(update(Invitation.__table__).values(**values))


async def _account(**values: Any) -> int:
    async with context(actor=SYSTEM, org=None):
        user = User(email=EMAIL, password_hash=hash_password(PASSWORD), name="Clara", **values)
        await user.save()
        return user.id


async def _rows() -> tuple[list[dict[str, Any]], int, int]:
    async with context(actor=SYSTEM, org=None) as ctx:
        invitations = (await ctx.session.execute(Invitation.__table__.select())).mappings().all()
        return [dict(row) for row in invitations], await User.where().count(), await Membership.where().count()


# --- a live token -------------------------------------------------------------------------------------------------


async def test_a_live_token_answers_what_the_invitation_says(database: Database) -> None:
    _, _, token = await _invited()
    [stored], _, _ = await _rows()

    found = await run(LookupInvitation, {"token": token})

    assert found == {
        "organization": "Acme Corp",
        "email": EMAIL,
        "role": "clerk",
        "expires_at": stored["expires_at"],
        "has_account": False,
        "details": {},
    }
    assert isinstance(found["expires_at"], datetime)


async def test_looking_writes_nothing_and_the_link_still_accepts(database: Database) -> None:
    _, org_id, token = await _invited()
    before = await _rows()

    await run(LookupInvitation, {"token": token})
    await run(LookupInvitation, {"token": token})

    assert await _rows() == before
    accepted = await run(AcceptInvitation, {"token": token, "password": PASSWORD, "name": "Clara"})
    assert accepted == {"ok": True, "organization_id": org_id}


async def test_an_edited_invitation_shows_its_new_role_with_the_same_link(database: Database) -> None:
    owner, org_id, token = await _invited("clerk")
    before = await run(LookupInvitation, {"token": token})
    async with context(actor=SYSTEM, org=None):
        invitation = await Invitation.where(email=EMAIL).first()
    assert invitation is not None
    await run(EditInvitation, {"invitation_id": invitation.id, "role": "admin"}, actor=owner, org=org_id)
    assert before["role"] == "clerk"
    assert await run(LookupInvitation, {"token": token}) == {**before, "role": "admin"}


async def test_has_account_follows_the_account(database: Database) -> None:
    _, _, token = await _invited()
    assert (await run(LookupInvitation, {"token": token}))["has_account"] is False
    await _account()
    assert (await run(LookupInvitation, {"token": token}))["has_account"] is True


async def test_the_answer_is_the_same_whoever_is_signed_in(database: Database) -> None:
    owner, _, token = await _invited()
    clara = user_actor(await _account())
    answers = [await run(LookupInvitation, {"token": token}, actor=actor) for actor in (ANONYMOUS, owner, clara)]
    assert answers[0] == answers[1] == answers[2]


# --- every state, against accept ----------------------------------------------------------------------------------


async def _nothing(owner: Actor, org_id: int, token: str) -> None: ...


async def _registered(owner: Actor, org_id: int, token: str) -> None:
    await _account()


async def _disabled(owner: Actor, org_id: int, token: str) -> None:
    await _account(is_active=False)


async def _deleted_account(owner: Actor, org_id: int, token: str) -> None:
    """A soft-deleted account, by flag: the invitation itself stays open."""
    user_id = await _account()
    async with context(actor=SYSTEM, org=None) as ctx:
        await ctx.session.execute(update(User.__table__).where(User.__table__.c.id == user_id).values(is_deleted=True))


async def _held(owner: Actor, org_id: int, token: str) -> None:
    await _set(delivery_status=DeliveryStatus.HELD)


async def _awaiting_receipt(owner: Actor, org_id: int, token: str) -> None:
    await _set(expires_at=None)


async def _expired(owner: Actor, org_id: int, token: str) -> None:
    await _set(expires_at=utcnow() - timedelta(seconds=1))


async def _cancelled(owner: Actor, org_id: int, token: str) -> None:
    async with context(actor=SYSTEM, org=None):
        invitation = await Invitation.where().first_or_fail()
    await run(CancelInvitation, {"invitation_id": invitation.id}, actor=owner, org=org_id)


async def _accepted(owner: Actor, org_id: int, token: str) -> None:
    await run(AcceptInvitation, {"token": token, "password": PASSWORD, "name": "Clara"})


async def _resent(owner: Actor, org_id: int, token: str) -> None:
    from bast.organizations import ResendInvitation

    await _set(last_delivered_at=utcnow() - timedelta(hours=1))  # past the cooldown
    async with context(actor=SYSTEM, org=None):
        invitation = await Invitation.where().first_or_fail()
    await run(ResendInvitation, {"invitation_id": invitation.id}, actor=owner, org=org_id)


async def _unknown(owner: Actor, org_id: int, token: str) -> None:
    async with context(actor=SYSTEM, org=None) as ctx:
        await ctx.session.execute(Invitation.__table__.delete())


async def _organization_deleted(owner: Actor, org_id: int, token: str) -> None:
    async with context(actor=SYSTEM, org=None):
        await (await Organization.find_or_fail(org_id)).soft_delete()


type _State = Callable[[Actor, int, str], Awaitable[None]]
LIVE: dict[str, tuple[_State, bool]] = {"open": (_nothing, False), "open, registered": (_registered, True)}
NO_ACCOUNT_TO_USE: dict[str, _State] = {"account disabled": _disabled, "account deleted": _deleted_account}
DEAD: dict[str, _State] = {
    "held": _held,
    "awaiting its receipt": _awaiting_receipt,
    "expired": _expired,
    "cancelled": _cancelled,
    "accepted": _accepted,
    "resent": _resent,
    "unknown": _unknown,
    "organization deleted": _organization_deleted,
}


async def _refusal(action: Any, token: str) -> tuple[str, Any]:
    with pytest.raises(InvalidInput) as raised:
        await run(action, {"token": token})
    return str(raised.value), raised.value.details


@pytest.mark.parametrize("state", LIVE)
async def test_a_live_token_is_one_accept_would_take(database: Database, state: str) -> None:
    """Accept, sent the token alone, gets past the invitation to asking for the account's proof or a new account's
    fields: which of the two is what `has_account` says."""
    reach, registered = LIVE[state]
    owner, org_id, token = await _invited()
    await reach(owner, org_id, token)

    found = await run(LookupInvitation, {"token": token})
    _, details = await _refusal(AcceptInvitation, token)

    asked = {name: entries[0]["code"] for name, entries in details.items()}
    assert asked == ({"password": "proof_required"} if registered else {"password": "missing", "name": "missing"})
    assert found["has_account"] is registered


@pytest.mark.parametrize("state", {**NO_ACCOUNT_TO_USE, **DEAD})
async def test_a_refused_token_is_refused_exactly_as_accept_refuses_it(database: Database, state: str) -> None:
    owner, org_id, token = await _invited()
    await {**NO_ACCOUNT_TO_USE, **DEAD}[state](owner, org_id, token)

    refused = await _refusal(LookupInvitation, token)

    assert refused == await _refusal(AcceptInvitation, token)
    code = "account_disabled" if state in NO_ACCOUNT_TO_USE else "invalid_or_expired"
    assert refused[1]["token"][0]["code"] == code
    assert not any(told in str(refused) for told in (EMAIL, "clerk", "Acme"))


@pytest.mark.parametrize("state", DEAD)
async def test_a_dead_token_of_a_disabled_account_tells_nothing_of_the_account(database: Database, state: str) -> None:
    owner, org_id, token = await _invited()
    await DEAD[state](owner, org_id, token)
    async with context(actor=SYSTEM, org=None) as ctx:
        if await User.where(email=EMAIL).first() is None:
            await User(email=EMAIL, password_hash=hash_password(PASSWORD), name="Clara").save()
        await ctx.session.execute(update(User.__table__).where(User.__table__.c.email == EMAIL).values(is_active=False))

    _, details = await _refusal(LookupInvitation, token)
    assert details["token"][0]["code"] == "invalid_or_expired"


async def test_an_organization_deleted_between_the_reads(database: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    """Refused where each read sees the latest commit. MySQL and MariaDB read the whole transaction as of its first
    read (REPEATABLE READ), so there this lookup answers the invitation as it was. The next one is refused everywhere,
    and so is accepting."""
    _, org_id, token = await _invited()
    as_it_was = await run(LookupInvitation, {"token": token})
    real = lookup_module._open_invitation  # pyright: ignore[reportPrivateUsage]

    async def deleted_after(*args: Any) -> Invitation:
        found = await real(*args)
        async with context(actor=SYSTEM, org=None):
            await (await Organization.find_or_fail(org_id)).soft_delete()
        return found

    with monkeypatch.context() as patched:
        patched.setattr(lookup_module, "_open_invitation", deleted_after)
        if database.engine.dialect.name in ("mysql", "mariadb"):
            assert await run(LookupInvitation, {"token": token}) == as_it_was
        else:
            message, details = await _refusal(LookupInvitation, token)
            assert (message, details["token"][0]["code"]) == ("Invalid or expired invitation", "invalid_or_expired")

    for action in (LookupInvitation, AcceptInvitation):
        message, details = await _refusal(action, token)
        assert (message, details["token"][0]["code"]) == ("Invalid or expired invitation", "invalid_or_expired")


# --- an app's own fields: the `details` hook ------------------------------------------------------------------------


async def test_the_hook_adds_the_apps_fields_from_the_invitations_rows(database: Database) -> None:
    given: list[tuple[int | None, str, str, dict[str, Any]]] = []

    class NotedLookup(LookupInvitation, override=True):
        """Look up, with the app's notes."""

        class Extra(ExtraInput):
            language: str = "en"

        async def details(
            self, ctx: Context, invitation: Invitation, organization: Organization, extra: ExtraInput
        ) -> dict[str, Any]:
            given.append((ctx.organization_id, invitation.email, organization.name, extra.model_dump()))
            return {"notes": [note.text for note in await invitation_rows(invitation, InvitationNote)]}

    _, org_id, token = await _invited()
    async with context(actor=SYSTEM, org=org_id):
        invitation = await Invitation.where().first_or_fail()
        await InvitationNote(invitation_id=invitation.id, text="site 7").save()

    found = await run(NotedLookup, {"token": token, "language": "fr"})

    assert found["details"] == {"notes": ["site 7"]}
    assert (found["organization"], found["email"], found["has_account"]) == ("Acme Corp", EMAIL, False)
    assert given == [(None, EMAIL, "Acme Corp", {"language": "fr"})]


def _answering(answer: Any, calls: list[str] | None = None) -> type[Action]:
    class AnsweringLookup(LookupInvitation, override=True):
        """Look up, answering what the test says."""

        async def details(
            self, ctx: Context, invitation: Invitation, organization: Organization, extra: ExtraInput
        ) -> dict[str, Any]:
            if calls is not None:
                calls.append(invitation.email)
            if isinstance(answer, Exception):
                raise answer
            return answer

    return AnsweringLookup


@pytest.mark.parametrize("state", {**NO_ACCOUNT_TO_USE, **DEAD})
async def test_the_hook_never_runs_for_a_refused_token(database: Database, state: str) -> None:
    calls: list[str] = []
    owner, org_id, token = await _invited()
    await {**NO_ACCOUNT_TO_USE, **DEAD}[state](owner, org_id, token)
    await _refusal(_answering({}, calls), token)
    assert calls == []


async def test_the_hook_cannot_replace_a_field_of_basts(database: Database) -> None:
    _, _, token = await _invited()
    found = await run(_answering({"email": "other@example.com", "has_account": True}), {"token": token})
    assert (found["email"], found["has_account"]) == (EMAIL, False)
    assert found["details"] == {"email": "other@example.com", "has_account": True}


async def test_the_hook_changing_the_invitation_changes_neither_the_answer_nor_the_row(database: Database) -> None:
    class ChangingLookup(LookupInvitation, override=True):
        """Changes what it was given, and saves nothing."""

        async def details(
            self, ctx: Context, invitation: Invitation, organization: Organization, extra: ExtraInput
        ) -> dict[str, Any]:
            ctx.session.expunge(invitation)
            invitation.email = "other@example.com"
            return {}

    _, _, token = await _invited()
    before = await _rows()
    assert (await run(ChangingLookup, {"token": token}))["email"] == EMAIL
    assert await _rows() == before


async def test_the_hook_cannot_write(database: Database) -> None:
    class WritingLookup(LookupInvitation, override=True):
        """Tries to save the invitation."""

        async def details(
            self, ctx: Context, invitation: Invitation, organization: Organization, extra: ExtraInput
        ) -> dict[str, Any]:
            invitation.role = "owner"
            await invitation.save()
            return {}

    _, _, token = await _invited()
    before = await _rows()
    with pytest.raises(ConfigurationError, match="read-only"):
        await run(WritingLookup, {"token": token})
    assert await _rows() == before


@pytest.mark.parametrize(
    "refusal", [PolicyDenied("Not here"), InvalidInput("Not now"), NotFound("No such site"), Busy("Try again")]
)
async def test_the_hook_may_refuse(database: Database, refusal: Exception) -> None:
    _, _, token = await _invited()
    with pytest.raises(type(refusal)) as raised:
        await run(_answering(refusal), {"token": token})
    assert raised.value is refusal


@pytest.mark.parametrize("answer", [None, ["a"], "text"])
async def test_the_hook_must_return_a_dict(database: Database, answer: Any) -> None:
    _, _, token = await _invited()
    with pytest.raises(TypeError, match="LookupInvitation.details must return a dict"):
        await run(_answering(answer), {"token": token})


async def test_a_plain_subclass_runs_no_hook(database: Database) -> None:
    class PlainLookup(LookupInvitation):
        """An action of its own."""

        path = "/test/plain-lookup"

        async def details(
            self, ctx: Context, invitation: Invitation, organization: Organization, extra: ExtraInput
        ) -> dict[str, Any]:
            raise AssertionError("not an override: never called")

    _, _, token = await _invited()
    assert (await run(PlainLookup, {"token": token}))["details"] == {}


def test_the_refusal_of_another_override_names_it() -> None:
    from bast.organizations import ListMembers

    with pytest.raises(ConfigurationError, match="LookupInvitation"):

        class NoHooks(ListMembers, override=True):  # pyright: ignore[reportUnusedClass]
            """An override of an action with no hooks."""
