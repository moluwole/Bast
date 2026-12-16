"""Running a queued job: retries with backoff, time limits (Review Focus 4), actors denied when they
run (Review Focus 2), signed envelopes, progress, and what the status shows."""

import asyncio
import logging
from dataclasses import replace

import pytest
from pydantic import SecretStr

from bast._context import Actor, Context, context
from bast.actions import registry
from bast.actors import ActorRef
from bast.auth import User
from bast.auth.models import UserRole
from bast.errors import ConfigurationError
from bast.hooks import get_hooks
from bast.jobs import run_pending
from bast.jobs.envelope import Envelope, JobStatus, sign, verify
from bast.jobs.runner import backoff, run_one
from bast.jobs.runtime import runtime
from bast.organizations import Membership, Organization
from bast.pipeline import run_action
from bast.settings import configure_settings, get_settings
from tests.jobs.conftest import SYSTEM, Build, Clock, audit_entries, both_drivers, make_user, queued, shop, tamper
from tests.support.log_output import log_output


async def status_of(job_id: str) -> JobStatus:
    status = await runtime().driver.get_status(job_id)
    assert status is not None
    return status


# --- retries ------------------------------------------------------------------------------------


@both_drivers
async def test_a_not_retryable_error_parks_the_job_at_once(build: Build, caplog: pytest.LogCaptureFixture) -> None:
    await build()
    job_id = await shop().RefusedForGood.dispatch()
    with caplog.at_level(logging.INFO, logger="bast.jobs"):
        assert await run_pending() == 1

    status = await status_of(job_id)
    assert (status.state, status.attempts, status.error) == ("failed", 1, "Refused")  # retries = 5, none used
    assert await queued() == []
    assert len(shop().runs) == 1
    assert "secret detail" not in caplog.text


@both_drivers
async def test_a_job_that_fails_twice_then_succeeds_is_retried_with_backoff(build: Build, clock: Clock) -> None:
    await build()
    shop().controls.failures = 2
    job_id = await shop().Flaky.dispatch()

    assert await run_pending() == 1
    status = await status_of(job_id)
    assert (status.state, status.attempts, status.error) == ("retrying", 1, "RuntimeError")
    clock.advance(4.99)
    assert await run_pending() == 0  # the first retry waits backoff * 2**0 = 5 s
    clock.advance(0.01)
    assert await run_pending() == 1
    clock.advance(9.99)
    assert await run_pending() == 0  # the second waits backoff * 2**1 = 10 s
    clock.advance(0.01)
    assert await run_pending() == 1

    status = await status_of(job_id)
    assert (status.state, status.attempts, status.error, status.finished_at) == ("succeeded", 3, None, clock.now)
    entries = await audit_entries(via="job")
    assert [(e.action, e.outcome, e.error) for e in entries] == [
        ("flaky", "failed", "RuntimeError"),
        ("flaky", "failed", "RuntimeError"),
        ("flaky", "succeeded", None),
    ]
    assert await runtime().driver.parked() == []


@both_drivers
async def test_retries_exhausted_park_the_job_as_failed_with_the_error_class_only(build: Build) -> None:
    await build()
    job_id = await shop().AlwaysFails.dispatch()
    assert await run_pending() == 3  # the first run and two retries (backoff 0: due at once)
    status = await status_of(job_id)
    assert (status.state, status.attempts, status.error) == ("failed", 3, "RuntimeError")
    assert "secret detail" not in repr(status)
    assert [s.id for s in await runtime().driver.parked()] == [job_id]
    assert await queued() == []
    assert [e.outcome for e in await audit_entries(via="job")] == ["failed"] * 3


@pytest.mark.parametrize(("shape", "error"), [("not_found", "NotFound"), ("invalid", "InvalidInput"), ("nested", "InvalidInput")])
async def test_a_single_refusal_inside_an_exception_group_parks_the_job_like_the_refusal(
    build: Build, shape: str, error: str
) -> None:
    """A TaskGroup child's refusal is the job's error: parked "failed" with its class, not retried."""
    await build()
    job_id = await shop().RefusesInAGroup.dispatch(shape=shape)
    assert await run_pending() == 1
    status = await status_of(job_id)
    assert (status.state, status.attempts, status.error) == ("failed", 1, error)
    assert [s.id for s in await runtime().driver.parked()] == [job_id]
    assert [(e.outcome, e.error) for e in await audit_entries(via="job")] == [("failed", error)]


