"""The single action pipeline: every door (REST, GraphQL, tools, internal calls) runs actions here.

Order: validate the input, refuse a door's call that needs an organization and names none
(`bast._missing_organization`), open a context (read-only for an action declared `mutates = False`;
with a session when the `database` feature is on), load the record parameters (org-scoped, through
the record hook), resolve the upload parameters into `Upload`s (`bast.uploads.resolve`), check the policy against the first record parameter's record, run `handle`,
check a typed result against its declared type (`serialization.declared_check`), render the result (when
the door asks for it), commit, audit, run the app's after-action hooks (`bast._after_actions`: a door's
call that succeeded only), then dispatch the emitted events. A result that does not match its
declared type (a Pydantic model, dataclass or TypedDict in the return annotation) fails the action on
every door, before the commit: a door's declared-type renderer checks it as it renders, and for any
other door (GraphQL, calls from code) the pipeline runs the same check itself.
A door that turns the result into its answer anyway passes `render` (REST: JSON bytes; GraphQL, for a mutation: a
check that it can send what the client selected, which returns the result as it is): pending
changes are flushed (as the commit would, under the same checks), then the result is rendered
inside the action's context, before its transaction ends, so the records it holds are dropped
before the commit is awaited rather than kept alive across it. A result that cannot be rendered
fails the action like any other error in it (rolled back, audited "failed"). A cancellation that arrives once
the COMMIT is sent waits for the database's answer (`bast.database.session.COMMIT_GRACE`), and one after it for the
audit entry and the events (`bast._context.AFTER_COMMIT_GRACE`); it goes on to the caller last. The audit entry is written only after the action's context has exited, committed
or rolled back (ruling R11), so it never competes with the action's own transaction; events are
dispatched only after a successful action has been audited. Inside a REST request the request's
session is released once the action is audited (succeeded, failed or denied), so neither event
handlers nor anything else after the audit hold its connection.

What is audited (when the action mutates, or opts in with `audit_reads`): a completed action as
"succeeded"; a PolicyDenied (at any point) as "denied"; any other exception, cancellation
included, as "failed" with its class name. A refusal (BastError) that leaves the action alone in an
exception group (a TaskGroup child's) is treated as itself, the group as its context; a group of several
errors, or of one that is not a refusal, stays the group. A non-mutating action that attempts a write is refused
(ConfigurationError) and audited as "failed" even without `audit_reads`, even when it catches the refusal. Invalid input, a refused upload and a record that is not found while
loading are not audited (except in a job, whose every attempt is): nothing was attempted yet. Audit entries go to the audit hook (`bast.hooks`); with none installed nothing is audited. Audit
writes are shielded from cancellation. Database errors escaping the action are never shown to
callers: the session provider's `translate_error` turns constraint and data errors into InvalidInput.
"""

import asyncio
import dataclasses
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final, Literal, cast

from pydantic import BaseModel, ValidationError
from pydantic_core import ErrorDetails

from bast import policies
from bast._action_chain import take_passed
from bast._json import JsonNumber
from bast._lazy import is_model_instance
from bast._redaction import dump_inputs
from bast.actions import ActionSpec, ExtraInput, give_extra, runs_with
from bast._context import (
    ANONYMOUS,
    NOTHING,
    Actor,
    Context,
    Held,
    Via,
    cancelling,
    current_context_or_none,
    finish,
    held_from_outside,
    open_context,
    owned_by_job,
    write_entry,
)
from bast.errors import BastError, ConfigurationError, FieldError, FollowUp, InvalidInput, NotFound, PolicyDenied, Unauthenticated, field_path, input_names, logged, validation_details
from bast.events import dispatch
from bast.serialization import CHECKING_RENDERERS, DECIMAL_TEXT_MOST, declared_check
from bast.hooks import AuditOutcome, OrganizationNotFound, audit_record, get_hooks
from bast.uploads.resolve import audit_forms, resolve_uploads, stored_audit_forms
from bast.uploads.upload import JOB_CONTEXT

if TYPE_CHECKING:
    from bast._missing_organization import MissingOrganization


def cached_form(spec: ActionSpec, render: Callable[[Any], Any] | None) -> str | None:
    from bast.cache.actions import form_for

    return form_for(spec, render)


def missing_organization(spec: ActionSpec, via: Via, actor: Actor, running: Context | None) -> "MissingOrganization | None":
    """The mark of a run in no organization (`bast._missing_organization`): asked only with `organizations` on."""
    from bast._missing_organization import for_action

    return for_action(spec, via, actor, running)


async def run_cached(*args: Any) -> Any:
    from bast.cache.actions import run_cached as run

    return await run(*args)


type _Phase = Literal["load", "run"]

logger = logging.getLogger(__name__)


def _ensure_available(spec: ActionSpec, features: frozenset[str], *, register_user_only: bool = False) -> None:
    """Refuse an action the app does not serve (its `requires` off, or an `excluded_by` on), as the doors do."""
    if runs_with(spec, features, register_user_only=register_user_only):
        return
    missing = [name for name in spec.requires if name not in features]
    if missing:
        raise ConfigurationError(f"{spec.name} needs the '{missing[0]}' feature")
    present = next((name for name in spec.excluded_by if name in features), None)
    if present is None:  # Register, which `REGISTER_ORGANIZATION=off` sets aside for the user-only one (`runs_with`)
        raise ConfigurationError(f"{spec.name} is not served when REGISTER_ORGANIZATION is 'off'")
    raise ConfigurationError(f"{spec.name} is not available when '{present}' is on")


