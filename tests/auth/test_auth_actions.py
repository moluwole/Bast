"""The built-in account flows: register, login, refresh, logout, password reset, invitations, API keys."""

import json
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from bast.actions import Action, registry, spec_for
from bast.audit import AuditEntry
from bast.auth import (
    ApiKey,
    PasswordReset,
    RefreshToken,
    User,
    decode_access_token,
    hash_password,
    hash_token,
    new_api_key,
    new_opaque_token,
    resolve_request,
    verify_password,
)
from bast.auth.actions import (
    CreateApiKey,
    Login,
    Logout,
    Refresh,
    Register,
    RequestPasswordReset,
    ResetPassword,
)
from bast._context import ANONYMOUS, Actor, Context, context, system
from bast.database import Database
from bast.errors import DatabaseRefusal, InvalidInput, PolicyDenied, Unauthenticated
from bast.hooks import get_hooks
from bast.mail.mailers import Mailer, Mailers
from bast.mail.message import Message
from bast.mail.transport import RetryableMailError
from bast.mail.transports.console import ConsoleTransport
from bast.mail.transports.memory import MemoryTransport
from bast.pipeline import run_action
from bast.settings import Settings
from bast.organizations import AcceptInvitation, Invitation, InviteMember, Membership, Organization

SYSTEM = system("test")
PASSWORD = "correct horse battery staple"


async def run(
    action: type[Action], payload: dict[str, Any], *, actor: Actor = ANONYMOUS, org: int | None = None
) -> Any:
    return await run_action(spec_for(action), payload, actor=actor, organization_id=org, via="internal")


async def register(email: str = "Owner@Example.com ", org_name: str = "Acme Corp") -> dict[str, Any]:
    return await run(
        Register, {"email": email, "password": PASSWORD, "name": "Owner", "organization_name": org_name}
    )


def memory() -> MemoryTransport:
    mailers = get_hooks().mail
    assert mailers is not None
    transport = mailers.get().transport
    assert isinstance(transport, MemoryTransport)
    return transport


def outbox() -> list[Message]:
    """The messages the app has sent, oldest first."""
    return [message for message, _ in memory().sent]


def token_in(body: str) -> str:
    match = re.search(r"token: (\S+)", body)
    assert match is not None, body
    return match.group(1)


def user_actor(user_id: int, *roles: str) -> Actor:
    return Actor(type="user", id=str(user_id), roles=frozenset(roles))


# --- registration and login ----------------------------------------------------------------------


async def test_register_creates_owner_membership(database: Database) -> None:
    result = await register()
    assert set(result) == {"access_token", "refresh_token", "token_type", "organization_id"}
    assert result["token_type"] == "bearer"
    user_id = decode_access_token(result["access_token"])
    async with context(actor=SYSTEM, org=None):
        user = await User.find_or_fail(user_id)
        assert user.email == "owner@example.com"
        assert user.password_hash != PASSWORD and verify_password(PASSWORD, user.password_hash)
        org = await Organization.find_or_fail(result["organization_id"])
        assert org.name == "Acme Corp" and org.slug == "acme-corp"
        membership = await Membership.where(user_id=user_id, organization_id=org.id).first_or_fail()
        assert membership.role == "owner"
        stored = await RefreshToken.where(user_id=user_id).get()
        assert [t.token_hash for t in stored] == [hash_token(result["refresh_token"])]


async def test_register_slug_is_unique_and_email_is_unique(database: Database) -> None:
    first = await register("a@example.com", "Acme Corp")
    second = await register("b@example.com", "  ACME corp!! ")
    async with context(actor=SYSTEM, org=None):
        assert (await Organization.find_or_fail(first["organization_id"])).slug == "acme-corp"
        assert (await Organization.find_or_fail(second["organization_id"])).slug == "acme-corp-2"
    with pytest.raises(InvalidInput):
        await register("A@EXAMPLE.COM", "Other")


