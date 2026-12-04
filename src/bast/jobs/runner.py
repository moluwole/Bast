"""Running one reserved job: check its envelope, look its actor up again, run it through the
pipeline, and settle it (acknowledged, retried or parked).

What becomes of a run:

- a signature missing or wrong (APP_KEY set): parked "failed", error "EnvelopeRejected", never run
  and nothing looked up (see `bast.jobs.envelope`); no status is built from its unchecked content;
- it has already been delivered more than `retries` + 1 times (every earlier delivery's worker
  died or hung without settling it, so no failure was ever counted): audited "failed", parked
  "failed", error "AttemptsExhausted", never run;
- the actor no longer exists, is inactive, or has left the organization (Unauthenticated or
  PolicyDenied while looking it up again): audited "denied", parked "denied", not retried;
- the actor cannot be looked up in this app, or the run hits a ConfigurationError (a read-only
  job that writes, say): audited "failed", parked "failed", not retried: retrying cannot fix
  configuration (ruling R5; `jobs:retry` once it is fixed);
- the job's policy refuses the actor (PolicyDenied): parked "denied", not retried;
- its inputs no longer validate (InvalidInput), or a record they name is gone (NotFound): parked
  "failed", not retried: the same signed inputs would fail the same way;
- any other error, its time limit included (TimeoutError): retried with backoff while it has
  retries left, else parked "failed";
- otherwise "succeeded", and acknowledged.

Settling is fenced on the delivery (see `bast.jobs.drivers`), and the finished status is written in
the same step: a worker whose job was meanwhile delivered again to another worker (it ran past its
time limit plus the visibility margin) changes nothing, and logs "stale delivery".

The run itself (`run_action`, via "job") writes the attempt's one audit entry; the denials and
failures above that stop a run before it starts are audited here instead, so every attempt has
exactly one. `error` is always a class name, never a message.

An error that is retried or parked as "failed" for being unexpected is logged with its traceback
(never the job's inputs); the traceback itself can hold values, as in the REST door's log.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any, Final, Literal

from pydantic import ValidationError

from bast._context import Actor
from bast.actions import ActionSpec, registry
from bast.actors import resolve_actor
from bast.errors import ConfigurationError, InvalidInput, NotFound, PolicyDenied, Unauthenticated
from bast.jobs.drivers import QueueDriver
from bast.jobs.envelope import REJECTED, Envelope, verify
from bast.jobs.job import Job
from bast.jobs.runtime import running_job, status_of
from bast.pipeline import record_audit, run_action

logger = logging.getLogger("bast.jobs")

MAX_BACKOFF: Final = 3600.0
EXHAUSTED: Final = "AttemptsExhausted"
"""The error of a job parked for having been delivered more times than it may be."""


async def run_one(driver: QueueDriver, envelope: Envelope, *, clock: Callable[[], float] = time.time) -> None:
    """Run `envelope`, reserved from `driver`, and settle it; `clock` gives the finishing time."""
    if not verify(envelope):
        await _park(driver, envelope, "failed", REJECTED, trusted=False)
        return
    spec = _job_spec(envelope.name)
    if spec is None:
        await _park(driver, envelope, "failed", ConfigurationError.__name__)
        return

    if envelope.attempt > envelope.max_retries:  # attempt 0 is the first run: retries + 1 runs at most
        await _audit(spec, envelope, "failed", EXHAUSTED)
        await _park(driver, envelope, "failed", EXHAUSTED)
        return

    status = await status_of(driver, envelope)
    running = replace(status, state="running", attempts=envelope.attempt + 1, error=None)
    if not await driver.update_status(envelope, running):
        _stale(envelope)  # delivered again elsewhere before this worker started: not run here
        return

    try:
        actor = await resolve_actor(envelope.actor)
    except (Unauthenticated, PolicyDenied) as exc:
        await _audit(spec, envelope, "denied", type(exc).__name__)
        await _park(driver, envelope, "denied", type(exc).__name__)
        return
    except ConfigurationError as exc:
        await _audit(spec, envelope, "failed", type(exc).__name__)
        await _park(driver, envelope, "failed", type(exc).__name__)
        return
    except Exception as exc:
        await _audit(spec, envelope, "failed", type(exc).__name__)
        await _failed(driver, spec, envelope, exc)
        return
    try:
        spec.input_model.model_validate(envelope.inputs)
    except ValidationError:
        await _audit(spec, envelope, "failed", InvalidInput.__name__)
        await _park(driver, envelope, "failed", InvalidInput.__name__)
        return

    try:
        with running_job(driver, envelope):
            await run_action(
                spec,
                envelope.inputs,
                actor=actor,
                organization_id=envelope.organization_id,
                via="job",
                timeout=envelope.timeout,
            )
    except PolicyDenied as exc:
        await _park(driver, envelope, "denied", type(exc).__name__)
        return
    except (NotFound, InvalidInput, ConfigurationError) as exc:  # trying again would fail the same way
        await _park(driver, envelope, "failed", type(exc).__name__)
        return
    except Exception as exc:
        await _failed(driver, spec, envelope, exc)
        return
    status = await status_of(driver, envelope)
    if not await driver.ack(envelope, status=replace(status, state="succeeded", finished_at=clock())):
        _stale(envelope)


async def _failed(driver: QueueDriver, spec: ActionSpec, envelope: Envelope, exc: Exception) -> None:
    error = type(exc).__name__
    logger.error(
        "Job %s (id %s) attempt %d failed: %s", spec.name, envelope.job_id, envelope.attempt + 1, error, exc_info=exc
    )
    if envelope.attempt < envelope.max_retries:
        status = await status_of(driver, envelope)
        retried = await driver.retry(
            envelope, delay=backoff(spec, envelope.attempt + 1), status=replace(status, state="retrying", error=error)
        )
        if not retried:
            _stale(envelope)
    else:
        await _park(driver, envelope, "failed", error)


async def _park(
    driver: QueueDriver, envelope: Envelope, state: Literal["failed", "denied"], error: str, *, trusted: bool = True
) -> None:
    if not await driver.park(envelope, state=state, error=error, trusted=trusted):
        _stale(envelope)


def _stale(envelope: Envelope) -> None:
    """This worker no longer holds the job's delivery: what it would have settled is left alone."""
    logger.info("Job %s (id %s): stale delivery, left to its current holder", envelope.name, envelope.job_id)


def backoff(spec: ActionSpec, retry: int) -> float:
    """Seconds before retry number `retry` (1 for the first): `backoff * 2**(retry-1)`, at most an hour."""
    base: float = getattr(spec.action_cls, "backoff")
    return min(base * 2 ** (retry - 1), MAX_BACKOFF)


def _job_spec(name: str) -> ActionSpec | None:
    spec = registry.get(name)
    if spec is None or not issubclass(spec.action_cls, Job):
        return None
    return spec


async def _audit(spec: ActionSpec, envelope: Envelope, outcome: Literal["denied", "failed"], error: str) -> None:
    """The entry for an attempt stopped before the run (which audits itself): as the stored actor,
    with no roles, since it could not be looked up or the run never started."""
    first = next(iter(spec.record_params), None)
    record_id: Any = None if first is None else envelope.inputs.get(f"{first}_id")
    await record_audit(
        spec,
        Actor(type=envelope.actor.type, id=envelope.actor.id),
        envelope.organization_id,
        "job",
        record_id if isinstance(record_id, int) and not isinstance(record_id, bool) else None,
        envelope.inputs,
        outcome,
        error,
    )
