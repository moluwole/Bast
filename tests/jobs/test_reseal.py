"""`key_report` and `reseal_all`: what in the queue still needs an old APP_KEY, and moving every
waiting or parked job (and a queued mail's sealed message) to the current key, on both drivers."""

from collections.abc import AsyncIterator, Sequence
from dataclasses import replace
from typing import Any

import pytest

from bast.actors import ActorRef
from bast.jobs.drivers import QueueDriver, Stored
from bast.jobs.drivers.memory import MemoryDriver
from bast.jobs.envelope import Envelope, JobStatus, sign, signed_with_current, verify
from bast.jobs.reseal import KeyReport, ResealResult, key_report, reseal_all
from bast.keys import derived_key
from bast.mail.sealed import KEY_LABEL, mail_key_from, seal, unseal
from tests.conftest import REDIS_PREFIX
from tests.jobs.conftest import Clock
from tests.jobs.test_envelope_rotation import NEW, OLD, use_keys

UNKNOWN = "an-unknown-key-nobody-configured-at-least-32-bytes"
MAIL = {"to": ["someone@example.com"], "subject": "Reset", "text": "token 123"}


@pytest.fixture(params=["memory", "redis"])
async def queue(request: pytest.FixtureRequest, clock: Clock) -> AsyncIterator[QueueDriver]:
    if request.param == "memory":
        yield MemoryDriver(status_retention=3600, visibility_margin=30, clock=clock)
        return
    url: str = request.getfixturevalue("redis_url")
    from bast.jobs.drivers.redis import RedisDriver

    driver = RedisDriver(url, prefix=REDIS_PREFIX, status_retention=3600, visibility_margin=30, clock=clock)
    try:
        yield driver
    finally:
        await driver.close()


def job(clock: Clock, job_id: str, *, queue: str = "default", delay: float = 0, **fields: Any) -> Envelope:
    """A job signed with whatever APP_KEY is configured now."""
    base = Envelope(
        job_id=job_id, name="record_run", queue=queue, inputs={"label": job_id},
        actor=ActorRef(type="system", id="test", organization_id=None), organization_id=None, max_retries=3,
        timeout=60, enqueued_at=clock(), not_before=clock() + delay,
    )  # fmt: skip
    return sign(replace(base, **fields))


def mail_job(clock: Clock, job_id: str) -> Envelope:
    """A `mail.send` job, its message sealed and the envelope signed with the APP_KEY configured now."""
    return job(clock, job_id, queue="mail", name="mail.send", inputs={"message": seal(MAIL), "mailer": None})


async def seed(queue: QueueDriver, clock: Clock, prefix: str) -> None:
    """One job of each kind under the key configured now: ready, delayed, in flight and parked."""
    await queue.push(job(clock, f"{prefix}-ready"))
    await queue.push(job(clock, f"{prefix}-delayed", delay=600))
    await queue.push(job(clock, f"{prefix}-in-flight", queue=f"{prefix}-taking"))
    await queue.push(job(clock, f"{prefix}-parked", queue=f"{prefix}-parking"))
    assert await queue.reserve([f"{prefix}-taking"], wait=0) is not None
    to_park = await queue.reserve([f"{prefix}-parking"], wait=0)
    assert to_park is not None
    assert await queue.park(to_park, state="failed", error="RuntimeError") is True


async def seeded(queue: QueueDriver, clock: Clock) -> None:
    """The queue across a rotation: jobs under the unknown key, the old key, then the new one; now
    APP_KEY is NEW and OLD is its previous key, while UNKNOWN is configured nowhere."""
    use_keys(UNKNOWN)
    await seed(queue, clock, "unknown")
    use_keys(OLD)
    await seed(queue, clock, "old")
    use_keys(NEW)
    await seed(queue, clock, "new")
    use_keys(NEW, previous=OLD)


async def stored(queue: QueueDriver) -> dict[str, tuple[Envelope, Stored]]:
    return {envelope.job_id: (envelope, where) for envelope, where in await queue.stored_envelopes()}


# --- key_report ------------------------------------------------------------------------------------


async def test_report_counts_jobs_by_the_key_that_signed_them(queue: QueueDriver, clock: Clock) -> None:
    await seeded(queue, clock)
    report = await key_report(queue)
    assert report == KeyReport(staged=False, previous=1, current=4, old_key_only=3, unverifiable=4, in_flight_old=1)


async def test_report_counts_staged_and_previous_keys_not_their_values(queue: QueueDriver) -> None:
    use_keys(NEW, next_key="a-staged-key-for-the-report-at-least-32-bytes", previous=f"{OLD}, {UNKNOWN},")
    report = await key_report(queue)
    assert (report.staged, report.previous) == (True, 2)
    assert OLD not in repr(report) and NEW not in repr(report)


async def test_report_counts_a_mail_whose_message_is_still_sealed_with_the_old_key(
    queue: QueueDriver, clock: Clock
) -> None:
    use_keys(OLD)
    message = seal(MAIL)
    use_keys(NEW, previous=OLD)
    # The envelope is current (the runner re-signed it on a retry) but the message is not.
    await queue.push(job(clock, "mail-1", queue="mail", name="mail.send", inputs={"message": message, "mailer": None}))
    report = await key_report(queue)
    assert (report.current, report.old_key_only) == (0, 1)


# --- reseal_all ------------------------------------------------------------------------------------


