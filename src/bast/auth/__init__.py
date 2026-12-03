"""Authentication core: accounts, tokens, API keys, and resolving who a request is from.

`resolve_request(headers, settings)` turns a request's headers into the `Actor` and the
organization id every action runs with.

Extending the user: the built-in `User` cannot be subclassed or redeclared. Keep extra,
app-specific user data on your own model that belongs to `User` (the profile pattern)::

    class Profile(Model):
        user: User
        user_id: int
        avatar_url: str | None = None
        timezone: str = "UTC"

Declare it global (`Meta.global_model = True`) for data shared across organizations, or leave it
a tenant model for per-organization data. Load it with `Profile.where(user_id=...).first()`.
"""

from bast.auth.models import ApiKey, Invitation, Membership, PasswordReset, RefreshToken, User
from bast.auth.passwords import hash_password, verify_password
from bast.auth.request import Headers, resolve_request
from bast.auth.tokens import (
    decode_access_token,
    hash_token,
    issue_access_token,
    new_api_key,
    new_opaque_token,
    parse_api_key,
)
from bast.tenancy import Organization

__all__ = [
    "ApiKey",
    "Headers",
    "Invitation",
    "Membership",
    "Organization",
    "PasswordReset",
    "RefreshToken",
    "User",
    "decode_access_token",
    "hash_password",
    "hash_token",
    "issue_access_token",
    "new_api_key",
    "new_opaque_token",
    "parse_api_key",
    "resolve_request",
    "verify_password",
]
