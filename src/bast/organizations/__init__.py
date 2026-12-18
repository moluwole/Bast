"""The `organizations` feature: tenancy.

Every tenant model (any model not declared `Meta.global_model = True`) gets an `organization_id`;
queries see only the current organization's rows and writes are checked at the flush boundary
(ruling R10). Importing `bast.organizations` registers the `Organization`, `Membership` and
`Invitation` models and the `InviteMember`, `AcceptInvitation`, `ListMembers`, `SuspendMember`, `ReinstateMember`
and `RemoveMember` actions. Only an active membership (`MembershipStatus`) lets a member act.
`OrganizationStep` resolves the organization header into the organization a request acts in.
"""

from bast.organizations.actions import (
    AcceptInvitation,
    InvitationDraft,
    InviteMember,
    ListMembers,
    ReinstateMember,
    RemoveMember,
    SuspendMember,
    invitation_rows,
)
from bast.organizations.models import Invitation, Membership, MembershipStatus, Organization
from bast.organizations.request import OrganizationStep

__all__ = [
    "AcceptInvitation",
    "Invitation",
    "InvitationDraft",
    "InviteMember",
    "ListMembers",
    "Membership",
    "MembershipStatus",
    "Organization",
    "OrganizationStep",
    "ReinstateMember",
    "RemoveMember",
    "SuspendMember",
    "invitation_rows",
]