async def run_action(
    spec: ActionSpec,
    raw_input: Mapping[str, Any],
    *,
    actor: Actor,
    organization_id: int | None,
    via: Via,
    render: Callable[[Any], Any] | None = None,
    timeout: float | None = None,
    credential: str | None = None,
    audited_inputs: Mapping[str, Any] | None = None,
    credential_id: str | None = None,
    client_address: str | None = None,
    user_agent: str | None = None,
    headers: Mapping[str, str] | None = None,
) -> Any:
    """Run the action described by `spec` for `actor` in `organization_id`; return what `handle`
    returns, or with `render`, `render(` that `)`, computed inside the action's context before its
    transaction ends (the audit entry still records the id of the record `handle` returned).

    With `timeout` (seconds), an action not done in time is cancelled, rolled back, and fails with
    TimeoutError (audited as such): the job worker's time limit.

    `credential` is the name of the credential the call came through when it is not the actor
    itself (a personal MCP token's name); it goes into the action's audit entries as it is.

    `credential_id` is the id of the app's own credential the caller presented (`Caller.credential_id`): the
    action reads it as `ctx.credential_id`. It is not audited.

    `client_address` is the caller's address after the trusted proxies, as the doors resolve it (`run_served`):
    the action reads it as `ctx.client_address`, and so do the follow-ups of a failed action. None (a job,
    code) means no network caller. `user_agent` is the caller's `User-Agent` as the door read it (`run_served`):
    `ctx.user_agent`, for the action and its follow-ups; None likewise. `headers`, the request's as a door read
    them (`run_served`), decide only whether a credential a step kept as refused (`refusal_is_anonymous`) and the
    policy answered is audited: as the doors audit a refused credential, only when an `Authorization` or
    `X-API-Key` header was sent (the doors' `API_KEY_HEADER`). None (code, a job): it is.

    `audited_inputs`, when given, are what the audit entries record in place of the validated inputs
    (still redacted by the secret names): the job runner gives a job's public copy, redacted where each
    secret sat when it was queued, which the opened inputs no longer show (a `SecretStr` passed in a
    `dict[str, Any]` comes back a plain `str`)."""
    hooks = get_hooks()
    _ensure_available(spec, hooks.features, register_user_only=hooks.register_user_only)
    running = current_context_or_none()
    if running is not None and running.parent is not None:
        raise ConfigurationError(
            f"{spec.name} cannot run inside a hook's child context (an override's `accepted`): write the rows directly"
        )
    pending = 0 if timeout is None else cancelling()
    deadline = None if timeout is None else asyncio.get_running_loop().time() + timeout
    validated: BaseModel | None = None
    errors: list[ErrorDetails] = []
    submitted = dict(raw_input)
    try:
        # Only a job's inputs may hold an upload's stored form (`bast.uploads.upload.JOB_CONTEXT`).
        validated = spec.input_model.model_validate(submitted, context={JOB_CONTEXT: True} if via == "job" else None)
    except ValidationError as exc:
        # Neither the submitted values nor exception objects are echoed back: only where and why.
        errors = exc.errors(include_url=False, include_input=False)  # `ctx` only for the schema's side of a rule
    if validated is None:  # raised outside the `except`, so the exception has no __context__ (the input values)
        raise InvalidInput(details=validation_details(errors, submitted, declared=input_names(spec.input_model)))
    if spec.takes_decimal and via in _CLIENT_DOORS:  # each `Decimal` fits the limit; each `JsonNumber` left, a float
        too_long = _read_numbers(validated)
        if too_long is not None:
            raise InvalidInput(details={field_path(too_long, submitted, declared=input_names(spec.input_model)): FieldError(code="decimal_too_long", message=DECIMAL_TOO_LONG)})
    if spec.organization_argument is not None:
        await _check_organization_argument(spec, validated, actor, organization_id, via, credential, client_address)
    # The audited inputs, as received (dumped before `handle` can touch them); with no audit
    # sink nothing is ever recorded, so nothing is dumped. An upload field dumps as "[upload]"
    # until it is resolved, then as its metadata (`Upload.audit_form`): never a token or bytes.
    auditing = hooks.audit is not None
    inputs: dict[str, Any] = (
        {} if not auditing else dict(audited_inputs) if audited_inputs is not None else dump_inputs(validated)
    )
    record_fields = {f"{param}_id" for param in spec.record_params}
    values = {name: getattr(validated, name) for name in type(validated).model_fields if name not in record_fields}

    # The policy and the audit concern the first record parameter only (the spec's resource), even
    # when it is optional and absent. Further record parameters are org-scoped but not policy-checked.
    first_param = next(iter(spec.record_params), None)
    # The audit log keeps the primary key: a public id (`bast.models.ids`) is recorded once its record is loaded.
    record_id: int | None = None
    if first_param is not None:
        named: Any = getattr(validated, f"{first_param}_id")
        record_id = named if type(named) is int else None
    phase: _Phase = "load"
    result: Any = None
    events: list[tuple[str, Any]] = []
    opened: Context | None = None
    leaving = _LeavingFollowUps()
    kept_refusal = False
    missing = None  # the mark of a door's call that names no organization
    if organization_id is None and "organizations" in hooks.features:
        missing = missing_organization(spec, via, actor, running)
    try:
        translated: BastError | None = None
        try:
            if missing is not None and missing.refuses and actor.type != "anonymous" and missing.needed_by(spec, validated):
                record_id = None  # nothing was looked up
                raise missing.refusal(actor)
            # A non-mutating action runs read-only: it cannot write unaudited. The pipeline audits
            # the action itself, so the context does not record an entry of its own. Inside a REST
            # request it runs on the request's session, in the caller lookup's transaction, and
            # ends that transaction where its own would end.
            async with (
                NOTHING if timeout is None else asyncio.timeout(timeout),
                open_context(
                    actor=actor,
                    org=organization_id,
                    via=via,
                    label=spec.name,
                    defer_events=True,
                    read_only=not spec.mutates,
                    audit_writes=False,
                    join_request="finish",
                    missing_organization=missing,
                    hold_cancel=True,
                ) as ctx,
                owned_by_job(ctx, via == "job"),  # the job's own context: the one its chunked loop may run in
                leaving,  # exits first: sees the error leaving the action, before the rollback
            ):
                opened = leaving.context = ctx
                ctx.credential_id = credential_id
                ctx.client_address = client_address
                ctx.user_agent = user_agent
                if (limiter := hooks.rate_limiter) is not None and limiter.passes:  # no call without "pass" limits
                    ctx.rate_limited = take_passed(spec.name, via)
                events = ctx.pending_events
                if spec.invalidates:  # once the action commits; a rollback drops them with the context
                    segment = "-" if organization_id is None else str(organization_id)
                    ctx.declared_invalidates = frozenset((segment, tag) for tag in spec.invalidates)
                records = await load_records(spec, validated) if spec.record_params else {}
                if auditing and via == "job" and spec.upload_params:
                    # Where a job's file is, until it is resolved: a refusal still says which file.
                    inputs.update(stored_audit_forms(spec, values))
                # Still "load": a refused upload is invalid input, not audited from a door.
                if spec.upload_params:
                    values = await resolve_uploads(spec, values, ctx, job=via == "job")
                if auditing and spec.upload_params:
                    inputs.update(audit_forms(spec, values))
                phase = "run"
                first = None if first_param is None else records[first_param]
                if record_id is None and first is not None:
                    record_id = _record_id(first)
                try:
                    await policies.check(spec.policy, actor, first)
                except Unauthenticated:
                    kept_refusal = actor.credential_refusal is not None  # `bast.policies.check` answered it
                    raise
                except PolicyDenied as denied:
                    if missing is not None and first is None and missing.replaces(denied, actor):
                        raise missing.refusal(actor) from None
                    raise
                if missing is not None and spec.needs_organization:  # an anonymous caller the policy let in
                    raise missing.refusal(actor)
                instance = spec.action_cls()
                if spec.overrides is None:
                    handle = getattr(instance, "handle")
                else:
                    handle = _sealed_handle(spec, instance, values)
                    values = {name: value for name, value in values.items() if name not in _extra_names(spec)}
                runtime = hooks.cache if spec.cached is not None else None
                form = None if runtime is None else cached_form(spec, render)
                if runtime is not None and form is not None:
                    # After the record load and the policy: a cached answer never skips either. Already in
                    # the form the door asked for (rendered, for `render`), and checked against the declared
                    # type before it was stored (a hit was stored checked).
                    result = await run_cached(
                        runtime, spec, ctx, validated, form, lambda: handle(ctx, **records, **values), render
                    )
                else:
                    result = await handle(ctx, **records, **values)
                    # A typed result must match its declared type, on every door: refused here, before the
                    # commit, so a mismatch rolls back and is audited "failed". A declared-type renderer
                    # checks as it renders; for any other door (GraphQL, code) the check runs on its own.
                    # (A renderer that checks as it renders needs no other check: decided here, one call fewer.)
                    check = None if isinstance(render, CHECKING_RENDERERS) else declared_check(spec, render)
                    if render is not None or check is not None:
                        if ctx.has_session:
                            # What the commit would write is written now, under the same checks, so
                            # the answer shows the stored rows (ids, timestamps, onupdate values).
                            await ctx.session.flush()
                        if check is not None:
                            check(result)
                    if render is not None:
                        rendered = render(result)
                        if record_id is None:  # only once rendered: a failed render rolls the row back
                            record_id = _record_id(result)
                        result = rendered
        except Exception as exc:
            # A TaskGroup child's refusal, alone in its group: the action refused. A plain raise keeps
            # the refusal's own `__cause__`; the group stays visible as its `__context__`.
            refusal = _sole_refusal(exc)
            if refusal is not None:
                raise refusal
            # A unique/foreign-key/check violation or a value the database rejects: the caller's
            # input, but never the database's message, which can quote table names and values.
            provider = hooks.session
            translated = None if provider is None else provider.translate_error(exc)
            if translated is None:
                raise
        if translated is not None:
            # Raised outside the `except`, so it has no __cause__ or __context__: the database's error holds
            # the statement's bound values (the row's personal data, password hashes). `translated.database`
            # names the refusal for operators.
            raise translated
        assert opened is not None  # the action ran in its context (an error leaving it was raised above)
    except PolicyDenied as exc:
        name = type(exc).__name__
        chunks = None if opened is None else opened.chunks_committed

        async def audit_denied(cause: BaseException) -> None:
            await record_audit(spec, actor, organization_id, via, record_id, inputs, "denied", name, credential=credential, chunks=chunks,
                client_address=client_address, cause=cause,
            )

        await _finish_failed(exc, spec.name, leaving.follow_ups, via, deadline, audit_denied, client_address, user_agent)
        raise
    except BaseException as exc:  # CancelledError too: a mutating action never goes unaudited
        asked_to_sign_in = missing is not None and missing.asked_to_sign_in(exc, actor)
        if kept_refusal or (phase == "load" and asked_to_sign_in and actor.credential_refusal is not None):
            # A credential a step kept as refused (`refusal_is_anonymous`), answered by the policy or because a
            # record the action takes is an organization's: audited as the doors audit a refused credential
            # (`bast.doors.audit_refused_caller`), none of the inputs recorded.
            async def audit_refused(cause: BaseException) -> None:
                if headers is not None and "authorization" not in headers and "x-api-key" not in headers:
                    return  # as `audit_refused_caller`: a credential from another header is not audited
                await record_audit(
                    spec, ANONYMOUS, None, via, None, {"claimed_organization": None}, "denied", "Unauthenticated",
                    credential=getattr(exc, "credential", None), client_address=client_address, cause=cause,
                )

            await _finish_failed(exc, spec.name, leaving.follow_ups, via, deadline, audit_refused, client_address, user_agent)
            raise
        name = type(exc).__name__
        # A job's every attempt is audited, a record gone by the time it runs included.
        unknown = opened is not None and opened.commit_unknown
        audited = phase == "run" or via == "job" or not isinstance(exc, NotFound | InvalidInput)
        if phase == "load" and asked_to_sign_in:
            audited = False  # as a record not found is not, or anyone could fill the log
        # A read-only action that tried to write is audited too, whatever its audit settings.
        attempted = opened is not None and opened.write_refused
        chunks = None if opened is None else opened.chunks_committed

        async def audit_failed(cause: BaseException) -> None:
            if not audited:
                return
            try:
                await record_audit(
                    spec, actor, organization_id, via, record_id, inputs, "unknown" if unknown else "failed", name, force=attempted, credential=credential, chunks=chunks,
                    client_address=client_address, cause=cause,
                )
            except Exception:
                if unknown:  # the only trace that the change may be saved
                    logger.error(
                        "The commit of %s (organization %s, record %s) was not answered, and its audit entry could not be "
                        "written: its change may be saved", spec.name, organization_id, record_id,
                    )
                raise

        await _finish_failed(exc, spec.name, leaving.follow_ups, via, deadline, audit_failed, client_address, user_agent)
        raise
    if record_id is None:
        record_id = _record_id(result)
    # The job's own time limit, met while the commit it waited for was saved, is not an interruption: it was in time.
    held = opened.interrupted
    if held is not None and timeout is not None:
        held = held_from_outside(opened, pending)
    # Committed: audit first, then events, so a slow or cancelled handler cannot cost the entry. A
    # refused write the action caught itself is still an attempt: audited as failed, whatever its
    # audit settings.
    # With no audit sink nothing is recorded (as `record_audit` itself decides); a refused write is
    # always handed to it, so a sink installed meanwhile still records the attempt.
    if auditing or opened.write_refused:
        outcome: AuditOutcome = "failed" if opened.write_refused else "succeeded"
        error = ConfigurationError.__name__ if opened.write_refused else None
        # A public action whose hook wrote in another organization (`AcceptInvitation`'s `accepted`) records that one.
        audited_organization = organization_id if opened.audit_organization_id is None else opened.audit_organization_id
        held = await _record_committed(
            spec, actor, audited_organization, via, record_id, inputs, outcome, error,
            force=opened.write_refused, credential=credential, chunks=opened.chunks_committed, client_address=client_address,
            held=held,
        )
    held = await _release_request(held)
    if hooks.after_actions and via in _CLIENT_DOORS and not opened.write_refused and held is None:
        followed: list[tuple[str, Any]] = []
        try:
            await _after_actions(
                spec, actor, organization_id, via, followed, credential, credential_id, client_address, user_agent
            )
        except BaseException as error:
            # A hook was cancelled: the committed action's events, and those of the hooks that committed, still go.
            await _dispatch_before(error, [*events, *followed], f"Dispatching the events of {spec.name}")
            raise
        events = [*events, *followed]
    if events:
        held = await finish(dispatch(events), held, what=f"Dispatching the events of {spec.name}")
    if held is not None:  # nothing of what was committed is lost: now the cancellation reaches whoever sent it
        if via == "job":
            raise CancelledOnceDone(*held.error.args) from held.error
        raise held.error
    return result


