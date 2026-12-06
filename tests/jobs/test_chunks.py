"""`ctx.chunks`: a job's rows committed a chunk at a time, its status counting only committed rows,
a retry resuming from the last committed chunk, one audit entry per attempt with its chunk count,
and jobs queued in a chunk queued when that chunk commits (ClickUp 17tnw2bpq7d)."""

from typing import Any

import pytest

from bast._context import Context, context, system
from bast.auth import User
from bast.errors import ConfigurationError
from bast.jobs import DeliveryLost, run_pending
from bast.jobs.drivers.memory import MemoryDriver
from bast.jobs.envelope import Envelope, JobStatus
from bast.jobs.runtime import runtime
from tests.jobs.conftest import SYSTEM, Build, Clock, audit_entries, both_drivers, shop


async def status_of(job_id: str) -> JobStatus:
    status = await runtime().driver.get_status(job_id)
    assert status is not None
    return status


async def stored_rows() -> list[int]:
    """The rows `ChunkedImport` saved, as numbers, in order."""
    async with context(actor=SYSTEM, org=None):
        users = await User.query().get()
    return sorted(int(u.email.removeprefix("row").removesuffix("@example.com")) for u in users)


def batches() -> list[list[int]]:
    return [run.inputs["batch"] for run in shop().runs if run.job == "chunked_import"]


async def test_each_chunk_commits_and_progress_counts_committed_rows(build: Build) -> None:
    await build()
    shop().controls.fail_at_row = 4
    job_id = await shop().ChunkedImport.dispatch(count=5, size=2)

    assert await run_pending() == 1

    assert await stored_rows() == [1, 2]  # row 3 was saved in the chunk that failed: rolled back
    status = await status_of(job_id)
    assert (status.state, status.error) == ("retrying", "RuntimeError")
    assert (status.done, status.checkpoint, status.total) == (2, 2, 5)


@both_drivers
async def test_a_retry_resumes_from_the_checkpoint(build: Build, clock: Clock) -> None:
    await build()
    shop().controls.fail_at_row = 4
    job_id = await shop().ChunkedImport.dispatch(count=5, size=2)
    assert await run_pending() == 1
    clock.advance(5)

    assert await run_pending() == 1

    assert await stored_rows() == [1, 2, 3, 4, 5]  # each row once
    assert batches() == [[1, 2], [3, 4], [3, 4], [5]]  # the retry starts at row 3
    status = await status_of(job_id)
    assert (status.state, status.attempts) == ("succeeded", 2)
    assert (status.done, status.checkpoint, status.total) == (5, 5, 5)


@both_drivers
async def test_jobs_retry_of_a_parked_chunked_job_resumes_from_its_checkpoint(build: Build, clock: Clock) -> None:
    """`jobs:retry` requeues through the driver's `requeue`: the status, and so the checkpoint, stays."""
    await build()
    job_id = await shop().ChunkedImport.dispatch(count=5, size=2)
    for _ in range(3):  # retries = 2: three attempts, each failing on row 4 after chunk [1, 2]
        shop().controls.fail_at_row = 4
        assert await run_pending() == 1
        clock.advance(20)
    status = await status_of(job_id)
    assert (status.state, status.checkpoint) == ("failed", 2)
    assert [s.id for s in await runtime().driver.parked()] == [job_id]

    assert await runtime().driver.requeue(job_id)
    assert await run_pending() == 1

    assert batches() == [[1, 2], [3, 4], [3, 4], [3, 4], [3, 4], [5]]  # every attempt after the first starts at row 3
    assert await stored_rows() == [1, 2, 3, 4, 5]
    status = await status_of(job_id)
    assert (status.state, status.done, status.checkpoint) == ("succeeded", 5, 5)


