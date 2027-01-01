"""The action middleware: one INTERNAL span per action a door runs, and the action duration.

`action_telemetry` is installed as feature action middleware, so every action a door runs (each REST request, each
GraphQL root field, each MCP tool call) passes through it; a job run does not (the job span covers it). The span is
named after the action and is a child of the current span, the request's HTTP span when there is one.

Attributes are the action's name, the door, the kind of caller (`bast.actor_type`) and the outcome; never the input,
the headers, the organization, the actor's id or an error's message. The outcome is

- `succeeded`;
- `denied`: the caller was refused (PolicyDenied, Unauthenticated);
- `invalid`: the input was refused (InvalidInput, NotFound);
- `failed`: any other Exception.

The outcome describes the action and the middleware inside it (the app's own action middleware), not feature
middleware outside it.

Only `failed` sets the span status to ERROR (no description, no recorded exception) and `error.type` (the class
name): a refusal is the caller's mistake, as a 4xx is, and is not an error to page anyone for. A BaseException that is
not an Exception (a cancellation: the client went away) is no outcome; it is re-raised with the status unset and no
duration point. Every error is re-raised unchanged.
"""

import time
from typing import Any

from opentelemetry.trace import SpanKind, Status, StatusCode

from bast._context import remember_span
from bast.errors import InvalidInput, NotFound, PolicyDenied, Unauthenticated
from bast.hooks import OrganizationNotFound
from bast.logging import current_span
from bast.middleware import ActionCall, CallNext
from bast.observability.telemetry import meter, tracer

_DENIED = (PolicyDenied, Unauthenticated, OrganizationNotFound)  # checked first: the last is a NotFound
_INVALID = (InvalidInput, NotFound)


async def action_telemetry(call: ActionCall, call_next: CallNext) -> Any:
    """Run the rest of the chain inside the action's span and record how long it took."""
    duration = meter().create_histogram(  # the SDK hands back the same instrument for the same name
        "bast.action.duration", unit="s", description="Seconds an action took to run"
    )
    started = time.perf_counter()
    with tracer().start_as_current_span(
        call.action,
        kind=SpanKind.INTERNAL,
        attributes={"bast.action": call.action, "bast.via": call.via, "bast.actor_type": call.actor.type},
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        outcome = "succeeded"
        try:
            return await call_next()
        except Exception as exc:
            outcome = _outcome(exc)
            if outcome == "failed":
                span.set_attribute("error.type", type(exc).__name__)  # the class only: the message can hold anything
                span.set_status(Status(StatusCode.ERROR))
                remember_span(exc, current_span())  # it is logged, and reported, once this span has ended
            raise
        except BaseException:  # a cancellation is no outcome of the action
            outcome = ""
            raise
        finally:
            if outcome:
                span.set_attribute("bast.outcome", outcome)
                duration.record(
                    time.perf_counter() - started,
                    {"bast.action": call.action, "bast.via": call.via, "bast.outcome": outcome},
                )


def _outcome(error: Exception) -> str:
    if isinstance(error, _DENIED):
        return "denied"
    if isinstance(error, _INVALID):
        return "invalid"
    return "failed"
