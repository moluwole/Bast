"""The single action pipeline: every door (REST, GraphQL, tools, internal calls) runs actions here.

Order: validate the input, open a context, load the record parameters (org-scoped), check the
policy against the first record, run `handle`, commit, then audit. The audit entry is written only
after the action's context has exited, committed or rolled back (ruling R11), so it never competes
with the action's own transaction.

What is audited (when the action mutates, or opts in with `audit_reads`): a completed action as
"succeeded"; a PolicyDenied as "denied"; any other exception after loading as "failed" with its
class name. Invalid input and a record that is not found while loading are not audited: nothing
was attempted yet. Database errors escaping the action are never shown to callers; constraint
and data errors become InvalidInput.
"""

from collections.abc import Mapping
from typing import Any, Literal

from pydantic import ValidationError
from sqlalchemy.exc import DataError, IntegrityError

from bast import audit, policies
from bast.actions import ActionSpec
from bast.context import Actor, Via, context
from bast.errors import InvalidInput, NotFound, PolicyDenied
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

    phase: _Phase = "load"
    record_id: int | None = None
    result: Any = None
    try:
        try:
            async with context(actor=actor, org=organization_id, via=via) as ctx:
                records: dict[str, Model | None] = {}
                first: Model | None = None
                for param, model in spec.record_params.items():
                    wanted: int | None = getattr(validated, f"{param}_id")
                    records[param] = None if wanted is None else await model.find_or_fail(wanted)
                    if first is None and wanted is not None:
                        first, record_id = records[param], wanted
                phase = "run"
                await policies.check(spec.policy, actor, first)
                handle = getattr(spec.action_cls(), "handle")
                result = await handle(ctx, **records, **values)
        except (IntegrityError, DataError) as exc:
            # A unique/foreign-key/check violation or a value the database rejects: the caller's
            # input, but never SQLAlchemy's message, which can quote table names and values.
            raise InvalidInput("The request conflicts with existing data or contains an invalid value") from exc
    except PolicyDenied as exc:
        if phase == "run":
            await _audit(spec, actor, organization_id, via, record_id, inputs, "denied", type(exc).__name__)
        raise
    except Exception as exc:
        if phase == "run" or not isinstance(exc, NotFound | InvalidInput):
            await _audit(spec, actor, organization_id, via, record_id, inputs, "failed", type(exc).__name__)
        raise
    if record_id is None and isinstance(result, Model):
        record_id = getattr(result, "id", None)
    await _audit(spec, actor, organization_id, via, record_id, inputs, "succeeded", None)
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
) -> None:
    if not (spec.mutates or spec.audit_reads):
        return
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
