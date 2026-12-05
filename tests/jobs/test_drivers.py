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


# Reseal support: every stored envelope listed, and one replaced only if nobody changed or took it.


def job(clock: Clock, job_id: str, *, delay: float = 0) -> Envelope:
    return sign(replace(envelope(clock), job_id=job_id, not_before=clock() + delay))


def resealed(stored: Envelope) -> Envelope:
    """`stored` as a reseal would write it: a new signature (and new inputs, as a mail job's
    re-encrypted message), its delivery state left to the driver."""
    return replace(stored, inputs={"label": "resealed"}, signature="new-signature", attempt=99, not_before=0.0)


async def listed(queue: QueueDriver) -> dict[str, tuple[Envelope, str]]:
    return {stored.job_id: (stored, where) for stored, where in await queue.stored_envelopes()}


async def test_stored_envelopes_lists_ready_delayed_in_flight_and_parked(queue: QueueDriver, clock: Clock) -> None:
    for job_id, delay in [("in-flight", 0), ("parked", 0), ("ready", 0), ("delayed", 60)]:
        await queue.push(job(clock, job_id, delay=delay))
    taken = await queue.reserve(["default"], wait=0)
    assert taken is not None and taken.job_id == "in-flight"
    to_park = await queue.reserve(["default"], wait=0)
    assert to_park is not None and to_park.job_id == "parked"
    assert await queue.park(to_park, state="failed", error="RuntimeError") is True

    found = await listed(queue)
    assert {job_id: where for job_id, (_, where) in found.items()} == {
        "in-flight": "in_flight", "parked": "parked", "ready": "ready", "delayed": "delayed",
    }  # fmt: skip
    assert found["ready"][0] == job(clock, "ready")
    assert found["delayed"][0] == job(clock, "delayed", delay=60)
    for job_id in ("in-flight", "parked"):
        assert found[job_id][0].signature == job(clock, job_id).signature
    assert found["in-flight"][0].delivery == taken.delivery == 1  # the last delivery given out
    assert found["parked"][0].delivery == to_park.delivery == 1
    assert (found["ready"][0].delivery, found["delayed"][0].delivery) == (0, 0)  # never taken


async def test_a_delayed_job_once_due_is_listed_ready(queue: QueueDriver, clock: Clock) -> None:
    await queue.push(job(clock, "job-1", delay=60))
    clock.advance(60)  # due, though no take has moved it to its queue yet
    [(stored, where)] = await queue.stored_envelopes()
    assert (stored.job_id, where) == ("job-1", "ready")


async def test_stored_envelopes_is_empty_without_jobs(queue: QueueDriver) -> None:
    assert await queue.stored_envelopes() == []


async def test_replace_envelope_keeps_a_ready_job_s_place_and_status(queue: QueueDriver, clock: Clock) -> None:
    for job_id in ("job-a", "job-b", "job-c"):
        queued = job(clock, job_id)
        await queue.push(queued, status=JobStatus.queued(queued))
    current, where = (await listed(queue))["job-b"]
    assert where == "ready"
    assert await queue.replace_envelope(current, resealed(current)) is True

    status = await queue.get_status("job-b")
    assert status == JobStatus.queued(job(clock, "job-b"))  # the status is the job's, left as it was
    stored, where = (await listed(queue))["job-b"]
    assert where == "ready"
    assert stored == replace(resealed(current), attempt=current.attempt, not_before=current.not_before)
    taken = [await queue.reserve(["default"], wait=0) for _ in range(3)]
    assert [t.job_id for t in taken if t is not None] == ["job-a", "job-b", "job-c"]  # same place in line
    assert taken[1] is not None and (taken[1].signature, taken[1].inputs) == ("new-signature", {"label": "resealed"})


async def test_replace_envelope_keeps_a_delayed_job_s_delivery_state(queue: QueueDriver, clock: Clock) -> None:
    await queue.push(job(clock, "job-1"))
    taken = await queue.reserve(["default"], wait=0)
    assert taken is not None and await queue.retry(taken, delay=60) is True  # delayed, attempt 1
    current, where = (await listed(queue))["job-1"]
    assert (where, current.attempt, current.not_before) == ("delayed", 1, clock() + 60)

    assert await queue.replace_envelope(current, resealed(current)) is True
    stored, where = (await listed(queue))["job-1"]
    assert (where, stored.attempt, stored.not_before, stored.signature) == ("delayed", 1, clock() + 60, "new-signature")
    assert await queue.reserve(["default"], wait=0) is None  # still not due
    clock.advance(60)
    again = await queue.reserve(["default"], wait=0)
    assert again is not None and (again.attempt, again.signature) == (1, "new-signature")
    assert again.delivery == taken.delivery + 1


async def test_replace_envelope_keeps_a_parked_job_parked(queue: QueueDriver, clock: Clock) -> None:
    queued = job(clock, "job-1")
    await queue.push(queued, status=JobStatus.queued(queued))
    taken = await queue.reserve(["default"], wait=0)
    assert taken is not None and await queue.park(taken, state="failed", error="EnvelopeRejected") is True
    before = await queue.parked()
    found = await queue.parked_envelope("job-1")
    assert found is not None
    current, status = found
    assert status == before[0] and (status.state, status.error) == ("failed", "EnvelopeRejected")

    assert await queue.replace_envelope(current, resealed(current)) is True
    assert await queue.parked() == before
    assert (await queue.get_status("job-1")) == before[0]
    found = await queue.parked_envelope("job-1")
    assert found is not None and found[0].signature == "new-signature" and found[1] == before[0]
    assert await queue.reserve(["default"], wait=0) is None  # parked still
    assert await queue.requeue("job-1") is True
    again = await queue.reserve(["default"], wait=0)
    assert again is not None and (again.signature, again.inputs) == ("new-signature", {"label": "resealed"})