class CancelledOnceDone(asyncio.CancelledError):
    """Framework-internal: a job cancelled from outside once its work was committed. The runner settles it as succeeded
    before the cancellation goes on: left unsettled, it would be delivered and run again."""


async def _after_actions(
    spec: ActionSpec,
    actor: Actor,
    organization_id: int | None,
    via: Via,
    emitted: list[tuple[str, Any]],
    credential: str | None,
    credential_id: str | None,
    client_address: str | None,
    user_agent: str | None,
) -> None:
    """The app's after-action hooks (`Hooks.after_actions`, `bast._after_actions`) after a door's action succeeded,
    audited and released; the events of those that committed go into `emitted`."""
    from bast._after_actions import Finished, run_after_actions

    finished = Finished(action=spec.name, via=via, actor=actor, organization_id=organization_id, mutates=spec.mutates)
    await run_after_actions(
        get_hooks().after_actions, finished, emitted, credential=credential, credential_id=credential_id,
        client_address=client_address, user_agent=user_agent,
    )


def _extra_names(spec: ActionSpec) -> frozenset[str]:
    extra = spec.extra_model
    return frozenset() if extra is None else frozenset(extra.model_fields)


def _sealed_handle(spec: ActionSpec, instance: Any, values: Mapping[str, Any]) -> Callable[..., Awaitable[Any]]:
    """An override's run: Bast's own `handle` (the built-in's function, never one looked up on the override) bound to
    the override instance, which is handed its `Extra` built from the extra fields of `values`."""
    builtin = spec.overrides
    assert builtin is not None
    extra_model = spec.extra_model
    if extra_model is None:
        give_extra(instance, ExtraInput())
    else:  # validated already, with the rest of the input: built as they are
        give_extra(instance, extra_model.model_construct(**{name: values[name] for name in extra_model.model_fields}))
    sealed: Callable[..., Awaitable[Any]] = builtin.action_cls.__dict__["handle"]

    async def handle(*args: Any, **kwargs: Any) -> Any:
        return await sealed(instance, *args, **kwargs)

    return handle