@pytest.mark.parametrize(
    ("constraint", "answer"),
    [
        ("ck_users_email_lower", ("Invalid input", {"email": [{"code": "not_an_email", "message": "Must be an email address"}]})),
        (None, ("An account with this email already exists", {"email": [{"code": "already_registered", "message": "Already registered"}]})),
    ],
    ids=["check-named", "unnamed"],
)
async def test_register_refused_by_the_lower_case_check_is_not_taken(
    database: Database, monkeypatch: pytest.MonkeyPatch, constraint: str | None, answer: tuple[str, dict[str, list[str]]]
) -> None:
    """A refusal by `ck_users_email_lower` (the database's `lower()` folds a character Python's left) is not a
    taken address: a 422 on `email` with the address's own message. A driver that does not name the constraint
    gives no way to tell it from the unique key: still taken."""

    async def refuse(self: User) -> None:
        error = InvalidInput("refused")
        error.database = DatabaseRefusal("IntegrityError", "23514", constraint)
        raise error

    monkeypatch.setattr(User, "save", refuse)
    with pytest.raises(InvalidInput) as refused:
        await register("ada@example.com")
    assert (refused.value.message, refused.value.details) == answer
    assert refused.value.database is not None and refused.value.database.constraint == constraint
    assert [refused.value.__cause__, refused.value.__context__] == [None, None]  # not the save's refusal


async def test_the_lower_case_check_s_real_refusal_is_answered_on_email(database: Database) -> None:
    """The database's own refusal, past the doors' lower-casing (`_create_user` is handed the address as is), per
    driver. PostgreSQL and SQLite name the constraint: the address's answer. MySQL and MariaDB raise a CHECK
    violation as an `OperationalError`, not the unique key's `IntegrityError`: the save's own refusal, never
    taken. SQL Server raises an `IntegrityError` naming no constraint, like the unique key's: taken."""
    from bast.auth.actions import _create_user  # pyright: ignore[reportPrivateUsage]

    with pytest.raises(InvalidInput) as refused:
        async with context(actor=SYSTEM, org=None):
            await _create_user("Ada@Example.com", PASSWORD, "Ada")
    found = refused.value.database
    assert found is not None
    answer = (refused.value.message, refused.value.details)
    dialect = database.engine.dialect.name
    if dialect in ("postgresql", "sqlite"):
        assert found.constraint == "ck_users_email_lower"
        assert answer == ("Invalid input", {"email": [{"code": "not_an_email", "message": "Must be an email address"}]})
    elif dialect in ("mysql", "mariadb"):
        assert found.error == "OperationalError"
        assert answer == ("This User conflicts with existing data or is missing a required value", None)
    else:
        assert answer == ("An account with this email already exists", {"email": [{"code": "already_registered", "message": "Already registered"}]})


async def test_register_rejects_short_password_and_bad_email(database: Database) -> None:
    with pytest.raises(InvalidInput):
        await run(Register, {"email": "x@example.com", "password": "short", "name": "X", "organization_name": "X"})
    with pytest.raises(InvalidInput):
        await run(Register, {"email": "nope", "password": PASSWORD, "name": "X", "organization_name": "X"})


async def test_login_returns_tokens(database: Database) -> None:
    await register()
    result = await run(Login, {"email": " OWNER@example.com", "password": PASSWORD})
    assert set(result) == {"access_token", "refresh_token", "token_type"}
    assert result["token_type"] == "bearer"
    decode_access_token(result["access_token"])


async def test_login_wrong_password_unauthenticated(database: Database) -> None:
    await register()
    with pytest.raises(Unauthenticated) as wrong:
        await run(Login, {"email": "owner@example.com", "password": "wrong password!!"})
    with pytest.raises(Unauthenticated) as unknown:
        await run(Login, {"email": "nobody@example.com", "password": PASSWORD})
    assert wrong.value.message == unknown.value.message


async def test_login_inactive_user_same_message(database: Database) -> None:
    async with context(actor=SYSTEM, org=None):
        await User(email="gone@example.com", password_hash=hash_password(PASSWORD), name="G", is_active=False).save()
    with pytest.raises(Unauthenticated) as inactive:
        await run(Login, {"email": "gone@example.com", "password": PASSWORD})
    with pytest.raises(Unauthenticated) as unknown:
        await run(Login, {"email": "nobody@example.com", "password": PASSWORD})
    assert inactive.value.message == unknown.value.message


# --- refresh and logout --------------------------------------------------------------------------


