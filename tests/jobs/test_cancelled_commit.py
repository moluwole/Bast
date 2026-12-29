"""A job cancelled once its commit has started (17tnw2bwgrd): saved work is not run again, and work nobody can vouch
for is. The moment of the cancel is controlled, never timed (`tests.support.held_commit`)."""

import asyncio
import sys
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from bast._context import context, finish_left_behind
from bast.auth import User
from bast.database.engine import get_database
from bast.events import on
from bast.jobs import run_pending
from bast.jobs.envelope import JobStatus
from bast.jobs.runner import run_one
from bast.jobs.runtime import runtime
from tests.jobs.conftest import SYSTEM, Build, audit_entries, both_drivers, queued, shop
from tests.support.held_commit import commit_gate, seen_by, time_limits

SAVING = "tests.apps.savingjob"


async def emails() -> list[str]:
    async with context(actor=SYSTEM, org=None):
        return sorted(user.email for user in await User.query().get())


async def status_of(job_id: str) -> JobStatus:
    status = await runtime().driver.get_status(job_id)
    assert status is not None
    return status


async def outcomes() -> list[tuple[str, str | None]]:
    return [(entry.outcome, entry.error) for entry in await audit_entries(via="job")]


@pytest.fixture(autouse=True)
def patience(monkeypatch: pytest.MonkeyPatch) -> None:
    """A slow machine never runs out of the real 5 seconds."""
    monkeypatch.setattr("bast.database.session.COMMIT_GRACE", 60.0)
    monkeypatch.setattr("bast._context.AFTER_COMMIT_GRACE", 60.0)


@pytest.fixture
def end_limit() -> Iterator[Callable[["asyncio.Task[Any]"], None]]:
    with time_limits() as end:
        yield end


async def import_rows(monkeypatch: pytest.MonkeyPatch) -> str:
    """Queue four rows, two a chunk, under a time limit no slow machine meets. The job's id."""
    monkeypatch.setattr(shop().ChunkedImport, "timeout", 60.0)
    return await shop().ChunkedImport.dispatch(count=4, size=2)


@both_drivers
async def test_a_time_limit_during_a_commit_that_succeeds_does_not_run_the_job_again(build: Build, end_limit: Any) -> None:
    await build(modules=[SAVING])
    job_id = await sys.modules[SAVING].SaveUser.dispatch(actor=SYSTEM)
    tasks: list[asyncio.Task[Any]] = []

    async def past_the_limit(commit: Callable[[], None]) -> None:
        end_limit(tasks[0])
        await seen_by(tasks[0])
        commit()

    with commit_gate(get_database(), past_the_limit):
        tasks.append(asyncio.ensure_future(run_pending()))
        assert await tasks[0] == 1

    assert (await status_of(job_id)).state == "succeeded"
    assert await queued() == []
    assert await emails() == ["saved@example.com"]
    assert await outcomes() == [("succeeded", None)]


@both_drivers
async def test_a_job_stopped_from_outside_as_it_commits_is_settled_first(build: Build) -> None:
    await build(modules=[SAVING])
    job_id = await sys.modules[SAVING].SaveUser.dispatch(actor=SYSTEM)
    tasks: list[asyncio.Task[Any]] = []

    async def stop(commit: Callable[[], None]) -> None:
        tasks[0].cancel()
        await seen_by(tasks[0])
        commit()

    with commit_gate(get_database(), stop):
        tasks.append(asyncio.ensure_future(run_pending()))
        await asyncio.wait({tasks[0]}, timeout=120)

    assert tasks[0].cancelled()
    assert (await status_of(job_id)).state == "succeeded"
    assert await queued() == []
    assert await outcomes() == [("succeeded", None)]