async def _check_organization_argument(
    spec: ActionSpec,
    validated: BaseModel,
    actor: Actor,
    organization_id: int | None,
    via: Via,
    credential: str | None,
    client_address: str | None,
) -> None:
    """An action's organization argument must name the organization it runs in: the doors resolve the caller
    from it, so this only refuses a call that did not (a page, a job or code passing another one), with the
    doors' answer for an organization that is not the caller's, audited as their refusal is."""
    assert spec.organization_argument is not None
    claimed = getattr(validated, spec.organization_argument)
    if claimed == organization_id:
        return
    if not isinstance(claimed, int) and organization_id is not None:  # a public id: the action gets the key
        claims = get_hooks().organization_claims
        if claims is not None and await claims.primary_key(claimed) == organization_id:
            # As declared (`int`): set without validating again, which takes the public id only.
            object.__setattr__(validated, spec.organization_argument, organization_id)
            return
    # As the doors record a refused caller: no organization was entered, and only the claimed one is recorded.
    inputs = {"claimed_organization": str(claimed)}
    await record_audit(
        spec, actor, None, via, None, inputs, "denied", "PolicyDenied", credential=credential, client_address=client_address
    )
    raise OrganizationNotFound(actor, credential=credential)


FOLLOW_UP_TIMEOUT: Final = 30.0
"""Seconds the follow-ups of one failed action may take together, at most."""