async def test_refresh_rotates_and_reuse_revokes_family(database: Database) -> None:
    first = await register()
    user_id = decode_access_token(first["access_token"])
    second = await run(Login, {"email": "owner@example.com", "password": PASSWORD})

    rotated = await run(Refresh, {"refresh_token": first["refresh_token"]})
    assert set(rotated) == {"access_token", "refresh_token", "token_type"}
    assert rotated["refresh_token"] != first["refresh_token"]
    assert decode_access_token(rotated["access_token"]) == user_id

    # Reusing the rotated-away token is treated as theft: every refresh token of the user dies.
    with pytest.raises(Unauthenticated):
        await run(Refresh, {"refresh_token": first["refresh_token"]})
    async with context(actor=SYSTEM, org=None):
        tokens = await RefreshToken.where(user_id=user_id).get()
        assert len(tokens) == 3
        assert all(t.revoked_at is not None for t in tokens)
    for token in (rotated["refresh_token"], second["refresh_token"]):
        with pytest.raises(Unauthenticated):
            await run(Refresh, {"refresh_token": token})


async def test_refresh_unknown_and_expired_unauthenticated(database: Database) -> None:
    first = await register()
    with pytest.raises(Unauthenticated):
        await run(Refresh, {"refresh_token": "not-a-real-token"})
    async with context(actor=SYSTEM, org=None):
        token = await RefreshToken.where(token_hash=hash_token(first["refresh_token"])).first_or_fail()
        token.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await token.save()
    with pytest.raises(Unauthenticated):
        await run(Refresh, {"refresh_token": first["refresh_token"]})


async def test_logout_revokes_refresh_token(database: Database) -> None:
    first = await register()
    assert await run(Logout, {"refresh_token": first["refresh_token"]}) == {"ok": True}
    assert await run(Logout, {"refresh_token": "unknown"}) == {"ok": True}
    async with context(actor=SYSTEM, org=None):
        token = await RefreshToken.where(token_hash=hash_token(first["refresh_token"])).first_or_fail()
        assert token.revoked_at is not None


# --- password reset ------------------------------------------------------------------------------


async def test_password_reset_flow(database: Database) -> None:
    first = await register()
    assert await run(RequestPasswordReset, {"email": "OWNER@example.com"}) == {"ok": True}
    [message] = outbox()
    assert message.to == ("owner@example.com",)
    token = token_in(message.text or "")
    async with context(actor=SYSTEM, org=None):
        reset = await PasswordReset.where(token_hash=hash_token(token)).first_or_fail()
        assert timedelta(minutes=59) < reset.expires_at - datetime.now(UTC) <= timedelta(hours=1)

    new_password = "an entirely new passphrase"
    assert await run(ResetPassword, {"token": token, "password": new_password}) == {"ok": True}
    with pytest.raises(Unauthenticated):
        await run(Login, {"email": "owner@example.com", "password": PASSWORD})
    await run(Login, {"email": "owner@example.com", "password": new_password})
    # The token is single-use, and existing sessions were signed out.
    with pytest.raises(InvalidInput):
        await run(ResetPassword, {"token": token, "password": "yet another passphrase"})
    with pytest.raises(Unauthenticated):
        await run(Refresh, {"refresh_token": first["refresh_token"]})


async def test_reset_password_rejects_bad_expired_and_short(database: Database) -> None:
    await register()
    with pytest.raises(InvalidInput):
        await run(ResetPassword, {"token": "bogus", "password": "a long enough password"})
    await run(RequestPasswordReset, {"email": "owner@example.com"})
    token = token_in(outbox()[0].text or "")
    with pytest.raises(InvalidInput):
        await run(ResetPassword, {"token": token, "password": "short"})
    async with context(actor=SYSTEM, org=None):
        reset = await PasswordReset.where(token_hash=hash_token(token)).first_or_fail()
        reset.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await reset.save()
    with pytest.raises(InvalidInput):
        await run(ResetPassword, {"token": token, "password": "a long enough password"})


async def test_reset_for_unknown_email_still_ok_and_sends_nothing(database: Database) -> None:
    assert await run(RequestPasswordReset, {"email": "nobody@example.com"}) == {"ok": True}
    assert outbox() == []
    async with context(actor=SYSTEM, org=None):
        assert await PasswordReset.query().count() == 0


# --- invitations ---------------------------------------------------------------------------------


async def _owner_org() -> tuple[int, int]:
    result = await register()
    return decode_access_token(result["access_token"]), result["organization_id"]


