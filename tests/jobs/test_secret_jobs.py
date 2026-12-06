"""Jobs with secret inputs (a hidden field of a model input, or a pydantic `SecretStr`/`SecretBytes`):
the envelope stores a public copy with "[redacted]" in their place and the real values sealed with a
key from APP_KEY; the worker opens them and the job gets the real values. Without APP_KEY such a job
is refused, and sealed inputs that do not open park the job, never run it."""

import json
import re
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel, Secret, SecretStr

from bast import Context, Job
from bast._context import Actor, context
from bast.actors import ref_of
from bast.auth import issue_access_token
from bast.errors import ConfigurationError, InvalidInput
from bast.jobs import run_pending
from bast.jobs.drivers.memory import MemoryDriver
from bast.jobs.envelope import Envelope, JobStatus, sign
from bast.jobs.job import queue_as
from bast.jobs.runtime import runtime
from bast.jobs.schedule import Schedule, check_schedule
from bast.jobs.sealed import seal
from bast.settings import configure_settings, get_settings
from tests.jobs.conftest import (
    SYSTEM, Build, Clock, audit_entries, both_drivers, cli_run, env_for, make_user, nothing_stored, queued,
    redis_only, shop, tamper,
)  # fmt: skip

KEY = "real-key-123"
PIN = "4921-pin"
NO_AUTH = ("database", "audit", "jobs")


async def stored_text() -> str:
    """Everything the queue holds, as stored: every envelope (ready, delayed, in flight, parked) and
    every status, read straight from the driver's storage (Redis keys, or the memory driver's maps)."""
    queue = runtime().driver
    if isinstance(queue, MemoryDriver):
        ready = list(queue._ready.values())  # pyright: ignore[reportPrivateUsage]
        in_flight = [text for text, _ in queue._in_flight.values()]  # pyright: ignore[reportPrivateUsage]
        parked = [text for text, _ in queue._parked.values()]  # pyright: ignore[reportPrivateUsage]
        statuses = [repr(status) for status, _ in queue._statuses.values()]  # pyright: ignore[reportPrivateUsage]
        return "\n".join([*ready, *in_flight, *parked, *statuses])
    from bast.jobs.drivers.redis import RedisDriver

    assert isinstance(queue, RedisDriver)
    redis = queue.redis
    parts: list[str] = []
    async for raw_key in redis.scan_iter(match=f"{queue.prefix}*"):
        key = raw_key.decode() if isinstance(raw_key, bytes) else str(raw_key)
        kind = await redis.type(key)  # pyright: ignore[reportUnknownMemberType]
        kind = kind.decode() if isinstance(kind, bytes) else str(kind)
        if kind == "hash":
            values: Any = await redis.hgetall(key)  # pyright: ignore[reportGeneralTypeIssues]
            parts += [_text(v) for v in values.values()]
        elif kind == "zset":
            parts += [_text(v) for v in await redis.zrange(key, 0, -1)]
        elif kind == "list":
            parts += [_text(v) for v in await redis.lrange(key, 0, -1)]  # pyright: ignore[reportGeneralTypeIssues]
        elif kind == "set":
            parts += [_text(v) for v in await redis.smembers(key)]  # pyright: ignore[reportGeneralTypeIssues]
        elif kind == "string":
            parts.append(_text(await redis.get(key)))
    return "\n".join(parts)


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


async def stored_envelope(job_id: str) -> Envelope:
    """The job's envelope as the queue holds it now, waiting or parked."""
    queue = runtime().driver
    if isinstance(queue, MemoryDriver):
        text = queue._ready.get(job_id) or queue._parked[job_id][0]  # pyright: ignore[reportPrivateUsage]
        return Envelope.from_json(text)
    from bast.jobs.drivers.redis import RedisDriver

    assert isinstance(queue, RedisDriver)
    text = await queue.redis.hget(queue.job_key(job_id), "envelope")  # pyright: ignore[reportGeneralTypeIssues]
    return Envelope.from_json(text)


def assert_sealed_at_rest(text: str, envelope: Envelope, *, field: str = "api_key", secret: str = KEY) -> None:
    assert secret not in text
    assert envelope.sealed is not None
    assert secret not in envelope.to_json()
    assert f'"{field}":"[redacted]"' in envelope.to_json()


