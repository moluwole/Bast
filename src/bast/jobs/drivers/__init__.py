"""Where queued jobs wait: the `QueueDriver` protocol every queue backend implements.

Drivers store envelopes in their signed form (see `bast.jobs.envelope`) and never sign or check
them: the dispatcher signs, the worker checks (and re-signs, with the current key, an envelope it
retries or parks that a staged or previous key signed).

Settling a job (`ack`, `retry`, `park`) and writing its status while it runs (`update_status`) are
fenced on the delivery: they apply only while the caller still holds the job's current delivery
(the job is in flight, and the caller's `envelope.delivery` is the one the driver gave out last;
the driver counts deliveries up on every take, requeues included). A worker
that took too long, whose job was delivered again to another worker, changes nothing (the call
returns False), so it can neither undo nor duplicate the new delivery, nor overwrite its status.

Re-signing after an APP_KEY change (`stored_envelopes`, `parked_envelope`, `replace_envelope`) is
fenced the other way round: an envelope is replaced only while no worker holds it, and only if it is
still the one the caller read, so a reseal racing a worker loses cleanly and never rewrites a job
that is running.
"""

from collections.abc import Sequence
from typing import Literal, Protocol

from bast.jobs.envelope import DELIVERY_STATE, Envelope, JobStatus

type Stored = Literal["ready", "delayed", "in_flight", "parked"]
"""Where a stored envelope is: waiting and due, waiting and not yet due, taken by a worker, or parked."""


