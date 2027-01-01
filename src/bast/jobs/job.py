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

Secret inputs (a hidden field of the job's models, or a `SecretStr`, `SecretBytes` or `Secret[...]`
wherever it is passed) never reach the queue in clear: the envelope's `inputs` hold "[redacted]" in
their place (`split_inputs`), and the real inputs are sealed with a key from APP_KEY
(`bast.jobs.sealed`) for the worker to open. Without a usable APP_KEY such a job is refused
(ConfigurationError) and nothing is queued. A secret that is None is no secret: nothing is sealed.
"""

import ipaddress
import json
import math
import secrets
from collections import deque
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, fields, is_dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from pathlib import PurePath
from typing import Any, ClassVar, Final, cast
from uuid import UUID

from pydantic import BaseModel, RootModel, Secret, SecretBytes, SecretStr, ValidationError
from pydantic_core import ErrorDetails, PydanticSerializationError, to_jsonable_python

from bast import policies
from bast._annotations import signature
from bast._context import Actor, Context, current_context, system
from bast._redaction import (
    REDACTED, InputPlan, hidden_names_of_class, input_plan, serialized_fields, serialized_model,
)  # fmt: skip
from bast.actions import Action, ActionSpec, runs_with, spec_for
from bast.actors import ActorRef, check_organizations_enabled, ref_of
from bast.errors import ConfigurationError, InvalidInput, MissingContextError, input_names, validation_details
from bast.hooks import OrganizationNotFound, get_hooks
from bast.jobs.envelope import Envelope, sign
from bast.jobs.runtime import QUEUE_EVENT, runtime
from bast.jobs.sealed import KEY_LABEL, seal
from bast.keys import derived_key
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
    optional_inputs: ClassVar[frozenset[str]] = frozenset()
    """Inputs left out of the envelope when they are None (their default), so a job can gain an optional input and
    still queue the envelopes it queued before: a worker on the version before takes them, as they were."""

    def __init_subclass__(cls, *, abstract: bool = False, **kwargs: Any) -> None:
        handle = getattr(cls, "handle", None)
        if handle is not None:
            clash = sorted(_DISPATCH_ARGUMENTS & set(list(signature(handle).parameters)[2:]))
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
    async def settled(cls, inputs: Mapping[str, Any], succeeded: bool) -> None:
        """Called by the runner once a queued job's fate is final, after the run's own context has ended: `succeeded`
        True once it is acknowledged, False once it is parked (by whichever path parks it); never on a retry, nor for
        an envelope whose signature did not check. `inputs` are the envelope's public inputs (a secret is
        "[redacted]"). Nothing by default; an error raised here is logged by type and changes nothing."""

    @classmethod
    async def dispatch(cls, *, delay: float = 0, actor: Actor | None = None, **inputs: Any) -> str:
        """Queue the job to run in `delay` seconds; return its id.

        The inputs are validated now, and so is `delay` (a finite number, 0 or more): InvalidInput,
        and nothing is queued; so are secret inputs in a shape that cannot be queued (before the
        read-only and policy checks below, like any invalid input). Inputs larger than the job's cap once encoded (`payload_max_bytes`,
        else `JOB_PAYLOAD_MAX_BYTES`) are a ConfigurationError, and nothing is queued (inside a
        context, the context rolls back as on any error). Inside a context (an action,
        `bast.context()`), a read-only one (an action declared `mutates = False`) cannot queue a job
        that mutates: ConfigurationError, refused like a write, and nothing is queued. The job's
        policy is checked now for the context's actor (with its record parameters loaded in the
        context): PolicyDenied here, and nothing is queued. A job taking its organization from an argument
        (`organization_argument`) must name the organization it will run in: `OrganizationNotFound` otherwise. It
        will run as that actor, in that organization, and is queued only once the context commits:
        if it rolls back, the job never existed. Outside any context it is queued at once, to run
        as `actor` (a system actor, "dispatch", by default) in no organization; its policy is
        checked when it runs.
        """
        if not math.isfinite(delay) or delay < 0:
            raise InvalidInput(f"delay must be a finite number of seconds, 0 or more, not {delay!r}")
        jobs = runtime()
        spec, validated, full, public = _prepare(cls, inputs)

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

        if spec.organization_argument is not None and not await _names_organization(
            getattr(validated, spec.organization_argument), ref.organization_id
        ):
            # It would run in `ref`'s organization, which the pipeline refuses: refused now, and nothing is queued.
            refused = ctx.actor if ctx is not None else actor if actor is not None else system("dispatch")
            raise OrganizationNotFound(refused)
        _check_upload_organizations(spec, validated, ref)
        envelope = _envelope(cls, spec, full, public, ref, delay)  # refuses secret inputs without APP_KEY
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
    A job with secret inputs needs APP_KEY (ConfigurationError, and nothing is queued). There is no
    context and no policy check here: the policy is checked when the job runs. A `ref` naming an
    organization in an app without `organizations` is a ConfigurationError.
    """
    jobs = runtime()
    spec, validated, full, public = _prepare(job, inputs)
    check_organizations_enabled(ref)
    _check_upload_organizations(spec, validated, ref)
    envelope = _envelope(job, spec, full, public, ref, 0, job_id=job_id)
    return Queued(envelope.job_id, await jobs.enqueue(envelope))


