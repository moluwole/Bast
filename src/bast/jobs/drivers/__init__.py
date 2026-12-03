"""Where queued jobs wait: the `QueueDriver` protocol every queue backend implements.

Drivers store envelopes in their signed form (see `bast.jobs.envelope`) and never sign or check
them: the dispatcher signs, the worker checks.
"""

from collections.abc import Sequence
from typing import Literal, Protocol

from bast.jobs.envelope import Envelope, JobStatus


class QueueDriver(Protocol):
    async def push(self, envelope: Envelope) -> None:
        """Queue `envelope`; it becomes due at its `not_before`."""
        ...

    async def reserve(self, queues: Sequence[str], *, wait: float) -> Envelope | None:
        """The next due job of `queues` (earlier queues first), waiting up to `wait` seconds for
        one, or None. The job is in flight until it is acknowledged, retried or parked; one not
        settled within its `timeout` plus `job_visibility_margin` is delivered again, its `attempt`
        one higher."""
        ...

    async def ack(self, envelope: Envelope) -> None:
        """The job is done: forget it."""
        ...

    async def retry(self, envelope: Envelope, *, delay: float) -> None:
        """Deliver the job again in `delay` seconds, its `attempt` one higher."""
        ...

    async def park(
        self, envelope: Envelope, *, state: Literal["failed", "denied"], error: str, trusted: bool = True
    ) -> None:
        """Set the job aside, not to run again until `requeue`d; its status becomes `state` with
        `error` (a class name).

        `trusted=False` is for an envelope that failed its signature check: its content is not
        believed, so only a status that already exists is updated, and none is built from the
        envelope (whose `queued_by` and `organization_id` could be forged)."""
        ...

    async def set_status(self, status: JobStatus) -> None:
        """Store `status`; a finished one expires after `job_status_retention` seconds."""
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

    async def close(self) -> None:
        """Release what the driver holds."""
        ...
