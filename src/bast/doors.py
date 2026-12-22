"""What every door (REST, GraphQL, MCP tools) does the same way: which actions it serves, who is calling,
how an action is run (`run_served`: inside the action middleware), and what an error may show.
"""

import asyncio
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from types import MappingProxyType
from typing import Any, Final, NoReturn, cast
from uuid import UUID

from starlette.datastructures import Headers

from bast._action_chain import ActionCall, run_chain
from bast._context import ANONYMOUS, Via, caller_lookup, user_agent_of
from bast._redaction import audit_inputs
from bast.actions import ActionSpec, runs_with
from bast.errors import BastError, ConfigurationError, CredentialExpired, FieldError, InvalidInput, PolicyDenied, Unauthenticated, bare_copy
from bast.hooks import (
    AuditRecord,
    Caller,
    CallerDenied,
    CallerStep,
    CredentialRefused,
    OrganizationNotFound,
    get_hooks,
    organization_from_argument,
    track_user_checks,
)
from bast.pipeline import run_action
from bast.serialization import to_jsonable
from bast.settings import Settings

ACTION_DOORS: Final = ("rest", "graphql")
"""The doors that serve the app's actions over HTTP, which an app may turn off (`Bast(doors=...)`, `checked_doors`).
The other doors follow their features (`mcp`, `storage`, `realtime`) or are always served (`health`)."""

API_KEY_HEADER: Final = "x-api-key"
"""The header an API key arrives in (lower case; header names are case-insensitive)."""


def shown_doors(doors: Iterable[str]) -> str:
    """`doors=(...)` naming the action doors among `doors`, in `ACTION_DOORS` order: how every message about a
    door turned off shows the app's switch (`doors=('rest', 'graphql')`, `doors=()`)."""
    on = set(doors)
    return f"doors={tuple(name for name in ACTION_DOORS if name in on)!r}"


_FEATURE_DOORS: Final = ("mcp", "storage", "realtime")


def checked_doors(value: object, where: str) -> frozenset[str]:
    """The action doors (`ACTION_DOORS`) `value` turns on, as `Bast(doors=...)` or `doors` in `config/app.py` gives
    them; `where` names which, for the message. A `ConfigurationError` for anything but a list, tuple or set of
    door names (a bare string too), for `health` (always served) or a door a feature serves (each says what
    controls it), for an unknown name, and for a name listed twice."""
    shown = ", ".join(ACTION_DOORS)
    if not isinstance(value, list | tuple | set | frozenset):
        raise ConfigurationError(f"{where}: doors must be a list of door names ({shown}), got {value!r}")
    entries: tuple[object, ...] = tuple(cast("Iterable[object]", value))
    doors: set[str] = set()
    for door in entries:
        if not isinstance(door, str):
            raise ConfigurationError(f"{where}: each door must be a door name, got {door!r}")
        if door == "health":
            raise ConfigurationError(f"{where}: door 'health' cannot be turned off: /health is always served")
        if door in _FEATURE_DOORS:
            raise ConfigurationError(
                f"{where}: door {door!r} is served by the {door!r} feature: turn it on or off in features"
            )
        if door not in ACTION_DOORS:
            raise ConfigurationError(f"{where}: unknown door {door!r} (the doors are {shown})")
        if door in doors:
            raise ConfigurationError(f"{where}: door {door!r} is listed twice")
        doors.add(door)
    return frozenset(doors)


def served(specs: Iterable[ActionSpec], features: frozenset[str] | None = None) -> tuple[ActionSpec, ...]:
    """The specs a door exposes: every one that is not `internal` (ruling R15) and, given the
    app's `features`, whose `requires` are all among them and `excluded_by` none (None: `specs` were already chosen)."""
    return tuple(
        spec
        for spec in specs
        if not spec.internal and (features is None or runs_with(spec, features))
    )


