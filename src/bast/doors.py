"""What every door (REST, GraphQL) does the same way: which actions it serves, who is calling, and
what an error may show.
"""

from collections.abc import Iterable
from typing import Any

from starlette.datastructures import Headers

from bast.actions import ActionSpec
from bast.auth.request import resolve_request
from bast._context import Actor
from bast.errors import BastError
from bast.serialization import to_jsonable
from bast.settings import Settings


def served(specs: Iterable[ActionSpec]) -> tuple[ActionSpec, ...]:
    """The specs a door exposes: every one that is not `internal` (ruling R15)."""
    return tuple(spec for spec in specs if not spec.internal)


def is_public(spec: ActionSpec) -> bool:
    return spec.policy == "public"


def without_organization(headers: Headers, settings: Settings) -> Headers:
    """`headers` minus the organization header (every copy of it, in any letter case)."""
    name = settings.organization_header.lower().encode("latin-1")
    return Headers(raw=[(key, value) for key, value in headers.raw if key.lower() != name])


def has_organization(headers: Headers, settings: Settings) -> bool:
    return settings.organization_header.lower() in headers


async def resolve_caller(spec: ActionSpec, headers: Headers, settings: Settings) -> tuple[Actor, int | None]:
    """The actor and organization `spec` runs for.

    Ruling R14: for a "public" action the organization header is ignored (credentials are still
    resolved) and the action runs in no organization. Starlette's `Headers` keeps duplicates, so
    `resolve_request` can refuse an ambiguous request.
    """
    if is_public(spec):
        actor, _ = await resolve_request(without_organization(headers, settings), settings)
        return actor, None
    return await resolve_request(headers, settings)


def error_details(exc: BastError) -> Any:
    """The JSON-safe `details` of a client error (None when it has none or they cannot be shown)."""
    try:
        return to_jsonable(getattr(exc, "details", None))
    except TypeError:
        return None