async def test_a_policy_denied_inside_an_exception_group_parks_the_job_as_denied(build: Build) -> None:
    await build()
    job_id = await shop().RefusesInAGroup.dispatch(shape="denied")
    assert await run_pending() == 1
    status = await status_of(job_id)
    assert (status.state, status.attempts, status.error) == ("denied", 1, "PolicyDenied")
    assert [s.id for s in await runtime().driver.parked()] == [job_id]
    assert await queued() == []
    assert [(e.outcome, e.error) for e in await audit_entries(via="job")] == [("denied", "PolicyDenied")]


@pytest.mark.parametrize("shape", ["several", "plain"])
async def test_a_group_that_is_not_one_refusal_is_retried_like_any_failure(build: Build, shape: str) -> None:
    """Never "the first of many", nor a lone error that is not a refusal: the group itself is the
    error, retried until the attempts are spent."""
    await build()
    job_id = await shop().RefusesInAGroup.dispatch(shape=shape)
    assert await run_pending() == 3  # the first run and two retries (backoff 0: due at once)
    status = await status_of(job_id)
    assert (status.state, status.attempts, status.error) == ("failed", 3, "ExceptionGroup")
    assert [(e.outcome, e.error) for e in await audit_entries(via="job")] == [("failed", "ExceptionGroup")] * 3


@both_drivers
async def test_a_job_that_keeps_abandoning_its_worker_is_parked_once_its_attempts_are_spent(
    build: Build, clock: Clock
) -> None:
    await build()
    shop().runs.clear()
    spec = registry["record_run"]
    job_id = await shop().RecordRun.dispatch(label="poison")  # retries = 3: four deliveries, then no more
    margin = get_settings().job_visibility_margin
    for expected in range(4):  # each worker takes it and dies: never settled
        taken = await runtime().driver.reserve(["default"], wait=0)
        assert taken is not None and taken.attempt == expected
        clock.advance(spec.action_cls.timeout + margin)
    assert await run_pending() == 1  # the fifth delivery is not run, only parked
    status = await status_of(job_id)
    assert (status.state, status.error) == ("failed", "AttemptsExhausted")
    assert [s.id for s in await runtime().driver.parked()] == [job_id]
    assert await queued() == []
    assert shop().runs == []
    assert [(e.action, e.outcome, e.error) for e in await audit_entries(via="job")] == [
        ("record_run", "failed", "AttemptsExhausted")
    ]
    clock.advance(10_000)
    assert await run_pending() == 0


@both_drivers
async def test_a_worker_that_stalls_on_a_job_out_of_attempts_writes_no_second_audit_entry(
    build: Build, clock: Clock
) -> None:
    await build()
    spec = registry["record_run"]
    job_id = await shop().RecordRun.dispatch(label="poison")
    deadline = spec.action_cls.timeout + get_settings().job_visibility_margin
    for _ in range(4):  # every worker takes it and dies: never settled
        assert await runtime().driver.reserve(["default"], wait=0) is not None
        clock.advance(deadline)
    stalled = await runtime().driver.reserve(["default"], wait=0)  # out of attempts, then stalls
    assert stalled is not None and stalled.attempt == 4
    clock.advance(deadline)
    assert await run_pending() == 1  # another worker takes it again, parks it and audits it

    await run_one(runtime().driver, stalled)  # the stalled worker wakes: its delivery is stale

    status = await status_of(job_id)
    assert (status.state, status.error) == ("failed", "AttemptsExhausted")
    assert [(e.action, e.outcome, e.error) for e in await audit_entries(via="job")] == [
        ("record_run", "failed", "AttemptsExhausted")
    ]
    assert shop().runs == []


@both_drivers
async def test_a_job_whose_required_feature_is_off_on_the_worker_is_parked_and_audited_failed(
    build: Build,
) -> None:
    await build()  # no `organizations` here: NeedsOrganizations cannot run
    jobs = runtime()
    envelope = sign(
        Envelope(
            job_id="elsewhere", name="needs_organizations", queue="default", inputs={"label": "x"},
            actor=ActorRef(type="user", id="7", organization_id=None), organization_id=None, max_retries=3,
            timeout=30, enqueued_at=jobs.clock(), not_before=jobs.clock(),
        )
    )  # fmt: skip  # queued by an app that has the feature on
    await jobs.enqueue(envelope)
    assert await run_pending() == 1
    status = await status_of("elsewhere")
    assert (status.state, status.error) == ("failed", "ConfigurationError")
    assert [s.id for s in await jobs.driver.parked()] == ["elsewhere"]
    assert await queued() == [] and shop().runs == []
    entries = await audit_entries(via="job")
    assert [(e.action, e.actor_type, e.actor_id, e.outcome, e.error) for e in entries] == [
        ("needs_organizations", "system", "jobs", "failed", "ConfigurationError")
    ]


