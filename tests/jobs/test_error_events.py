"""A job that finally fails is one ERROR line and one error event; a retry, a denial and a stale delivery are neither."""

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest

from bast._context import Actor, context
from bast.actions import registry
from bast.actors import ActorRef
from bast.auth import User
from bast.auth.models import UserRole
from bast.error_reports import ErrorEvent
from bast.jobs import run_pending
from bast.jobs.envelope import Envelope, sign
from bast.jobs.runner import run_one
from bast.jobs.runtime import runtime
from bast.organizations import Membership, Organization
from bast.settings import get_settings
from tests.jobs.conftest import SYSTEM, Build, Clock, audit_entries, both_drivers, make_user, shop
from tests.support.error_reports import Events, reported

MARK = "s3cret-mark"
SECRET_DETAIL = "secret detail"  # in the messages of the job shop's errors
REPORTING = {"error_reporters": ["memory"], "error_reports_window": 0}


class Case:
    """The job shop, reporting its errors, and what it logged and sent."""

    def __init__(self, build: Build, events: Events, caplog: pytest.LogCaptureFixture, clock: Clock) -> None:
        self.build, self.events, self.caplog, self.clock = build, events, caplog, clock

    async def app(self, *features: str, **settings: Any) -> None:
        await self.build(features or ("database", "auth", "audit", "jobs"), **{**REPORTING, **settings})

    def sent(self) -> list[ErrorEvent]:
        return self.events.sent()

    def lines(self) -> list[str]:
        return [r.getMessage() for r in self.caplog.records if r.name == "bast.jobs" and r.levelno >= logging.ERROR]


@pytest.fixture
async def case(build: Build, clock: Clock, caplog: pytest.LogCaptureFixture) -> AsyncIterator[Case]:
    with reported() as events:
        yield Case(build, events, caplog, clock)


def envelope(name: str, *, job_id: str = "made", signed: bool = True, **values: Any) -> Envelope:
    """An envelope another app could have queued."""
    now = runtime().clock()
    given: dict[str, Any] = {
        "inputs": {"label": MARK}, "actor": ActorRef(type="system", id="dispatch", organization_id=None),
        "organization_id": None, "max_retries": 3, "timeout": 30, "enqueued_at": now, "not_before": now, **values,
    }  # fmt: skip
    made = Envelope(job_id=job_id, name=name, queue="default", **given)
    return sign(made) if signed else made


# --- one event at the final failure -----------------------------------------------------------------


@both_drivers
async def test_a_job_that_fails_three_times_is_one_event(case: Case) -> None:
    await case.app()
    job_id = await shop().AlwaysFails.dispatch()
    assert await run_pending() == 3
    [event] = case.sent()
    assert (event.job, event.job_id, event.attempt, event.door, event.type) == (
        "always_fails", job_id, 3, "job", "RuntimeError",
    )  # fmt: skip
    assert event.action == "always_fails" and event.exceptions[0].frames[-1].function == "handle"
    assert len(case.lines()) == 3  # the log still has every attempt
    assert SECRET_DETAIL not in repr(event)


