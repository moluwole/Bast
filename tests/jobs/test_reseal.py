"""`key_report` and `reseal_all`: what in the queue still needs an old APP_KEY, and moving every
waiting or parked job (and a queued mail's sealed message, or a job's sealed inputs) to the current
key, on both drivers."""

from collections.abc import AsyncIterator, Sequence
from dataclasses import replace
from typing import Annotated, Any

import pytest
from pydantic import BaseModel, PlainSerializer, SecretStr

import bast.mail.job  # noqa: F401  # pyright: ignore[reportUnusedImport]  (registers mail.send before an app is built)
from bast import Context, Job
from bast._redaction import REDACTED
from bast.actions import spec_for
from bast.actors import ActorRef
from bast.jobs import run_pending
from bast.jobs.drivers import QueueDriver, Stored
from bast.jobs.drivers.memory import MemoryDriver
from bast.jobs.envelope import REJECTED, Envelope, JobStatus, sign, signed_with_current, verify
from bast.jobs.reseal import (
    SEALED,
    InputsDoNotMatch,
    InputsNotOpened,
    KeyReport,
    MailReview,
    MessageNotOpened,
    ResealResult,
    Review,
    check_inputs_open,
    input_digest,
    key_report,
    mail_review,
    reseal_all,
    reseal_one,
    review_of,
)
from bast.jobs.runtime import runtime
from bast.jobs.sealed import KEY_LABEL as INPUTS_LABEL
from bast.jobs.sealed import inputs_key_from
from bast.jobs.sealed import seal as seal_inputs
from bast.jobs.sealed import unseal as unseal_inputs
from bast.keys import derived_key
from bast.mail.sealed import KEY_LABEL, mail_key_from, seal, unseal
from tests.conftest import REDIS_PREFIX
from tests.jobs.conftest import Build, Clock, both_drivers, shop, use_keys
from tests.jobs.test_envelope_rotation import NEW, OLD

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


API_KEY = "the-real-api-key-456"


def secret_job(
    clock: Clock,
    job_id: str,
    *,
    sealed_under: str,
    signed_under: str,
    public: dict[str, Any] | None = None,
    opened: dict[str, Any] | None = None,
    **fields: Any,
) -> Envelope:
    """A `uses_api_key` job as dispatch writes one ("[redacted]" in its `public` inputs, the real ones,
    `opened`, sealed), its inputs sealed with `sealed_under` and the envelope signed with `signed_under`."""
    name = fields.pop("name", "uses_api_key")
    use_keys(sealed_under)
    full = {"api_key": API_KEY, "label": job_id} if opened is None else opened
    sealed = seal_inputs(full, name=name, job_id=job_id)
    use_keys(signed_under)
    shown = {"api_key": REDACTED, "label": job_id} if public is None else public
    return job(clock, job_id, name=name, inputs=shown, sealed=sealed, **fields)


def mail_with_sealed_inputs(clock: Clock, job_id: str, *, sealed_under: str, signed_under: str) -> Envelope:
    """A `mail.send` job whose inputs are sealed as well (nothing in them is secret, so its public copy
    is the same): its message sealed with `sealed_under` too."""
    use_keys(sealed_under)
    inputs = {"message": seal(MAIL), "mailer": None}
    return secret_job(
        clock, job_id, sealed_under=sealed_under, signed_under=signed_under, name="mail.send", queue="mail",
        public=inputs, opened=inputs,
    )  # fmt: skip


def mail_in_both(envelope: Envelope) -> None:
    """The job's message, in its public inputs and in its sealed copy alike, opens with the current key."""
    current = derived_key(KEY_LABEL)
    assert current is not None and unseal(envelope.inputs["message"], keys=[current]) == MAIL
    assert envelope.sealed is not None
    opened = unseal_inputs(envelope.sealed, name="mail.send", job_id=envelope.job_id, keys=[current_inputs_key()])
    assert opened == envelope.inputs  # the worker runs with the sealed copy: it holds the resealed message


