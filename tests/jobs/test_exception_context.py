"""A refusal of a job's inputs keeps no earlier error: `from None` inside an `except` still leaves it in
`__context__`, and a `ValidationError` holds the values, secrets included."""

import dataclasses
from typing import Any

import pytest

from bast import Context, Job
from bast.actions import spec_for
from bast.errors import ConfigurationError, InvalidInput
from bast.jobs import daily, runner
from bast.jobs.envelope import sign
from bast.jobs.runtime import runtime
from bast.jobs.schedule import Schedule, check_schedule
from bast.pipeline import run_action
from tests.jobs.conftest import SYSTEM, Build, shop

SECRET_VALUE = ["hunter2-do-not-keep"]  # a list where a string is expected: refused, with the value in the error


def assert_unchained(error: BaseException) -> None:
    assert [error.__cause__, error.__context__] == [None, None]


async def test_dispatch_refuses_inputs_without_keeping_the_validation_error(build: Build) -> None:
    await build()
    with pytest.raises(InvalidInput) as raised:
        await shop().RecordRun.dispatch(label=SECRET_VALUE)
    assert_unchained(raised.value)
    assert raised.value.details


async def test_run_action_refuses_inputs_without_keeping_the_validation_error(build: Build) -> None:
    await build()
    with pytest.raises(InvalidInput) as raised:
        await run_action(
            spec_for(shop().RecordRun), {"label": SECRET_VALUE}, actor=SYSTEM, organization_id=None, via="job"
        )
    assert_unchained(raised.value)
    assert raised.value.details


def test_a_schedule_entrys_refused_inputs_are_not_kept(fresh_process: None) -> None:
    class SendReport(Job):
        """Send a report."""

        policy = "authenticated"

        async def handle(self, ctx: Context, region: str) -> None:
            return None

    entry = Schedule("report", SendReport, daily("06:00"), inputs={"region": SECRET_VALUE})
    with pytest.raises(ConfigurationError, match="inputs are not accepted") as raised:
        check_schedule([entry], frozenset({"jobs"}))
    assert_unchained(raised.value)


async def test_a_failure_to_park_refused_inputs_does_not_carry_them(
    build: Build, monkeypatch: pytest.MonkeyPatch
) -> None:
    await build()
    await shop().RecordRun.dispatch(label="fine")
    jobs = runtime()
    envelope = await jobs.driver.reserve(["default"], wait=0)
    assert envelope is not None

    async def queue_down(*args: Any) -> None:
        raise RuntimeError("the queue is down")

    monkeypatch.setattr(runner, "_park_audited", queue_down)
    tampered = sign(dataclasses.replace(envelope, inputs={"label": SECRET_VALUE}))
    with pytest.raises(RuntimeError, match="queue is down") as raised:
        await runner.run_one(jobs.driver, tampered, clock=jobs.clock)
    assert_unchained(raised.value)
