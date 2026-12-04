"""The single action pipeline: every door (REST, GraphQL, tools, internal calls) runs actions here.

Order: validate the input, open a context (read-only for an action declared `mutates = False`;
with a session when the `database` feature is on), load the record parameters (org-scoped, through
the record hook), check the policy against the first record parameter's record, run `handle`,
render the result (when the door asks for it), commit, audit, then dispatch the emitted events.
A door that turns the result into its answer anyway (REST: JSON bytes) passes `render`: pending
changes are flushed (as the commit would, under the same checks), then the result is rendered
inside the action's context, before its transaction ends, so the records it holds are dropped
before the commit is awaited rather than kept alive across it. A result that cannot be rendered
fails the action like any other error in it (rolled back, audited "failed"). The audit entry is written only after the action's context has exited, committed
or rolled back (ruling R11), so it never competes with the action's own transaction; events are
dispatched only after a successful action has been audited. Inside a REST request the request's
session is released once the action is audited (succeeded, failed or denied), so neither event
handlers nor anything else after the audit hold its connection.

What is audited (when the action mutates, or opts in with `audit_reads`): a completed action as
"succeeded"; a PolicyDenied (at any point) as "denied"; any other exception, cancellation
included, as "failed" with its class name. A non-mutating action that attempts a write is refused
(ConfigurationError) and audited as "failed" even without `audit_reads`. Invalid input and a record that is not found while
loading are not audited: nothing was attempted yet. Audit entries go to the audit hook (`bast.hooks`); with none installed nothing is audited. Audit
writes are shielded from cancellation. Database errors escaping the action are never shown to
callers: the session provider's `translate_error` turns constraint and data errors into InvalidInput.
"""

import asyncio
import logging
from collections.abc import Callable, Mapping
from typing import Any, Literal

from pydantic import ValidationError

from bast import policies
from bast._lazy import is_model_instance
from bast.actions import ActionSpec, runs_with
from bast._context import Actor, Context, Via, context, open_context
from bast.errors import BastError, ConfigurationError, InvalidInput, NotFound, PolicyDenied
from bast.events import dispatch
from bast.hooks import AuditRecord, get_hooks

type _Phase = Literal["load", "run"]

logger = logging.getLogger(__name__)


def _ensure_available(spec: ActionSpec, features: frozenset[str]) -> None:
    """Refuse an action the app does not serve (its `requires` off, or an `excluded_by` on), as the doors do."""
    if runs_with(spec, features):
        return
    missing = [name for name in spec.requires if name not in features]
    if missing:
        raise ConfigurationError(f"{spec.name} needs the '{missing[0]}' feature")
    present = next(name for name in spec.excluded_by if name in features)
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
) -> Any:
    """Run the action described by `spec` for `actor` in `organization_id`; return what `handle`
    returns, or with `render`, `render(` that `)`, computed inside the action's context before its
    transaction ends (the audit entry still records the id of the record `handle` returned).

    With `timeout` (seconds), an action not done in time is cancelled, rolled back, and fails with
    TimeoutError (audited as such): the job worker's time limit."""
    _ensure_available(spec, get_hooks().features)
    try:
        validated = spec.input_model.model_validate(dict(raw_input))
    except ValidationError as exc:
        # Neither the submitted values nor exception objects are echoed back: only where and why.
        details = exc.errors(include_url=False, include_context=False, include_input=False)
        raise InvalidInput(details=details) from None
    # The audited inputs, as received (dumped before `handle` can touch them); with no audit
    # sink nothing is ever recorded, so nothing is dumped.
    inputs: dict[str, Any] = {} if get_hooks().audit is None else validated.model_dump(mode="json")
    record_fields = {f"{param}_id" for param in spec.record_params}
    values = {name: getattr(validated, name) for name in type(validated).model_fields if name not in record_fields}

    # The policy and the audit concern the first record parameter only (the spec's resource), even
    # when it is optional and absent. Further record parameters are org-scoped but not policy-checked.
    first_param = next(iter(spec.record_params), None)
    record_id: int | None = None if first_param is None else getattr(validated, f"{first_param}_id")
    phase: _Phase = "load"
    result: Any = None
    events: list[tuple[str, Any]] = []
    opened: Context | None = None
    try:
        try:
            # A non-mutating action runs read-only: it cannot write unaudited. The pipeline audits
            # the action itself, so the context does not record an entry of its own. Inside a REST
            # request it runs on the request's session, in the caller lookup's transaction, and
            # ends that transaction where its own would end.
            async with (
                asyncio.timeout(timeout),
                open_context(
                    actor=actor,
                    org=organization_id,
                    via=via,
                    label=spec.name,
                    defer_events=True,
                    read_only=not spec.mutates,
                    audit_writes=False,
                    join_request="finish",
                ) as ctx,
            ):
                opened = ctx
                events = ctx.pending_events
                records = await load_records(spec, validated)
                phase = "run"
                first = None if first_param is None else records[first_param]
                await policies.check(spec.policy, actor, first)
                handle = getattr(spec.action_cls(), "handle")
                result = await handle(ctx, **records, **values)
                if render is not None:
                    if ctx.has_session:
                        # What the commit would write is written now, under the same checks, so
                        # the answer shows the stored rows (ids, timestamps, onupdate values).
                        await ctx.session.flush()
                    rendered = render(result)
                    if record_id is None:  # only once rendered: a failed render rolls the row back
                        record_id = _record_id(result)
                    result = rendered
        except Exception as exc:
            # A unique/foreign-key/check violation or a value the database rejects: the caller's
            # input, but never the database's message, which can quote table names and values.
            provider = get_hooks().session
            translated = None if provider is None else provider.translate_error(exc)
            if translated is None:
                raise
            raise translated from exc
    except PolicyDenied as exc:
        await _run_follow_ups(exc)
        await record_audit(spec, actor, organization_id, via, record_id, inputs, "denied", type(exc).__name__)
        await _release_request()
        raise
    except BaseException as exc:  # CancelledError too: a mutating action never goes unaudited
        await _run_follow_ups(exc)
        # A job's every attempt is audited, a record gone by the time it runs included.
        if phase == "run" or via == "job" or not isinstance(exc, NotFound | InvalidInput):
            # A read-only action that tried to write is audited too, whatever its audit settings.
            attempted = opened is not None and opened.write_refused
            await record_audit(
                spec, actor, organization_id, via, record_id, inputs, "failed", type(exc).__name__, force=attempted
            )
        await _release_request()
        raise
    if record_id is None:
        record_id = _record_id(result)
    # Committed: audit first, then events, so a slow or cancelled handler cannot cost the entry.
    await record_audit(spec, actor, organization_id, via, record_id, inputs, "succeeded", None)
    await _release_request()
    await dispatch(events)
    return result


