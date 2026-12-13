"""The `organizations` feature's models: organizations, memberships and invitations.

All are global models (no automatic `organization_id`): they are read before an organization is
known, while resolving a request. `Membership` and `Invitation` belong to an organization through
an explicit `organization` belongs-to (ruling R3); code reading them filters by it itself. None of
them is exposed through CRUD; an invitation's token hash is `hidden`.
"""

from datetime import datetime
from typing import ClassVar

from bast.auth.models import User
from bast.models.base import Model
from bast.models.fields import field


class Organization(Model):
    """A tenant: every tenant model's rows belong to one organization."""

    name: str
    slug: str = field(unique=True, max_length=100)

    class Meta:
        global_model = True
        requires = ("organizations",)


class Membership(Model):
    """A user's role in one organization (one membership per user and organization)."""

    user: User
    user_id: int
    organization: Organization
    organization_id: int
    role: str = field(max_length=64)

    _bast_unique_together: ClassVar[tuple[tuple[str, ...], ...]] = (("user_id", "organization_id"),)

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