async def test_each_attempt_is_audited_once_with_its_chunk_count(build: Build, clock: Clock) -> None:
    await build()
    shop().controls.fail_at_row = 4
    await shop().ChunkedImport.dispatch(count=5, size=2)
    assert await run_pending() == 1
    clock.advance(5)
    assert await run_pending() == 1
    await shop().RecordRun.dispatch(label="plain")
    assert await run_pending() == 1

    entries = await audit_entries(via="job")
    assert [(e.action, e.outcome, e.error, e.chunks) for e in entries] == [
        ("chunked_import", "failed", "RuntimeError", 1),
        ("chunked_import", "succeeded", None, 2),  # rows 3-4, then 5
        ("record_run", "succeeded", None, None),
    ]


async def test_a_job_queued_in_a_chunk_is_queued_when_the_chunk_commits(build: Build) -> None:
    await build()
    shop().controls.fail_at_row = 4
    await shop().ChunkedImport.dispatch(count=5, size=2, queue_jobs=True)

    assert await run_pending() == 2  # the import's first attempt, then chunk 1's job

    seen = [run.inputs["queued"] for run in shop().runs if run.job == "chunked_import"]
    assert seen == [[], ["chunk 1"]]  # waiting in the queue while chunk 2 ran, before the job ended
    ran = [run.inputs["label"] for run in shop().runs if run.job == "record_run"]
    assert ran == ["chunk 1"]  # chunk 2 rolled back: its job was never queued


@pytest.mark.parametrize("source", ["generator", "async"])
async def test_rows_from_a_generator_have_no_total_and_resume(build: Build, clock: Clock, source: str) -> None:
    await build()
    shop().controls.fail_at_row = 4
    job_id = await shop().ChunkedImport.dispatch(count=5, size=2, source=source)
    assert await run_pending() == 1
    status = await status_of(job_id)
    assert (status.done, status.checkpoint, status.total) == (2, 2, None)
    clock.advance(5)

    assert await run_pending() == 1

    assert await stored_rows() == [1, 2, 3, 4, 5]
    assert batches() == [[1, 2], [3, 4], [3, 4], [5]]
    status = await status_of(job_id)
    assert (status.state, status.done, status.total) == ("succeeded", 5, None)


async def test_a_loop_ending_on_a_chunk_boundary_commits_no_empty_chunk(build: Build) -> None:
    await build()
    job_id = await shop().ChunkedImport.dispatch(count=4, size=2)

    assert await run_pending() == 1

    assert batches() == [[1, 2], [3, 4]]
    status = await status_of(job_id)
    assert (status.state, status.done, status.checkpoint, status.total) == ("succeeded", 4, 4, 4)
    [entry] = await audit_entries(via="job")
    assert (entry.outcome, entry.chunks) == ("succeeded", 2)


async def test_a_failing_rows_source_keeps_the_committed_chunks_and_resumes(build: Build, clock: Clock) -> None:
    await build()
    shop().controls.source_fails_at = 4  # the generator raises while the loop gathers the second batch
    job_id = await shop().ChunkedImport.dispatch(count=5, size=2, source="generator")
    assert await run_pending() == 1
    assert await stored_rows() == [1, 2]
    status = await status_of(job_id)
    assert (status.state, status.error, status.checkpoint) == ("retrying", "RuntimeError", 2)
    clock.advance(5)

    assert await run_pending() == 1

    assert await stored_rows() == [1, 2, 3, 4, 5]
    assert batches() == [[1, 2], [3, 4], [5]]


async def test_a_handler_of_a_chunks_event_runs_outside_the_jobs_context(build: Build) -> None:
    """As after the job's own commit: a job its handler dispatches is queued at once, as
    `system("dispatch")`, not deferred into the job's next chunk (lost when that chunk fails)."""
    await build()
    shop().controls.fail_at_row = 4
    await shop().ChunkedImport.dispatch(count=5, size=2, announce=True)

    assert await run_pending() == 2  # the import's first attempt, then the handler's job

    ran = [(run.inputs["label"], run.actor) for run in shop().runs if run.job == "record_run"]
    assert ran == [("handler, chunk 1", system("dispatch"))]


