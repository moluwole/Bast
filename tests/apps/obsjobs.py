"""Jobs for the job observability tests (tests/observability/test_jobs.py): one that succeeds, one that fails with
no retry and a message the telemetry must never carry, and one for the action tests, whose metric points are its own
(metrics are cumulative across a process)."""

from bast import Context, Job, policy
from bast._context import Actor

FAILURE_MESSAGE = "needle-in-the-failure-message"


@policy("obsjobs.anyone")
def _anyone(actor: Actor, record: object | None) -> bool:
    return True


class ObsSucceeds(Job):
    """Succeed."""

    policy = "obsjobs.anyone"

    async def handle(self, ctx: Context) -> None:
        return None


class ObsQuiet(Job):
    """Succeed, for the test that a job run has no action span."""

    policy = "obsjobs.anyone"

    async def handle(self, ctx: Context) -> None:
        return None


class ObsFails(Job):
    """Fail once, with no retry."""

    policy = "obsjobs.anyone"
    retries = 0

    async def handle(self, ctx: Context) -> None:
        raise RuntimeError(FAILURE_MESSAGE)


class ObsRetries(Job):
    """Fail on every attempt, with one retry: its first attempt settles as `retrying`."""

    policy = "obsjobs.anyone"
    retries = 1
    backoff = 3600.0

    async def handle(self, ctx: Context) -> None:
        raise RuntimeError(FAILURE_MESSAGE)
