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
from typing import TYPE_CHECKING, Any, ClassVar, Final, Literal

from bast.models.base import Model, register_stamp_target
from bast.models.fields import field
from bast.models.soft_delete import SoftDelete
from bast.models.table_schema import Check, Index

if TYPE_CHECKING:
    from bast._context import Context
    from bast.organizations.models import Organization  # only with the `organizations` feature


class User(SoftDelete):
    """An account that signs in with an email and a password (the `auth` feature).

    The password is stored only as an argon2 hash, in a hidden field. With `organizations`, a user's
    roles come from their memberships; without it, from app-wide roles.

    `session_generation` signs it out everywhere: every refresh and access token carries the generation
    it was issued in, and one of another generation is refused. A password reset, refresh-token reuse and a
    confirmed email verification link (a registration's or an address change's) increment it. An increment
    also cancels a pending address change: its link carries the generation it was requested in
    (`EmailVerification.generation`). NULL (a row from before the column) counts as 0.

    `email_verified` is NULL for an account that predates email verification (or was made with it off):
    verified is `email_verified is not False`, so only an explicit False is unverified (`email_verified()`).

    A user is a `SoftDelete` model: `delete()` follows `DELETE_MODE`, and a soft-deleted user's email stays taken
    (registration answers `EMAIL_TAKEN`) until `force_delete()` removes the row. A soft-deleted account is refused
    wherever an inactive one is, with the same answer (`bast.auth.models.account_live`); soft-deleting it revokes
    every credential it holds (`_bast_soft_deleted`), and restoring it revokes them again (`_bast_restored`), so
    none comes back however the delete was done: it signs in again.

    `email` is lower-case in the database itself (`ck_users_email_lower`, `email = lower(email)` by the database's
    own `lower()`): Bast's doors lower-case every address, and the check refuses a row saved directly or written by
    SQL that is not. SQLite's `lower()` folds ASCII letters only, so there the check holds for ASCII letters only.
    """

    email: str = field(unique=True, max_length=320)
    password_hash: str = field(hidden=True)
    name: str
    is_active: bool = True
    session_generation: int | None = field(default=0, hidden=True, read_only=True)
    email_verified: bool | None = field(default=None, read_only=True)

    class Meta:
        global_model = True
        requires = ("auth",)
        checks = (Check("email = lower(email)", name="email_lower"),)  # `EMAIL_LOWER_CHECK`

    async def _bast_soft_deleted(self, ctx: "Context") -> None:
        """Run by `save()` when this user is flagged soft-deleted, in the same transaction: revoke every
        credential it holds (`bast.auth.actions.revoke_deleted_account`)."""
        from bast.auth.actions import revoke_deleted_account  # the actions import this module

        await revoke_deleted_account(ctx, self.id)

    async def _bast_restored(self, ctx: "Context") -> None:
        """Run by `save()` when this user is flagged live again: revoke exactly what the soft delete revokes
        (`revoke_deleted_account`, idempotent), so a user flagged deleted without the hook (by raw SQL, or an
        attribute committed without `save()`) comes back with none of the credentials it held working."""
        from bast.auth.actions import revoke_deleted_account  # the actions import this module

        await revoke_deleted_account(ctx, self.id)


EMAIL_LOWER_CHECK: Final = "ck_users_email_lower"
"""The name of `User`'s check that `email` is lower-case (`ck_<table>_<name>`, from `User.Meta.checks`)."""


def account_live(row: Any) -> bool:
    """Whether a user row (or a loaded `User`) is an account that may sign in or act at all: active and not
    soft-deleted (`is_active`, `is_deleted`). The one account check every user read makes, raw statements and
    loaded rows alike: a soft-deleted account is refused wherever, and exactly as, an inactive one is, so neither
    the answer nor the path taken tells the two apart. A raw statement selects both columns (`account_columns`); a
    flag set by raw SQL, which runs no hook, is so still refused at the next request. Re-exported by
    `bast.auth.request`, beside `account_usable`."""
    return bool(row.is_active) and not row.is_deleted


def account_columns(users: Any) -> tuple[Any, ...]:
    """The columns of `users` (the users table) that `account_live` reads."""
    return users.c.is_active, users.c.is_deleted