def _prepare(
    job: type[Job], inputs: Mapping[str, Any]
) -> tuple[ActionSpec, BaseModel, dict[str, Any], dict[str, Any]]:
    """The job's spec, its inputs validated (InvalidInput), and those inputs as `envelope_inputs`
    splits them: `full` (every secret revealed, sealed in the envelope when it differs) and `public`
    (stored in `inputs`, and what every attempt's audit entry holds). InvalidInput, naming no value,
    for secret inputs in a shape that cannot be queued.

    ConfigurationError if the job is not available with the app's features, or if its full inputs,
    encoded once as compact UTF-8 JSON, are larger than its cap (`Job.payload_max_bytes`, else the
    `JOB_PAYLOAD_MAX_BYTES` setting): the queue holds them whole (sealed, for a job with secret
    inputs). The message gives the sizes, never the inputs.
    """
    spec = spec_for(job)
    if not runs_with(spec, get_hooks().features):
        raise ConfigurationError(f"{spec.name} is not available in this app")
    if spec.upload_params:
        inputs = _stored_uploads(spec, inputs)
    validated: BaseModel | None = None
    errors: list[ErrorDetails] = []
    try:
        # The stored form of an upload is allowed here, as in the worker (`bast.uploads.upload.JOB_CONTEXT`).
        validated = spec.input_model.model_validate(inputs, context={JOB_CONTEXT: True} if spec.upload_params else None)
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_input=False)  # `ctx` only for the schema's side of a rule
    if validated is None:  # raised outside the `except`, so the exception has no __context__ (the input values)
        raise InvalidInput(details=validation_details(errors, inputs, declared=input_names(spec.input_model)))
    full, public = envelope_inputs(spec, validated)  # InvalidInput for secret inputs that cannot be queued
    size = len(json.dumps(full, separators=(",", ":"), ensure_ascii=False).encode())
    own = job.payload_max_bytes
    limit = get_settings().job_payload_max_bytes if own is None else own
    if size > limit:
        where = "JOB_PAYLOAD_MAX_BYTES" if own is None else f"{job.__name__}.payload_max_bytes"
        raise ConfigurationError(
            f"{spec.name} cannot be queued: its inputs are {size} bytes as JSON, over {where} ({limit}). "
            "Store large data elsewhere (a record, a file) and pass its id"
        )
    return spec, validated, full, public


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