async def test_invite_requires_owner_or_admin(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    payload = {"email": "new@example.com", "role": "member"}
    with pytest.raises(PolicyDenied):
        await run(InviteMember, payload, actor=user_actor(owner_id, "member"), org=org_id)
    with pytest.raises(PolicyDenied):
        await run(InviteMember, payload, actor=ANONYMOUS, org=None)
    with pytest.raises(PolicyDenied):  # a role but no organization to invite into
        await run(InviteMember, payload, actor=user_actor(owner_id, "owner"), org=None)
    assert outbox() == []

    await run(InviteMember, payload, actor=user_actor(owner_id, "admin"), org=org_id)
    await run(InviteMember, {**payload, "email": "Two@Example.com"}, actor=user_actor(owner_id, "owner"), org=org_id)
    assert [m.to for m in outbox()] == [("new@example.com",), ("two@example.com",)]
    async with context(actor=SYSTEM, org=None):
        invitations = await Invitation.where(organization_id=org_id).order_by("id").get()
        assert [i.email for i in invitations] == ["new@example.com", "two@example.com"]
        expires_in = invitations[0].expires_at - datetime.now(UTC)
        assert timedelta(days=6, hours=23) < expires_in <= timedelta(days=7)


async def test_only_an_owner_may_invite_an_owner(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    with pytest.raises(PolicyDenied):
        await run(InviteMember, {"email": "x@example.com", "role": "owner"}, actor=user_actor(owner_id, "admin"), org=org_id)
    await run(InviteMember, {"email": "x@example.com", "role": "owner"}, actor=user_actor(owner_id, "owner"), org=org_id)


async def test_accept_invitation_adds_membership(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    await run(InviteMember, {"email": "New@Example.com", "role": "member"}, actor=user_actor(owner_id, "owner"), org=org_id)
    token = token_in(outbox()[0].text or "")

    with pytest.raises(InvalidInput):  # a new user needs a password and a name
        await run(AcceptInvitation, {"token": token})
    with pytest.raises(InvalidInput):
        await run(AcceptInvitation, {"token": token, "password": "short", "name": "New"})
    result = await run(AcceptInvitation, {"token": token, "password": PASSWORD, "name": "New"})
    assert result == {"ok": True, "organization_id": org_id}

    login = await run(Login, {"email": "new@example.com", "password": PASSWORD})
    new_id = decode_access_token(login["access_token"])
    async with context(actor=SYSTEM, org=None):
        membership = await Membership.where(user_id=new_id, organization_id=org_id).first_or_fail()
        assert membership.role == "member"
        invitation = await Invitation.where(token_hash=hash_token(token)).first_or_fail()
        assert invitation.accepted_at is not None
    with pytest.raises(InvalidInput):  # single use
        await run(AcceptInvitation, {"token": token, "password": PASSWORD, "name": "New"})


async def test_accept_invitation_for_existing_user_and_existing_member(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    other = await register("other@example.com", "Other Org")
    other_id = decode_access_token(other["access_token"])
    owner = user_actor(owner_id, "owner")
    await run(InviteMember, {"email": "other@example.com", "role": "admin"}, actor=owner, org=org_id)
    # Already a member: refused before anything is saved (an invitation sent before the address joined another way
    # still needs proof to accept: tests/auth/test_invitation_proof.py).
    with pytest.raises(InvalidInput):
        await run(InviteMember, {"email": "owner@example.com", "role": "member"}, actor=owner, org=org_id)
    [to_other] = (token_in(m.text or "") for m in outbox())

    # An existing user proves control with the account's password; the name is ignored, the membership added.
    await run(AcceptInvitation, {"token": to_other, "password": PASSWORD, "name": "Ignored"})
    async with context(actor=SYSTEM, org=None):
        assert (await Membership.where(user_id=other_id, organization_id=org_id).first_or_fail()).role == "admin"
        owner_memberships = await Membership.where(user_id=owner_id, organization_id=org_id).get()
        assert [m.role for m in owner_memberships] == ["owner"]
        user = await User.find_or_fail(other_id)
        assert user.name == "Owner" and verify_password(PASSWORD, user.password_hash)
        accepted = await Invitation.where(organization_id=org_id).get()
        assert all(i.accepted_at is not None for i in accepted)


async def test_accept_expired_or_unknown_invitation(database: Database) -> None:
    _, org_id = await _owner_org()
    with pytest.raises(InvalidInput):
        await run(AcceptInvitation, {"token": "bogus", "password": PASSWORD, "name": "X"})
    plaintext, token_hash = new_opaque_token()
    async with context(actor=SYSTEM, org=None):
        await Invitation(
            organization_id=org_id,
            email="late@example.com",
            role="member",
            token_hash=token_hash,
            expires_at=datetime.now(UTC) - timedelta(seconds=1),
        ).save()
    with pytest.raises(InvalidInput):
        await run(AcceptInvitation, {"token": plaintext, "password": PASSWORD, "name": "Late"})


# --- API keys ------------------------------------------------------------------------------------


async def test_create_api_key_returns_plaintext_once(database: Database, settings: Settings) -> None:
    owner_id, org_id = await _owner_org()
    with pytest.raises(PolicyDenied):
        await run(CreateApiKey, {"name": "ci", "role": "agent"}, actor=user_actor(owner_id, "member"), org=org_id)
    with pytest.raises(PolicyDenied):
        await run(CreateApiKey, {"name": "ci", "role": "agent"}, actor=user_actor(owner_id, "owner"), org=None)

    result = await run(CreateApiKey, {"name": "ci", "role": "agent"}, actor=user_actor(owner_id, "admin"), org=org_id)
    assert set(result) == {"id", "name", "prefix", "role", "api_key"}
    async with context(actor=SYSTEM, org=None):
        key = await ApiKey.find_or_fail(result["id"])
        assert key.organization_id == org_id and key.role == "agent" and key.prefix == result["prefix"]
        assert key.secret_hash == hash_token(result["api_key"])
    actor, org = await resolve_request({"X-API-Key": result["api_key"]}, settings)
    assert actor == Actor(type="api_key", id=str(result["id"]), roles=frozenset({"agent"}))
    assert org == org_id


# --- audit and registration ----------------------------------------------------------------------


async def test_password_values_redacted_in_audit(database: Database) -> None:
    registered = await register()
    owner_id, org_id = decode_access_token(registered["access_token"]), registered["organization_id"]
    login = await run(Login, {"email": "owner@example.com", "password": PASSWORD})
    with pytest.raises(Unauthenticated):
        await run(Login, {"email": "owner@example.com", "password": "a wrong password"})
    refreshed = await run(Refresh, {"refresh_token": login["refresh_token"]})
    await run(Logout, {"refresh_token": refreshed["refresh_token"]})
    await run(RequestPasswordReset, {"email": "owner@example.com"})
    reset_token = token_in(outbox()[0].text or "")
    await run(ResetPassword, {"token": reset_token, "password": "the second passphrase"})
    owner = user_actor(owner_id, "owner")
    await run(InviteMember, {"email": "new@example.com", "role": "member"}, actor=owner, org=org_id)
    invite_token = token_in(outbox()[1].text or "")
    await run(AcceptInvitation, {"token": invite_token, "password": "the third passphrase", "name": "New"})
    key = await run(CreateApiKey, {"name": "ci", "role": "agent"}, actor=owner, org=org_id)

    secrets = [
        PASSWORD,
        "a wrong password",
        "the second passphrase",
        "the third passphrase",
        registered["refresh_token"],
        login["refresh_token"],
        refreshed["refresh_token"],
        reset_token,
        invite_token,
        key["api_key"],
    ]
    async with context(actor=SYSTEM, org=None):
        entries = await AuditEntry.query().get()
    assert {e.action for e in entries} >= {
        "register",
        "login",
        "refresh",
        "logout",
        "request_password_reset",
        "reset_password",
        "invite_member",
        "accept_invitation",
        "create_api_key",
    }
    dumped = json.dumps([e.inputs for e in entries])
    for secret in secrets:
        assert secret not in dumped
    assert any(e.outcome == "failed" and e.action == "login" for e in entries)


def test_auth_actions_are_registered_with_paths() -> None:
    expected = {
        "register": "/auth/register",
        "login": "/auth/login",
        "refresh": "/auth/refresh",
        "logout": "/auth/logout",
        "request_password_reset": "/auth/password-reset/request",
        "reset_password": "/auth/password-reset/confirm",
        "request_email_verification": "/auth/email-verification/resend",
        "confirm_email": "/auth/email-verification/confirm",
        "invite_member": "/auth/invitations",
        "accept_invitation": "/auth/invitations/accept",
        "create_api_key": "/auth/api-keys",
        "list_members": "/auth/members/list",
        "remove_member": "/auth/members/remove",
    }
    assert {name: registry[name].path for name in expected} == expected
    assert registry["list_members"].policy == "members.manage"
    assert registry["remove_member"].policy == "members.manage"
    assert registry["invite_member"].policy == "members.invite"
    assert registry["create_api_key"].policy == "api_keys.create"


# --- fix round 1: role escalation, mail after commit, input hygiene ------------------------------


@pytest.mark.parametrize("bad_role", ["*", "1admin", "a b", "admin\n", "", "x" * 65, "ädmin"])
async def test_roles_must_be_plain_lower_case_names(database: Database, bad_role: str) -> None:
    owner_id, org_id = await _owner_org()
    owner = user_actor(owner_id, "owner")
    with pytest.raises(InvalidInput):
        await run(InviteMember, {"email": "x@example.com", "role": bad_role}, actor=owner, org=org_id)
    with pytest.raises(InvalidInput):
        await run(CreateApiKey, {"name": "k", "role": bad_role}, actor=owner, org=org_id)
    async with context(actor=SYSTEM, org=None):
        assert await ApiKey.query().count() == 0
        assert await Invitation.query().count() == 0


async def test_star_role_rejected_and_case_normalised(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    admin = user_actor(owner_id, "admin")
    with pytest.raises(InvalidInput):
        await run(CreateApiKey, {"name": "k", "role": "*"}, actor=admin, org=org_id)
    with pytest.raises(InvalidInput):
        await run(InviteMember, {"email": "x@example.com", "role": "*"}, actor=admin, org=org_id)
    with pytest.raises(PolicyDenied):  # "Owner" is "owner", which an admin cannot grant
        await run(CreateApiKey, {"name": "k", "role": "Owner"}, actor=admin, org=org_id)
    with pytest.raises(PolicyDenied):
        await run(InviteMember, {"email": "x@example.com", "role": "Owner"}, actor=admin, org=org_id)
    key = await run(CreateApiKey, {"name": "k", "role": "Owner"}, actor=user_actor(owner_id, "owner"), org=org_id)
    assert key["role"] == "owner"


async def test_admin_may_grant_admin_and_custom_roles_but_not_owner(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    admin = user_actor(owner_id, "admin")
    assert (await run(InviteMember, {"email": "a@example.com", "role": "admin"}, actor=admin, org=org_id))["role"] == "admin"
    assert (await run(CreateApiKey, {"name": "k", "role": "billing_bot"}, actor=admin, org=org_id))["role"] == "billing_bot"
    with pytest.raises(PolicyDenied):
        await run(CreateApiKey, {"name": "k", "role": "owner"}, actor=admin, org=org_id)
    with pytest.raises(PolicyDenied):
        await run(InviteMember, {"email": "b@example.com", "role": "owner"}, actor=admin, org=org_id)


async def test_non_system_star_role_grants_nothing(database: Database, settings: Settings) -> None:
    owner_id, org_id = await _owner_org()
    legacy = Actor(type="user", id=str(owner_id), roles=frozenset({"*"}))
    assert not legacy.has_role("owner")
    plain, prefix, secret_hash = new_api_key()
    async with context(actor=SYSTEM, org=None):  # a legacy row holding "*"
        await ApiKey(name="old", organization_id=org_id, prefix=prefix, secret_hash=secret_hash, role="*").save()
    actor, org = await resolve_request({"X-API-Key": plain}, settings)
    assert not actor.has_role("owner") and not actor.has_role("admin")
    with pytest.raises(PolicyDenied):
        await run(InviteMember, {"email": "evil@example.com", "role": "owner"}, actor=actor, org=org)
    with pytest.raises(PolicyDenied):
        await run(CreateApiKey, {"name": "k", "role": "member"}, actor=actor, org=org)
    assert system("x").has_role("owner")


async def test_mail_is_sent_only_after_commit(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    sent_during_handle: list[int] = []

    # Mail queued by an action that then fails is never sent.
    class FailingInvite(Action):
        """Invite, then fail."""

        policy = "members.invite"

        async def handle(self, ctx: Context, email: str) -> None:
            await InviteMember().handle(ctx, email=email, role="member")
            sent_during_handle.append(len(outbox()))
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await run(FailingInvite, {"email": "x@example.com"}, actor=user_actor(owner_id, "owner"), org=org_id)
    assert sent_during_handle == [0]
    assert outbox() == []
    async with context(actor=SYSTEM, org=None):
        assert await Invitation.query().count() == 0

    # A committed action's mail goes out after the commit.
    class InviteAndCount(Action):
        """Invite, recording whether mail went out before commit."""

        policy = "members.invite"

        async def handle(self, ctx: Context, email: str) -> None:
            await InviteMember().handle(ctx, email=email, role="member")
            sent_during_handle.append(len(outbox()))

    await run(InviteAndCount, {"email": "y@example.com"}, actor=user_actor(owner_id, "owner"), org=org_id)
    assert sent_during_handle == [0, 0]
    assert [m.to for m in outbox()] == [("y@example.com",)]


async def test_mail_failure_after_commit_is_logged_not_raised(
    database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    await register()
    memory().fail_with = RetryableMailError("smtp down")
    with caplog.at_level(logging.ERROR):
        assert await run(RequestPasswordReset, {"email": "owner@example.com"}) == {"ok": True}
    assert "Could not send mail" in caplog.text
    async with context(actor=SYSTEM, org=None):
        assert await PasswordReset.query().count() == 1


async def test_console_mailer_never_logs_bodies(database: Database, caplog: pytest.LogCaptureFixture) -> None:
    console = ConsoleTransport()
    get_hooks().mail = Mailers({"console": Mailer("console", console, None)}, default="console")
    await register()
    with caplog.at_level(logging.DEBUG, logger="bast.mail"):
        await run(RequestPasswordReset, {"email": "owner@example.com"})
        await run(RequestPasswordReset, {"email": "owner@example.com"})
    token = token_in(console.outbox[0].text or "")
    assert token not in caplog.text
    assert "Reset your password" in caplog.text
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "not being delivered" in r.getMessage()]
    assert len(warnings) == 1


async def test_names_reject_control_characters(database: Database) -> None:
    with pytest.raises(InvalidInput) as refused:
        await run(Register, {"email": "x@example.com", "password": PASSWORD, "name": "X", "organization_name": "Evil\nBcc: a@b.c"})
    assert refused.value.details == {
        "organization_name": [{"code": "not_printable", "message": "Must not contain control characters or line breaks"}]
    }
    with pytest.raises(InvalidInput):
        await run(Register, {"email": "x@example.com", "password": PASSWORD, "name": "X\x00", "organization_name": "Fine"})


async def test_accept_invitation_for_inactive_user_rejected(database: Database) -> None:
    owner_id, org_id = await _owner_org()
    async with context(actor=SYSTEM, org=None):
        gone = User(email="gone@example.com", password_hash=hash_password(PASSWORD), name="G", is_active=False)
        await gone.save()
    await run(InviteMember, {"email": "gone@example.com", "role": "member"}, actor=user_actor(owner_id, "owner"), org=org_id)
    token = token_in(outbox()[0].text or "")
    with pytest.raises(InvalidInput):
        await run(AcceptInvitation, {"token": token})
    async with context(actor=SYSTEM, org=None):
        assert await Membership.where(user_id=gone.id).count() == 0
        assert (await Invitation.where(token_hash=hash_token(token)).first_or_fail()).accepted_at is None


# --- one address rule: every address Bast accepts can be mailed --------------------------------------------

ODD_ADDRESSES = ["a,b@x.com", "a<b@x.com", "a(b)@x.com", "a;b@x.com", "Ada <ada@x.com>"]


@pytest.mark.parametrize("address", ODD_ADDRESSES)
async def test_an_address_the_mail_module_refuses_cannot_register(database: Database, address: str) -> None:
    with pytest.raises(InvalidInput):
        await run(Register, {"email": address, "password": PASSWORD, "name": "X", "organization_name": "Odd"})
    async with context(actor=SYSTEM, org=None):
        assert await User.query().count() == 0


@pytest.mark.parametrize("address", ODD_ADDRESSES)
async def test_an_address_the_mail_module_refuses_cannot_be_invited(database: Database, address: str) -> None:
    owner_id, org_id = await _owner_org()
    with pytest.raises(InvalidInput):
        await run(InviteMember, {"email": address, "role": "member"}, actor=user_actor(owner_id, "owner"), org=org_id)
    assert outbox() == []


async def test_password_reset_answers_the_same_for_known_unknown_and_odd_addresses(database: Database) -> None:
    await register()
    answers = [
        await run(RequestPasswordReset, {"email": address})
        for address in ("owner@example.com", "nobody@example.com", "a,b@x.com", "not an address", "a(b)@x.com")
    ]
    assert answers == [{"ok": True}] * 5
    assert [m.to for m in outbox()] == [("owner@example.com",)]  # only the known account is mailed


async def test_password_reset_for_a_known_address_never_waits_on_the_mail_provider(database: Database) -> None:
    """Without `jobs`, the mail goes out after the answer: a slow provider cannot tell a known address."""
    import asyncio

    from bast.mail import flush
    from bast.mail.transport import Sent

    await register()
    gate = asyncio.Event()
    delivered: list[Message] = []

    class SlowProvider:
        async def send(self, message: Message, *, sender: str) -> Sent:
            await gate.wait()
            delivered.append(message)
            return Sent(None)

        async def close(self) -> None:
            pass

    get_hooks().mail = Mailers({"slow": Mailer("slow", SlowProvider(), "noreply@example.com")}, default="slow")
    answer = await asyncio.wait_for(run(RequestPasswordReset, {"email": "owner@example.com"}), timeout=10)
    assert answer == {"ok": True} and delivered == []
    gate.set()
    await flush()
    assert [m.to for m in delivered] == [("owner@example.com",)]


async def test_password_reset_answers_ok_whatever_happens_with_the_mail(
    database: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await register()

    async def refusing(*args: Any, **kwargs: Any) -> None:
        raise InvalidInput("the secret detail of a refusal for owner@example.com")

    monkeypatch.setattr("bast.mail.send", refusing)
    with caplog.at_level(logging.DEBUG):
        assert await run(RequestPasswordReset, {"email": "owner@example.com"}) == {"ok": True}
    assert "InvalidInput" in caplog.text  # logged by class only
    assert "secret detail" not in caplog.text
    async with context(actor=SYSTEM, org=None):
        assert await PasswordReset.query().count() == 1


@pytest.mark.parametrize("address", ODD_ADDRESSES)
def test_the_email_input_type_uses_the_mail_address_rule(address: str) -> None:
    """Invitations take `Email` too: refused at input, before the action runs."""
    from pydantic import TypeAdapter, ValidationError

    from bast.auth.actions import Email

    with pytest.raises(ValidationError):
        TypeAdapter(Email).validate_python(address)
    assert TypeAdapter(Email).validate_python(" Ada.Lovelace+tag@Example.COM ") == "ada.lovelace+tag@example.com"


# --- accounts saved before the mailability rule still sign in ---------------------------------------------

LEGACY_ADDRESSES = ["a,b@x.com", "user@[127.0.0.1]"]


@pytest.mark.parametrize("address", LEGACY_ADDRESSES)
async def test_an_account_with_an_address_the_mail_rule_refuses_still_logs_in(database: Database, address: str) -> None:
    async with context(actor=SYSTEM, org=None):
        await User(email=address, password_hash=hash_password(PASSWORD), name="Old", is_active=True).save()
    result = await run(Login, {"email": f" {address.upper()} ", "password": PASSWORD})
    decode_access_token(result["access_token"])
    with pytest.raises(Unauthenticated) as wrong:
        await run(Login, {"email": address, "password": "wrong password!!"})
    with pytest.raises(Unauthenticated) as unknown:
        await run(Login, {"email": "nobody,else@x.com", "password": PASSWORD})
    with pytest.raises(Unauthenticated) as malformed:
        await run(Login, {"email": "not an address", "password": PASSWORD})
    assert wrong.value.message == unknown.value.message == malformed.value.message == "Invalid email or password"
    # ... but it cannot reset its password by mail: the answer is the same, and nothing is sent
    assert await run(RequestPasswordReset, {"email": address}) == {"ok": True}
    assert outbox() == []


async def test_login_input_is_still_length_capped(database: Database) -> None:
    with pytest.raises(InvalidInput):
        await run(Login, {"email": "a" * 321, "password": PASSWORD})
