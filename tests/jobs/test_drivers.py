"""Both queue drivers hold the same contract: settling a job is fenced on its delivery, so a worker
whose job was delivered again to another one (it ran past its deadline) changes nothing."""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace

import pytest

from bast.actors import ActorRef
from bast.jobs.drivers import QueueDriver
from bast.jobs.drivers.memory import MemoryDriver
from bast.jobs.envelope import Envelope, JobStatus, sign
from tests.conftest import REDIS_PREFIX
from tests.jobs.conftest import Clock

MARGIN = 30
TIMEOUT = 60


@pytest.fixture(params=["memory", "redis"])
async def queue(request: pytest.FixtureRequest, clock: Clock) -> AsyncIterator[QueueDriver]:
    if request.param == "memory":
        yield MemoryDriver(status_retention=3600, visibility_margin=MARGIN, clock=clock)
        return
    url: str = request.getfixturevalue("redis_url")
    from bast.jobs.drivers.redis import RedisDriver

    driver = RedisDriver(url, prefix=REDIS_PREFIX, status_retention=3600, visibility_margin=MARGIN, clock=clock)
    try:
        yield driver
    finally:
        await driver.close()


def envelope(clock: Clock) -> Envelope:
    return sign(
        Envelope(
            job_id="job-1", name="record_run", queue="default", inputs={"label": "x"},
            actor=ActorRef(type="system", id="test", organization_id=None), organization_id=None, max_retries=3,
            timeout=TIMEOUT, enqueued_at=clock(), not_before=clock(),
        )
    )  # fmt: skip


async def redelivered(queue: QueueDriver, clock: Clock) -> tuple[Envelope, Envelope]:
    """The job taken by worker A, whose deadline passed, then by worker B (attempt one higher)."""
    job = envelope(clock)
    await queue.push(job, status=JobStatus.queued(job))
    first = await queue.reserve(["default"], wait=0)
    assert first is not None
    clock.advance(TIMEOUT + MARGIN)
    second = await queue.reserve(["default"], wait=0)
    assert second is not None and second.attempt == first.attempt + 1
    await queue.set_status(replace(JobStatus.queued(job), state="running", attempts=2))
    return first, second


async def assert_still_b_s(queue: QueueDriver, b: Envelope, clock: Clock) -> None:
    """Nothing A did shows: the job is still B's, running, neither queued nor parked."""
    status = await queue.get_status("job-1")
    assert status is not None and (status.state, status.attempts, status.error) == ("running", 2, None)
    assert await queue.parked() == []
    clock.advance(1)
    assert await queue.reserve(["default"], wait=0) is None  # not queued again
    assert await queue.ack(b, status=replace(status, state="succeeded", finished_at=clock())) is True
    done = await queue.get_status("job-1")
    assert done is not None and done.state == "succeeded"


async def test_a_late_ack_changes_nothing(queue: QueueDriver, clock: Clock) -> None:
    a, b = await redelivered(queue, clock)
    succeeded = replace(JobStatus.queued(a), state="succeeded", attempts=1, finished_at=clock())
    assert await queue.ack(a, status=succeeded) is False
    await assert_still_b_s(queue, b, clock)


async def test_a_late_retry_changes_nothing(queue: QueueDriver, clock: Clock) -> None:
    a, b = await redelivered(queue, clock)
    retrying = replace(JobStatus.queued(a), state="retrying", attempts=1, error="RuntimeError")
    assert await queue.retry(a, delay=0, status=retrying) is False
    await assert_still_b_s(queue, b, clock)


@pytest.mark.parametrize("trusted", [True, False])
async def test_a_late_park_changes_nothing(queue: QueueDriver, clock: Clock, trusted: bool) -> None:
    a, b = await redelivered(queue, clock)
    assert await queue.park(a, state="failed", error="RuntimeError", trusted=trusted) is False
    await assert_still_b_s(queue, b, clock)


async def test_the_current_holder_can_retry_and_park(queue: QueueDriver, clock: Clock) -> None:
    _, b = await redelivered(queue, clock)
    retrying = replace(JobStatus.queued(b), state="retrying", attempts=2, error="RuntimeError")
    assert await queue.retry(b, delay=0, status=retrying) is True
    status = await queue.get_status("job-1")
    assert status is not None and status.state == "retrying"
    c = await queue.reserve(["default"], wait=0)
    assert c is not None and c.attempt == 2
    assert await queue.retry(b, delay=0) is False  # b is stale now
    assert await queue.park(c, state="failed", error="RuntimeError") is True
    assert [s.id for s in await queue.parked()] == ["job-1"]
    assert await queue.park(c, state="failed", error="RuntimeError") is False  # settled already
    assert await queue.ack(c) is False


async def test_a_never_reserved_job_cannot_be_settled(queue: QueueDriver, clock: Clock) -> None:
    job = envelope(clock)
    await queue.push(job)
    assert await queue.ack(job) is False
    assert await queue.park(job, state="failed", error="RuntimeError") is False
    taken = await queue.reserve(["default"], wait=0)
    assert taken is not None and await queue.ack(taken) is True


