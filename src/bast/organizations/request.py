"""Resolving the organization a request acts in (the `organizations` feature's caller step)."""

import re
from typing import Final

from sqlalchemy import and_, select
from starlette.datastructures import Headers as RequestHeaders

from bast._context import Actor
from bast.actions import ActionSpec
from bast.actors import ActorRef
from bast.auth.models import User
from bast.auth.request import (
    Headers,
    account_usable,
    confirm_user,
    invalid_access_token,
    lookup,
    lookup_rows,
    single_valued,
    stored_actor_lookup,
    stored_record_id,
)
from bast.errors import InvalidInput, Unauthenticated
from bast.hooks import ActorResolver, Caller, CallerDenied
from bast.organizations.models import Membership
from bast.settings import Settings

_ORG_ID_RE: Final = re.compile(r"[0-9]{1,18}")


class OrganizationStep:
    """The `organizations` feature's caller step (`bast.hooks.CallerStep`), run after the `auth`
    step: which organization the caller acts in, from the organization header.

    - No header: the caller as the `auth` step left it (a user in no organization, an API key in
      its own), with the user's account checked (see `bast.auth.request.confirm_user`).
    - A user: must be a member of that organization (`CallerDenied` otherwise) and gets that
      membership's role. The account and the membership come back in one query; a gone or
      inactive account is `Unauthenticated`, before membership is considered.
    - An API key: the header must name the key's own organization (`CallerDenied` otherwise).
    - No credentials: `Unauthenticated`.

    A header that is not an organization id, or is sent twice (in any letter case), is
    `InvalidInput`, unless the user's account is gone or inactive (`Unauthenticated` wins, as it
    did when the `auth` step checked the account itself).
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def resolve(self, spec: ActionSpec, headers: RequestHeaders, caller: Caller) -> Caller:
        """Which organization the caller acts in, from the organization header (see the class docstring)."""
        return await self.resolve_headers(headers, caller)

    async def resolve_headers(self, headers: Headers, caller: Caller) -> Caller:
        """`resolve` for any headers: a mapping or an iterable of `(name, value)` pairs."""
        name = self._settings.organization_header.lower()
        try:
            org_id = self._organization_id(single_valued(headers, {name}).get(name))
        except InvalidInput:
            await confirm_user(caller)  # an unusable account is Unauthenticated first
            raise
        if org_id is None:
            return await confirm_user(caller)
        actor = caller.actor
        if actor.type == "user":
            assert actor.id is not None
            if caller.pending_user_id is not None:
                role = await _account_and_membership(caller.pending_user_id, org_id, caller.pending_generation)
            else:
                async with lookup("organizations.resolve"):
                    membership = await Membership.where(user_id=int(actor.id), organization_id=org_id).first()
                role = None if membership is None else membership.role
            if role is None:
                raise CallerDenied("You are not a member of this organization", actor)
            return Caller(Actor(type="user", id=actor.id, roles=frozenset({role})), org_id)
        if actor.type == "api_key":
            if org_id != caller.organization_id:
                raise CallerDenied("This API key belongs to another organization", actor)
            return caller
        raise Unauthenticated("Authentication is required to act in an organization")

    def _organization_id(self, value: str | None) -> int | None:
        if value is None:
            return None
        if not _ORG_ID_RE.fullmatch(value):
            header = self._settings.organization_header
            raise InvalidInput(f"{header} must be an organization id", details={header: "Must be an integer"})
        return int(value)


async def _account_and_membership(user_id: int, org_id: int, generation: int | None) -> str | None:
    """The user's role in organization `org_id` (None: not a member), with the account checked in
    the same query: `Unauthenticated` if it is gone or inactive."""
    async with lookup("organizations.resolve"):
        return await _membership_role(user_id, org_id, generation)


async def _membership_role(user_id: int, org_id: int, generation: int | None) -> str | None:
    """`_account_and_membership`'s one query, in the current lookup."""
    users, memberships = User.__table__, Membership.__table__
    on = and_(memberships.c.user_id == users.c.id, memberships.c.organization_id == org_id)
    statement = (
        select(users.c.is_active, users.c.session_generation, memberships.c.role)
        .select_from(users.outerjoin(memberships, on))
        .where(users.c.id == user_id)
    )
    rows = await lookup_rows(statement)
    if not rows or not account_usable(rows[0], generation):
        raise invalid_access_token()
    role: str | None = rows[0].role  # one membership per user and organization: at most one row
    return role


async def resolve_stored_member(user_id: int, org_id: int) -> Actor:
    """The user with their role in organization `org_id`, looked up again (a queued job's actor):
    `Unauthenticated` if the account is gone or inactive, `CallerDenied` if they are no longer a
    member. One query, in a read-only lookup of its own (`bast.auth.request.stored_actor_lookup`)."""
    async with stored_actor_lookup():
        role = await _membership_role(user_id, org_id, None)  # a stored actor: no token generation
    if role is None:
        raise CallerDenied("You are not a member of this organization", Actor(type="user", id=str(user_id)))
    return Actor(type="user", id=str(user_id), roles=frozenset({role}))


class OrganizationActorResolver:
    """The `organizations` feature's `bast.hooks.ActorResolver`, wrapping the `auth` one (`inner`):
    a user in an organization must still be a member, and gets that membership's role. Everything
    else is `inner`'s (an API key's organization is checked there, against the key's own)."""

    def __init__(self, inner: ActorResolver) -> None:
        self.inner = inner

    async def resolve(self, ref: ActorRef) -> Actor:
        if ref.type == "user" and ref.organization_id is not None:
            return await resolve_stored_member(stored_record_id(ref), ref.organization_id)
        return await self.inner.resolve(ref)
