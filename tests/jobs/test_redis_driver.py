"""The Redis queue driver against a real Redis (or Valkey) server: `TEST_REDIS_URL`, skipped without
it. Reliable delivery (Review Focus 3), no job taken twice, signed envelopes stored as signed, and
entries that cannot be read set aside without stopping the queue."""

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

import pytest

from bast.actors import ActorRef
from bast.jobs.drivers.redis import RedisDriver
from bast.jobs.envelope import Envelope, JobStatus, sign
from tests.conftest import REDIS_PREFIX
from tests.jobs.conftest import Clock

RETENTION = 3600
MARGIN = 30
SYSTEM_REF = ActorRef(type="system", id="test", organization_id=None)


@pytest.fixture
async def redis_driver(redis_url: str, clock: Clock) -> AsyncIterator[RedisDriver]:
    queue = RedisDriver(
        redis_url, prefix=REDIS_PREFIX, status_retention=RETENTION, visibility_margin=MARGIN, clock=clock
    )
    try:
        yield queue
    finally:
        await queue.close()


def envelope(clock: Clock, job_id: str = "job-1", *, queue: str = "default", delay: float = 0) -> Envelope:
    return sign(
        Envelope(
            job_id=job_id, name="record_run", queue=queue, inputs={"label": "x"}, actor=SYSTEM_REF,
            organization_id=None, max_retries=3, timeout=60, enqueued_at=clock(), not_before=clock() + delay,
        )
    )  # fmt: skip


async def stored_json(queue: RedisDriver, job_id: str) -> str | None:
    text: str | None = await queue.redis.hget(queue.job_key(job_id), "envelope")  # pyright: ignore[reportGeneralTypeIssues]
    return text


async def in_flight(queue: RedisDriver) -> list[str]:
    ids: list[str] = await queue.redis.zrange(f"{REDIS_PREFIX}inflight", 0, -1)  # pyright: ignore[reportGeneralTypeIssues]
    return ids


async def test_push_reserve_and_ack(redis_driver: RedisDriver, clock: Clock) -> None:
    job = envelope(clock)
    await redis_driver.push(job)
    taken = await redis_driver.reserve(["default"], wait=0)
    assert taken == replace(job, delivery=1)
    assert await in_flight(redis_driver) == ["job-1"]
    assert await redis_driver.reserve(["default"], wait=0) is None  # not taken twice
    assert await redis_driver.ack(job) is False  # not this delivery
    assert taken is not None and await redis_driver.ack(taken) is True
    assert await in_flight(redis_driver) == []
    assert await stored_json(redis_driver, "job-1") is None
    assert await redis_driver.queued() == []


async def test_the_envelope_is_stored_exactly_as_it_was_signed(redis_driver: RedisDriver, clock: Clock) -> None:
    job = envelope(clock)
    await redis_driver.push(job)
    signed = await stored_json(redis_driver, "job-1")
    assert signed == job.to_json()
    taken = await redis_driver.reserve(["default"], wait=0)
    assert taken is not None
    await redis_driver.retry(taken, delay=0)
    assert await stored_json(redis_driver, "job-1") == signed  # the delivery state is kept beside it
    again = await redis_driver.reserve(["default"], wait=0)
    assert again == replace(job, attempt=1, not_before=clock(), delivery=2)


async def test_earlier_queues_come_first(redis_driver: RedisDriver, clock: Clock) -> None:
    await redis_driver.push(envelope(clock, "low", queue="low"))
    await redis_driver.push(envelope(clock, "high", queue="high"))
    first = await redis_driver.reserve(["high", "low"], wait=0)
    second = await redis_driver.reserve(["high", "low"], wait=0)
    assert [first and first.job_id, second and second.job_id] == ["high", "low"]
    assert await redis_driver.reserve(["other"], wait=0) is None


async def test_a_delayed_job_is_not_reserved_early(redis_driver: RedisDriver, clock: Clock) -> None:
    await redis_driver.push(envelope(clock, delay=60))
    assert await redis_driver.reserve(["default"], wait=0) is None
    clock.advance(59.99)
    assert await redis_driver.reserve(["default"], wait=0) is None
    clock.advance(0.01)
    taken = await redis_driver.reserve(["default"], wait=0)
    assert taken is not None and taken.job_id == "job-1"


