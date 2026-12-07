"""What in the queue still needs an old APP_KEY (`key_report`, for `panther key:status`), and moving
every waiting or parked job to the current key (`reseal_all`, for `panther key:reseal`).

A job needs an old key when its envelope verifies only with a staged or previous key, when its sealed
inputs (`Envelope.sealed`, a job's secret inputs: `bast.jobs.sealed`) open only with one, or, for a
`mail.send` job, when its sealed message opens only with one: the runner re-signs an envelope it
retries, but leaves what was sealed as it was, so a job can carry a current signature over inputs or a
message only an old key opens. Dropping that key would park the job (InvalidInput) or the mail
(undecryptable), so it counts, and is resealed, like an old signature.

Only a job some configured key verifies is touched: one no configured key verifies (after a leak, or
a forgery) is counted and left for review (`jobs:reseal`, per job). A job in flight is left too: the
runner re-signs it when it retries or parks it, and `key_report` counts it apart so the operator
knows to wait. Each write is a compare-and-set on the stored envelope (`replace_envelope`), so a
worker taking the job, or anyone changing it, between the read and the write wins, and the job is
counted as skipped. Running it again finds nothing more to do.

Neither function reads, returns or reports a key, a signature, a message's content or a sealed
input: counts only.

After a leak the old key is configured nowhere, so what it signed is refused (parked as
"EnvelopeRejected") and `reseal_all` leaves it alone: it might be a forgery made with the leaked key.
Such a job comes back one at a time, reviewed (`panther jobs:reseal`): `review_of` and, for a
`mail.send` job, `mail_review` are what the operator sees, and `reseal_one` re-signs exactly the
envelope they saw (a compare-and-set) and queues it again. What the job sealed was sealed with the
leaked key too: the operator gives it, once, for that one run, and both keys are derived from it: for
a `mail.send` job's message `mail_keys` (`bast.mail.sealed.mail_key_from`), so the recipients and
subject can be shown, and for sealed inputs `input_keys` (`bast.jobs.sealed.inputs_key_from`), checked
with `check_inputs_open`. Both are sealed again with APP_KEY; the sealed inputs are never shown.
"""

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Final, Literal

from bast._redaction import REDACTED
from bast.jobs import sealed as sealed_inputs
from bast.jobs.drivers import QueueDriver
from bast.jobs.envelope import Envelope, JobStatus, sign, signed_with_current, verify
from bast.keys import candidate_keys, derived_key, previous_keys
from bast.settings import get_settings

MAIL_JOB: Final = "mail.send"
"""The job whose `inputs["message"]` is sealed with a key from APP_KEY (`bast.mail.sealed`)."""

if TYPE_CHECKING:
    from bast.mail.message import Message

type _Standing = Literal["current", "old", "unverifiable", "unopenable"]


@dataclass(frozen=True)
class KeyReport:
    """The keys configured (how many, never which) and the stored jobs by the key they need.

    `old_key_only` counts waiting (ready, delayed) and parked jobs that need a staged or previous key;
    `in_flight_old` those a worker holds now. `unverifiable` counts jobs no configured key verifies,
    and `unopenable` jobs a configured key verifies whose sealed inputs, or mail message, no
    configured key opens, in any state: both are refused when they run, whatever keys are dropped."""

    staged: bool
    previous: int
    current: int
    old_key_only: int
    unverifiable: int
    unopenable: int
    in_flight_old: int


@dataclass(frozen=True)
class ResealResult:
    """What `reseal_all` did: jobs moved to the current key, jobs it could not write (taken or changed
    meanwhile), jobs it left because no configured key opens their sealed inputs or mail message, and jobs left for
    review because no configured key verifies their envelope (the last two counted in every state, as
    `key_report` counts them)."""

    resealed: int
    skipped: int
    unopenable: int
    unverifiable: int


SEALED: Final = "(sealed: not shown)"
"""What a review shows for a sealed input (a job's secret input, or a `mail.send` job's message) in
place of a digest or a value."""


