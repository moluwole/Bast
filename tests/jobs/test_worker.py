"""The worker loop and `run_pending` against a reserve that raises: neither stops, neither logs
the error's message (it can hold the Redis URL)."""

import asyncio
import logging
from collections.abc import Sequence

import pytest

from bast import jobs as jobs_package
from bast._context import context
from bast.jobs import worker
from bast.jobs.envelope import Envelope
from bast.jobs.runtime import runtime
from tests.jobs.conftest import SYSTEM, Build, driver, shop

SECRET_URL = "redis://:hunter2-password@cache.internal:6379/0"


class Flaky:
    """Wraps a driver: the first `failures` reserves raise an error that carries the URL."""

    def __init__(self, inner: object, failures: int) -> None:
        self.inner = inner
        self.failures = failures
        self.calls = 0

    async def reserve(self, queues: Sequence[str], *, wait: float) -> Envelope | None:
        self.calls += 1
        if self.failures > 0:
            self.failures -= 1
            raise ConnectionError(f"Error connecting to {SECRET_URL}")
        return await self.inner.reserve(queues, wait=wait)  # type: ignore[attr-defined]

    def __getattr__(self, name: str) -> object:
        return getattr(self.inner, name)


@pytest.fixture(autouse=True)
def quick_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker, "ERROR_BACKOFF", 0.01)
    monkeypatch.setattr(worker, "MAX_ERROR_BACKOFF", 0.02)


async def dispatch(label: str) -> str:
    async with context(actor=SYSTEM, org=None):
        return await shop().RecordRun.dispatch(label=label)


async def test_run_pending_survives_a_reserve_that_raises(build: Build, caplog: pytest.LogCaptureFixture) -> None:
    await build()
    await dispatch("a")
    jobs = runtime()
    jobs.driver = Flaky(driver(), failures=2)  # type: ignore[assignment]
    with caplog.at_level(logging.INFO, logger="bast.jobs"):
        assert await jobs_package.run_pending() == 1
    assert [run.inputs for run in shop().runs] == [{"label": "a"}]
    text = caplog.text
    assert "ConnectionError" in text
    assert "hunter2" not in text and "cache.internal" not in text and SECRET_URL not in text


async def test_run_pending_gives_up_on_a_reserve_that_keeps_raising(build: Build) -> None:
    await build()
    await dispatch("a")
    flaky = Flaky(driver(), failures=10_000)
    runtime().driver = flaky  # type: ignore[assignment]
    assert await jobs_package.run_pending() == 0  # returns instead of raising or looping forever
    assert flaky.calls == worker.MAX_CONSECUTIVE_FAILURES


async def test_the_worker_survives_a_reserve_that_raises(build: Build, caplog: pytest.LogCaptureFixture) -> None:
    await build()
    await dispatch("a")
    jobs = runtime()
    flaky = Flaky(driver(), failures=3)
    jobs.driver = flaky  # type: ignore[assignment]
    stop = asyncio.Event()
    lines: list[str] = []

    def report(line: str) -> None:
        lines.append(line)
        stop.set()

    with caplog.at_level(logging.INFO, logger="bast.jobs"):
        await asyncio.wait_for(
            worker.work(jobs, ("default",), concurrency=2, stop=stop, report=report, wait=0.01), timeout=10
        )
    assert len(lines) == 1 and lines[0].startswith("record_run ") and lines[0].endswith(" succeeded attempts=1")
    assert flaky.calls >= 4
    assert "ConnectionError" in caplog.text
    assert "hunter2" not in caplog.text and "cache.internal" not in caplog.text


async def test_a_job_line_names_the_job_and_never_its_inputs(build: Build) -> None:
    await build()
    job_id = await dispatch("needle-in-the-inputs")
    stop = asyncio.Event()
    lines: list[str] = []

    def report(line: str) -> None:
        lines.append(line)
        stop.set()

    await asyncio.wait_for(
        worker.work(runtime(), ("default",), concurrency=1, stop=stop, report=report, wait=0.01), timeout=10
    )
    assert lines == [f"record_run {job_id} succeeded attempts=1"]


async def test_a_failed_run_is_reported_as_retrying_then_failed(build: Build) -> None:
    await build()
    async with context(actor=SYSTEM, org=None):
        job_id = await shop().AlwaysFails.dispatch()
    stop = asyncio.Event()
    lines: list[str] = []

    def report(line: str) -> None:
        lines.append(line)
        if len(lines) == 3:
            stop.set()

    await asyncio.wait_for(
        worker.work(runtime(), ("default",), concurrency=1, stop=stop, report=report, wait=0.01), timeout=10
    )
    assert lines == [
        f"always_fails {job_id} retrying attempts=1",
        f"always_fails {job_id} retrying attempts=2",
        f"always_fails {job_id} failed attempts=3",
    ]


async def test_a_line_never_carries_control_characters_from_an_envelope() -> None:
    assert worker.clean("a\nb\x1b[31m c") == "a?b??31m?c"
    assert len(worker.clean("x" * 1000)) <= 200