async def test_reserve_waits_for_a_job_pushed_meanwhile(redis_driver: RedisDriver, clock: Clock) -> None:
    async def push_soon() -> None:
        await asyncio.sleep(0.1)
        await redis_driver.push(envelope(clock))

    pusher = asyncio.create_task(push_soon())
    taken = await redis_driver.reserve(["default"], wait=5)
    await pusher
    assert taken is not None and taken.job_id == "job-1"
    assert await redis_driver.reserve(["default"], wait=0.05) is None  # waited, found nothing


async def test_a_job_whose_worker_died_is_delivered_again_with_its_attempt_one_higher(
    redis_driver: RedisDriver, clock: Clock
) -> None:
    """Review Focus 3, at the driver: no ack, retry or park within timeout + margin."""
    await redis_driver.push(envelope(clock))
    taken = await redis_driver.reserve(["default"], wait=0)
    assert taken is not None and taken.attempt == 0
    clock.advance(60 + MARGIN - 0.01)
    assert await redis_driver.reserve(["default"], wait=0) is None
    clock.advance(0.01)
    again = await redis_driver.reserve(["default"], wait=0)
    assert again is not None and (again.job_id, again.attempt) == ("job-1", 1)
    clock.advance(60 + MARGIN)
    third = await redis_driver.reserve(["default"], wait=0)
    assert third is not None and third.attempt == 2
    assert await in_flight(redis_driver) == ["job-1"]


async def test_two_workers_never_take_the_same_job(redis_url: str, clock: Clock) -> None:
    workers = [
        RedisDriver(redis_url, prefix=REDIS_PREFIX, status_retention=RETENTION, visibility_margin=MARGIN, clock=clock)
        for _ in range(2)
    ]
    try:
        ids = [f"job-{n}" for n in range(200)]
        for job_id in ids[:100]:
            await workers[0].push(envelope(clock, job_id))
        for job_id in ids[100:]:  # due once the clock moves: promoted while the workers race
            await workers[0].push(envelope(clock, job_id, delay=1))
        clock.advance(1)

        async def drain(worker: RedisDriver) -> list[str]:
            taken: list[str] = []
            while (job := await worker.reserve(["default"], wait=0)) is not None:
                taken.append(job.job_id)
            return taken

        results = await asyncio.gather(*(drain(worker) for worker in workers for _ in range(5)))
        everything = [job_id for taken in results for job_id in taken]
        assert sorted(everything) == sorted(ids)  # each exactly once
    finally:
        for worker in workers:
            await worker.close()


async def test_retry_waits_its_delay_with_the_attempt_one_higher(redis_driver: RedisDriver, clock: Clock) -> None:
    await redis_driver.push(envelope(clock))
    taken = await redis_driver.reserve(["default"], wait=0)
    assert taken is not None
    await redis_driver.retry(taken, delay=10)
    assert await in_flight(redis_driver) == []
    [waiting] = await redis_driver.queued()
    assert (waiting.attempt, waiting.not_before) == (1, clock() + 10)
    assert await redis_driver.reserve(["default"], wait=0) is None
    clock.advance(10)
    again = await redis_driver.reserve(["default"], wait=0)
    assert again is not None and again.attempt == 1


async def test_park_sets_the_job_aside_and_requeue_brings_it_back(redis_driver: RedisDriver, clock: Clock) -> None:
    job = envelope(clock)
    await redis_driver.set_status(JobStatus.queued(job))
    await redis_driver.push(job)
    taken = await redis_driver.reserve(["default"], wait=0)
    assert taken is not None
    clock.advance(5)
    assert await redis_driver.park(taken, state="failed", error="RuntimeError") is True
    assert await in_flight(redis_driver) == []
    assert await redis_driver.queued() == []
    [parked] = await redis_driver.parked()
    assert (parked.id, parked.state, parked.error, parked.finished_at) == ("job-1", "failed", "RuntimeError", clock())
    status = await redis_driver.get_status("job-1")
    assert status is not None and (status.state, status.error) == ("failed", "RuntimeError")
    # Parked, it is kept past the status retention, so it can still be queued again.
    assert await redis_driver.redis.pttl(redis_driver.job_key("job-1")) == -1  # pyright: ignore[reportGeneralTypeIssues]
    clock.advance(1)
    await redis_driver.push(envelope(clock, "job-2"))
    second = await redis_driver.reserve(["default"], wait=0)
    assert second is not None
    await redis_driver.park(second, state="denied", error="PolicyDenied")
    assert [s.id for s in await redis_driver.parked()] == ["job-2", "job-1"]  # most recent first
    assert [s.id for s in await redis_driver.parked(limit=1)] == ["job-2"]

    assert await redis_driver.requeue("job-1") is True
    assert await redis_driver.requeue("job-1") is False
    assert await redis_driver.requeue("never-queued") is False
    status = await redis_driver.get_status("job-1")
    assert status is not None and (status.state, status.attempts, status.error, status.finished_at) == (
        "queued", 0, None, None,
    )  # fmt: skip
    again = await redis_driver.reserve(["default"], wait=0)
    assert again is not None and (again.job_id, again.attempt, again.not_before) == ("job-1", 0, clock())
    assert [s.id for s in await redis_driver.parked()] == ["job-2"]


