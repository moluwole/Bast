"""What every door (REST, GraphQL, MCP tools) does the same way: which actions it serves, who is calling,
how an action is run (`run_served`: inside the action middleware), and what an error may show.
"""

import asyncio
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Final

from starlette.datastructures import Headers

from bast._action_chain import ActionCall, run_chain
from bast._context import ANONYMOUS, Actor, Via, caller_lookup
from bast.actions import ActionSpec, runs_with
from bast.errors import BastError, ConfigurationError, InvalidInput, PolicyDenied, Unauthenticated
from bast.hooks import AuditRecord, Caller, CallerDenied, CallerStep, CredentialRefused, get_hooks
from bast.pipeline import run_action
from bast.serialization import to_jsonable
from bast.settings import Settings

API_KEY_HEADER: Final = "x-api-key"
"""The header an API key arrives in (lower case; header names are case-insensitive)."""


def served(specs: Iterable[ActionSpec], features: frozenset[str] | None = None) -> tuple[ActionSpec, ...]:
    """The specs a door exposes: every one that is not `internal` (ruling R15) and, given the
    app's `features`, whose `requires` are all among them and `excluded_by` none (None: `specs` were already chosen)."""
    return tuple(
        spec
        for spec in specs
        if not spec.internal and (features is None or runs_with(spec, features))
    )


def is_public(spec: ActionSpec) -> bool:
    return spec.policy == "public"


def without_organization(headers: Headers, settings: Settings) -> Headers:
    """`headers` minus the organization header (every copy of it, in any letter case)."""
    name = settings.organization_header.lower().encode("latin-1")
    return Headers(raw=[(key, value) for key, value in headers.raw if key.lower() != name])


def has_organization(headers: Headers, settings: Settings) -> bool:
    return settings.organization_header.lower() in headers


def organizations_disabled(settings: Settings) -> InvalidInput:
    """The error for an organization header sent to an app without the `organizations` feature
    (422 `validation_error`, like every other refused header)."""
    header = settings.organization_header
    return InvalidInput(
        f"organizations are not enabled in this app; remove the {header} header",
        details={header: "Organizations are not enabled"},
    )


async def resolve_caller(
    spec: ActionSpec, headers: Headers, settings: Settings, steps: Sequence[CallerStep] | None = None
) -> Caller:
    """The caller (actor and organization) `spec` runs for, from the caller `steps` (None: the
    installed ones, `Hooks.callers`; the MCP door passes `Hooks.tool_callers`).

    Without the `organizations` feature an organization header is refused (InvalidInput), for
    every action: a client expecting tenancy must not silently get unscoped data. With it, ruling
    R14: for a "public" action the organization header is ignored (credentials are still resolved)
    and the action runs in no organization. Starlette's `Headers` keeps duplicates, so a caller
    step can refuse an ambiguous request.
    """
    if has_organization(headers, settings) and "organizations" not in get_hooks().features:
        raise organizations_disabled(settings)
    if not (get_hooks().callers if steps is None else steps):
        return Caller()  # no caller step installed: an anonymous caller in no organization
    if is_public(spec):
        caller = await run_caller_steps(spec, without_organization(headers, settings), steps)
        return Caller(caller.actor, None, credential=caller.credential)
    return await run_caller_steps(spec, headers, steps)


_user_check_deferred: ContextVar[bool] = ContextVar("bast_user_check_deferred", default=False)


def user_check_deferred() -> bool:
    """True only while `run_caller_steps` folds the caller steps: a step may then leave the user's
    account for a later step to check (`Caller.pending_user_id`), because the fold refuses a caller
    still pending at its end. Anywhere else a step must return a checked caller."""
    return _user_check_deferred.get()


@contextmanager
def _defer_user_check() -> Generator[None]:
    token = _user_check_deferred.set(True)
    try:
        yield
    finally:
        _user_check_deferred.reset(token)


@dataclass
class _UserChecks:
    """The fold's record of pending users: each `(user id, token generation)` a step returned pending, and each
    one an account check passed for (`user_confirmed`)."""

    pending: set[tuple[int, int]] = field(default_factory=set[tuple[int, int]])
    confirmed: set[tuple[int, int]] = field(default_factory=set[tuple[int, int]])


_user_checks: ContextVar[_UserChecks | None] = ContextVar("bast_user_checks", default=None)


def user_confirmed(user_id: int, generation: int | None) -> None:
    """Record, during the doors' fold (`run_caller_steps`), that the account of `user_id` was checked and may
    act with an access token of session `generation`. The built-in account checks call it once they pass;
    outside a fold it does nothing. A step that checks a pending user's account itself may call it too: a
    pending user the fold did not see confirmed is checked again once every step has run."""
    checks = _user_checks.get()
    if checks is not None and generation is not None:
        checks.confirmed.add((user_id, generation))


