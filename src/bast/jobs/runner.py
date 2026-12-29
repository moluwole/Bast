"""Running one reserved job: check its envelope, look its actor up again, run it through the
pipeline, and settle it (acknowledged, retried or parked).

What becomes of a run:

- a signature missing or wrong (APP_KEY set): parked "failed", error "EnvelopeRejected", never run
  and nothing looked up (see `bast.jobs.envelope`); no status is built from its unchecked content;
- signed with a configured key that is not APP_KEY (staged or previous, during a rotation): run as
  usual, and re-signed with APP_KEY first, so a retry or a park stores it on the current key;
- it has already been delivered more than `retries` + 1 times (every earlier delivery's worker
  died or hung without settling it, so no failure was ever counted): parked "failed", error
  "AttemptsExhausted", and audited "failed", never run;
- a feature it `requires` is off in this worker's app (or one it is `excluded_by` is on): parked
  "failed", error "ConfigurationError", and audited "failed" as the system actor "jobs" (the actor
  is never looked up), never run and not retried;
- the actor no longer exists, is inactive, or has left the organization (Unauthenticated or
  PolicyDenied while looking it up again): audited "denied", parked "denied", not retried;
- the actor cannot be looked up in this app, or the run hits a ConfigurationError (a read-only
  job that writes, say): audited "failed", parked "failed", not retried: retrying cannot fix
  configuration (ruling R5; `jobs:retry` once it is fixed);
- the job's policy refuses the actor (PolicyDenied): parked "denied", not retried;
- its sealed (secret) inputs do not open (no configured key opens them, or they were sealed for
  another job), or its inputs no longer validate: parked "failed", error "InvalidInput", and audited
  "failed", never run and not retried; a record they name is gone (NotFound): parked "failed", not
  retried: the same signed inputs would fail the same way;
- it raises a `NotRetryable` error (a mail the provider refused for good): parked "failed" at once,
  whatever retries it has left;
- any other error, its time limit included (TimeoutError): retried with backoff while it has
  retries left, else parked "failed". A limit met while the run commits counts only when the commit is not
  saved, or the database does not say in time (audited "unknown", and retried though it may be saved);
- cancelled from outside once its work was committed: settled "succeeded", then the cancellation goes on;
- otherwise "succeeded", and acknowledged.

Settling is fenced on the delivery (see `bast.jobs.drivers`), and the finished status is written in
the same step: a worker whose job was meanwhile delivered again to another worker (it ran past its
time limit plus the visibility margin) changes nothing, and logs "stale delivery".

The run itself (`run_action`, via "job") writes the attempt's one audit entry; the denials and
failures above that stop a run before it starts are audited here instead, so every attempt has
exactly one. One that parks the job is audited only once the fenced park has succeeded: a worker
that stalled and lost the delivery to another (which parks and audits it) writes nothing. The
trade: a worker that dies, or whose audit write fails, between the park and the audit leaves that
parked job without an entry (the failed write is logged by the worker loop), where auditing first
would have risked a duplicate. `error` is always a class name, never a message.

Every job parked "failed" is one line at error level, and one error event (`bast.error_reports`); a
"denied" one is neither, as at the other doors. An unexpected error is logged at each attempt with its
traceback (never the job's inputs; the traceback itself can hold values, as in the REST door's log),
and is an event only at the last attempt. Any other failure is logged by its class alone, once the
fenced park has succeeded, so a stale delivery adds no line.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any, Final, Literal

from pydantic import ValidationError

from bast._context import Actor, Held, finish, system
from bast.actions import ActionSpec, registry, runs_with
from bast.actors import resolve_actor
from bast.errors import (
    ConfigurationError,
    InvalidInput,
    LoggedError,
    NotFound,
    NotRetryable,
    PolicyDenied,
    Unauthenticated,
    logged,
)
from bast.hooks import OrganizationNotFound, get_hooks
from bast.jobs.drivers import QueueDriver
from bast.jobs.envelope import REJECTED, Envelope, JobStatus, check_signature, clean, sign
from bast.jobs.job import Job
from bast.jobs.runtime import running_job, status_of
from bast.jobs.sealed import unseal
from bast.pipeline import CancelledOnceDone, record_audit, run_action
from bast.uploads.resolve import stored_audit_forms
from bast.uploads.upload import JOB_CONTEXT

logger = logging.getLogger("bast.jobs")

MAX_BACKOFF: Final = 3600.0
EXHAUSTED: Final = "AttemptsExhausted"
"""The error of a job parked for having been delivered more times than it may be."""
WORKER_ACTOR: Final = system("jobs")
"""Who the audit entry names for a job stopped before its actor is looked up (a feature it needs is off)."""


async def run_one(
    driver: QueueDriver, envelope: Envelope, *, clock: Callable[[], float] = time.time
) -> JobStatus | None:
    """Run `envelope`, reserved from `driver`, and settle it; `clock` gives the finishing time.

    Returns the status the job was acknowledged with when it succeeded (what the driver now stores),
    else None: a retry, a park or a stale delivery, whose stored status the driver built."""
    signature = check_signature(envelope)
    if signature == "rejected":
        await _park(driver, envelope, "failed", REJECTED, trusted=False)
        return None
    if signature == "other":
        # Signed with a staged or previous key: whatever writes it again from here on (a retry, a
        # park) stores it signed with the current one. Only the signature changes, and the driver
        # fences on the delivery, which the signature does not cover.
        envelope = sign(envelope)
    spec = _job_spec(envelope.name)
    if spec is None:
        await _park(driver, envelope, "failed", ConfigurationError.__name__)
        return None

    if envelope.attempt > envelope.max_retries:  # attempt 0 is the first run: retries + 1 runs at most
        await _park_audited(driver, spec, envelope, "failed", EXHAUSTED)
        return None
    if not runs_with(spec, get_hooks().features):  # queued by an app with a feature this one lacks
        await _park_audited(driver, spec, envelope, "failed", ConfigurationError.__name__, actor=WORKER_ACTOR)
        return None

    status = await status_of(driver, envelope)
    running = replace(status, state="running", attempts=envelope.attempt + 1, error=None)
    if not await driver.update_status(envelope, running):
        _stale(envelope)  # delivered again elsewhere before this worker started: not run here
        return None

    try:
        actor = await resolve_actor(envelope.actor)
    except (Unauthenticated, PolicyDenied) as exc:
        await _park_audited(driver, spec, envelope, "denied", type(exc).__name__)
        return None
    except ConfigurationError as exc:
        await _park_audited(driver, spec, envelope, "failed", exc)
        return None
    except Exception as exc:
        if await _failed(driver, spec, envelope, exc):
            await _audit(spec, envelope, "failed", type(exc).__name__)
        return None
    inputs: dict[str, Any] = {}
    refused = False
    try:
        inputs = _inputs_of(envelope)
        # The one place besides `run_action(via="job")` that allows an upload's stored form.
        spec.input_model.model_validate(inputs, context={JOB_CONTEXT: True})
    except (ValueError, ValidationError):  # sealed inputs that do not open, or inputs that no longer validate
        refused = True
    if refused:  # parked outside the `except`: a failure here must not carry the inputs as its __context__
        await _park_audited(driver, spec, envelope, "failed", InvalidInput.__name__)
        return None

    stopped: CancelledOnceDone | None = None
    try:
        with running_job(driver, envelope, running) as job:
            try:
                await run_action(
                    spec,
                    inputs,
                    actor=actor,
                    organization_id=envelope.organization_id,
                    via="job",
                    timeout=envelope.timeout,
                    audited_inputs=None if envelope.sealed is None else envelope.inputs,
                )
            except CancelledOnceDone as exc:  # its work is saved: settled first, or it would be run again
                stopped = exc
    except (PolicyDenied, OrganizationNotFound) as exc:  # an organization argument naming another: refused
        await _park(driver, envelope, "denied", type(exc).__name__)
        return None
    except (NotFound, InvalidInput, ConfigurationError) as exc:  # trying again would fail the same way
        await _park(driver, envelope, "failed", exc)
        return None
    except Exception as exc:
        if isinstance(exc, NotRetryable):  # the job's own error says retrying cannot help
            await _park(driver, envelope, "failed", exc)
            return None
        await _failed(driver, spec, envelope, exc)
        return None
    # The status this worker last stored (the running one, with any progress since): only the holder
    # of the delivery writes it, so it is not read back.
    succeeded = replace(job.status, state="succeeded", finished_at=clock())
    if stopped is not None:
        await finish(_succeed(driver, spec, envelope, succeeded), Held(stopped), what=f"Settling job {envelope.job_id}")
        raise stopped
    return succeeded if await _succeed(driver, spec, envelope, succeeded) else None


async def _succeed(driver: QueueDriver, spec: ActionSpec, envelope: Envelope, succeeded: JobStatus) -> bool:
    """Acknowledge a job that succeeded; False if this worker no longer holds its delivery."""
    if not await driver.ack(envelope, status=succeeded):
        _stale(envelope)
        return False
    await _settled(spec, envelope, True)
    return True


async def _failed(driver: QueueDriver, spec: ActionSpec, envelope: Envelope, exc: Exception) -> bool:
    """Retry the job with backoff while it has retries left, else park it; False if this worker no
    longer holds its delivery (nothing changed)."""
    error = type(exc).__name__
    retries_left = envelope.attempt < envelope.max_retries
    logger.error(
        "Job %s (id %s) attempt %d failed: %s",
        spec.name, envelope.job_id, envelope.attempt + 1, error, exc_info=exc,
        extra=_logged(exc, spec.name, envelope, report=not retries_left),
    )  # fmt: skip
    if retries_left:
        status = await status_of(driver, envelope)
        retried = await driver.retry(
            envelope, delay=backoff(spec, envelope.attempt + 1), status=replace(status, state="retrying", error=error)
        )
        if not retried:
            _stale(envelope)
        return retried
    return await _park(driver, envelope, "failed", error, log=False)


async def _park(
    driver: QueueDriver,
    envelope: Envelope,
    state: Literal["failed", "denied"],
    error: Exception | str,
    *,
    trusted: bool = True,
    log: bool = True,
) -> bool:
    """Park the job; False (logged as stale) if this worker no longer holds its delivery. A job parked "failed" is
    then logged, unless its caller did (`log`), and a trusted envelope's job is told its fate is final
    (`Job.settled`). `error` is what stopped it, or its name where there is no exception."""
    name = error if isinstance(error, str) else type(error).__name__
    if not await driver.park(envelope, state=state, error=name, trusted=trusted):
        _stale(envelope)
        return False
    if state == "failed" and log:
        _log_parked(envelope, error, name, trusted=trusted)
    if trusted and (spec := _job_spec(envelope.name)) is not None:
        await _settled(spec, envelope, False)
    return True


def _log_parked(envelope: Envelope, error: Exception | str, error_name: str, *, trusted: bool) -> None:
    """The one line of a job that failed for good, by the error's class: its message can quote the inputs."""
    if not trusted:  # nothing in the envelope can be believed, its name and id included
        logger.error("A job with a missing or wrong signature was refused: %s", error_name, extra=logged(error, via="job"))
        return
    job = envelope.name if _job_spec(envelope.name) is not None else "unknown"
    logger.error(
        "Job %s (id %s) failed and will not be retried: %s",
        job, clean(envelope.job_id), error_name, extra=_logged(error, job, envelope),
    )  # fmt: skip


