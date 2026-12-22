"""`Job.dispatch`: inputs and policy checked at once, the job queued only once the dispatching
context commits (Review Focus 1), and never served by a door."""

import logging

import httpx
import pytest

from bast import Bast, InvalidInput, NotFound, PolicyDenied
from bast._context import Context, context
from bast.actions import registry
from bast.actors import ActorRef
from bast.errors import ConfigurationError
from bast.hooks import get_hooks
from bast.jobs import run_pending
from bast.jobs.envelope import verify
from bast.jobs.job import queue_as
from bast.jobs.runtime import runtime
from bast.pipeline import run_action
from tests.jobs.conftest import (
    SYSTEM, Build, Clock, audit_entries, both_drivers, driver, make_user, nothing_stored, queued, shop,
)  # fmt: skip


@both_drivers
async def test_a_job_queued_by_an_action_that_then_fails_is_never_queued(build: Build) -> None:
    await build()
    ada = await make_user("ada@x.io")
    with pytest.raises(RuntimeError):
        await run_action(
            registry["place_order"], {"label": "x", "fail": True}, actor=ada, organization_id=None, via="internal"
        )
    assert await nothing_stored()  # no job, and no status either
    assert await run_pending() == 0
    assert shop().runs == []


@both_drivers
async def test_a_job_queued_by_a_rolled_back_context_is_never_queued(build: Build) -> None:
    await build()
    job_ids: list[str] = []
    with pytest.raises(RuntimeError):
        async with context(actor=SYSTEM, org=None):
            job_ids.append(await shop().RecordRun.dispatch(label="x"))
            raise RuntimeError("roll back")
    assert len(job_ids) == 1  # the id was handed out
    assert await runtime().driver.get_status(job_ids[0]) is None
    assert await queued() == []


@both_drivers
async def test_a_job_queued_by_a_successful_action_runs_as_the_queuing_user(build: Build) -> None:
    await build()
    ada = await make_user("ada@x.io")
    job_id = await run_action(registry["place_order"], {"label": "hello"}, actor=ada, organization_id=None, via="rest")

    status = await runtime().driver.get_status(job_id)
    assert status is not None
    assert (status.state, status.name, status.queue, status.attempts) == ("queued", "record_run", "default", 0)
    assert status.queued_by == ActorRef(type="user", id=ada.id, organization_id=None)
    assert shop().runs == []  # queued, not run

    assert await run_pending() == 1
    [ran] = shop().runs
    assert (ran.actor, ran.via, ran.inputs) == (ada, "job", {"label": "hello"})

    entries = await audit_entries(via="job")
    assert [(e.action, e.actor_type, e.actor_id, e.outcome, e.inputs) for e in entries] == [
        ("record_run", "user", ada.id, "succeeded", {"label": "hello"})
    ]
    done = await runtime().driver.get_status(job_id)
    assert done is not None and (done.state, done.attempts, done.error) == ("succeeded", 1, None)
    assert await queued() == []


@both_drivers
async def test_a_read_only_action_cannot_queue_a_job_that_writes(build: Build) -> None:
    await build()
    ada = await make_user("ada@x.io")
    with pytest.raises(ConfigurationError, match="look_up_then_queue is read-only: it cannot queue record_run, which mutates"):
        await run_action(registry["look_up_then_queue"], {"label": "x"}, actor=ada, organization_id=None, via="rest")
    assert await nothing_stored()
    assert await run_pending() == 0
    # Refused like a write: audited even though the action does not audit its reads.
    assert [(e.action, e.outcome, e.error) for e in await audit_entries(via="rest")] == [
        ("look_up_then_queue", "failed", "ConfigurationError")
    ]


@both_drivers
async def test_a_read_only_action_may_queue_a_read_only_job(build: Build) -> None:
    await build()
    ada = await make_user("ada@x.io")
    job_id = await run_action(
        registry["look_up_then_queue"], {"label": "x", "read_only_job": True}, actor=ada, organization_id=None,
        via="rest",
    )  # fmt: skip
    status = await runtime().driver.get_status(job_id)
    assert status is not None and status.state == "queued"


@both_drivers
async def test_a_policy_refusal_at_dispatch_reaches_the_caller_and_queues_nothing(build: Build) -> None:
    await build()
    reader = await make_user("reader@x.io", roles=())
    with pytest.raises(PolicyDenied):
        await run_action(registry["place_order"], {"label": "x"}, actor=reader, organization_id=None, via="internal")
    assert await queued() == []
    assert await run_pending() == 0


