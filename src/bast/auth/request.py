"""Resolving a request's credentials into an Actor (the `auth` feature's caller step)."""

import hmac
import re
from collections.abc import Iterable, Mapping, Sequence, Set
from contextlib import AbstractAsyncContextManager
from typing import Any, Final, cast

from sqlalchemy import Executable, Row, select
from starlette.datastructures import Headers as RequestHeaders

from bast._context import ANONYMOUS, Actor, Context, current_context, open_context, shared_caller_lookup, system
from bast.actions import ActionSpec
from bast.actors import ActorRef, builtin_actor, check_organizations_enabled
from bast.auth.models import ApiKey, User, UserRole
from bast.auth.tokens import decode_access_claims, hash_token, parse_api_key
from bast.doors import API_KEY_HEADER, organizations_disabled, user_check_deferred
from bast.errors import ConfigurationError, InvalidInput, Unauthenticated
from bast.hooks import Caller, CallerDenied, get_hooks, user_confirmed
from bast.models.query import _execute  # pyright: ignore[reportPrivateUsage]  # the query API's error translation
from bast.settings import Settings

_AUTH_ACTOR: Final = system("auth")
STORED_ACTOR_LOOKUP_LABEL: Final = "jobs.resolve_actor"
_RECORD_ID_RE: Final = re.compile(r"[0-9]{1,18}")


Headers = Mapping[str, str] | Iterable[tuple[str, str]]


__all__ = [
    "API_KEY_HEADER",
    "AuthActorResolver",
    "AuthStep",
    "CallerDenied",
    "Headers",
    "STORED_ACTOR_LOOKUP_LABEL",
    "confirm_user",
    "invalid_access_token",
    "lookup",
    "lookup_rows",
    "resolve_request",
    "resolve_stored_api_key",
    "resolve_stored_user",
    "single_valued",
    "stored_actor_lookup",
    "stored_record_id",
]


class AuthStep:
    """The `auth` feature's caller step (`bast.hooks.CallerStep`): who is calling.

    - `Authorization: Bearer <access token>`: the user. With `organizations` it has no roles yet
      (they come from a membership, see `bast.organizations.request.OrganizationStep`); run by
      the doors (`bast.doors.user_check_deferred()`) the account itself is left to that step
      (`Caller.pending_user_id`), to be checked in the same query as the membership, and called
      directly it is checked here. Without `organizations`, the user and their app-wide roles
      (`UserRole`), in one query.
    - `X-API-Key: bast_<prefix>_<secret>`: the key, with its role; with `organizations` in the
      organization it is bound to, without it app-wide.
    - Neither: the caller it is given (anonymous).

    Bad or expired credentials, inactive or deleted users are `Unauthenticated`; both credentials
    at once, or either header sent twice (in any letter case), are `InvalidInput`.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def resolve(self, spec: ActionSpec, headers: RequestHeaders, caller: Caller) -> Caller:
        """Who is calling, from the request's headers (see the class docstring)."""
        return await self.resolve_headers(headers, caller)

    async def resolve_headers(self, headers: Headers, caller: Caller) -> Caller:
        """`resolve` for any headers: a mapping or an iterable of `(name, value)` pairs. The
        caller returned is checked, unless the doors' fold lets the check be deferred (ruling R2)."""
        return await _resolve_credentials(headers, caller, defer_user_check=user_check_deferred())


async def _resolve_credentials(headers: Headers, caller: Caller, *, defer_user_check: bool) -> Caller:
    """`AuthStep.resolve_headers`; with `defer_user_check` (and `organizations`) the user's
    account is left pending for the organization step."""
    lowered = single_valued(headers, {"authorization", API_KEY_HEADER})
    authorization = lowered.get("authorization")
    api_key = lowered.get(API_KEY_HEADER)
    if authorization is not None and api_key is not None:
        raise InvalidInput("Send either an Authorization header or an X-API-Key header, not both")
    if authorization is not None:
        return await _resolve_user(_bearer_token(authorization), defer_user_check=defer_user_check)
    if api_key is not None:
        return await _resolve_api_key(api_key)
    return caller


async def resolve_request(headers: Headers, settings: Settings) -> tuple[Actor, int | None]:
    """Who is calling, and which organization they act in: what the installed features' caller
    steps make of `headers` for an action that is not public.

    The `auth` step resolves the credentials (see `AuthStep`). With the `organizations` feature its
    step then handles the organization header (see `OrganizationStep`); without it the header is
    `InvalidInput`. Neither credential: `ANONYMOUS` in no organization.

    `headers` is a mapping or an iterable of `(name, value)` pairs. A mapping's `.items()` is
    iterated, so a multi-valued mapping (Starlette's `Headers`) shows every duplicate.

    It runs Bast's own step only, never an app's `credential_steps`: in an app that turned Bast's own
    step off (no `BUILTIN_CREDENTIALS` in its list) it is ConfigurationError, so it cannot accept tokens the
    app refuses at every door.
    """
    from bast.auth.credentials import AppCredentialSteps

    if any(isinstance(step, AppCredentialSteps) and not step.includes_builtin for step in get_hooks().callers):
        raise ConfigurationError(
            "resolve_request runs Bast's own credential step, which this app's credential_steps leave out: "
            "resolve callers through the doors, or add BUILTIN_CREDENTIALS"
        )
    pairs = _pairs(headers)
    organization_header = settings.organization_header.lower()
    organizations = "organizations" in get_hooks().features
    if not organizations and any(name.lower() == organization_header for name, _ in pairs):
        raise organizations_disabled(settings)
    # The organization step runs next and checks the account with the membership: one query.
    caller = await _resolve_credentials(pairs, Caller(ANONYMOUS, None), defer_user_check=organizations)
    if organizations:
        from bast.organizations.request import OrganizationStep

        caller = await OrganizationStep(settings).resolve_headers(pairs, caller)
    if caller.pending_user_id is not None:
        raise ConfigurationError("resolve_request left the user unchecked")
    return caller.actor, caller.organization_id