@both_drivers
async def test_a_job_stopped_twice_in_its_events_is_settled_first(build: Build) -> None:
    await build(modules=[SAVING])
    tasks: list[asyncio.Task[Any]] = []
    release, finished = asyncio.Event(), asyncio.Event()

    @on("user.saved")
    async def slow(_: None) -> None:  # pyright: ignore[reportUnusedFunction]
        tasks[0].cancel()
        await seen_by(tasks[0])
        tasks[0].cancel()
        await release.wait()
        finished.set()

    job_id = await sys.modules[SAVING].SaveUser.dispatch(actor=SYSTEM)
    tasks.append(asyncio.ensure_future(run_pending()))
    await asyncio.wait({tasks[0]}, timeout=120)

    assert tasks[0].cancelled() and not finished.is_set()
    assert (await status_of(job_id)).state == "succeeded"
    assert await queued() == []
    release.set()
    await asyncio.wait_for(finished.wait(), 30)


async def test_a_job_whose_commit_nobody_answers_is_unknown_and_tried_again(
    build: Build, monkeypatch: pytest.MonkeyPatch, end_limit: Any
) -> None:
    monkeypatch.setattr("bast.database.session.COMMIT_GRACE", 0.05)
    await build(modules=[SAVING])
    job_id = await sys.modules[SAVING].SaveUser.dispatch(actor=SYSTEM)
    tasks: list[asyncio.Task[Any]] = []

    async def silence(commit: Callable[[], None]) -> None:
        end_limit(tasks[0])
        await asyncio.Event().wait()

    with commit_gate(get_database(), silence):
        tasks.append(asyncio.ensure_future(run_pending()))
        assert await tasks[0] == 2  # the run, and its retry

    assert (await status_of(job_id)).state == "succeeded"
    assert await outcomes() == [("unknown", "TimeoutError"), ("succeeded", None)]


async def test_a_chunk_cancelled_as_it_commits_is_counted(build: Build, monkeypatch: pytest.MonkeyPatch) -> None:
    await build()
    job_id = await import_rows(monkeypatch)
    tasks: list[asyncio.Task[Any]] = []

    async def stop(commit: Callable[[], None]) -> None:
        tasks[0].cancel()
        await seen_by(tasks[0])
        commit()

    with commit_gate(get_database(), stop):
        tasks.append(asyncio.ensure_future(run_pending()))
        await asyncio.wait({tasks[0]}, timeout=120)

    assert tasks[0].cancelled()
    assert await emails() == ["row1@example.com", "row2@example.com"]
    assert (await status_of(job_id)).checkpoint == 2  # the next attempt starts at row 3
    [entry] = await audit_entries(via="job")
    assert (entry.outcome, entry.error, entry.chunks) == ("failed", "CancelledError", 1)


