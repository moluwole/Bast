"""The `oauth` feature's models: a client's pending request, the connection a person approved, and its tokens.

All are global models (no automatic `organization_id`): they are read before an organization is known, while
resolving a request from a token. Only hashes of codes and tokens are stored, in hidden fields.
"""

from datetime import datetime
from typing import TYPE_CHECKING

from bast.auth.models import User
from bast.models.base import Model
from bast.models.fields import field

if TYPE_CHECKING:
    from bast.organizations.models import Organization  # only with the `organizations` feature


class OAuthRequest(Model):
    """A client's authorization request, waiting for the person to approve it, then the code issued for it."""

    key: str = field(unique=True, max_length=64)
    client_id: str = field(max_length=2048)
    client_name: str = field(max_length=200)
    redirect_uri: str = field(max_length=2048)
    state: str | None = field(default=None, max_length=1024)
    code_challenge: str = field(max_length=128)
    expires_at: datetime
    user_id: int | None = field(default=None, index=True)
    """Indexed, so counting a person's open approvals locks no other person's requests."""
    organization_id: int | None = None
    """A plain column, not a relation: set on approval, read on exchange."""
    code_hash: str | None = field(default=None, unique=True, hidden=True, max_length=64)
    code_expires_at: datetime | None = None
    decided_at: datetime | None = None
    used_at: datetime | None = None
    connection_id: int | None = None

    class Meta:
        table = "bast_oauth_requests"
        global_model = True
        requires = ("auth", "oauth")


class OAuthConnection(Model):
    """What a person approved: a client acting as them (in one organization, with `organizations`)."""

    user: User
    user_id: int
    organization: "Organization" = field(requires="organizations")
    client_id: str = field(max_length=2048)
    client_name: str = field(max_length=200)
    last_used_at: datetime | None = None

    class Meta:
        table = "bast_oauth_connections"
        global_model = True
        requires = ("auth", "oauth")


class OAuthToken(Model):
    """An access or refresh token of a connection; looked up by `prefix`, checked against `secret_hash`."""

    connection: OAuthConnection = field(on_delete="cascade")
    connection_id: int
    kind: str = field(max_length=8)
    """`"access"` or `"refresh"`."""
    prefix: str = field(unique=True, max_length=16)
    secret_hash: str = field(hidden=True, max_length=64)
    expires_at: datetime
    used_at: datetime | None = None
    """When a refresh token was rotated."""

    class Meta:
        table = "bast_oauth_tokens"
        global_model = True
        requires = ("auth", "oauth")