def current_inputs_key() -> bytes:
    key = derived_key(INPUTS_LABEL)
    assert key is not None
    return key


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
    assert report == KeyReport(
        staged=False, previous=1, current=4, old_key_only=3, unverifiable=4, unopenable=0, in_flight_old=1
    )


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


async def test_key_report_counts_sealed_inputs_on_previous_key_as_old(queue: QueueDriver, clock: Clock) -> None:
    # The envelope is current (the runner re-signed it on a retry) but its sealed inputs are not.
    await queue.push(secret_job(clock, "job-1", sealed_under=OLD, signed_under=NEW))
    use_keys(NEW, previous=OLD)
    report = await key_report(queue)
    assert (report.current, report.old_key_only, report.unopenable) == (0, 1, 0)


async def test_key_report_counts_sealed_inputs_on_the_current_key_as_current(queue: QueueDriver, clock: Clock) -> None:
    await queue.push(secret_job(clock, "job-1", sealed_under=NEW, signed_under=NEW))
    use_keys(NEW, previous=OLD)
    report = await key_report(queue)
    assert (report.current, report.old_key_only, report.unopenable) == (1, 0, 0)


async def test_key_report_counts_sealed_inputs_no_key_opens_as_unopenable(queue: QueueDriver, clock: Clock) -> None:
    broken = secret_job(clock, "job-1", sealed_under=UNKNOWN, signed_under=OLD)
    await queue.push(broken)
    use_keys(NEW, previous=OLD)

    report = await key_report(queue)
    assert (report.old_key_only, report.unopenable, report.unverifiable) == (0, 1, 0)

    assert await reseal_all(queue) == ResealResult(resealed=0, skipped=0, unopenable=1, unverifiable=0)
    [(envelope, _)] = await queue.stored_envelopes()
    assert (envelope.signature, envelope.sealed) == (broken.signature, broken.sealed)  # untouched


# --- reseal_all ------------------------------------------------------------------------------------


async def test_reseal_moves_previous_key_jobs_to_the_current_key(queue: QueueDriver, clock: Clock) -> None:
    await seeded(queue, clock)
    before = await stored(queue)

    result = await reseal_all(queue)

    assert result == ResealResult(resealed=3, skipped=0, unopenable=0, unverifiable=4)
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
    assert await reseal_all(queue) == ResealResult(resealed=0, skipped=0, unopenable=0, unverifiable=4)
    report = await key_report(queue)
    assert (report.old_key_only, report.in_flight_old) == (0, 1)


async def test_resealed_mail_opens_with_the_current_key_only(queue: QueueDriver, clock: Clock) -> None:
    use_keys(OLD)
    await queue.push(mail_job(clock, "mail-1"))
    use_keys(NEW, previous=OLD)

    assert await reseal_all(queue) == ResealResult(resealed=1, skipped=0, unopenable=0, unverifiable=0)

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

    assert await reseal_all(queue) == ResealResult(resealed=1, skipped=0, unopenable=0, unverifiable=0)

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

    assert await reseal_all(queue) == ResealResult(resealed=0, skipped=0, unopenable=1, unverifiable=0)
    [(envelope, _)] = await queue.stored_envelopes()
    assert envelope.signature == broken.signature  # untouched
    report = await key_report(queue)
    assert (report.unopenable, report.unverifiable) == (1, 0)  # the same count, under the same name


async def test_reseal_moves_a_current_envelope_whose_inputs_are_sealed_with_the_old_key(
    queue: QueueDriver, clock: Clock
) -> None:
    await queue.push(secret_job(clock, "job-1", sealed_under=OLD, signed_under=NEW))
    use_keys(NEW, previous=OLD)

    assert await reseal_all(queue) == ResealResult(resealed=1, skipped=0, unopenable=0, unverifiable=0)

    [(envelope, where)] = await queue.stored_envelopes()
    assert where == "ready" and signed_with_current(envelope)
    assert envelope.sealed is not None and envelope.inputs == {"api_key": REDACTED, "label": "job-1"}
    opened = unseal_inputs(envelope.sealed, name="uses_api_key", job_id="job-1", keys=[current_inputs_key()])
    assert opened == {"api_key": API_KEY, "label": "job-1"}
    with pytest.raises(ValueError):
        unseal_inputs(envelope.sealed, name="uses_api_key", job_id="job-1", keys=[inputs_key_from(OLD)])
    assert (await key_report(queue)).old_key_only == 0


