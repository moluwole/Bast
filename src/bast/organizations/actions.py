"""The `organizations` feature's built-in actions: inviting, accepting invitations and listing members.

Like the account flows of `bast.auth.actions` they are ordinary actions (validation, policy, audit
with secrets redacted, events). Invitation tokens appear only in mail; the database stores their
sha256 hashes.
"""

from datetime import datetime, timedelta
from typing import Any, Final, cast

from sqlalchemy import CursorResult, select, update

from bast._context import Context
from bast.actions import Action
from bast.auth.actions import (
    MIN_PASSWORD_LENGTH,
    Email,
    Name,
    Password,
    Role,
    Token,
    check_grantable,
    hash_new_password,
    locked_by_hash,
    locked_user,
    require_organization,
    user_id_of,
    utcnow,
    verify_password_async,
)
from bast.auth.models import User
from bast.auth.tokens import hash_token, new_opaque_token
from bast.errors import InvalidInput
from bast.organizations.models import Invitation, Membership, Organization

INVITATION_TTL: Final = timedelta(days=7)


class InviteMember(Action):
    """Invite someone by email to join the current organization with a role (the invitation lasts 7 days)."""

    policy = "members.invite"
    requires = ("auth", "organizations", "mail")
    path = "/auth/invitations"

    async def handle(self, ctx: Context, email: Email, role: Role) -> dict[str, Any]:
        organization_id = require_organization(ctx)
        check_grantable(ctx, role)
        organization = await Organization.find_or_fail(organization_id)
        plaintext, token_hash = new_opaque_token()
        invitation = Invitation(
            organization_id=organization_id,
            email=email,
            role=role,
            token_hash=token_hash,
            expires_at=utcnow() + INVITATION_TTL,
        )
        await invitation.save()
        body = (
            f"You have been invited to join {organization.name} as {role}. To accept, use this invitation\n"
            f"token: {plaintext}\n\nIt expires in 7 days."
        )
        from bast.mail import send  # only apps with the `mail` feature serve this action

        await send(email, f"You are invited to join {organization.name}", body)
        return {
            "id": invitation.id,
            "email": email,
            "role": role,
            "expires_at": invitation.expires_at.isoformat(),
        }


async def _proven(ctx: Context, user: User, password: str | None) -> User:
    """`user` (current) once the caller has proven control of it; InvalidInput on `password` otherwise.

    Signed in as the account is proof; only a user actor is a session (an API key, an agent or the system is
    no one's sign-in), and being signed in as another account is not. Otherwise the account's password is.
    As in Login, the user row is then locked and the password counts only if the locked row still has the
    hash just verified and is still active: a password reset (or a deactivation) committed during the slow
    verification means the password no longer proves anything. A session is re-checked the same way: the
    account deactivated meanwhile is refused (as missing proof). The invitation row is already locked, so the
    user row is locked last, as on every other path."""
    missing = InvalidInput(
        "This invitation is for an existing account: sign in as that account, or send its password",
        details={"password": "Sign in as the invited account, or send its password"},
    )
    if user_id_of(ctx.actor) == user.id:
        signed_in = await locked_user(ctx, user.id)
        if signed_in is None or not signed_in.is_active:
            raise missing
        return signed_in
    if password is None:
        raise missing
    verified_hash = user.password_hash
    incorrect = InvalidInput("Incorrect password", details={"password": "Incorrect password"})
    if not await verify_password_async(password, verified_hash):
        raise incorrect
    locked = await locked_user(ctx, user.id)
    if locked is None or locked.password_hash != verified_hash or not locked.is_active:
        raise incorrect
    return locked


