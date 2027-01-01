"""What the queue holds for a job (`Envelope`), what anyone may read about it (`JobStatus`), and
how an envelope is signed so a worker only runs what this app queued.

Signing: with APP_KEY set, every envelope is signed when it is built (`sign`) with HMAC-SHA256
over its canonical JSON (sorted keys, no whitespace), keyed by a key derived from APP_KEY with the
label "bast.jobs". The worker checks the signature (`check_signature`) before it looks the actor up
or runs anything; an envelope whose signature is missing or wrong is refused (parked as "failed", error
"EnvelopeRejected"). So someone who can write to the queue but does not hold APP_KEY cannot change
who a job runs as, or what it is given.

The signature covers everything but the delivery state the driver keeps up to date as it delivers
the job (`attempt`, `not_before`, `delivery`): changing those only changes when, and how many
more times, the same job runs.

Rotation (see `bast.keys`): only APP_KEY signs, but `verify` accepts a signature made with any
configured key: APP_KEY, APP_KEY_NEXT (staged), or an APP_KEY_PREVIOUS entry. So jobs queued before a
planned rotation still run. A job written again moves to the current key: the runner re-signs an
envelope it retries or parks when `check_signature` finds another key signed it, and `jobs:retry` (and the
reseal commands) re-sign what they queue again. A key dropped from every list, as after a leak,
verifies nothing: what it signed is refused (parked as "EnvelopeRejected"), and comes back only
through `jobs:reseal`, reviewed per job; `jobs:retry` refuses it.

Secret inputs: `sealed`, when present, is the job's secret input values encrypted with a key from
APP_KEY (`bast.jobs.sealed`), while `inputs` holds a placeholder in their place. It is signed with the
rest, so it cannot be swapped or dropped. An envelope with no secrets has no `sealed` key at all, and
serializes and signs exactly as it did before the field existed.

Without APP_KEY (an app without `auth`), or with one shorter than 32 bytes (treated as unset; `auth`
refuses such a key at startup), envelopes are unsigned and not checked: only system and
anonymous actors can be stored then.
"""

import hashlib
import hmac
import json
import math
import re
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Final, Literal

from bast.actors import ActorRef
from bast.keys import candidate_keys, derived_key

type JobState = Literal["queued", "running", "retrying", "succeeded", "failed", "denied"]

FINISHED: Final[frozenset[str]] = frozenset({"succeeded", "failed", "denied"})
"""The states a job ends in."""

REJECTED: Final = "EnvelopeRejected"
"""The error of a job whose envelope was refused: a signature missing or wrong, or (in a driver)
stored content that is not an envelope at all."""

_KEY_LABEL: Final = b"bast.jobs"
DELIVERY_STATE: Final[frozenset[str]] = frozenset({"attempt", "not_before", "delivery"})
"""The envelope fields a driver keeps up to date as it delivers the job: not signed."""
_UNSIGNED: Final = DELIVERY_STATE | {"signature"}
_FIELDS: Final = frozenset(
    {
        "job_id", "name", "queue", "inputs", "actor", "organization_id", "attempt", "max_retries", "timeout",
        "enqueued_at", "not_before", "delivery", "signature",
    }
)  # fmt: skip


@dataclass(frozen=True)
class Envelope:
    """One queued job: which action, with which (validated) inputs, for whom, and its delivery state.

    `attempt` is how many times it was delivered before (0 on the first run; `requeue` resets it:
    it counts against `max_retries`). `delivery` is set by the driver on every take and only ever
    goes up, requeues included: it tells this delivery from every other one of the same job, so a
    worker whose job was delivered again cannot settle the new delivery. `actor` is who queued
    it, built only from the queuing context's actor (`bast.actors.ref_of`); `organization_id` is
    that reference's organization."""

    job_id: str
    name: str
    queue: str
    inputs: dict[str, Any]
    actor: ActorRef
    organization_id: int | None
    max_retries: int
    timeout: float
    enqueued_at: float
    not_before: float
    attempt: int = 0
    delivery: int = 0
    signature: str | None = None
    sealed: str | None = field(default=None, repr=False)  # ciphertext: never in a repr or a log line

    def __post_init__(self) -> None:
        # Times are floats whatever they were given as (`timeout = 600`), so an envelope reads back
        # from its JSON exactly as it was signed.
        for name in ("timeout", "enqueued_at", "not_before"):
            object.__setattr__(self, name, float(getattr(self, name)))

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["actor"] = self.actor.to_dict()
        if data["sealed"] is None:
            del data["sealed"]  # no secrets: serialized, and so signed, as before the field existed
        return data

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_dict(cls, data: Any) -> "Envelope":
        """The envelope `to_dict` stored. Checks the shape only (ValueError otherwise), not the
        signature: that is `verify`'s."""
        if not isinstance(data, dict) or frozenset(data) not in (_FIELDS, _FIELDS | {"sealed"}):  # pyright: ignore[reportUnknownArgumentType]
            raise ValueError("not a job envelope")
        fields: dict[str, Any] = data  # pyright: ignore[reportUnknownVariableType]
        actor = ActorRef.from_dict(fields["actor"])
        _check(fields, str, "job_id", "name", "queue")
        _check(fields, dict, "inputs")
        if "sealed" in fields:
            _check(fields, str, "sealed")
        _check(fields, int, "attempt", "max_retries", "delivery")
        _check(fields, float | int, "timeout", "enqueued_at", "not_before")
        if fields["attempt"] < 0 or fields["max_retries"] < 0 or fields["delivery"] < 0:
            raise ValueError("a job envelope's attempt, max_retries and delivery are not negative")
        if not all(math.isfinite(fields[name]) for name in ("timeout", "enqueued_at", "not_before")):
            raise ValueError("a job envelope's times are finite")
        if fields["signature"] is not None and not isinstance(fields["signature"], str):
            raise ValueError("a job envelope's signature is a string or null")
        if fields["organization_id"] != actor.organization_id:
            raise ValueError("a job envelope's organization is its actor's")
        return cls(
            job_id=fields["job_id"],
            name=fields["name"],
            queue=fields["queue"],
            inputs=fields["inputs"],
            actor=actor,
            organization_id=actor.organization_id,
            max_retries=fields["max_retries"],
            timeout=fields["timeout"],
            enqueued_at=fields["enqueued_at"],
            not_before=fields["not_before"],
            attempt=fields["attempt"],
            delivery=fields["delivery"],
            signature=fields["signature"],
            sealed=fields.get("sealed"),
        )

    @classmethod
    def from_json(cls, text: str | bytes) -> "Envelope":
        return cls.from_dict(json.loads(text))