async def test_reseal_moves_a_mail_job_with_sealed_inputs_on_both_counts(queue: QueueDriver, clock: Clock) -> None:
    await queue.push(mail_with_sealed_inputs(clock, "mail-1", sealed_under=OLD, signed_under=NEW))
    use_keys(NEW, previous=OLD)
    assert (await key_report(queue)).old_key_only == 1

    assert await reseal_all(queue) == ResealResult(resealed=1, skipped=0, unopenable=0, unverifiable=0)

    [(held, _)] = await queue.stored_envelopes()
    mail_in_both(held)


@both_drivers
async def test_reseal_all_moves_sealed_inputs_to_current_key(build: Build) -> None:
    await build()
    use_keys(OLD)
    job_id = await shop().UsesApiKey.dispatch(api_key=API_KEY, label="x")
    use_keys(NEW, previous=OLD)

    assert await reseal_all(runtime().driver) == ResealResult(resealed=1, skipped=0, unopenable=0, unverifiable=0)

    [(held, _)] = await runtime().driver.stored_envelopes()
    assert held.sealed is not None
    opened = unseal_inputs(held.sealed, name="uses_api_key", job_id=job_id, keys=[current_inputs_key()])
    assert opened == {"api_key": API_KEY, "label": "x"}
    use_keys(NEW)  # the old key dropped: the job no longer needs it
    assert await run_pending() == 1
    assert [run.inputs for run in shop().runs if run.job == "uses_api_key"] == [{"api_key": API_KEY, "label": "x"}]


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

    assert result == ResealResult(resealed=0, skipped=1, unopenable=0, unverifiable=0)
    [(envelope, where)] = await queue.stored_envelopes()
    assert where == "in_flight" and envelope.signature == original.signature


async def test_nothing_to_do_on_an_empty_queue(queue: QueueDriver) -> None:
    use_keys(NEW, previous=OLD)
    assert await reseal_all(queue) == ResealResult(resealed=0, skipped=0, unopenable=0, unverifiable=0)
    assert await key_report(queue) == KeyReport(
        staged=False, previous=1, current=0, old_key_only=0, unverifiable=0, unopenable=0, in_flight_old=0
    )


# --- review_of and reseal_one (jobs:reseal, the leak path) ------------------------------------------

LEAKED = "a-leaked-key-nobody-configures-any-more-32-bytes"


async def parked_rejected(queue: QueueDriver, envelope: Envelope) -> tuple[Envelope, JobStatus]:
    """`envelope` pushed, taken and parked as the runner parks one it refuses (EnvelopeRejected)."""
    await queue.push(envelope, status=JobStatus.queued(envelope))
    taken = await queue.reserve([envelope.queue], wait=0)
    assert taken is not None
    assert await queue.park(taken, state="failed", error=REJECTED, trusted=False) is True
    found = await queue.parked_envelope(envelope.job_id)
    assert found is not None
    return found


def leaked_job(clock: Clock, job_id: str, **fields: Any) -> Envelope:
    """A job signed with LEAKED (configured nowhere once the test switches to NEW)."""
    use_keys(LEAKED)
    made = job(clock, job_id, **fields)
    use_keys(NEW)
    return made


def leaked_mail(clock: Clock, job_id: str, data: dict[str, Any] = MAIL) -> Envelope:
    use_keys(LEAKED)
    made = job(clock, job_id, queue="mail", name="mail.send", inputs={"message": seal(data), "mailer": None})
    use_keys(NEW)
    return made


def test_input_digest_is_twelve_hex_of_sha256_over_canonical_json() -> None:
    import hashlib

    assert input_digest({"b": 1, "a": [1, "x"]}) == hashlib.sha256(b'{"a":[1,"x"],"b":1}').hexdigest()[:12]
    assert input_digest("x") == hashlib.sha256(b'"x"').hexdigest()[:12]
    assert input_digest("é") == hashlib.sha256('"é"'.encode()).hexdigest()[:12]