async def _names_organization(claimed: Any, organization_id: int | None) -> bool:
    """Whether an organization argument's validated value names `organization_id`: the same primary key, or
    (with public ids) the public id of that organization (`Hooks.organization_claims`)."""
    if claimed == organization_id:
        return True
    if isinstance(claimed, int) or organization_id is None:
        return False
    claims = get_hooks().organization_claims
    return claims is not None and await claims.primary_key(claimed) == organization_id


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
    job: type[Job],
    spec: ActionSpec,
    full: dict[str, Any],
    public: dict[str, Any],
    ref: ActorRef,
    delay: float,
    *,
    job_id: str | None = None,
) -> Envelope:
    """The signed envelope of a job queued as `ref`, due in `delay` seconds (with `job_id`, or a
    random id): the one place one is built. With secret inputs, `inputs` is the public copy and the
    full inputs are sealed (bound to the job's name and id); ConfigurationError without APP_KEY."""
    if public is not full and derived_key(KEY_LABEL) is None:
        raise ConfigurationError(no_key_for(spec.name))
    now = runtime().clock()
    chosen = job_id if job_id is not None else new_job_id()
    return sign(
        Envelope(
            job_id=chosen,
            name=spec.name,
            queue=job.queue,
            inputs=public,
            actor=ref,
            organization_id=ref.organization_id,
            max_retries=job.retries,
            timeout=job.timeout,
            enqueued_at=now,
            not_before=now + delay,
            sealed=None if public is full else seal(full, name=spec.name, job_id=chosen),
        )
    )


def envelope_inputs(spec: ActionSpec, validated: BaseModel) -> tuple[dict[str, Any], dict[str, Any]]:
    """`split_inputs`, with each upload input put back as its stored form (`{disk, path,
    organization_id}`, never a token or bytes) in both copies: it dumps as "[upload]", and where its
    file is is not a secret. A job's `optional_inputs` that are None are left out of both."""
    full, public = split_inputs(spec, validated)
    for name in getattr(spec.action_cls, "optional_inputs", frozenset[str]()):
        if name in full and full[name] is None:
            del full[name]
            if public is not full:
                public.pop(name, None)
    for field in spec.upload_params:
        stored: Any = getattr(validated, field)
        form = [dict(item) for item in cast(list[dict[str, Any]], stored)] if isinstance(stored, list) else stored
        full[field] = form
        if public is not full:
            public[field] = form
    return full, public


def no_key_for(name: str) -> str:
    """Why a job with secret inputs cannot be queued without APP_KEY."""
    return f"{name} takes a secret input: set APP_KEY (panther generate:key) to queue it encrypted"


def split_inputs(spec: ActionSpec, validated: BaseModel) -> tuple[dict[str, Any], dict[str, Any]]:
    """The validated inputs as JSON twice: `full`, with every secret value revealed (a `SecretStr` as
    its text, a `SecretBytes` as UTF-8 text, which the input model reads back as the same bytes), and
    `public`, the copy anyone may read. They are the same object exactly when the job has no secret
    value (compare them with `is`: a secret whose text is "[redacted]" has a public copy equal to it).

    `public` is redacted by position: "[redacted]" wherever a pydantic secret object actually sits in
    the inputs, whatever its field is called or typed (an aliased secret type, a `SecretStr` passed in a
    `dict[str, Any]`), and in place of each hidden field of a model where that model sits (a hidden
    field is a plain `str` once validated, so only its model marks it). A plain field that shares a
    hidden field's name is not redacted, except at the top level for the hidden fields of the job's
    resource and record parameters' models, and by name below anything the walk cannot pair with a
    validated value. A value that is None is no secret: it is neither redacted nor sealed. Queueing a
    job and `jobs:reseal`'s match check both build the public copy here, so what is shown is what was
    checked. Inputs whose schema proves they hold no secret (`inert_inputs`) cost only their JSON dump.

    InvalidInput (with a fixed message, never quoting a value) when a secret cannot be revealed (in a
    set, as a dict key, or where its place in the JSON dump cannot be found), would not validate back
    to the same thing (a `SecretBytes` that is not UTF-8 text), sits under a serializer of the
    developer's own (which may dump it as plain text), or has the same text as a plain value of the
    public copy: the job would otherwise run with "**********", with something it was not given, or
    show its secret in clear."""
    plan = input_plan(spec)
    dumped: Any = _MISSING
    typed = False
    try:
        try:  # a value that does not match its declared type (a model built unvalidated) refuses to dump
            dumped, typed = validated.model_dump(mode="json", warnings="error"), True
        except PydanticSerializationError:
            dumped, typed = validated.model_dump(mode="json", warnings=False), False  # handled: no warning
    except (PydanticSerializationError, UnicodeDecodeError):  # a value JSON cannot hold (a bare pure path,
        pass  # bytes that are not UTF-8 text)
    if dumped is _MISSING:  # refused outside the `except`: no __context__ (the error may quote the value)
        raise InvalidInput(f"{spec.name}: an input in this shape cannot be queued")
    if plan.inert and typed:  # every value dumped by a plain declared type: no secret can be among them
        return dumped, dumped
    if plan.revealed_by is not None:
        raise InvalidInput(
            f"{spec.name}: the secret input {plan.revealed_by!r} has a serializer of its own, which could "
            "store it in clear, so it cannot be queued"
        )
    python = validated.model_dump(mode="python", warnings=typed)
    split = _Split(plan, validated, plain=plan.plain_classes if typed else frozenset())
    full, public = split.walk(validated, python, dumped)
    if split.unrevealable or (split.revealed and not _round_trips(spec, full, python)):
        raise InvalidInput(f"{spec.name}: a secret input in this shape cannot be queued")
    if split.texts and _shows_any(public, split.texts):
        raise InvalidInput(f"{spec.name}: a secret input has the same value as a plain input, so it cannot be queued")
    return full, public


