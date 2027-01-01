"""The built-in account flows every Bast app gets, as ordinary actions.

They run through the same pipeline as any other action (validation, policy, audit with secrets
redacted, events), so every door exposes them. Tokens and secrets appear only in responses (and
in mail); the database stores their sha256 hashes, and passwords only as argon2 hashes.

- Emails are stripped and lower-cased everywhere they come in.
- Login gives one message for an unknown email, a wrong password and an inactive or soft-deleted user, and always
  runs a password verification, so neither the answer nor its timing reveals which it was.
- Refresh tokens rotate: each use revokes the presented token and issues a new one. Presenting a token
  rotated in the current session generation again (and not yet expired) is treated as theft: the user is
  signed out everywhere. Any other revoked token (logged out, signed out, older generation) is a plain 401.
- Every refresh and access token carries the user's `session_generation` from when it was issued.
  Signing a user out everywhere (reuse detection, a password reset, a confirmed email verification link
  or address change: `bast.auth.verification`) increments it, with the user row
  locked: a refresh token or access token of an older generation is refused, including one issued
  while the sign-out ran. No clock is involved. Every live refresh token is also revoked, as cleanup.
- Tokens are only ever issued under the user row's lock, stamped with its current generation; Login
  first checks that the locked row still has the password hash it verified (a reset may have
  committed meanwhile).
- A password reset request always answers `{"ok": True}`; mail is sent only to an existing user, at the
  address stored for them (never the one typed in the request).
"""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from functools import cache
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Final, cast

from pydantic import AfterValidator, Field, StringConstraints
from pydantic_core import PydanticCustomError
from sqlalchemy import CursorResult, Select, delete, or_, select, update
from sqlalchemy.exc import IntegrityError

from bast.actions import Action, ActionSpec, ExtraInput, extra_of, override_of
from bast.database.dialect import for_update
from bast.database.session import end_unwritten_transaction
from bast.auth import lockout
from bast.auth.models import (
    EMAIL_LOWER_CHECK,
    ApiKey,
    PasswordReset,
    RefreshToken,
    User,
    UserRole,
    account_live,
    email_verified,
)
from bast.auth.email_policy import MAX_EMAIL_LENGTH, NOT_AN_EMAIL, check_async_rules, mailable, refusal, sync_refusal
from bast.auth.password_policy import PASSWORD_MAX_LENGTH, check_new_password
from bast.auth.passwords import hash_password, verify_password
from bast.auth.results import (
    ApiKeyOut,
    AssignRoleResult,
    AuthTokens,
    IssuedApiKey,
    OkResult,
    RegisterOrganizationResult,
    RegisterResult,
)
from bast.auth.tokens import (
    access_subject,
    hash_token,
    issue_access_token,
    new_api_key,
    new_opaque_token,
    new_session_id,
)
from bast._context import Actor, Context, child_context, system
from bast._missing_organization import refuse
from bast._redaction import SecretText
from bast._naming import slugify
from bast.hooks import get_hooks
from bast.errors import DatabaseRefusal, FieldError, InvalidInput, NotFound, PolicyDenied, Unauthenticated, logged
from bast.events import CREDENTIALS_CHANGED
from bast.models.base import Model
from bast.models.ids import key_of, model_ref, shown_id, shown_key
from bast.models.query import BIGINT_MAX
from bast.policies import check as check_policy
from bast.settings import get_settings

logger = logging.getLogger("bast.auth")

MIN_PASSWORD_LENGTH: Final = 12
"""The default policy's minimum (`MinimumLength(12)`); the installed policy (`Bast(password_policy=...)`) decides."""
PASSWORD_RESET_TTL: Final = timedelta(hours=1)

_AUTH_ACTOR: Final = system("auth")
_BAD_CREDENTIALS: Final = "Invalid email or password"
_BAD_REFRESH: Final = "Invalid or expired refresh token"
EMAIL_TAKEN: Final = "An account with this email already exists"
"""The answer when another account holds an address (Register, and confirming an address change)."""
REVOKE_BATCH: Final = 1000
"""Refresh tokens revoked per UPDATE, at most: SQL Server takes at most 2100 parameters a statement."""


def _normalise_email(value: str) -> str:
    """An address already on an account (Login, RequestPasswordReset), trimmed and lower-cased; ValueError unless it is
    one the mail module can send to (`bast.auth.email_policy.mailable`). Never the address policy, so an account
    saved under another policy keeps signing in and getting reset mail."""
    return mailable(value)


def _new_email(value: str) -> str:
    """A new address (`Email`: Register, InviteMember, ChangeEmail), trimmed and lower-cased; ValueError (the field's
    detail) with the first refusal of the policy's sync rules (`bast.auth.email_policy`; by default Bast's
    `DefaultAddress`), else unless the mail module can send to it. The async rules run in the action
    (`check_async_rules`), once every input has passed."""
    email = value.strip().lower()
    if len(email) > MAX_EMAIL_LENGTH:  # lower-casing can lengthen it (`İ` becomes two characters): whatever the policy
        raise refusal(NOT_AN_EMAIL)
    message = sync_refusal(email)
    if message is not None:
        raise refusal(message)
    return mailable(email)


Email = Annotated[str, Field(max_length=MAX_EMAIL_LENGTH), AfterValidator(_new_email)]
"""A new account address: the address policy's sync rules and the mail check (see `_new_email`)."""
NewPassword = Annotated[str, Field(min_length=1, max_length=PASSWORD_MAX_LENGTH), SecretText()]
"""A password being set: redacted from the audit log by its type (`bast._redaction.SecretText`), whatever the field is called.
Only the hard bounds (1 to 1024 characters) are here; the action checks the password policy (`check_new_password`)."""
Password = Annotated[str, Field(min_length=1, max_length=PASSWORD_MAX_LENGTH), SecretText()]
"""A password being checked: redacted from the audit log by its type, whatever the field is called."""


def refused_address(refusal: DatabaseRefusal) -> InvalidInput | None:
    """The answer to a save of a `User`'s email that the database refused with `ck_users_email_lower`, or None for
    any other refusal. The address was lower-cased by `_new_email`, so the check refuses it only where the
    database's `lower()` folds a character Python's left alone: the address is refused as one (a 422 on `email`, the
    message an address the mail rule refuses gets), not as taken, which would say an account holds it. A driver that
    does not name the constraint (`refusal.constraint` None: SQL Server) leaves it indistinguishable from the unique
    key. MySQL and MariaDB raise a broken CHECK constraint as an `OperationalError`, which never reaches this: their
    answer is `save`'s own."""
    if refusal.constraint != EMAIL_LOWER_CHECK:
        return None
    refused = InvalidInput(details={"email": FieldError(code="not_an_email", message="Must be an email address")})
    refused.database = refusal  # named, as `save` names it: never its values
    return refused


_ROLE_RE: Final = re.compile(r"[a-z][a-z0-9_-]{0,63}")


def _printable(value: str) -> str:
    if not value.isprintable():
        raise PydanticCustomError("not_printable", "Must not contain control characters or line breaks")
    return value


def _role(value: str) -> str:
    role = value.lower()
    if not _ROLE_RE.fullmatch(role):
        raise PydanticCustomError(
            "not_a_role_name", "Must be a role name: a letter, then letters, digits, '_' or '-' (at most 64)"
        )
    return role


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200), AfterValidator(_printable)]
Role = Annotated[str, Field(max_length=64), AfterValidator(_role)]
Token = Annotated[str, Field(min_length=1, max_length=512), SecretText()]
"""A token (an invitation's, a reset link's, a refresh token): redacted from the audit log by its type."""