FOLLOW_UP_FLOOR: Final = 5.0
"""Seconds the follow-ups of one failed action get at least, even when the action spent its own time
limit (a job past its limit still revokes what it must). `job_visibility_margin` covers it."""


class _LeavingFollowUps:
    """Records the follow-ups of the error leaving the action's context, when it leaves (before the
    rollback). Only those run: not those of an error the action caught or converted, and the recorded
    ones still run if the time limit ends during the rollback and the error becomes a TimeoutError."""

    def __init__(self) -> None:
        self.follow_ups: list[FollowUp] = []
        self.context: Context | None = None

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, kind: object, error: BaseException | None, traceback: object) -> None:
        if error is not None:
            self.follow_ups = _take_follow_ups(error)
            if self.context is not None:
                self.context.has_follow_ups = bool(self.follow_ups)


def _take_follow_ups(error: BaseException) -> list[FollowUp]:
    """The follow-ups `error` carries, consumed (each runs once, however many pipelines the error passes),
    and those of the errors inside it when it is an exception group (a TaskGroup child that refused).
    Never those of an error in its `__cause__`/`__context__`: that one was handled. Anything that is
    not a FollowUp is ignored."""
    found: list[FollowUp] = []
    carried = getattr(error, "follow_ups", None)
    if isinstance(carried, list):
        found.extend(item for item in cast(list[object], carried) if isinstance(item, FollowUp))
        carried.clear()
    if isinstance(error, BaseExceptionGroup):
        for inner in cast(BaseExceptionGroup[BaseException], error).exceptions:
            found.extend(_take_follow_ups(inner))
    return found


def _sole_refusal(error: BaseException) -> BastError | None:
    """The refusal an exception group holds when, flattened through nested groups, it holds exactly one
    error and that one is a BastError; None otherwise (several errors, another error, or no group)."""
    if not isinstance(error, BaseExceptionGroup):
        return None
    leaves: list[BaseException] = []
    pending: list[BaseException] = [error]
    while pending and len(leaves) < 2:
        current = pending.pop()
        if isinstance(current, BaseExceptionGroup):
            pending.extend(cast(BaseExceptionGroup[BaseException], current).exceptions)
        else:
            leaves.append(current)
    if len(leaves) == 1 and isinstance(leaves[0], BastError):
        return leaves[0]
    return None


async def _finish_failed(
    exc: BaseException,
    action: str,
    follow_ups: list[FollowUp],
    via: Via,
    deadline: float | None,
    audit: Callable[[BaseException], Awaitable[None]],
    client_address: str | None,
    user_agent: str | None = None,
) -> None:
    """After a failed action's context has rolled back: the follow-ups recorded when its error left the
    context, then its audit entry and the release of the request's connection, then the events the
    follow-ups emitted.

    The audit entry and the release happen whatever the follow-ups do. When one raises a BaseException
    (a cancellation), or the action's audit write fails, the events of the follow-ups that already
    committed are still dispatched (shielded) and the error propagates.

    A pending BaseException (that one, or the action's own cancellation) always propagates: a failure to
    write the action's audit entry is then logged. Otherwise auditing fails closed: the failure to write
    it is what surfaces."""
    emitted: list[tuple[str, Any]] = []
    pending: BaseException | None = None if isinstance(exc, Exception) else exc
    try:
        try:
            # Those recorded as the error left the action, and those of the exact error received: one
            # raised while the context committed (a flush listener's refusal) left after the recorder had
            # exited. The recorder consumed what it took, so nothing runs twice; no chain is walked.
            follow_ups = [*follow_ups, *_take_follow_ups(exc)]
            await _run_follow_ups(follow_ups, via, deadline, emitted, client_address, user_agent)
        except BaseException as stopped:
            pending = stopped
            raise
        finally:
            try:
                await audit(exc if pending is None else pending)  # cancelled in a follow-up, it waits only so long
            except Exception:
                if pending is None:
                    raise  # auditing fails closed
                logger.exception("Could not audit failed action %r; %s propagates", action, type(pending).__name__)
            finally:
                stopping = Held(pending) if isinstance(pending, asyncio.CancelledError) else None
                held = await _release_request(stopping)
                if held is not None and stopping is None:
                    raise held.error
    except BaseException as error:
        # A follow-up was cancelled, or the action's audit write failed: the events of the follow-ups
        # that committed are still dispatched, and the error propagates.
        await _dispatch_before(error, emitted, "Dispatching the events of follow-ups")
        raise
    if emitted and (held := await finish(dispatch(emitted), what="Dispatching the events of follow-ups")) is not None:
        raise held.error