async def test_an_untrusted_park_never_writes_a_status_from_the_envelope(
    redis_driver: RedisDriver, clock: Clock
) -> None:
    forged = replace(
        envelope(clock, "forged"), actor=ActorRef(type="user", id="1", organization_id=7), organization_id=7
    )
    await redis_driver.push(forged)
    taken = await redis_driver.reserve(["default"], wait=0)
    assert taken is not None
    await redis_driver.park(taken, state="failed", error="EnvelopeRejected", trusted=False)
    assert await redis_driver.get_status("forged") is None
    [parked] = await redis_driver.parked()
    assert (parked.queued_by, parked.organization_id) == (
        ActorRef(type="anonymous", id=None, organization_id=None),
        None,
    )
    assert await redis_driver.requeue("forged") is True
    assert await redis_driver.get_status("forged") is None


async def test_an_untrusted_park_updates_an_existing_status_only_in_state(
    redis_driver: RedisDriver, clock: Clock
) -> None:
    job = envelope(clock)
    await redis_driver.set_status(JobStatus.queued(job))
    await redis_driver.push(job)
    taken = await redis_driver.reserve(["default"], wait=0)
    assert taken is not None
    forged = replace(taken, actor=ActorRef(type="user", id="1", organization_id=7), organization_id=7)
    await redis_driver.park(forged, state="failed", error="EnvelopeRejected", trusted=False)
    status = await redis_driver.get_status("job-1")
    assert status is not None
    assert (status.state, status.error, status.queued_by, status.organization_id) == (
        "failed", "EnvelopeRejected", SYSTEM_REF, None,
    )  # fmt: skip


@pytest.mark.parametrize(
    "stored",
    [
        "not json",
        json.dumps(["a", "list"]),
        json.dumps({"job_id": "bad"}),
        "OTHER-ID",  # a well-formed envelope stored under another job's id
    ],
)
async def test_an_entry_that_cannot_be_read_is_set_aside_and_the_queue_goes_on(
    redis_driver: RedisDriver, clock: Clock, stored: str
) -> None:
    bad = envelope(clock, "bad")
    await redis_driver.set_status(JobStatus.queued(bad))
    await redis_driver.push(bad)
    text = envelope(clock, "someone-else").to_json() if stored == "OTHER-ID" else stored
    await redis_driver.redis.hset(redis_driver.job_key("bad"), "envelope", text)  # pyright: ignore[reportGeneralTypeIssues]
    await redis_driver.push(envelope(clock, "good"))

    taken = await redis_driver.reserve(["default"], wait=0)
    assert taken is not None and taken.job_id == "good"
    [parked] = await redis_driver.parked()
    assert (parked.id, parked.state, parked.error) == ("bad", "failed", "EnvelopeRejected")
    assert parked.queued_by == ActorRef(type="anonymous", id=None, organization_id=None)
    status = await redis_driver.get_status("bad")
    assert status is not None and (status.state, status.error, status.queued_by) == (
        "failed",
        "EnvelopeRejected",
        SYSTEM_REF,
    )
    assert await in_flight(redis_driver) == ["good"]
    assert await redis_driver.reserve(["default"], wait=0) is None


async def test_a_finished_status_expires_and_an_unfinished_one_does_not(
    redis_driver: RedisDriver, clock: Clock
) -> None:
    job = envelope(clock)
    await redis_driver.set_status(JobStatus.queued(job))
    await redis_driver.push(job)
    key = redis_driver.job_key("job-1")
    assert await redis_driver.redis.pttl(key) == -1  # pyright: ignore[reportGeneralTypeIssues]
    taken = await redis_driver.reserve(["default"], wait=0)
    assert taken is not None
    assert await redis_driver.ack(taken, status=replace(JobStatus.queued(job), state="succeeded", finished_at=clock()))
    ttl: int = await redis_driver.redis.pttl(key)  # pyright: ignore[reportGeneralTypeIssues]
    assert RETENTION * 1000 - 5000 < ttl <= RETENTION * 1000
    clock.advance(RETENTION - 1)
    assert await redis_driver.get_status("job-1") is not None
    clock.advance(1)
    assert await redis_driver.get_status("job-1") is None  # by the driver's clock, as the memory driver


