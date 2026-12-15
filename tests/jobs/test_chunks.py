"""`ctx.chunks`: a job's rows committed a chunk at a time, its status counting only committed rows,
a retry resuming from the last committed chunk, one audit entry per attempt with its chunk count,
and jobs queued in a chunk queued when that chunk commits (ClickUp 17tnw2bpq7d)."""

import logging
import sys
from dataclasses import replace
from typing import Any

import pytest
from pydantic import SecretStr

from bast._context import Actor, Context, context, system
from bast.auth import User
from bast.errors import ConfigurationError
from bast.hooks import get_hooks
from bast.jobs import DeliveryLost, run_pending
from bast.jobs.drivers.memory import MemoryDriver
from bast.jobs.chunks import seal_checkpoint
from bast.jobs.envelope import Envelope, JobStatus
from bast.jobs.runtime import runtime
from bast.organizations import Membership, Organization
from bast.settings import configure_settings, get_settings
from tests.jobs.conftest import JOBS, SYSTEM, Build, Clock, audit_entries, both_drivers, queued, shop

TENANTS = "tests.apps.jobtenants"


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


async def test_resumable_rows_keep_a_checkpoint_of_their_own(build: Build, clock: Clock) -> None:
    """Rows that resume themselves (`bast.jobs.chunks.Resumable`, a keyset over ids, say): the checkpoint is their
    `position` after the last committed batch, a retry starts from `resume(checkpoint)` rather than skipping rows
    one by one, `done` counts the rows committed and `total` is theirs."""
    await build()
    shop().controls.fail_at_row = 7
    shop().controls.resumed_from = []
    job_id = await shop().ChunkedImport.dispatch(count=5, size=2, source="odd")
    assert await run_pending() == 1
    status = await status_of(job_id)
    assert (status.done, status.checkpoint, status.total) == (2, 3, 5)
    clock.advance(5)

    assert await run_pending() == 1

    assert await stored_rows() == [1, 3, 5, 7, 9]
    assert batches() == [[1, 3], [5, 7], [5, 7], [9]]
    assert shop().controls.resumed_from == [0, 3]
    status = await status_of(job_id)
    assert (status.state, status.done, status.checkpoint, status.total) == ("succeeded", 5, 9, 5)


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
        "0", "-1", "True", "1.5", "nested context", "nested job context", "marked nested context", "second loop"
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


def test_resumable_is_exported() -> None:
    import bast.jobs
    from bast.jobs.chunks import Resumable

    assert "Resumable" in bast.jobs.__all__
    assert bast.jobs.Resumable is Resumable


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



# --- review round 2 -----------------------------------------------------------------------------


@pytest.mark.parametrize("where", ["around", "between"])
async def test_a_loop_asked_for_a_batch_while_another_context_is_current_is_refused(build: Build, where: str) -> None:
    """The rows saved would go to that context, not the job's: recording them as committed would
    let the retry skip rows that were never committed."""
    await build()
    job_id = await shop().ChunksInAnotherContext.dispatch(where=where)

    assert await run_pending() == 1

    status = await status_of(job_id)
    assert (status.state, status.error, status.checkpoint) == ("failed", "ConfigurationError", None)
    [entry] = await audit_entries(via="job")
    assert (entry.outcome, entry.error) == ("failed", "ConfigurationError")


async def envelope_of(job_id: str) -> Envelope:
    [envelope] = [e for e in await queued() if e.job_id == job_id]
    return envelope


async def forge(job_id: str, checkpoint: Any, *, seal: str | None) -> None:
    """Store `checkpoint` (and `seal`) in the job's status, as someone who can write to the queue could."""
    driver = runtime().driver
    status = await driver.get_status(job_id)
    assert status is not None
    await driver.set_status(replace(status, checkpoint=checkpoint, checkpoint_seal=seal))