async def _run_follow_ups(exc: BaseException) -> None:
    """The work a failing action's error carries (`BastError.after_rollback`), each in a context of its
    own: the action's context has been rolled back by now, so it holds no locks and nothing it wrote is
    kept. A failing piece is logged (its context audits it as failed); the action's error stands."""
    if not isinstance(exc, BastError):
        return
    for follow_up in exc.follow_ups:
        try:
            async with context(actor=follow_up.actor, org=follow_up.org, label=follow_up.label) as own:
                await follow_up.work(own)
        except Exception:
            logger.exception("Follow-up %r of a failed action failed", follow_up.label)


async def _release_request() -> None:
    """Return the REST request's connection once the action is over and audited (see
    `bast.hooks.SessionProvider.release_request`): nothing after it, the events above all, holds it."""
    provider = get_hooks().session
    if provider is not None:
        # Not shielded here: the provider shields its own close (one task per request, not two).
        await provider.release_request()


async def load_records(spec: ActionSpec, validated: Any) -> dict[str, Any]:
    """Framework-internal (the pipeline, and `Job.dispatch`'s policy check): every record parameter's record (None for an optional one not given), through the record hook."""
    if not spec.record_params:
        return {}
    loader = get_hooks().records
    if loader is None:
        raise ConfigurationError(f"Action {spec.name} takes record parameters: this needs the 'database' feature")
    wanted: dict[str, int | None] = {param: getattr(validated, f"{param}_id") for param in spec.record_params}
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
    outcome: Literal["succeeded", "denied", "failed"],
    error: str | None,
    *,
    force: bool = False,
) -> None:
    """Framework-internal (the pipeline, and the job runner for attempts stopped before the run):
    hand one entry to the audit hook, if the action mutates, audits its reads, or `force`. Shielded."""
    if not (spec.mutates or spec.audit_reads or force):
        return
    if get_hooks().audit is None:
        return  # nothing would be recorded: no shielded task for it
    # Shielded: cancelling the caller mid-write must not lose the entry.
    await asyncio.shield(_write_audit(spec, actor, organization_id, via, record_id, inputs, outcome, error))


async def _write_audit(
    spec: ActionSpec,
    actor: Actor,
    organization_id: int | None,
    via: Via,
    record_id: int | None,
    inputs: dict[str, Any],
    outcome: Literal["succeeded", "denied", "failed"],
    error: str | None,
) -> None:
    sink = get_hooks().audit
    if sink is None:
        return
    await sink.record(
        AuditRecord(
            actor=actor,
            organization_id=organization_id,
            action=spec.name,
            via=via,
            record_id=record_id,
            inputs=inputs,
            outcome=outcome,
            error=error,
        )
    )
