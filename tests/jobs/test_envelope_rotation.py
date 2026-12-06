"""Job envelopes across an APP_KEY rotation: any configured key verifies, only APP_KEY signs, and a job
written again (retried, parked, or queued again with `jobs:retry`) moves to the current key."""

import click
import pytest
from pydantic import SecretStr

from bast import cli
from bast.actors import ActorRef
from bast.jobs import run_pending
from bast.jobs import envelope as envelope_module
from bast.jobs.envelope import Envelope, check_signature, sign, signed_with_current, verify
from bast.jobs.runtime import runtime
from bast.settings import configure_settings, get_settings
from tests.jobs.conftest import SECRET, Build, Clock, both_drivers, queued, shop, tamper, use_keys

OLD = SECRET.get_secret_value()
NEW = "the-new-jobs-key-also-at-least-32-bytes-long"
STAGED = "a-staged-jobs-key-also-at-least-32-bytes-long"


def envelope() -> Envelope:
    ref = ActorRef(type="system", id="test", organization_id=None)
    return Envelope(
        job_id="j", name="record_run", queue="default", inputs={"label": "x"}, actor=ref, organization_id=None,
        max_retries=3, timeout=30, enqueued_at=1, not_before=1,
    )  # fmt: skip


# --- verify and signed_with_current ---------------------------------------------------------------


def test_envelope_from_previous_key_verifies() -> None:
    use_keys(OLD)
    signed = sign(envelope())
    use_keys(NEW, previous=OLD)
    assert verify(signed)


def test_envelope_from_next_key_verifies() -> None:
    use_keys(STAGED)
    signed = sign(envelope())  # a server that already promoted the staged key
    use_keys(OLD, next_key=STAGED)
    assert verify(signed)
    assert not signed_with_current(signed)  # staged keys never count as current


def test_envelope_refused_after_key_dropped() -> None:
    use_keys(OLD)
    signed = sign(envelope())
    use_keys(NEW)
    assert not verify(signed)
    assert not verify(envelope())  # unsigned, with APP_KEY set


def test_signed_with_current_false_for_previous() -> None:
    use_keys(OLD)
    signed = sign(envelope())
    use_keys(NEW, previous=OLD)
    assert not signed_with_current(signed)
    assert signed_with_current(sign(signed))
    assert verify(sign(signed))


def test_signed_with_current_false_for_unsigned_or_tampered() -> None:
    use_keys(OLD)
    assert not signed_with_current(envelope())
    signed = sign(envelope())
    assert not signed_with_current(Envelope.from_dict({**signed.to_dict(), "inputs": {"label": "y"}}))


def test_without_app_key_every_envelope_verifies_and_counts_as_current() -> None:
    configure_settings(get_settings().model_copy(update={"app_key": None}))
    assert verify(envelope()) and signed_with_current(envelope())


def test_check_signature_tells_current_other_and_rejected_apart() -> None:
    use_keys(OLD)
    old = sign(envelope())
    assert check_signature(old) == "current"
    use_keys(NEW, previous=OLD, next_key=STAGED)
    assert check_signature(old) == "other"  # verifies, to be re-signed when written again
    assert check_signature(sign(old)) == "current"
    assert check_signature(envelope()) == "rejected"  # unsigned, with APP_KEY set
    assert check_signature(Envelope.from_dict({**sign(old).to_dict(), "inputs": {"label": "y"}})) == "rejected"
    use_keys(NEW)
    assert check_signature(old) == "rejected"  # its key dropped
    configure_settings(get_settings().model_copy(update={"app_key": None}))
    assert check_signature(envelope()) == "current"


def test_check_signature_with_a_short_app_key_checks_nothing_whatever_else_is_set() -> None:
    use_keys(NEW, previous=OLD, next_key=STAGED)
    configure_settings(get_settings().model_copy(update={"app_key": SecretStr("too-short")}))
    assert check_signature(envelope()) == "current"  # treated as unset, as `verify` does


def test_check_signature_does_not_depend_on_the_order_of_the_candidate_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    use_keys(OLD)
    old = sign(envelope())
    use_keys(NEW, previous=OLD, next_key=STAGED)
    reordered = tuple(reversed(envelope_module.candidate_keys(b"bast.jobs")))  # APP_KEY last
    monkeypatch.setattr(envelope_module, "candidate_keys", lambda label: reordered)
    assert check_signature(old) == "other"  # still re-signed when written again
    assert check_signature(sign(old)) == "current"


def test_an_envelope_signed_with_the_current_key_is_checked_with_one_hmac(monkeypatch: pytest.MonkeyPatch) -> None:
    use_keys(NEW, previous=OLD, next_key=STAGED)
    signed = sign(envelope())
    calls: list[bytes] = []
    real = envelope_module._signature  # pyright: ignore[reportPrivateUsage]

    def counting(env: Envelope, key: bytes) -> str:
        calls.append(key)
        return real(env, key)

    monkeypatch.setattr(envelope_module, "_signature", counting)
    assert check_signature(signed) == "current"
    assert len(calls) == 1