_SECRETS: Final = (Secret, SecretStr, SecretBytes)
_MISSING: Final = object()
"""In place of the validated value at a place of the dump the walk could not pair with one."""
_SERIALIZED: Final = object()
"""In place of the validated value below a serializer of the developer's own, which the walk does not
pair by position; what it holds was checked when the walk reached it (`_Split._mapping`)."""
_LEAVES: Final = frozenset({str, int, float, bool, type(None)})
# Python dump values that are plain scalars too, beyond `_LEAVES`: by exact type, a closed list (a type not
# here is not plain, so a container of it the walk cannot pair is refused)
_SCALARS: Final = _LEAVES | frozenset({bytes, Decimal, date, time, datetime, timedelta, UUID})
_SCALAR_BASES: Final = (
    PurePath,
    ipaddress.IPv4Address,
    ipaddress.IPv6Address,
    ipaddress.IPv4Network,
    ipaddress.IPv6Network,
    ipaddress.IPv4Interface,
    ipaddress.IPv6Interface,
)
_NOTHING: Final[frozenset[str]] = frozenset()


class _Split:
    """One walk of a model's Python dump beside its JSON dump and the validated value it came from
    (`walk`), building the revealed and the public copy together. Each dict is paired item by item, by
    position: both dumps keep the validated dict's order, whatever its keys dump as. A copy shares every
    part of the JSON dump in which nothing changed."""

    def __init__(self, plan: InputPlan, root: BaseModel, *, plain: frozenset[type]) -> None:
        self.plan = plan
        self.root = root
        self.plain = plain
        self._serialized_models: dict[type, bool] = {}
        """Models whose instances hold no secret (`InputPlan.plain_classes`), when every value matched
        its declared type: the walk skips them."""
        self.revealed = 0
        """How many secret objects were revealed."""
        self.texts: set[str] = set()
        """The text of every secret revealed or hidden value redacted (not empty, not the placeholder),
        for the check that none shows in the public copy."""
        self.unrevealable = False
        """A secret sits where its place in the JSON dump cannot be found (a set, a dict key), or did not
        dump as a secret object at all."""

    def walk(self, value: Any, python: Any, dumped: Any) -> tuple[Any, Any]:
        """`dumped` revealed and redacted where `python` holds a secret. `value` is the validated value
        `python` was dumped from (`_MISSING` where it is not known)."""
        kind = python.__class__  # its type (`type()` would narrow `python`, `dumped` below, for pyright)
        while value.__class__ not in _LEAVES and isinstance(value, BaseModel):
            if self._wholly_serialized(value.__class__):
                self._check_dumped(value, python)  # dumped through a serializer of the developer's own: it
                value = _SERIALIZED  # may reshape anything it holds, so nothing below is paired
            elif isinstance(value, RootModel):  # dumped as its root, whatever the root is
                value = cast(Any, value).root
            else:
                break
        if kind in _LEAVES:  # most of any input: checked first, by exact type, as cheaply as can be
            if type(value) not in _LEAVES:
                self._check_dumped(value, python)
            return dumped, dumped
        if kind is dict and dumped.__class__ is dict:  # the next most common: no ABC check
            return self._mapping(value, python, dumped)
        if kind is list and dumped.__class__ is list and len(python) == len(dumped):
            return self._list(value, python, dumped)
        if isinstance(python, _SECRETS):
            secret = _json_value(cast(Any, python).get_secret_value())
            self.revealed += 1
            self._remember(secret)
            return secret, REDACTED
        if isinstance(python, Mapping) and dumped.__class__ is dict:  # rarer shapes: another mapping, a tuple
            return self._mapping(value, python, dumped)
        if isinstance(python, list | tuple) and dumped.__class__ is list and len(cast(Any, python)) == len(dumped):
            return self._list(value, python, dumped)
        if isinstance(python, deque) and dumped.__class__ is list and len(cast(Any, python)) == len(dumped):
            return self._list(value, list(cast(Any, python)), dumped)  # dumped item by item, as a list is
        if _count_secrets(python):  # a set, or a shape the JSON dump changed: its secrets have no place
            self.unrevealable = True
        elif (dumped.__class__ is dict or dumped.__class__ is list) and not _inert(python):
            self.unrevealable = True  # a container the walk does not know (a generator, an enum member that
            # holds one): nothing can pair what it holds with its dump, so it is refused, whatever it holds
        elif isinstance(python, Enum) and _opaque(python):
            self.unrevealable = True  # an enum member dumped as its value, a value that may hide what it holds
        else:
            self._check_dumped(value, python)
        return dumped, dumped

    def _wholly_serialized(self, cls: type) -> bool:
        """Whether instances of `cls` dump through a serializer of the developer's own as a whole
        (`serialized_model`: from the plan for the input schema's models, else once per class per split)."""
        if cls in self.plan.serialized:  # a model of the input schema: worked out with the plan
            return cls in self.plan.serialized_models
        known = self._serialized_models.get(cls)  # one passed in an untyped place
        if known is None:
            known = self._serialized_models[cls] = serialized_model(cls)
        return known

    def _check_dumped(self, value: Any, python: Any) -> None:
        """Where the walk cannot pair a validated value with its dump item by item (it dumped as something
        else, a serializer of the developer's own reshaped it, a key nothing explains), refuse it if it
        holds more secrets than its dump (one was turned into plain text) or any model with a hidden
        field set (nothing could say where its value went): fail closed, never left unredacted."""
        if value is _MISSING or value is _SERIALIZED:
            return
        if _held_secrets(value, set()) > _count_secrets(python) or _holds_hidden(value, self.plan.by_class, set()):
            self.unrevealable = True

    def _remember(self, text: Any) -> None:
        if isinstance(text, str) and text and text != REDACTED:
            self.texts.add(text)

    def _mapping(self, value: Any, source: Any, target: Any) -> tuple[Any, Any]:
        """`walk` of a mapping (`source`, from the Python dump) and its JSON dump (`target`, a dict)."""
        if value.__class__ in self.plain and value is not self.root:
            return target, target
        while isinstance(value, RootModel):  # dumped as its root (unwrapped in `walk` too; the root is
            value = cast(Any, value).root  # passed here directly)
        children, hidden, by_name = self._children(value, source)
        if not by_name and isinstance(value, BaseModel):
            serialized = self.plan.serialized.get(type(value))
            if serialized is None:  # a model passed in an untyped place
                serialized = serialized_fields(type(value))
            if serialized:
                for index, name in enumerate(source):
                    if name in serialized:  # a field with a serializer of the developer's own
                        self._check_dumped(children[index], source[name])  # it may reshape what it dumps
                        children[index] = _SERIALIZED
        if len(source) != len(target) or (not isinstance(value, BaseModel) and not _paired(source, target)):
            # pairing is impossible (keys that collide as JSON text, a serializer's own shape): a secret,
            # or a hidden-named value, below it is refused rather than left unredacted (a model's keys are
            # its field names in both dumps, so only other mappings need the check)
            if (
                _count_secrets(source)
                or _held_secrets(value, set())
                or _holds_hidden(value, self.plan.by_class, set())
                or _named(source, self.plan.hidden)
            ):
                self.unrevealable = True
            return target, target
        full = public = target
        for (name, original), (key, item), child in zip(source.items(), target.items(), children, strict=True):
            if type(name) not in _LEAVES and _count_secrets(name):
                self.unrevealable = True  # a secret as a key (or in one) is dumped masked, never revealed
            if type(original) in _LEAVES and type(child) in _LEAVES:  # no call for a plain value
                item_full = item_public = item
            else:
                item_full, item_public = self.walk(child, original, item)
            if hidden and item is not None and (key if by_name else name) in hidden:
                item_public = REDACTED
                self._remember(item)
            if item_full is not item:
                if full is target:
                    full = dict(target)
                full[key] = item_full
            if item_public is not item:
                if public is target:
                    public = dict(target)
                public[key] = item_public
        return full, public

    def _children(self, value: Any, source: Any) -> tuple[list[Any], frozenset[str], bool]:
        """The validated value of each item of `source` (in its order), the hidden names to redact at this
        level, and whether to match them against the JSON key (by name: the walk cannot tell which
        model, if any, this mapping stands for) rather than the Python dump's key."""
        if isinstance(value, BaseModel):
            cls = type(value)
            hidden = self.plan.by_class.get(cls)
            if hidden is None:
                hidden = hidden_names_of_class(cls)
            if value is self.root:
                hidden = hidden | self.plan.top
            attributes = value.__dict__
            children: list[Any] = []
            for name in source:
                child = attributes.get(name, _MISSING)
                if child is _MISSING:  # an alias, an extra field or a computed one: rare, so looked up apart
                    return self._model_children(value, source, hidden)
                children.append(child)
            return children, hidden, False
        if type(value) is dict or isinstance(value, Mapping):
            if len(value) == len(source):  # pyright: ignore[reportUnknownArgumentType]
                return list(value.values()), _NOTHING, False  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
        elif value is not _MISSING and value is not _SERIALIZED and is_dataclass(value):
            children = [getattr(value, name, _MISSING) if isinstance(name, str) else _MISSING for name in source]
            return children, _NOTHING, False
        self._check_dumped(value, source)
        if value is _SERIALIZED:  # checked to hold no hidden-field model: nothing to redact by name
            return [_SERIALIZED] * len(source), _NOTHING, False
        return [_MISSING] * len(source), self.plan.hidden, True

    def _model_children(
        self, value: BaseModel, source: Mapping[Any, Any], hidden: frozenset[str]
    ) -> tuple[list[Any], frozenset[str], bool]:
        """`_children` of a model dumped with an alias, an extra field or a computed field among its keys:
        an alias of a hidden field is hidden too. A key nothing explains: by name, every hidden name."""
        cls = type(value)
        fields = cls.__pydantic_fields__
        extra = value.__pydantic_extra__ or {}
        children: list[Any] = []
        aliases: set[str] = set()
        for name in source:
            field = name if name in fields else _field_of(fields, name)
            if field is not None:
                children.append(value.__dict__.get(field, _MISSING))
                if field in hidden and isinstance(name, str):
                    aliases.add(name)
            elif name in extra:
                children.append(extra[name])
            elif name in cls.__pydantic_computed_fields__:  # its value, computed again, to walk beside its dump
                children.append(getattr(value, name, _MISSING))
            else:
                self._check_dumped(value, source)
                return [_MISSING] * len(source), hidden | self.plan.hidden, True
        return children, hidden | aliases, False

    def _list(self, value: Any, items: Any, values: Any) -> tuple[Any, Any]:
        """`walk` of a list or tuple (`items`, from the Python dump) and its JSON dump (`values`, a list
        of the same length)."""
        if isinstance(value, list | tuple | deque) and len(cast(Any, value)) == len(items):
            children: Any = cast(Any, value)
        else:
            self._check_dumped(value, items)
            children = [_SERIALIZED if value is _SERIALIZED else _MISSING] * len(items)
        full = public = values
        for index, (item, child, dumped) in enumerate(zip(items, children, values, strict=True)):
            if type(item) in _LEAVES and type(child) in _LEAVES:
                continue
            item_full, item_public = self.walk(child, item, dumped)
            if item_full is not dumped:
                if full is values:
                    full = list(values)
                full[index] = item_full
            if item_public is not dumped:
                if public is values:
                    public = list(values)
                public[index] = item_public
        return full, public


