"""The single action pipeline: every door (REST, GraphQL, tools, internal calls) runs actions here.

Order: validate the input, open a context (read-only for an action declared `mutates = False`), load the record parameters (org-scoped), check the
policy against the first record parameter's record, run `handle`, commit, audit, then dispatch the
emitted events. The audit entry is written only after the action's context has exited, committed
or rolled back (ruling R11), so it never competes with the action's own transaction; events are
dispatched only after a successful action has been audited.

What is audited (when the action mutates, or opts in with `audit_reads`): a completed action as
"succeeded"; a PolicyDenied (at any point) as "denied"; any other exception, cancellation
included, as "failed" with its class name. A non-mutating action that attempts a write is refused
(ConfigurationError) and audited as "failed" even without `audit_reads`. Invalid input and a record that is not found while
loading are not audited: nothing was attempted yet. Audit writes are shielded from cancellation. Database errors escaping the action are never shown to callers; constraint
and data errors become InvalidInput.
"""

import asyncio
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import ValidationError
from sqlalchemy.exc import DataError, IntegrityError

from bast import audit, policies
from bast.actions import ActionSpec
from bast._context import Actor, Context, Via, open_context
from bast.errors import InvalidInput, NotFound, PolicyDenied
from bast.events import dispatch
from bast.models.base import Model

type _Phase = Literal["load", "run"]


async def run_action(
    spec: ActionSpec,
    raw_input: Mapping[str, Any],
    *,
    actor: Actor,
    organization_id: int | None,
    via: Via,
) -> Any:
    """Run the action described by `spec` for `actor` in `organization_id`; return what `handle` returns."""
    try:
        validated = spec.input_model.model_validate(dict(raw_input))
    except ValidationError as exc:
        # Neither the submitted values nor exception objects are echoed back: only where and why.
        details = exc.errors(include_url=False, include_context=False, include_input=False)
        raise InvalidInput(details=details) from None
    inputs: dict[str, Any] = validated.model_dump(mode="json")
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
            # the action itself, so the context does not record an entry of its own.
            async with open_context(
                actor=actor,
                org=organization_id,
                via=via,
                label=spec.name,
                defer_events=True,
                read_only=not spec.mutates,
                audit_writes=False,
            ) as ctx:
                opened = ctx
                events = ctx.pending_events
                records: dict[str, Model | None] = {}
                for param, model in spec.record_params.items():
                    wanted: int | None = getattr(validated, f"{param}_id")
                    records[param] = None if wanted is None else await model.find_or_fail(wanted)
                phase = "run"
                first = None if first_param is None else records[first_param]
                await policies.check(spec.policy, actor, first)
                handle = getattr(spec.action_cls(), "handle")
                result = await handle(ctx, **records, **values)
        except (IntegrityError, DataError) as exc:
            # A unique/foreign-key/check violation or a value the database rejects: the caller's
            # input, but never SQLAlchemy's message, which can quote table names and values.
            raise InvalidInput("The request conflicts with existing data or contains an invalid value") from exc
    except PolicyDenied as exc:
        await _audit(spec, actor, organization_id, via, record_id, inputs, "denied", type(exc).__name__)
        raise
    except BaseException as exc:  # CancelledError too: a mutating action never goes unaudited
        if phase == "run" or not isinstance(exc, NotFound | InvalidInput):
            # A read-only action that tried to write is audited too, whatever its audit settings.
            attempted = opened is not None and opened.write_refused
            await _audit(
                spec, actor, organization_id, via, record_id, inputs, "failed", type(exc).__name__, force=attempted
            )
        raise
    if record_id is None and isinstance(result, Model):
        record_id = getattr(result, "id", None)
    # Committed: audit first, then events, so a slow or cancelled handler cannot cost the entry.
    await _audit(spec, actor, organization_id, via, record_id, inputs, "succeeded", None)
    await dispatch(events)
    return result


async def _audit(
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
    if not (spec.mutates or spec.audit_reads or force):
        return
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
    await audit.record(
        ctx_actor=actor,
        organization_id=organization_id,
        action=spec.name,
        via=via,
        record_id=record_id,
        inputs=inputs,
        outcome=outcome,
        error=error,
    )
