"""Job spans and job metrics: one CONSUMER span and one duration/completed point per job run, one counter point per
enqueue; names and states only, never ids, inputs or an exception's message."""

import asyncio
import sys
from collections.abc import AsyncIterator
from importlib import import_module
from typing import Any

import pytest
from opentelemetry.trace import SpanKind, StatusCode

from bast import Bast
from bast._context import context, system
from bast.actors import ActorRef
from bast.jobs import worker
from bast.jobs.envelope import Envelope
from bast.jobs.runtime import runtime
from bast.observability.jobs import JobInstruments
from bast.settings import Settings
from tests.observability.conftest import Telemetry
from tests.support.error_reports import reported

pytestmark = pytest.mark.usefixtures("fresh_process")  # each test builds an app: no jobs left from other tests

APP = "tests.apps.obsjobs"
jobs_runtime: Any = import_module("bast.jobs.runtime")  # `bast.jobs.runtime` the name is the function


@pytest.fixture
async def build() -> AsyncIterator[Any]:
    apps: list[Bast] = []

    def _build(features: list[str], **settings: Any) -> Bast:
        sys.modules.pop(APP, None)
        app = Bast(modules=[APP], features=features, settings=Settings(queue_driver="memory", **settings))
        apps.append(app)
        return app

    yield _build
    for app in apps:
        await runtime().close() if "jobs" in app.features else None


async def dispatch(name: str) -> str:
    job = getattr(sys.modules[APP], name)
    async with context(actor=system("test"), org=None):
        return await job.dispatch()


async def run_worker(count: int) -> list[str]:
    stop = asyncio.Event()
    lines: list[str] = []

    def report(line: str) -> None:
        lines.append(line)
        if len(lines) >= count:
            stop.set()

    await asyncio.wait_for(
        worker.work(runtime(), ("default",), concurrency=1, stop=stop, report=report, wait=0.01), timeout=10
    )
    return lines


def points(otel: Telemetry, name: str, job: str) -> list[Any]:
    return [point for point in otel.metrics().get(name, []) if point.attributes.get("bast.job") == job]


async def test_job_span_and_metrics_on_success(build: Any, otel: Telemetry) -> None:
    build(["observability", "jobs"])
    await dispatch("ObsSucceeds")
    assert (await run_worker(1))[0].endswith(" succeeded attempts=1")
    spans = [span for span in otel.spans() if span.name == "job obs_succeeds"]
    assert len(spans) == 1
    span = spans[0]
    assert span.kind is SpanKind.CONSUMER
    assert span.attributes is not None
    assert span.attributes["bast.job"] == "obs_succeeds"
    assert span.attributes["bast.attempt"] == 1
    assert span.attributes["bast.job.state"] == "succeeded"
    assert span.status.status_code is not StatusCode.ERROR
    completed = points(otel, "bast.jobs.completed", "obs_succeeds")
    assert len(completed) == 1
    assert completed[0].value == 1
    assert dict(completed[0].attributes) == {"bast.job": "obs_succeeds", "bast.job.state": "succeeded"}
    duration = points(otel, "bast.jobs.duration", "obs_succeeds")
    assert len(duration) == 1 and duration[0].count == 1


async def test_failed_job(build: Any, otel: Telemetry) -> None:
    build(["observability", "jobs"])
    await dispatch("ObsFails")
    assert (await run_worker(1))[0].endswith(" failed attempts=1")
    span = next(span for span in otel.spans() if span.name == "job obs_fails")
    assert span.attributes is not None
    assert span.attributes["bast.job.state"] == "failed"
    assert span.status.status_code is StatusCode.ERROR
    assert span.status.description is None
    assert span.events == ()
    assert all(sys.modules[APP].FAILURE_MESSAGE not in str(value) for value in span.attributes.values())
    completed = points(otel, "bast.jobs.completed", "obs_fails")
    assert [dict(point.attributes) for point in completed] == [{"bast.job": "obs_fails", "bast.job.state": "failed"}]


async def test_enqueued_counter(build: Any, otel: Telemetry) -> None:
    build(["observability", "jobs"])
    before = points(otel, "bast.jobs.enqueued", "obs_succeeds")  # cumulative across the process: compare the delta
    await dispatch("ObsSucceeds")
    await dispatch("ObsSucceeds")
    after = points(otel, "bast.jobs.enqueued", "obs_succeeds")
    assert len(after) == 1
    assert dict(after[0].attributes) == {"bast.job": "obs_succeeds"}
    assert after[0].value - (before[0].value if before else 0) == 2


async def test_no_ids_in_metric_attributes(build: Any, otel: Telemetry) -> None:
    build(["observability", "jobs"])
    await dispatch("ObsSucceeds")
    await dispatch("ObsFails")
    await run_worker(2)
    seen = {
        key
        for name, found in otel.metrics().items()
        if name.startswith("bast.jobs.")
        for point in found
        for key in point.attributes
    }
    assert seen <= {"bast.job", "bast.job.state"}


async def test_jobs_without_feature_unchanged(build: Any, otel: Telemetry) -> None:
    jobs_runtime.set_instruments(None)
    build(["jobs"])
    await dispatch("ObsSucceeds")
    assert (await run_worker(1))[0].endswith(" succeeded attempts=1")
    assert jobs_runtime.instruments is None
    assert [span for span in otel.spans() if span.name.startswith("job ")] == []