@both_drivers
async def test_a_job_whose_required_feature_is_off_parks_cleanly_without_the_audit_feature(build: Build) -> None:
    await build(["database", "auth", "jobs"])
    jobs = runtime()
    envelope = sign(
        Envelope(
            job_id="elsewhere", name="needs_organizations", queue="default", inputs={"label": "x"},
            actor=ActorRef(type="user", id="7", organization_id=None), organization_id=None, max_retries=3,
            timeout=30, enqueued_at=jobs.clock(), not_before=jobs.clock(),
        )
    )  # fmt: skip
    await jobs.enqueue(envelope)
    assert await run_pending() == 1
    status = await status_of("elsewhere")
    assert (status.state, status.error) == ("failed", "ConfigurationError")


@both_drivers
async def test_a_failing_job_is_logged_with_its_traceback(
    build: Build, caplog: pytest.LogCaptureFixture
) -> None:
    await build()
    await shop().AlwaysFails.dispatch()
    with caplog.at_level(logging.ERROR, logger="bast.jobs"):
        await run_pending()
    records = [r for r in caplog.records if r.name == "bast.jobs" and r.levelno == logging.ERROR]
    assert len(records) == 3  # every failed attempt
    assert all(r.exc_info is not None and r.exc_info[0] is RuntimeError for r in records)
    assert "always_fails" in records[0].getMessage()
    assert "attempt 1" in records[0].getMessage()


async def test_backoff_doubles_and_is_capped_at_an_hour(build: Build) -> None:
    await build()
    spec = registry["flaky"]  # backoff = 5
    assert [backoff(spec, n) for n in (1, 2, 3, 4)] == [5.0, 10.0, 20.0, 40.0]
    assert backoff(spec, 20) == 3600.0


@both_drivers
async def test_a_job_over_its_time_limit_times_out_is_audited_and_retried(build: Build) -> None:
    await build()
    job_id = await shop().Slow.dispatch()
    assert await run_pending() == 2  # the run and its one retry, both cancelled
    status = await status_of(job_id)
    assert (status.state, status.attempts, status.error) == ("failed", 2, "TimeoutError")
    assert [(e.outcome, e.error) for e in await audit_entries(via="job")] == [("failed", "TimeoutError")] * 2


@both_drivers
async def test_a_parked_job_can_be_queued_again_with_its_attempts_reset(build: Build) -> None:
    await build()
    job_id = await shop().AlwaysFails.dispatch()
    await run_pending()
    assert await runtime().driver.requeue(job_id) is True
    assert await runtime().driver.requeue("no-such-job") is False
    status = await status_of(job_id)
    assert (status.state, status.attempts, status.error) == ("queued", 0, None)
    assert await runtime().driver.parked() == []
    assert await run_pending() == 3


@both_drivers
async def test_a_job_whose_worker_died_is_delivered_again_after_the_visibility_timeout(
    build: Build, clock: Clock
) -> None:
    """Review Focus 3: reserved, never acknowledged; delivered again once its time limit and the
    visibility margin have passed, its attempt one higher."""
    await build()
    job_id = await shop().RecordRun.dispatch(label="x")
    jobs = runtime()
    taken = await jobs.driver.reserve(["default"], wait=0)
    assert taken is not None and (taken.job_id, taken.attempt) == (job_id, 0)
    # The worker dies here: no ack, retry or park.
    visibility = taken.timeout + get_settings().job_visibility_margin
    clock.advance(visibility - 0.01)
    assert await jobs.driver.reserve(["default"], wait=0) is None  # still in flight
    clock.advance(0.01)
    again = await jobs.driver.reserve(["default"], wait=0)
    assert again is not None and (again.job_id, again.attempt) == (job_id, 1)
    assert verify(again)  # the delivery state is not signed
    await run_one(jobs.driver, again, clock=jobs.clock)
    status = await status_of(job_id)
    assert (status.state, status.attempts) == ("succeeded", 2)
    assert len(shop().runs) == 1
    assert await jobs.driver.reserve(["default"], wait=0) is None


@both_drivers
async def test_a_read_only_job_cannot_write_and_its_attempt_is_audited_failed(build: Build) -> None:
    await build()
    job_id = await shop().ReadOnlyWriter.dispatch(email="nobody@x.io")
    assert await run_pending() == 1
    assert len(shop().runs) == 1  # it ran, and its write was refused
    async with context(actor=SYSTEM, org=None):
        assert list(await User.where(email="nobody@x.io").get()) == []
    status = await status_of(job_id)
    assert (status.state, status.attempts, status.error) == ("failed", 1, "ConfigurationError")
    entries = await audit_entries(via="job")
    assert [(e.action, e.outcome, e.error) for e in entries] == [("read_only_writer", "failed", "ConfigurationError")]