# --- the runner re-signs what it writes again ----------------------------------------------------


@both_drivers
async def test_retry_resigns_with_current_key(build: Build, clock: Clock) -> None:
    await build()
    shop().controls.failures = 1
    job_id = await shop().Flaky.dispatch()  # signed with OLD
    use_keys(NEW, previous=OLD)

    assert await run_pending() == 1  # fails once: retried
    [held] = await queued()
    assert held.job_id == job_id and held.attempt == 1
    assert signed_with_current(held)

    use_keys(NEW)  # OLD dropped: the retried job still runs
    clock.advance(5)
    assert await run_pending() == 1
    status = await runtime().driver.get_status(job_id)
    assert status is not None and status.state == "succeeded"


@both_drivers
async def test_a_parked_job_is_resigned_with_current_key(build: Build) -> None:
    await build()
    job_id = await shop().RefusedForGood.dispatch()
    use_keys(NEW, previous=OLD)

    assert await run_pending() == 1  # parked at once
    found = await runtime().driver.parked_envelope(job_id)
    assert found is not None
    assert signed_with_current(found[0])


@both_drivers
async def test_a_rejected_job_is_parked_as_it_was_stored(build: Build) -> None:
    await build()
    job_id = await shop().RecordRun.dispatch(label="x")
    use_keys(NEW)  # OLD dropped: refused
    assert await run_pending() == 1
    found = await runtime().driver.parked_envelope(job_id)
    assert found is not None
    parked, status = found
    assert status.error == "EnvelopeRejected"
    assert not verify(parked)  # never re-signed


# --- jobs:retry -----------------------------------------------------------------------------------


@both_drivers
async def test_jobs_retry_resigns_verified_parked_job(build: Build) -> None:
    await build()
    job_id = await shop().AlwaysFails.dispatch()  # signed with OLD
    await run_pending()
    assert [s.id for s in await runtime().driver.parked()] == [job_id]  # parked under OLD

    use_keys(NEW, previous=OLD)
    await cli._requeue(job_id)  # pyright: ignore[reportPrivateUsage]
    [held] = await queued()
    assert (held.job_id, held.attempt) == (job_id, 0)
    assert signed_with_current(held)
    assert await runtime().driver.parked() == []


@both_drivers
async def test_jobs_retry_of_a_job_already_on_the_current_key_queues_it_unchanged(build: Build) -> None:
    await build()
    job_id = await shop().AlwaysFails.dispatch()
    await run_pending()
    found = await runtime().driver.parked_envelope(job_id)
    assert found is not None
    await cli._requeue(job_id)  # pyright: ignore[reportPrivateUsage]
    [held] = await queued()
    assert held.signature == found[0].signature


@both_drivers
async def test_jobs_retry_refuses_rejected_job(build: Build) -> None:
    await build()
    job_id = await shop().RecordRun.dispatch(label="x")
    await tamper(job_id, {"inputs": {"label": "changed"}})
    await run_pending()  # parked: EnvelopeRejected

    with pytest.raises(click.ClickException, match="jobs:reseal") as refused:
        await cli._requeue(job_id)  # pyright: ignore[reportPrivateUsage]
    assert "changed" not in refused.value.message
    assert [s.id for s in await runtime().driver.parked()] == [job_id]
    assert await queued() == []


@both_drivers
async def test_jobs_retry_refuses_a_job_no_configured_key_verifies(build: Build) -> None:
    await build()
    job_id = await shop().AlwaysFails.dispatch()  # signed with OLD
    await run_pending()  # parked for its own error, not EnvelopeRejected
    use_keys(NEW)  # OLD dropped

    with pytest.raises(click.ClickException, match="jobs:reseal"):
        await cli._requeue(job_id)  # pyright: ignore[reportPrivateUsage]
    assert [s.id for s in await runtime().driver.parked()] == [job_id]
    assert await queued() == []


@both_drivers
async def test_jobs_retry_stops_when_the_job_changed_meanwhile(build: Build, monkeypatch: pytest.MonkeyPatch) -> None:
    await build()
    job_id = await shop().AlwaysFails.dispatch()
    await run_pending()
    use_keys(NEW, previous=OLD)
    driver = runtime().driver

    async def lost_race(current: Envelope, new: Envelope) -> bool:
        return False  # someone else re-signed or requeued it between the read and the write

    monkeypatch.setattr(driver, "replace_envelope", lost_race)
    with pytest.raises(click.ClickException, match="changed"):
        await cli._requeue(job_id)  # pyright: ignore[reportPrivateUsage]
    assert [s.id for s in await driver.parked()] == [job_id]
    assert await queued() == []


@both_drivers
async def test_jobs_retry_of_an_id_that_is_not_parked_is_refused(build: Build) -> None:
    await build()
    with pytest.raises(click.ClickException, match="No parked job with that id"):
        await cli._requeue("no-such-job")  # pyright: ignore[reportPrivateUsage]