async def test_a_job_stopped_by_an_ai_fault_is_one_event(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    """The AI call logs each fault, and raises an error of Bast's own: only the parked job is reported."""
    from bast.ai.usage_store import DatabaseUsage

    class Broken(DatabaseUsage):
        def __init__(self) -> None: ...

        async def _limit_for(self, organization_id: int | None) -> Any:
            raise KeyError(MARK)

    async def handle(self: Any, ctx: Any) -> None:
        await Broken().check(None)

    await case.app()
    monkeypatch.setattr(shop().AlwaysFails, "handle", handle)
    await shop().AlwaysFails.dispatch()
    assert await run_pending() == 3
    [event] = case.sent()
    assert (event.logger, event.job, event.attempt) == ("bast.jobs", "always_fails", 3)
    assert [each.type for each in event.exceptions] == ["BastError", "KeyError"]


async def test_a_job_that_succeeds_on_its_second_try_is_no_event(case: Case) -> None:
    await case.app()
    shop().controls.failures = 1
    await shop().Flaky.dispatch()
    assert await run_pending() == 1
    case.clock.advance(5)
    assert await run_pending() == 1
    assert len(case.lines()) == 1 and case.sent() == []


async def test_a_jobs_message_is_sent_only_when_the_app_asks_for_messages(case: Case) -> None:
    """The log has the message too, in its traceback: unlike an error that is logged by its class alone."""
    await case.app(error_reports_include=["exception_messages"])
    await shop().AlwaysFails.dispatch()
    await run_pending()
    [event] = case.sent()
    assert SECRET_DETAIL in str(event.exceptions[0].message)


# --- the failures that no attempt's error line tells of ---------------------------------------------


async def _attempts_exhausted(case: Case) -> None:
    await case.app()
    await shop().RecordRun.dispatch(label=MARK)
    margin = registry["record_run"].action_cls.timeout + get_settings().job_visibility_margin
    for _ in range(4):  # each worker takes it and dies: never settled
        assert await runtime().driver.reserve(["default"], wait=0) is not None
        case.clock.advance(margin)


async def _feature_off(case: Case) -> None:
    await case.app()
    await runtime().enqueue(envelope("needs_organizations"))


async def _unknown_job(case: Case) -> None:
    await case.app()
    await runtime().enqueue(envelope(MARK))


async def _actor_not_resolvable(case: Case) -> None:
    await case.app()
    ref = ActorRef(type="user", id="1", organization_id=5)
    await runtime().enqueue(envelope("record_run", actor=ref, organization_id=5))


async def _inputs_no_longer_valid(case: Case) -> None:
    await case.app()
    await runtime().enqueue(envelope("record_run", inputs={"label": [MARK]}))


async def _sealed_inputs_do_not_open(case: Case) -> None:
    await case.app()
    await runtime().enqueue(envelope("record_run", sealed=MARK))


async def _record_gone(case: Case) -> None:
    await case.app()
    await shop().TouchUser.dispatch(user_id=999)


async def _invalid_input_in_run(case: Case) -> None:
    await case.app()
    await shop().RefusesInAGroup.dispatch(shape="invalid")


async def _configuration_in_run(case: Case) -> None:
    await case.app()
    await shop().ReadOnlyWriter.dispatch(email=f"{MARK}@x.io")


async def _not_retryable(case: Case) -> None:
    await case.app()
    await shop().RefusedForGood.dispatch()


@pytest.mark.parametrize(
    "queue,job,error,has_frames",
    [
        (_attempts_exhausted, "record_run", "AttemptsExhausted", False),
        (_feature_off, "needs_organizations", "ConfigurationError", False),
        (_unknown_job, "unknown", "ConfigurationError", False),
        (_actor_not_resolvable, "record_run", "ConfigurationError", True),
        (_inputs_no_longer_valid, "record_run", "InvalidInput", False),
        (_sealed_inputs_do_not_open, "record_run", "InvalidInput", False),
        (_record_gone, "touch_user", "NotFound", True),
        (_invalid_input_in_run, "refuses_in_a_group", "InvalidInput", True),
        (_configuration_in_run, "read_only_writer", "ConfigurationError", True),
        (_not_retryable, "refused_for_good", "Refused", True),
    ],
)
async def test_each_final_failure_is_one_error_line_and_one_event(
    case: Case, queue: Callable[[Case], Awaitable[None]], job: str, error: str, has_frames: bool
) -> None:
    await queue(case)
    assert await run_pending() == 1
    [event] = case.sent()
    assert (event.job, event.type, event.door) == (job, error, "job")
    [line] = case.lines()
    assert line == f"Job {job} (id {event.job_id}) failed and will not be retried: {error}"
    assert any(each.frames for each in event.exceptions) == has_frames
    for secret in (MARK, SECRET_DETAIL):
        assert secret not in repr(event) and secret not in case.caplog.text


# --- what is not an error ----------------------------------------------------------------------------


async def _deactivated(case: Case) -> None:
    await case.app()
    ada = await make_user("ada@x.io")
    await shop().RecordRun.dispatch(label=MARK, actor=ada)
    async with context(actor=SYSTEM, org=None):
        user = await User.find_or_fail(int(ada.id or 0))
        user.is_active = False
        await user.save()


async def _policy_refuses(case: Case) -> None:
    await case.app()
    ada = await make_user("ada@x.io")
    await shop().RecordRun.dispatch(label=MARK, actor=ada)
    async with context(actor=SYSTEM, org=None):
        for row in await UserRole.where(user_id=int(ada.id or 0)).get():
            await row.delete()


async def _left_the_organization(case: Case) -> None:
    await case.app("database", "auth", "organizations", "audit", "jobs")
    ada = await make_user("ada@x.io", roles=())
    async with context(actor=SYSTEM, org=None):
        org = Organization(name="Acme", slug="acme")
        await org.save()
        membership = Membership(user_id=int(ada.id or 0), organization_id=org.id, role="editor")
        await membership.save()
    actor = Actor(type="user", id=ada.id, roles=frozenset({"editor"}))
    async with context(actor=actor, org=org.id):
        await shop().RecordRun.dispatch(label=MARK)
    async with context(actor=SYSTEM, org=None):
        await (await Membership.find_or_fail(membership.id)).delete()


@pytest.mark.parametrize("queue", [_deactivated, _policy_refuses, _left_the_organization])
async def test_a_denied_job_is_no_error_and_no_event(case: Case, queue: Callable[[Case], Awaitable[None]]) -> None:
    await queue(case)
    assert await run_pending() == 1
    assert [each.state for each in await runtime().driver.parked()] == ["denied"]
    assert case.lines() == [] and case.sent() == []


async def test_a_forged_envelope_puts_none_of_its_text_in_the_log_or_the_event(case: Case) -> None:
    await case.app()
    with case.caplog.at_level(logging.DEBUG, logger="bast.jobs"):
        await runtime().driver.push(envelope(MARK, job_id=f"{MARK}-id", signed=False))
        assert await run_pending() == 1
    [event] = case.sent()
    assert (event.type, event.job, event.job_id) == ("EnvelopeRejected", None, None)
    assert case.lines() == ["A job with a missing or wrong signature was refused: EnvelopeRejected"]
    assert MARK not in case.caplog.text and MARK not in repr(event)


async def test_an_unknown_job_id_is_one_line_in_the_log(case: Case) -> None:
    """Without APP_KEY envelopes are not signed: whoever can write to the queue chooses the id."""
    await case.app("database", "audit", "jobs", app_key=None)
    await runtime().driver.push(envelope("nothing", job_id="a\nERROR forged line", signed=False))
    assert await run_pending() == 1
    assert "\n" not in case.lines()[0] and "\n" not in str(case.sent()[0].job_id)


@both_drivers
async def test_a_stale_delivery_adds_no_line(case: Case) -> None:
    await _attempts_exhausted(case)
    stalled = await runtime().driver.reserve(["default"], wait=0)  # out of attempts, then stalls
    assert stalled is not None and stalled.attempt == 4
    case.clock.advance(registry["record_run"].action_cls.timeout + get_settings().job_visibility_margin)
    assert await run_pending() == 1  # another worker parks it
    await run_one(runtime().driver, stalled)
    assert len(case.lines()) == 1 and len(case.sent()) == 1
    assert len(await audit_entries(via="job")) == 1


# --- the errors around a job ---------------------------------------------------------------------------


async def test_a_job_that_could_not_be_queued_is_an_event_with_frames(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    await case.app()

    async def refuse(envelope: Envelope) -> bool:
        raise ConnectionError(f"redis://:{MARK}@host")

    monkeypatch.setattr(runtime(), "enqueue", refuse)
    async with context(actor=SYSTEM, org=None):
        await shop().RecordRun.dispatch(label="x")
    [event] = case.sent()
    assert (event.type, event.job) == ("ConnectionError", "record_run")
    assert event.exceptions[0].frames[-1].function == "refuse"
    assert MARK not in repr(event) and MARK not in case.caplog.text