@pytest.mark.parametrize("queue_driver", ["redis"], indirect=True)
async def test_a_job_whose_status_is_corrupt_still_runs_and_is_settled(build: Build) -> None:
    from bast.jobs.drivers.redis import RedisDriver

    await build()
    queue = runtime().driver
    assert isinstance(queue, RedisDriver)
    job_id = await shop().RecordRun.dispatch(label="x")
    await queue.redis.hset(queue.job_key(job_id), "status", "not json")  # pyright: ignore[reportGeneralTypeIssues]
    assert await run_pending() == 1
    assert len(shop().runs) == 1
    assert (await status_of(job_id)).state == "succeeded"
    assert await run_pending() == 0  # settled, not delivered again


# --- the actor, looked up again when the job runs -----------------------------------------------


async def queue_as(actor: Actor, organization_id: int | None = None) -> str:
    job_id: str = await run_action(
        registry["place_order"], {"label": "x"}, actor=actor, organization_id=organization_id, via="rest"
    )
    return job_id


async def assert_denied_once(job_id: str, error: str) -> None:
    status = await status_of(job_id)
    assert (status.state, status.attempts, status.error) == ("denied", 1, error)
    assert [s.id for s in await runtime().driver.parked()] == [job_id]
    assert await queued() == []
    assert shop().runs == []


@both_drivers
async def test_a_user_deactivated_before_the_job_runs_is_denied_and_not_retried(build: Build) -> None:
    await build()
    ada = await make_user("ada@x.io")
    job_id = await queue_as(ada)
    async with context(actor=SYSTEM, org=None):
        user = await User.find(int(ada.id or 0))
        user.is_active = False
        await user.save()

    assert await run_pending() == 1
    await assert_denied_once(job_id, "Unauthenticated")
    entries = await audit_entries(via="job")
    assert [(e.action, e.actor_type, e.actor_id, e.outcome, e.error) for e in entries] == [
        ("record_run", "user", ada.id, "denied", "Unauthenticated")
    ]


@both_drivers
async def test_a_role_taken_away_before_the_job_runs_is_denied_by_its_policy(build: Build) -> None:
    await build()
    ada = await make_user("ada@x.io")
    job_id = await queue_as(ada)
    async with context(actor=SYSTEM, org=None):
        for row in await UserRole.where(user_id=int(ada.id or 0)).get():
            await row.delete()

    assert await run_pending() == 1
    await assert_denied_once(job_id, "PolicyDenied")
    assert [(e.outcome, e.error) for e in await audit_entries(via="job")] == [("denied", "PolicyDenied")]


@both_drivers
async def test_a_member_removed_before_the_job_runs_is_denied_and_not_retried(build: Build) -> None:
    await build(["database", "auth", "organizations", "audit", "jobs"])
    async with context(actor=SYSTEM, org=None):
        org = Organization(name="Acme", slug="acme")
        await org.save()
        from bast.auth import hash_password

        user = User(email="ada@x.io", password_hash=hash_password("correct horse"), name="Ada", is_active=True)
        await user.save()
        membership = Membership(user_id=user.id, organization_id=org.id, role="editor")
        await membership.save()
    ada = Actor(type="user", id=str(user.id), roles=frozenset({"editor"}))
    job_id = await queue_as(ada, org.id)
    assert (await status_of(job_id)).organization_id == org.id
    async with context(actor=SYSTEM, org=None):
        await (await Membership.find(membership.id)).delete()

    assert await run_pending() == 1
    await assert_denied_once(job_id, "CallerDenied")
    entries = await audit_entries(via="job")
    assert [(e.actor_id, e.organization_id, e.outcome) for e in entries] == [(ada.id, org.id, "denied")]


@both_drivers
async def test_a_member_suspended_before_the_job_runs_is_denied_as_a_removed_one_is(build: Build) -> None:
    await build(["database", "auth", "organizations", "audit", "jobs"])
    async with context(actor=SYSTEM, org=None):
        org = Organization(name="Acme", slug="acme")
        await org.save()
        from bast.auth import hash_password

        user = User(email="ada@x.io", password_hash=hash_password("correct horse"), name="Ada", is_active=True)
        await user.save()
        membership = Membership(user_id=user.id, organization_id=org.id, role="editor")
        await membership.save()
    ada = Actor(type="user", id=str(user.id), roles=frozenset({"editor"}))
    job_id = await queue_as(ada, org.id)
    async with context(actor=SYSTEM, org=None):
        suspended = await Membership.find_or_fail(membership.id)
        suspended.status = "suspended"
        await suspended.save()

    assert await run_pending() == 1
    await assert_denied_once(job_id, "CallerDenied")
    entries = await audit_entries(via="job")
    assert [(e.actor_id, e.organization_id, e.outcome) for e in entries] == [(ada.id, org.id, "denied")]