# --- helpers -------------------------------------------------------------------------------------


def utcnow() -> datetime:
    return datetime.now(UTC)


@cache
def _dummy_hash() -> str:
    """A real argon2 hash to verify against when the email is unknown (equal timing)."""
    return hash_password("bast-dummy-password-for-timing")


async def hash_new_password(password: str) -> str:
    return await asyncio.to_thread(hash_password, password)


async def _verify(password: str, password_hash: str) -> bool:
    return await asyncio.to_thread(verify_password, password, password_hash)


verify_password_async = _verify  # for other features' actions (an invitation checks an existing account's password)


async def check_password(ctx: Context, user: User, password: str) -> bool:
    """Whether `password` is `user`'s, counted against the sign-in lockout (`LOGIN_LOCKOUT_ATTEMPTS`) as `Login`
    counts it: `LoginLocked` when the account's email is locked out (nothing checked), and a success forgets the
    count once `ctx` commits. For an app's own action that asks for the current password; the plain
    `verify_password` counts nothing."""
    keys = await lockout.counted(ctx, user.email)
    if not await _verify(password, user.password_hash):
        return False
    lockout.forget(ctx, keys)
    return True


def user_id_of(actor: Actor) -> int | None:
    """The id of the user `actor` is; None for any other actor (anonymous, an API key, an agent, the system)
    or a user id that is not a number."""
    if actor.type != "user" or actor.id is None or not actor.id.isdecimal():
        return None
    return int(actor.id)


def generation_of(user: User) -> int:
    """The user's session generation (NULL, a row from before the column: 0)."""
    return user.session_generation or 0


def session_cap(remember: bool) -> datetime | None:
    """When a sign-in starting now ends however its refresh token is rotated: `SESSION_MAX_AGE`, or with `remember`
    `REMEMBER_SESSION_MAX_AGE`, falling back to `SESSION_MAX_AGE` when unset (ticking remember never lifts a cap);
    None when neither applies."""
    settings = get_settings()
    seconds = (settings.remember_session_max_age if remember else None) or settings.session_max_age
    return None if seconds is None else utcnow() + timedelta(seconds=seconds)


async def _issue_tokens(
    user: User,
    *,
    session_id: str | None = None,
    credential: str | None = "password",
    session_expires_at: datetime | None = None,
) -> AuthTokens:
    """A new access token and a new stored refresh token for `user`, stamped with its current session
    generation, in the current context. `user` is locked (`locked_user`) or was created in this transaction.
    The refresh token expires after `REFRESH_TOKEN_TTL`, but never after `session_expires_at` (the sign-in's cap,
    carried by every rotation); `credential` is what signed the user in. `session_id` is the sign-in both belong to:
    the rotated token's for a refresh, None for a new sign-in (a new session id). Its access tokens end when it is
    logged out."""
    if session_id is None:
        session_id = new_session_id()
    generation = generation_of(user)
    plaintext, token_hash = new_opaque_token()
    expires_at = utcnow() + timedelta(seconds=get_settings().refresh_token_ttl)
    if session_expires_at is not None:
        expires_at = min(expires_at, session_expires_at)
    await RefreshToken(
        user_id=user.id,
        token_hash=token_hash,
        expires_at=expires_at,
        generation=generation,
        session_expires_at=session_expires_at,
        credential=credential,
        session_id=session_id,
    ).save()
    access = issue_access_token(access_subject(user), generation=generation, session=session_id)
    return {"access_token": access, "refresh_token": plaintext, "token_type": "bearer"}


def locked_lookup(model: type[Model], row_id: int, token_hash: str) -> Select[Any]:
    """The statement that reads the row of `model` with this primary key, if it still has this token hash,
    locks it until the action ends, and refreshes any copy of it the session already holds."""
    table = model.__table__
    statement = select(model).where(table.c.id == row_id, table.c.token_hash == token_hash)
    return for_update(statement, table).execution_options(populate_existing=True)


async def locked_by_hash[M: Model](ctx: Context, model: type[M], token_hash: str) -> M | None:
    """The row of `model` with this token hash, locked for update until the action ends.

    The hash finds the id without a lock; the row is then locked by primary key. A locking read through
    the unique `token_hash` index takes a next-key lock on MariaDB (the record and the gap before it):
    the winner of a concurrent refresh then inserts its new token into that gap while the loser is
    queued for the same lock, and InnoDB reports a deadlock (1213). A primary-key lock covers the row
    alone, and new rows are appended after it.

    The locking read returns the latest committed row (a row deleted or re-hashed since the lookup is
    missing), replacing any older copy the session holds. Only it is current: on MySQL and MariaDB
    (REPEATABLE READ) the transaction's snapshot starts at the unlocked lookup, so a later plain read in
    the same action sees the database as it was then. Read anything that must be current after the lock
    with a lock too, or re-read it with `populate_existing`."""
    row_id = await token_row_id(ctx, model, token_hash)
    if row_id is None:
        return None
    result = await ctx.session.execute(locked_lookup(model, row_id, token_hash))
    return result.scalars().first()


async def token_row_id(ctx: Context, model: type[Model], token_hash: str) -> int | None:
    """The id of the row of `model` with this token hash, read without a lock (step one of `locked_by_hash`)."""
    table = model.__table__
    found = await ctx.session.execute(select(table.c.id).where(table.c.token_hash == token_hash))
    return found.scalar_one_or_none()


async def _revoke_refresh_tokens(ctx: Context, user_id: int) -> None:
    """Revoke every live refresh token of `user_id` (unrevoked and not yet expired).

    The live ids are read first and the update goes by id: an `UPDATE ... WHERE user_id = ...` makes
    InnoDB (MySQL, MariaDB) lock every row it scans, including already-revoked ones. The ids go in
    batches of at most REVOKE_BATCH a statement (SQL Server takes at most 2100 parameters). A revoked
    row is never in `ids`, nor an expired one (it can no longer refresh).

    A token issued concurrently can be missed (it was not live when the ids were read; on MySQL and
    MariaDB a snapshot can be older still): this is cleanup. What refuses such a token is the session
    generation (`_sign_out_everywhere`). The ids are read in order, so two revocations lock rows in the
    same order."""
    table = RefreshToken.__table__
    now = utcnow()
    live = (
        select(table.c.id)
        .where(table.c.user_id == user_id, table.c.revoked_at.is_(None), table.c.expires_at > now)
        .order_by(table.c.id)
    )
    ids = (await ctx.session.execute(live)).scalars().all()
    for start in range(0, len(ids), REVOKE_BATCH):
        batch = ids[start : start + REVOKE_BATCH]
        await ctx.session.execute(
            update(table)
            .where(table.c.id.in_(batch), table.c.revoked_at.is_(None))
            .values(revoked_at=now, revoked_reason="sign_out")
        )