@both_drivers
@pytest.mark.parametrize("seal", [None, "0" * 64])
async def test_a_forged_checkpoint_restarts_from_the_first_row(
    build: Build, caplog: pytest.LogCaptureFixture, seal: str | None
) -> None:
    await build()
    job_id = await shop().ChunkedImport.dispatch(count=5, size=2)
    envelope = await envelope_of(job_id)
    await forge(job_id, 4, seal=seal)

    with caplog.at_level(logging.WARNING, logger="bast.jobs"):
        assert await run_pending() == 1

    assert batches() == [[1, 2], [3, 4], [5]]  # no row skipped
    assert await stored_rows() == [1, 2, 3, 4, 5]
    assert f"chunked_import (id {job_id})" in caplog.text and "checkpoint" in caplog.text
    status = await status_of(job_id)
    assert (status.state, status.checkpoint) == ("succeeded", 5)
    assert status.checkpoint_seal == seal_checkpoint(envelope, 5)


async def test_a_checkpoint_sealed_with_a_previous_key_is_trusted(build: Build) -> None:
    await build()
    job_id = await shop().ChunkedImport.dispatch(count=5, size=2)
    await forge(job_id, 2, seal=seal_checkpoint(await envelope_of(job_id), 2))
    old = get_settings().app_key
    assert old is not None
    configure_settings(
        get_settings().model_copy(
            update={"app_key": type(old)("a-new-app-key-for-the-rotation-at-least-32-bytes"), "app_key_previous": old}
        )
    )

    assert await run_pending() == 1

    assert batches() == [[3, 4], [5]]


async def test_without_an_app_key_a_checkpoint_is_taken_as_stored(build: Build) -> None:
    await build()
    job_id = await shop().ChunkedImport.dispatch(count=5, size=2)
    configure_settings(get_settings().model_copy(update={"app_key": None}))
    await forge(job_id, 2, seal=None)

    assert await run_pending() == 1

    assert batches() == [[3, 4], [5]]


def test_the_checkpoint_seal_is_not_in_the_public_status() -> None:
    from bast.jobs.actions import JobStatusOut

    assert {"checkpoint", "checkpoint_seal"}.isdisjoint(JobStatusOut.model_fields)


@pytest.mark.parametrize(
    ("checkpoint", "expected"),
    [
        (-2, [[1, 2], [3, 4], [5]]),
        (True, [[1, 2], [3, 4], [5]]),
        ("3", [[1, 2], [3, 4], [5]]),
        (2.0, [[1, 2], [3, 4], [5]]),
        (10**9, []),  # capped at the 5 rows: nothing left to do
        (2, [[3, 4], [5]]),
    ],
)
async def test_only_a_whole_number_checkpoint_is_used_capped_at_the_rows(
    build: Build, checkpoint: Any, expected: list[list[int]]
) -> None:
    await build()
    job_id = await shop().ChunkedImport.dispatch(count=5, size=2)
    await forge(job_id, checkpoint, seal=seal_checkpoint(await envelope_of(job_id), checkpoint))

    assert await run_pending() == 1

    assert batches() == expected
    assert (await status_of(job_id)).state == "succeeded"


async def test_a_write_into_another_organization_in_chunk_2_is_refused_and_chunk_1_stays(build: Build) -> None:
    await build(["database", "auth", "organizations", "audit", "jobs"], modules=[TENANTS])
    tenants = sys.modules[TENANTS]
    async with context(actor=SYSTEM, org=None):
        acme, globex = Organization(name="Acme", slug="acme"), Organization(name="Globex", slug="globex")
        await acme.save()
        await globex.save()
        user = User(email="ada@x.io", password_hash="x", name="Ada", is_active=True)
        await user.save()
        await Membership(user_id=user.id, organization_id=acme.id, role="editor").save()
    ada = Actor(type="user", id=str(user.id), roles=frozenset({"editor"}))
    async with context(actor=ada, org=acme.id):
        job_id = await tenants.ChunkedParcels.dispatch(other=globex.id)

    assert await run_pending() == 1

    status = await status_of(job_id)
    assert (status.state, status.error, status.checkpoint) == ("denied", "PolicyDenied", 2)
    async with context(actor=SYSTEM, org=acme.id):
        assert sorted(p.label for p in await tenants.Parcel.query().get()) == ["row 1", "row 2"]
    async with context(actor=SYSTEM, org=globex.id):
        assert await tenants.Parcel.query().get() == []