async def test_reseal_moves_previous_key_jobs_to_the_current_key(queue: QueueDriver, clock: Clock) -> None:
    await seeded(queue, clock)
    before = await stored(queue)

    result = await reseal_all(queue)

    assert result == ResealResult(resealed=3, skipped=0, unverifiable=4)
    after = await stored(queue)
    for job_id in ("old-ready", "old-delayed", "old-parked"):
        envelope, where = after[job_id]
        assert signed_with_current(envelope), job_id
        assert where == before[job_id][1]  # still where it was: ready, delayed or parked
        assert (envelope.attempt, envelope.not_before, envelope.delivery) == (
            before[job_id][0].attempt, before[job_id][0].not_before, before[job_id][0].delivery,
        )  # fmt: skip
    assert after["old-in-flight"] == before["old-in-flight"]  # the runner re-signs it, not reseal
    for job_id in ("unknown-ready", "unknown-delayed", "unknown-in-flight", "unknown-parked"):
        assert after[job_id] == before[job_id]  # refused ones are left for review
        assert not verify(after[job_id][0])
    for job_id in ("new-ready", "new-delayed", "new-in-flight", "new-parked"):
        assert after[job_id] == before[job_id]
    assert await queue.parked() != []  # a parked job stays parked
    assert {status.id for status in await queue.parked()} == {"unknown-parked", "old-parked", "new-parked"}


async def test_reseal_is_idempotent(queue: QueueDriver, clock: Clock) -> None:
    await seeded(queue, clock)
    await reseal_all(queue)
    assert await reseal_all(queue) == ResealResult(resealed=0, skipped=0, unverifiable=4)
    report = await key_report(queue)
    assert (report.old_key_only, report.in_flight_old) == (0, 1)


async def test_resealed_mail_opens_with_the_current_key_only(queue: QueueDriver, clock: Clock) -> None:
    use_keys(OLD)
    await queue.push(mail_job(clock, "mail-1"))
    use_keys(NEW, previous=OLD)

    assert await reseal_all(queue) == ResealResult(resealed=1, skipped=0, unverifiable=0)

    [(envelope, where)] = await queue.stored_envelopes()
    assert where == "ready" and signed_with_current(envelope)
    message = envelope.inputs["message"]
    current = derived_key(KEY_LABEL)
    assert current is not None
    assert unseal(message, keys=[current]) == MAIL
    with pytest.raises(ValueError):
        unseal(message, keys=[mail_key_from(OLD)])
    assert envelope.inputs["mailer"] is None


async def test_reseal_moves_a_current_envelope_whose_mail_is_sealed_with_the_old_key(
    queue: QueueDriver, clock: Clock
) -> None:
    use_keys(OLD)
    message = seal(MAIL)
    use_keys(NEW, previous=OLD)
    await queue.push(job(clock, "mail-1", queue="mail", name="mail.send", inputs={"message": message, "mailer": None}))

    assert await reseal_all(queue) == ResealResult(resealed=1, skipped=0, unverifiable=0)

    [(envelope, _)] = await queue.stored_envelopes()
    current = derived_key(KEY_LABEL)
    assert current is not None and unseal(envelope.inputs["message"], keys=[current]) == MAIL
    assert (await key_report(queue)).old_key_only == 0


async def test_reseal_skips_a_mail_whose_message_opens_with_no_key(queue: QueueDriver, clock: Clock) -> None:
    use_keys(UNKNOWN)
    message = seal(MAIL)
    use_keys(OLD)
    broken = job(clock, "mail-1", queue="mail", name="mail.send", inputs={"message": message, "mailer": None})
    await queue.push(broken)
    use_keys(NEW, previous=OLD)

    assert await reseal_all(queue) == ResealResult(resealed=0, skipped=1, unverifiable=0)
    [(envelope, _)] = await queue.stored_envelopes()
    assert envelope.signature == broken.signature  # untouched


class TakesFirst:
    """A queue on which a worker takes the job just before reseal writes it back."""

    def __init__(self, inner: QueueDriver) -> None:
        self.inner = inner

    async def stored_envelopes(self) -> list[tuple[Envelope, Stored]]:
        return await self.inner.stored_envelopes()

    async def replace_envelope(self, current: Envelope, new: Envelope) -> bool:
        taken = await self.inner.reserve([current.queue], wait=0)
        assert taken is not None and taken.job_id == current.job_id
        return await self.inner.replace_envelope(current, new)

    async def reserve(self, queues: Sequence[str], *, wait: float) -> Envelope | None:
        return await self.inner.reserve(queues, wait=wait)


async def test_reseal_skips_a_job_taken_meanwhile(queue: QueueDriver, clock: Clock) -> None:
    use_keys(OLD)
    original = job(clock, "job-1")
    await queue.push(original, status=JobStatus.queued(original))
    use_keys(NEW, previous=OLD)

    result = await reseal_all(TakesFirst(queue))  # pyright: ignore[reportArgumentType]

    assert result == ResealResult(resealed=0, skipped=1, unverifiable=0)
    [(envelope, where)] = await queue.stored_envelopes()
    assert where == "in_flight" and envelope.signature == original.signature


async def test_nothing_to_do_on_an_empty_queue(queue: QueueDriver) -> None:
    use_keys(NEW, previous=OLD)
    assert await reseal_all(queue) == ResealResult(resealed=0, skipped=0, unverifiable=0)
    assert await key_report(queue) == KeyReport(
        staged=False, previous=1, current=0, old_key_only=0, unverifiable=0, in_flight_old=0
    )
