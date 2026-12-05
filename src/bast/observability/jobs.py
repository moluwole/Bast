"""Job spans and job metrics: what the worker records around each run and `enqueue` records on each push.

A job run is one CONSUMER span named `job <name>` (the action span the run opens is its child), and on its end one
point on `bast.jobs.duration` and `bast.jobs.completed`. Attributes are the job's name and its final state, never an
id, an input or an exception's message: a failed job's span gets status ERROR with no description and no event."""

import time
from collections.abc import AsyncGenerator
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from opentelemetry.trace import SpanKind, Status, StatusCode

from bast.jobs.envelope import Envelope
from bast.observability.telemetry import meter, tracer


class _JobRun:
    """What the caller sets while a job runs: the state it ended in, recorded when the run exits."""

    def __init__(self) -> None:
        self.state: str = "unknown"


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
        name = envelope.name
        job = _JobRun()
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
            except BaseException as exc:
                # Only the class: an exception's message can hold anything the job saw.
                span.set_attribute("error.type", type(exc).__name__)
                span.set_status(Status(StatusCode.ERROR))
                raise
            finally:
                attributes = {"bast.job": name, "bast.job.state": job.state}
                span.set_attribute("bast.job.state", job.state)
                if job.state == "failed":
                    span.set_status(Status(StatusCode.ERROR))
                self._duration.record(time.perf_counter() - started, attributes)
                self._completed.add(1, attributes)

    def enqueued(self, name: str) -> None:
        """Count one job of `name` put on the queue."""
        self._enqueued.add(1, {"bast.job": name})