async def _spend(ctx: Context, invitation: Invitation, now: datetime) -> None:
    """Mark `invitation` accepted, only if it still is not: before anything else is written.

    The row lock makes a concurrent accept wait and then read the invitation as accepted; this guard covers
    databases without row locks (SQLite), where the loser is refused here and writes nothing (as ConfirmEmail
    spends its link)."""
    table = Invitation.__table__
    spent = await ctx.session.execute(
        update(table).where(table.c.id == invitation.id, table.c.accepted_at.is_(None)).values(accepted_at=now)
    )
    if cast(CursorResult[Any], spent).rowcount != 1:
        raise InvalidInput("Invalid or expired invitation", details={"token": "Invalid or expired"})


class AcceptInvitation(Action):
    """Accept an invitation: joins its organization, creating the account (password and name needed) if there is none.

    If an account already has the invited address, the caller must prove control of it: be signed in as that
    account, or send its password. The token proves only the mailbox, and whoever registered the address first
    (or owned the mailbox before) need not be the person invited. A refusal writes nothing and leaves the
    invitation unspent. An account it creates is stored with its email verified; an existing account's
    verification is unchanged."""

    policy = "public"
    requires = ("auth", "organizations", "mail")
    path = "/auth/invitations/accept"

    async def handle(
        self, ctx: Context, token: Token, password: Password | None = None, name: Name | None = None
    ) -> dict[str, Any]:
        # `password` is the account's password: set for an account this creates (the minimum length applies only
        # then), checked for an existing one (which may predate the minimum).
        invitation = await locked_by_hash(ctx, Invitation, hash_token(token))
        now = utcnow()
        if invitation is None or invitation.accepted_at is not None or invitation.expires_at <= now:
            raise InvalidInput("Invalid or expired invitation", details={"token": "Invalid or expired"})
        user = await User.where(email=invitation.email).first()
        if user is not None and not user.is_active:
            raise InvalidInput("This account is disabled", details={"token": "Account disabled"})
        if user is not None:
            user = await _proven(ctx, user, password)
            created = False
        else:
            if password is None or name is None:
                given = (("password", password), ("name", name))
                missing = {field: "Required to create the account" for field, value in given if value is None}
                raise InvalidInput("A password and a name are needed to create the account", details=missing)
            if len(password) < MIN_PASSWORD_LENGTH:
                raise InvalidInput(
                    f"The password must be at least {MIN_PASSWORD_LENGTH} characters",
                    details={"password": f"Must be at least {MIN_PASSWORD_LENGTH} characters"},
                )
            # The invitation was mailed to this address and its token presented: the address is proven, and the
            # account is made with it (saved once the invitation is spent; hashed before, off the write lock).
            user = User(
                email=invitation.email, password_hash=await hash_new_password(password), name=name, email_verified=True
            )
            created = True
        # Spent before anything else is written: a concurrent accept that lost is refused here.
        await _spend(ctx, invitation, now)
        if created:
            await user.save()
        organization_id = invitation.organization_id
        if await Membership.where(user_id=user.id, organization_id=organization_id).first() is None:
            await Membership(user_id=user.id, organization_id=organization_id, role=invitation.role).save()
        return {"ok": True, "organization_id": organization_id}


class ListMembers(Action):
    """List the members of the current organization, oldest membership first: each user's id, name, email,
    role and when they joined. Nothing else of the account is returned."""

    policy = "members.manage"
    requires = ("auth", "organizations")
    path = "/auth/members/list"
    mutates = False

    async def handle(self, ctx: Context) -> list[dict[str, Any]]:
        organization_id = require_organization(ctx)
        memberships, users = Membership.__table__, User.__table__
        statement = (
            select(users.c.id, users.c.name, users.c.email, memberships.c.role, memberships.c.created_at)
            .join(memberships, memberships.c.user_id == users.c.id)
            .where(memberships.c.organization_id == organization_id)
            .order_by(memberships.c.id)
        )
        found = await ctx.session.execute(statement)
        return [
            {"user_id": user_id, "name": name, "email": email, "role": role, "joined_at": joined_at}
            for user_id, name, email, role, joined_at in found.all()
        ]


__all__ = ["INVITATION_TTL", "AcceptInvitation", "InviteMember", "ListMembers"]