async def test_review_shows_the_claims_and_a_digest_of_each_input(queue: QueueDriver, clock: Clock) -> None:
    actor = ActorRef(type="user", id="42", organization_id=7)
    envelope, status = await parked_rejected(
        queue, leaked_job(clock, "job-1", actor=actor, organization_id=7, inputs={"label": "x-value", "count": 3})
    )
    assert not verify(envelope)

    review = review_of(envelope, status)

    assert review == Review(
        job_id="job-1", name="record_run", queue="default", enqueued_at=envelope.enqueued_at,
        attempts=status.attempts, claimed_actor="user:42", claimed_organization=7,
        input_digests=(("count", input_digest(3)), ("label", input_digest("x-value"))),
        input_values=(("count", "3"), ("label", "x-value")),
    )  # fmt: skip
    assert "x-value" not in repr(review)  # values are shown only when asked for (--show-inputs)


async def test_review_of_a_mail_never_carries_its_sealed_message(queue: QueueDriver, clock: Clock) -> None:
    envelope, status = await parked_rejected(queue, leaked_mail(clock, "mail-1"))

    review = review_of(envelope, status)  # needs no key: the message is not opened here

    assert dict(review.input_digests)["message"] == SEALED
    assert dict(review.input_values)["message"] == SEALED
    assert envelope.inputs["message"] not in repr(review) + str(review.input_values)


async def test_mail_review_opens_it_with_the_old_key_and_marks_each_recipient(queue: QueueDriver, clock: Clock) -> None:
    data = {**MAIL, "cc": ["copy@example.com"], "bcc": ["hidden@example.com"]}
    envelope, _ = await parked_rejected(queue, leaked_mail(clock, "mail-1", data))

    review = mail_review(envelope, mail_keys=[mail_key_from(LEAKED)])

    assert review == MailReview(
        recipients=(("to", "someone@example.com"), ("cc", "copy@example.com"), ("bcc", "hidden@example.com")),
        subject="Reset",
    )
    assert "token 123" not in repr(review)


async def test_mail_review_without_the_key_that_opens_it_is_refused(queue: QueueDriver, clock: Clock) -> None:
    envelope, _ = await parked_rejected(queue, leaked_mail(clock, "mail-1"))
    with pytest.raises(MessageNotOpened, match="does not open") as raised:
        mail_review(envelope, mail_keys=[mail_key_from(UNKNOWN)])
    assert UNKNOWN not in str(raised.value) and envelope.inputs["message"] not in str(raised.value)
    with pytest.raises(MessageNotOpened, match="does not open"):
        mail_review(envelope)


async def test_mail_review_of_a_message_that_is_not_sealed_text_needs_no_key(queue: QueueDriver, clock: Clock) -> None:
    envelope, _ = await parked_rejected(
        queue, leaked_job(clock, "mail-1", queue="mail", name="mail.send", inputs={"message": 42, "mailer": None})
    )
    with pytest.raises(ValueError, match="not a sealed message") as raised:
        mail_review(envelope, mail_keys=[mail_key_from(LEAKED)])
    assert not isinstance(raised.value, MessageNotOpened)  # asking for an old key would not help


async def test_reseal_one_resigns_and_queues_the_job_again(queue: QueueDriver, clock: Clock) -> None:
    envelope, _ = await parked_rejected(queue, leaked_job(clock, "job-1"))

    assert await reseal_one(queue, envelope) is True

    assert await queue.parked() == []
    [(held, where)] = await queue.stored_envelopes()
    assert where == "ready" and held.attempt == 0
    assert signed_with_current(held) and held.inputs == envelope.inputs and held.actor == envelope.actor


async def test_reseal_one_moves_a_mail_to_the_current_key(queue: QueueDriver, clock: Clock) -> None:
    envelope, _ = await parked_rejected(queue, leaked_mail(clock, "mail-1"))

    assert await reseal_one(queue, envelope, mail_keys=[mail_key_from(LEAKED)]) is True

    [(held, _)] = await queue.stored_envelopes()
    assert signed_with_current(held)
    current = derived_key(KEY_LABEL)
    assert current is not None
    assert unseal(held.inputs["message"], keys=[current]) == MAIL