def email_verified(user: User) -> bool:
    """Whether the user's email counts as verified: anything but an explicit False (NULL: from before verification)."""
    return user.email_verified is not False


class RefreshToken(Model):
    """A rotating refresh token; only the sha256 hex of the token is stored."""

    user: User
    user_id: int
    token_hash: str = field(unique=True, hidden=True, max_length=64)
    expires_at: datetime
    revoked_at: datetime | None = None
    generation: int | None = field(default=0, hidden=True, read_only=True)
    """The user's `session_generation` when it was issued (NULL, from before the column: 0)."""
    revoked_reason: Literal["rotated", "logout", "sign_out"] | None = field(default=None, hidden=True, read_only=True)
    """Why it was revoked: rotated by Refresh, revoked by Logout, or by a sign-out everywhere (a reset, reuse
    detection). Only a rotated one presented again can be reuse (NULL, from before the column: never)."""
    session_expires_at: datetime | None = field(default=None, hidden=True, read_only=True)
    """When the whole sign-in this token belongs to ends, however often it is rotated (`SESSION_MAX_AGE`,
    `REMEMBER_SESSION_MAX_AGE`); copied to each rotated token, which never outlives it. NULL: no cap."""
    credential: str | None = field(default=None, max_length=32, hidden=True, read_only=True)
    """What signed the user in (`LoginCredential`: `password`, or an app's own); copied to each rotated token.
    NULL: a token from before the column."""
    session_id: str | None = field(default=None, max_length=32, hidden=True, read_only=True)
    """The sign-in this token belongs to (`bast.auth.tokens.new_session_id`, made by Login and Register), copied to
    each rotated token and carried by its access tokens as `sid`. An access token is refused once its session has no
    unrevoked refresh token (`Logout` revoked it). NULL: a token from before the column; its first rotation starts
    one."""

    class Meta:
        global_model = True
        requires = ("auth",)
        indexes = (Index("user_id", "session_id"),)  # the account check's join, one probe per request


class PasswordReset(Model):
    """A single-use password reset token; only the sha256 hex of the token is stored."""

    user: User
    user_id: int
    token_hash: str = field(unique=True, hidden=True, max_length=64)
    expires_at: datetime
    used_at: datetime | None = None

    class Meta:
        global_model = True
        requires = ("auth",)


class EmailVerification(Model):
    """A single-use email verification token; only the sha256 hex of the token is stored.

    `email` is the address the token was sent to. `purpose` says what confirming it does: "register" (a
    registration or a resend) verifies the account's address, and only while the account still has `email`;
    "change" (`ChangeEmail`) moves the account to `email`, and only while it does not have it yet and its
    `session_generation` is still `generation` (any sign-out everywhere since the request cancels it).
    """

    user: User
    user_id: int
    email: str = field(max_length=320)
    purpose: Literal["register", "change"]
    generation: int = field(default=0, hidden=True, read_only=True)
    """The user's `session_generation` when the row was written."""
    token_hash: str = field(unique=True, hidden=True, max_length=64)
    expires_at: datetime
    used_at: datetime | None = None

    class Meta:
        global_model = True
        requires = ("auth",)


class ApiKey(Model):
    """A machine credential `bast_<prefix>_<secret>` bound to one role, and (with `organizations`) to one
    organization; without it the key and its role apply app-wide.

    Looked up by `prefix`; `secret_hash` is the sha256 hex of the full key.
    """

    name: str
    organization: "Organization" = field(requires="organizations")
    prefix: str = field(unique=True, max_length=16)
    secret_hash: str = field(hidden=True)
    role: str
    last_used_at: datetime | None = None

    class Meta:
        global_model = True
        requires = ("auth",)


register_stamp_target(User)  # the one class `created_by` and `updated_by` may reference (`bast.auth.stamps`)


class UserRole(Model):
    """A role a user holds app-wide (apps without `organizations`; with it, roles come from memberships)."""

    user: User
    user_id: int
    role: str = field(max_length=64)  # part of a unique key

    _bast_unique_together: ClassVar[tuple[tuple[str, ...], ...]] = (("user_id", "role"),)

    class Meta:
        global_model = True
        requires = ("auth",)
        excluded_by = ("organizations",)