@both_drivers
async def test_record_parameters_are_loaded_for_the_policy_at_dispatch(build: Build) -> None:
    await build()
    ada = await make_user("ada@x.io")
    async with context(actor=SYSTEM, org=None):
        await shop().TouchUser.dispatch(user_id=int(ada.id or 0))
    with pytest.raises(NotFound):
        async with context(actor=SYSTEM, org=None):
            await shop().TouchUser.dispatch(user_id=999_999)
    assert await run_pending() == 1
    assert [run.inputs for run in shop().runs] == [{"user": int(ada.id or 0)}]


@pytest.mark.parametrize("inputs", [{}, {"label": "x", "extra": 1}, {"label": ["not", "a", "string"]}])
async def test_invalid_inputs_raise_at_dispatch(build: Build, inputs: dict[str, object]) -> None:
    await build()
    with pytest.raises(InvalidInput):
        await shop().RecordRun.dispatch(**inputs)
    with pytest.raises(InvalidInput):
        async with context(actor=SYSTEM, org=None):
            await shop().RecordRun.dispatch(**inputs)
    assert await queued() == []


@both_drivers
async def test_outside_a_context_a_job_is_queued_at_once_as_a_system_actor(build: Build, clock: Clock) -> None:
    await build()
    job_id = await shop().RecordRun.dispatch(label="now")
    [envelope] = await queued()
    assert (envelope.job_id, envelope.actor, envelope.enqueued_at) == (
        job_id,
        ActorRef(type="system", id="dispatch", organization_id=None),
        clock.now,
    )
    assert len(job_id) >= 22  # secrets.token_urlsafe(16)
    assert await run_pending() == 1
    assert shop().runs[0].actor.id == "dispatch"


async def test_outside_a_context_an_explicit_actor_is_used(build: Build) -> None:
    await build()
    ada = await make_user("ada@x.io")
    await shop().RecordRun.dispatch(label="as ada", actor=ada)
    assert await run_pending() == 1
    assert shop().runs[0].actor == ada


async def test_inside_a_context_the_actor_cannot_be_chosen(build: Build) -> None:
    await build()
    ada = await make_user("ada@x.io")
    with pytest.raises(ConfigurationError, match="outside a context"):
        async with context(actor=SYSTEM, org=None):
            await shop().RecordRun.dispatch(label="x", actor=ada)


@both_drivers
async def test_a_delayed_job_waits_for_the_clock(build: Build, clock: Clock) -> None:
    await build()
    await shop().RecordRun.dispatch(label="later", delay=60)
    assert await run_pending() == 0
    clock.advance(59.9)
    assert await run_pending() == 0
    clock.advance(0.1)
    assert await run_pending() == 1