async def test_a_status_reads_back_as_it_was_stored(redis_driver: RedisDriver, clock: Clock) -> None:
    status = replace(
        JobStatus.queued(envelope(clock)),
        state="running",
        attempts=2,
        done=4000,
        total=20000,
        note="rows",
        queued_by=ActorRef(type="user", id="7", organization_id=3),
        organization_id=3,
    )
    await redis_driver.set_status(status)
    assert await redis_driver.get_status("job-1") == status
    assert await redis_driver.get_status("missing") is None


async def test_close_ends_a_waiting_reserve(redis_driver: RedisDriver) -> None:
    waiting = asyncio.create_task(redis_driver.reserve(["default"], wait=30))
    await asyncio.sleep(0.05)
    await redis_driver.close()
    assert await asyncio.wait_for(waiting, 5) is None


async def test_push_stores_the_status_with_the_job(redis_driver: RedisDriver, clock: Clock) -> None:
    job = envelope(clock)
    await redis_driver.push(job, status=JobStatus.queued(job))
    assert await redis_driver.get_status("job-1") == JobStatus.queued(job)
    assert await redis_driver.redis.pttl(redis_driver.job_key("job-1")) == -1  # pyright: ignore[reportGeneralTypeIssues]


@pytest.mark.parametrize("corrupt", ["not json", json.dumps({"id": "job-1"}), json.dumps(["x"])])
async def test_a_corrupt_status_never_stops_a_park_or_a_requeue(
    redis_driver: RedisDriver, clock: Clock, corrupt: str
) -> None:
    job = envelope(clock)
    await redis_driver.push(job)
    await redis_driver.redis.hset(redis_driver.job_key("job-1"), "status", corrupt)  # pyright: ignore[reportGeneralTypeIssues]
    taken = await redis_driver.reserve(["default"], wait=0)
    assert taken is not None
    assert await redis_driver.park(taken, state="failed", error="RuntimeError") is True
    status = await redis_driver.get_status("job-1")  # a trusted park builds it again from the envelope
    assert status is not None and (status.state, status.error) == ("failed", "RuntimeError")
    await redis_driver.redis.hset(redis_driver.job_key("job-1"), "status", corrupt)  # pyright: ignore[reportGeneralTypeIssues]
    assert await redis_driver.requeue("job-1") is True
    again = await redis_driver.reserve(["default"], wait=0)
    assert again is not None and again.job_id == "job-1"


async def test_an_unreadable_entry_without_delivery_state_is_parked_on_its_first_take(
    redis_driver: RedisDriver, clock: Clock
) -> None:
    key = redis_driver.job_key("bare")
    await redis_driver.redis.hset(key, mapping={"envelope": "not json", "queue": "default"})  # pyright: ignore[reportGeneralTypeIssues]
    await redis_driver.redis.rpush(f"{REDIS_PREFIX}q:default", "bare")  # pyright: ignore[reportGeneralTypeIssues]
    assert await redis_driver.reserve(["default"], wait=0) is None
    [parked] = await redis_driver.parked()
    assert (parked.id, parked.error) == ("bare", "EnvelopeRejected")
    assert await in_flight(redis_driver) == []  # not left in flight until its deadline
    assert await redis_driver.parked_envelope("bare") is None  # parked, but no envelope to read
    assert await redis_driver.is_parked("bare") is True


async def _tamper_hash(queue: RedisDriver, job_id: str, **fields: str) -> None:
    await queue.redis.hset(queue.job_key(job_id), mapping=fields)  # pyright: ignore[reportGeneralTypeIssues]


@pytest.mark.parametrize(
    "delivery", ["not-a-number", "1.5", "-3", "9223372036854775807", "9223372036854775808", "1e400", "nan", ""]
)
async def test_a_corrupt_delivery_parks_that_job_and_never_stops_the_queue(
    redis_driver: RedisDriver, clock: Clock, delivery: str
) -> None:
    await redis_driver.push(envelope(clock, "bad"))
    await _tamper_hash(redis_driver, "bad", delivery=delivery)
    await redis_driver.push(envelope(clock, "good"))

    taken = await redis_driver.reserve(["default"], wait=0)  # does not raise
    assert taken is not None and taken.job_id == "good"
    [parked] = await redis_driver.parked()
    assert (parked.id, parked.state, parked.error) == ("bad", "failed", "EnvelopeRejected")
    assert await in_flight(redis_driver) == ["good"]
    assert await redis_driver.reserve(["default"], wait=0) is None


