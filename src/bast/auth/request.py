"""Resolving a request's credentials into an Actor and an organization id."""

import hmac
import re
from collections.abc import Iterable, Mapping
from contextlib import AbstractAsyncContextManager
from typing import Final, cast

from starlette.datastructures import Headers as RequestHeaders

from bast.actions import ActionSpec
from bast.auth.models import ApiKey, Membership, User
from bast.auth.tokens import decode_access_token, hash_token, parse_api_key
from bast._context import ANONYMOUS, Actor, Context, open_context, system
from bast.doors import API_KEY_HEADER
from bast.errors import InvalidInput, Unauthenticated
from bast.hooks import Caller, CallerDenied
from bast.settings import Settings

_ORG_ID_RE: Final = re.compile(r"[0-9]{1,18}")
_AUTH_ACTOR: Final = system("auth")


Headers = Mapping[str, str] | Iterable[tuple[str, str]]


__all__ = ["API_KEY_HEADER", "CallerDenied", "Headers", "RequestCallerStep", "resolve_request"]


class RequestCallerStep:
    """The caller step (`bast.hooks.CallerStep`) resolving credentials and the organization header
    together, with `resolve_request`. The caller it is given is replaced, not refined."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def resolve(self, spec: ActionSpec, headers: RequestHeaders, caller: Caller) -> Caller:
        actor, organization_id = await resolve_request(headers, self._settings)
        return Caller(actor, organization_id)


async def resolve_request(headers: Headers, settings: Settings) -> tuple[Actor, int | None]:
    """Who is calling, and which organization they act in.

    - `Authorization: Bearer <access token>`: a user. With the organization header the user must
      be a member of that organization (`PolicyDenied` otherwise) and gets that membership's role;
      without it the user acts in no organization with no roles.
    - `X-API-Key: bast_<prefix>_<secret>`: the key, acting in its own organization with its role;
      an organization header naming another organization is `PolicyDenied`.
    - Neither: `ANONYMOUS` in no organization (an organization header then is `Unauthenticated`).

    Bad or expired credentials, inactive or deleted users are `Unauthenticated`; both credentials
    at once, or a non-integer organization header, are `InvalidInput`. Header names are
    case-insensitive.

    `headers` is a mapping or an iterable of `(name, value)` pairs. A mapping's `.items()` is
    iterated, so a multi-valued mapping (Starlette's `Headers`) shows every duplicate. If
    Authorization, X-API-Key or the organization header appears more than once (in any letter
    case) the request is ambiguous: `InvalidInput`.
    """
    lowered = _single_valued(headers, {"authorization", API_KEY_HEADER, settings.organization_header.lower()})
    authorization = lowered.get("authorization")
    api_key = lowered.get(API_KEY_HEADER)
    if authorization is not None and api_key is not None:
        raise InvalidInput("Send either an Authorization header or an X-API-Key header, not both")
    org_id = _organization_id(lowered.get(settings.organization_header.lower()), settings)

    if authorization is not None:
        return await _resolve_user(_bearer_token(authorization), org_id)
    if api_key is not None:
        return await _resolve_api_key(api_key, org_id)
    if org_id is not None:
        raise Unauthenticated("Authentication is required to act in an organization")
    return ANONYMOUS, None


def _single_valued(headers: Headers, guarded: set[str]) -> dict[str, str]:
    pairs: Iterable[tuple[str, str]]
    if isinstance(headers, Mapping):
        pairs = cast(Mapping[str, str], headers).items()
    else:
        pairs = headers
    lowered: dict[str, str] = {}
    for name, value in pairs:
        key = name.lower()
        if key in guarded and key in lowered:
            raise InvalidInput(f"The {name} header must be sent only once", details={name: "Duplicate header"})
        lowered[key] = value
    return lowered


def _organization_id(value: str | None, settings: Settings) -> int | None:
    if value is None:
        return None
    if not _ORG_ID_RE.fullmatch(value):
        header = settings.organization_header
        raise InvalidInput(f"{header} must be an organization id", details={header: "Must be an integer"})
    return int(value)


def _bearer_token(authorization: str) -> str:
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token or " " in token:
        raise Unauthenticated("Authorization must be `Bearer <access token>`")
    return token


async def _resolve_user(token: str, org_id: int | None) -> tuple[Actor, int | None]:
    user_id = decode_access_token(token)
    async with _lookup():
        user = await User.find(user_id)
        if user is None or not user.is_active:
            raise Unauthenticated("Invalid or expired access token")
        if org_id is None:
            return Actor(type="user", id=str(user.id)), None
        membership = await Membership.where(user_id=user.id, organization_id=org_id).first()
        if membership is None:
            raise CallerDenied("You are not a member of this organization", Actor(type="user", id=str(user.id)))
        return Actor(type="user", id=str(user.id), roles=frozenset({membership.role})), org_id


async def _resolve_api_key(value: str, org_id: int | None) -> tuple[Actor, int | None]:
    prefix = parse_api_key(value)
    if prefix is None:
        raise Unauthenticated("Invalid API key")
    async with _lookup():
        key = await ApiKey.where(prefix=prefix).first()
    if key is None or not hmac.compare_digest(hash_token(value), key.secret_hash):
        raise Unauthenticated("Invalid API key")
    if org_id is not None and org_id != key.organization_id:
        raise CallerDenied("This API key belongs to another organization", Actor(type="api_key", id=str(key.id)))
    actor = Actor(type="api_key", id=str(key.id), roles=frozenset({key.role}))
    return actor, key.organization_id


def _lookup() -> AbstractAsyncContextManager[Context]:
    """A read-only context for resolving credentials: nothing here may write."""
    return open_context(
        actor=_AUTH_ACTOR, org=None, via="internal", label="auth.resolve", defer_events=False, read_only=True,
        audit_writes=True,
    )
