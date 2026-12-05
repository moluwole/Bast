"""What in the queue still needs an old APP_KEY (`key_report`, for `panther key:status`), and moving
every waiting or parked job to the current key (`reseal_all`, for `panther key:reseal`).

A job needs an old key when its envelope verifies only with a staged or previous key, or, for a
`mail.send` job, when its sealed message opens only with one: the runner re-signs an envelope it
retries, but leaves the message as it was sealed, so a mail job can carry a current signature over
a message only an old key opens. Dropping that key would park the mail as undecryptable, so it
counts, and is resealed, like an old signature.

Only a job some configured key verifies is touched: one no configured key verifies (after a leak, or
a forgery) is counted and left for review (`jobs:reseal`, per job). A job in flight is left too: the
runner re-signs it when it retries or parks it, and `key_report` counts it apart so the operator
knows to wait. Each write is a compare-and-set on the stored envelope (`replace_envelope`), so a
worker taking the job, or anyone changing it, between the read and the write wins, and the job is
counted as skipped. Running it again finds nothing more to do.

Neither function reads, returns or reports a key, a signature, or a message's content: counts only.

After a leak the old key is configured nowhere, so what it signed is refused (parked as
"EnvelopeRejected") and `reseal_all` leaves it alone: it might be a forgery made with the leaked key.
Such a job comes back one at a time, reviewed (`panther jobs:reseal`): `review_of` is what the
operator sees, and `reseal_one` re-signs exactly the envelope they saw (a compare-and-set) and queues
it again. For a `mail.send` job the message was sealed with the leaked key too: the operator gives
it (`mail_keys`, from `bast.mail.sealed.mail_key_from`) for that one run, so the recipients and
subject can be shown and the message sealed again with APP_KEY.
"""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Final, Literal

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
    `in_flight_old` those a worker holds now. `unverifiable` counts jobs no configured key opens, in
    any state: refused when they run, whatever keys are dropped."""

    staged: bool
    previous: int
    current: int
    old_key_only: int
    unverifiable: int
    in_flight_old: int


@dataclass(frozen=True)
class ResealResult:
    """What `reseal_all` did: jobs moved to the current key, jobs it could not write (taken or changed
    meanwhile, or a mail whose message no configured key opens), and jobs left for review because no
    configured key verifies their envelope (counted in every state)."""

    resealed: int
    skipped: int
    unverifiable: int


@dataclass(frozen=True)
class Review:
    """What `panther jobs:reseal` shows of a parked job before it is re-signed.

    The envelope it comes from is not trusted (usually no configured key verifies it), so
    `claimed_actor`, `claimed_organization`, `mail_to` and `mail_subject` are only what it claims.
    Other inputs are named (sorted), never shown: a value may be a secret. `mail_to` is every
    recipient of a `mail.send` job (to, then cc, then bcc: a forged mail could hide one in bcc), and
    with `mail_subject` is None for any other job; the body is never read out. `attempts` comes from
    the parked status. Nothing in it is cleaned for a terminal: whoever prints it neutralises control
    characters."""

    job_id: str
    name: str
    queue: str
    enqueued_at: float
    attempts: int
    claimed_actor: str
    claimed_organization: int | None
    input_names: tuple[str, ...]
    mail_to: tuple[str, ...] | None
    mail_subject: str | None


def review_of(envelope: Envelope, status: JobStatus, *, mail_keys: Sequence[bytes] = ()) -> Review:
    """What to show of the parked `envelope` (its parked `status` beside it). A `mail.send` job's
    message is opened with `mail_keys` (mail keys, `bast.mail.sealed.mail_key_from`) or a configured
    key; ValueError (never quoting the message or a key) when none opens it or it is not a message."""
    mail_to: tuple[str, ...] | None = None
    mail_subject: str | None = None
    if envelope.name == MAIL_JOB:
        _, message = _opened(envelope, mail_keys)
        mail_to = (*message.to, *message.cc, *message.bcc)
        mail_subject = message.subject
    actor = envelope.actor
    return Review(
        job_id=envelope.job_id,
        name=envelope.name,
        queue=envelope.queue,
        enqueued_at=envelope.enqueued_at,
        attempts=status.attempts,
        claimed_actor=actor.type if actor.id is None else f"{actor.type}:{actor.id}",
        claimed_organization=envelope.organization_id,
        input_names=tuple(sorted(envelope.inputs)),
        mail_to=mail_to,
        mail_subject=mail_subject,
    )


async def reseal_one(driver: QueueDriver, envelope: Envelope, *, mail_keys: Sequence[bytes] = ()) -> bool:
    """Re-sign the parked `envelope` (as `parked_envelope` read it, and the operator reviewed it) with
    APP_KEY, a `mail.send` job's message sealed again with it first (opened with `mail_keys` or a
    configured key), and queue it again. False, and nothing changed, if the stored job is no longer
    exactly `envelope` (changed, taken or requeued since it was read); False too if it was written
    but someone queued it meanwhile. ValueError, nothing changed, if a mail job's message does not open.

    It does not check that `envelope` verifies: re-signing what nobody can vouch for is the point, and
    the review before it is the check. So only call it for an envelope a person has just reviewed."""
    resealed = envelope
    if envelope.name == MAIL_JOB:
        from bast.mail.sealed import seal

        data, _ = _opened(envelope, mail_keys)  # sealed again as it was, not as `Message` would write it
        resealed = replace(envelope, inputs={**envelope.inputs, "message": seal(data)})
    if not await driver.replace_envelope(envelope, sign(resealed)):
        return False
    return await driver.requeue(envelope.job_id)


def _opened(envelope: Envelope, mail_keys: Sequence[bytes]) -> tuple[dict[str, Any], "Message"]:
    """A mail job's message (its data, and parsed), opened with `mail_keys` or any configured key.
    ValueError (naming the problem, never quoting the message or a key) when none opens it or it is not
    a valid message."""
    from bast.mail.message import Message
    from bast.mail.sealed import KEY_LABEL, unseal

    text = envelope.inputs.get("message")
    try:  # anything but text is no sealed message: as "" it opens with no key
        data = unseal(text if isinstance(text, str) else "", keys=(*mail_keys, *candidate_keys(KEY_LABEL)))
    except ValueError:
        raise ValueError("The job's message does not open with the key given or any configured key") from None
    return data, Message.from_json(data)


async def key_report(driver: QueueDriver) -> KeyReport:
    """Count the stored jobs (one snapshot of the queue) by the key they need now."""
    settings = get_settings()
    next_key = settings.app_key_next
    tally = {"current": 0, "old": 0, "unverifiable": 0, "in_flight_old": 0}
    for envelope, where in await driver.stored_envelopes():
        standing = _standing(envelope)
        if standing == "unopenable":
            standing = "unverifiable"  # refused when it runs: no key to drop would change that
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
        in_flight_old=tally["in_flight_old"],
    )


async def reseal_all(driver: QueueDriver) -> ResealResult:
    """Re-sign with APP_KEY every waiting or parked job that needs an old key (re-encrypting a mail
    job's message first), each in one compare-and-set; leave in-flight and unverifiable jobs alone."""
    resealed = skipped = unverifiable = 0
    for envelope, where in await driver.stored_envelopes():
        standing = _standing(envelope)
        if standing == "unverifiable":
            unverifiable += 1
            continue
        if where == "in_flight" or standing == "current":
            continue
        if standing == "unopenable":
            skipped += 1
            continue
        if await driver.replace_envelope(envelope, _resealed(envelope)):
            resealed += 1
        else:
            skipped += 1
    return ResealResult(resealed=resealed, skipped=skipped, unverifiable=unverifiable)


def _standing(envelope: Envelope) -> _Standing:
    """Whether the job needs only APP_KEY, an old key, or opens with none: its envelope by signature,
    and a mail job's message too ("unopenable": the envelope verifies, the message opens with no key)."""
    if not verify(envelope):
        return "unverifiable"
    message = _message_standing(envelope)
    if message == "unopenable":
        return "unopenable"
    if message == "old" or not signed_with_current(envelope):
        return "old"
    return "current"


def _message_standing(envelope: Envelope) -> Literal["current", "old", "unopenable"] | None:
    """For a mail job: whether its sealed message opens with the current key, only with an old one,
    or with none (None for any other job)."""
    if envelope.name != MAIL_JOB:
        return None
    from bast.mail.sealed import KEY_LABEL, unseal

    message = envelope.inputs.get("message")
    if not isinstance(message, str):
        return "unopenable"
    current = derived_key(KEY_LABEL)
    if current is None:  # no APP_KEY: nothing was sealed with one, and nothing can be resealed
        return "current"
    for keys in ([current], None):  # the current key alone, then every configured one
        try:
            unseal(message, keys=keys)
        except ValueError:
            continue
        return "current" if keys is not None else "old"
    return "unopenable"


def _resealed(envelope: Envelope) -> Envelope:
    """`envelope` signed with APP_KEY, a mail job's message sealed again with it first."""
    if _message_standing(envelope) == "old":
        from bast.mail.sealed import reseal

        envelope = replace(envelope, inputs={**envelope.inputs, "message": reseal(envelope.inputs["message"])})
    return sign(envelope)