@both_drivers
async def test_a_member_still_in_the_organization_runs_there(build: Build) -> None:
    await build(["database", "auth", "organizations", "audit", "jobs"])
    async with context(actor=SYSTEM, org=None):
        org = Organization(name="Acme", slug="acme")
        await org.save()
        from bast.auth import hash_password

        user = User(email="ada@x.io", password_hash=hash_password("correct horse"), name="Ada", is_active=True)
        await user.save()
        await Membership(user_id=user.id, organization_id=org.id, role="editor").save()
    ada = Actor(type="user", id=str(user.id), roles=frozenset({"editor"}))
    await queue_as(ada, org.id)
    assert await run_pending() == 1
    [ran] = shop().runs
    assert (ran.actor, ran.organization_id) == (ada, org.id)


@both_drivers
async def test_an_actor_this_app_cannot_check_parks_the_job_as_failed_without_retries(build: Build) -> None:
    await build()  # no `organizations`: a reference to an organization cannot be checked
    jobs = runtime()
    ref = ActorRef(type="user", id="1", organization_id=5)
    envelope = sign(
        Envelope(
            job_id="handmade", name="record_run", queue="default", inputs={"label": "x"}, actor=ref,
            organization_id=5, max_retries=3, timeout=30, enqueued_at=jobs.clock(), not_before=jobs.clock(),
        )
    )  # fmt: skip
    await jobs.enqueue(envelope)
    assert await run_pending() == 1
    status = await status_of("handmade")
    assert (status.state, status.attempts, status.error) == ("failed", 1, "ConfigurationError")
    assert await queued() == [] and shop().runs == []
    assert [(e.outcome, e.error) for e in await audit_entries(via="job")] == [("failed", "ConfigurationError")]


# --- failures that the same inputs would repeat -----------------------------------------------


@both_drivers
async def test_a_record_deleted_before_the_job_runs_fails_without_retries(build: Build) -> None:
    await build()
    ada = await make_user("ada@x.io", roles=())
    job_id = await shop().TouchUser.dispatch(user_id=int(ada.id or 0))
    async with context(actor=SYSTEM, org=None):
        await (await User.find(int(ada.id or 0))).delete()
    assert await run_pending() == 1
    status = await status_of(job_id)
    assert (status.state, status.attempts, status.error) == ("failed", 1, "NotFound")
    assert [s.id for s in await runtime().driver.parked()] == [job_id]
    assert await queued() == [] and shop().runs == []
    entries = await audit_entries(via="job")
    assert [(e.action, e.outcome, e.error, e.record_id) for e in entries] == [
        ("touch_user", "failed", "NotFound", int(ada.id or 0))
    ]


@both_drivers
async def test_inputs_that_no_longer_validate_fail_without_retries(build: Build) -> None:
    await build()
    jobs = runtime()
    envelope = sign(
        Envelope(
            job_id="stale", name="record_run", queue="default", inputs={"label": ["not", "a", "string"]},
            actor=ActorRef(type="system", id="dispatch", organization_id=None), organization_id=None,
            max_retries=3, timeout=30, enqueued_at=jobs.clock(), not_before=jobs.clock(),
        )
    )  # fmt: skip
    await jobs.enqueue(envelope)
    assert await run_pending() == 1
    status = await status_of("stale")
    assert (status.state, status.attempts, status.error) == ("failed", 1, "InvalidInput")
    assert await queued() == [] and shop().runs == []
    entries = await audit_entries(via="job")
    assert [(e.action, e.actor_id, e.outcome, e.error) for e in entries] == [
        ("record_run", "dispatch", "failed", "InvalidInput")
    ]


# --- signed envelopes ---------------------------------------------------------------------------


def test_an_envelope_reads_back_from_its_json_as_it_was_signed() -> None:
    ref = ActorRef(type="user", id="7", organization_id=None)
    envelope = sign(
        Envelope(
            job_id="j", name="record_run", queue="default", inputs={"label": "é", "n": 1.5}, actor=ref,
            organization_id=None, max_retries=3, timeout=600, enqueued_at=1, not_before=2,
        )
    )  # fmt: skip
    again = Envelope.from_json(envelope.to_json())
    assert again == envelope and verify(again)
    assert again.timeout == 600.0 and isinstance(again.timeout, float)