def _pairs(headers: Headers) -> list[tuple[str, str]]:
    if isinstance(headers, Mapping):
        return list(cast(Mapping[str, str], headers).items())
    return list(headers)


def single_valued(headers: Headers, guarded: Set[str]) -> dict[str, str]:
    """`headers` by lower-cased name; InvalidInput if a `guarded` (lower-case) name appears twice."""
    lowered: dict[str, str] = {}
    for name, value in _pairs(headers):
        key = name.lower()
        if key in guarded and key in lowered:
            raise InvalidInput(f"The {name} header must be sent only once", details={name: "Duplicate header"})
        lowered[key] = value
    return lowered


def _bearer_token(authorization: str) -> str:
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token or " " in token:
        raise Unauthenticated("Authorization must be `Bearer <access token>`")
    return token


async def _resolve_user(token: str, *, defer_user_check: bool) -> Caller:
    user_id, generation = decode_access_claims(token)
    if "organizations" in get_hooks().features:
        pending = Caller(
            Actor(type="user", id=str(user_id)), None, pending_user_id=user_id, pending_generation=generation
        )
        if defer_user_check:
            # The organizations step checks the account, with the membership when it needs one.
            return pending
        return await confirm_user(pending)
    async with lookup("auth.resolve"):
        roles = await _active_user_roles(user_id, generation)
    return Caller(Actor(type="user", id=str(user_id), roles=roles), None)


async def _active_user_roles(user_id: int, generation: int | None) -> frozenset[str]:
    """The user's app-wide roles (`UserRole`, organizations off), with the account checked in the
    same query, in the current lookup: `Unauthenticated` if it is gone, inactive or soft-deleted, or signed out of the
    token's session generation."""
    users, user_roles = User.__table__, UserRole.__table__
    statement = (
        select(*account_columns(users), users.c.session_generation, user_roles.c.role)
        .select_from(users.outerjoin(user_roles, user_roles.c.user_id == users.c.id))
        .where(users.c.id == user_id)
    )
    rows = await lookup_rows(statement)
    if not rows or not account_usable(rows[0], generation):
        raise invalid_access_token()
    return frozenset(row.role for row in rows if row.role is not None)


def account_live(row: Any) -> bool:
    """Whether a user row (or a loaded `User`) is an account that may sign in or act at all: active and not
    soft-deleted (`is_active`, `is_deleted`). The one account check every user read makes, raw statements and
    loaded rows alike: a soft-deleted account is refused wherever, and exactly as, an inactive one is, so neither
    the answer nor the path taken tells the two apart. A raw statement selects both columns
    (``account_columns`); a flag set by raw SQL, which runs no hook, is so still refused at the next request."""
    return bool(row.is_active) and not row.is_deleted


def account_columns(users: Any) -> tuple[Any, ...]:
    """The columns of `users` (the users table) that `account_live` reads."""
    return users.c.is_active, users.c.is_deleted


def account_usable(row: Any, generation: int | None) -> bool:
    """Whether a user row (`account_live`'s columns and `session_generation`) may act with an access token of
    `generation` (None: no access token, a stored actor such as a queued job's; only the account is checked)."""
    return account_live(row) and (generation is None or (row.session_generation or 0) == generation)


async def confirm_user(caller: Caller) -> Caller:
    """`caller` with its pending user (`Caller.pending_user_id`) checked, in one query:
    `Unauthenticated` if the account is gone or inactive. A caller with none is returned as is."""
    user_id = caller.pending_user_id
    if user_id is None:
        return caller
    async with lookup("auth.resolve"):
        await _check_account(user_id, caller.pending_generation)
    user_confirmed(user_id, caller.pending_generation)
    return Caller(caller.actor, caller.organization_id, credential_id=caller.credential_id)


async def _check_account(user_id: int, generation: int | None) -> None:
    """In the current lookup, one query: `Unauthenticated` if the account is gone, inactive or soft-deleted, or signed out of
    the access token's session generation."""
    users = User.__table__
    statement = select(*account_columns(users), users.c.session_generation).where(users.c.id == user_id)
    rows = await lookup_rows(statement)
    if not rows or not account_usable(rows[0], generation):
        raise invalid_access_token()


