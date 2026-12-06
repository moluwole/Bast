"""`Job`: an action queued to run later, in a worker, as whoever queued it.

    class ImportCustomers(Job):
        \"\"\"Import customers from an uploaded file.\"\"\"

        policy = "customers.import"
        timeout = 600

        async def handle(self, ctx: Context, upload_id: int) -> None:
            ...

    job_id = await ImportCustomers.dispatch(upload_id=7)

A job is an action like any other (its policy applies, it runs in its caller's organization, every
attempt is audited, via "job"), but no door serves it: only `dispatch` queues it.
"""

import inspect
import json
import math
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, ClassVar, Final, cast

from pydantic import BaseModel, ValidationError

from bast import policies
from bast._context import Actor, Context, current_context, system
from bast.actions import Action, ActionSpec, runs_with, spec_for
from bast.actors import ActorRef, check_organizations_enabled, ref_of
from bast.errors import ConfigurationError, InvalidInput, MissingContextError
from bast.hooks import get_hooks
from bast.jobs.envelope import Envelope, sign
from bast.jobs.runtime import QUEUE_EVENT, runtime
from bast.pipeline import load_records
from bast.settings import get_settings
from bast.uploads.upload import JOB_CONTEXT, Upload

_DISPATCH_ARGUMENTS: Final = frozenset({"delay", "actor"})


class Job(Action, abstract=True):
    """Base class for jobs: an action with a docstring, a `policy` and `async def handle(self, ctx,
    ...)`, queued with `await MyJob.dispatch(**inputs)` and run by a worker.

    - `queue`: the queue it waits in.
    - `retries`: how many times a failed run is tried again; retry *n* waits `backoff * 2**(n-1)`
      seconds (at most an hour).
    - `timeout`: seconds a run may take before it is cancelled (and counts as failed, TimeoutError).
    - `payload_max_bytes`: the largest its inputs may be as compact UTF-8 JSON, for this job only;
      None (the default) uses the `JOB_PAYLOAD_MAX_BYTES` setting. Larger is refused when it is queued.

    A job needs the `jobs` feature (`requires` always includes it). `delay` and `actor` are
    `dispatch`'s own arguments, so a job cannot take inputs by those names.
    """

    internal: ClassVar[bool] = True
    queue: ClassVar[str] = "default"
    retries: ClassVar[int] = 3
    backoff: ClassVar[float] = 5.0
    timeout: ClassVar[float] = 300.0
    payload_max_bytes: ClassVar[int | None] = None

    def __init_subclass__(cls, *, abstract: bool = False, **kwargs: Any) -> None:
        handle = getattr(cls, "handle", None)
        if handle is not None:
            clash = sorted(_DISPATCH_ARGUMENTS & set(list(inspect.signature(handle).parameters)[2:]))
            if clash:
                raise ConfigurationError(
                    f"{cls.__name__}.handle cannot take {', '.join(clash)}: dispatch() uses those names"
                )
        cap: object = getattr(cls, "payload_max_bytes")  # a class body can set anything
        if cap is not None and (isinstance(cap, bool) or not isinstance(cap, int) or cap < 1):
            raise ConfigurationError(
                f"{cls.__name__}.payload_max_bytes must be a positive whole number of bytes or None"
            )
        if "jobs" not in cls.requires:
            cls.requires = ("jobs", *cls.requires)
        super().__init_subclass__(abstract=abstract, **kwargs)

    @classmethod
    async def dispatch(cls, *, delay: float = 0, actor: Actor | None = None, **inputs: Any) -> str:
        """Queue the job to run in `delay` seconds; return its id.

        The inputs are validated now, and so is `delay` (a finite number, 0 or more): InvalidInput,
        and nothing is queued. Inputs larger than the job's cap once encoded (`payload_max_bytes`,
        else `JOB_PAYLOAD_MAX_BYTES`) are a ConfigurationError, and nothing is queued (inside a
        context, the context rolls back as on any error). Inside a context (an action,
        `bast.context()`), a read-only one (an action declared `mutates = False`) cannot queue a job
        that mutates: ConfigurationError, refused like a write, and nothing is queued. The job's
        policy is checked now for the context's actor (with its record parameters loaded in the
        context): PolicyDenied here, and nothing is queued. It
        will run as that actor, in that organization, and is queued only once the context commits:
        if it rolls back, the job never existed. Outside any context it is queued at once, to run
        as `actor` (a system actor, "dispatch", by default) in no organization; its policy is
        checked when it runs.
        """
        if not math.isfinite(delay) or delay < 0:
            raise InvalidInput(f"delay must be a finite number of seconds, 0 or more, not {delay!r}")
        jobs = runtime()
        spec, validated, encoded = _prepare(cls, inputs)

        ctx = _active_context()
        if ctx is not None:
            if actor is not None:
                raise ConfigurationError("dispatch(actor=...) is only for dispatching outside a context")
            if ctx.read_only and spec.mutates:
                ctx.write_refused = True  # audited "failed" like any refused write
                raise ConfigurationError(
                    f"{ctx.label} is read-only: it cannot queue {spec.name}, which mutates"
                )
            records = await load_records(spec, validated)
            first = next(iter(records.values()), None)
            await policies.check(spec.policy, ctx.actor, first)
            ref = ref_of(ctx.actor, ctx.organization_id)
        else:
            ref = ref_of(actor if actor is not None else system("dispatch"), None)

        _check_upload_organizations(spec, validated, ref)
        envelope = _envelope(cls, spec.name, encoded, ref, delay)
        if ctx is not None:
            ctx.emit(QUEUE_EVENT, envelope)
        else:
            await jobs.enqueue(envelope)
        return envelope.job_id