def _logged(error: Exception | str, job: str, envelope: Envelope, *, report: bool = True) -> dict[str, LoggedError]:
    """`logged`, with what an error event says of the job: it is no longer the running one when its error is logged.
    With no APP_KEY nothing vouches for the id: it is made fit for one line."""
    return logged(
        error, report=report, via="job", job=job, job_id=clean(envelope.job_id), attempt=envelope.attempt + 1
    )


async def _settled(spec: ActionSpec, envelope: Envelope, succeeded: bool) -> None:
    """`Job.settled` for the job's final outcome; its failure is logged by type, and changes nothing here."""
    try:
        await getattr(spec.action_cls, "settled")(envelope.inputs, succeeded)
    except Exception as exc:
        logger.error(
            "Job %s (id %s): settling its outcome failed: %s", spec.name, envelope.job_id, type(exc).__name__,
            extra=_logged(exc, spec.name, envelope),
        )  # fmt: skip


async def _park_audited(
    driver: QueueDriver,
    spec: ActionSpec,
    envelope: Envelope,
    state: Literal["failed", "denied"],
    error: Exception | str,
    *,
    actor: Actor | None = None,
) -> None:
    """Park a job stopped before its run, then audit the attempt: only if the park went through,
    so a stale delivery (settled, and audited, by its current holder) adds no second entry."""
    if await _park(driver, envelope, state, error):
        name = error if isinstance(error, str) else type(error).__name__
        await _audit(spec, envelope, state, name, actor=actor)