@pytest.mark.parametrize(
    "change",
    [{"attempt": "1"}, {"inputs": []}, {"organization_id": 3}, {"actor": {"type": "root", "id": None,
     "organization_id": None}}, {"extra": 1}, {"timeout": True}, {"attempt": -1}, {"max_retries": -1},
     {"not_before": float("inf")}, {"enqueued_at": float("-inf")}, {"timeout": float("nan")}],
)  # fmt: skip
def test_an_envelope_of_the_wrong_shape_is_refused(change: dict[str, object]) -> None:
    ref = ActorRef(type="user", id="7", organization_id=None)
    envelope = Envelope(
        job_id="j", name="n", queue="q", inputs={}, actor=ref, organization_id=None, max_retries=0, timeout=1,
        enqueued_at=1, not_before=1,
    )  # fmt: skip
    with pytest.raises(ValueError):
        Envelope.from_dict({**envelope.to_dict(), **change})



async def assert_rejected(job_id: str) -> None:
    assert await run_pending() == 1
    status = await status_of(job_id)
    assert (status.state, status.error) == ("failed", "EnvelopeRejected")
    assert [s.id for s in await runtime().driver.parked()] == [job_id]
    assert shop().runs == []
    assert await audit_entries(via="job") == []


@both_drivers
async def test_envelopes_are_signed_when_app_key_is_set(build: Build) -> None:
    await build()
    await shop().RecordRun.dispatch(label="x")
    [envelope] = await queued()
    assert envelope.signature is not None and verify(envelope)
    assert not verify(replace(envelope, signature=None))


@both_drivers
async def test_an_envelope_whose_inputs_were_changed_is_rejected_and_not_run(build: Build) -> None:
    await build()
    job_id = await shop().RecordRun.dispatch(label="x")
    await tamper(job_id, {"inputs": {"label": "changed"}})
    await assert_rejected(job_id)


@both_drivers
async def test_an_envelope_whose_actor_was_changed_is_rejected_and_not_run(build: Build) -> None:
    await build()
    ada = await make_user("ada@x.io", roles=())
    await shop().RecordRun.dispatch(label="x", actor=ada)
    [envelope] = await queued()
    await tamper(envelope.job_id, {"actor": {"type": "system", "id": "root", "organization_id": None}})
    await assert_rejected(envelope.job_id)
    assert (await status_of(envelope.job_id)).queued_by == ActorRef(type="user", id=ada.id, organization_id=None)


@both_drivers
async def test_a_rejected_envelope_never_writes_a_status_from_its_own_content(build: Build) -> None:
    await build(["database", "auth", "organizations", "audit", "jobs"])
    jobs = runtime()
    forged = ActorRef(type="user", id="1", organization_id=7)
    envelope = Envelope(
        job_id="forged", name="record_run", queue="default", inputs={"label": "x"}, actor=forged,
        organization_id=7, max_retries=3, timeout=30, enqueued_at=jobs.clock(), not_before=jobs.clock(),
        signature="0" * 64,
    )  # fmt: skip
    await jobs.driver.push(envelope)  # straight into the queue: no status was ever written
    assert await run_pending() == 1
    assert await jobs.driver.get_status("forged") is None
    [parked] = await jobs.driver.parked()
    assert (parked.id, parked.state, parked.error) == ("forged", "failed", "EnvelopeRejected")
    assert (parked.queued_by, parked.organization_id) == (ActorRef(type="anonymous", id=None, organization_id=None), None)
    assert await jobs.driver.requeue("forged") is True
    assert await jobs.driver.get_status("forged") is None  # requeue builds none from the envelope either
    assert await run_pending() == 1
    assert shop().runs == [] and await audit_entries(via="job") == []


@both_drivers
async def test_an_envelope_without_a_signature_is_rejected_when_app_key_is_set(build: Build) -> None:
    await build()
    job_id = await shop().RecordRun.dispatch(label="x")
    await tamper(job_id, {"signature": None})
    await assert_rejected(job_id)


@both_drivers
async def test_rotating_app_key_rejects_the_envelopes_signed_with_the_old_one(build: Build) -> None:
    await build()
    job_id = await shop().RecordRun.dispatch(label="x")
    configure_settings(get_settings().model_copy(update={"app_key": SecretStr("another-key-at-least-32-bytes-long!!")}))
    await assert_rejected(job_id)


@both_drivers
async def test_the_delivery_state_is_not_signed(build: Build) -> None:
    await build()
    job_id = await shop().RecordRun.dispatch(label="x")
    await tamper(job_id, {"attempt": 1, "not_before": 0})
    assert await run_pending() == 1
    assert (await status_of(job_id)).state == "succeeded"


@both_drivers
async def test_without_app_key_envelopes_are_unsigned_and_run(build: Build) -> None:
    await build(["database", "audit", "jobs"], app_key=None)
    job_id = await shop().RecordRun.dispatch(label="outside")
    async with context(actor=SYSTEM, org=None):
        await shop().RecordRun.dispatch(label="inside")
    assert [e.signature for e in await queued()] == [None, None]
    assert await run_pending() == 2
    assert [(r.actor.id, r.inputs["label"]) for r in shop().runs] == [("dispatch", "outside"), ("test", "inside")]
    assert (await status_of(job_id)).state == "succeeded"