@dataclass(frozen=True)
class Queued:
    """What `queue_as` did: the job's id, and whether it was queued now (False: a job with that id
    already existed, and was left as it is)."""

    job_id: str
    queued: bool


async def queue_as(
    job: type[Job], inputs: Mapping[str, Any], ref: ActorRef, *, job_id: str | None = None
) -> Queued:
    """Queue `job` at once, to run as `ref` (in its organization, if it names one).

    Its id is `job_id` if given, a random one otherwise. A job with that id that already exists is
    left as it is and nothing is queued (`Queued.queued` is False; see `QueueDriver.push`). So
    `job_id` must never come from untrusted input: whoever chooses it can stop a job from being
    queued, or learn whether one exists. The scheduler derives it from APP_KEY.

    The inputs are validated now (InvalidInput, and nothing is queued), and refused past the job's
    cap (`payload_max_bytes`, else `JOB_PAYLOAD_MAX_BYTES`: ConfigurationError, and nothing is queued).
    There is no context and no policy check here: the policy is checked when the job runs. A `ref`
    naming an organization in an app without `organizations` is a ConfigurationError.
    """
    jobs = runtime()
    spec, validated, encoded = _prepare(job, inputs)
    check_organizations_enabled(ref)
    _check_upload_organizations(spec, validated, ref)
    envelope = _envelope(job, spec.name, encoded, ref, 0, job_id=job_id)
    return Queued(envelope.job_id, await jobs.enqueue(envelope))


def _prepare(job: type[Job], inputs: Mapping[str, Any]) -> tuple[ActionSpec, BaseModel, dict[str, Any]]:
    """The job's spec, its inputs validated (InvalidInput), and those inputs as the envelope stores them.

    ConfigurationError if the job is not available with the app's features, or if its inputs, encoded
    once as compact UTF-8 JSON, are larger than its cap (`Job.payload_max_bytes`, else the
    `JOB_PAYLOAD_MAX_BYTES` setting): the queue holds them whole, and so does every attempt's audit
    entry. The message gives the sizes, never the inputs.
    """
    spec = spec_for(job)
    if not runs_with(spec, get_hooks().features):
        raise ConfigurationError(f"{spec.name} is not available in this app")
    if spec.upload_params:
        inputs = _stored_uploads(spec, inputs)
    validated: BaseModel | None = None
    details: list[Any] = []
    try:
        # The stored form of an upload is allowed here, as in the worker (`bast.uploads.upload.JOB_CONTEXT`).
        validated = spec.input_model.model_validate(inputs, context={JOB_CONTEXT: True} if spec.upload_params else None)
    except ValidationError as exc:
        details = exc.errors(include_url=False, include_context=False, include_input=False)
    if validated is None:  # raised outside the `except`, so the exception has no __context__ (the input values)
        raise InvalidInput(details=details)
    encoded = _stored_inputs(spec, validated)
    size = len(json.dumps(encoded, separators=(",", ":"), ensure_ascii=False).encode())
    own = job.payload_max_bytes
    limit = get_settings().job_payload_max_bytes if own is None else own
    if size > limit:
        where = "JOB_PAYLOAD_MAX_BYTES" if own is None else f"{job.__name__}.payload_max_bytes"
        raise ConfigurationError(
            f"{spec.name} cannot be queued: its inputs are {size} bytes as JSON, over {where} ({limit}). "
            "Store large data elsewhere (a record, a file) and pass its id"
        )
    return spec, validated, encoded


