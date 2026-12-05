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

pytestmark = pytest.mark.usefixtures("fresh_process")  # each test builds an app: no jobs left from other tests

APP = "tests.apps.obsjobs"
jobs_runtime: Any = import_module("bast.jobs.runtime")  # `bast.jobs.runtime` the name is the function


@pytest.fixture
async def build() -> AsyncIterator[Any]:
    apps: list[Bast] = []

    def _build(features: list[str]) -> Bast:
        sys.modules.pop(APP, None)
        app = Bast(modules=[APP], features=features, settings=Settings(queue_driver="memory"))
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


async def test_an_exception_in_the_instrumented_block_ends_the_span_failed(otel: Telemetry) -> None:
    """The job itself failing (the block raising, whatever the worker usually settles): the exception is re-raised,
    the span ends in ERROR with the class name only, and the metrics are recorded."""
    envelope = Envelope(
        job_id="j-1",
        name="obs_raises",
        queue="default",
        inputs={},
        actor=ActorRef(type="system", id="test", organization_id=None),
        organization_id=None,
        max_retries=0,
        timeout=5,
        enqueued_at=0,
        not_before=0,
    )
    instruments = JobInstruments()
    with pytest.raises(RuntimeError):
        async with instruments.run(envelope) as job:
            job.state = "failed"
            raise RuntimeError("needle-in-the-block")
    span = next(span for span in otel.spans() if span.name == "job obs_raises")
    assert span.status.status_code is StatusCode.ERROR
    assert span.status.description is None
    assert span.events == ()
    assert span.attributes is not None
    assert span.attributes["error.type"] == "RuntimeError"
    assert span.attributes["bast.job.state"] == "failed"
    assert "needle-in-the-block" not in repr(dict(span.attributes))
    assert [dict(p.attributes) for p in points(otel, "bast.jobs.completed", "obs_raises")] == [
        {"bast.job": "obs_raises", "bast.job.state": "failed"}
    ]
    assert len(points(otel, "bast.jobs.duration", "obs_raises")) == 1