def _inputs_of(envelope: Envelope) -> dict[str, Any]:
    """The inputs the job runs with: its sealed inputs opened (APP_KEY, APP_KEY_NEXT, then each
    APP_KEY_PREVIOUS), or its plain `inputs` when nothing was sealed. ValueError (never quoting the
    sealed text, a key or a value) when they do not open, no usable APP_KEY to try included."""
    if envelope.sealed is None:
        return envelope.inputs
    try:
        return unseal(envelope.sealed, name=envelope.name, job_id=envelope.job_id)
    except ConfigurationError:
        pass
    raise ValueError("The job's sealed inputs cannot be opened: no usable APP_KEY")  # with no __context__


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


async def _audit(
    spec: ActionSpec,
    envelope: Envelope,
    outcome: Literal["denied", "failed"],
    error: str,
    *,
    actor: Actor | None = None,
) -> None:
    """The entry for an attempt stopped before the run (which audits itself): as `actor`, by
    default the stored actor with no roles, since it could not be looked up or the run never started."""
    first = next(iter(spec.record_params), None)
    record_id: Any = None if first is None else envelope.inputs.get(f"{first}_id")
    await record_audit(
        spec,
        actor if actor is not None else Actor(type=envelope.actor.type, id=envelope.actor.id),
        envelope.organization_id,
        "job",
        record_id if isinstance(record_id, int) and not isinstance(record_id, bool) else None,
        _without_uploads(spec, envelope.inputs),
        outcome,
        error,
    )


def _without_uploads(spec: ActionSpec, inputs: dict[str, Any]) -> dict[str, Any]:
    """`inputs` with each upload input shown as where its file is (`stored_audit_forms`), never as
    the envelope's own form."""
    return {**inputs, **stored_audit_forms(spec, inputs)}