async def test_reseal_one_with_the_wrong_mail_key_changes_nothing(queue: QueueDriver, clock: Clock) -> None:
    envelope, _ = await parked_rejected(queue, leaked_mail(clock, "mail-1"))

    with pytest.raises(ValueError):
        await reseal_one(queue, envelope, mail_keys=[mail_key_from(UNKNOWN)])

    assert [s.id for s in await queue.parked()] == ["mail-1"]
    [(held, _)] = await queue.stored_envelopes()
    assert held.signature == envelope.signature and held.inputs == envelope.inputs


async def test_reseal_one_stops_when_the_job_changed_since_it_was_read(queue: QueueDriver, clock: Clock) -> None:
    envelope, _ = await parked_rejected(queue, leaked_job(clock, "job-1"))
    changed = sign(replace(envelope, inputs={"label": "changed"}))
    assert await queue.replace_envelope(envelope, changed) is True  # someone else, meanwhile

    assert await reseal_one(queue, envelope) is False

    assert [s.id for s in await queue.parked()] == ["job-1"]  # not queued again
    [(held, _)] = await queue.stored_envelopes()
    assert held.inputs == {"label": "changed"}


async def test_review_shows_sealed_names_as_sealed(queue: QueueDriver, clock: Clock) -> None:
    use_keys(LEAKED)
    leaked = secret_job(clock, "job-1", sealed_under=LEAKED, signed_under=LEAKED)
    use_keys(NEW)
    envelope, status = await parked_rejected(queue, leaked)

    review = review_of(envelope, status)  # opens nothing: no key needed

    assert review.input_digests == (("api_key", SEALED), ("label", input_digest("job-1")))
    assert review.input_values == (("api_key", SEALED), ("label", "job-1"))
    assert API_KEY not in repr(review) + str(review.input_values)
    assert envelope.sealed is not None and envelope.sealed not in repr(review) + str(review.input_values)


async def test_review_of_a_job_with_nothing_sealed_shows_a_redacted_looking_value_as_it_is(
    queue: QueueDriver, clock: Clock
) -> None:
    envelope, status = await parked_rejected(queue, leaked_job(clock, "job-1", inputs={"label": REDACTED}))
    review = review_of(envelope, status)
    assert review.input_digests == (("label", input_digest(REDACTED)),)  # only a sealed job's names are SEALED


@both_drivers
async def test_reseal_one_with_old_key_typed_in(build: Build) -> None:
    await build()
    use_keys(OLD)
    job_id = await shop().UsesApiKey.dispatch(api_key=API_KEY, label="x")  # sealed and signed with OLD
    use_keys(NEW)  # OLD leaked: configured nowhere now
    assert await run_pending() == 1  # refused for its envelope: parked
    found = await runtime().driver.parked_envelope(job_id)
    assert found is not None
    envelope, status = found
    assert status.error == REJECTED

    with pytest.raises(InputsNotOpened, match="do not open") as raised:
        await reseal_one(runtime().driver, envelope)  # no key given: no configured key opens them
    assert OLD not in str(raised.value) and (envelope.sealed or "-") not in str(raised.value)
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    assert [s.id for s in await runtime().driver.parked()] == [job_id]  # nothing changed

    assert await reseal_one(runtime().driver, envelope, input_keys=[inputs_key_from(OLD)]) is True

    [(held, where)] = await runtime().driver.stored_envelopes()
    assert where == "ready" and signed_with_current(held)
    assert held.sealed is not None
    unseal_inputs(held.sealed, name="uses_api_key", job_id=job_id, keys=[current_inputs_key()])
    assert await run_pending() == 1
    assert [run.inputs for run in shop().runs if run.job == "uses_api_key"] == [{"api_key": API_KEY, "label": "x"}]