# --- progress and status ------------------------------------------------------------------------


@both_drivers
async def test_progress_is_visible_in_the_status_while_the_job_runs(build: Build) -> None:
    await build()
    job_id = await shop().ImportRows.dispatch()
    worker = asyncio.create_task(run_pending())
    await asyncio.wait_for(shop().controls.reached.wait(), 5)
    status = await status_of(job_id)
    assert (status.state, status.done, status.total, status.note) == ("running", 4000, 20000, "rows")
    shop().controls.release.set()
    assert await asyncio.wait_for(worker, 5) == 1
    status = await status_of(job_id)
    assert (status.state, status.done, status.total) == ("succeeded", 4000, 20000)


async def test_progress_outside_a_running_job_is_a_configuration_error_with_jobs_on(build: Build) -> None:
    await build()
    assert get_hooks().jobs is not None
    with pytest.raises(ConfigurationError, match="progress is only available inside a running job"):
        await Context(actor=SYSTEM, organization_id=None).progress(1, 10, "step")
    with pytest.raises(ConfigurationError, match="progress is only available inside a running job"):
        async with context(actor=SYSTEM, org=None) as ctx:
            await ctx.progress(1)


@both_drivers
async def test_a_finished_status_expires_after_the_retention(build: Build, clock: Clock) -> None:
    await build()
    job_id = await shop().RecordRun.dispatch(label="x")
    await run_pending()
    clock.advance(get_settings().job_status_retention - 1)
    assert (await status_of(job_id)).state == "succeeded"
    clock.advance(1)
    assert await runtime().driver.get_status(job_id) is None


@both_drivers
async def test_a_queued_status_does_not_expire(build: Build, clock: Clock) -> None:
    await build()
    job_id = await shop().RecordRun.dispatch(label="x", delay=10 * 86_400)
    clock.advance(get_settings().job_status_retention + 1)
    assert (await status_of(job_id)).state == "queued"


# --- what a run reads back (rung 6: the worker's CPU per job) -----------------------------------


class CountingReads:
    """Wraps a driver and counts its status reads: a running job's status is written only by the worker
    holding its delivery (fenced), so that worker never needs to read back what it wrote."""

    def __init__(self, inner: object) -> None:
        self.inner = inner
        self.reads = 0

    async def get_status(self, job_id: str) -> JobStatus | None:
        self.reads += 1
        return await self.inner.get_status(job_id)  # type: ignore[attr-defined]

    def __getattr__(self, name: str) -> object:
        return getattr(self.inner, name)


def count_reads() -> CountingReads:
    jobs = runtime()
    counting = CountingReads(jobs.driver)
    jobs.driver = counting  # type: ignore[assignment]
    return counting


@both_drivers
async def test_a_job_that_succeeds_reads_its_status_once_before_it_runs(build: Build, clock: Clock) -> None:
    await build()
    job_id = await shop().RecordRun.dispatch(label="x")
    counting = count_reads()
    assert await run_pending() == 1
    assert counting.reads == 1  # the read that builds the "running" status; the ack reuses it
    status = await status_of(job_id)
    assert (status.state, status.attempts, status.error, status.finished_at) == ("succeeded", 1, None, clock.now)


@both_drivers
async def test_progress_reads_no_status_and_the_success_keeps_it(build: Build) -> None:
    await build()
    job_id = await shop().ImportRows.dispatch()
    counting = count_reads()
    worker = asyncio.create_task(run_pending())
    await asyncio.wait_for(shop().controls.reached.wait(), 5)
    assert counting.reads == 1
    status = await runtime().driver.get_status(job_id)
    assert status is not None and (status.state, status.done, status.note) == ("running", 4000, "rows")
    shop().controls.release.set()
    assert await asyncio.wait_for(worker, 5) == 1
    assert counting.reads == 2  # the one above, by this test
    status = await status_of(job_id)
    assert (status.state, status.attempts, status.done, status.total, status.note) == ("succeeded", 1, 4000, 20000, "rows")


