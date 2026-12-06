"""The job generated for each queued event handler (`@on(name, queued=True)`, see `bast.events`).

It runs as whoever raised the event, so its policy is a built-in allow-all, like `mail.send`: only
code can queue it (the emit path does), no door serves it.
"""

from collections.abc import Awaitable, Callable
from typing import Any

from bast._context import Actor, Context
from bast.jobs.job import Job
from bast.policies import register_builtin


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

        async def handle(self, ctx: Context, payload: dict[str, Any]) -> None:
            raise NotImplementedError("queued event handlers are run by the emit path")

    HandlerJob.queue = queue
    HandlerJob.retries = retries
    HandlerJob.backoff = backoff
    HandlerJob.timeout = timeout
    return HandlerJob