class QueueDriver(Protocol):
    async def push(self, envelope: Envelope, *, status: JobStatus | None = None) -> bool:
        """Queue `envelope`; it becomes due at its `not_before`. `status`, if given, is stored in
        the same step: never a status without its job. A job whose id already exists (waiting, in
        flight, parked, or finished with its status still kept) is left as it is, in the same
        atomic step: pushing the same id twice queues it once. True if it was stored, False if the
        id already existed (nothing changed)."""
        ...

    async def reserve(self, queues: Sequence[str], *, wait: float) -> Envelope | None:
        """The next due job of `queues` (earlier queues first), waiting up to `wait` seconds for
        one, or None. The job is in flight until it is acknowledged, retried or parked; one not
        settled within its `timeout` plus `job_visibility_margin` is delivered again, its `attempt`
        one higher. The envelope's `delivery` is this delivery's number (one higher on every take)."""
        ...

    async def ack(self, envelope: Envelope, *, status: JobStatus | None = None) -> bool:
        """The job is done: forget it, storing its final `status` in the same step. False (and
        nothing changed) if `envelope` is no longer the job's current delivery."""
        ...

    async def retry(self, envelope: Envelope, *, delay: float, status: JobStatus | None = None) -> bool:
        """Deliver the job again in `delay` seconds, its `attempt` one higher, storing `status` in
        the same step. `envelope` (its signed fields and signature) becomes the stored one: the
        worker verified it, and re-signed it if it was not signed with the current key. False (and
        nothing changed) if `envelope` is no longer the job's current delivery."""
        ...

    async def park(
        self, envelope: Envelope, *, state: Literal["failed", "denied"], error: str, trusted: bool = True
    ) -> bool:
        """Set the job aside, not to run again until `requeue`d; its status becomes `state` with
        `error` (a class name). False (and nothing changed) if `envelope` is no longer the job's
        current delivery.

        A trusted `envelope` becomes the stored one, as with `retry`. `trusted=False` is for an
        envelope that failed its signature check: its content is not believed, so only a status that
        already exists is updated, and none is built from the envelope (whose `queued_by` and
        `organization_id` could be forged); the stored envelope need not be rewritten."""
        ...

    async def set_status(self, status: JobStatus) -> None:
        """Store `status`, unfenced; a finished one expires after `job_status_retention` seconds.
        An unfinished status never replaces a finished one (nor takes its expiry away).

        Never for a job in flight: its worker settles from the status it last wrote (fenced, with
        `update_status`), so an unfenced write in between would be overwritten by the ack."""
        ...

    async def update_status(self, envelope: Envelope, status: JobStatus) -> bool:
        """Store `status` for the running job, fenced like `ack`: False (and nothing changed) if
        `envelope` is no longer the job's current delivery."""
        ...

    async def get_status(self, job_id: str) -> JobStatus | None:
        """The job's status, or None (never queued, or expired)."""
        ...

    async def parked(self, limit: int = 100) -> list[JobStatus]:
        """The parked jobs' statuses, most recently parked first."""
        ...

    async def requeue(self, job_id: str) -> bool:
        """Queue a parked job again, its attempts reset; False if no such job is parked. An
        existing status goes back to `queued`; none is built from the (unchecked) envelope."""
        ...

    async def stored_envelopes(self) -> list[tuple[Envelope, Stored]]:
        """Every stored envelope, with where it is: waiting (`ready` once due, by the driver's
        clock, or `delayed` until then), `in_flight`, or `parked`; its delivery state is the
        current one (`delivery` the last given out). An entry that is not an envelope is left out.
        Envelopes are not checked: what they claim is unverified.

        No job that exists throughout the call is missed, even one that moves meanwhile (taken,
        retried, parked); one that finishes, or is first pushed, meanwhile may or may not be listed."""
        ...

    async def is_parked(self, job_id: str) -> bool:
        """Whether a job with this id is parked now, even one whose entry is not a readable envelope
        (which `parked_envelope` cannot return): lets a command tell "no such job" from "parked, but
        nothing to queue again"."""
        ...

    async def parked_envelope(self, job_id: str) -> tuple[Envelope, JobStatus] | None:
        """The parked job's envelope (not checked: its signature may be wrong) and its parked status
        (as `parked` lists it), or None if it is not parked or its entry cannot be read."""
        ...

    async def replace_envelope(self, current: Envelope, new: Envelope) -> bool:
        """Store `new` as the job's envelope in place of `current`, in one atomic step, but only if
        the job is waiting (ready or delayed) or parked, not in flight, and its stored envelope still
        signs the same content with the same signature as `current` (delivery state aside). The
        job keeps its place in line, its delivery state (`attempt`, `not_before`, `delivery`) and
        its status; only `new`'s signed fields and signature are written. False (and nothing
        changed) otherwise: a worker took the job, it finished, or someone replaced it first.

        `new` must be the same job, routed the same way: ValueError if its `job_id`, `queue` or
        `timeout` differ from `current`'s."""
        ...

    async def claim(self, key: str, *, ttl: float) -> bool:
        """True for the first caller of `key`, and False for every other until `ttl` seconds pass
        (on the driver's clock; Redis expires it on the server's): one of several schedulers wins
        a fire. A claim is independent of jobs and statuses."""
        ...

    async def release(self, key: str) -> None:
        """Forget the claim of `key`: the next `claim` of it is True (nothing to forget is fine)."""
        ...

    async def ping(self) -> None:
        """Return if the backing store answers; raise if it does not (the readiness check)."""
        ...

    async def close(self) -> None:
        """Release what the driver holds."""
        ...


def check_replacement(current: Envelope, new: Envelope) -> None:
    """ValueError unless `new` can replace `current`: the same job, routed the same way (a driver
    keeps the job's place in its queue, and its in-flight deadline comes from `timeout`)."""
    if (new.job_id, new.queue, new.timeout) != (current.job_id, current.queue, current.timeout):
        raise ValueError("a replacement envelope must be the same job, on the same queue, with the same timeout")


def same_seal(stored: Envelope, current: Envelope) -> bool:
    """Whether `stored` signs the same content with the same signature as `current`: everything but
    the delivery state, which a driver changes as it delivers the job."""
    return _sealed(stored) == _sealed(current)


def _sealed(envelope: Envelope) -> dict[str, object]:
    return {name: value for name, value in envelope.to_dict().items() if name not in DELIVERY_STATE}