def switch_hint(*specs: ActionSpec) -> str:
    """What a clash message adds when one of `specs` is a switchable built-in (`ActionSpec.switch`): how to turn
    it off (`auth_actions` or `organization_actions`), named by its switch (`register`, not
    `register_without_organizations`); "" when none is."""
    from bast.auth.switch import switch_argument

    for spec in specs:
        if spec.switch is not None:
            argument = switch_argument(spec.switch)
            return f"; Bast's {spec.switch} can be turned off with {argument}={{{spec.switch!r}: False}}"
    return ""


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
        details={header: FieldError(code="organizations_disabled", message="Organizations are not enabled")},
    )


async def resolve_caller(
    spec: ActionSpec,
    headers: Headers,
    settings: Settings,
    steps: Sequence[CallerStep] | None = None,
    *,
    raw_input: Mapping[str, Any] | None = None,
) -> Caller:
    """The caller (actor and organization) `spec` runs for, from the caller `steps` (None: the
    installed ones, `Hooks.callers`; the MCP door passes `Hooks.tool_callers`).

    Without the `organizations` feature an organization header is refused (InvalidInput), for
    every action: a client expecting tenancy must not silently get unscoped data. With it, ruling
    R14: for a "public" action the organization header is ignored (credentials are still resolved)
    and the action runs in no organization. Starlette's `Headers` keeps duplicates, so a caller
    step can refuse an ambiguous request.

    An action that takes its organization from an argument (`ActionSpec.organization_argument`) needs
    `raw_input`, the input as the door received it: see `organization_claim`. The steps then read that
    organization as the organization header, and refuse an organization that is not the caller's with
    `OrganizationNotFound`; a `CallerDenied` a custom step raises is turned into one too.
    """
    if has_organization(headers, settings) and "organizations" not in get_hooks().features:
        raise organizations_disabled(settings)
    if not (get_hooks().callers if steps is None else steps):
        return Caller()  # no caller step installed: an anonymous caller in no organization
    if is_public(spec):
        caller = await run_caller_steps(spec, without_organization(headers, settings), steps)
        return Caller(caller.actor, None, credential=caller.credential, credential_id=caller.credential_id)
    if spec.organization_argument is not None:
        try:
            claimed = organization_claim(spec, headers, settings, raw_input)
        except InvalidInput as exc:
            await refuse_after_credentials(spec, headers, settings, exc, steps)
        try:
            with organization_from_argument():
                return await run_caller_steps(spec, with_organization(headers, settings, claimed), steps)
        except CallerDenied as exc:  # a custom step's own refusal: the same one answer as the built-in steps'
            raise OrganizationNotFound(exc.actor, credential=exc.credential) from None
    return await run_caller_steps(spec, headers, steps)


async def refuse_after_credentials(
    spec: ActionSpec, headers: Headers, settings: Settings, refusal: BastError, steps: Sequence[CallerStep] | None = None
) -> NoReturn:
    """Raise `refusal`, an input error found before the caller was resolved, once the caller `steps` have
    run without the organization header: a refused credential is answered first, as for an organization
    header that is not an id. The steps run once more than for a valid call (on this error path only), so a
    custom step counting something per call counts this one too."""
    if get_hooks().callers if steps is None else steps:
        await run_caller_steps(spec, without_organization(headers, settings), steps)
    raise refusal


def argument_organization(spec: ActionSpec, raw_input: Mapping[str, Any] | None) -> Any:
    """The organization `spec`'s organization argument names in `raw_input`: its id (an int, or a string of
    1-18 digits: a query parameter, a form value), or with public ids its public id (an int is then refused;
    `bast.models.ids.organization_claim_value`). None when it is missing or holds anything else (a bool too)."""
    field = spec.organization_argument
    value: object = None if field is None or raw_input is None else raw_input.get(field)
    if value is None:
        return None
    from bast.models.ids import organization_claim_value  # an organization argument needs the model layer

    return organization_claim_value(value)


