"""The `organizations` feature's models: organizations, memberships and invitations.

All are global models (no automatic `organization_id`): they are read before an organization is
known, while resolving a request. `Membership` and `Invitation` belong to an organization through
an explicit `organization` belongs-to (ruling R3); code reading them filters by it itself. None of
them is exposed through CRUD; an invitation's token hash is `hidden`.
"""

from datetime import datetime
from typing import ClassVar, Final

from bast.auth.models import User
from bast.models.base import Model
from bast.models.fields import field
from bast.models.soft_delete import SoftDelete


class Organization(SoftDelete):
    """A tenant: every tenant model's rows belong to one organization. A `SoftDelete` model: a soft-deleted
    organization's slug stays taken until `force_delete()` removes the row."""

    name: str
    slug: str = field(unique=True, max_length=100)

    class Meta:
        global_model = True
        requires = ("organizations",)


class MembershipStatus:
    """The statuses Bast gives a membership (`Membership.status`). Only `ACTIVE` lets a member act: any other
    value, an app's own included, is refused as no membership is."""

    ACTIVE: Final = "active"
    SUSPENDED: Final = "suspended"


class Membership(SoftDelete):
    """A user's role in one organization (one membership per user and organization), and its status.

    Only an `active` membership lets the user act in the organization (`MembershipStatus`): a suspended one,
    or one with any other status, is refused exactly as no membership is, on every door. The column's
    database default is `'active'` too, so a migration adding it to a table with rows makes them active.
    A `SoftDelete` model: its `_bast_server_defaults` are merged with the mixin's (`is_deleted`)."""

    user: User
    user_id: int
    organization: Organization
    organization_id: int
    role: str = field(max_length=64)
    status: str = field(default=MembershipStatus.ACTIVE, max_length=32, read_only=True)

    _bast_unique_together: ClassVar[tuple[tuple[str, ...], ...]] = (("user_id", "organization_id"),)
    _bast_server_defaults: ClassVar[dict[str, str]] = {"status": MembershipStatus.ACTIVE}

    class Meta:
        global_model = True
        requires = ("organizations",)


class Invitation(Model):
    """An invitation to join an organization with a role; only the sha256 hex of the token is stored."""

    organization: Organization
    organization_id: int
    email: str
    role: str = field(max_length=64)
    token_hash: str = field(unique=True, hidden=True, max_length=64)
    expires_at: datetime
    accepted_at: datetime | None = None
    invited_by_id: int | None = field(default=None, hidden=True, read_only=True)
    """The user who sent it, so removing them from the organization cancels it (NULL: sent by an API key or
    another caller with no user id, or from before the column). A plain column, not a foreign key, as
    `AuditEntry.actor_id` is: a record of who acted, which never blocks deleting that user."""

    class Meta:
        global_model = True
        requires = ("organizations",)