@both_drivers
async def test_progress_from_an_earlier_attempt_is_kept_when_a_retry_succeeds(build: Build, clock: Clock) -> None:
    await build()
    calls: list[int] = []

    async def handle(self: object, ctx: Context) -> None:
        calls.append(1)
        if len(calls) == 1:
            await ctx.progress(10, 100, "a")
            raise RuntimeError("first attempt")

    flaky = shop().Flaky
    original = flaky.handle
    flaky.handle = handle
    try:
        job_id = await flaky.dispatch()
        assert await run_pending() == 1
        status = await status_of(job_id)
        assert (status.state, status.done, status.note) == ("retrying", 10, "a")
        clock.advance(100)
        assert await run_pending() == 1
    finally:
        flaky.handle = original
    status = await status_of(job_id)
    assert (status.state, status.attempts, status.done, status.total, status.note, status.error, status.finished_at) == (
        "succeeded", 2, 10, 100, "a", None, clock.now,
    )  # fmt: skip


async def deliver_again(clock: Clock) -> Envelope:
    """Let the running ImportRows job's delivery lapse and take it again, as a second worker would."""
    clock.advance(registry["import_rows"].action_cls.timeout + get_settings().job_visibility_margin + 1)
    again = await runtime().driver.reserve(["default"], wait=0)
    assert again is not None
    return again


@both_drivers
async def test_a_stale_worker_acks_nothing_over_the_new_holders_status(build: Build, clock: Clock) -> None:
    await build()
    job_id = await shop().ImportRows.dispatch()
    worker = asyncio.create_task(run_pending())
    await asyncio.wait_for(shop().controls.reached.wait(), 5)
    again = await deliver_again(clock)
    holder = replace(await status_of(job_id), state="running", attempts=2, done=1, note="other")
    assert await runtime().driver.update_status(again, holder)
    shop().controls.release.set()
    await asyncio.wait_for(worker, 5)  # the stale worker's ack is fenced out
    status = await status_of(job_id)
    assert (status.state, status.attempts, status.done, status.note) == ("running", 2, 1, "other")


@both_drivers
async def test_a_stale_workers_progress_is_not_stored_nor_acked(build: Build, clock: Clock) -> None:
    await build()
    calls: list[int] = []

    async def handle(self: object, ctx: Context) -> None:
        calls.append(1)
        await ctx.progress(1, 10, "one")
        shop().controls.reached.set()
        await shop().controls.release.wait()
        await ctx.progress(9, 10, "late")  # the delivery has lapsed: fenced out

    rows = shop().ImportRows
    original = rows.handle
    rows.handle = handle
    try:
        job_id = await rows.dispatch()
        worker = asyncio.create_task(run_pending())
        await asyncio.wait_for(shop().controls.reached.wait(), 5)
        again = await deliver_again(clock)
        shop().controls.release.set()
        await asyncio.wait_for(worker, 5)
    finally:
        rows.handle = original
    status = await status_of(job_id)
    assert (status.state, status.done, status.note) == ("running", 1, "one")  # neither "late" nor "succeeded"
    assert await runtime().driver.ack(again, status=replace(status, state="succeeded", finished_at=clock.now))
    assert (await status_of(job_id)).state == "succeeded"


class OutOfOrder:
    """Wraps a driver: each progress write is stored at once, but the earlier ones resume their caller later."""

    def __init__(self, inner: object) -> None:
        self.inner = inner
        self.stored: list[JobStatus] = []

    async def update_status(self, envelope: Envelope, status: JobStatus) -> bool:
        done = await self.inner.update_status(envelope, status)  # type: ignore[attr-defined]
        if done:
            self.stored.append(status)
        if status.done is not None:
            await asyncio.sleep(0.01 * (10 - status.done))
        return done

    def __getattr__(self, name: str) -> object:
        return getattr(self.inner, name)


@both_drivers
async def test_concurrent_progress_leaves_the_ack_with_the_stored_progress(build: Build) -> None:
    await build()

    async def handle(self: object, ctx: Context) -> None:
        await asyncio.gather(*(ctx.progress(n, 10, f"step {n}") for n in range(1, 6)))

    jobs = runtime()
    wrapped = OutOfOrder(jobs.driver)
    jobs.driver = wrapped  # type: ignore[assignment]
    rows = shop().ImportRows
    original = rows.handle
    rows.handle = handle
    try:
        job_id = await rows.dispatch()
        assert await run_pending() == 1
    finally:
        rows.handle = original
    status = await status_of(job_id)
    last = wrapped.stored[-1]  # what was stored when the job finished
    assert (status.state, status.done, status.note) == ("succeeded", last.done, last.note)


@both_drivers
async def test_a_failing_job_is_logged_without_its_message(build: Build) -> None:
    """LOG_EXCEPTION_MESSAGES is off by default: the class and the raising frame are logged, the message is not."""
    await build()
    await shop().AlwaysFails.dispatch()
    with log_output() as out:
        await run_pending()
    assert len(out.tracebacks()) == 3  # every failed attempt
    out.assert_withheld("secret detail of a failure", "RuntimeError", 'jobshop.py", line')
