"""What every door (REST, GraphQL) does the same way: which actions it serves, who is calling, and
what an error may show.
"""

import asyncio
from collections.abc import Iterable
from typing import Any

from starlette.datastructures import Headers

from bast import audit
from bast._context import ANONYMOUS, Actor, Via
from bast.actions import ActionSpec
from bast.auth.request import API_KEY_HEADER, CallerDenied, resolve_request
from bast.errors import BastError, PolicyDenied, Unauthenticated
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


async def audit_refused_caller(
    spec: ActionSpec, headers: Headers, settings: Settings, exc: BastError, via: Via
) -> None:
    """Audit a request to a mutating (or `audit_reads`) action refused while resolving the caller.

    Recorded as "denied": a PolicyDenied (e.g. an organization header naming an organization the
    caller is not a member of), and an Unauthenticated when credentials were presented (a bad token
    or API key). The actor is who the caller turned out to be, else anonymous; no organization was
    entered, so the entry has none, and its inputs hold only the organization claimed by the header.
    The request's own inputs were never read.
    """
    if not (spec.mutates or spec.audit_reads):
        return
    if isinstance(exc, PolicyDenied):
        error = "PolicyDenied"
    elif isinstance(exc, Unauthenticated) and ("authorization" in headers or API_KEY_HEADER in headers):
        error = "Unauthenticated"
    else:
        return
    actor = exc.actor if isinstance(exc, CallerDenied) else ANONYMOUS
    write = audit.record(
        ctx_actor=actor,
        organization_id=None,
        action=spec.name,
        via=via,
        record_id=None,
        inputs={"claimed_organization": headers.get(settings.organization_header)},
        outcome="denied",
        error=error,
    )
    await asyncio.shield(write)  # cancelling the request must not lose the entry


def error_details(exc: BastError) -> Any:
    """The JSON-safe `details` of a client error (None when it has none or they cannot be shown)."""
    try:
        return to_jsonable(getattr(exc, "details", None))
    except TypeError:
        return None
