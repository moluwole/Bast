"""Built-in account models.

All are global models (no automatic `organization_id`) because they are read
before an organization is known: on login, on token refresh, and while
resolving a request. `ApiKey` and `Invitation` belong to an organization
through an explicit `organization` belongs-to (ruling R3); code reading them
filters by that organization itself. None of them is exposed through CRUD. Password, key and
token hashes are `hidden`: never in any output, even when an action returns one of these models.
"""

from datetime import datetime

from sqlalchemy import UniqueConstraint

from bast.models.base import Model
from bast.models.fields import field
from bast.tenancy import Organization


class User(Model):
    email: str = field(unique=True)
    password_hash: str = field(hidden=True)
    name: str
    is_active: bool = True

    class Meta:
        global_model = True


class Membership(Model):
    """A user's role in one organization (one membership per user and organization)."""

    user: User
    user_id: int
    organization: Organization
    organization_id: int
    role: str

    class Meta:
        global_model = True


Membership.__table__.append_constraint(
    UniqueConstraint("user_id", "organization_id", name="uq_memberships_user_id_organization_id")
)


class RefreshToken(Model):
    """A rotating refresh token; only the sha256 hex of the token is stored."""

    user: User
    user_id: int
    token_hash: str = field(unique=True, hidden=True)
    expires_at: datetime
    revoked_at: datetime | None = None

    class Meta:
        global_model = True


class PasswordReset(Model):
    """A single-use password reset token; only the sha256 hex of the token is stored."""

    user: User
    user_id: int
    token_hash: str = field(unique=True, hidden=True)
    expires_at: datetime
    used_at: datetime | None = None

    class Meta:
        global_model = True


class ApiKey(Model):
    """A machine credential `bast_<prefix>_<secret>` bound to one organization and one role.

    Looked up by `prefix`; `secret_hash` is the sha256 hex of the full key.
    """

    name: str
    organization: Organization
    organization_id: int
    prefix: str = field(unique=True)
    secret_hash: str = field(hidden=True)
    role: str
    last_used_at: datetime | None = None

    class Meta:
        global_model = True


class Invitation(Model):
    """An invitation to join an organization with a role; only the sha256 hex of the token is stored."""

    organization: Organization
    organization_id: int
    email: str
    role: str
    token_hash: str = field(unique=True, hidden=True)
    expires_at: datetime
    accepted_at: datetime | None = None

    class Meta:
        global_model = True
