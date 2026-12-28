"""The job generated for each queued event handler (`@on(name, queued=True)`, see `bast.events`).

It runs as whoever raised the event, so its policy is a built-in allow-all, like `mail.send`: only
code can queue it (the emit path does), no door serves it.
"""

import logging
import sys
from collections.abc import Awaitable, Callable
from typing import Any

from bast._context import Actor, Context
from bast.actors import check_organizations_enabled
from bast.errors import logged
from bast.events import Delivery, decode_payload
from bast.jobs.job import Job, _envelope, _prepare, new_job_id  # pyright: ignore[reportPrivateUsage]
from bast.jobs.runtime import runtime
from bast.policies import register_builtin

logger = logging.getLogger("bast.jobs")


def _anyone(actor: Actor, record: Any | None = None) -> bool:
    return True


register_builtin("events.handle", _anyone)
"""Allow-all: only code queues these jobs (the emit path), as the actor that raised the event."""


def build_handler_job(
    event: str,
    handler: Callable[..., Awaitable[None]],
    *,
    job_name: str,
    queue: str,
    retries: int,
    backoff: float,
    timeout: float,
) -> type[Job]:
    """A Job subclass that runs `handler` for `event`, registered as the action `job_name`."""
    label = getattr(handler, "__qualname__", None) or repr(handler)
    doc = f"Run the handler {label} for the event {event!r}."

    class HandlerJob(Job):
        __doc__ = doc
        name = job_name
        policy = "events.handle"
        requires = ("jobs",)
        payload_max_bytes = sys.maxsize
        """Not capped again here: `bast.events.deliveries` already held the payload to
        `JOB_PAYLOAD_MAX_BYTES` when it was emitted, where a refusal rolls the action back. This job is
        queued after the commit, where a refusal could only be logged and the event lost."""

        async def handle(self, ctx: Context, payload: dict[str, Any]) -> None:
            await handler(ctx, await decode_payload(payload))

    HandlerJob.queue = queue
    HandlerJob.retries = retries
    HandlerJob.backoff = backoff
    HandlerJob.timeout = timeout
    return HandlerJob


async def enqueue_delivery(delivery: Delivery) -> None:
    """Queue the job of `delivery`'s handler, to run as the emitter in the emitter's organization.

    Called after the emitting transaction committed, so nothing can be undone: a failure (the queue
    unreachable, say) is logged with the job's name, id and queue and the error class, never the
    payload, and swallowed, as a job dispatched inside a context is (`_queue_after_commit`).
    """
    job = delivery.handler.job
    name, job_id = delivery.handler.job_name, new_job_id()
    try:
        spec, _, full, public = _prepare(job, {"payload": delivery.payload})
        ref = delivery.ref
        check_organizations_enabled(ref)
        await runtime().enqueue(_envelope(job, spec, full, public, ref, 0, job_id=job_id))
    except Exception as exc:
        logger.error(
            "Could not queue event handler job %s (id %s) on queue %r: %s",
            name, job_id, job.queue, type(exc).__name__, extra=logged(exc, job=name, job_id=job_id),
        )  # fmt: skip
