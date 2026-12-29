"""What the built-in invitation and member actions answer (`bast.organizations.actions`, `bast.organizations.lookup`): see
`bast.auth.results`."""

from datetime import datetime
from typing import TYPE_CHECKING, Any, TypedDict

from bast.auth.results import ShownOrganizationId, ShownUserId
from bast.models.ids import shown_ref

if TYPE_CHECKING:
    ShownInvitationId = Any
else:
    ShownInvitationId = shown_ref("Invitation")


class InviteMemberResult(TypedDict):
    """The invitation that was made. `expires_at` is null while its delivery is held."""

    id: ShownInvitationId
    email: str
    role: str
    expires_at: str | None


class AcceptInvitationResult(TypedDict):
    """The organization that was joined."""

    ok: bool
    organization_id: ShownOrganizationId


class ResendInvitationResult(TypedDict):
    """When the link that was just sent expires."""

    ok: bool
    expires_at: str | None


class EditInvitationResult(TypedDict):
    """The invitation's role now."""

    ok: bool
    role: str


class DeliverInvitationResult(TypedDict):
    """Whether the held invitation was delivered."""

    delivered: bool


class InvitationOut(TypedDict):
    """An invitation as the organization's managers see it, without its token. `invited_by` is a user's id, or null when an
    API key or the system sent it."""

    id: ShownInvitationId
    email: str
    role: str
    delivery_status: str
    delivery_failure: str | None
    sent_at: datetime | None
    expires_at: datetime | None
    accepted_at: datetime | None
    cancelled_at: datetime | None
    invited_by: ShownUserId | None


class LookupInvitationResult(TypedDict):
    """What an invitation is for, as the holder of its token sees it. `details` holds the app's own fields (the `details`
    hook of an override), and is empty without one."""

    organization: str
    email: str
    role: str
    expires_at: datetime | None
    has_account: bool
    details: dict[str, Any]


class MemberOut(TypedDict):
    """A member of the organization."""

    user_id: ShownUserId
    name: str
    email: str
    role: str
    status: str
    joined_at: datetime


class RemoveMemberResult(TypedDict):
    """The member who was removed."""

    ok: bool
    user_id: ShownUserId


class MemberStatusResult(TypedDict):
    """The member's status now: `active` or `suspended`."""

    ok: bool
    user_id: ShownUserId
    status: str