async def locked_user(ctx: Context, user_id: int) -> User | None:
    """The user, read current and locked for update until the action ends (replacing any copy the session holds).

    Every path that signs a user out or checks their marker locks the user row last, after any token row it
    locks: Refresh (presented token, then user), reuse detection (the tokens it revokes, then user),
    ResetPassword (its reset row, the user's other reset rows by id, the refresh tokens, then user), ConfirmEmail
    (its verification row, for a change the user's reset rows, the refresh tokens, then user), AcceptInvitation
    for an existing account (its organization and invitation rows, then user); Login: the user alone. The user row is never
    locked before a token row, so no two of them wait on each other through it. Approving an MCP client and exchanging
    its code (`bast.oauth`) lock the user first, then the request, then the person's connections and their OAuth tokens:
    no path above takes one of those rows and then the user. Three deadlocks remain possible,
    and are accepted (the database detects them, one request fails, and the data stays consistent): two links
    of one account confirmed at once; a confirmed address change racing a password reset while the account
    has several unused reset links (see `bast.auth.verification`); and a soft delete of the user racing a refresh,
    reset or verification of the same account. The soft delete is the one path that takes the order the other way
    round: its flip (an UPDATE of the user row) locks the row, then its hook (`revoke_deleted_account`) locks the
    token rows. On MySQL, MariaDB and SQL Server the database rolls back the deadlock victim's whole transaction,
    not just the hook's savepoint, so a soft delete that loses fails its context, whose session then refuses any
    further use (catching the error inside the context does not save it). Every token is issued under this lock, and
    every sign-out increments the generation under it, so a token always carries the generation that was
    current when it was issued.

    On PostgreSQL the lock is FOR NO KEY UPDATE: it does not block a concurrent insert of a row that
    references the user (a foreign key takes FOR KEY SHARE), as FOR UPDATE would."""
    table = User.__table__
    statement = for_update(select(User).where(table.c.id == user_id), table, key_share=True)
    statement = statement.execution_options(populate_existing=True)
    return (await ctx.session.execute(statement)).scalars().first()


async def locked_user_first(ctx: Context, user_id: int) -> bool:
    """Lock the user's row as `locked_user` does, in a new transaction, so that the plain reads after it see what the
    wait was for (MySQL, MariaDB). Whether that was possible: where something, the app's own code say, already wrote in
    the action's transaction, it stays open, and only locking reads are current."""
    # None open yet (GraphQL begins one with the action's first statement): the lock's is new.
    begun = not ctx.session.in_transaction() or await end_unwritten_transaction(ctx)
    await locked_user(ctx, user_id)
    return begun


async def _sign_out_everywhere(
    ctx: Context, user_id: int, *, password_hash: str | None = None, expected_generation: int | None = None
) -> bool:
    """Revoke every live refresh token of `user_id` (cleanup), then lock the user row and increment its
    `session_generation` (with `password_hash`, if given): one UPDATE of the user by primary key, in the
    current transaction. False when the user is gone.

    With `expected_generation` (reuse detection: the generation its check saw), the increment is a
    compare-and-set: it happens only if the generation is still that one, so reuse-eligible tokens replayed
    at once sign the user out once, not once each. The tokens are revoked either way. It sets no password:
    passing both is refused."""
    if password_hash is not None and expected_generation is not None:
        raise ValueError("_sign_out_everywhere takes password_hash or expected_generation, not both")
    await _revoke_refresh_tokens(ctx, user_id)
    user = await locked_user(ctx, user_id)
    if user is None:
        return False
    # Open realtime connections of this user are re-checked (and closed) once this commits.
    ctx.emit(CREDENTIALS_CHANGED, {"actor_type": "user", "actor_id": str(user_id)})
    if expected_generation is not None:
        table = User.__table__
        current = table.c.session_generation
        still_seen = current == expected_generation
        if expected_generation == 0:
            still_seen = or_(current.is_(None), still_seen)  # NULL counts as 0 (`generation_of`)
        await ctx.session.execute(
            update(table)
            .where(table.c.id == user_id, still_seen)
            .values(session_generation=expected_generation + 1)
        )
        return True
    if password_hash is not None:
        user.password_hash = password_hash
    user.session_generation = generation_of(user) + 1
    await user.save()
    return True


async def revoke_deleted_account(ctx: Context, user_id: int) -> None:
    """Revoke every credential of `user_id`, whose row this transaction has just flagged soft-deleted or live again
    (the `User._bast_soft_deleted` and `User._bast_restored` hooks): its unused password reset tokens and email
    verification links are spent, its personal MCP tokens and OAuth connections deleted (with `mcp`, `oauth`), the invitations it sent that nobody
    accepted deleted, in every organization (with `organizations`), then it is signed out everywhere
    (`_sign_out_everywhere`: every live refresh token revoked, `session_generation` moved on, so every access token
    and every browser session of either store ends at its next use, and `CREDENTIALS_CHANGED`, which closes its
    realtime connections once this commits).

    Idempotent: the restore runs it again, so a user flagged deleted without the hook (raw SQL, or an attribute
    committed without `save()`) comes back with none of them working, and signs in again with its password. Runs
    inside the hook's savepoint, so a failure here takes back the flip with everything above. The user row is
    already locked by the flip (its UPDATE), so here, unlike every other path, the token rows are locked after it: a
    concurrent refresh or reset of the same account may deadlock with it, which the database detects (one of the two
    fails, nothing is half done; see `locked_user`).

    - `CREDENTIALS_CHANGED` is emitted here, inside the savepoint, and goes or stays with it: when the hook fails
      after it and the caller catches the error, the flip, every write and the event are all taken back.
    - A flag set by raw SQL runs no hook, so nothing is revoked until the restore, but the account checks refuse it
      at the next use.
      One difference from an inactive account follows: `ResetPassword` looks the user up through the scoped query,
      which hides a soft-deleted user, so a reset token the user already holds is refused ("Invalid or expired reset
      token"), whereas an inactive user can still complete one (the reset does not check `is_active`)."""
    now = utcnow()
    await _spend_unused_resets(ctx, user_id, now)
    from bast.auth.verification import spend_unused_links  # verification imports this module

    await spend_unused_links(ctx, user_id, now)
    if "mcp" in get_hooks().features:
        from bast.mcp.tokens import delete_user_tokens  # only apps with the `mcp` feature have the table

        await delete_user_tokens(ctx, user_id)
    if "oauth" in get_hooks().features:
        from bast.oauth.accounts import delete_user_connections  # only apps with the `oauth` feature have the tables

        await delete_user_connections(ctx, user_id)
    if "organizations" in get_hooks().features:
        from bast.organizations.actions import cancel_sent_invitations_everywhere  # organizations imports this module

        await cancel_sent_invitations_everywhere(ctx, user_id)
    await _sign_out_everywhere(ctx, user_id)


def require_organization(ctx: Context) -> int:
    if ctx.organization_id is None:
        refuse(ctx)
        header = get_settings().organization_header
        raise PolicyDenied(f"This action needs an organization: send the {header} header")
    return ctx.organization_id


GRANT_POLICY: Final = "roles.grant"
"""Which roles a caller may hand out; its default is `bast.auth.policies.may_grant`."""


def role_name(role: str) -> str:
    """`role` as the `Role` input would take it (lower case), for a role that comes from app code; `InvalidInput` on
    `role` for one that is no role name."""
    try:
        return _role(role)
    except PydanticCustomError as refused:
        message = refused.message()
    raise InvalidInput(message, details={"role": FieldError(code="not_a_role_name", message=message)})


async def check_grantable(ctx: Context, role: str) -> None:
    """Refuse (`PolicyDenied`) a role the caller may not hand out: "owner" unless they are an owner, whatever the
    app's policies say, then whatever the policy "roles.grant" refuses (`bast.auth.policies.may_grant` by default).

    Roles are plain names (lower case, see `Role`), so the wildcard "*" can never be granted."""
    if role == "owner" and not ctx.actor.has_role("owner"):
        raise PolicyDenied("Only an owner can grant the owner role")
    await check_policy(GRANT_POLICY, ctx.actor, role)


async def _unique_slug(name: str) -> str:
    from bast.organizations.models import Organization

    base = slugify(name)
    candidate, n = base, 1
    while await Organization.with_deleted().where(slug=candidate).first() is not None:  # a soft-deleted one's too
        n += 1
        candidate = f"{base}-{n}"
    return candidate