@dataclass(frozen=True)
class Review:
    """What `panther jobs:reseal` shows of a parked job before it is re-signed.

    Everything here but `job_id` comes from the parked envelope or its stored status, neither of which
    is trusted (usually no configured key verifies the envelope): it is only what they claim, and is
    shown labelled so. Inputs are given as `input_digests` (name, first 12 hex digits of a SHA-256 over
    the value's canonical JSON: enough to tell two jobs apart or match a value you know, without
    showing it), and as `input_values` (name, canonical JSON) for `--show-inputs`, kept out of the repr.
    A sealed input is neither: it is `SEALED` in both. That is a `mail.send` job's message (its
    recipients and subject come from `mail_review`; the body is never read out), and each name of a
    job with sealed inputs whose public value is the "[redacted]" placeholder (its value is never
    opened here). Nothing in it is cleaned for a terminal:
    whoever prints it neutralises control characters."""

    job_id: str
    name: str
    queue: str
    enqueued_at: float
    attempts: int
    claimed_actor: str
    claimed_organization: int | None
    input_digests: tuple[tuple[str, str], ...]
    input_values: tuple[tuple[str, str], ...] = field(repr=False)


@dataclass(frozen=True)
class MailReview:
    """The recipients (kind "to", "cc" or "bcc", and address: a forged mail could hide a copy in bcc)
    and the subject a `mail.send` job's message claims, never its body."""

    recipients: tuple[tuple[str, str], ...]
    subject: str


class MessageNotOpened(ValueError):
    """A mail job's message opens with none of the keys tried: the old APP_KEY that sealed it may."""


class InputsNotOpened(ValueError):
    """A job's sealed inputs open with none of the keys tried: the old APP_KEY that sealed them may."""


class InputsDoNotMatch(ValueError):
    """A job's sealed inputs are not the inputs its review shows, their secrets aside, or cannot be
    checked (no job of its name is registered): whoever wrote it (holding a leaked key) may show one
    job and run another, so it is not resealed."""


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _as_text(value: Any) -> str:
    """An input's value as text to show: a string as it is, anything else as its canonical JSON."""
    return value if isinstance(value, str) else _canonical(value)


def input_digest(value: Any) -> str:
    """The first 12 hex digits of SHA-256 over `value`'s canonical JSON (sorted keys, no spaces)."""
    return hashlib.sha256(_canonical(value).encode()).hexdigest()[:12]


def review_of(envelope: Envelope, status: JobStatus) -> Review:
    """What to show of the parked `envelope` (its parked `status` beside it). Opens nothing: a mail
    job's recipients and subject are `mail_review`'s, once the key that opens it is known, and sealed
    inputs are never shown."""
    actor = envelope.actor
    names = sorted(envelope.inputs)
    sealed = {"message"} if envelope.name == MAIL_JOB else set[str]()
    if envelope.sealed is not None:  # a secret's public value is the placeholder: its digest says nothing
        sealed |= {name for name in names if envelope.inputs[name] == REDACTED}
    return Review(
        job_id=envelope.job_id,
        name=envelope.name,
        queue=envelope.queue,
        enqueued_at=envelope.enqueued_at,
        attempts=status.attempts,
        claimed_actor=actor.type if actor.id is None else f"{actor.type}:{actor.id}",
        claimed_organization=envelope.organization_id,
        input_digests=tuple(
            (name, SEALED if name in sealed else input_digest(envelope.inputs[name])) for name in names
        ),
        input_values=tuple((name, SEALED if name in sealed else _as_text(envelope.inputs[name])) for name in names),
    )


def mail_review(envelope: Envelope, *, mail_keys: Sequence[bytes] = ()) -> MailReview:
    """The recipients and subject of a `mail.send` job's message, opened with `mail_keys` (mail keys,
    `bast.mail.sealed.mail_key_from`) or a configured key. `MessageNotOpened` when no key tried opens
    it; ValueError when it is no sealed message or no valid message (no key would help). Neither
    quotes the message or a key."""
    _, message = _opened(envelope, mail_keys)
    recipients = (
        *(("to", address) for address in message.to),
        *(("cc", address) for address in message.cc),
        *(("bcc", address) for address in message.bcc),
    )
    return MailReview(recipients=recipients, subject=message.subject)