async def run_caller_steps(spec: ActionSpec, headers: Headers, steps: Sequence[CallerStep] | None = None) -> Caller:
    """Fold the caller `steps` (None: the installed ones, `Hooks.callers`) over `headers`, starting
    from an anonymous caller in no organization (which is who calls when no step is installed).

    The steps share one read-only lookup (`caller_lookup`): one session and transaction for all
    of them. For the duration of the fold a step may defer its user check to a later one
    (`user_check_deferred`), so the account and the membership come back in one query; a caller
    still pending a user check after every step is a misconfiguration (ConfigurationError): it
    must never reach an action.

    The fold remembers every pending user a step returned (with its token's session generation), and once
    every step has run checks the account of any whose check it did not see pass (`user_confirmed`):
    a step that drops `pending_user_id` cannot skip the check (`Unauthenticated` if the account is gone,
    inactive or signed out of that generation). With the built-in steps that costs no query.
    """
    caller = Caller()
    checks = _UserChecks()
    token = _user_checks.set(checks)
    try:
        async with caller_lookup():
            with _defer_user_check():
                for step in get_hooks().callers if steps is None else steps:
                    caller = await step.resolve(spec, headers, caller)
                    if caller.pending_user_id is not None:
                        assert caller.pending_generation is not None  # a Caller refuses one without the other
                        checks.pending.add((caller.pending_user_id, caller.pending_generation))
            if caller.pending_user_id is not None:
                raise ConfigurationError(
                    "a caller step left the user unchecked (is the 'organizations' caller step installed after 'auth'?)"
                )
            # One query per unconfirmed user: more than one only with unusual custom steps.
            for user_id, generation in sorted(checks.pending - checks.confirmed):
                await _confirm_dropped_user(user_id, generation)
    finally:
        _user_checks.reset(token)
    return caller


async def _confirm_dropped_user(user_id: int, generation: int) -> None:
    """Check the account of a pending user a caller step dropped unchecked, in the fold's lookup."""
    from bast.auth.request import confirm_user  # the auth feature is what returns pending users

    pending = Caller(Actor(type="user", id=str(user_id)), None, pending_user_id=user_id, pending_generation=generation)
    await confirm_user(pending)


async def audit_refused_caller(
    spec: ActionSpec, headers: Headers, settings: Settings, exc: BastError, via: Via
) -> None:
    """Audit a request to a mutating (or `audit_reads`) action refused while resolving the caller.

    Recorded as "denied": a PolicyDenied (e.g. an organization header naming an organization the
    caller is not a member of), and an Unauthenticated when credentials were presented (a bad token
    or API key). The actor is who the caller turned out to be, else anonymous. The credential is the
    name of a credential that was found and whose secret matched (`CallerDenied.credential`,
    `CredentialRefused`), else None. No organization was entered, so the entry has none, and its
    inputs hold only the organization claimed by the header.
    The request's own inputs were never read. Written through the audit hook; nothing without one.
    """
    sink = get_hooks().audit
    if sink is None or not (spec.mutates or spec.audit_reads):
        return
    if isinstance(exc, PolicyDenied):
        error = "PolicyDenied"
    elif isinstance(exc, Unauthenticated) and ("authorization" in headers or API_KEY_HEADER in headers):
        error = "Unauthenticated"
    else:
        return
    actor = exc.actor if isinstance(exc, CallerDenied) else ANONYMOUS
    credential = exc.credential if isinstance(exc, CallerDenied | CredentialRefused) else None
    entry = AuditRecord(
        actor=actor,
        organization_id=None,
        action=spec.name,
        via=via,
        record_id=None,
        inputs={"claimed_organization": headers.get(settings.organization_header)},
        outcome="denied",
        error=error,
        credential=credential,
    )
    await asyncio.shield(sink.record(entry))  # cancelling the request must not lose the entry


def error_details(exc: BastError) -> Any:
    """The JSON-safe `details` of a client error (None when it has none or they cannot be shown)."""
    try:
        return to_jsonable(getattr(exc, "details", None))
    except TypeError:
        return None


def retry_after(exc: BastError) -> int | None:
    """Seconds after which a retry may succeed, for an error that says so (`Busy`, `RateLimited`): any
    `BastError` with an int `retry_after`. None for the rest."""
    value = getattr(exc, "retry_after", None)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


async def run_served(
    spec: ActionSpec,
    raw: Mapping[str, Any],
    caller: Caller,
    *,
    via: Via,
    headers: Headers,
    client: str | None,
    render: Callable[[Any], Any] | None = None,
) -> Any:
    """Run `spec` for a door's request: `run_action` inside the installed action middleware
    (`Hooks.action_middleware`, the first the outermost; see `bast.middleware`). With none, exactly
    `run_action(...)`. `client`: the client's address as the server saw it."""
    entries = get_hooks().action_middleware
    if not entries:
        return await run_action(
            spec, raw, actor=caller.actor, organization_id=caller.organization_id, via=via, render=render,
            credential=caller.credential,
        )
    call = ActionCall(
        action=spec.name,
        via=via,
        actor=caller.actor,
        organization_id=caller.organization_id,
        headers=headers,
        client=client,
        input=MappingProxyType(dict(raw)),
    )

    def action() -> Any:
        return run_action(
            spec, raw, actor=caller.actor, organization_id=caller.organization_id, via=via, render=render,
            credential=caller.credential,
        )

    return await run_chain(entries, call, action, mutates=spec.mutates)