# --- registration, login, refresh, logout --------------------------------------------------------


async def _create_user(
    email: str, password: str, name: str, before_save: Callable[[User], Awaitable[None]] | None = None
) -> User:
    """A new account, stored unverified when `EMAIL_VERIFICATION` is on (`_registered` then mails the link). The
    password policy runs first, against the inputs: it needs no database. `before_save` (an override's
    `new_account` hook) gets the unsaved account after Bast's checks, just before it is saved. The address policy's
    async rules run before all of them (`bast.auth.email_policy`; none by default)."""
    await check_async_rules(email)
    await check_new_password(password, User(email=email, name=name))
    if await email_holder(email) is not None:  # a soft-deleted user's address stays taken
        raise InvalidInput(EMAIL_TAKEN, details={"email": FieldError(code="already_registered", message="Already registered")})
    user = User(email=email, password_hash=await hash_new_password(password), name=name)
    if get_settings().email_verification != "off":
        user.email_verified = False
    if before_save is not None:
        await before_save(user)
    # A registration racing this one for the address passes the check too, and the unique `users.email` refuses
    # the loser's insert: its only unique column, so an IntegrityError here is that one (same answer as the check),
    # or `ck_users_email_lower` (`refused_address`), told apart where the driver names the constraint.
    taken: DatabaseRefusal | None = None
    try:
        await user.save()
    except InvalidInput as error:
        if error.database is None or error.database.error != IntegrityError.__name__:
            raise
        taken = error.database
    if taken is not None:  # raised outside the `except`: chained to nothing (the refused row's values)
        not_an_address = refused_address(taken)
        if not_an_address is not None:
            raise not_an_address
        refused = InvalidInput(EMAIL_TAKEN, details={"email": FieldError(code="already_registered", message="Already registered")})
        refused.database = taken  # still named, as `save` names it: never its values
        raise refused
    return user


async def _registered(user: User) -> RegisterResult:
    """What registering `user` answers: tokens, after mailing a verification link unless verification is
    off; under `required`, no tokens (`{"ok": True, "verification": "sent"}`). A link that cannot be handed
    over fails the registration."""
    mode = get_settings().email_verification
    if mode != "off":
        from bast.auth.verification import start_verification

        await start_verification(user, user.email)
    if mode == "required":
        return {"ok": True, "verification": "sent"}
    return {**await _issue_tokens(user, session_expires_at=session_cap(False))}


def _register_hooks[A: Action](action: A) -> A | None:
    """`action` when it is an app's override of a register built-in, whose hooks then run; None for the built-in."""
    return action if override_of(type(action)) is not None else None


def _new_account_hook(
    flow: "Register | RegisterWithoutOrganizations | None", ctx: Context, extra: ExtraInput
) -> Callable[[User], Awaitable[None]] | None:
    """The override's `new_account` hook as `_create_user` calls it; None for the built-in."""
    if flow is None:
        return None
    hooked = flow

    async def before_save(user: User) -> None:
        await hooked.new_account(ctx, user, extra)

    return before_save


async def _run_created(
    flow: "Register",
    ctx: Context,
    user: User,
    organization: "Organization",
    membership: "Membership",
    extra: ExtraInput,
) -> None:
    """The `created` hook in a child context of the new organization, acting as its owner. The action's audit entry
    then records that organization."""
    owner = Actor(type="user", id=str(user.id), roles=frozenset({membership.role}))
    ctx.audit_organization_id = organization.id
    async with child_context(ctx, actor=owner, organization_id=organization.id) as scoped:
        await flow.created(scoped, user, organization, membership, extra)


class Register(Action):
    """Create an account and a new organization owned by it; returns access and refresh tokens.

    With `EMAIL_VERIFICATION` on, the account is stored unverified and mailed a verification link; under
    `required` the answer is `{"ok": true, "verification": "sent", "organization_id": ...}`, with no tokens.

    An email that is already registered is refused, which reveals that the account exists
    (accepted for now; the `rate_limits` feature limits registration per address).
    """

    __bast_switch__ = "register"
    __bast_hooks__: ClassVar[tuple[str, ...]] = ("new_account", "created")

    policy = "public"
    requires = ("auth", "organizations")
    path = "/auth/register"

    async def new_account(self, ctx: Context, user: User, extra: ExtraInput) -> None:
        """Hook: after Bast's checks (the password policy, the address not taken), before the account is saved:
        `user` is unsaved (`user.id` is None), so set its extension fields here, or raise to refuse. `ctx` is the
        public action's, in no organization."""

    async def created(
        self,
        scoped: Context | None,
        user: User,
        organization: "Organization | None",
        membership: "Membership | None",
        extra: ExtraInput,
    ) -> None:
        """Hook: after Bast wrote the account (and, for `Register`, the organization and its owner membership),
        before the verification mail is queued and the tokens are issued. `scoped` is a context in the new
        organization, acting as `user` with the owner role and sharing the action's transaction: write the app's
        tenant rows through it. For `RegisterWithoutOrganizations`, `scoped`, `organization` and `membership` are
        None."""

    async def handle(
        self, ctx: Context, email: Email, password: NewPassword, name: Name, organization_name: Name
    ) -> RegisterOrganizationResult:
        from bast.organizations.models import Membership, Organization

        flow = _register_hooks(self)
        extra = extra_of(self)
        user = await _create_user(email, password, name, _new_account_hook(flow, ctx, extra))
        organization = Organization(name=organization_name, slug=await _unique_slug(organization_name))
        await organization.save()
        membership = Membership(user_id=user.id, organization_id=organization.id, role="owner")
        await membership.save()
        if flow is not None:
            await _run_created(flow, ctx, user, organization, membership, extra)
        return {**await _registered(user), "organization_id": shown_id(organization)}


class RegisterWithoutOrganizations(Action):
    """Create an account with no roles (an owner grants them with `AssignRole`); returns access and
    refresh tokens. The `register` of apps without the `organizations` feature (same path and field).

    With `EMAIL_VERIFICATION` on, the account is stored unverified and mailed a verification link; under
    `required` the answer is `{"ok": true, "verification": "sent"}`, with no tokens.

    An email that is already registered is refused, as for `Register`.
    """

    __bast_switch__ = "register"
    __bast_hooks__: ClassVar[tuple[str, ...]] = ("new_account", "created")

    policy = "public"
    requires = ("auth",)
    excluded_by = ("organizations",)
    path = "/auth/register"
    graphql_name = "register"

    # The same hooks as Register's (`scoped`, `organization` and `membership` are None here: no organization).
    new_account = Register.new_account
    created = Register.created

    async def handle(self, ctx: Context, email: Email, password: NewPassword, name: Name) -> RegisterResult:
        flow = _register_hooks(self)
        extra = extra_of(self)
        user = await _create_user(email, password, name, _new_account_hook(flow, ctx, extra))
        if flow is not None:
            await flow.created(None, user, None, None, extra)
        return await _registered(user)


class LoginCredential(str):
    """What signed a user in: `LoginCredential.PASSWORD` (the account's password), or an app's own, named by a short
    lower-case word (`LoginCredential("access_code")`), which a `Login` override's `credentials` hook returns."""

    __slots__ = ()

    PASSWORD: "ClassVar[LoginCredential]"

    def __new__(cls, value: str) -> "LoginCredential":
        if not _CREDENTIAL_RE.fullmatch(value):
            raise ValueError(f"A credential is a lower-case word of at most 32 letters, digits or '_', got {value!r}")
        return super().__new__(cls, value)