def check_inputs_open(envelope: Envelope, *, input_keys: Sequence[bytes] = ()) -> None:
    """Whether the job's sealed inputs open with `input_keys` (`bast.jobs.sealed.inputs_key_from`) or a
    configured key, and are the inputs its review shows: nothing when they are (or nothing is sealed).
    `InputsNotOpened` when no key tried opens them. `InputsDoNotMatch` when they hold other inputs than
    the ones shown, or, before any key is tried, when the app registers no job of its name.
    ConfigurationError when there is no key to try at all (no usable APP_KEY and no `input_keys`).
    What they hold stays here: a review shows no sealed input."""
    if envelope.sealed is not None:
        _checked_inputs(envelope, input_keys)


async def reseal_one(
    driver: QueueDriver,
    envelope: Envelope,
    *,
    mail_keys: Sequence[bytes] = (),
    input_keys: Sequence[bytes] = (),
) -> bool:
    """Re-sign the parked `envelope` (as `parked_envelope` read it, and the operator reviewed it) with
    APP_KEY, what it sealed sealed again with it first (a `mail.send` job's message opened with
    `mail_keys`, its sealed inputs with `input_keys`, either or a configured key), and queue it again.
    False, and nothing changed, if the stored job is no longer exactly `envelope` (changed, taken or
    requeued since it was read); False too if it was written but someone queued it meanwhile.
    Nothing changed either, and raised: ValueError if what it sealed does not open (`MessageNotOpened`,
    `InputsNotOpened` when a key would help) or its sealed inputs are not the ones shown
    (`InputsDoNotMatch`), and ConfigurationError when there is no key to try (no usable APP_KEY).

    It does not check that `envelope` verifies: re-signing what nobody can vouch for is the point, and
    the review before it is the check. That is why sealed inputs must be what the review showed: the
    worker runs with them, not with the public copy."""
    inputs = envelope.inputs
    message: tuple[Any, str] | None = None  # the message as it was, and sealed again
    if envelope.name == MAIL_JOB:
        from bast.mail.sealed import seal

        data, _ = _opened(envelope, mail_keys)  # sealed again as it was, not as `Message` would write it
        message = (inputs.get("message"), seal(data))
        inputs = {**inputs, "message": message[1]}
    sealed = envelope.sealed
    if sealed is not None:
        opened = _with_message(_checked_inputs(envelope, input_keys), message)
        sealed = sealed_inputs.seal(opened, name=envelope.name, job_id=envelope.job_id)
    if not await driver.replace_envelope(envelope, sign(replace(envelope, inputs=inputs, sealed=sealed))):
        return False
    return await driver.requeue(envelope.job_id)


def _with_message(opened: dict[str, Any], message: tuple[Any, str] | None) -> dict[str, Any]:
    """A mail job's sealed inputs with its message sealed again as in its public copy: the worker runs
    with the sealed inputs, so they must carry the resealed message too."""
    if message is None or opened.get("message") != message[0]:
        return opened
    return {**opened, "message": message[1]}


def _opened(envelope: Envelope, mail_keys: Sequence[bytes]) -> tuple[dict[str, Any], "Message"]:
    """A mail job's message (its data, and parsed), opened with `mail_keys` or any configured key.
    `MessageNotOpened` when none opens it, ValueError when it is not a sealed message or not a valid
    message; neither names more than the problem (never the message or a key)."""
    from bast.mail.message import Message
    from bast.mail.sealed import KEY_LABEL, unseal

    text = envelope.inputs.get("message")
    if not isinstance(text, str):
        raise ValueError("The job's message is not a sealed message")  # noqa: TRY004  (the contract is ValueError)
    data: dict[str, Any] | None = None
    try:
        data = unseal(text, keys=(*mail_keys, *candidate_keys(KEY_LABEL)))
    except ValueError:
        pass
    if data is None:  # raised outside the `except`, so the exception has no __context__ (it may quote the message)
        raise MessageNotOpened("The job's message does not open with the key given or any configured key")
    return data, Message.from_json(data)  # ValueError naming the bad field, never its value