def organization_claim(
    spec: ActionSpec, headers: Headers, settings: Settings, raw_input: Mapping[str, Any] | None
) -> Any:
    """The organization an action with an organization argument names, refusing (InvalidInput) a value that
    is not an organization id, and an organization header sent with it that is not exactly that id (once)."""
    from bast.models.ids import parse_organization_claim

    field = spec.organization_argument
    assert field is not None
    claimed = argument_organization(spec, raw_input)
    if claimed is None:
        raise InvalidInput(f"{field} must be an organization id", details={field: FieldError(code="not_an_organization_id", message="Must be an organization id")})
    header = settings.organization_header
    sent = headers.getlist(header)
    # An id must be sent exactly as the argument has it; a public id in any form naming the same one.
    same = sent == [str(claimed)] if isinstance(claimed, int) else len(sent) == 1 and _claim(parse_organization_claim, sent[0]) == claimed
    if sent and not same:
        raise InvalidInput(
            f"{header} and {field} name different organizations",
            details={field: FieldError(code="organization_mismatch", message=f"Must be the organization {header} names")},
        )
    return claimed


def _claim(parse: Any, text: str) -> Any:
    try:
        return parse(text)
    except ValueError:
        return None


def with_organization(headers: Headers, settings: Settings, organization_id: Any) -> Headers:
    """`headers` with the organization header naming `organization_id` (its id, or its public id), once."""
    name = settings.organization_header.lower().encode("latin-1")
    raw = [(key, value) for key, value in headers.raw if key.lower() != name]
    return Headers(raw=[*raw, (name, str(organization_id).encode("latin-1"))])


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


async def run_caller_steps(spec: ActionSpec, headers: Headers, steps: Sequence[CallerStep] | None = None) -> Caller:
    """Fold the caller `steps` (None: the installed ones, `Hooks.callers`) over `headers`, starting
    from an anonymous caller in no organization (which is who calls when no step is installed).

    The steps share one read-only lookup (`caller_lookup`): one session and transaction for all
    of them. For the duration of the fold a step may defer its user check to a later one
    (`user_check_deferred`), so the account and the membership come back in one query; a caller
    still pending a user check after every step is a misconfiguration (ConfigurationError): it
    must never reach an action.

    The fold remembers every pending user built while it runs (`bast.hooks.track_user_checks`: any
    `Caller` with `pending_user_id`, in a step or in steps a step runs itself, with its token's session
    generation), and once every step has run checks the account of any whose check it did not see pass
    (`bast.hooks.user_confirmed`): a step that drops `pending_user_id` cannot skip the check (`Unauthenticated` if the account is gone,
    inactive or signed out of that generation). With the built-in steps that costs no query.
    """
    caller = Caller()
    with track_user_checks() as checks:
        async with caller_lookup():
            with _defer_user_check():
                caller = await fold_caller_steps(get_hooks().callers if steps is None else steps, spec, headers, caller)
            if caller.pending_user_id is not None:
                raise ConfigurationError(
                    "a caller step left the user unchecked (is the 'organizations' caller step installed after 'auth'?)"
                )
            # One query per unconfirmed user: more than one only with unusual custom steps.
            checked = [
                await _confirm_dropped_user(user_id, generation, session)
                for user_id, generation, session in sorted(
                    checks.pending - checks.confirmed,
                    key=lambda pending: (str(pending[0]), pending[1], pending[2] or ""),
                )
            ]
    if caller.actor.type == "user" and caller.actor.id is None:
        # A step dropped a pending user its token named by public id: the actor is that user, now checked.
        if len(set(checked)) != 1:
            raise ConfigurationError("a caller step returned a user with no id (keep pending_user_id until it is checked)")
        caller = replace(caller, actor=replace(caller.actor, id=checked[0]))
    return caller


async def fold_caller_steps(
    steps: Sequence[CallerStep], spec: ActionSpec, headers: Headers, caller: Caller
) -> Caller:
    """`caller` after each of `steps` in turn. A step refusing (`Unauthenticated`) the anonymous caller an earlier
    step left with a refused credential (`Actor.credential_refusal`, a credential step's `refusal_is_anonymous`),
    the organizations step for an organization header say, answers a copy of that credential's own refusal
    instead: the request is refused as it would have been without the opt-in."""
    for step in steps:
        try:
            caller = await step.resolve(spec, headers, caller)
        except Unauthenticated:
            kept = caller.actor.credential_refusal if caller.actor.type == "anonymous" else None
            if kept is None:
                raise
            raise bare_copy(kept) from None
    return caller