async def _dispatch_before(error: BaseException, events: list[tuple[str, Any]], what: str) -> None:
    """Dispatch committed `events` before `error` goes on to the caller. A cancellation waits for them as long as it has
    left (`Held`); one that comes meanwhile takes the place of another error."""
    if not events:
        return
    held = Held(error) if isinstance(error, asyncio.CancelledError) else None
    later = await finish(dispatch(events), held, what=what)
    if held is None and later is not None:
        raise later.error


async def _run_follow_ups(
    follow_ups: list[FollowUp],
    via: Via,
    deadline: float | None,
    emitted: list[tuple[str, Any]],
    client_address: str | None,
    user_agent: str | None = None,
) -> None:
    """Run each follow-up in a context of its own (committed, its events deferred into `emitted`), with the
    failed action's `client_address` and `user_agent`.

    They share one budget: what is left of the action's time limit, but at least FOLLOW_UP_FLOOR, and at
    most FOLLOW_UP_TIMEOUT. One that wrote is audited as succeeded; one that fails, whatever it wrote,
    as failed with its error's class (an audit write that fails is logged, nothing else changes). An
    Exception is logged and the next follow-up runs. A BaseException (a cancellation) is audited and
    propagates: the follow-ups after it are skipped, and logged as skipped."""
    if not follow_ups:
        return
    loop = asyncio.get_running_loop()
    now = loop.time()
    remaining = FOLLOW_UP_TIMEOUT if deadline is None else deadline - now
    end = now + min(FOLLOW_UP_TIMEOUT, max(remaining, FOLLOW_UP_FLOOR))
    for index, follow_up in enumerate(follow_ups):
        try:
            await _run_follow_up(follow_up, via, max(0.0, end - loop.time()), emitted, client_address, user_agent)
        except BaseException as stopped:
            for skipped in follow_ups[index + 1 :]:
                logger.error(
                    "Follow-up %r skipped: an earlier follow-up raised %s", skipped.label, type(stopped).__name__,
                    extra=logged(stopped),
                )
            raise


async def _run_follow_up(
    follow_up: FollowUp,
    via: Via,
    limit: float,
    emitted: list[tuple[str, Any]],
    client_address: str | None,
    user_agent: str | None = None,
) -> None:
    """One follow-up: an Exception is audited and logged; a BaseException is audited and propagates.
    A committed one's events go into `emitted` before its audit entry is written."""
    pending = cancelling()
    own: Context | None = None
    try:
        async with asyncio.timeout(limit):
            async with open_context(
                actor=follow_up.actor,
                org=follow_up.org,
                via=via,
                label=follow_up.label,
                defer_events=True,
                read_only=False,
                audit_writes=False,
                # Inside a REST request: on the request's session, rolled back and idle by now (one connection).
                join_request="follow_up",
                hold_cancel=True,
            ) as own:
                own.client_address = client_address
                own.user_agent = user_agent
                await follow_up.work(own)
    except BaseException as failure:
        outcome = "unknown" if own is not None and own.commit_unknown else "failed"
        await _audit_follow_up(follow_up, via, outcome, failure, client_address)
        if not isinstance(failure, Exception):
            raise
        logger.exception("Follow-up %r of a failed action failed", follow_up.label)
        return
    emitted.extend(own.pending_events)
    held = held_from_outside(own, pending)
    if own.wrote:
        held = await finish(
            _audit_follow_up(follow_up, via, "succeeded", None, client_address),
            held,
            what=f"The audit entry of {follow_up.label!r} (organization {follow_up.org})",
        )
    if held is not None:
        raise held.error


async def _audit_follow_up(
    follow_up: FollowUp, via: Via, outcome: AuditOutcome, error: BaseException | None, client_address: str | None
) -> None:
    sink = get_hooks().audit
    if sink is None:
        return
    entry = audit_record(
        actor=follow_up.actor,
        organization_id=follow_up.org,
        action=follow_up.label,
        via=via,
        outcome=outcome,
        error=None if error is None else type(error).__name__,
        client_address=client_address,
    )
    try:
        # A cancellation must not lose the entry.
        await write_entry(sink.record(entry), error, unknown=outcome == "unknown", what=f"The audit entry of {follow_up.label!r} (organization {follow_up.org})")
    except Exception:
        # The action's own error, and the follow-ups after this one, stand.
        logger.exception("Could not audit follow-up %r", follow_up.label)


