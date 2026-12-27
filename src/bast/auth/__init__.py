"""Authentication core (the `auth` feature): accounts, tokens, API keys, and resolving who a request is from.

Importing `bast.auth` registers the built-in account actions (`Register`, `Login`, `Refresh`,
`Logout`, `RequestPasswordReset`, `ResetPassword`, `ChangePassword`, `SignOutEverywhere`, `CreateApiKey`; see `bast.auth.actions`), the email
verification actions (`ConfirmEmail`, `RequestEmailVerification`, `ChangeEmail`; see `bast.auth.verification`) and the
policies "members.invite", "members.manage", "api_keys.create", "api_keys.manage", "roles.assign" (owners and admins),
"roles.grant" and "members.act_on", all of which an app may replace, and "email.verified" (`is_verified`).
Organizations, memberships and invitations are the `organizations` feature's (`bast.organizations`).

`AuthStep` is the caller step resolving a request's credentials; `resolve_request(headers,
settings)` runs it (and the organization step, with `organizations`) to give the `Actor` and the
organization id an action runs with. An app with credentials of its own (its own session tokens) gives
`Bast(credential_steps=[...])` its `CredentialStep`s, each answering a `Credential` (see
`bast.auth.credentials`); `BUILTIN_CREDENTIALS` in that list keeps Bast's own step. `resolve_request`
always runs Bast's own step, never an app's.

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

from bast.auth.actions import (
    AssignRole,
    ChangePassword,
    CreateApiKey,
    ListApiKeys,
    Login,
    LoginCredential,
    Logout,
    Refresh,
    Register,
    RegisterWithoutOrganizations,
    RequestPasswordReset,
    ResetPassword,
    RevokeApiKey,
    RotateApiKey,
    SignOutEverywhere,
    check_password,
)
from bast.auth.lockout import LoginLocked
from bast.auth.models import ApiKey, EmailVerification, PasswordReset, RefreshToken, User, UserRole
from bast.auth.policies import MANAGER_ROLES, is_verified  # importing it registers the built-in policies
from bast.auth.passwords import hash_password, verify_password
from bast.auth.email_policy import DefaultAddress, EmailRule, check_new_email
from bast.auth.password_policy import (
    CommonPassword,
    MaximumLength,
    MinimumLength,
    NumericPassword,
    PasswordValidator,
    UserAttributeSimilarity,
    check_new_password,
)
from bast.auth.credentials import BUILTIN_CREDENTIALS, BuiltinCredentials, Credential, CredentialStep, credential_refusal
from bast.auth.request import AuthStep, Headers, resolve_request
from bast.auth.stamps import CreatedBy, UserStamps
from bast.auth.verification import (  # importing it registers the verification actions
    ChangeEmail,
    ConfirmEmail,
    RequestEmailVerification,
)
from bast.auth.tokens import (
    AccessSubject,
    access_subject,
    decode_access_claims,
    decode_access_token,
    hash_token,
    issue_access_token,
    new_api_key,
    new_opaque_token,
    parse_api_key,
)

__all__ = [
    "BUILTIN_CREDENTIALS",
    "MANAGER_ROLES",
    "ApiKey",
    "AssignRole",
    "AuthStep",
    "BuiltinCredentials",
    "ChangeEmail",
    "ChangePassword",
    "CommonPassword",
    "ConfirmEmail",
    "CreateApiKey",
    "CreatedBy",
    "DefaultAddress",
    "Credential",
    "CredentialStep",
    "EmailRule",
    "EmailVerification",
    "Headers",
    "ListApiKeys",
    "Login",
    "LoginCredential",
    "LoginLocked",
    "Logout",
    "MaximumLength",
    "MinimumLength",
    "NumericPassword",
    "PasswordReset",
    "PasswordValidator",
    "Refresh",
    "RefreshToken",
    "Register",
    "RegisterWithoutOrganizations",
    "RequestEmailVerification",
    "RequestPasswordReset",
    "ResetPassword",
    "RevokeApiKey",
    "RotateApiKey",
    "SignOutEverywhere",
    "User",
    "UserAttributeSimilarity",
    "UserRole",
    "credential_refusal",
    "UserStamps",
    "check_new_email",
    "check_new_password",
    "check_password",
    "AccessSubject",
    "access_subject",
    "decode_access_claims",
    "decode_access_token",
    "hash_password",
    "hash_token",
    "is_verified",
    "issue_access_token",
    "new_api_key",
    "new_opaque_token",
    "parse_api_key",
    "resolve_request",
    "verify_password",
]