_CREDENTIAL_RE: Final = re.compile(r"[a-z][a-z0-9_]{0,31}")
LoginCredential.PASSWORD = LoginCredential("password")


class Login(Action):
    """Sign in with email and password; returns access and refresh tokens."""

    __bast_switch__ = "login"
    __bast_hooks__: ClassVar[tuple[str, ...]] = ("credentials", "confirm", "admit")

    policy = "public"
    requires = ("auth",)
    path = "/auth/login"

    async def credentials(self, ctx: Context, user: User, password: str, password_ok: bool) -> LoginCredential | None:
        """Hook: which credential `password` is for `user` (an existing, active account), after Bast's one argon2
        verify against the account's hash (`password_ok`). Return None for no match. Only cheap, constant-time
        checks belong here (`hmac.compare_digest` against a stored sha256): a slow one makes the answer's timing
        tell this account from an unknown address. Not locked. An exception is logged and answered as a wrong
        password."""
        return LoginCredential.PASSWORD if password_ok else None

    async def confirm(self, ctx: Context, user: User, credential: LoginCredential) -> bool:
        """Hook: whether `credential` still holds on the locked user row. For `LoginCredential.PASSWORD` Bast also checks
        the hash is the one it verified (a reset may have committed meanwhile), whatever this returns. False, or an
        exception, is the one invalid-credentials answer."""
        return credential == LoginCredential.PASSWORD

    async def admit(self, ctx: Context, user: User, credential: LoginCredential) -> None:
        """Hook: after the credential is confirmed, with the user row locked, and after Bast's own rule
        (`EMAIL_VERIFICATION=required`): raise a refusal of the app's own to keep the user out. Its answer may differ
        from the invalid-credentials one: it follows a correct credential."""

    async def handle(
        self, ctx: Context, email: Annotated[str, Field(max_length=320)], password: Password, remember: bool = False
    ) -> AuthTokens:
        # The hooks run only for an app's override (`override=True`); the built-in itself runs none.
        flow = self if override_of(type(self)) is not None else None
        user, credential = await _signed_in(ctx, email, password, flow)
        return await _issue_tokens(user, credential=credential, session_expires_at=session_cap(remember))


def login_flow(spec: "ActionSpec | None") -> "Login | None":
    """An instance of `spec`'s class when it is the app's served `Login` override, whose hooks the cookie sign-in
    runs too; None for no spec (the app serves none: no override, or the login switch off)."""
    if spec is None or spec.overrides is None or spec.overrides.action_cls is not Login:
        return None
    return cast(Login, spec.action_cls())


async def signed_in_user(ctx: Context, email: str, password: str, flow: "Login | None" = None) -> User:
    """The account `email` and `password` sign in to, locked (`locked_user`) for the rest of the action: what
    `Login` and the cookie sign-in (`bast.views`) both check, with the same answers, through `flow`'s hooks (the
    app's served `Login` override, `login_flow`) when there is one (`_signed_in`)."""
    user, _ = await _signed_in(ctx, email, password, flow)
    return user


async def _signed_in(ctx: Context, email: str, password: str, flow: "Login | None") -> tuple[User, LoginCredential]:
    """The account `email` and `password` sign in to, locked for the rest of the action, and the credential that
    signed it in; with `flow` (an override),
    through its hooks.

    Exactly one argon2 verify, whatever happens: against the account's hash, or a dummy one for an unknown or
    inactive account (equal timing). `Unauthenticated` ("Invalid email or password") for an unknown email, an
    inactive account, no credential (`credentials`), a credential not confirmed on the locked row (`confirm`), and
    an exception or a wrongly typed answer from either hook, alike. `LoginCredential.PASSWORD` holds only when the
    password verified and the locked row still has that hash (a reset may have committed during the slow verify),
    whatever the hooks say. Only then: `PolicyDenied` ("Email address not verified") under
    `EMAIL_VERIFICATION=required`, and the `admit` hook's own refusals."""
    # Counted before anything is looked up, for an unknown address too: a locked one is refused here.
    keys = await lockout.counted(ctx, email)
    # Any string: an account saved before the mailability rule (`Email`) must still sign in, and an
    # unknown or odd-shaped address gets the answer a wrong password does.
    user = await User.where(email=email.strip().lower()).first()
    usable = user is not None and account_live(user)
    # Verify even for an unknown or inactive account, so the response time does not tell which it was.
    verified_hash = user.password_hash if user is not None and usable else _dummy_hash()
    password_ok = await _verify(password, verified_hash)
    if user is None or not usable:
        raise Unauthenticated(_BAD_CREDENTIALS)
    if flow is None:
        credential = LoginCredential.PASSWORD if password_ok else None
    else:
        credential = await _hook_credential(flow, ctx, user, password, password_ok)
    if credential is None or (credential == LoginCredential.PASSWORD and not password_ok):
        raise Unauthenticated(_BAD_CREDENTIALS)
    # Issue under the user lock, and only if the row still has the hash just verified: a password reset
    # that committed during the (slow) verification means this password is no longer the account's.
    locked = await locked_user(ctx, user.id)
    if locked is None or not account_live(locked):
        raise Unauthenticated(_BAD_CREDENTIALS)
    if credential == LoginCredential.PASSWORD and locked.password_hash != verified_hash:
        raise Unauthenticated(_BAD_CREDENTIALS)
    if flow is not None and not await _hook_confirmed(flow, ctx, locked, credential):
        raise Unauthenticated(_BAD_CREDENTIALS)
    # Only after the credential held, so a wrong one never learns the account is unverified.
    if get_settings().email_verification == "required" and not email_verified(locked):
        raise PolicyDenied("Email address not verified")
    if flow is not None:
        await flow.admit(ctx, locked, credential)
    lockout.forget(ctx, keys)
    return locked, credential


async def _hook_credential(flow: Login, ctx: Context, user: User, password: str, password_ok: bool) -> "LoginCredential | None":
    """The override's `credentials` answer; None (no match) for an exception or an answer that is not a
    `LoginCredential` or None, which is logged (by type only, the exception's too: either may hold a secret)."""
    try:
        found = cast(object, await flow.credentials(ctx, user, password, password_ok))  # an app may return anything
    except Exception as error:
        # By type only, with no traceback: the message may hold the password (`int(password)`'s ValueError does).
        logger.error(
            "%s.credentials raised %s: answered as invalid credentials", type(flow).__qualname__, type(error).__name__,
            extra=logged(error),
        )
        return None
    if found is None or isinstance(found, LoginCredential):
        return found
    logger.error(
        "%s.credentials returned a %s, not a LoginCredential or None: answered as invalid credentials",
        type(flow).__qualname__,
        type(found).__name__,
    )
    return None


async def _hook_confirmed(flow: Login, ctx: Context, user: User, credential: LoginCredential) -> bool:
    """The override's `confirm` answer; False for an exception or an answer that is not True or False (logged by
    type only)."""
    try:
        confirmed = cast(object, await flow.confirm(ctx, user, credential))  # an app may return anything
    except Exception as error:
        # By type only, with no traceback: the message may hold the password (`int(password)`'s ValueError does).
        logger.error(
            "%s.confirm raised %s: answered as invalid credentials", type(flow).__qualname__, type(error).__name__,
            extra=logged(error),
        )
        return False
    if confirmed is True or confirmed is False:
        return confirmed
    logger.error(
        "%s.confirm returned a %s, not True or False: answered as invalid credentials",
        type(flow).__qualname__,
        type(confirmed).__name__,
    )
    return False