def recorded(job: str) -> list[dict[str, Any]]:
    return [run.inputs for run in shop().runs if run.job == job]


# --- the job gets the real values ------------------------------------------------------------------


@both_drivers
async def test_secret_str_job_receives_the_real_value(build: Build) -> None:
    await build()
    await shop().UsesApiKey.dispatch(api_key=KEY, label="x")
    assert await run_pending() == 1
    assert recorded("uses_api_key") == [{"api_key": KEY, "label": "x"}]  # not "**********"


@both_drivers
async def test_hidden_field_job_receives_the_real_value(build: Build) -> None:
    await build()
    job_id = await shop().SetsPin.dispatch(pad={"label": "front door", "pin": PIN})
    envelope = await stored_envelope(job_id)
    assert_sealed_at_rest(await stored_text(), envelope, field="pin", secret=PIN)
    assert envelope.inputs == {"pad": {"label": "front door", "pin": "[redacted]"}}
    assert await run_pending() == 1
    assert recorded("sets_pin") == [{"pin": PIN}]
    entries = await audit_entries(via="job")
    assert [(e.action, e.outcome, e.inputs) for e in entries] == [
        ("sets_pin", "succeeded", {"pad": {"label": "front door", "pin": "[redacted]"}})
    ]


async def test_secret_bytes_job_receives_the_same_bytes(build: Build) -> None:
    await build()
    token = "tök-\x00-MARKER-bytes".encode()
    job_id = await shop().UsesToken.dispatch(token=token)
    assert "MARKER" not in await stored_text()  # ASCII, so no JSON escaping can hide a clear copy
    assert (await stored_envelope(job_id)).inputs == {"token": "[redacted]"}
    assert await run_pending() == 1
    assert recorded("uses_token") == [{"token": token}]


async def test_secret_bytes_that_cannot_be_queued_faithfully_are_refused(build: Build) -> None:
    await build()
    with pytest.raises(InvalidInput) as raised:
        await shop().UsesToken.dispatch(token=b"\xff\xfe not utf-8")
    assert "\\xff" not in str(raised.value) and "not utf-8" not in str(raised.value)
    assert await nothing_stored()


@both_drivers
async def test_queue_as_seals_and_the_job_receives_the_real_value(build: Build) -> None:
    await build()
    done = await queue_as(shop().UsesApiKey, {"api_key": KEY, "label": "y"}, ref_of(SYSTEM, None))
    assert_sealed_at_rest(await stored_text(), await stored_envelope(done.job_id))
    assert await run_pending() == 1
    assert recorded("uses_api_key") == [{"api_key": KEY, "label": "y"}]


class Credentials(BaseModel):
    user: str
    password: SecretStr


