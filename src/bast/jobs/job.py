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

import inspect
import math
import secrets
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, ClassVar, Final, cast

from pydantic import BaseModel, Secret, SecretBytes, SecretStr, ValidationError
from pydantic_core import to_jsonable_python

from bast import policies
from bast._context import Actor, Context, current_context, system
from bast._redaction import REDACTED, hidden_field_names
from bast.actions import Action, ActionSpec, runs_with, spec_for
from bast.actors import ActorRef, check_organizations_enabled, ref_of
from bast.errors import ConfigurationError, InvalidInput, MissingContextError
from bast.hooks import get_hooks
from bast.jobs.envelope import Envelope, sign
from bast.jobs.runtime import QUEUE_EVENT, runtime
from bast.jobs.sealed import KEY_LABEL, seal
from bast.keys import derived_key
from bast.pipeline import load_records

_DISPATCH_ARGUMENTS: Final = frozenset({"delay", "actor"})


class Job(Action, abstract=True):
    """Base class for jobs: an action with a docstring, a `policy` and `async def handle(self, ctx,
    ...)`, queued with `await MyJob.dispatch(**inputs)` and run by a worker.

    - `queue`: the queue it waits in.
    - `retries`: how many times a failed run is tried again; retry *n* waits `backoff * 2**(n-1)`
      seconds (at most an hour).
    - `timeout`: seconds a run may take before it is cancelled (and counts as failed, TimeoutError).

    A job needs the `jobs` feature (`requires` always includes it). `delay` and `actor` are
    `dispatch`'s own arguments, so a job cannot take inputs by those names.
    """

    internal: ClassVar[bool] = True
    queue: ClassVar[str] = "default"
    retries: ClassVar[int] = 3
    backoff: ClassVar[float] = 5.0
    timeout: ClassVar[float] = 300.0

    def __init_subclass__(cls, *, abstract: bool = False, **kwargs: Any) -> None:
        handle = getattr(cls, "handle", None)
        if handle is not None:
            clash = sorted(_DISPATCH_ARGUMENTS & set(list(inspect.signature(handle).parameters)[2:]))
            if clash:
                raise ConfigurationError(
                    f"{cls.__name__}.handle cannot take {', '.join(clash)}: dispatch() uses those names"
                )
        if "jobs" not in cls.requires:
            cls.requires = ("jobs", *cls.requires)
        super().__init_subclass__(abstract=abstract, **kwargs)

    @classmethod
    async def dispatch(cls, *, delay: float = 0, actor: Actor | None = None, **inputs: Any) -> str:
        """Queue the job to run in `delay` seconds; return its id.

        The inputs are validated now, and so is `delay` (a finite number, 0 or more): InvalidInput, and nothing is queued. Inside a context (an
        action, `bast.context()`), a read-only one (an action declared `mutates = False`) cannot
        queue a job that mutates: ConfigurationError, refused like a write, and nothing is queued.
        The job's policy is checked now for the context's actor (with
        its record parameters loaded in the context): PolicyDenied here, and nothing is queued. It
        will run as that actor, in that organization, and is queued only once the context commits:
        if it rolls back, the job never existed. Outside any context it is queued at once, to run
        as `actor` (a system actor, "dispatch", by default) in no organization; its policy is
        checked when it runs.
        """
        if not math.isfinite(delay) or delay < 0:
            raise InvalidInput(f"delay must be a finite number of seconds, 0 or more, not {delay!r}")
        jobs = runtime()
        spec, validated = _prepare(cls, inputs)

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

        envelope = _envelope(cls, spec, validated, ref, delay)  # refuses secret inputs without APP_KEY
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

    The inputs are validated now (InvalidInput, and nothing is queued), and a job with secret inputs
    needs APP_KEY (ConfigurationError, and nothing is queued). There is no context and no
    policy check here: the policy is checked when the job runs. A `ref` naming an organization in
    an app without `organizations` is a ConfigurationError.
    """
    jobs = runtime()
    spec, validated = _prepare(job, inputs)
    check_organizations_enabled(ref)
    envelope = _envelope(job, spec, validated, ref, 0, job_id=job_id)
    return Queued(envelope.job_id, await jobs.enqueue(envelope))


def _prepare(job: type[Job], inputs: Mapping[str, Any]) -> tuple[ActionSpec, BaseModel]:
    """The job's spec, and its inputs validated (InvalidInput); ConfigurationError if the job is
    not available with the app's features."""
    spec = spec_for(job)
    if not runs_with(spec, get_hooks().features):
        raise ConfigurationError(f"{spec.name} is not available in this app")
    try:
        return spec, spec.input_model.model_validate(inputs)
    except ValidationError as exc:
        details = exc.errors(include_url=False, include_context=False, include_input=False)
        raise InvalidInput(details=details) from None


