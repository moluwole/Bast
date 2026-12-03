"""Built-in account models (the `auth` feature).

All are global models (no automatic `organization_id`) because they are read
before an organization is known: on login, on token refresh, and while
resolving a request. With the `organizations` feature an `ApiKey` belongs to an
organization through an explicit `organization` belongs-to (ruling R3); code
reading it filters by that organization itself. None of them is exposed through CRUD. Password, key and
token hashes are `hidden`: never in any output, even when an action returns one of these models.
Memberships and invitations are the `organizations` feature's (`bast.organizations.models`).
"""

from datetime import datetime
from typing import TYPE_CHECKING

from bast.models.base import Model
from bast.models.fields import field

if TYPE_CHECKING:
    from bast.organizations.models import Organization  # only with the `organizations` feature


class User(Model):
    email: str = field(unique=True)
    password_hash: str = field(hidden=True)
    name: str
    is_active: bool = True

    class Meta:
        global_model = True
        requires = ("auth",)


class RefreshToken(Model):
    """A rotating refresh token; only the sha256 hex of the token is stored."""

    user: User
    user_id: int
    token_hash: str = field(unique=True, hidden=True)
    expires_at: datetime
    revoked_at: datetime | None = None

    class Meta:
        global_model = True
        requires = ("auth",)


class PasswordReset(Model):
    """A single-use password reset token; only the sha256 hex of the token is stored."""

    user: User
    user_id: int
    token_hash: str = field(unique=True, hidden=True)
    expires_at: datetime
    used_at: datetime | None = None

    class Meta:
        global_model = True
        requires = ("auth",)


class ApiKey(Model):
    """A machine credential `bast_<prefix>_<secret>` bound to one organization and one role.

    Looked up by `prefix`; `secret_hash` is the sha256 hex of the full key.
    """

    name: str
    organization: "Organization" = field(requires="organizations")
    organization_id: int
    prefix: str = field(unique=True)
    secret_hash: str = field(hidden=True)
    role: str
    last_used_at: datetime | None = None

    class Meta:
        global_model = True
        requires = ("auth",)