async def _release_request(held: Held | None = None) -> Held | None:
    """Return the REST request's connection once the action is over and audited (see
    `bast.hooks.SessionProvider.release_request`): nothing after it, the events above all, holds it. Returns the
    cancellation held back: `held`, or one that came meanwhile. The close waits for an entry still being written on that
    connection, so a cancelled call waits for it only as long as for the rest (`finish`)."""
    provider = get_hooks().session
    if provider is None:
        return held
    if held is not None:
        return await finish(provider.release_request(), held, what="Returning a request's connection")
    try:
        # Not shielded here: the provider shields its own close (one task per request, not two).
        await provider.release_request()
    except asyncio.CancelledError as error:
        return Held(error)
    return None


async def load_records(spec: ActionSpec, validated: Any) -> dict[str, Any]:
    """Framework-internal (the pipeline, and `Job.dispatch`'s policy check): every record parameter's record (None for an optional one not given), through the record hook."""
    if not spec.record_params:
        return {}
    loader = get_hooks().records
    if loader is None:
        raise ConfigurationError(f"Action {spec.name} takes record parameters: this needs the 'database' feature")
    wanted: dict[str, Any] = {param: getattr(validated, f"{param}_id") for param in spec.record_params}
    loaded = await loader.load(spec, {param: id_ for param, id_ in wanted.items() if id_ is not None})
    return {param: None if id_ is None else loaded[param] for param, id_ in wanted.items()}


def _record_id(result: Any) -> int | None:
    """The id of a returned record (models are loaded only with the `database` feature)."""
    return getattr(result, "id", None) if is_model_instance(result) else None


async def record_audit(
    spec: ActionSpec,
    actor: Actor,
    organization_id: int | None,
    via: Via,
    record_id: int | None,
    inputs: dict[str, Any],
    outcome: AuditOutcome,
    error: str | None,
    *,
    force: bool = False,
    credential: str | None = None,
    chunks: int | None = None,
    client_address: str | None = None,
    cause: BaseException | None = None,
) -> None:
    """Framework-internal (the pipeline, and the job runner for attempts stopped before the run):
    hand one entry to the audit hook, if the action mutates, audits its reads, or `force`. Shielded.
    `chunks` is the committed-chunk count of a job's `ctx.chunks` loop (None without one).
    `client_address` is the caller's address after the trusted proxies (None for a job). `cause` is what ended the
    call: a cancelled one waits for the entry only so long (`write_entry`)."""
    if not (spec.mutates or spec.audit_reads or force):
        return
    if get_hooks().audit is None:
        return  # nothing would be recorded: no shielded task for it
    # Shielded: cancelling the caller mid-write must not lose the entry.
    await write_entry(
        _write_audit(spec, actor, organization_id, via, record_id, inputs, outcome, error, credential, chunks, client_address),
        cause,
        unknown=outcome == "unknown",
        what=f"The audit entry of {spec.name} (organization {organization_id}, record {record_id})",
    )


async def _record_committed(
    spec: ActionSpec,
    actor: Actor,
    organization_id: int | None,
    via: Via,
    record_id: int | None,
    inputs: dict[str, Any],
    outcome: AuditOutcome,
    error: str | None,
    *,
    force: bool,
    credential: str | None,
    chunks: int | None,
    client_address: str | None,
    held: Held | None,
) -> Held | None:
    """`record_audit` for an action that has committed: a cancellation waits for the entry, as its events are still to
    go out. The one held back (`finish`)."""
    if not (spec.mutates or spec.audit_reads or force) or get_hooks().audit is None:
        return held
    return await finish(
        _write_audit(spec, actor, organization_id, via, record_id, inputs, outcome, error, credential, chunks, client_address),
        held,
        what=f"The audit entry of {spec.name} (organization {organization_id}, record {record_id})",
    )


async def _write_audit(
    spec: ActionSpec,
    actor: Actor,
    organization_id: int | None,
    via: Via,
    record_id: int | None,
    inputs: dict[str, Any],
    outcome: AuditOutcome,
    error: str | None,
    credential: str | None,
    chunks: int | None,
    client_address: str | None,
) -> None:
    sink = get_hooks().audit
    if sink is None:
        return
    await sink.record(
        audit_record(
            actor=actor,
            organization_id=organization_id,
            action=spec.name,
            via=via,
            record_id=record_id,
            inputs=inputs,
            spec=spec,
            outcome=outcome,
            error=error,
            credential=credential,
            chunks=chunks,
            client_address=client_address,
        )
    )


_CLIENT_DOORS: Final = ("rest", "graphql", "tool", "websocket", "page")
"""The doors whose callers send a decimal-taking action's input: each `Decimal` in it is checked against the limit
(`serialization.DECIMAL_TEXT_MOST`). REST, MCP and the realtime WebSocket's `call` read its JSON exactly
(`bast._json.exact_input`), which leaves a `JsonNumber` only where validation may see the number itself; no other
door or caller hands an action a `JsonNumber`. A job's or code's input is the app's own: not walked."""


class _TooLong(Exception):  # noqa: N818  (not an error a caller sees: the walk's way out, with where)
    """A `Decimal` past the limit, met by `_plain_floats`: `where` holds its location, innermost first."""

    def __init__(self) -> None:
        super().__init__()
        self.where: list[str | int] = []


def _read_numbers(validated: BaseModel) -> tuple[str | int, ...] | None:
    """`_plain_floats` on a validated input, in place: None, or, for a `Decimal` longer than the limit written out,
    where it is (outermost first), and no part of it."""
    try:
        _plain_floats(validated)
    except _TooLong as exc:
        return tuple(reversed(exc.where))
    return None