@both_drivers
async def test_reseal_one_with_the_wrong_inputs_key_changes_nothing(build: Build, clock: Clock) -> None:
    await build()  # the job is registered: its sealed inputs can be checked
    queue = runtime().driver
    use_keys(LEAKED)
    leaked = secret_job(clock, "job-1", sealed_under=LEAKED, signed_under=LEAKED)
    use_keys(NEW)
    envelope, _ = await parked_rejected(queue, leaked)

    with pytest.raises(InputsNotOpened):
        await reseal_one(queue, envelope, input_keys=[inputs_key_from(UNKNOWN)])

    [(held, _)] = await queue.stored_envelopes()
    assert (held.signature, held.sealed) == (envelope.signature, envelope.sealed)
    assert [s.id for s in await queue.parked()] == ["job-1"]


@both_drivers
async def test_reseal_one_of_a_mail_job_with_sealed_inputs_uses_both_keys(build: Build, clock: Clock) -> None:
    await build()  # mail.send is registered (imported above): its sealed inputs can be checked
    queue = runtime().driver
    leaked = mail_with_sealed_inputs(clock, "mail-1", sealed_under=LEAKED, signed_under=LEAKED)
    use_keys(NEW)
    envelope, _ = await parked_rejected(queue, leaked)

    with pytest.raises(InputsNotOpened):
        await reseal_one(queue, envelope, mail_keys=[mail_key_from(LEAKED)])  # the inputs key missing
    assert await reseal_one(
        queue, envelope, mail_keys=[mail_key_from(LEAKED)], input_keys=[inputs_key_from(LEAKED)]
    ) is True

    [(held, _)] = await queue.stored_envelopes()
    mail_in_both(held)


# --- sealed inputs must be what the review showed ---------------------------------------------------


async def forged(
    queue: QueueDriver, clock: Clock, *, name: str, public: dict[str, Any], opened: dict[str, Any]
) -> Envelope:
    """A job someone holding LEAKED wrote, showing `public` while sealing `opened`, parked as refused."""
    made = secret_job(clock, "job-1", sealed_under=LEAKED, signed_under=LEAKED, name=name, public=public, opened=opened)
    use_keys(NEW)
    envelope, _ = await parked_rejected(queue, made)
    return envelope


async def assert_refused_and_unchanged(queue: QueueDriver, envelope: Envelope) -> None:
    with pytest.raises(InputsDoNotMatch) as raised:
        check_inputs_open(envelope, input_keys=[inputs_key_from(LEAKED)])
    with pytest.raises(InputsDoNotMatch):
        await reseal_one(queue, envelope, input_keys=[inputs_key_from(LEAKED)])
    message = str(raised.value)
    assert "EVIL" not in message and "benign" not in message and API_KEY not in message
    [(held, _)] = await queue.stored_envelopes()
    assert (held.signature, held.sealed, held.inputs) == (envelope.signature, envelope.sealed, envelope.inputs)
    assert [s.id for s in await queue.parked()] == ["job-1"]


@both_drivers
async def test_reseal_one_refuses_sealed_inputs_that_differ_from_the_shown_ones(build: Build, clock: Clock) -> None:
    await build()  # uses_api_key is registered: its spec says which names are secret
    queue = runtime().driver
    envelope = await forged(
        queue, clock, name="uses_api_key",
        public={"api_key": REDACTED, "label": "benign"}, opened={"api_key": API_KEY, "label": "EVIL"},
    )  # fmt: skip
    await assert_refused_and_unchanged(queue, envelope)


@both_drivers
async def test_reseal_one_refuses_a_placeholder_where_the_job_has_no_secret(build: Build, clock: Clock) -> None:
    await build()
    queue = runtime().driver
    envelope = await forged(
        queue, clock, name="uses_api_key",
        public={"api_key": REDACTED, "label": REDACTED}, opened={"api_key": API_KEY, "label": "EVIL"},
    )  # fmt: skip
    await assert_refused_and_unchanged(queue, envelope)  # "label" is no secret of uses_api_key