def _envelope(
    job: type[Job], spec: ActionSpec, validated: BaseModel, ref: ActorRef, delay: float, *, job_id: str | None = None
) -> Envelope:
    """The signed envelope of a job queued as `ref`, due in `delay` seconds (with `job_id`, or a
    random id): the one place one is built. With secret inputs, `inputs` is the public copy and the
    full inputs are sealed (bound to the job's name and id); ConfigurationError without APP_KEY."""
    full, public = split_inputs(spec, validated)
    if public != full and derived_key(KEY_LABEL) is None:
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
            sealed=None if public == full else seal(full, name=spec.name, job_id=chosen),
        )
    )


def no_key_for(name: str) -> str:
    """Why a job with secret inputs cannot be queued without APP_KEY."""
    return f"{name} takes a secret input: set APP_KEY (panther generate:key) to queue it encrypted"


def split_inputs(spec: ActionSpec, validated: BaseModel) -> tuple[dict[str, Any], dict[str, Any]]:
    """The validated inputs as JSON twice: `full`, with every secret value revealed (a `SecretStr` as
    its text, a `SecretBytes` as UTF-8 text, which the input model reads back as the same bytes), and
    `public`, the copy anyone may read. They are the same object when the job has no secret value.

    `public` is redacted by position: "[redacted]" wherever a pydantic secret object actually sits in
    the inputs, whatever its field is called or typed (an aliased secret type, a `SecretStr` passed in a
    `dict[str, Any]`), and in place of the value of every key named like a hidden field of the job's
    models (a hidden field is a plain `str` once validated, so only its name marks it). A value that is
    None is no secret: it is neither redacted nor sealed. Queueing a job and `jobs:reseal`'s match check
    both build the public copy here, so what is shown is what was checked.

    InvalidInput (with a fixed message, never quoting a value) when a secret cannot be revealed (in a
    set, or as a dict key), would not validate back to the same thing (a `SecretBytes` that is not
    UTF-8 text), or has the same text as a plain value of the public copy: the job would otherwise run
    with "**********", with something it was not given, or show its secret in clear."""
    dumped = validated.model_dump(mode="json")
    python = validated.model_dump(mode="python")
    split = _Split(hidden_field_names(spec))
    full, public = split.walk(python, dumped)
    if split.unrevealable or (split.revealed and not _round_trips(spec, full, python)):
        raise InvalidInput(f"{spec.name}: a secret input in this shape cannot be queued")
    if split.texts and _shows_any(public, split.texts):
        raise InvalidInput(f"{spec.name}: a secret input has the same value as a plain input, so it cannot be queued")
    return full, public


_SECRETS: Final = (Secret, SecretStr, SecretBytes)
_MISSING: Final = object()
_LEAVES: Final = frozenset({str, int, float, bool, type(None)})


