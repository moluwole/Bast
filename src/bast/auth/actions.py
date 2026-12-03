"""The built-in account flows every Bast app gets, as ordinary actions.

They run through the same pipeline as any other action (validation, policy, audit with secrets
redacted, events), so every door exposes them. Tokens and secrets appear only in responses (and
in mail); the database stores their sha256 hashes, and passwords only as argon2 hashes.

- Emails are stripped and lower-cased everywhere they come in.
- Login gives one message for an unknown email, a wrong password and an inactive user, and always
  runs a password verification, so neither the answer nor its timing reveals which it was.
- Refresh tokens rotate: each use revokes the presented token and issues a new one. Presenting a
  revoked token again is treated as theft: every refresh token of that user is revoked.
- A password reset request always answers `{"ok": True}`; mail is sent only to an existing user.
"""

import asyncio
import re
from datetime import UTC, datetime, timedelta
from functools import cache
from typing import Annotated, Any, Final, cast

from pydantic import AfterValidator, Field, StringConstraints
from sqlalchemy import CursorResult, select, update

from bast.actions import Action
from bast.auth.models import ApiKey, Invitation, Membership, PasswordReset, RefreshToken, User
from bast.auth.passwords import hash_password, verify_password
from bast.auth.tokens import hash_token, issue_access_token, new_api_key, new_opaque_token
from bast._context import Context, context, system
from bast.errors import InvalidInput, PolicyDenied, Unauthenticated
from bast.models.base import Model
from bast.settings import get_settings
from bast.tenancy import Organization

MIN_PASSWORD_LENGTH: Final = 12
PASSWORD_RESET_TTL: Final = timedelta(hours=1)
INVITATION_TTL: Final = timedelta(days=7)

_AUTH_ACTOR: Final = system("auth")
_BAD_CREDENTIALS: Final = "Invalid email or password"
_BAD_REFRESH: Final = "Invalid or expired refresh token"
_EMAIL_RE: Final = re.compile(r"[^@\s]+@[^@\s]+")


def _normalise_email(value: str) -> str:
    email = value.strip().lower()
    if not _EMAIL_RE.fullmatch(email):
        raise ValueError("Must be an email address")
    return email


Email = Annotated[str, Field(max_length=320), AfterValidator(_normalise_email)]
NewPassword = Annotated[str, Field(min_length=MIN_PASSWORD_LENGTH, max_length=1024)]
Password = Annotated[str, Field(min_length=1, max_length=1024)]
_ROLE_RE: Final = re.compile(r"[a-z][a-z0-9_-]{0,63}")


def _printable(value: str) -> str:
    if not value.isprintable():
        raise ValueError("Must not contain control characters or line breaks")
    return value


def _role(value: str) -> str:
    role = value.lower()
    if not _ROLE_RE.fullmatch(role):
        raise ValueError("Must be a role name: a letter, then letters, digits, '_' or '-' (at most 64)")
    return role


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200), AfterValidator(_printable)]
Role = Annotated[str, Field(max_length=64), AfterValidator(_role)]
Token = Annotated[str, Field(min_length=1, max_length=512)]


# --- helpers -------------------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(UTC)


@cache
def _dummy_hash() -> str:
    """A real argon2 hash to verify against when the email is unknown (equal timing)."""
    return hash_password("bast-dummy-password-for-timing")


async def _hash(password: str) -> str:
    return await asyncio.to_thread(hash_password, password)


async def _verify(password: str, password_hash: str) -> bool:
    return await asyncio.to_thread(verify_password, password, password_hash)


async def _issue_tokens(user_id: int) -> dict[str, Any]:
    """A new access token and a new stored refresh token for `user_id`, in the current context."""
    plaintext, token_hash = new_opaque_token()
    expires_at = _now() + timedelta(seconds=get_settings().refresh_token_ttl)
    await RefreshToken(user_id=user_id, token_hash=token_hash, expires_at=expires_at).save()
    return {"access_token": issue_access_token(user_id), "refresh_token": plaintext, "token_type": "bearer"}


async def _locked_by_hash[M: Model](ctx: Context, model: type[M], token_hash: str) -> M | None:
    """The row of `model` with this token hash, locked for update (Postgres) until the action ends."""
    table = model.__table__
    statement = select(model).where(table.c.token_hash == token_hash).with_for_update()
    result = await ctx.session.execute(statement)
    return result.scalars().first()


async def _revoke_refresh_tokens(ctx: Context, user_id: int) -> None:
    table = RefreshToken.__table__
    await ctx.session.execute(
        update(table).where(table.c.user_id == user_id, table.c.revoked_at.is_(None)).values(revoked_at=_now())
    )


async def _revoke_family(user_id: int) -> None:
    """Revoke every refresh token of `user_id` in its own transaction, so it survives the failing action."""
    async with context(actor=_AUTH_ACTOR, org=None, label="auth.revoke_refresh_tokens") as own:
        await _revoke_refresh_tokens(own, user_id)