def _opened_inputs(envelope: Envelope, input_keys: Sequence[bytes]) -> dict[str, Any]:
    """A job's sealed inputs opened with `input_keys` or any configured key; `InputsNotOpened` (naming
    no key, value or ciphertext) when none opens them."""
    assert envelope.sealed is not None
    keys = (*input_keys, *candidate_keys(sealed_inputs.KEY_LABEL))
    try:
        return sealed_inputs.unseal(envelope.sealed, name=envelope.name, job_id=envelope.job_id, keys=keys)
    except ValueError:
        pass
    # raised outside the `except`, so the exception has no __context__
    raise InputsNotOpened("The job's sealed inputs do not open with the key given or any configured key")


def _checked_inputs(envelope: Envelope, input_keys: Sequence[bytes]) -> dict[str, Any]:
    """`_opened_inputs`, refused (`InputsDoNotMatch`, naming no value) unless they are what the
    envelope's public inputs show: validated with the job's input model, as the worker will, and split
    again by `bast.jobs.job.envelope_inputs`, the function queueing it used, so the public copy is
    redacted where each secret really sits, never where a plain value merely shares a secret's name.
    Compared as canonical JSON so `true` is not `1`. Inputs the job would not accept, or could not have
    been queued with, are refused the same way. A name this app registers no job for is refused before
    anything is opened: without its spec nobody can say which values were secret, and nothing could
    run it now anyway."""
    from pydantic import ValidationError

    from bast.actions import registry
    from bast.errors import InvalidInput
    from bast.jobs.job import Job, envelope_inputs
    from bast.uploads.upload import JOB_CONTEXT

    spec = registry.get(envelope.name)
    if spec is None or not issubclass(spec.action_cls, Job):
        raise InputsDoNotMatch(
            "The job's name is not a job this app runs: its sealed inputs cannot be checked against the "
            "inputs shown, and it was not resealed"
        )
    opened = _opened_inputs(envelope, input_keys)
    try:
        _, public = envelope_inputs(spec, spec.input_model.model_validate(opened, context={JOB_CONTEXT: True}))
    except (ValidationError, InvalidInput):
        public = None
    if public is None or _canonical(public) != _canonical(envelope.inputs):
        raise InputsDoNotMatch(
            "The job's sealed inputs do not match the inputs shown for it: it may be forged, and was not resealed"
        )
    return opened


async def key_report(driver: QueueDriver) -> KeyReport:
    """Count the stored jobs (one snapshot of the queue) by the key they need now."""
    settings = get_settings()
    next_key = settings.app_key_next
    tally = {"current": 0, "old": 0, "unverifiable": 0, "unopenable": 0, "in_flight_old": 0}
    for envelope, where in await driver.stored_envelopes():
        standing = _standing(envelope)
        if standing == "old" and where == "in_flight":
            tally["in_flight_old"] += 1
        else:
            tally[standing] += 1
    return KeyReport(
        staged=next_key is not None and bool(next_key.get_secret_value().strip()),
        previous=len(previous_keys(settings)),
        current=tally["current"],
        old_key_only=tally["old"],
        unverifiable=tally["unverifiable"],
        unopenable=tally["unopenable"],
        in_flight_old=tally["in_flight_old"],
    )


async def reseal_all(driver: QueueDriver) -> ResealResult:
    """Re-sign with APP_KEY every waiting or parked job that needs an old key (re-encrypting its sealed
    inputs and a mail job's message first), each in one compare-and-set; leave in-flight, unverifiable
    and unopenable jobs alone. No match check as `reseal_one` makes: a configured key verifies every
    job it writes."""
    resealed = skipped = unopenable = unverifiable = 0
    for envelope, where in await driver.stored_envelopes():
        standing, message, inputs = _assessed(envelope)
        if standing == "unverifiable":
            unverifiable += 1
            continue
        if standing == "unopenable":
            unopenable += 1
            continue
        if where == "in_flight" or standing == "current":
            continue
        if await driver.replace_envelope(envelope, _resealed(envelope, message, inputs)):
            resealed += 1
        else:
            skipped += 1
    return ResealResult(resealed=resealed, skipped=skipped, unopenable=unopenable, unverifiable=unverifiable)