async def test_a_chunk_whose_commit_nobody_answers_is_unknown_and_not_counted(
    build: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("bast.database.session.COMMIT_GRACE", 0.05)
    await build()
    job_id = await import_rows(monkeypatch)
    tasks: list[asyncio.Task[Any]] = []

    async def silence(commit: Callable[[], None]) -> None:
        tasks[0].cancel()
        await asyncio.Event().wait()

    with commit_gate(get_database(), silence):
        tasks.append(asyncio.ensure_future(run_pending()))
        await asyncio.wait({tasks[0]}, timeout=120)

    assert tasks[0].cancelled()
    assert (await status_of(job_id)).checkpoint in (None, 0)
    [entry] = await audit_entries(via="job")
    assert (entry.outcome, entry.error, entry.chunks) == ("unknown", "CancelledError", 0)


@pytest.mark.parametrize("limit", [False, True])
async def test_a_handler_that_hangs_after_a_cancelled_chunk_does_not_hold_the_job(
    build: Build, monkeypatch: pytest.MonkeyPatch, end_limit: Any, limit: bool
) -> None:
    monkeypatch.setattr("bast._context.AFTER_COMMIT_GRACE", 0.05)
    await build()
    job_id = await import_rows(monkeypatch)
    tasks: list[asyncio.Task[Any]] = []
    release, started = asyncio.Event(), asyncio.Event()

    async def hang(events: object) -> None:
        started.set()
        await release.wait()

    monkeypatch.setattr(sys.modules["bast.jobs.chunks"], "dispatch", hang)

    async def stop(commit: Callable[[], None]) -> None:
        end_limit(tasks[0]) if limit else tasks[0].cancel()
        await seen_by(tasks[0])
        commit()

    async def attempt() -> None:
        reserved = await runtime().driver.reserve(("default",), wait=0)
        assert reserved is not None
        await run_one(runtime().driver, reserved)

    with commit_gate(get_database(), stop):
        tasks.append(asyncio.ensure_future(attempt()))
        await asyncio.wait({tasks[0]}, timeout=30)
    ended = tasks[0].done()
    release.set()
    await finish_left_behind()

    assert ended and started.is_set()
    assert (await status_of(job_id)).checkpoint == 2


async def test_a_job_whose_settling_is_left_behind_is_settled_once_as_the_worker_stops(
    build: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    await build(modules=[SAVING])
    job_id = await sys.modules[SAVING].SaveUser.dispatch(actor=SYSTEM)
    tasks: list[asyncio.Task[Any]] = []
    release = asyncio.Event()
    driver = runtime().driver
    real = driver.ack
    acks: list[bool] = []

    async def slow(envelope: Any, *, status: Any) -> bool:
        tasks[0].cancel()
        await release.wait()
        acks.append(await real(envelope, status=status))
        return acks[-1]

    monkeypatch.setattr(driver, "ack", slow)

    async def stop(commit: Callable[[], None]) -> None:
        tasks[0].cancel()
        await seen_by(tasks[0])
        commit()

    with commit_gate(get_database(), stop):
        tasks.append(asyncio.ensure_future(run_pending()))
        await asyncio.wait({tasks[0]}, timeout=30)
    assert tasks[0].cancelled()
    asyncio.get_running_loop().call_soon(release.set)
    await finish_left_behind()

    assert acks == [True]
    assert (await status_of(job_id)).state == "succeeded"
    assert await queued() == []
    assert await outcomes() == [("succeeded", None)]


@pytest.mark.parametrize("limit", [False, True])
async def test_a_chunk_cancelled_in_its_events_sends_them_all_and_is_counted(
    build: Build, monkeypatch: pytest.MonkeyPatch, end_limit: Any, limit: bool
) -> None:
    await build()
    job_id = await import_rows(monkeypatch)
    tasks: list[asyncio.Task[Any]] = []
    heard: list[int] = []

    async def slow(events: list[Any]) -> None:
        if not heard:
            end_limit(tasks[0]) if limit else tasks[0].cancel()
            await seen_by(tasks[0])
        heard.append(len(events))

    monkeypatch.setattr(sys.modules["bast.jobs.chunks"], "dispatch", slow)

    async def attempt() -> None:
        reserved = await runtime().driver.reserve(("default",), wait=0)
        assert reserved is not None
        await run_one(runtime().driver, reserved)

    tasks.append(asyncio.ensure_future(attempt()))
    await asyncio.wait({tasks[0]}, timeout=30)

    assert tasks[0].done() and len(heard) == 1
    assert (await status_of(job_id)).checkpoint == 2
    assert await emails() == ["row1@example.com", "row2@example.com"]


async def test_the_cache_is_invalidated_for_a_chunk_cancelled_as_it_commits(
    build: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    await build()
    await import_rows(monkeypatch)
    tasks: list[asyncio.Task[Any]] = []
    asked: list[bool] = []

    async def invalidate(ctx: Any, held: Any = None) -> Any:
        asked.append(held is not None)
        return held

    async def stop(commit: Callable[[], None]) -> None:
        tasks[0].cancel()
        await seen_by(tasks[0])
        commit()

    monkeypatch.setattr(sys.modules["bast.jobs.chunks"], "invalidate_committed", invalidate)
    with commit_gate(get_database(), stop):
        tasks.append(asyncio.ensure_future(run_pending()))
        await asyncio.wait({tasks[0]}, timeout=120)

    assert tasks[0].cancelled() and asked == [True]