@pytest.mark.parametrize("delivery", ["100000000000000", "9007199254740990"])
async def test_a_large_delivery_counter_is_counted_up_in_plain_digits(
    redis_driver: RedisDriver, clock: Clock, delivery: str
) -> None:
    job = envelope(clock)
    await redis_driver.push(job)
    await _tamper_hash(redis_driver, "job-1", delivery=delivery)
    taken = await redis_driver.reserve(["default"], wait=0)
    assert taken is not None and taken.delivery > int(delivery) - 1000
    stored = await redis_driver.redis.hget(redis_driver.job_key("job-1"), "delivery")  # pyright: ignore[reportGeneralTypeIssues]
    assert stored == str(taken.delivery) and "e" not in stored
    assert await redis_driver.ack(taken) is True  # the fence still matches


async def test_a_corrupt_attempt_on_an_expired_job_never_stops_the_queue(
    redis_driver: RedisDriver, clock: Clock
) -> None:
    await redis_driver.push(envelope(clock, "bad"))
    assert await redis_driver.reserve(["default"], wait=0) is not None
    await _tamper_hash(redis_driver, "bad", attempt="oops")
    await redis_driver.push(envelope(clock, "good"))
    clock.advance(60 + MARGIN + 1)  # "bad" is delivered again
    first = await redis_driver.reserve(["default"], wait=0)  # does not raise
    assert first is not None and first.job_id == "good"
    assert await redis_driver.reserve(["default"], wait=0) is None  # "bad" is rejected, not raised on
    assert [p.id for p in await redis_driver.parked()] == ["bad"]


async def test_a_corrupt_parked_status_is_left_out_of_the_listing(redis_driver: RedisDriver, clock: Clock) -> None:
    for job_id in ("bad", "good"):
        await redis_driver.push(envelope(clock, job_id))
        taken = await redis_driver.reserve(["default"], wait=0)
        assert taken is not None
        assert await redis_driver.park(taken, state="failed", error="Boom") is True
        clock.advance(1)
    await _tamper_hash(redis_driver, "bad", parked="not a status")
    assert [status.id for status in await redis_driver.parked()] == ["good"]


async def test_a_negative_attempt_is_rejected_like_the_take_script_treats_it(
    redis_driver: RedisDriver, clock: Clock
) -> None:
    await redis_driver.push(envelope(clock, "bad"))
    await _tamper_hash(redis_driver, "bad", attempt="-3")
    await redis_driver.push(envelope(clock, "good"))
    taken = await redis_driver.reserve(["default"], wait=0)
    assert taken is not None and taken.job_id == "good"
    assert await redis_driver.reserve(["default"], wait=0) is None
    assert [(p.id, p.error) for p in await redis_driver.parked()] == [("bad", "EnvelopeRejected")]


async def test_stored_envelopes_skips_entries_that_are_not_envelopes(redis_driver: RedisDriver, clock: Clock) -> None:
    for job_id in ("bad", "other-id", "good"):
        await redis_driver.push(envelope(clock, job_id))
    await _tamper_hash(redis_driver, "bad", envelope="not json")
    await _tamper_hash(redis_driver, "other-id", envelope=envelope(clock, "someone-else").to_json())
    await redis_driver.push(envelope(clock, "delayed", delay=60))
    await _tamper_hash(redis_driver, "delayed", envelope="{}")
    assert [(stored.job_id, where) for stored, where in await redis_driver.stored_envelopes()] == [("good", "ready")]


async def test_stored_envelopes_lists_a_job_queued_twice_once(redis_driver: RedisDriver, clock: Clock) -> None:
    await redis_driver.push(envelope(clock))
    await redis_driver.redis.rpush(f"{REDIS_PREFIX}q:default", "job-1")  # pyright: ignore[reportGeneralTypeIssues]
    taken = await redis_driver.reserve(["default"], wait=0)
    assert taken is not None
    assert [(stored.job_id, where) for stored, where in await redis_driver.stored_envelopes()] == [
        ("job-1", "in_flight")
    ]


