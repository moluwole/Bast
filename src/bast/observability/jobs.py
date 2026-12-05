"""Job spans and job metrics: what the worker records around each run and `enqueue` records on each push.

A job run is one CONSUMER span named `job <name>` (no action span: a job run does not pass through action
middleware), and on its end one point on `bast.jobs.duration` and `bast.jobs.completed`. Attributes are the job's name and its final state, never an
id, an input or an exception's message: a failed or retrying job's span gets status ERROR with no description and no
event. A run that is cancelled is no outcome: the span ends with its status unset and nothing is recorded.

The name is only used if it is a registered job's; anything else (an envelope nobody signed can name anything) is
`_OTHER`, so a forged name never reaches a span name or a metric attribute."""

import time
from collections.abc import AsyncGenerator
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from opentelemetry.trace import SpanKind, Status, StatusCode

from bast.actions import registry
from bast.jobs.envelope import Envelope
from bast.jobs.job import Job
from bast.observability.telemetry import meter, tracer

_OTHER = "_OTHER"
"""What a name that is not a registered job's is recorded as."""


def _bounded(name: str) -> str:
    spec = registry.get(name)
    return name if spec is not None and issubclass(spec.action_cls, Job) else _OTHER


class _JobRun:
    """What the caller sets while a job runs: the state it ended in, recorded when the run exits."""

    def __init__(self) -> None:
        self.state: str = "unknown"
        self.error: str | None = None
        """The class name of the error that ended the run, if the caller knows it."""


class JobInstruments:
    """The job instruments: `run` around a job, `enqueued` for a job put on the queue."""

    def __init__(self) -> None:
        bast = meter()
        self._duration = bast.create_histogram("bast.jobs.duration", unit="s", description="Seconds a job run took")
        self._completed = bast.create_counter("bast.jobs.completed", unit="{job}", description="Job runs that ended")
        self._enqueued = bast.create_counter("bast.jobs.enqueued", unit="{job}", description="Jobs put on the queue")

    def run(self, envelope: Envelope) -> AbstractAsyncContextManager[_JobRun]:
        """Span and metrics for one run (delivery) of `envelope`; set `.state` before the block ends."""
        return self._run(envelope)

    @asynccontextmanager
    async def _run(self, envelope: Envelope) -> AsyncGenerator[_JobRun]:
        name = _bounded(envelope.name)
        job = _JobRun()
        cancelled = False
        started = time.perf_counter()
        with tracer().start_as_current_span(
            f"job {name}",
            kind=SpanKind.CONSUMER,
            attributes={"bast.job": name, "bast.attempt": envelope.attempt + 1},
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            try:
                yield job
            except Exception as exc:
                # Only the class: an exception's message can hold anything the job saw.
                span.set_attribute("error.type", type(exc).__name__)
                span.set_status(Status(StatusCode.ERROR))
                raise
            except BaseException:  # a cancellation is no outcome of the job
                cancelled = True
                raise
            finally:
                if not cancelled:
                    attributes = {"bast.job": name, "bast.job.state": job.state}
                    span.set_attribute("bast.job.state", job.state)
                    if job.state in ("failed", "retrying"):  # the attempt failed, whether or not another follows
                        span.set_status(Status(StatusCode.ERROR))
                        if job.error is not None:
                            span.set_attribute("error.type", job.error)
                    self._duration.record(time.perf_counter() - started, attributes)
                    self._completed.add(1, attributes)

    def enqueued(self, name: str) -> None:
        """Count one job of `name` put on the queue."""
        self._enqueued.add(1, {"bast.job": _bounded(name)})