async def test_rows_without_a_size_keep_the_total_the_job_reported(build: Build) -> None:
    await build()
    shop().controls.fail_at_row = 4
    job_id = await shop().ChunkedImport.dispatch(count=5, size=2, source="generator", total=True)

    assert await run_pending() == 1

    status = await status_of(job_id)
    assert (status.done, status.checkpoint, status.total) == (2, 2, 5)


async def test_a_loop_left_with_break_leaves_its_batch_to_the_jobs_own_commit(build: Build) -> None:
    await build()
    job_id = await shop().ChunkedImport.dispatch(count=5, size=2, stop_after=1)

    assert await run_pending() == 1

    assert await stored_rows() == [1, 2]
    status = await status_of(job_id)
    assert (status.state, status.done, status.checkpoint) == ("succeeded", None, None)
    [entry] = await audit_entries(via="job")
    assert (entry.outcome, entry.chunks) == ("succeeded", 0)


async def test_refusals_are_configuration_errors(build: Build) -> None:
    await build()
    await shop().ChunkRefusals.dispatch()

    assert await run_pending() == 1

    [run] = [run for run in shop().runs if run.job == "chunk_refusals"]
    assert run.inputs["refused"] == [
        "0", "-1", "True", "1.5", "nested context", "nested job context", "second loop"
    ]
    [entry] = await audit_entries(via="job")
    assert (entry.outcome, entry.chunks) == ("succeeded", 2)


async def test_chunks_outside_a_running_job_is_a_configuration_error(build: Build) -> None:
    await build()
    with pytest.raises(ConfigurationError, match="only available inside a running job"):
        Context(actor=SYSTEM, organization_id=None).chunks([1])
    async with context(actor=SYSTEM, org=None) as ctx:
        with pytest.raises(ConfigurationError, match="only available inside a running job"):
            ctx.chunks([1])


async def test_a_lost_delivery_stops_the_loop(build: Build, monkeypatch: pytest.MonkeyPatch) -> None:
    await build()
    driver = runtime().driver
    assert isinstance(driver, MemoryDriver)
    original = driver.update_status

    async def taken_elsewhere(envelope: Envelope, status: JobStatus) -> bool:
        if status.checkpoint is not None:  # the first chunk's checkpoint: another worker has the job now
            deliveries: dict[str, int] = driver._deliveries  # pyright: ignore[reportPrivateUsage]
            deliveries[envelope.job_id] += 1
        return await original(envelope, status)

    monkeypatch.setattr(driver, "update_status", taken_elsewhere)
    job_id = await shop().ChunkedImport.dispatch(count=5, size=2)

    assert await run_pending() == 1

    assert batches() == [[1, 2]]  # stopped: no second chunk raced the new holder
    assert await stored_rows() == [1, 2]  # committed before its checkpoint was refused
    [entry] = await audit_entries(via="job")
    assert (entry.outcome, entry.error, entry.chunks) == ("failed", "DeliveryLost", 1)
    status = await status_of(job_id)
    assert (status.state, status.checkpoint) == ("running", None)  # the fenced settle changed nothing


def test_delivery_lost_is_exported() -> None:
    import bast.jobs

    assert "DeliveryLost" in bast.jobs.__all__
    error: Any = DeliveryLost
    assert issubclass(error, Exception)


def test_a_status_stored_before_checkpoints_existed_still_reads() -> None:
    """Redis stores a status as its JSON: one written by an older version has no `checkpoint`."""
    import json

    from bast.actors import ActorRef
    from bast.jobs.drivers.redis import _dump_status, _load_status  # pyright: ignore[reportPrivateUsage]

    envelope = Envelope(
        job_id="old", name="chunked_import", queue="default", inputs={},
        actor=ActorRef(type="system", id="test", organization_id=None), organization_id=None, max_retries=0,
        timeout=30, enqueued_at=1.0, not_before=1.0,
    )  # fmt: skip
    stored = json.loads(_dump_status(JobStatus.queued(envelope)))
    del stored["checkpoint"]

    assert _load_status(json.dumps(stored)) == JobStatus.queued(envelope)