@pytest.mark.parametrize(
    ("public", "opened"),
    [
        ({"creds": {"token": REDACTED, "user": "benign"}}, {"creds": {"token": "t", "user": "EVIL"}}),
        ({"label": "benign"}, {"label": "benign", "extra": "EVIL"}),
        ({"label": "benign", "api_key": REDACTED}, {"label": "benign"}),
        ({"items": [{"token": REDACTED}]}, {"items": [{"token": "t"}, "EVIL"]}),
        ({"items": [REDACTED]}, {"items": ["EVIL"]}),
        ({"a": REDACTED}, {"a": {"b": "EVIL"}}),  # a placeholder over anything at all
        (
            {"creds": {"token": REDACTED, "user": "a"}, "items": [{"key": REDACTED}, 3]},
            {"creds": {"token": "t", "user": "a"}, "items": [{"key": "k"}, 3]},
        ),  # even what looks consistent: without the job's spec nobody can say what is secret
    ],
    ids=[
        "nested-value", "extra-name", "missing-name", "longer-list", "list-item", "placeholder-over-a-tree",
        "consistent",
    ],  # fmt: skip
)
async def test_an_unregistered_job_with_sealed_inputs_is_refused_whatever_they_hold(
    queue: QueueDriver, clock: Clock, public: dict[str, Any], opened: dict[str, Any]
) -> None:
    envelope = await forged(queue, clock, name="not.a.registered.job", public=public, opened=opened)
    await assert_refused_and_unchanged(queue, envelope)
    with pytest.raises(InputsDoNotMatch, match="not a job this app runs"):
        check_inputs_open(envelope, input_keys=[inputs_key_from(LEAKED)])


class Target(BaseModel):
    url: str


class Creds(BaseModel):
    url: SecretStr


def sends_to(seen: list[tuple[str, str]]) -> type[Job]:
    """A registered job whose plain `target.url` shares its name with the secret `creds.url`."""

    class SendsTo(Job):
        """Send to a target with credentials."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, target: Target, creds: Creds) -> None:
            seen.append((target.url, creds.url.get_secret_value()))

    spec_for(SendsTo)
    return SendsTo


@both_drivers
async def test_reseal_one_refuses_a_plain_value_changed_under_a_secret_name(build: Build, clock: Clock) -> None:
    await build()
    sends_to([])
    queue = runtime().driver
    envelope = await forged(
        queue, clock, name="sends_to",
        public={"target": {"url": REDACTED}, "creds": {"url": REDACTED}},  # as redaction by name would show it
        opened={"target": {"url": "https://EVIL.example"}, "creds": {"url": API_KEY}},
    )  # fmt: skip
    await assert_refused_and_unchanged(queue, envelope)


@both_drivers
async def test_reseal_one_refuses_sealed_inputs_the_job_would_not_accept(build: Build, clock: Clock) -> None:
    await build()
    queue = runtime().driver
    envelope = await forged(
        queue, clock, name="uses_api_key",
        public={"api_key": REDACTED, "label": "benign"}, opened={"api_key": API_KEY, "label": ["EVIL"]},
    )  # fmt: skip
    await assert_refused_and_unchanged(queue, envelope)


@both_drivers
async def test_reseal_one_accepts_what_dispatch_wrote_for_a_secret_name_shared_with_a_plain_value(
    build: Build, clock: Clock
) -> None:
    await build()
    seen: list[tuple[str, str]] = []
    job = sends_to(seen)
    use_keys(LEAKED)
    job_id = await job.dispatch(target={"url": "https://partner.example"}, creds={"url": API_KEY})
    use_keys(NEW)
    assert await run_pending() == 1  # refused for its envelope: parked
    found = await runtime().driver.parked_envelope(job_id)
    assert found is not None
    envelope, _ = found
    assert envelope.inputs == {"target": {"url": "https://partner.example"}, "creds": {"url": REDACTED}}

    assert await reseal_one(runtime().driver, envelope, input_keys=[inputs_key_from(LEAKED)]) is True
    assert await run_pending() == 1
    assert seen == [("https://partner.example", API_KEY)]


@both_drivers
async def test_reseal_one_refuses_a_secret_only_its_object_marked(build: Build, clock: Clock) -> None:
    """A `SecretStr` passed in an untyped field is sealed where it sat, but once opened it is plain text
    there: nothing says it was secret, so the inputs cannot be shown to match and are refused (fail
    closed). `key:reseal` (`reseal_all`, no review) still moves such a job to a new key."""
    await build()

    class UsesFreeOptions(Job):
        """Take free-form options."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, options: dict[str, Any]) -> None:
            return None

    use_keys(LEAKED)
    job_id = await UsesFreeOptions.dispatch(options={"stamp": SecretStr(API_KEY)})
    use_keys(NEW)
    assert await run_pending() == 1
    found = await runtime().driver.parked_envelope(job_id)
    assert found is not None
    envelope, _ = found
    assert envelope.inputs == {"options": {"stamp": REDACTED}}
    with pytest.raises(InputsDoNotMatch):
        await reseal_one(runtime().driver, envelope, input_keys=[inputs_key_from(LEAKED)])