async def test_replace_envelope_loses_to_a_take(queue: QueueDriver, clock: Clock) -> None:
    await queue.push(job(clock, "job-1"))
    current, _ = (await listed(queue))["job-1"]
    taken = await queue.reserve(["default"], wait=0)  # a worker takes it between the read and the replace
    assert taken is not None

    assert await queue.replace_envelope(current, resealed(current)) is False
    stored, where = (await listed(queue))["job-1"]
    assert where == "in_flight" and stored.signature == current.signature and stored.inputs == current.inputs
    assert await queue.ack(taken) is True  # the worker's delivery is untouched
    assert await queue.replace_envelope(current, resealed(current)) is False  # and once it is gone


async def test_replace_envelope_fails_when_the_stored_envelope_changed(queue: QueueDriver, clock: Clock) -> None:
    await queue.push(job(clock, "job-1"))
    current, _ = (await listed(queue))["job-1"]
    assert await queue.replace_envelope(replace(current, signature="other"), resealed(current)) is False
    assert await queue.replace_envelope(replace(current, inputs={"label": "other"}), resealed(current)) is False
    assert await queue.replace_envelope(replace(current, signature=None), resealed(current)) is False
    stored, _ = (await listed(queue))["job-1"]
    assert stored == current

    assert await queue.replace_envelope(current, resealed(current)) is True
    assert await queue.replace_envelope(current, replace(current, signature="third")) is False  # replaced already
    stored, _ = (await listed(queue))["job-1"]
    assert stored.signature == "new-signature"


async def test_replace_envelope_ignores_delivery_state_when_comparing(queue: QueueDriver, clock: Clock) -> None:
    await queue.push(job(clock, "job-1"))
    current, _ = (await listed(queue))["job-1"]
    stale = replace(current, attempt=7, not_before=current.not_before + 5, delivery=3)  # not signed
    assert await queue.replace_envelope(stale, resealed(current)) is True


async def test_replace_envelope_refuses_another_job(queue: QueueDriver, clock: Clock) -> None:
    await queue.push(job(clock, "job-1"))
    current, _ = (await listed(queue))["job-1"]
    with pytest.raises(ValueError, match="same job"):
        await queue.replace_envelope(current, replace(current, job_id="job-2"))
    with pytest.raises(ValueError, match="same job"):
        await queue.replace_envelope(current, replace(current, queue="elsewhere"))
    with pytest.raises(ValueError, match="same job"):
        await queue.replace_envelope(current, replace(current, timeout=current.timeout + 1))
    assert (await listed(queue))["job-1"][0] == current


async def test_replace_envelope_of_a_missing_job_is_false(queue: QueueDriver, clock: Clock) -> None:
    missing = job(clock, "never-queued")
    assert await queue.replace_envelope(missing, resealed(missing)) is False


async def test_parked_envelope_is_not_verified(queue: QueueDriver, clock: Clock) -> None:
    forged = replace(job(clock, "job-1"), signature="forged")
    await queue.push(forged)
    taken = await queue.reserve(["default"], wait=0)
    assert taken is not None and await queue.park(taken, state="failed", error="EnvelopeRejected", trusted=False)
    found = await queue.parked_envelope("job-1")
    assert found is not None
    stored, status = found
    assert stored.signature == "forged" and stored.inputs == forged.inputs
    assert (status.id, status.state, status.error, status.queued_by.type) == (
        "job-1", "failed", "EnvelopeRejected", "anonymous",
    )  # fmt: skip


async def test_is_parked_only_while_parked(queue: QueueDriver, clock: Clock) -> None:
    await queue.push(job(clock, "job-1"))
    assert await queue.is_parked("job-1") is False  # waiting
    taken = await queue.reserve(["default"], wait=0)
    assert taken is not None
    assert await queue.is_parked("job-1") is False  # in flight
    assert await queue.park(taken, state="failed", error="RuntimeError") is True
    assert await queue.is_parked("job-1") is True
    assert await queue.requeue("job-1") is True
    assert await queue.is_parked("job-1") is False  # queued again
    assert await queue.is_parked("never-queued") is False


async def test_parked_envelope_is_none_unless_parked(queue: QueueDriver, clock: Clock) -> None:
    await queue.push(job(clock, "job-1"))
    assert await queue.parked_envelope("job-1") is None  # waiting
    taken = await queue.reserve(["default"], wait=0)
    assert taken is not None
    assert await queue.parked_envelope("job-1") is None  # in flight
    assert await queue.park(taken, state="failed", error="RuntimeError") is True
    assert await queue.parked_envelope("job-1") is not None
    assert await queue.requeue("job-1") is True
    assert await queue.parked_envelope("job-1") is None  # queued again
    assert await queue.parked_envelope("never-queued") is None
