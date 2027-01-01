"""Reading an invitation by its token, before accepting it: what an accept page shows someone who has no account yet."""

from typing import Any, ClassVar

from bast._context import Context
from bast.actions import Action, ExtraInput, extra_of, override_of
from bast.auth.actions import Token, email_holder
from bast.auth.models import account_live
from bast.auth.tokens import hash_token
from bast.errors import FieldError, InvalidInput
from bast.organizations.actions import _invalid_invitation, _open_invitation  # pyright: ignore[reportPrivateUsage]
from bast.organizations.models import Invitation, Organization
from bast.organizations.results import LookupInvitationResult
from bast.serialization import to_jsonable


class LookupInvitation(Action):
    """Read what an invitation is for, with its token, before accepting it: the organization's name, the invited
    address, the role, when it expires, and whether an account has the address already (`has_account`: accepting then
    needs that account's sign-in or password; otherwise a password and a name).

    A live token's holder sees what the invitation says, and learns nothing about the account beyond what
    `AcceptInvitation` already tells. A token that opens nothing (unknown, replaced by a resend, accepted, cancelled,
    expired, held or not yet sent, or into a deleted organization) gets accept's one refusal, whatever the reason; a
    live one for a disabled account gets accept's "This account is disabled".

    It writes nothing and is not audited.

    An app's override (`override=True`) adds fields of its own under `details` (the hook of that name; empty
    without one)."""

    __bast_switch__ = "lookup_invitation"
    __bast_hooks__: ClassVar[tuple[str, ...]] = ("details",)
    policy = "public"
    requires = ("auth", "organizations", "mail")
    path = "/auth/invitations/lookup"
    mutates = False

    async def details(
        self, ctx: Context, invitation: Invitation, organization: Organization, extra: ExtraInput
    ) -> dict[str, Any]:
        """Hook: the app's own fields, answered under `details`, for a live token only, after Bast's checks. Whoever
        holds the link sees them, signed in or not. `ctx` is read-only and in no organization: read the invitation's
        own rows with `invitation_rows`. A refusal (`InvalidInput`, `PolicyDenied`, `NotFound`, `Busy`) is answered in
        place of the invitation. Must return a dict."""
        return {}

    async def handle(self, ctx: Context, token: Token) -> LookupInvitationResult:
        invitation = await _open_invitation(ctx, hash_token(token))
        organization = await Organization.where(id=invitation.organization_id).first()
        if organization is None:  # deleted since the read above
            raise _invalid_invitation()
        holder = await email_holder(invitation.email)
        if holder is not None and not account_live(holder):
            raise InvalidInput("This account is disabled", details={"token": FieldError(code="account_disabled", message="Account disabled")})
        found: LookupInvitationResult = {  # before the hook, which may change the invitation it is given
            "organization": organization.name,
            "email": invitation.email,
            "role": invitation.role,
            "expires_at": invitation.expires_at,
            "has_account": holder is not None,
            "details": {},
        }
        # The hook runs only for an app's override (`override=True`); the built-in itself runs none.
        if override_of(type(self)) is not None:
            details = await self.details(ctx, invitation, organization, extra_of(self))
            if not isinstance(details, dict):  # pyright: ignore[reportUnnecessaryIsInstance]
                raise TypeError("LookupInvitation.details must return a dict")
            # As JSON writes them, now: under the typed result, a serializer an app's model runs for JSON only (one that
            # masks a value, say) would not run.
            found["details"] = to_jsonable(details)
        return found


__all__ = ["LookupInvitation"]