def _check(fields: dict[str, Any], kind: Any, *names: str) -> None:
    for name in names:
        value = fields[name]
        if isinstance(value, bool) or not isinstance(value, kind):
            raise ValueError(f"a job envelope's {name} has the wrong type")


@dataclass(frozen=True)
class JobStatus:
    """What can be told about a job: its state and progress, never its inputs. `error` is the
    class name of what stopped it, never a message. `checkpoint` has a default, so a status stored
    before it existed still reads."""

    id: str
    name: str
    queue: str
    state: JobState
    attempts: int
    done: int | None
    total: int | None
    note: str | None
    error: str | None
    queued_by: ActorRef
    organization_id: int | None
    created_at: float
    finished_at: float | None
    checkpoint: int | None = None
    """The rows a chunked loop (`Context.chunks`) has committed in total, where a retry resumes; None
    if none has. Kept for the job, not shown in the public status (`done` shows the same count)."""
    checkpoint_seal: str | None = None
    """HMAC of `checkpoint` with a key derived from APP_KEY (`bast.jobs.chunks.seal_checkpoint`): a
    checkpoint someone wrote to the queue without the key is not trusted. Never shown either."""

    @classmethod
    def queued(cls, envelope: Envelope) -> "JobStatus":
        """The status of `envelope` as it is queued."""
        return cls(
            id=envelope.job_id,
            name=envelope.name,
            queue=envelope.queue,
            state="queued",
            attempts=envelope.attempt,
            done=None,
            total=None,
            note=None,
            error=None,
            queued_by=envelope.actor,
            organization_id=envelope.organization_id,
            created_at=envelope.enqueued_at,
            finished_at=None,
        )


def _key() -> bytes | None:
    return derived_key(_KEY_LABEL)


def _signature(envelope: Envelope, key: bytes) -> str:
    signed = {name: value for name, value in envelope.to_dict().items() if name not in _UNSIGNED}
    canonical = json.dumps(signed, sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(key, canonical, hashlib.sha256).hexdigest()


def sign(envelope: Envelope) -> Envelope:
    """`envelope` signed with the current APP_KEY (unsigned when there is none)."""
    key = _key()
    return replace(envelope, signature=None if key is None else _signature(envelope, key))


def verify(envelope: Envelope) -> bool:
    """Whether `envelope` carries a valid signature for any configured key: APP_KEY, APP_KEY_NEXT
    (staged), or an APP_KEY_PREVIOUS entry (always true without APP_KEY: envelopes are not signed
    then). Each candidate is compared in constant time."""
    candidates = candidate_keys(_KEY_LABEL)
    if not candidates:
        return True
    return envelope.signature is not None and any(_signed_with(envelope, key) for key in candidates)


def signed_with_current(envelope: Envelope) -> bool:
    """Whether `envelope` carries a valid signature for APP_KEY itself (always true without one): an
    envelope that `verify`s but is not signed with the current key is re-signed when written again."""
    key = _key()
    return key is None or _signed_with(envelope, key)


def check_signature(envelope: Envelope) -> Literal["current", "other", "rejected"]:
    """`verify` and `signed_with_current` in one pass, as the worker needs both: "current" if signed
    with APP_KEY (or there is no usable APP_KEY), "other" if signed with another configured key (staged
    or previous: it runs, and is re-signed when written again), else "rejected". APP_KEY is tried
    first, so an envelope it signed, the usual case, costs one HMAC."""
    current = _key()
    if current is None:
        return "current"
    if envelope.signature is None:
        return "rejected"
    if _signed_with(envelope, current):
        return "current"
    others = (key for key in candidate_keys(_KEY_LABEL) if key != current)
    return "other" if any(_signed_with(envelope, key) for key in others) else "rejected"


def _signed_with(envelope: Envelope, key: bytes) -> bool:
    return envelope.signature is not None and hmac.compare_digest(envelope.signature, _signature(envelope, key))


_UNSAFE: Final = re.compile(r"[^\w.:/@+=-]")
_MAX_FIELD: Final = 200


def clean(text: str, *, whole: bool = False) -> str:
    """`text` fit for one output line: whitespace and control characters (an envelope's name and id
    are not checked before a worker prints them) become "?", and it is cut short (unless `whole`)."""
    cleaned = _UNSAFE.sub("?", text)
    return cleaned if whole else cleaned[:_MAX_FIELD]