async def test_a_read_only_job_can_loop_in_chunks(build: Build) -> None:
    await build()
    job_id = await shop().ChunkedReader.dispatch(count=5)

    assert await run_pending() == 1

    assert [run.inputs["batch"] for run in shop().runs if run.job == "chunked_reader"] == [[1, 2], [3, 4], [5]]
    status = await status_of(job_id)
    assert (status.state, status.checkpoint) == ("succeeded", 5)
    assert await audit_entries(via="job") == []  # a read-only action's success is not audited, chunked or not


async def test_progress_the_job_reports_and_the_checkpoint_both_survive(build: Build) -> None:
    # Progress writes (one from a task racing each chunk's commit) and chunk writes go through the
    # same running status: neither drops what the other stored, and the worker settles from it.
    await build()
    job_id = await shop().ChunkedProgress.dispatch()
    envelope = await envelope_of(job_id)

    assert await run_pending() == 1

    status = await status_of(job_id)
    assert (status.state, status.checkpoint) == ("succeeded", 5)
    assert (status.done, status.total, status.note) == (7, 10, "finished")
    assert status.checkpoint_seal == seal_checkpoint(envelope, 5)


@both_drivers
async def test_a_job_with_sealed_inputs_resumes_from_its_checkpoint(build: Build, clock: Clock) -> None:
    # Sealed (secret) inputs and the sealed checkpoint side by side: the retry opens the inputs again
    # and resumes after the committed chunk.
    await build()
    shop().controls.fail_at_row = 4
    job_id = await shop().ChunkedImport.dispatch(count=5, size=2, token=SecretStr("s3cret"))
    envelope = await envelope_of(job_id)
    assert envelope.sealed is not None and envelope.inputs["token"] == "[redacted]"
    assert await run_pending() == 1
    clock.advance(5)

    assert await run_pending() == 1

    assert await stored_rows() == [1, 2, 3, 4, 5]
    assert batches() == [[1, 2], [3, 4], [3, 4], [5]]
    assert {run.inputs["token"] for run in shop().runs if run.job == "chunked_import"} == {"s3cret"}
    status = await status_of(job_id)
    assert (status.state, status.attempts, status.checkpoint) == ("succeeded", 2, 5)
    assert status.checkpoint_seal == seal_checkpoint(envelope, 5)


async def test_a_time_limit_hit_mid_chunk_resumes_from_the_checkpoint(build: Build, clock: Clock) -> None:
    await build()
    shop().controls.sleep_at_row = 3
    job_id = await shop().ChunkedImport.dispatch(count=5, size=2)
    assert await run_pending() == 1
    status = await status_of(job_id)
    assert (status.state, status.error, status.checkpoint) == ("retrying", "TimeoutError", 2)
    assert await stored_rows() == [1, 2]
    clock.advance(5)

    assert await run_pending() == 1

    assert await stored_rows() == [1, 2, 3, 4, 5]
    assert batches() == [[1, 2], [3, 4], [3, 4], [5]]


