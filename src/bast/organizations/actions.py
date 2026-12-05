"""The `organizations` feature's built-in actions: inviting members and accepting invitations.

Like the account flows of `bast.auth.actions` they are ordinary actions (validation, policy, audit
with secrets redacted, events). Invitation tokens appear only in mail; the database stores their
sha256 hashes.
"""

from datetime import timedelta
from typing import Any, Final

from bast._context import Context
from bast.actions import Action
from bast.auth.actions import (
    Email,
    Name,
    NewPassword,
    Role,
    Token,
    check_grantable,
    hash_new_password,
    locked_by_hash,
    require_organization,
    utcnow,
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


class AcceptInvitation(Action):
    """Accept an invitation: joins its organization, creating the account (password and name needed) if there is none.

    An account it creates is stored with its email verified; an existing account's verification is unchanged."""

    policy = "public"
    requires = ("auth", "organizations", "mail")
    path = "/auth/invitations/accept"

    async def handle(
        self, ctx: Context, token: Token, password: NewPassword | None = None, name: Name | None = None
    ) -> dict[str, Any]:
        invitation = await locked_by_hash(ctx, Invitation, hash_token(token))
        now = utcnow()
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
            # The invitation was mailed to this address and its token presented: the address is proven, and the
            # account is made with it. An existing account is left as it is: whoever holds the token owns the
            # mailbox, not necessarily the account (someone else may have registered the address first).
            user = User(
                email=invitation.email, password_hash=await hash_new_password(password), name=name, email_verified=True
            )
            await user.save()
        organization_id = invitation.organization_id
        if await Membership.where(user_id=user.id, organization_id=organization_id).first() is None:
            await Membership(user_id=user.id, organization_id=organization_id, role=invitation.role).save()
        invitation.accepted_at = now
        await invitation.save()
        return {"ok": True, "organization_id": organization_id}


__all__ = ["INVITATION_TTL", "AcceptInvitation", "InviteMember"]