class _Split:
    """One walk of a model's Python dump beside its JSON dump (`walk`), building the revealed and the
    public copy together. A copy shares every part of the JSON dump in which nothing changed, so inputs
    with no secret cost one walk and no new containers."""

    def __init__(self, hidden: frozenset[str]) -> None:
        self.hidden = hidden
        self.revealed = 0
        """How many secret objects were revealed."""
        self.texts: set[str] = set()
        """Their values that are text (not empty), for the check that none shows in the public copy."""
        self.unrevealable = False
        """A secret sits where its place in the JSON dump cannot be found (a set, a dict key)."""

    def walk(self, python: Any, dumped: Any) -> tuple[Any, Any]:
        """`dumped` revealed and redacted where `python` holds a secret (each place matched by
        position: a dict key the JSON dump turned into text, an int key, is matched by its text)."""
        kind: type = type(cast(object, python))
        if kind in _LEAVES:  # most of any input: checked first, by exact type, as cheaply as can be
            return dumped, dumped
        if kind is dict and type(dumped) is dict:
            return self._mapping(cast(dict[Any, Any], python), cast(dict[str, Any], dumped))
        if isinstance(python, _SECRETS):
            value = _json_value(cast(Any, python).get_secret_value())
            self.revealed += 1
            if isinstance(value, str) and value:
                self.texts.add(value)
            return value, REDACTED
        if isinstance(python, Mapping) and isinstance(dumped, dict):
            return self._mapping(cast(Mapping[Any, Any], python), cast(dict[str, Any], dumped))
        if isinstance(python, list | tuple) and isinstance(dumped, list):
            items, values = cast(list[Any] | tuple[Any, ...], python), cast(list[Any], dumped)
            if len(items) == len(values):
                return self._list(items, values)
        if _count_secrets(python):  # a set, or a shape the JSON dump changed: its secrets have no place
            self.unrevealable = True
        same = cast(Any, dumped)
        return same, same

    def _mapping(self, source: Mapping[Any, Any], target: dict[str, Any]) -> tuple[Any, Any]:
        full: dict[str, Any] = target
        public: dict[str, Any] = target
        by_text: dict[str, Any] | None = None
        if len(source) != len(target):
            self.unrevealable = self.unrevealable or bool(_count_secrets(source))
        for key, value in target.items():
            if key in source:
                original = source[key]
            else:
                if by_text is None:
                    by_text = {}
                    for name, item in source.items():
                        by_text.setdefault(str(name), item)
                    # a secret as a key is dumped masked, never revealed: refused
                    self.unrevealable = self.unrevealable or any(isinstance(name, _SECRETS) for name in source)
                original = by_text.get(key, _MISSING)
                if original is _MISSING:
                    continue
            if type(original) in _LEAVES:  # no call for a plain value: most of any input
                item_full = item_public = value
            else:
                item_full, item_public = self.walk(original, value)
            if value is not None and key in self.hidden:
                item_public = REDACTED
            if item_full is not value:
                if full is target:
                    full = dict(target)
                full[key] = item_full
            if item_public is not value:
                if public is target:
                    public = dict(target)
                public[key] = item_public
        return full, public

    def _list(self, items: list[Any] | tuple[Any, ...], values: list[Any]) -> tuple[Any, Any]:
        full: list[Any] = values
        public: list[Any] = values
        for index, (item, value) in enumerate(zip(items, values, strict=True)):
            if type(item) in _LEAVES:
                continue
            item_full, item_public = self.walk(item, value)
            if item_full is not value:
                if full is values:
                    full = list(values)
                full[index] = item_full
            if item_public is not value:
                if public is values:
                    public = list(values)
                public[index] = item_public
        return full, public


def _shows_any(value: Any, texts: set[str]) -> bool:
    """Whether a JSON value holds, as a value or a key, one of `texts`."""
    if isinstance(value, str):
        return value in texts
    if isinstance(value, dict):
        return any(key in texts or _shows_any(item, texts) for key, item in cast(dict[str, Any], value).items())
    if isinstance(value, list):
        return any(_shows_any(item, texts) for item in cast(list[Any], value))
    return False


def _round_trips(spec: ActionSpec, full: dict[str, Any], python: dict[str, Any]) -> bool:
    """Whether `full` validates back to the inputs it was made from, secrets included."""
    try:
        again = spec.input_model.model_validate(full)
    except ValidationError:
        return False
    return _plain(again.model_dump(mode="python")) == _plain(python)


def _count_secrets(value: Any) -> int:
    """How many pydantic secrets a Python dump holds, wherever they are (sets and dict keys included)."""
    if isinstance(value, _SECRETS):
        return 1
    if isinstance(value, Mapping):
        mapping = cast(Mapping[Any, Any], value)
        return sum(_count_secrets(key) + _count_secrets(item) for key, item in mapping.items())
    if isinstance(value, list | tuple | set | frozenset):
        return sum(_count_secrets(item) for item in cast(Iterable[Any], value))
    return 0


def _json_value(value: Any) -> Any:
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return None  # refused by the round trip in `split_inputs`, never queued
    return to_jsonable_python(value)


def _plain(value: Any) -> Any:
    """A Python dump with every pydantic secret replaced by its value, to compare two of them."""
    if isinstance(value, Secret | SecretStr | SecretBytes):
        return _plain(cast(Any, value).get_secret_value())
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in cast(Mapping[Any, Any], value).items()}
    if isinstance(value, list | tuple):
        return [_plain(item) for item in cast(list[Any] | tuple[Any, ...], value)]
    return value


def new_job_id() -> str:
    """A random job id: 22 URL-safe characters."""
    return secrets.token_urlsafe(16)


def _active_context() -> Context | None:
    try:
        return current_context()
    except MissingContextError:
        return None