def _paired(source: Mapping[Any, Any], target: dict[str, Any]) -> bool:
    """Whether two dumps of one mapping line up item by item: a text key must be dumped as itself (a key
    of another type has no text to compare: an int, a bool, a time, a tuple, bytes)."""
    for name, key in zip(source, target, strict=True):
        if type(name) is str and name != key:
            return False
    return True


def _field_of(fields: Mapping[str, Any], key: Any) -> str | None:
    """The field a model dumped under `key`, by its alias; None if no field has that alias."""
    for name, info in fields.items():
        if key in (info.serialization_alias, info.alias):
            return name
    return None


def _named(value: Any, names: frozenset[str]) -> bool:
    """Whether a Python dump holds, at any depth, a value that is not None under a key in `names`."""
    if isinstance(value, Mapping):
        mapping = cast(Mapping[Any, Any], value)
        return any(
            (key in names and item is not None) or _named(item, names) for key, item in mapping.items()
        )
    if isinstance(value, list | tuple):
        return any(_named(item, names) for item in cast(Iterable[Any], value))
    return False


def _holds_hidden(value: Any, by_class: Mapping[type, frozenset[str]], seen: set[int]) -> bool:
    """Whether a validated value holds, anywhere, a model with a hidden field whose value is not None."""
    if type(value) in _LEAVES or value is _MISSING:
        return False
    if id(value) in seen:
        return False
    seen.add(id(value))
    if isinstance(value, BaseModel):
        hidden = by_class.get(type(value))
        if hidden is None:
            hidden = hidden_names_of_class(type(value))
        attributes = value.__dict__
        if any(attributes.get(name) is not None for name in hidden):
            return True
        return _holds_hidden(attributes, by_class, seen) or _holds_hidden(value.__pydantic_extra__ or {}, by_class, seen)
    if isinstance(value, Mapping):
        mapping = cast(Mapping[Any, Any], value)
        return any(_holds_hidden(item, by_class, seen) for item in mapping.values())
    if isinstance(value, list | tuple | set | frozenset | deque):
        return any(_holds_hidden(item, by_class, seen) for item in cast(Iterable[Any], value))
    if is_dataclass(value) and not isinstance(value, type):
        return any(_holds_hidden(getattr(value, f.name, None), by_class, seen) for f in fields(value))
    if isinstance(value, Enum):
        return _holds_hidden(value.value, by_class, seen)
    return False