async def _is_reuse(ctx: Context, token: RefreshToken) -> bool:
    """Whether a revoked refresh token presented again is reuse: revoked by rotation, not yet expired, and of
    the user's current session generation (read under the user lock). A token revoked by a logout or a
    sign-out, an older generation's, or an expired one is not: refusing it plainly means a replay cannot
    sign the user out again, and a client refreshing a token it logged out ends no other session.
    A token with no reason was revoked before the upgrade that records one, and counts as rotated: that
    fails safe, costing at most one extra sign-out per user."""
    if token.revoked_reason not in ("rotated", None) or token.expires_at <= utcnow():
        return False
    user = await locked_user(ctx, token.user_id)
    return user is not None and (token.generation or 0) == generation_of(user)


class Refresh(Action):
    """Exchange a refresh token for new access and refresh tokens (the old refresh token stops working)."""

    __bast_switch__ = "refresh"

    policy = "public"
    requires = ("auth",)
    path = "/auth/refresh"

    async def handle(self, ctx: Context, refresh_token: Token) -> AuthTokens:
        token = await locked_by_hash(ctx, RefreshToken, hash_token(refresh_token))
        if token is None:
            raise Unauthenticated(_BAD_REFRESH)
        if token.revoked_at is not None and not await _is_reuse(ctx, token):
            # Revoked by a logout or a sign-out, from an older session generation, or expired: nothing
            # was stolen from the current session, so a plain refusal (no sign-out a replay could repeat).
            raise Unauthenticated(_BAD_REFRESH)
        if token.revoked_at is not None:
            # A token rotated in the current generation presented again: someone else rotated it. Assume it
            # was stolen and sign the user out everywhere.
            # The refusal carries the sign-out: the pipeline runs it once this action's transaction
            # has rolled back (so it survives the refusal, and the token's row lock is released), in a
            # transaction of its own (on a REST request, on the request's own connection).
            # `_is_reuse` held: the token's generation was the user's current one, under the user lock.
            user_id, seen_generation = token.user_id, token.generation or 0

            async def revoke_family(own: Context) -> None:
                await _sign_out_everywhere(own, user_id, expected_generation=seen_generation)

            raise Unauthenticated(_BAD_REFRESH).after_rollback(
                revoke_family, actor=_AUTH_ACTOR, label="auth.revoke_refresh_tokens"
            )
        now = utcnow()
        if token.expires_at <= now or (token.session_expires_at is not None and token.session_expires_at <= now):
            raise Unauthenticated(_BAD_REFRESH)
        # Locked, so the generation is current (MySQL and MariaDB would otherwise read their snapshot) and a
        # sign-out running now either finished first or waits for this rotation to commit.
        user = await locked_user(ctx, token.user_id)
        if user is None or not account_live(user):
            raise Unauthenticated(_BAD_REFRESH)
        if (token.generation or 0) != generation_of(user):
            raise Unauthenticated(_BAD_REFRESH)  # issued before the user was signed out everywhere
        if get_settings().email_verification == "required" and not email_verified(user):
            raise Unauthenticated(_BAD_REFRESH)  # switched to `required` after this session began
        table = RefreshToken.__table__
        result = await ctx.session.execute(
            update(table)
            .where(table.c.id == token.id, table.c.revoked_at.is_(None))
            .values(revoked_at=now, revoked_reason="rotated")
        )
        # The row lock makes a concurrent rotation wait and take the reuse path on databases with row
        # locks; this guard covers those without (SQLite), where the loser simply fails.
        if cast(CursorResult[Any], result).rowcount != 1:
            raise Unauthenticated(_BAD_REFRESH)
        # The sign-in's session, cap and credential carry over: a rotated token never outlives the sign-in, and a
        # logout of it ends its access tokens. A token from before session ids starts one here.
        return await _issue_tokens(
            user,
            session_id=token.session_id or new_session_id(),
            credential=token.credential,
            session_expires_at=token.session_expires_at,
        )


class Logout(Action):
    """End one sign-in: revoke its refresh token, which ends its access tokens at once (their `sid` session has no
    unrevoked refresh token left; the user's other sessions go on). Always succeeds, whether or not the token was
    valid. Only when it revoked a live token, the user's open realtime connections are re-checked once it commits
    (`CREDENTIALS_CHANGED`), so this session's close and the others stay."""

    __bast_switch__ = "logout"

    policy = "public"
    requires = ("auth",)
    path = "/auth/logout"

    async def handle(self, ctx: Context, refresh_token: Token) -> OkResult:
        # Found by hash without a lock, then updated by primary key, as `locked_by_hash` does: an UPDATE
        # through the unique `token_hash` index takes a next-key lock on MariaDB, and a refresh rotating
        # this token deadlocks on it when its new token's hash sorts just before this one.
        table = RefreshToken.__table__
        found = (
            await ctx.session.execute(
                select(table.c.id, table.c.user_id).where(table.c.token_hash == hash_token(refresh_token))
            )
        ).first()
        if found is not None:
            result = await ctx.session.execute(
                update(table)
                .where(table.c.id == found.id, table.c.revoked_at.is_(None))
                .values(revoked_at=utcnow(), revoked_reason="logout")
            )
            if cast(CursorResult[Any], result).rowcount == 1:
                ctx.emit(CREDENTIALS_CHANGED, {"actor_type": "user", "actor_id": str(found.user_id)})
        return {"ok": True}


# --- password reset ------------------------------------------------------------------------------


async def user_by_email(email: str) -> User | None:
    """The user whose stored address equals `email` (exactly, on every database: see `bast.models.fields`)."""
    return await User.where(email=email).first()


async def email_holder(email: str) -> User | None:
    """The account holding the address `email`, a soft-deleted one included: its address stays taken (the unique
    `users.email`) until `force_delete()` removes the row, so whatever checks that an address is free asks this."""
    return await User.with_deleted().where(email=email).first()


class RequestPasswordReset(Action):
    """Email a password reset token (valid for one hour) if an account exists. Always answers ok."""

    __bast_switch__ = "request_password_reset"

    policy = "public"
    requires = ("auth", "mail")
    path = "/auth/password-reset/request"

    async def handle(self, ctx: Context, email: Annotated[str, Field(max_length=320)]) -> OkResult:
        # Always the same answer: an address of any shape, known or not, and a mail that cannot be sent.
        try:
            email = _normalise_email(email)
        except ValueError:
            return {"ok": True}
        user = await user_by_email(email)
        if user is None or not account_live(user):
            return {"ok": True}
        plaintext, token_hash = new_opaque_token()
        await PasswordReset(user_id=user.id, token_hash=token_hash, expires_at=utcnow() + PASSWORD_RESET_TTL).save()
        body = (
            "Someone asked to reset the password of your account. If it was you, use this reset\n"
            f"token: {plaintext}\n\nIt expires in one hour. If it was not you, ignore this email."
        )
        from bast.mail import send  # only apps with the `mail` feature serve this action

        try:
            # The stored address, never the typed one: the lookup's equality is the database's to decide.
            await send(user.email, "Reset your password", body)
        except Exception as error:  # never told to the caller: it would say the account exists
            logger.error("Could not queue the password reset mail: %s", type(error).__name__, extra=logged(error))
        return {"ok": True}