async def test_replace_envelope_rewrites_only_the_envelope(redis_driver: RedisDriver, clock: Clock) -> None:
    job = envelope(clock)
    await redis_driver.push(job, status=JobStatus.queued(job))
    taken = await redis_driver.reserve(["default"], wait=0)
    assert taken is not None and await redis_driver.retry(taken, delay=30) is True
    key = redis_driver.job_key("job-1")
    before: dict[str, str] = await redis_driver.redis.hgetall(key)  # pyright: ignore[reportGeneralTypeIssues]
    [(current, where)] = await redis_driver.stored_envelopes()
    assert where == "delayed"

    new = replace(current, inputs={"label": "resealed"}, signature="new-signature", attempt=5, not_before=0.0)
    assert await redis_driver.replace_envelope(current, new) is True
    after: dict[str, str] = await redis_driver.redis.hgetall(key)  # pyright: ignore[reportGeneralTypeIssues]
    assert {k: v for k, v in after.items() if k != "envelope"} == {k: v for k, v in before.items() if k != "envelope"}
    # The JSON keeps the delivery state it was pushed with: the hash's fields stay the ones that count.
    pushed = Envelope.from_json(before["envelope"])
    kept = replace(new, attempt=pushed.attempt, not_before=pushed.not_before, delivery=pushed.delivery)
    assert after["envelope"] == kept.to_json()
    assert await redis_driver.redis.zscore(f"{REDIS_PREFIX}delayed", "job-1") == clock() + 30  # pyright: ignore[reportGeneralTypeIssues]
    assert await redis_driver.redis.pttl(key) == -1  # pyright: ignore[reportGeneralTypeIssues]


async def test_parked_envelope_of_a_corrupt_entry_is_none(redis_driver: RedisDriver, clock: Clock) -> None:
    for job_id in ("bad-envelope", "bad-status"):
        await redis_driver.push(envelope(clock, job_id))
        taken = await redis_driver.reserve(["default"], wait=0)
        assert taken is not None and await redis_driver.park(taken, state="failed", error="Boom") is True
    await _tamper_hash(redis_driver, "bad-envelope", envelope="not json")
    await _tamper_hash(redis_driver, "bad-status", parked="not a status")
    assert await redis_driver.parked_envelope("bad-envelope") is None
    assert await redis_driver.parked_envelope("bad-status") is None


@pytest.mark.parametrize("move", ["take", "requeue", "retry"])
async def test_stored_envelopes_never_misses_a_job_moving_as_it_lists(
    redis_driver: RedisDriver, clock: Clock, monkeypatch: pytest.MonkeyPatch, move: str
) -> None:
    """A job moves just as the listing's script is called: taken from its queue; or requeued, or
    retried at once, into a queue list Redis had deleted when it emptied. It is listed where it went."""
    await redis_driver.push(envelope(clock))
    if move != "take":
        taken = await redis_driver.reserve(["default"], wait=0)
        assert taken is not None
        if move == "requeue":
            assert await redis_driver.park(taken, state="failed", error="Boom") is True
        held = taken
    queue_list = f"{REDIS_PREFIX}q:default"
    exists_at_call: list[int] = []
    snapshot = redis_driver._snapshot  # pyright: ignore[reportPrivateUsage]

    async def move_then_snapshot(*args: Any, **kwargs: Any) -> Any:
        exists_at_call.append(await redis_driver.redis.exists(queue_list))
        if move == "take":
            assert await redis_driver.reserve(["default"], wait=0) is not None
        elif move == "requeue":
            assert await redis_driver.requeue("job-1") is True
        else:
            assert await redis_driver.retry(held, delay=0) is True
        return await snapshot(*args, **kwargs)

    monkeypatch.setattr(redis_driver, "_snapshot", move_then_snapshot)
    found = [(stored.job_id, where) for stored, where in await redis_driver.stored_envelopes()]
    assert exists_at_call == [1 if move == "take" else 0]  # emptied, so deleted, before the moves below
    assert found == [("job-1", "in_flight" if move == "take" else "ready")]


async def test_stored_envelopes_reads_queues_under_a_prefix_with_glob_characters(redis_url: str, clock: Clock) -> None:
    driver = RedisDriver(redis_url, prefix=f"{REDIS_PREFIX}[x]*:", status_retention=RETENTION, clock=clock)
    try:
        await driver.push(envelope(clock))
        assert [(stored.job_id, where) for stored, where in await driver.stored_envelopes()] == [("job-1", "ready")]
    finally:
        await driver.close()


async def test_redis_driver_ping(redis_driver: RedisDriver) -> None:
    assert await redis_driver.ping() is None