def _held_secrets(value: Any, seen: set[int]) -> int:
    """How many pydantic secrets a validated value holds: in models (fields and extras), dataclasses,
    mappings (keys too), lists, tuples and sets, wherever they are."""
    if value is _MISSING or type(value) in _LEAVES:
        return 0
    if isinstance(value, _SECRETS):
        return 1
    if id(value) in seen:
        return 0
    seen.add(id(value))
    if isinstance(value, BaseModel):
        return _held_secrets(value.__dict__, seen) + _held_secrets(value.__pydantic_extra__ or {}, seen)
    if isinstance(value, Mapping):
        mapping = cast(Mapping[Any, Any], value)
        return sum(_held_secrets(key, seen) + _held_secrets(item, seen) for key, item in mapping.items())
    if isinstance(value, list | tuple | set | frozenset | deque):
        return sum(_held_secrets(item, seen) for item in cast(Iterable[Any], value))
    if is_dataclass(value) and not isinstance(value, type):
        return sum(_held_secrets(getattr(value, f.name, None), seen) for f in fields(value))
    if isinstance(value, Enum):
        return _held_secrets(value.value, seen)
    return 0


def _shows_any(value: Any, texts: set[str]) -> bool:
    """Whether a JSON value holds, as a value or a key, one of `texts`."""
    kind = value.__class__
    if kind is str:
        return value in texts
    if kind is dict:
        for key, item in cast(dict[str, Any], value).items():
            if key in texts or (type(item) is not int and item is not None and _shows_any(item, texts)):
                return True
        return False
    if kind is list:
        for item in cast(list[Any], value):
            if type(item) is not int and item is not None and _shows_any(item, texts):
                return True
    return False


