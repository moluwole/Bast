"""Resolving the organization a request acts in (the `organizations` feature's caller step)."""

import re
from typing import Final

from starlette.datastructures import Headers as RequestHeaders

from bast._context import Actor
from bast.actions import ActionSpec
from bast.auth.request import Headers, lookup, single_valued
from bast.errors import InvalidInput, Unauthenticated
from bast.hooks import Caller, CallerDenied
from bast.organizations.models import Membership
from bast.settings import Settings

_ORG_ID_RE: Final = re.compile(r"[0-9]{1,18}")


class OrganizationStep:
    """The `organizations` feature's caller step (`bast.hooks.CallerStep`), run after the `auth`
    step: which organization the caller acts in, from the organization header.

    - No header: the caller as the `auth` step left it (a user in no organization, an API key in
      its own).
    - A user: must be a member of that organization (`CallerDenied` otherwise) and gets that
      membership's role.
    - An API key: the header must name the key's own organization (`CallerDenied` otherwise).
    - No credentials: `Unauthenticated`.

    A header that is not an organization id, or is sent twice (in any letter case), is
    `InvalidInput`.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def resolve(self, spec: ActionSpec, headers: RequestHeaders, caller: Caller) -> Caller:
        return await self.resolve_headers(headers, caller)

    async def resolve_headers(self, headers: Headers, caller: Caller) -> Caller:
        """`resolve` for any headers: a mapping or an iterable of `(name, value)` pairs."""
        name = self._settings.organization_header.lower()
        org_id = self._organization_id(single_valued(headers, {name}).get(name))
        if org_id is None:
            return caller
        actor = caller.actor
        if actor.type == "user":
            assert actor.id is not None
            async with lookup("organizations.resolve"):
                membership = await Membership.where(user_id=int(actor.id), organization_id=org_id).first()
            if membership is None:
                raise CallerDenied("You are not a member of this organization", actor)
            return Caller(Actor(type="user", id=actor.id, roles=frozenset({membership.role})), org_id)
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