async def _spend_unused_resets(ctx: Context, user_id: int, now: datetime) -> None:
    """Mark the user's unused password reset rows used at `now`.

    The ids are read first and the update goes by primary key, as `_revoke_refresh_tokens` does: an UPDATE
    through the `user_id` index makes InnoDB (MySQL, MariaDB, REPEATABLE READ) lock every row it scans and the
    gap after them, where a new reset row of the same user goes. A concurrent `RequestPasswordReset` holds a
    shared lock on the user row (its foreign key check) while it waits on that gap, and `ResetPassword` then
    waits on it for the user row: a deadlock (1213). Locked by primary key, no gap is held: the insert goes
    through, and the reset waits for it to commit. A reset row inserted after the ids were read stays unused
    (it was requested after this reset). The ids are read in order, at most REVOKE_BATCH a statement (SQL Server
    takes at most 2100 parameters)."""
    table = PasswordReset.__table__
    unused = select(table.c.id).where(table.c.user_id == user_id, table.c.used_at.is_(None)).order_by(table.c.id)
    ids = (await ctx.session.execute(unused)).scalars().all()
    for start in range(0, len(ids), REVOKE_BATCH):
        batch = ids[start : start + REVOKE_BATCH]
        await ctx.session.execute(
            update(table).where(table.c.id.in_(batch), table.c.used_at.is_(None)).values(used_at=now)
        )


class ResetPassword(Action):
    """Set a new password with a reset token; signs the account out of every session."""

    __bast_switch__ = "reset_password"

    policy = "public"
    requires = ("auth", "mail")
    path = "/auth/password-reset/confirm"

    async def handle(self, ctx: Context, token: Token, password: NewPassword) -> OkResult:
        reset = await locked_by_hash(ctx, PasswordReset, hash_token(token))
        now = utcnow()
        user = None if reset is None else await User.find(reset.user_id)
        if reset is None or reset.used_at is not None or reset.expires_at <= now or user is None:
            raise InvalidInput("Invalid or expired reset token", details={"token": FieldError(code="invalid_or_expired", message="Invalid or expired")})
        await check_new_password(password, user)  # before the token is spent: a refused password leaves it usable
        password_hash = await hash_new_password(password)
        await _spend_unused_resets(ctx, user.id, now)
        # The new password and the session marker in one UPDATE, once the user row is locked: a token
        # rotated while the password was hashed is refused, even where the revocation misses it.
        if not await _sign_out_everywhere(ctx, user.id, password_hash=password_hash):
            raise InvalidInput("Invalid or expired reset token", details={"token": FieldError(code="invalid_or_expired", message="Invalid or expired")})
        lockout.unlock(ctx, user.email)  # once this commits: the new password signs in at once
        return {"ok": True}


WRONG_PASSWORD: Final = "The current password is wrong"


def _signed_in_user_id(ctx: Context) -> int:
    """The calling user's id; `PolicyDenied` for any other caller (an API key has no password or sessions)."""
    user_id = user_id_of(ctx.actor)
    if user_id is None:
        raise PolicyDenied("Only a signed-in user can do this")
    return user_id


class ChangePassword(Action):
    """Change your own password, giving the current one; signs the account out of every session.

    Every refresh token, access token and browser session of the account ends, this caller's included: an API
    client signs in again with the new password (the cookie sign-in starts a new session for the browser that made
    the change). A wrong current password is refused as invalid input, not as a failed sign-in."""

    __bast_switch__ = "change_password"

    policy = "authenticated"
    requires = ("auth",)
    path = "/auth/change-password"

    async def handle(self, ctx: Context, current_password: Password, new_password: NewPassword) -> OkResult:
        user_id = _signed_in_user_id(ctx)
        user = await User.find(user_id)
        if user is None or not account_live(user):
            raise Unauthenticated("Invalid or expired access token")
        # Before the current password: a refused new password is not a password guess.
        await check_new_password(new_password, user, field="new_password")
        verified_hash = user.password_hash
        keys = await lockout.counted(ctx, user.email)
        if not await _verify(current_password, verified_hash):
            raise InvalidInput(WRONG_PASSWORD, details={"current_password": FieldError(code="wrong_password", message="Wrong password")})
        lockout.forget(ctx, keys)
        password_hash = await hash_new_password(new_password)
        await _revoke_refresh_tokens(ctx, user_id)
        # The new password and the session marker in one UPDATE under the user lock, and only if the row still has
        # the hash just verified: a reset or another change that committed meanwhile wins.
        locked = await locked_user(ctx, user_id)
        if locked is None or locked.password_hash != verified_hash or not account_live(locked):
            raise InvalidInput(WRONG_PASSWORD, details={"current_password": FieldError(code="wrong_password", message="Wrong password")})
        locked.password_hash = password_hash
        locked.session_generation = generation_of(locked) + 1
        await locked.save()
        # Open realtime connections of this user are re-checked (and closed) once this commits.
        ctx.emit(CREDENTIALS_CHANGED, {"actor_type": "user", "actor_id": str(user_id)})
        return {"ok": True}


class SignOutEverywhere(Action):
    """Sign your account out of every session: every refresh token, access token and browser session ends, this
    caller's included."""

    __bast_switch__ = "sign_out_everywhere"

    policy = "authenticated"
    requires = ("auth",)
    path = "/auth/sign-out-everywhere"

    async def handle(self, ctx: Context) -> OkResult:
        if not await _sign_out_everywhere(ctx, _signed_in_user_id(ctx)):
            raise Unauthenticated("Invalid or expired access token")
        return {"ok": True}


# --- API keys ------------------------------------------------------------------------------------


KeyId = Annotated[int, Field(ge=1, le=BIGINT_MAX)]
"""A primary key: positive and within the 64-bit column, so an id no row can have is invalid input, never a
database error."""

if TYPE_CHECKING:
    from bast.organizations.models import Membership, Organization

    ApiKeyId = Any
else:
    ApiKeyId = model_ref("ApiKey", key=KeyId)
"""An API key's id as a client sends it: its primary key (`KeyId`), or its public id with public ids on."""

if TYPE_CHECKING:
    UserId = Any
else:
    UserId = model_ref("User", key=KeyId)
"""A user's id as a client sends it: its primary key (`KeyId`), or its public id with public ids on."""

if TYPE_CHECKING:
    AnyUserId = Any
else:
    AnyUserId = model_ref("User")
"""As `UserId`, with any int taken as a primary key (an id no user has is then `NotFound`)."""


async def _issue_api_key(name: str, role: str, organization_id: int | None) -> IssuedApiKey:
    """Save a new API key and return its response: the plaintext key is in it, and only there. The key
    belongs to an organization only with the `organizations` feature, so `organization_id` is ignored
    without it."""
    plaintext, prefix, secret_hash = new_api_key()
    key = ApiKey(name=name, prefix=prefix, secret_hash=secret_hash, role=role)
    if "organizations" in get_hooks().features:
        key.organization_id = organization_id  # pyright: ignore[reportAttributeAccessIssue]
    await key.save()
    return {"id": shown_id(key), "name": name, "prefix": prefix, "role": role, "api_key": plaintext}


class CreateApiKey(Action):
    """Create an API key with a role, for the current organization (app-wide, a global key, without the
    `organizations` feature). The key is shown only in this response."""

    __bast_switch__ = "create_api_key"

    policy = "api_keys.create"
    requires = ("auth",)
    path = "/auth/api-keys"

    async def handle(self, ctx: Context, name: Name, role: Role) -> IssuedApiKey:
        await check_grantable(ctx, role)
        organization_id = require_organization(ctx) if "organizations" in get_hooks().features else None
        return await _issue_api_key(name, role, organization_id)


def _api_key_scope(ctx: Context) -> dict[str, Any]:
    """The filter that limits a query to the keys the caller manages: the current organization's, or
    every key without the `organizations` feature."""
    if "organizations" in get_hooks().features:
        return {"organization_id": require_organization(ctx)}
    return {}