def _round_trips(spec: ActionSpec, full: dict[str, Any], python: dict[str, Any]) -> bool:
    """Whether `full` validates back to the inputs it was made from, secrets included."""
    try:
        again = spec.input_model.model_validate(full)
    except ValidationError:
        return False
    return _plain(again.model_dump(mode="python")) == _plain(python)


def _count_secrets(value: Any) -> int:
    """How many pydantic secrets a Python dump holds, wherever they are (sets, dict keys and enum
    members' values included)."""
    if value.__class__ in _LEAVES:
        return 0
    if isinstance(value, _SECRETS):
        return 1
    if isinstance(value, Mapping):
        mapping = cast(Mapping[Any, Any], value)
        return sum(_count_secrets(key) + _count_secrets(item) for key, item in mapping.items())
    if isinstance(value, list | tuple | set | frozenset | deque):
        return sum(_count_secrets(item) for item in cast(Iterable[Any], value))
    if isinstance(value, Enum):
        return _count_secrets(value.value)
    return 0


def _json_value(value: Any) -> Any:
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return None  # refused by the round trip in `split_inputs`, never queued
    return to_jsonable_python(value)


def _inert(python: Any) -> bool:
    """Whether a Python dump the walk cannot pair holds nothing but plain scalars (`_SCALARS`, in sets,
    deques, lists, tuples, dicts, enum members' values), so its JSON dump has nothing to redact."""
    if python.__class__ in _SCALARS or isinstance(python, _SCALAR_BASES):
        return True
    if isinstance(python, Enum):
        return _inert(python.value)
    if isinstance(python, list | tuple | set | frozenset | deque):
        return all(_inert(item) for item in cast(Iterable[Any], python))
    if isinstance(python, Mapping):
        return all(_inert(key) and _inert(item) for key, item in cast(Mapping[Any, Any], python).items())
    return False


def _opaque(value: Any) -> bool:
    """Whether an enum member's value (dumped as a JSON leaf) is or holds a model, a dataclass, a secret or
    a container, whose dump could have turned what it holds into plain text: anything else is a scalar,
    plain or not, checked as it would be outside an enum."""
    if isinstance(value, Enum):
        return _opaque(value.value)
    if isinstance(value, _SECRETS) or isinstance(
        value, BaseModel | Mapping | list | tuple | set | frozenset | deque | Iterator
    ):
        return True
    return is_dataclass(value) and not isinstance(value, type)


def _plain(value: Any) -> Any:
    """A Python dump with every pydantic secret replaced by its value, to compare two of them."""
    if isinstance(value, Secret | SecretStr | SecretBytes):
        return _plain(cast(Any, value).get_secret_value())
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in cast(Mapping[Any, Any], value).items()}
    if isinstance(value, list | tuple | deque):
        return [_plain(item) for item in cast(Iterable[Any], value)]
    return value


def new_job_id() -> str:
    """A random job id: 22 URL-safe characters."""
    return secrets.token_urlsafe(16)


def _active_context() -> Context | None:
    try:
        return current_context()
    except MissingContextError:
        return None