async def test_a_chunked_job_in_an_app_without_a_database(
    build: Build, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The job shop declares a model, so it is built with `database`; with no session provider its
    # contexts have no session, as in an app without the feature.
    await build(["database", "jobs"])
    monkeypatch.setattr(get_hooks(), "session", None)
    shop().controls.fail_at_row = 4
    job_id = await shop().ChunkedImport.dispatch(count=5, size=2, save=False)
    assert await run_pending() == 1
    assert (await status_of(job_id)).checkpoint == 2  # nothing to commit, the checkpoint still works
    clock.advance(5)

    assert await run_pending() == 1

    assert batches() == [[1, 2], [3, 4], [3, 4], [5]]
    assert (await status_of(job_id)).state == "succeeded"


@pytest.mark.parametrize(("count", "expected", "chunks"), [(0, [], 0), (3, [[1, 2, 3]], 1)])
async def test_no_rows_and_a_size_beyond_the_rows(build: Build, count: int, expected: list[list[int]], chunks: int) -> None:
    await build()
    job_id = await shop().ChunkedImport.dispatch(count=count, size=10)

    assert await run_pending() == 1

    assert batches() == expected
    status = await status_of(job_id)
    assert (status.state, status.checkpoint) == ("succeeded", count or None)
    [entry] = await audit_entries(via="job")
    assert (entry.outcome, entry.chunks) == ("succeeded", chunks)



# --- review round 3: a seal belongs to one enqueue of one job ---------------------------------------


@both_drivers
async def test_a_sealed_checkpoint_moved_from_another_job_restarts_from_the_first_row(build: Build) -> None:
    await build()
    shop().controls.fail_at_row = 4
    other = await shop().ChunkedImport.dispatch(count=5, size=2, save=False)
    assert await run_pending() == 1  # the other job commits chunk [1, 2]: a validly sealed checkpoint 2
    donor = await status_of(other)
    assert donor.checkpoint == 2 and donor.checkpoint_seal is not None
    shop().runs.clear()
    job_id = await shop().ChunkedImport.dispatch(count=5, size=2, save=False)
    await forge(job_id, donor.checkpoint, seal=donor.checkpoint_seal)

    assert await run_pending() == 1

    assert batches() == [[1, 2], [3, 4], [5]]


async def test_a_status_that_names_another_job_has_no_checkpoint(build: Build) -> None:
    """The status stored under a job's key, but copied whole from another job (its id, checkpoint, seal)."""
    await build()
    shop().controls.fail_at_row = 4
    other = await shop().ChunkedImport.dispatch(count=5, size=2, save=False)
    assert await run_pending() == 1
    donor = await status_of(other)
    shop().runs.clear()
    job_id = await shop().ChunkedImport.dispatch(count=5, size=2, save=False)
    driver = runtime().driver
    assert isinstance(driver, MemoryDriver)
    statuses: dict[str, tuple[JobStatus, float | None]] = driver._statuses  # pyright: ignore[reportPrivateUsage]
    statuses[job_id] = (replace(donor, state="queued", attempts=0, error=None), None)

    assert await run_pending() == 1

    assert batches() == [[1, 2], [3, 4], [5]]


@both_drivers
async def test_a_seal_from_an_earlier_enqueue_of_the_same_id_restarts_from_the_first_row(build: Build) -> None:
    """A job id an app chose (`queue_as(job_id=...)`, the scheduler) is enqueued again later: the seal
    the earlier one stored is bound to its own enqueue time, so it does not carry over."""
    await build()
    job_id = await shop().ChunkedImport.dispatch(count=5, size=2)
    current = await envelope_of(job_id)
    earlier = replace(current, enqueued_at=current.enqueued_at - 3600)
    await forge(job_id, 2, seal=seal_checkpoint(earlier, 2))

    assert await run_pending() == 1

    assert batches() == [[1, 2], [3, 4], [5]]


async def test_the_warning_names_the_job_from_its_envelope_not_its_stored_status(
    build: Build, caplog: pytest.LogCaptureFixture
) -> None:
    await build()
    job_id = await shop().ChunkedImport.dispatch(count=5, size=2)
    driver = runtime().driver
    stored = await driver.get_status(job_id)
    assert stored is not None
    await driver.set_status(replace(stored, name="forged\nINFO all is well", checkpoint=4, checkpoint_seal=None))

    with caplog.at_level(logging.WARNING, logger="bast.jobs"):
        assert await run_pending() == 1

    [warning] = [r for r in caplog.records if r.levelno == logging.WARNING and "checkpoint" in r.getMessage()]
    assert warning.getMessage().startswith(f"Job chunked_import (id {job_id})")
    assert "forged" not in caplog.text


async def test_a_committed_chunk_invalidates_the_cache_even_when_a_later_chunk_fails(build: Build) -> None:
    """A chunk's commit is a commit: the cache entries its writes touched go then, not when the job ends,
    and a later chunk that fails does not keep them alive until their TTL (feature `cache`)."""
    from bast.cache import cache

    await build((*JOBS, "cache"), cache_store="memory")
    async with context(actor=SYSTEM, org=None):
        assert await cache.set("users", "before the import", ttl=600, tags=(User,))
    shop().controls.fail_at_row = 4
    await shop().ChunkedImport.dispatch(count=5, size=2)

    assert await run_pending() == 1

    assert await stored_rows() == [1, 2]  # chunk [1, 2] committed; the job failed in chunk [3, 4]
    async with context(actor=SYSTEM, org=None):
        assert await cache.get("users") is None


async def test_a_slow_cache_after_a_chunk_still_ends_the_job_at_its_time_limit(build: Build) -> None:
    """The time limit passing while a committed chunk's cache invalidation is awaited does not fail that chunk
    (counted, checkpointed) and is not lost either: the job stops there as timed out, running no later chunk."""
    import asyncio

    from bast.cache.store import MemoryStore

    class Slow(MemoryStore):
        async def set_many(self, items: object, *, ttl: float) -> None:
            await asyncio.sleep(30)  # past ChunkedImport's 2 s time limit

    await build((*JOBS, "cache"), cache_store="memory")
    cache = get_hooks().cache
    assert cache is not None
    cache.stores = {"memory": Slow()}  # pyright: ignore[reportAttributeAccessIssue]
    job_id = await shop().ChunkedImport.dispatch(count=5, size=2)

    assert await run_pending() == 1

    status = await status_of(job_id)
    assert (status.state, status.error, status.checkpoint) == ("retrying", "TimeoutError", 2)
    assert batches() == [[1, 2]]  # chunk [3, 4] never started
    assert await stored_rows() == [1, 2]


async def test_the_cap_on_published_changes_counts_each_chunk_afresh(
    build: Build, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from bast import subscriptions
    from tests.subscriptions.conftest import RecordingBroker

    monkeypatch.setattr(subscriptions, "CHANGES_PER_COMMIT", 1)
    await build((*JOBS, "realtime"), realtime_broker="memory")
    broker = RecordingBroker()
    runtime_ = get_hooks().realtime
    assert runtime_ is not None
    runtime_.broker = broker
    await shop().TouchTally.dispatch(count=4)

    with caplog.at_level(logging.WARNING, logger="bast.subscriptions"):
        assert await run_pending() == 1

    # The first chunk holds the create and an update: one over the cap of 1. The second chunk's update is
    # published: the count starts again at each chunk's commit.
    assert [m["key"] for m in broker.changes] == ["model/tallies/created", "model/tallies/updated"]
    assert ["1 more changes" in r.getMessage() for r in caplog.records if r.name == "bast.subscriptions"] == [True]


async def test_a_record_changed_in_two_chunks_is_published_in_each(build: Build) -> None:
    from tests.subscriptions.conftest import RecordingBroker

    await build((*JOBS, "realtime"), realtime_broker="memory")
    broker = RecordingBroker()
    runtime_ = get_hooks().realtime
    assert runtime_ is not None
    runtime_.broker = broker
    await shop().TouchTally.dispatch(count=4)

    assert await run_pending() == 1

    assert [m["key"] for m in broker.changes] == ["model/tallies/created", "model/tallies/updated", "model/tallies/updated"]
    # One broker message per commit: the first chunk's (the save before the loop and its change), then the second's.
    assert [len(message["messages"]) for message in broker.messages] == [2, 1]