def _require_organization(ctx: Context) -> int:
    if ctx.organization_id is None:
        header = get_settings().organization_header
        raise PolicyDenied(f"This action needs an organization: send the {header} header")
    return ctx.organization_id


def _check_grantable(ctx: Context, role: str) -> None:
    """An owner may grant any role; an admin any role except "owner".

    Roles are plain names (lower case, see `Role`), so the wildcard "*" can never be granted.
    An app that defines roles ranking above "admin" must guard them with its own policy.
    """
    if role == "owner" and not ctx.actor.has_role("owner"):
        raise PolicyDenied("Only an owner can grant the owner role")


def _slug_base(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:100].strip("-") or "organization"


async def _unique_slug(name: str) -> str:
    base = _slug_base(name)
    candidate, n = base, 1
    while await Organization.where(slug=candidate).first() is not None:
        n += 1
        candidate = f"{base}-{n}"
    return candidate


# --- registration, login, refresh, logout --------------------------------------------------------


class Register(Action):
    """Create an account and a new organization owned by it; returns access and refresh tokens.

    An email that is already registered is refused, which reveals that the account exists
    (accepted for now; rate limiting is outside Core's scope).
    """

    policy = "public"
    requires = ("auth",)
    path = "/auth/register"

    async def handle(
        self, ctx: Context, email: Email, password: NewPassword, name: Name, organization_name: Name
    ) -> dict[str, Any]:
        if await User.where(email=email).first() is not None:
            raise InvalidInput("An account with this email already exists", details={"email": "Already registered"})
        user = User(email=email, password_hash=await _hash(password), name=name)
        await user.save()
        organization = Organization(name=organization_name, slug=await _unique_slug(organization_name))
        await organization.save()
        await Membership(user_id=user.id, organization_id=organization.id, role="owner").save()
        tokens = await _issue_tokens(user.id)
        return {**tokens, "organization_id": organization.id}


class Login(Action):
    """Sign in with email and password; returns access and refresh tokens."""

    policy = "public"
    requires = ("auth",)
    path = "/auth/login"

    async def handle(self, ctx: Context, email: Email, password: Password) -> dict[str, Any]:
        user = await User.where(email=email).first()
        # Verify even for an unknown email, so the response time does not tell whether it exists.
        verified = await _verify(password, user.password_hash if user is not None else _dummy_hash())
        if user is None or not verified or not user.is_active:
            raise Unauthenticated(_BAD_CREDENTIALS)
        return await _issue_tokens(user.id)


class Refresh(Action):
    """Exchange a refresh token for new access and refresh tokens (the old refresh token stops working)."""

    policy = "public"
    requires = ("auth",)
    path = "/auth/refresh"

    async def handle(self, ctx: Context, refresh_token: Token) -> dict[str, Any]:
        token = await _locked_by_hash(ctx, RefreshToken, hash_token(refresh_token))
        if token is None:
            raise Unauthenticated(_BAD_REFRESH)
        if token.revoked_at is not None:
            # A revoked token presented again: assume it was stolen and sign the user out everywhere.
            await _revoke_family(token.user_id)
            raise Unauthenticated(_BAD_REFRESH)
        now = _now()
        if token.expires_at <= now:
            raise Unauthenticated(_BAD_REFRESH)
        user = await User.find(token.user_id)
        if user is None or not user.is_active:
            raise Unauthenticated(_BAD_REFRESH)
        table = RefreshToken.__table__
        result = await ctx.session.execute(
            update(table).where(table.c.id == token.id, table.c.revoked_at.is_(None)).values(revoked_at=now)
        )
        # The row lock makes a concurrent rotation wait and take the reuse path on Postgres; this
        # guard covers backends without row locks (SQLite), where the loser simply fails.
        if cast(CursorResult[Any], result).rowcount != 1:
            raise Unauthenticated(_BAD_REFRESH)
        return await _issue_tokens(user.id)


class Logout(Action):
    """Revoke a refresh token. Always succeeds, whether or not the token was valid."""

    policy = "public"
    requires = ("auth",)
    path = "/auth/logout"

    async def handle(self, ctx: Context, refresh_token: Token) -> dict[str, Any]:
        table = RefreshToken.__table__
        await ctx.session.execute(
            update(table)
            .where(table.c.token_hash == hash_token(refresh_token), table.c.revoked_at.is_(None))
            .values(revoked_at=_now())
        )
        return {"ok": True}


# --- password reset ------------------------------------------------------------------------------


class RequestPasswordReset(Action):
    """Email a password reset token (valid for one hour) if an account exists. Always answers ok."""

    policy = "public"
    requires = ("auth", "mail")
    path = "/auth/password-reset/request"

    async def handle(self, ctx: Context, email: Email) -> dict[str, Any]:
        user = await User.where(email=email).first()
        if user is None or not user.is_active:
            return {"ok": True}
        plaintext, token_hash = new_opaque_token()
        await PasswordReset(user_id=user.id, token_hash=token_hash, expires_at=_now() + PASSWORD_RESET_TTL).save()
        body = (
            "Someone asked to reset the password of your account. If it was you, use this reset\n"
            f"token: {plaintext}\n\nIt expires in one hour. If it was not you, ignore this email."
        )
        from bast.mail import send_after_commit  # only apps with the `mail` feature serve this action

        send_after_commit(ctx, email, "Reset your password", body)
        return {"ok": True}