class ListApiKeys(Action):
    """List the API keys of the current organization (every key without the `organizations` feature),
    oldest first. A key's secret is never returned: only its prefix, which names it. Bast does not record
    key use yet, so `last_used_at` is always None."""

    __bast_switch__ = "list_api_keys"

    policy = "api_keys.manage"
    requires = ("auth",)
    path = "/auth/api-keys/list"
    mutates = False

    async def handle(self, ctx: Context) -> list[ApiKeyOut]:
        from bast.models import registry

        keys = await ApiKey.where(**_api_key_scope(ctx)).order_by("id").get()
        in_organizations = "organizations" in get_hooks().features
        # Every key listed is the current organization's: its id as a client sees it is read once.
        organization = await shown_key(registry.models["Organization"], ctx.organization_id) if in_organizations else None
        rows: list[ApiKeyOut] = []
        for key in keys:
            row: ApiKeyOut = {
                "id": shown_id(key),
                "name": key.name,
                "prefix": key.prefix,
                "role": key.role,
                "last_used_at": key.last_used_at,
                "created_at": key.created_at,
            }
            if in_organizations:
                row["organization_id"] = organization
            rows.append(row)
        return rows


async def locked_api_key(ctx: Context, key_id: int) -> ApiKey | None:
    """The key with this id among those the caller manages, locked for update until the action ends,
    or None.

    The key is first looked up without a lock, with the scope: a key of another organization, or a
    missing id, is None and nothing is locked. A locking read filtered by organization would still lock
    another organization's row on InnoDB (or take a gap lock for a missing id), which lets one tenant
    queue behind another and shows by timing that the id exists. Only a key in scope is then locked,
    by primary key, so MariaDB locks the row alone (no next-key gap lock, see `locked_by_hash`); the
    scope stays in that statement, and `populate_existing` replaces any older copy the session holds."""
    table = ApiKey.__table__
    scope = [table.c[name] == value for name, value in _api_key_scope(ctx).items()]
    found = await ctx.session.execute(select(table.c.id).where(table.c.id == key_id, *scope))
    if found.scalar_one_or_none() is None:
        return None
    statement = for_update(select(ApiKey).where(table.c.id == key_id, *scope), table)
    statement = statement.execution_options(populate_existing=True)
    return (await ctx.session.execute(statement)).scalars().first()


async def _delete_api_key(ctx: Context, key: ApiKey) -> None:
    """Delete this key, scoped to the keys the caller manages; NotFound (rolling the action back) unless
    exactly this row went.

    The row lock of `locked_api_key` makes a concurrent revoke or rotate wait and then find the key gone on
    databases with row locks; this guard covers those without (SQLite), where every racer read the key and
    only the first delete removes it. The secret hash is matched too, so a key that has since taken a
    freed id on SQLite is never deleted in the old key's place."""
    table = ApiKey.__table__
    scope = [table.c[name] == value for name, value in _api_key_scope(ctx).items()]
    result = await ctx.session.execute(
        delete(table).where(table.c.id == key.id, table.c.secret_hash == key.secret_hash, *scope)
    )
    if cast(CursorResult[Any], result).rowcount != 1:
        raise NotFound("API key not found")
    # Open realtime connections with this key are re-checked (and closed) once this commits.
    ctx.emit(CREDENTIALS_CHANGED, {"actor_type": "api_key", "actor_id": str(key.id)})


async def _check_key_role(ctx: Context, key: ApiKey, verb: str) -> None:
    """Only an owner may act on an owner's key: an admin must not be able to cut off, or replace, an owner. For any
    other, the caller must be one who may hand out its role ("roles.grant"): a rotation gives them a key with it."""
    if key.role == "owner" and not ctx.actor.has_role("owner"):
        raise PolicyDenied(f"Only an owner can {verb} an owner key")
    await check_policy(GRANT_POLICY, ctx.actor, key.role)


class RevokeApiKey(Action):
    """Revoke an API key of the current organization: it is deleted, so the next request with it, and a
    job it queued before, are refused (on SQLite, a job only until a later key takes the freed id). An
    owner's key can be revoked only by an owner, any other only by a caller who may grant its role ("roles.grant")."""

    __bast_switch__ = "revoke_api_key"

    policy = "api_keys.manage"
    requires = ("auth",)
    path = "/auth/api-keys/revoke"

    async def handle(self, ctx: Context, id: ApiKeyId) -> OkResult:
        found = await key_of(ApiKey, id)
        key = None if found is None else await locked_api_key(ctx, found)
        if key is None:
            raise NotFound("API key not found")
        await _check_key_role(ctx, key, "revoke")
        await _delete_api_key(ctx, key)
        return {"ok": True}


class RotateApiKey(Action):
    """Replace an API key of the current organization with a new one of the same name and role: the old
    key is deleted, so it, and a job it queued, are refused from now on (on SQLite, a job only until a
    later key takes the freed id). The new key is shown only in this response. An owner's key can be
    rotated only by an owner, any other only by a caller who may grant its role ("roles.grant")."""

    __bast_switch__ = "rotate_api_key"

    policy = "api_keys.manage"
    requires = ("auth",)
    path = "/auth/api-keys/rotate"

    async def handle(self, ctx: Context, id: ApiKeyId) -> IssuedApiKey:
        found = await key_of(ApiKey, id)
        old = None if found is None else await locked_api_key(ctx, found)
        if old is None:
            raise NotFound("API key not found")
        await _check_key_role(ctx, old, "rotate")
        organization_id: int | None = None
        if "organizations" in get_hooks().features:
            organization_id = cast(int, old.organization_id)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType]
        name, role = old.name, old.role
        # Out of the session, so a new key that takes its id on SQLite (a concurrent revoke freed it) does
        # not clash with it in the identity map; the guarded delete below then refuses that rotation.
        ctx.session.expunge(old)
        # Save the new key before deleting the old one: SQLite hands the highest rowid out again once its
        # row is gone, so deleting first would give the new key the old key's own id. That is all this
        # order prevents: on SQLite a later key can still take a freed id (see the API-keys how-to). Both
        # writes are in the action's transaction, so they commit or roll back together.
        issued = await _issue_api_key(name, role, organization_id)
        await _delete_api_key(ctx, old)
        return issued


class AssignRole(Action):
    """Give a user an app-wide role (apps without the `organizations` feature; assigning twice is fine).

    By default an owner may assign any role and an admin any role except "owner"; an app's own "roles.assign" and
    "roles.grant" say who else may, and which roles. Only an owner ever assigns "owner".
    """

    __bast_switch__ = "assign_role"

    policy = "roles.assign"
    requires = ("auth",)
    excluded_by = ("organizations",)
    path = "/auth/roles"

    async def handle(self, ctx: Context, user_id: AnyUserId, role: Role) -> AssignRoleResult:
        await check_grantable(ctx, role)
        key = await key_of(User, user_id)
        user = None if key is None else await User.find(key)
        if user is None:
            raise NotFound("User not found")
        if await UserRole.where(user_id=user.id, role=role).first() is None:
            await UserRole(user_id=user.id, role=role).save()
        return {"user_id": shown_id(user), "role": role}


__all__ = [
    "EMAIL_TAKEN",
    "MIN_PASSWORD_LENGTH",
    "AssignRole",
    "CreateApiKey",
    "ListApiKeys",
    "Login",
    "Logout",
    "Refresh",
    "Register",
    "RegisterWithoutOrganizations",
    "RequestPasswordReset",
    "ResetPassword",
    "RevokeApiKey",
    "RotateApiKey",
]
