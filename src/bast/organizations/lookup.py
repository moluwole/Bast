"""Reading an invitation by its token, before accepting it: what an accept page shows someone who has no account yet."""

from typing import Any

from bast._context import Context
from bast.actions import Action
from bast.auth.actions import Token, email_holder
from bast.auth.models import account_live
from bast.auth.tokens import hash_token
from bast.errors import FieldError, InvalidInput
from bast.organizations.actions import _invalid_invitation, _open_invitation  # pyright: ignore[reportPrivateUsage]
from bast.organizations.models import Organization


class LookupInvitation(Action):
    """Read what an invitation is for, with its token, before accepting it: the organization's name, the invited
    address, the role, when it expires, and whether an account has the address already (`has_account`: accepting then
    needs that account's sign-in or password; otherwise a password and a name).

    A live token's holder sees what the invitation says, and learns nothing about the account beyond what
    `AcceptInvitation` already tells. A token that opens nothing (unknown, replaced by a resend, accepted, cancelled,
    expired, held or not yet sent, or into a deleted organization) gets accept's one refusal, whatever the reason; a
    live one for a disabled account gets accept's "This account is disabled".

    It writes nothing and is not audited."""

    __bast_switch__ = "lookup_invitation"
    policy = "public"
    requires = ("auth", "organizations", "mail")
    path = "/auth/invitations/lookup"
    mutates = False

    async def handle(self, ctx: Context, token: Token) -> dict[str, Any]:
        invitation = await _open_invitation(ctx, hash_token(token))
        organization = await Organization.where(id=invitation.organization_id).first()
        if organization is None:  # deleted since the read above
            raise _invalid_invitation()
        holder = await email_holder(invitation.email)
        if holder is not None and not account_live(holder):
            raise InvalidInput("This account is disabled", details={"token": FieldError(code="account_disabled", message="Account disabled")})
        return {
            "organization": organization.name,
            "email": invitation.email,
            "role": invitation.role,
            "expires_at": invitation.expires_at,
            "has_account": holder is not None,
            "details": {},
        }


__all__ = ["LookupInvitation"]