async def test_a_late_settle_after_a_requeue_changes_nothing(queue: QueueDriver, clock: Clock) -> None:
    """A overruns; B parks it; it is requeued; C takes it with attempt 0 again. A's attempt matches
    C's, but its delivery does not: nothing A does lands on C's delivery."""
    a, b = await redelivered(queue, clock)
    assert await queue.park(b, state="failed", error="RuntimeError") is True
    assert await queue.requeue("job-1") is True
    c = await queue.reserve(["default"], wait=0)
    assert c is not None and c.attempt == a.attempt == 0 and c.delivery > b.delivery > a.delivery
    running = replace(JobStatus.queued(c), state="running", attempts=1)
    assert await queue.update_status(c, running) is True

    assert await queue.update_status(a, replace(running, done=1, note="stale")) is False
    assert await queue.ack(a, status=replace(running, state="succeeded", finished_at=clock())) is False
    assert await queue.retry(a, delay=0, status=replace(running, state="retrying")) is False
    assert await queue.park(a, state="failed", error="RuntimeError") is False
    assert await queue.get_status("job-1") == running
    assert await queue.parked() == []

    assert await queue.retry(c, delay=0, status=replace(running, state="retrying", error="RuntimeError")) is True
    d = await queue.reserve(["default"], wait=0)
    assert d is not None and d.attempt == 1


async def test_a_stale_status_write_changes_nothing(queue: QueueDriver, clock: Clock) -> None:
    a, b = await redelivered(queue, clock)
    running = await queue.get_status("job-1")
    assert running is not None
    assert await queue.update_status(a, replace(running, done=5, note="stale")) is False  # after redelivery
    assert await queue.get_status("job-1") == running
    assert await queue.update_status(b, replace(running, done=1, total=2)) is True  # the holder's progress
    succeeded = replace(running, state="succeeded", finished_at=clock())
    assert await queue.ack(b, status=succeeded) is True
    assert await queue.update_status(a, replace(running, done=9)) is False  # after it finished
    assert await queue.update_status(b, replace(running, done=9)) is False
    await queue.set_status(replace(running, state="running"))  # unfenced: never revives a finished job
    assert await queue.get_status("job-1") == succeeded
    clock.advance(3600)
    assert await queue.get_status("job-1") is None  # and it still expires


async def test_claim_is_first_caller_only(queue: QueueDriver) -> None:
    assert await queue.claim("a", ttl=60) is True
    assert await queue.claim("a", ttl=60) is False
    assert await queue.claim("b", ttl=60) is True


async def test_claim_expires(queue: QueueDriver, clock: Clock) -> None:
    if isinstance(queue, MemoryDriver):
        assert await queue.claim("a", ttl=60) is True
        clock.advance(59)
        assert await queue.claim("a", ttl=60) is False
        clock.advance(2)
    else:  # Redis expires the key on its own clock
        assert await queue.claim("a", ttl=0.2) is True
        await asyncio.sleep(0.3)
    assert await queue.claim("a", ttl=60) is True


async def test_release_forgets_a_claim(queue: QueueDriver) -> None:
    assert await queue.claim("a", ttl=60) is True
    await queue.release("a")
    assert await queue.claim("a", ttl=60) is True
    await queue.release("never-claimed")  # nothing to forget, no error


async def test_a_push_of_an_id_that_exists_changes_nothing(queue: QueueDriver, clock: Clock) -> None:
    job = envelope(clock)
    assert await queue.push(job, status=JobStatus.queued(job)) is True
    other = sign(replace(job, inputs={"label": "other"}, queue="elsewhere"))
    assert await queue.push(other, status=replace(JobStatus.queued(other), note="overwritten")) is False  # waiting
    assert await queue.get_status("job-1") == JobStatus.queued(job)
    assert await queue.reserve(["elsewhere"], wait=0) is None
    taken = await queue.reserve(["default"], wait=0)
    assert taken is not None and taken == replace(job, delivery=1)
    assert await queue.push(other) is False  # in flight
    assert await queue.reserve(["default", "elsewhere"], wait=0) is None
    finished = replace(JobStatus.queued(job), state="succeeded", attempts=1, finished_at=clock())
    assert await queue.ack(taken, status=finished) is True
    assert await queue.push(other, status=JobStatus.queued(other)) is False  # finished, its status still kept
    assert await queue.reserve(["default", "elsewhere"], wait=0) is None
    assert await queue.get_status("job-1") == finished


async def test_a_parked_id_is_not_pushed_again_but_can_be_requeued(queue: QueueDriver, clock: Clock) -> None:
    job = envelope(clock)
    await queue.push(job, status=JobStatus.queued(job))
    taken = await queue.reserve(["default"], wait=0)
    assert taken is not None and await queue.park(taken, state="failed", error="RuntimeError") is True
    assert await queue.push(job, status=JobStatus.queued(job)) is False
    assert await queue.reserve(["default"], wait=0) is None
    assert [s.id for s in await queue.parked()] == ["job-1"]
    assert await queue.requeue("job-1") is True
    again = await queue.reserve(["default"], wait=0)
    assert again is not None and again.job_id == "job-1"