@both_drivers
async def test_a_failed_push_after_commit_is_logged_without_the_inputs(
    build: Build, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    await build()

    async def broken(envelope: object) -> None:
        raise ConnectionError("queue down")

    monkeypatch.setattr(driver(), "push", broken)
    with caplog.at_level(logging.ERROR, logger="bast.jobs"):
        async with context(actor=SYSTEM, org=None) as ctx:
            job_id = await shop().RecordRun.dispatch(label="top-secret-input")
            assert isinstance(ctx, Context)
    [record] = [r for r in caplog.records if r.name == "bast.jobs"]
    assert "record_run" in record.getMessage() and job_id in record.getMessage() and "'default'" in record.getMessage()
    assert "top-secret-input" not in caplog.text
    assert await runtime().driver.get_status(job_id) is None  # pushed with its status, or neither


async def test_jobs_are_not_served_over_rest_or_graphql(build: Build) -> None:
    app = await build()
    job_names = {name for name, spec in registry.items() if issubclass(spec.action_cls, shop().Job)}
    assert {"record_run", "flaky", "import_rows"} <= job_names
    assert not job_names & {spec.name for spec in app.specs}
    schema = app.graphql_schema.as_str()
    assert "recordRun" not in schema and "importRows" not in schema
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/record-run", json={"label": "x"})
    assert response.status_code in (404, 405)


async def test_a_job_class_always_requires_the_jobs_feature(build: Build) -> None:
    await build()
    assert registry["record_run"].requires == ("jobs",)
    assert registry["record_run"].internal is True


async def test_without_the_jobs_feature_dispatch_is_a_configuration_error(build: Build) -> None:
    app: Bast = await build(["database", "auth", "audit"])
    assert get_hooks().jobs is None
    assert "record_run" not in {spec.name for spec in app.specs}
    with pytest.raises(ConfigurationError, match="'jobs' feature"):
        await shop().RecordRun.dispatch(label="x")


@pytest.mark.parametrize("name", ["delay", "actor"])
def test_a_job_cannot_take_an_input_named_like_a_dispatch_argument(name: str) -> None:
    from bast import Context, Job

    namespace: dict[str, object] = {}
    source = f"""
class Clash(Job):
    \"\"\"Clash.\"\"\"

    policy = "public"

    async def handle(self, ctx: Context, {name}: int) -> None: ...
"""
    with pytest.raises(ConfigurationError, match=f"cannot take {name}"):
        exec(source, {"Job": Job, "Context": Context}, namespace)
    assert "clash" not in registry


@pytest.mark.parametrize("delay", [float("inf"), float("-inf"), float("nan"), -1])
async def test_a_delay_that_is_not_a_finite_non_negative_number_is_refused(build: Build, delay: float) -> None:
    await build()
    with pytest.raises(InvalidInput):
        await shop().RecordRun.dispatch(label="x", delay=delay)
    assert await queued() == []


@both_drivers
async def test_queue_as_uses_the_given_ref(build: Build, clock: Clock) -> None:
    await build(("database", "auth", "audit", "jobs", "organizations"))
    ref = ActorRef(type="system", id="schedule:x", organization_id=7)
    job_id = (await queue_as(shop().RecordRun, {"label": "tick"}, ref)).job_id
    [envelope] = await queued()
    assert (envelope.job_id, envelope.name, envelope.actor, envelope.organization_id) == (
        job_id, "record_run", ref, 7,
    )  # fmt: skip
    assert envelope.inputs == {"label": "tick"}
    assert (envelope.enqueued_at, envelope.not_before) == (clock.now, clock.now)
    assert verify(envelope)


@both_drivers
async def test_queue_as_rejects_bad_inputs(build: Build) -> None:
    await build()
    ref = ActorRef(type="system", id="schedule:x", organization_id=None)
    with pytest.raises(InvalidInput):
        await queue_as(shop().RecordRun, {"label": ["not", "a", "string"]}, ref)
    with pytest.raises(InvalidInput):
        await queue_as(shop().RecordRun, {}, ref)
    assert await queued() == []
    assert await nothing_stored()


async def test_queue_as_refuses_an_organization_when_the_feature_is_off(build: Build) -> None:
    await build()
    with pytest.raises(ConfigurationError, match="organizations"):
        await queue_as(shop().RecordRun, {"label": "x"}, ActorRef(type="system", id="schedule:x", organization_id=7))
    assert await queued() == []


async def test_without_the_jobs_feature_queue_as_is_a_configuration_error(build: Build) -> None:
    await build(["database", "auth", "audit"])
    ref = ActorRef(type="system", id="schedule:x", organization_id=None)
    with pytest.raises(ConfigurationError, match="'jobs' feature"):
        await queue_as(shop().RecordRun, {"label": "x"}, ref)


# The size cap (JOB_PAYLOAD_MAX_BYTES). RecordRun's inputs encode as {"label":"..."}: 12 bytes plus the label.
_WRAPPING = len('{"label":""}')


def test_the_payload_cap_defaults_to_one_mebibyte_and_refuses_less_than_a_kibibyte() -> None:
    from pydantic import ValidationError

    from bast.settings import Settings

    assert Settings().job_payload_max_bytes == 1_048_576
    with pytest.raises(ValidationError):
        Settings(job_payload_max_bytes=1023)


@both_drivers
async def test_inputs_exactly_at_the_cap_are_queued(build: Build) -> None:
    await build(job_payload_max_bytes=1024)
    label = "x" * (1024 - _WRAPPING)
    await shop().RecordRun.dispatch(label=label)
    [envelope] = await queued()
    assert envelope.inputs == {"label": label}


@both_drivers
async def test_inputs_one_byte_over_the_cap_are_refused_outside_a_context(build: Build) -> None:
    await build(job_payload_max_bytes=1024)
    label = "x" * (1025 - _WRAPPING)
    with pytest.raises(ConfigurationError) as raised:
        await shop().RecordRun.dispatch(label=label)
    message = str(raised.value)
    assert "record_run" in message and "1025 bytes" in message and "JOB_PAYLOAD_MAX_BYTES (1024)" in message
    assert label not in message  # never the inputs themselves
    assert await nothing_stored()


@both_drivers
async def test_the_cap_counts_a_secret_input_as_its_real_text(build: Build) -> None:
    """A secret is measured revealed (the inputs the job gets), not as its "[redacted]" public copy."""
    await build(job_payload_max_bytes=1024)
    secret = "k" * 1100  # the public copy is a few dozen bytes; the real inputs are over the cap
    with pytest.raises(ConfigurationError, match="JOB_PAYLOAD_MAX_BYTES") as raised:
        await shop().UsesApiKey.dispatch(api_key=secret, label="x")
    assert secret not in str(raised.value)
    assert await nothing_stored()


@both_drivers
async def test_the_cap_counts_utf8_bytes_not_characters(build: Build) -> None:
    await build(job_payload_max_bytes=1024)
    fits = "é" * ((1024 - _WRAPPING) // 2)  # two bytes each in UTF-8
    await shop().RecordRun.dispatch(label=fits)
    with pytest.raises(ConfigurationError, match="JOB_PAYLOAD_MAX_BYTES"):
        await shop().RecordRun.dispatch(label=fits + "é")
    assert [envelope.inputs for envelope in await queued()] == [{"label": fits}]


@both_drivers
async def test_an_action_that_queues_inputs_over_the_cap_fails_and_rolls_back(build: Build) -> None:
    await build(job_payload_max_bytes=1024)
    ada = await make_user("ada@x.io")
    with pytest.raises(ConfigurationError, match="JOB_PAYLOAD_MAX_BYTES"):
        await run_action(registry["place_order"], {"label": "x" * 2000}, actor=ada, organization_id=None, via="internal")
    assert await nothing_stored()
    assert await run_pending() == 0
    assert [e.outcome for e in await audit_entries(action="place_order")] == ["failed"]


@both_drivers
async def test_inputs_over_the_cap_are_refused_inside_a_context_before_anything_is_queued(build: Build) -> None:
    await build(job_payload_max_bytes=1024)
    with pytest.raises(ConfigurationError, match="JOB_PAYLOAD_MAX_BYTES"):
        async with context(actor=SYSTEM, org=None):
            await shop().RecordRun.dispatch(label="x" * 2000)
    assert await nothing_stored()


@both_drivers
async def test_queue_as_refuses_inputs_over_the_cap(build: Build) -> None:
    await build(job_payload_max_bytes=1024)
    ref = ActorRef(type="system", id="schedule:x", organization_id=None)
    with pytest.raises(ConfigurationError, match="JOB_PAYLOAD_MAX_BYTES"):
        await queue_as(shop().RecordRun, {"label": "x" * 2000}, ref)
    assert await nothing_stored()
    assert (await queue_as(shop().RecordRun, {"label": "x" * (1024 - _WRAPPING)}, ref)).queued


@both_drivers
async def test_a_job_s_own_payload_max_bytes_replaces_the_setting(build: Build) -> None:
    from bast.jobs import Job

    class Roomy(Job):
        """Take a large note."""

        policy = "jobs.anyone"
        payload_max_bytes = 4096

        async def handle(self, ctx: Context, note: str) -> None: ...

    class Tight(Job):
        """Take a small note."""

        policy = "jobs.anyone"
        payload_max_bytes = 16

        async def handle(self, ctx: Context, note: str) -> None: ...

    await build(job_payload_max_bytes=1024)
    await Roomy.dispatch(note="x" * 2000)  # over the setting, within its own cap
    with pytest.raises(ConfigurationError, match=r"over Tight\.payload_max_bytes \(16\)"):
        await Tight.dispatch(note="x" * 10)  # {"note":"xxxxxxxxxx"} is 21 bytes
    assert [envelope.name for envelope in await queued()] == ["roomy"]


@pytest.mark.parametrize("cap", [0, -1, 1.5, True, "1024"])
def test_payload_max_bytes_must_be_a_positive_whole_number(cap: object) -> None:
    from bast.jobs import Job

    with pytest.raises(ConfigurationError, match="payload_max_bytes must be a positive whole number"):
        type("BadCap", (Job,), {"__doc__": "Bad.", "policy": "jobs.anyone", "payload_max_bytes": cap})


async def test_refused_dispatch_inputs_are_field_to_messages(build: Build) -> None:
    await build()  # one shape for `InvalidInput.details` (17tnw2bv6up), as the doors answer it
    with pytest.raises(InvalidInput) as raised:
        await shop().RecordRun.dispatch(label=["not", "a", "string"], extra=1)
    assert raised.value.details == {"label": [{"code": "string_type", "message": "Input should be a valid string"}], "extra": [{"code": "extra_forbidden", "message": "Extra inputs are not permitted"}]}
