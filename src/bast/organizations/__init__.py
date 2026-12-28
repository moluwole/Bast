"""The `organizations` feature: tenancy.

Every tenant model (any model not declared `Meta.global_model = True`) gets an `organization_id`;
queries see only the current organization's rows and writes are checked at the flush boundary
(ruling R10). Importing `bast.organizations` registers the `Organization`, `Membership` and
`Invitation` models and the `InviteMember`, `LookupInvitation`, `AcceptInvitation`, `ListMembers`, `SuspendMember`, `ReinstateMember`
and `RemoveMember` actions. Only an active membership (`MembershipStatus`) lets a member act.
`add_member` adds a member from app code, re-adding a removed one on the same row.
`OrganizationStep` resolves the organization header into the organization a request acts in.
"""

from bast.organizations.actions import (
    AcceptInvitation,
    CancelInvitation,
    EditInvitation,
    ListInvitations,
    ResendInvitation,
    InvitationDraft,
    InviteMember,
    ListMembers,
    ReinstateMember,
    RemoveMember,
    SuspendMember,
    add_member,
    cancel_invitations_sent_by,
    change_invitation_role,
    invitation_rows,
    release_invitations,
)
from bast.organizations.delivery import Credentials, DeliveryRefused, InvitationMail
from bast.organizations.lookup import LookupInvitation
from bast.organizations.mail_cap import InvitationMailLimit
from bast.organizations.models import DeliveryStatus, Invitation, Membership, MembershipStatus, Organization
from bast.organizations.request import OrganizationStep
import bast.organizations.release  # noqa: F401  # pyright: ignore[reportUnusedImport]  # registers release_invitations' handler

__all__ = [
    "AcceptInvitation",
    "CancelInvitation",
    "Credentials",
    "DeliveryRefused",
    "DeliveryStatus",
    "EditInvitation",
    "Invitation",
    "InvitationDraft",
    "InvitationMail",
    "InvitationMailLimit",
    "ListInvitations",
    "InviteMember",
    "ListMembers",
    "LookupInvitation",
    "Membership",
    "MembershipStatus",
    "Organization",
    "OrganizationStep",
    "ReinstateMember",
    "RemoveMember",
    "ResendInvitation",
    "SuspendMember",
    "add_member",
    "cancel_invitations_sent_by",
    "change_invitation_role",
    "invitation_rows",
    "release_invitations",
]