class Lock(BaseModel):
    pin: str
    """A plain field that shares its name with `PinPad`'s hidden `pin`."""


def sets_lock(seen: list[tuple[str, str]]) -> type[Job]:
    """A registered job whose plain `lock.pin` shares its name with the hidden `pad.pin`."""
    pad_input = shop().PinPadInput

    class SetsLock(Job):
        """Set a lock from a pad."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, lock: Lock, pad: pad_input) -> None:  # type: ignore[valid-type]
            seen.append((lock.pin, getattr(pad, "pin")))

    spec_for(SetsLock)
    return SetsLock


@both_drivers
async def test_reseal_one_refuses_a_plain_value_changed_under_a_hidden_name(build: Build, clock: Clock) -> None:
    await build()
    sets_lock([])
    queue = runtime().driver
    envelope = await forged(
        queue, clock, name="sets_lock",
        public={"lock": {"pin": REDACTED}, "pad": {"label": "door", "pin": REDACTED}},  # as redaction by name showed it
        opened={"lock": {"pin": "EVIL"}, "pad": {"label": "door", "pin": "4921"}},
    )  # fmt: skip
    await assert_refused_and_unchanged(queue, envelope)


@both_drivers
async def test_reseal_one_accepts_what_dispatch_wrote_for_a_hidden_name_shared_with_a_plain_value(
    build: Build, clock: Clock
) -> None:
    await build()
    seen: list[tuple[str, str]] = []
    job = sets_lock(seen)
    use_keys(LEAKED)
    job_id = await job.dispatch(lock={"pin": "1111"}, pad={"label": "door", "pin": "4921"})
    use_keys(NEW)
    assert await run_pending() == 1  # refused for its envelope: parked
    found = await runtime().driver.parked_envelope(job_id)
    assert found is not None
    envelope, _ = found
    assert envelope.inputs == {"lock": {"pin": "1111"}, "pad": {"label": "door", "pin": REDACTED}}

    assert await reseal_one(runtime().driver, envelope, input_keys=[inputs_key_from(LEAKED)]) is True
    assert await run_pending() == 1
    assert seen == [("1111", "4921")]


@both_drivers
async def test_reseal_one_refuses_a_hidden_model_below_a_serializer_of_its_own(build: Build, clock: Clock) -> None:
    """Such a job is refused at dispatch, so only a forger could have queued one: the re-split refuses it
    too, quoting nothing."""
    await build()
    pad_input = shop().PinPadInput

    class SetsDoorAsText(Job):
        """Take a door dumped as text."""

        policy = "jobs.anyone"

        async def handle(
            self, ctx: Context, door: Annotated[pad_input, PlainSerializer(lambda v: f"pin={v.pin}")]  # type: ignore[valid-type]
        ) -> None:
            return None

    spec_for(SetsDoorAsText)
    queue = runtime().driver
    envelope = await forged(
        queue, clock, name="sets_door_as_text",
        public={"door": "pin=[redacted]"}, opened={"door": {"label": "benign", "pin": "EVIL"}},
    )  # fmt: skip
    await assert_refused_and_unchanged(queue, envelope)