def invalid_access_token() -> Unauthenticated:
    """The error for a token whose user is gone or inactive (the same as for a bad token)."""
    return Unauthenticated("Invalid or expired access token")


async def lookup_rows(statement: Executable, params: Mapping[str, Any] | None = None) -> Sequence[Row[Any]]:
    """The rows `statement` returns (with `params` for its bound parameters) in the current lookup, with the
    query API's error translation (a value the database rejects is InvalidInput)."""
    return (await _execute(current_context().session, statement, params)).all()


async def _resolve_api_key(value: str) -> Caller:
    prefix = parse_api_key(value)
    if prefix is None:
        raise Unauthenticated("Invalid API key")
    async with lookup("auth.resolve"):
        key = await ApiKey.where(prefix=prefix).first()
    if key is None or not hmac.compare_digest(hash_token(value), key.secret_hash):
        raise Unauthenticated("Invalid API key")
    return _api_key_caller(key)


def _api_key_caller(key: ApiKey) -> Caller:
    """The key, with its role; with `organizations` in the organization it is bound to."""
    actor = Actor(type="api_key", id=str(key.id), roles=frozenset({key.role}))
    if "organizations" not in get_hooks().features:
        return Caller(actor, None)  # the key has no organization: its role applies app-wide
    organization_id: int = getattr(key, "organization_id")  # noqa: B009  # only with `organizations`
    return Caller(actor, organization_id)


def lookup(label: str) -> AbstractAsyncContextManager[Context]:
    """A read-only context for resolving a caller: nothing here may write.

    Inside the doors' shared caller lookup (`bast._context.caller_lookup`) it is that one (no new
    session); on its own, as `resolve_request` and tests run a step, it opens its own."""
    shared = shared_caller_lookup()
    if shared is not None:
        return shared
    return open_context(
        actor=_AUTH_ACTOR, org=None, via="internal", label=label, defer_events=False, read_only=True,
        audit_writes=True,
    )


# --- Looking a stored actor up again (a queued job's, see `bast.actors`) -------------------------


def stored_actor_lookup() -> AbstractAsyncContextManager[Context]:
    """A read-only context of its own for looking a stored actor up again: always a new session
    and transaction (never the doors' shared caller lookup, nor a transaction the caller has
    open), so it reads only what is committed."""
    return open_context(
        actor=_AUTH_ACTOR, org=None, via="internal", label=STORED_ACTOR_LOOKUP_LABEL, defer_events=False,
        read_only=True, audit_writes=True,
    )


def stored_record_id(ref: ActorRef) -> int:
    """The user or key id `ref` names; `Unauthenticated` if it is not a record id at all."""
    if ref.id is None or not _RECORD_ID_RE.fullmatch(ref.id):
        raise Unauthenticated(f"The stored {ref.type} is not a valid reference")
    return int(ref.id)


async def resolve_stored_user(user_id: int) -> Actor:
    """The user, if the account exists and is active (`Unauthenticated` otherwise), in no
    organization: without `organizations` with their app-wide roles, with it with none (they come
    from a membership, see `bast.organizations.request.resolve_stored_member`). One query."""
    async with stored_actor_lookup():
        if "organizations" in get_hooks().features:
            await _check_account(user_id, None)  # a stored actor: no access token, no generation to check
            roles: frozenset[str] = frozenset()
        else:
            roles = await _active_user_roles(user_id, None)
    return Actor(type="user", id=str(user_id), roles=roles)


async def resolve_stored_api_key(key_id: int) -> Caller:
    """The API key with its role, and (with `organizations`) the organization it is bound to;
    `Unauthenticated` if the key no longer exists (a deleted key is a revoked one). One query."""
    async with stored_actor_lookup():
        key = await ApiKey.where(id=key_id).first()
    if key is None:
        raise Unauthenticated("Invalid API key")
    return _api_key_caller(key)


class AuthActorResolver:
    """The `auth` feature's `bast.hooks.ActorResolver`: a stored actor, looked up again.

    - `user` (no organization): an active account, with its app-wide roles without
      `organizations`, with none with it. A user in an organization is the `organizations`
      resolver's (`bast.organizations.request.OrganizationActorResolver`), which wraps this one.
    - `api_key`: the key still exists, with its role; it must be bound to the reference's
      organization (None without `organizations`), else `CallerDenied`.
    - `system`, `anonymous`: as they were (`bast.actors.builtin_actor`); `agent`: ConfigurationError.

    A reference to an organization in an app without `organizations` is ConfigurationError,
    whatever its type (`bast.actors.check_organizations_enabled`).
    """

    async def resolve(self, ref: ActorRef) -> Actor:
        check_organizations_enabled(ref)
        if ref.type not in ("user", "api_key"):
            return builtin_actor(ref)
        record_id = stored_record_id(ref)
        if ref.type == "user":
            if ref.organization_id is not None:
                raise ConfigurationError("a user in an organization is looked up by the 'organizations' feature")
            return await resolve_stored_user(record_id)
        caller = await resolve_stored_api_key(record_id)
        if caller.organization_id != ref.organization_id:
            raise CallerDenied("This API key belongs to another organization", caller.actor)
        return caller.actor