async def test_secrets_inside_lists_models_and_generic_secrets_reach_the_job(build: Build) -> None:
    await build()
    seen: list[tuple[list[str], int, str, str]] = []

    class UsesBundle(Job):
        """Record the secrets it was given, wrapped every which way."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, keys: list[SecretStr], count: Secret[int], creds: Credentials) -> None:
            seen.append(
                ([k.get_secret_value() for k in keys], count.get_secret_value(), creds.user, creds.password.get_secret_value())
            )

    job_id = await UsesBundle.dispatch(keys=[KEY, "second-key"], count=42, creds={"user": "ada", "password": PIN})
    text = await stored_text()
    assert KEY not in text and "second-key" not in text and PIN not in text
    assert (await stored_envelope(job_id)).inputs == {
        "keys": "[redacted]", "count": "[redacted]", "creds": {"user": "ada", "password": "[redacted]"},
    }  # fmt: skip
    assert await run_pending() == 1
    assert seen == [([KEY, "second-key"], 42, "ada", PIN)]


async def test_secrets_in_an_int_keyed_dict_reach_the_job(build: Build) -> None:
    await build()
    job_id = await shop().UsesKeyMap.dispatch(by_id={1: KEY, 2: "second-key"})
    text = await stored_text()
    assert KEY not in text and "second-key" not in text and "**********" not in text
    assert (await stored_envelope(job_id)).inputs == {"by_id": "[redacted]"}
    assert await run_pending() == 1
    assert recorded("uses_key_map") == [{"by_id": {1: KEY, 2: "second-key"}}]


async def test_secrets_in_a_shape_that_cannot_be_queued_are_refused_never_masked(build: Build) -> None:
    await build()
    with pytest.raises(InvalidInput) as raised:
        await shop().UsesKeySet.dispatch(group=[KEY])
    assert KEY not in str(raised.value) and "SecretBytes" not in str(raised.value)
    assert await nothing_stored()
    assert recorded("uses_key_set") == []


# --- nothing in clear at rest ----------------------------------------------------------------------


@both_drivers
async def test_secret_never_stored_in_clear(build: Build, clock: Clock) -> None:
    await build()
    job_id = await shop().UsesApiKey.dispatch(api_key=KEY, label="x")
    envelope = await stored_envelope(job_id)
    assert_sealed_at_rest(await stored_text(), envelope)
    assert envelope.inputs == {"api_key": "[redacted]", "label": "x"}

    delayed = await shop().UsesApiKey.dispatch(api_key=KEY, label="later", delay=60)  # waiting
    assert_sealed_at_rest(await stored_text(), await stored_envelope(delayed))

    parked = await shop().AlwaysFailsWithSecret.dispatch(api_key=KEY)
    assert await run_pending() == 2  # the first one ran; the failing one is parked
    assert [s.id for s in await runtime().driver.parked()] == [parked]
    assert_sealed_at_rest(await stored_text(), await stored_envelope(parked))
    assert recorded("uses_api_key") == [{"api_key": KEY, "label": "x"}]

    clock.advance(60)
    assert await run_pending() == 1
    assert recorded("uses_api_key")[-1] == {"api_key": KEY, "label": "later"}


@both_drivers
async def test_job_without_secrets_has_no_sealed_field(build: Build) -> None:
    await build()
    job_id = await shop().RecordRun.dispatch(label="plain")
    envelope = await stored_envelope(job_id)
    assert envelope.sealed is None
    assert '"sealed"' not in envelope.to_json() and '"sealed"' not in await stored_text()
    assert envelope.inputs == {"label": "plain"}


async def test_the_audit_entry_of_a_run_holds_no_secret(build: Build) -> None:
    await build()
    await shop().UsesApiKey.dispatch(api_key=KEY, label="x")
    await run_pending()
    entries = await audit_entries(via="job")
    assert [(e.action, e.outcome, e.inputs) for e in entries] == [
        ("uses_api_key", "succeeded", {"api_key": "[redacted]", "label": "x"})
    ]


# --- no APP_KEY ------------------------------------------------------------------------------------


@both_drivers
async def test_no_app_key_refuses_secret_job(build: Build) -> None:
    await build(NO_AUTH, app_key=None)
    with pytest.raises(ConfigurationError, match="uses_api_key") as raised:
        await shop().UsesApiKey.dispatch(api_key=KEY, label="x")
    assert KEY not in str(raised.value)
    with pytest.raises(ConfigurationError):
        await shop().SetsPin.dispatch(pad={"label": "door", "pin": PIN})
    with pytest.raises(ConfigurationError):
        await queue_as(shop().UsesApiKey, {"api_key": KEY, "label": "x"}, ref_of(SYSTEM, None))
    assert await nothing_stored()

    job_id = await shop().RecordRun.dispatch(label="still queues")
    assert [e.job_id for e in await queued()] == [job_id]


async def test_no_app_key_refuses_a_secret_job_inside_a_context_before_it_is_queued(build: Build) -> None:
    await build(NO_AUTH, app_key=None)
    with pytest.raises(ConfigurationError):
        async with context(actor=SYSTEM, org=None):
            await shop().UsesApiKey.dispatch(api_key=KEY, label="x")
    assert await nothing_stored()


# --- sealed inputs that do not open ------------------------------------------------------------------


async def _unopenable(job_id: str) -> None:
    """Replace the job's sealed inputs with ones sealed for another job, signed again so the signature
    passes: what only the holder of APP_KEY could do, so the sealed text alone must be checked."""
    envelope = await stored_envelope(job_id)
    other = sign(replace(envelope, sealed=seal({"api_key": "x", "label": "x"}, name=envelope.name, job_id="other")))
    await tamper(job_id, {"sealed": other.sealed, "signature": other.signature})


async def _no_key_at_run_time(job_id: str) -> None:
    """The worker has no APP_KEY: nothing verifies, and nothing opens the sealed inputs."""
    configure_settings(get_settings().model_copy(update={"app_key": None}))


@both_drivers
@pytest.mark.parametrize("break_it", [_unopenable, _no_key_at_run_time], ids=["tampered", "no-key"])
async def test_unopenable_sealed_inputs_park_invalid_input(build: Build, break_it: Any) -> None:
    await build()
    job_id = await shop().UsesApiKey.dispatch(api_key=KEY, label="x")
    await break_it(job_id)
    assert await run_pending() == 1

    status = await runtime().driver.get_status(job_id)
    assert status is not None
    assert (status.state, status.attempts, status.error) == ("failed", 1, "InvalidInput")
    assert recorded("uses_api_key") == []  # the handler never ran
    assert await queued() == []
    entries = await audit_entries(via="job")
    assert [(e.action, e.outcome, e.error, e.inputs) for e in entries] == [
        ("uses_api_key", "failed", "InvalidInput", {"api_key": "[redacted]", "label": "x"})
    ]
    assert KEY not in await stored_text()


# --- retries ---------------------------------------------------------------------------------------


@both_drivers
async def test_retry_keeps_sealed_inputs(build: Build, clock: Clock) -> None:
    await build()
    shop().controls.failures = 1
    job_id = await shop().FlakySecret.dispatch(api_key=KEY)
    assert await run_pending() == 1
    status = await runtime().driver.get_status(job_id)
    assert status is not None and status.state == "retrying"
    assert_sealed_at_rest(await stored_text(), await stored_envelope(job_id))

    clock.advance(5)
    assert await run_pending() == 1
    assert recorded("flaky_secret") == [{"api_key": KEY}]


# --- the schedule ----------------------------------------------------------------------------------


async def test_schedule_with_secret_inputs_needs_app_key(build: Build) -> None:
    await build(NO_AUTH, app_key=None)
    entry = Schedule("keys", shop().UsesApiKey, "* * * * *", inputs={"api_key": KEY, "label": "x"})
    with pytest.raises(ConfigurationError, match="'keys'.*APP_KEY") as raised:
        check_schedule([entry], frozenset(NO_AUTH))
    assert KEY not in str(raised.value)
    plain = Schedule("plain", shop().RecordRun, "* * * * *", inputs={"label": "x"})
    assert check_schedule([plain], frozenset(NO_AUTH)) == (plain,)

    configure_settings(get_settings().model_copy(update={"app_key": SecretStr("k" * 32)}))
    assert check_schedule([entry], frozenset(NO_AUTH)) == (entry,)


# --- what is shown about a job -------------------------------------------------------------------


async def test_status_never_shows_the_secret(build: Build) -> None:
    app = await build()
    actor: Actor = await make_user("ada@example.com")
    async with context(actor=actor, org=None):
        job_id = await shop().UsesApiKey.dispatch(api_key=KEY, label="x")

    async def status_text() -> str:
        who = {"Authorization": f"Bearer {issue_access_token(int(actor.id or 0))}"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:  # pyright: ignore[reportArgumentType]
            response = await client.post("/api/jobs/status", json={"job_id": job_id}, headers=who)
        assert response.status_code == 200, response.text
        return response.text

    assert KEY not in await status_text()
    await run_pending()
    text = await status_text()
    assert json.loads(text)["state"] == "succeeded" and KEY not in text


@redis_only
async def test_jobs_failed_never_shows_the_secret(build: Build, clock: Clock, redis_url: str, project: Path) -> None:
    app = await build()
    clock.now = time.time()
    async with context(actor=SYSTEM, org=None):
        job_id = await shop().AlwaysFailsWithSecret.dispatch(api_key=KEY)
    await run_pending()
    statuses: list[JobStatus] = await runtime().driver.parked()
    assert [s.id for s in statuses] == [job_id]

    env = env_for(project, app.settings.database_url or "", redis_url=redis_url)
    code, out = await cli_run(project, env, "jobs:failed")
    assert code == 0, out
    assert re.search(rf"^{re.escape(job_id)} always_fails_with_secret failed RuntimeError", out, re.MULTILINE)
    assert KEY not in out