async def test_an_exception_in_the_instrumented_block_ends_the_span_failed(build: Any, otel: Telemetry) -> None:
    """The job itself failing (the block raising, whatever the worker usually settles): the exception is re-raised,
    the span ends in ERROR with the class name only, and the metrics are recorded."""
    envelope = Envelope(
        job_id="j-1",
        name="obs_quiet",
        queue="default",
        inputs={},
        actor=ActorRef(type="system", id="test", organization_id=None),
        organization_id=None,
        max_retries=0,
        timeout=5,
        enqueued_at=0,
        not_before=0,
    )
    build(["observability", "jobs"])
    instruments = JobInstruments()
    failed_before, runs_before = failed_count(otel), duration_count(otel)
    with pytest.raises(RuntimeError):
        async with instruments.run(envelope) as job:
            job.state = "failed"
            raise RuntimeError("needle-in-the-block")
    span = next(span for span in otel.spans() if span.name == "job obs_quiet")
    assert span.status.status_code is StatusCode.ERROR
    assert span.status.description is None
    assert span.events == ()
    assert span.attributes is not None
    assert span.attributes["error.type"] == "RuntimeError"
    assert span.attributes["bast.job.state"] == "failed"
    assert "needle-in-the-block" not in repr(dict(span.attributes))
    # Deltas: metrics are cumulative per process, and other tests run obs_quiet too.
    assert failed_count(otel) == failed_before + 1
    assert duration_count(otel) == runs_before + 1


def failed_count(otel: Telemetry) -> int:
    return sum(
        p.value for p in points(otel, "bast.jobs.completed", "obs_quiet") if p.attributes["bast.job.state"] == "failed"
    )


def duration_count(otel: Telemetry) -> int:
    return sum(p.count for p in points(otel, "bast.jobs.duration", "obs_quiet"))


def envelope_named(name: str) -> Envelope:
    return Envelope(
        job_id="j-x",
        name=name,
        queue="default",
        inputs={},
        actor=ActorRef(type="system", id="test", organization_id=None),
        organization_id=None,
        max_retries=0,
        timeout=5,
        enqueued_at=0,
        not_before=0,
    )


async def test_an_unregistered_job_name_is_in_no_span_or_metric(build: Any, otel: Telemetry) -> None:
    """A forged envelope (nobody signed it) can name anything: only a registered job's name may reach telemetry."""
    from bast.jobs.envelope import JobStatus

    build(["observability", "jobs"])
    forged = "forged\nname-needle"
    envelope = envelope_named(forged)
    assert await runtime().driver.push(envelope, status=JobStatus.queued(envelope))
    assert " failed attempts=" in (await run_worker(1))[0]
    spans = [span for span in otel.spans() if span.name.startswith("job ")]
    assert [span.name for span in spans] == ["job _OTHER"]
    assert spans[0].attributes is not None and spans[0].attributes["bast.job"] == "_OTHER"
    seen = [dict(point.attributes) for name, found in otel.metrics().items() if name.startswith("bast.jobs.") for point in found]
    assert {"bast.job": "_OTHER", "bast.job.state": "failed"} in seen
    shown = " ".join(span.name + repr(dict(span.attributes or {})) for span in otel.spans()) + repr(seen)
    assert "needle" not in shown and "forged" not in shown


async def test_enqueued_counts_only_registered_names(build: Any, otel: Telemetry) -> None:
    build(["observability", "jobs"])
    instruments = jobs_runtime.current_instruments()
    instruments.enqueued("not\nregistered-needle")
    shown = repr([dict(p.attributes) for p in otel.metrics().get("bast.jobs.enqueued", [])])
    assert "needle" not in shown
    assert "_OTHER" in shown


async def test_a_retrying_attempt_is_an_error_span(build: Any, otel: Telemetry) -> None:
    build(["observability", "jobs"])
    await dispatch("ObsRetries")
    assert (await run_worker(1))[0].endswith(" retrying attempts=1")
    span = next(span for span in otel.spans() if span.name == "job obs_retries")
    assert span.attributes is not None
    assert span.attributes["bast.job.state"] == "retrying"
    assert span.status.status_code is StatusCode.ERROR
    assert span.status.description is None
    assert span.events == ()
    assert [dict(p.attributes) for p in points(otel, "bast.jobs.completed", "obs_retries")] == [
        {"bast.job": "obs_retries", "bast.job.state": "retrying"}
    ]


async def test_a_cancelled_run_is_no_outcome(build: Any, otel: Telemetry) -> None:
    build(["observability", "jobs"])
    def recorded() -> tuple[float, int]:  # cumulative across the process: compare before and after
        return (
            sum(p.value for p in points(otel, "bast.jobs.completed", "obs_quiet")),
            sum(p.count for p in points(otel, "bast.jobs.duration", "obs_quiet")),
        )

    before = recorded()
    with pytest.raises(asyncio.CancelledError):
        async with jobs_runtime.current_instruments().run(envelope_named("obs_quiet")):
            raise asyncio.CancelledError
    span = next(span for span in otel.spans() if span.name == "job obs_quiet")
    assert span.status.status_code is StatusCode.UNSET
    assert span.attributes is not None and "error.type" not in span.attributes
    assert "bast.job.state" not in span.attributes
    assert recorded() == before


async def test_instruments_do_not_outlive_their_app(build: Any) -> None:
    build(["observability", "jobs"])
    assert jobs_runtime.current_instruments() is not None
    Bast(features=["jobs"], settings=Settings(queue_driver="memory"))  # no modules: nothing to import twice
    assert jobs_runtime.current_instruments() is None


async def test_a_failed_jobs_error_event_names_the_jobs_span(build: Any, otel: Telemetry) -> None:
    with reported() as events:
        build(["observability", "jobs"], error_reporters=["memory"])
        await dispatch("ObsFails")
        assert " failed " in (await run_worker(1))[0]
        [event] = events.sent()
    [span] = [span for span in otel.spans() if span.name == "job obs_fails"]
    assert span.context is not None
    assert (event.trace_id, event.span_id) == (
        format(span.context.trace_id, "032x"), format(span.context.span_id, "016x"),
    )  # fmt: skip