def _stored_inputs(spec: ActionSpec, validated: BaseModel) -> dict[str, Any]:
    """The validated inputs as the envelope stores them: JSON, each upload input where its file is."""
    inputs = validated.model_dump(mode="json")  # an upload field dumps as "[upload]": put back where it is
    for field in spec.upload_params:
        stored: Any = getattr(validated, field)
        inputs[field] = [dict(item) for item in cast(list[dict[str, Any]], stored)] if isinstance(stored, list) else stored
    return inputs


def _stored_uploads(spec: ActionSpec, inputs: Mapping[str, Any]) -> dict[str, Any]:
    """`inputs` with each upload input, an `Upload`, replaced by where its file is (`Upload._job_form`).
    ConfigurationError for anything else, a reference string above all: no door serves a job, so
    its inputs never come from a client; and for a spool that was not saved."""
    converted = dict(inputs)
    for name, param in spec.upload_params.items():
        if name not in inputs or (param.optional and inputs[name] is None):
            continue
        value = inputs[name]
        if param.many and isinstance(value, list | tuple):
            converted[name] = [_stored_form(name, item) for item in cast(list[Any], value)]
        else:
            converted[name] = _stored_form(name, value)
    return converted


def _stored_form(name: str, value: Any) -> dict[str, Any]:
    if not isinstance(value, Upload):
        raise ConfigurationError(
            f"{name}: a job's upload input must be an Upload (the one an action received), not a reference "
            "or anything else: no door serves a job"
        )
    return value._job_form()  # pyright: ignore[reportPrivateUsage]


def _check_upload_organizations(spec: ActionSpec, validated: BaseModel, ref: ActorRef) -> None:
    """ConfigurationError, and nothing is queued, when an upload input belongs to another
    organization than the one the job will run in: the worker could only refuse it."""
    for name in spec.upload_params:
        stored: Any = getattr(validated, name)
        forms = cast(list[dict[str, Any]], stored) if isinstance(stored, list) else [] if stored is None else [stored]
        if any(form["organization_id"] != ref.organization_id for form in forms):
            raise ConfigurationError(
                f"{spec.name}: the upload in {name} belongs to another organization than the one the job "
                "would run in (queue it in the upload's organization)"
            )


def _envelope(
    job: type[Job], name: str, inputs: dict[str, Any], ref: ActorRef, delay: float, *, job_id: str | None = None
) -> Envelope:
    """The signed envelope of a job queued as `ref`, due in `delay` seconds (with `job_id`, or a
    random id): the one place one is built."""
    now = runtime().clock()
    return sign(
        Envelope(
            job_id=job_id if job_id is not None else new_job_id(),
            name=name,
            queue=job.queue,
            inputs=inputs,
            actor=ref,
            organization_id=ref.organization_id,
            max_retries=job.retries,
            timeout=job.timeout,
            enqueued_at=now,
            not_before=now + delay,
        )
    )


def new_job_id() -> str:
    """A random job id: 22 URL-safe characters."""
    return secrets.token_urlsafe(16)


def _active_context() -> Context | None:
    try:
        return current_context()
    except MissingContextError:
        return None
