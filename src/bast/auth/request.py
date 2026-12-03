"""Resolving a request's credentials into an Actor (the `auth` feature's caller step)."""

import hmac
from collections.abc import Iterable, Mapping
from contextlib import AbstractAsyncContextManager
from typing import Final, cast

from starlette.datastructures import Headers as RequestHeaders

from bast._context import ANONYMOUS, Actor, Context, open_context, system
from bast.actions import ActionSpec
from bast.auth.models import ApiKey, User, UserRole
from bast.auth.tokens import decode_access_token, hash_token, parse_api_key
from bast.doors import API_KEY_HEADER, organizations_disabled
from bast.errors import InvalidInput, Unauthenticated
from bast.hooks import Caller, CallerDenied, get_hooks
from bast.settings import Settings

_AUTH_ACTOR: Final = system("auth")


Headers = Mapping[str, str] | Iterable[tuple[str, str]]


__all__ = ["API_KEY_HEADER", "AuthStep", "CallerDenied", "Headers", "resolve_request", "single_valued"]


class AuthStep:
    """The `auth` feature's caller step (`bast.hooks.CallerStep`): who is calling.

    - `Authorization: Bearer <access token>`: the user. With `organizations` it has no roles yet
      (they come from a membership, see `bast.organizations.request.OrganizationStep`); without
      it, the user's app-wide roles (`UserRole`).
    - `X-API-Key: bast_<prefix>_<secret>`: the key, with its role; with `organizations` in the
      organization it is bound to, without it app-wide.
    - Neither: the caller it is given (anonymous).

    Bad or expired credentials, inactive or deleted users are `Unauthenticated`; both credentials
    at once, or either header sent twice (in any letter case), are `InvalidInput`.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def resolve(self, spec: ActionSpec, headers: RequestHeaders, caller: Caller) -> Caller:
        return await self.resolve_headers(headers, caller)

    async def resolve_headers(self, headers: Headers, caller: Caller) -> Caller:
        """`resolve` for any headers: a mapping or an iterable of `(name, value)` pairs."""
        lowered = single_valued(headers, {"authorization", API_KEY_HEADER})
        authorization = lowered.get("authorization")
        api_key = lowered.get(API_KEY_HEADER)
        if authorization is not None and api_key is not None:
            raise InvalidInput("Send either an Authorization header or an X-API-Key header, not both")
        if authorization is not None:
            return Caller(await _resolve_user(_bearer_token(authorization)), None)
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
    """
    pairs = _pairs(headers)
    organization_header = settings.organization_header.lower()
    organizations = "organizations" in get_hooks().features
    if not organizations and any(name.lower() == organization_header for name, _ in pairs):
        raise organizations_disabled(settings)
    caller = await AuthStep(settings).resolve_headers(pairs, Caller(ANONYMOUS, None))
    if organizations:
        from bast.organizations.request import OrganizationStep

        caller = await OrganizationStep(settings).resolve_headers(pairs, caller)
    return caller.actor, caller.organization_id


def _pairs(headers: Headers) -> list[tuple[str, str]]:
    if isinstance(headers, Mapping):
        return list(cast(Mapping[str, str], headers).items())
    return list(headers)


def single_valued(headers: Headers, guarded: set[str]) -> dict[str, str]:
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


async def _resolve_user(token: str) -> Actor:
    user_id = decode_access_token(token)
    roles: frozenset[str] = frozenset()
    async with lookup("auth.resolve"):
        user = await User.find(user_id)
        if user is not None and user.is_active and "organizations" not in get_hooks().features:
            roles = frozenset(row.role for row in await UserRole.where(user_id=user.id).get())
    if user is None or not user.is_active:
        raise Unauthenticated("Invalid or expired access token")
    return Actor(type="user", id=str(user.id), roles=roles)


async def _resolve_api_key(value: str) -> Caller:
    prefix = parse_api_key(value)
    if prefix is None:
        raise Unauthenticated("Invalid API key")
    async with lookup("auth.resolve"):
        key = await ApiKey.where(prefix=prefix).first()
    if key is None or not hmac.compare_digest(hash_token(value), key.secret_hash):
        raise Unauthenticated("Invalid API key")
    actor = Actor(type="api_key", id=str(key.id), roles=frozenset({key.role}))
    if "organizations" not in get_hooks().features:
        return Caller(actor, None)  # the key has no organization: its role applies app-wide
    organization_id: int = getattr(key, "organization_id")  # noqa: B009  # only with `organizations`
    return Caller(actor, organization_id)


def lookup(label: str) -> AbstractAsyncContextManager[Context]:
    """A read-only context for resolving a caller: nothing here may write."""
    return open_context(
        actor=_AUTH_ACTOR, org=None, via="internal", label=label, defer_events=False, read_only=True,
        audit_writes=True,
    )