def _input_name(model: type[BaseModel], name: str) -> str:
    """The key a client sends for `model`'s field `name`: its validation alias or alias when it is a plain name, else
    `name` (a model's extra field, or an alias path)."""
    info = model.model_fields.get(name)
    if info is None:
        return name
    alias = info.validation_alias if isinstance(info.validation_alias, str) else info.alias
    return alias if isinstance(alias, str) else name


DECIMAL_TOO_LONG: Final = f"A Decimal is at most {DECIMAL_TEXT_MOST} characters written out, without an exponent"


_LEAVES: Final = frozenset({str, int, bool, float, type(None), bytes})
"""The types `_plain_floats` returns at once: nothing in them to read (a `JsonNumber` is a float subclass, not one)."""


def _too_long(value: Decimal) -> bool:
    """Whether `value` is longer than the limit written out: by its `str` when that has no exponent (then it is the
    text itself, `bast.serialization.decimal_text`), else counted from that `str` and `adjusted()`, inline (it runs
    for each `Decimal` of an input: no call, no `as_tuple()`, and the value never written). `str` keeps an exponent
    past six leading zeros, where the text is the mantissa's characters (the sign and any point), `-adjusted()` more
    (the `0` and the zeros before the digits) and a point if the mantissa has none; or for a positive exponent,
    where it is `adjusted() + 1` figures and the sign, or `0` for a zero."""
    text = str(value)
    if "E" in text:
        at = text.index("E")
    elif "e" in text:  # a context with `capitals=0`
        at = text.index("e")
    else:
        return len(text) > DECIMAL_TEXT_MOST
    adjusted = value.adjusted()
    if adjusted < 0:
        return at - adjusted + ("." not in text) > DECIMAL_TEXT_MOST
    if adjusted + 2 <= DECIMAL_TEXT_MOST:  # at most the figures and a sign
        return False
    sign = text[0] == "-"
    return not (at - sign == 1 and text[sign] == "0") and adjusted + 1 + sign > DECIMAL_TEXT_MOST


def _plain_floats(value: Any) -> Any:
    """`value` with each `JsonNumber` left in it (where the input takes anything, under a union or a validator that
    sees the number: `bast._json.exact_input`) made the
    plain float `loads` reads, in place in models, dataclasses, dicts, lists and deques; a tuple or a set is made
    again (a named tuple from its fields; another subclass is walked and left as it is). A `float` field already
    holds a plain float, and a `Decimal` its number exactly: one longer than `DECIMAL_TEXT_MOST` written out, a
    dict key included, raises `_TooLong` (its length computed, never written: `_too_long`)."""
    kind: type[Any] = type(cast(object, value))
    if kind in _LEAVES:
        return value
    if kind is JsonNumber:
        return float(value)
    if kind is Decimal or isinstance(value, Decimal):
        if _too_long(value):
            raise _TooLong
        return value
    key: str | int = ""
    try:
        if isinstance(value, BaseModel):
            fields: dict[str, Any] = value.__dict__  # pyright: ignore[reportAssignmentType]  # a model's, a dict
            for key, item in fields.items():
                kind = type(item)  # pyright: ignore[reportUnknownVariableType]  # of any value
                if kind is Decimal:  # most fields are a leaf or a `Decimal`: no call for them
                    if _too_long(item):
                        raise _TooLong
                elif kind not in _LEAVES:
                    fields[key] = _plain_floats(item)
            extra = value.__pydantic_extra__
            if extra:
                for key, item in extra.items():
                    extra[key] = _plain_floats(item)
        elif isinstance(value, dict):
            mapping = cast(dict[Any, Any], value)
            for found in mapping:  # a key is never a `JsonNumber` (JSON keys are strings): only its length is read
                if isinstance(found, Decimal) and _too_long(found):
                    key = "[key]"  # where Pydantic puts a key's error, without the key itself
                    raise _TooLong
            for key, item in mapping.items():
                if type(item) not in _LEAVES:
                    mapping[key] = _plain_floats(item)
        elif isinstance(value, list):
            items = cast(list[Any], value)
            for key, item in enumerate(items):
                kind = type(item)  # pyright: ignore[reportUnknownVariableType]  # of any value
                if kind is Decimal:  # a `list[Decimal]`: no call for each
                    if _too_long(item):
                        raise _TooLong
                elif kind not in _LEAVES:
                    items[key] = _plain_floats(item)
        elif isinstance(value, deque):  # filled again, in place: indexing a deque is not O(1)
            queued = cast(deque[Any], value)
            made: list[Any] = []
            for key, item in enumerate(queued):
                made.append(_plain_floats(item))
            queued.clear()
            queued.extend(made)
        elif isinstance(value, tuple | set | frozenset):
            made = []
            for key, item in enumerate(cast(tuple[Any, ...], value)):
                made.append(_plain_floats(item))
            if kind in (tuple, set, frozenset):
                return cast(Any, kind(made))
            make = getattr(kind, "_make", None)  # a named tuple
            if callable(make):
                return make(made)
            # Another subclass under `Any` keeps its `JsonNumber`s: harmless, each equal to the float `loads` reads.
        elif dataclasses.is_dataclass(value) and not isinstance(value, type):
            for field in dataclasses.fields(value):
                key = field.name
                object.__setattr__(value, key, _plain_floats(getattr(value, key)))
    except _TooLong as exc:
        if isinstance(value, BaseModel) and isinstance(key, str):  # the name the client sent: an alias, if it has one
            exc.where.append(_input_name(type(value), key))
        elif isinstance(value, dict):  # a JSON object's key is text, whatever the validated key's type
            exc.where.append(str(key))
        else:
            exc.where.append(key)
        raise
    return cast(Any, value)