type _Opened = tuple[Literal["current", "old", "unopenable"], dict[str, Any] | None]
"""What a job sealed (its message, or its inputs): the key it needs, and what it holds once opened
(None when unopenable, or with no APP_KEY), opened once and kept for `_resealed`."""


def _standing(envelope: Envelope) -> _Standing:
    return _assessed(envelope)[0]


def _assessed(envelope: Envelope) -> tuple[_Standing, _Opened | None, _Opened | None]:
    """Whether the job needs only APP_KEY, an old key, or opens with none: its envelope by signature,
    its sealed inputs and a mail job's message too ("unopenable": the envelope verifies, but what it
    sealed opens with no configured key); with the message and the inputs as opened."""
    if not verify(envelope):
        return "unverifiable", None, None
    message, inputs = _message_standing(envelope), _inputs_standing(envelope)
    sealed = {part[0] for part in (message, inputs) if part is not None}
    if "unopenable" in sealed:
        return "unopenable", message, inputs
    if "old" in sealed or not signed_with_current(envelope):
        return "old", message, inputs
    return "current", message, inputs


def _inputs_standing(envelope: Envelope) -> _Opened | None:
    """For a job with sealed inputs: whether they open with the current key, only with an old one, or
    with none, and what they hold (None when nothing is sealed)."""
    if envelope.sealed is None:
        return None
    current = derived_key(sealed_inputs.KEY_LABEL)
    if current is None:  # no APP_KEY: nothing was sealed with one, and nothing can be resealed
        return "current", None
    for keys in ([current], None):  # the current key alone, then every configured one
        try:
            data = sealed_inputs.unseal(envelope.sealed, name=envelope.name, job_id=envelope.job_id, keys=keys)
        except ValueError:
            continue
        return ("current" if keys is not None else "old"), data
    return "unopenable", None


def _message_standing(envelope: Envelope) -> _Opened | None:
    """For a mail job: whether its sealed message opens with the current key, only with an old one,
    or with none, and what it holds (None for any other job)."""
    if envelope.name != MAIL_JOB:
        return None
    from bast.mail.sealed import KEY_LABEL, unseal

    message = envelope.inputs.get("message")
    if not isinstance(message, str):
        return "unopenable", None
    current = derived_key(KEY_LABEL)
    if current is None:  # no APP_KEY: nothing was sealed with one, and nothing can be resealed
        return "current", None
    for keys in ([current], None):  # the current key alone, then every configured one
        try:
            data = unseal(message, keys=keys)
        except ValueError:
            continue
        return ("current" if keys is not None else "old"), data
    return "unopenable", None


def _resealed(envelope: Envelope, message: _Opened | None, inputs: _Opened | None) -> Envelope:
    """`envelope` signed with APP_KEY, its sealed inputs and a mail job's message (as `_assessed` opened
    them) sealed again with it first, when an old key sealed them."""
    public = envelope.inputs
    moved: tuple[Any, str] | None = None
    if message is not None and message[0] == "old" and message[1] is not None:
        from bast.mail.sealed import seal

        moved = (public.get("message"), seal(message[1]))
        public = {**public, "message": moved[1]}
    sealed = envelope.sealed
    if inputs is not None and inputs[1] is not None:
        opened = _with_message(inputs[1], moved)  # a moved message moves in the sealed copy too
        if inputs[0] == "old" or opened is not inputs[1]:
            sealed = sealed_inputs.seal(opened, name=envelope.name, job_id=envelope.job_id)
    return sign(replace(envelope, inputs=public, sealed=sealed))