class ResetPassword(Action):
    """Set a new password with a reset token; signs the account out of every session."""

    policy = "public"
    requires = ("auth", "mail")
    path = "/auth/password-reset/confirm"

    async def handle(self, ctx: Context, token: Token, password: NewPassword) -> dict[str, Any]:
        reset = await _locked_by_hash(ctx, PasswordReset, hash_token(token))
        now = _now()
        user = None if reset is None else await User.find(reset.user_id)
        if reset is None or reset.used_at is not None or reset.expires_at <= now or user is None:
            raise InvalidInput("Invalid or expired reset token", details={"token": "Invalid or expired"})
        user.password_hash = await _hash(password)
        await user.save()
        resets = PasswordReset.__table__
        await ctx.session.execute(
            update(resets).where(resets.c.user_id == user.id, resets.c.used_at.is_(None)).values(used_at=now)
        )
        await _revoke_refresh_tokens(ctx, user.id)
        return {"ok": True}


# --- invitations and API keys --------------------------------------------------------------------


class InviteMember(Action):
    """Invite someone by email to join the current organization with a role (the invitation lasts 7 days)."""

    policy = "members.invite"
    requires = ("auth", "organizations", "mail")
    path = "/auth/invitations"

    async def handle(self, ctx: Context, email: Email, role: Role) -> dict[str, Any]:
        organization_id = _require_organization(ctx)
        _check_grantable(ctx, role)
        organization = await Organization.find_or_fail(organization_id)
        plaintext, token_hash = new_opaque_token()
        invitation = Invitation(
            organization_id=organization_id,
            email=email,
            role=role,
            token_hash=token_hash,
            expires_at=_now() + INVITATION_TTL,
        )
        await invitation.save()
        body = (
            f"You have been invited to join {organization.name} as {role}. To accept, use this invitation\n"
            f"token: {plaintext}\n\nIt expires in 7 days."
        )
        from bast.mail import send_after_commit  # only apps with the `mail` feature serve this action

        send_after_commit(ctx, email, f"You are invited to join {organization.name}", body)
        return {
            "id": invitation.id,
            "email": email,
            "role": role,
            "expires_at": invitation.expires_at.isoformat(),
        }


class AcceptInvitation(Action):
    """Accept an invitation: joins its organization, creating the account (password and name needed) if there is none."""

    policy = "public"
    requires = ("auth", "organizations", "mail")
    path = "/auth/invitations/accept"

    async def handle(
        self, ctx: Context, token: Token, password: NewPassword | None = None, name: Name | None = None
    ) -> dict[str, Any]:
        invitation = await _locked_by_hash(ctx, Invitation, hash_token(token))
        now = _now()
        if invitation is None or invitation.accepted_at is not None or invitation.expires_at <= now:
            raise InvalidInput("Invalid or expired invitation", details={"token": "Invalid or expired"})
        user = await User.where(email=invitation.email).first()
        if user is not None and not user.is_active:
            raise InvalidInput("This account is disabled", details={"token": "Account disabled"})
        if user is None:
            if password is None or name is None:
                given = (("password", password), ("name", name))
                missing = {field: "Required to create the account" for field, value in given if value is None}
                raise InvalidInput("A password and a name are needed to create the account", details=missing)
            user = User(email=invitation.email, password_hash=await _hash(password), name=name)
            await user.save()
        organization_id = invitation.organization_id
        if await Membership.where(user_id=user.id, organization_id=organization_id).first() is None:
            await Membership(user_id=user.id, organization_id=organization_id, role=invitation.role).save()
        invitation.accepted_at = now
        await invitation.save()
        return {"ok": True, "organization_id": organization_id}


class CreateApiKey(Action):
    """Create an API key for the current organization with a role. The key is shown only in this response."""

    policy = "api_keys.create"
    requires = ("auth",)
    path = "/auth/api-keys"

    async def handle(self, ctx: Context, name: Name, role: Role) -> dict[str, Any]:
        organization_id = _require_organization(ctx)
        _check_grantable(ctx, role)
        plaintext, prefix, secret_hash = new_api_key()
        key = ApiKey(name=name, organization_id=organization_id, prefix=prefix, secret_hash=secret_hash, role=role)
        await key.save()
        return {"id": key.id, "name": name, "prefix": prefix, "role": role, "api_key": plaintext}


__all__ = [
    "MIN_PASSWORD_LENGTH",
    "AcceptInvitation",
    "CreateApiKey",
    "InviteMember",
    "Login",
    "Logout",
    "Refresh",
    "Register",
    "RequestPasswordReset",
    "ResetPassword",
]