async def _confirm_dropped_user(user_id: int | UUID | str, generation: int, session: str | None) -> str:
    """Check the account of a pending user a caller step dropped unchecked (`user_id` as their token named them,
    with its token's generation and session), in the fold's lookup: their actor id (the primary key)."""
    from bast.auth.request import confirm_user, pending_actor  # the auth feature is what returns pending users

    pending = Caller(
        pending_actor(user_id), None, pending_user_id=user_id, pending_generation=generation, pending_session=session
    )
    confirmed = await confirm_user(pending)
    assert confirmed.actor.id is not None
    return confirmed.actor.id


async def audit_refused_caller(
    spec: ActionSpec,
    headers: Headers,
    settings: Settings,
    exc: BastError,
    via: Via,
    *,
    raw_input: Mapping[str, Any] | None = None,
    client: str | None,
) -> None:
    """Audit a request to a mutating (or `audit_reads`) action refused while resolving the caller.

    Recorded as "denied": a PolicyDenied (e.g. an organization header naming an organization the
    caller is not a member of), and an Unauthenticated when credentials were presented (a bad token
    or API key). The actor is who the caller turned out to be, else anonymous. The credential is the
    name of a credential that was found and whose secret matched (`CallerDenied.credential`,
    `CredentialRefused`, `CredentialExpired`), else None. No organization was entered, so the entry has none, and its
    inputs hold only the organization claimed: by the header, or for an action with an organization argument
    by that argument in `raw_input` (an `OrganizationNotFound` is recorded as a PolicyDenied is).
    The request's other inputs are never recorded. Written through the audit hook; nothing without one.
    `client` (required, so a door cannot drop it unnoticed) is the peer as the server saw it, None when there is
    none; the entry records the address resolved from it and `headers` through the trusted proxies.
    """
    sink = get_hooks().audit
    if sink is None or not (spec.mutates or spec.audit_reads):
        return
    if isinstance(exc, PolicyDenied | OrganizationNotFound):
        error = "PolicyDenied"
    elif isinstance(exc, Unauthenticated) and ("authorization" in headers or API_KEY_HEADER in headers):
        error = "Unauthenticated"
    else:
        return
    actor = exc.actor if isinstance(exc, CallerDenied | OrganizationNotFound) else ANONYMOUS
    credential = (
        exc.credential
        if isinstance(exc, CallerDenied | CredentialRefused | CredentialExpired | OrganizationNotFound)
        else None
    )
    claimed: str | None = headers.get(settings.organization_header)
    if spec.organization_argument is not None:
        argument = argument_organization(spec, raw_input)
        claimed = claimed if argument is None else str(argument)
    entry = AuditRecord(
        actor=actor,
        organization_id=None,
        action=spec.name,
        via=via,
        record_id=None,
        inputs=audit_inputs({"claimed_organization": claimed}),
        outcome="denied",
        error=error,
        credential=credential,
        client_address=get_hooks().client_addresses.resolve(client, headers),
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
    `run_action(...)`. `client`: the peer as the server saw it; the client's address is resolved from it and
    `headers` once, through the trusted proxies (`Hooks.client_addresses`), for the middleware and the action. The
    action's `ctx.user_agent` is the `User-Agent` header, cut to `USER_AGENT_LENGTH` (`user_agent_of`)."""
    hooks = get_hooks()
    address = hooks.client_addresses.resolve(client, headers)
    agent = user_agent_of(headers)
    entries = hooks.action_middleware
    if not entries:
        return await run_action(
            spec, raw, actor=caller.actor, organization_id=caller.organization_id, via=via, render=render,
            credential=caller.credential, credential_id=caller.credential_id, client_address=address,
            user_agent=agent, headers=headers,
        )
    call = ActionCall(
        action=spec.name,
        via=via,
        actor=caller.actor,
        organization_id=caller.organization_id,
        headers=headers,
        client=client,
        client_address=address,
        input=MappingProxyType(dict(raw)),
    )

    def action() -> Any:
        return run_action(
            spec, raw, actor=caller.actor, organization_id=caller.organization_id, via=via, render=render,
            credential=caller.credential, credential_id=caller.credential_id, client_address=address,
            user_agent=agent, headers=headers,
        )

    return await run_chain(entries, call, action, mutates=spec.mutates)
