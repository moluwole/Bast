"""Jobs with secret inputs (a hidden field of a model input, or a pydantic `SecretStr`/`SecretBytes`):
the envelope stores a public copy with "[redacted]" in their place and the real values sealed with a
key from APP_KEY; the worker opens them and the job gets the real values. Without APP_KEY such a job
is refused, and sealed inputs that do not open park the job, never run it."""

import collections
import datetime as dt
import decimal
import enum
import fractions
import pathlib
import json
import logging
import re
import time
import uuid
from datetime import UTC, datetime
from dataclasses import replace
from pathlib import Path
from typing import Annotated, Any

import httpx
import pytest
from pydantic import (
    AnyUrl, BaseModel, PlainSerializer, RootModel, Secret, SecretStr, SerializerFunctionWrapHandler, computed_field,
    field_serializer, model_serializer,
)  # fmt: skip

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
from bast.jobs.scheduler import run_due
from bast.jobs.sealed import seal
from bast.settings import configure_settings, get_settings
from bast.testing import JobsFake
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
        "keys": ["[redacted]", "[redacted]"], "count": "[redacted]", "creds": {"user": "ada", "password": "[redacted]"},
    }  # fmt: skip  (redacted where each secret sits)
    assert await run_pending() == 1
    assert seen == [([KEY, "second-key"], 42, "ada", PIN)]


async def test_secrets_in_an_int_keyed_dict_reach_the_job(build: Build) -> None:
    await build()
    job_id = await shop().UsesKeyMap.dispatch(by_id={1: KEY, 2: "second-key"})
    text = await stored_text()
    assert KEY not in text and "second-key" not in text and "**********" not in text
    assert (await stored_envelope(job_id)).inputs == {"by_id": {"1": "[redacted]", "2": "[redacted]"}}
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


# --- secrets the field names do not show: sealed where they sit, never queued in clear or masked ----

type ApiKey = SecretStr
"""Used by two fields, pydantic moves the alias into the schema's `definitions`."""

MASK = "**********"


async def assert_nowhere(*secrets: str) -> None:
    """None of `secrets`, and no pydantic mask, is stored anywhere in the queue."""
    text = await stored_text()
    assert all(secret not in text for secret in secrets)
    assert MASK not in text


@both_drivers
async def test_a_reused_secret_type_alias_is_sealed_alone(build: Build) -> None:
    await build()
    seen: list[tuple[str, str]] = []

    class UsesAliasedKeys(Job):
        """Record two keys of an aliased secret type."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, key1: ApiKey, key2: ApiKey) -> None:
            seen.append((key1.get_secret_value(), key2.get_secret_value()))

    job_id = await UsesAliasedKeys.dispatch(key1="LEAK1", key2="LEAK2")
    await assert_nowhere("LEAK1", "LEAK2")
    envelope = await stored_envelope(job_id)
    assert envelope.sealed is not None and envelope.inputs == {"key1": "[redacted]", "key2": "[redacted]"}
    assert await run_pending() == 1
    assert seen == [("LEAK1", "LEAK2")]  # not the mask


@both_drivers
async def test_a_reused_secret_type_alias_is_sealed_beside_another_secret(build: Build) -> None:
    await build()
    seen: list[tuple[str, str, str]] = []

    class UsesAliasedAndOther(Job):
        """Record two keys of an aliased secret type and a plain SecretStr."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, key1: ApiKey, key2: ApiKey, other: SecretStr) -> None:
            seen.append((key1.get_secret_value(), key2.get_secret_value(), other.get_secret_value()))

    job_id = await UsesAliasedAndOther.dispatch(key1="LEAK1", key2="LEAK2", other="LEAK-OTHER")
    await assert_nowhere("LEAK1", "LEAK2", "LEAK-OTHER")
    assert (await stored_envelope(job_id)).inputs == {"key1": "[redacted]", "key2": "[redacted]", "other": "[redacted]"}
    assert await run_pending() == 1
    assert seen == [("LEAK1", "LEAK2", "LEAK-OTHER")]
    [entry] = await audit_entries(via="job")
    assert entry.inputs == {"key1": "[redacted]", "key2": "[redacted]", "other": "[redacted]"}


@both_drivers
@pytest.mark.parametrize("beside", [False, True], ids=["alone", "beside-another-secret"])
async def test_a_secret_object_in_a_free_form_dict_is_sealed_where_it_sits(build: Build, beside: bool) -> None:
    await build()
    seen: list[dict[str, Any]] = []

    class UsesOptions(Job):
        """Record free-form options, and a key when given one."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, options: dict[str, Any], api: SecretStr | None = None) -> None:
            seen.append({**options, "api": None if api is None else api.get_secret_value()})

    extra: dict[str, Any] = {"api": "LEAK-API"} if beside else {}
    job_id = await UsesOptions.dispatch(options={"stamp": SecretStr("LEAK3"), "region": "eu"}, **extra)
    await assert_nowhere("LEAK3", "LEAK-API")
    envelope = await stored_envelope(job_id)
    assert envelope.sealed is not None
    assert envelope.inputs == {
        "options": {"stamp": "[redacted]", "region": "eu"}, "api": "[redacted]" if beside else None,
    }  # fmt: skip
    assert await run_pending() == 1
    assert seen == [{"stamp": "LEAK3", "region": "eu", "api": "LEAK-API" if beside else None}]
    [entry] = await audit_entries(via="job")  # the worker sees a plain str there: the entry must not
    assert entry.outcome == "succeeded" and "LEAK3" not in repr(entry.inputs) and "LEAK-API" not in repr(entry.inputs)
    assert entry.inputs["options"] == {"stamp": "[redacted]", "region": "eu"}


async def test_a_secret_used_as_a_dict_key_is_refused_never_masked(build: Build) -> None:
    await build()

    class UsesKeyedSecrets(Job):
        """Take secrets as dict keys."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, by_key: dict[SecretStr, str]) -> None:
            return None

    with pytest.raises(InvalidInput) as raised:
        await UsesKeyedSecrets.dispatch(by_key={"LEAK-KEY": "v"})
    assert "LEAK-KEY" not in str(raised.value)
    assert await nothing_stored()


async def test_a_secret_whose_text_is_also_a_plain_input_is_refused(build: Build) -> None:
    await build()
    with pytest.raises(InvalidInput) as raised:
        await shop().UsesApiKey.dispatch(api_key="same-text-in-both", label="same-text-in-both")
    assert "same-text-in-both" not in str(raised.value)
    assert await nothing_stored()


# --- a None secret is no secret ----------------------------------------------------------------------


@both_drivers
async def test_an_optional_secret_given_none_needs_no_app_key_and_is_not_sealed(build: Build) -> None:
    await build(NO_AUTH, app_key=None)
    seen: list[Any] = []

    class MaybeKey(Job):
        """Record whether it was given a key."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, api_key: SecretStr | None = None, label: str = "") -> None:
            seen.append(api_key)

    left_out = await MaybeKey.dispatch(label="a")
    given_none = await MaybeKey.dispatch(api_key=None, label="b")
    for job_id in (left_out, given_none):
        envelope = await stored_envelope(job_id)
        assert envelope.sealed is None and envelope.inputs["api_key"] is None
    assert await run_pending() == 2
    assert seen == [None, None]

    with pytest.raises(ConfigurationError, match="APP_KEY"):
        await MaybeKey.dispatch(api_key=KEY, label="c")
    assert KEY not in await stored_text()


async def test_a_hidden_field_given_none_needs_no_app_key_and_is_not_redacted(build: Build) -> None:
    await build(NO_AUTH, app_key=None)
    seen: list[Any] = []
    pad_input = shop().PinPadInput

    class MaybePad(Job):
        """Record its pad and notes."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, notes: dict[str, str | None], pad: pad_input | None = None) -> None:  # type: ignore[valid-type]
            seen.append((notes, pad))

    job_id = await MaybePad.dispatch(notes={"pin": None, "label": "x"})  # `pin` is PinPad's hidden field
    envelope = await stored_envelope(job_id)
    assert envelope.sealed is None and envelope.inputs == {"notes": {"pin": None, "label": "x"}, "pad": None}
    assert await run_pending() == 1
    assert seen == [({"pin": None, "label": "x"}, None)]

    with pytest.raises(ConfigurationError):
        await MaybePad.dispatch(notes={}, pad={"label": "door", "pin": PIN})


async def test_an_optional_secret_given_none_is_not_sealed_with_app_key_either(build: Build) -> None:
    await build()

    class MaybeKeyToo(Job):
        """Take an optional key."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, api_key: SecretStr | None = None) -> None:
            return None

    envelope = await stored_envelope(await MaybeKeyToo.dispatch())
    assert envelope.sealed is None and '"sealed"' not in envelope.to_json()


# --- every place a secret job is shown or run ------------------------------------------------------

GRAPHQL_STATUS = "query ($id: String!) { jobStatus(jobId: $id) { id name state attempts done total note error created_at: createdAt finished_at: finishedAt } }"


@both_drivers
async def test_graphql_status_never_shows_the_secret(build: Build) -> None:
    app = await build()
    ada = await make_user("ada@example.com")
    async with context(actor=ada, org=None):
        job_id = await shop().AlwaysFailsWithSecret.dispatch(api_key=KEY)

    async def status() -> httpx.Response:
        who = {"Authorization": f"Bearer {issue_access_token(int(ada.id or 0))}"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:  # pyright: ignore[reportArgumentType]
            query = {"query": GRAPHQL_STATUS, "variables": {"id": job_id}}
            return await client.post("/graphql", json=query, headers=who)

    queued_answer = await status()
    assert queued_answer.json()["data"]["jobStatus"]["state"] == "queued" and KEY not in queued_answer.text
    await run_pending()
    failed_answer = await status()
    assert failed_answer.json()["data"]["jobStatus"]["state"] == "failed" and KEY not in failed_answer.text


@both_drivers
async def test_worker_logs_never_show_the_secret(build: Build, clock: Clock, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    await build()
    shop().controls.failures = 1
    await shop().FlakySecret.dispatch(api_key=KEY)  # retried, then succeeds
    await shop().AlwaysFailsWithSecret.dispatch(api_key=KEY)  # parked
    await shop().UsesApiKey.dispatch(api_key=KEY, label="x")  # succeeds
    await run_pending()
    clock.advance(10)
    await run_pending()
    assert recorded("flaky_secret") == [{"api_key": KEY}]
    assert caplog.records
    text = "\n".join(f"{record.getMessage()} {record.exc_info!r}" for record in caplog.records)
    assert KEY not in text and KEY not in caplog.text


def _epoch(*parts: int) -> float:
    return datetime(*parts, tzinfo=UTC).timestamp()


@both_drivers
async def test_a_scheduled_fire_is_sealed_and_runs_with_the_real_value(build: Build, clock: Clock) -> None:
    await build()
    entry = Schedule("keys", shop().UsesApiKey, "0 3 * * *", inputs={"api_key": KEY, "label": "scheduled"})
    [job_id] = await run_due([entry], since=_epoch(2026, 12, 7, 2, 59, 30), until=_epoch(2026, 12, 7, 3, 0, 30))
    assert_sealed_at_rest(await stored_text(), await stored_envelope(job_id))
    clock.now = _epoch(2026, 12, 7, 3, 1)
    assert await run_pending() == 1
    assert recorded("uses_api_key") == [{"api_key": KEY, "label": "scheduled"}]


@both_drivers
async def test_hidden_fields_nested_in_a_list_of_models_are_sealed(build: Build) -> None:
    await build()
    seen: list[list[str]] = []
    pad_input = shop().PinPadInput

    class Panel(BaseModel):
        name: str
        pads: list[pad_input]  # type: ignore[valid-type]

    class SetsPins(Job):
        """Record every pin of a panel."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, panel: Panel, note: str) -> None:
            seen.append([getattr(pad, "pin") for pad in panel.pads])

    job_id = await SetsPins.dispatch(
        panel={"name": "hall", "pads": [{"label": "a", "pin": PIN}, {"label": "b", "pin": "7777-other"}]}, note="n"
    )
    await assert_nowhere(PIN, "7777-other")
    assert (await stored_envelope(job_id)).inputs == {
        "panel": {"name": "hall", "pads": [{"label": "a", "pin": "[redacted]"}, {"label": "b", "pin": "[redacted]"}]},
        "note": "n",
    }
    assert await run_pending() == 1
    assert seen == [[PIN, "7777-other"]]


@both_drivers
async def test_an_envelope_queued_before_the_upgrade_still_runs(build: Build, clock: Clock) -> None:
    await build()
    old = sign(
        Envelope(
            job_id="pre-upgrade-job-0000001", name="record_run", queue="default", inputs={"label": "old"},
            actor=ref_of(SYSTEM, None), organization_id=None, max_retries=0, timeout=60.0,
            enqueued_at=clock(), not_before=clock(),
        )
    )  # fmt: skip
    assert '"sealed"' not in old.to_json()
    await runtime().driver.push(old, status=JobStatus.queued(old))
    assert await run_pending() == 1
    status = await runtime().driver.get_status(old.job_id)
    assert status is not None and status.state == "succeeded"


@redis_only
async def test_a_sealed_job_an_old_worker_parked_is_recovered_by_jobs_reseal(
    build: Build, clock: Clock, redis_url: str, project: Path
) -> None:
    from bast.jobs.drivers.redis import RedisDriver
    from bast.jobs.envelope import REJECTED

    app = await build()
    clock.now = time.time()
    job_id = await shop().UsesApiKey.dispatch(api_key=KEY, label="upgrade")
    queue = runtime().driver
    assert isinstance(queue, RedisDriver)
    taken = await queue.reserve(["default"], wait=0)  # an old worker takes it, cannot read `sealed`, parks it
    assert taken is not None and taken.delivery is not None
    await queue._reject(taken.job_id, taken.queue, taken.delivery)  # pyright: ignore[reportPrivateUsage]
    status = await queue.get_status(job_id)
    assert status is not None and (status.state, status.error) == ("failed", REJECTED)

    env = env_for(project, app.settings.database_url or "", redis_url=redis_url)
    code, out = await cli_run(project, env, "jobs:reseal", job_id, "--yes")
    assert code == 0, out
    assert KEY not in out
    clock.now = time.time() + 5
    assert await run_pending() == 1
    assert recorded("uses_api_key") == [{"api_key": KEY, "label": "upgrade"}]
    assert KEY not in await stored_text()


# --- the test fake ---------------------------------------------------------------------------------


async def test_the_jobs_fake_matches_a_secret_input_on_its_real_value(build: Build) -> None:
    app = await build()
    fake = JobsFake.for_app(app)
    await shop().SetsPin.dispatch(pad={"label": "door", "pin": PIN})
    await shop().UsesApiKey.dispatch(api_key=KEY, label="x")

    fake.assert_queued(shop().SetsPin, pad={"label": "door", "pin": PIN})
    fake.assert_queued(shop().UsesApiKey, api_key=KEY, label="x")
    with pytest.raises(AssertionError) as raised:
        fake.assert_queued(shop().SetsPin, pad={"label": "other", "pin": "0000"})
    assert PIN not in str(raised.value) and KEY not in str(raised.value)  # the listing shows the public copy


# --- dict keys whose JSON text is not their `str`: every subtree is walked, by position -------------

KEY_TYPES: dict[str, tuple[Any, Any]] = {
    "bool": (bool, True),
    "datetime": (datetime, datetime(2026, 1, 1)),
    "tuple": (tuple[int, int], (1, 2)),
    "bytes": (bytes, b"k"),
}
"""Dict keys whose JSON text differs from `str(key)` ("true", an ISO time, "1,2", "k")."""


async def dispatch_or_refuse(job: type[Job], *, refused: bool, **inputs: Any) -> str | None:
    """The job's id, or None when `refused` says dispatch must refuse it (InvalidInput, nothing stored,
    no value quoted). A tuple key is dumped as "1,2", which does not validate back to a tuple."""
    if not refused:
        return await job.dispatch(**inputs)
    with pytest.raises(InvalidInput) as raised:
        await job.dispatch(**inputs)
    assert PIN not in str(raised.value) and "LEAK-API" not in str(raised.value)
    assert await nothing_stored()
    return None


@both_drivers
@pytest.mark.parametrize("key", list(KEY_TYPES))
@pytest.mark.parametrize("beside", [False, True], ids=["alone", "beside-another-secret"])
async def test_a_hidden_field_under_any_dict_key_type_is_never_stored_in_clear(
    build: Build, key: str, beside: bool
) -> None:
    """bool, datetime and bytes keys are sealed and the job gets the real values. A tuple key beside a
    secret is refused by the round trip; alone (a hidden field is not round-tripped) it is sealed, and
    the worker, which cannot read the key back, parks it failed/InvalidInput without running it."""
    await build()
    key_type, key_value = KEY_TYPES[key]
    pad_input = shop().PinPadInput
    seen: list[tuple[dict[Any, str], str | None]] = []

    class SetsPlannedPins(Job):
        """Record the pin planned under each key."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, plan: dict[key_type, pad_input], api: SecretStr | None = None) -> None:  # type: ignore[valid-type]
            seen.append(({k: getattr(p, "pin") for k, p in plan.items()}, api and api.get_secret_value()))

    extra: dict[str, Any] = {"api": "LEAK-API"} if beside else {}
    job_id = await dispatch_or_refuse(
        SetsPlannedPins, refused=key == "tuple" and beside, plan={key_value: {"label": "a", "pin": PIN}}, **extra
    )
    await assert_nowhere(PIN, "LEAK-API")
    if job_id is None:
        return
    envelope = await stored_envelope(job_id)
    assert envelope.sealed is not None
    [planned] = envelope.inputs["plan"].values()
    assert planned == {"label": "a", "pin": "[redacted]"}
    assert await run_pending() == 1
    if key == "tuple":
        status = await runtime().driver.get_status(job_id)
        assert status is not None and (status.state, status.error) == ("failed", "InvalidInput")
        assert seen == []
        await assert_nowhere(PIN)
    else:
        assert seen == [({key_value: PIN}, "LEAK-API" if beside else None)]


@both_drivers
@pytest.mark.parametrize("key", list(KEY_TYPES))
@pytest.mark.parametrize("beside", [False, True], ids=["alone", "beside-another-secret"])
@pytest.mark.parametrize("typed", [True, False], ids=["secret-str", "any"])
async def test_a_secret_under_any_dict_key_type_is_never_queued_masked(
    build: Build, key: str, beside: bool, typed: bool
) -> None:
    """bool, datetime and bytes keys are sealed and the job gets the real value; a tuple key is refused
    by the round trip (it would not read back), never queued masked."""
    await build()
    key_type, key_value = KEY_TYPES[key]
    value_type: Any = SecretStr if typed else Any
    seen: list[tuple[dict[Any, Any], str | None]] = []

    class UsesKeyedSecrets(Job):
        """Record the secret under each key."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, by_key: dict[key_type, value_type], api: SecretStr | None = None) -> None:  # type: ignore[valid-type]
            values = {k: v.get_secret_value() if isinstance(v, SecretStr) else v for k, v in by_key.items()}
            seen.append((values, api and api.get_secret_value()))

    extra: dict[str, Any] = {"api": "LEAK-API"} if beside else {}
    job_id = await dispatch_or_refuse(UsesKeyedSecrets, refused=key == "tuple", by_key={key_value: SecretStr(PIN)}, **extra)
    await assert_nowhere(PIN, "LEAK-API")
    if job_id is None:
        return
    envelope = await stored_envelope(job_id)
    assert envelope.sealed is not None
    assert list(envelope.inputs["by_key"].values()) == ["[redacted]"]
    assert await run_pending() == 1
    assert seen == [({key_value: PIN}, "LEAK-API" if beside else None)]


# --- a secret its serializer would show in clear is refused ---------------------------------------


def _reveal(value: SecretStr) -> str:
    return value.get_secret_value()


class RevealingCfg(BaseModel):
    token: SecretStr

    @field_serializer("token")
    def _token(self, value: SecretStr) -> str:
        return value.get_secret_value()


class PlainSerializedCfg(BaseModel):
    token: Annotated[SecretStr, PlainSerializer(_reveal)]


@pytest.mark.parametrize("cfg", [RevealingCfg, PlainSerializedCfg], ids=["field-serializer", "plain-serializer"])
async def test_a_secret_whose_serializer_reveals_it_is_refused_naming_the_field(build: Build, cfg: Any) -> None:
    await build()

    class UsesRevealingCfg(Job):
        """Take a config whose serializer reveals its token."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, cfg: cfg) -> None:  # type: ignore[valid-type]
            return None

    with pytest.raises(InvalidInput) as raised:
        await UsesRevealingCfg.dispatch(cfg={"token": "TOKEN-LEAK-7722"})
    message = str(raised.value)
    assert "uses_revealing_cfg" in message and "token" in message
    assert "TOKEN-LEAK-7722" not in message
    assert await nothing_stored()


async def test_a_secret_an_untyped_serializer_reveals_is_refused(build: Build) -> None:
    await build()

    class UsesShownExtras(Job):
        """Take free-form extras serialized by hand."""

        policy = "jobs.anyone"

        async def handle(
            self, ctx: Context, extras: Annotated[Any, PlainSerializer(lambda v: {k: _reveal(s) for k, s in v.items()})]
        ) -> None:
            return None

    with pytest.raises(InvalidInput) as raised:
        await UsesShownExtras.dispatch(extras={"stamp": SecretStr("TOKEN-LEAK-7722")})
    assert "TOKEN-LEAK-7722" not in str(raised.value)
    assert await nothing_stored()


# --- the backstop: hidden values count, the placeholder does not -----------------------------------


async def test_a_hidden_value_whose_text_is_also_a_plain_input_is_refused(build: Build) -> None:
    await build()
    pad_input = shop().PinPadInput

    class SetsPinWithNote(Job):
        """Set a pin, with a note."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, pad: pad_input, note: str) -> None:  # type: ignore[valid-type]
            return None

    with pytest.raises(InvalidInput) as raised:
        await SetsPinWithNote.dispatch(pad={"label": "door", "pin": PIN}, note=PIN)
    assert PIN not in str(raised.value)
    assert await nothing_stored()


async def test_a_secret_whose_text_is_the_placeholder_is_sealed_not_refused(build: Build) -> None:
    await build()
    job_id = await shop().UsesApiKey.dispatch(api_key="[redacted]", label="x")
    envelope = await stored_envelope(job_id)
    assert envelope.sealed is not None and envelope.inputs == {"api_key": "[redacted]", "label": "x"}
    assert await run_pending() == 1
    assert recorded("uses_api_key") == [{"api_key": "[redacted]", "label": "x"}]


# --- hidden fields are redacted where their model sits ----------------------------------------------


async def test_a_plain_field_named_like_a_hidden_field_is_not_redacted_below_the_top(build: Build) -> None:
    await build()
    pad_input = shop().PinPadInput

    class Lock(BaseModel):
        pin: str

    class SetsLockAndPad(Job):
        """Set a lock and a pad, with free-form notes."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, lock: Lock, pad: pad_input, notes: dict[str, str]) -> None:  # type: ignore[valid-type]
            return None

    job_id = await SetsLockAndPad.dispatch(lock={"pin": "1111"}, pad={"label": "door", "pin": PIN}, notes={"pin": "2222"})
    assert (await stored_envelope(job_id)).inputs == {
        "lock": {"pin": "1111"}, "pad": {"label": "door", "pin": "[redacted]"}, "notes": {"pin": "2222"},
    }  # fmt: skip
    assert PIN not in await stored_text()


async def test_a_top_level_input_named_like_a_hidden_field_of_the_jobs_record_model_is_redacted(build: Build) -> None:
    await build()
    pin_pad = shop().PinPad

    class ResetsPin(Job):
        """Set a new pin on a pad."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, pad: pin_pad, pin: str) -> None:  # type: ignore[valid-type]
            return None

    job_id = await ResetsPin.dispatch(pad_id=1, pin=PIN)
    envelope = await stored_envelope(job_id)
    assert envelope.sealed is not None and envelope.inputs == {"pad_id": 1, "pin": "[redacted]"}
    assert PIN not in await stored_text()


# --- a hidden field or a secret below a serializer of the developer's own is refused --------------


class PlainLock(BaseModel):
    """Shaped like `PinPad`, with nothing hidden."""

    label: str
    pin: str


def _below_serializer(shape: str, pad: Any) -> tuple[Any, Any]:
    """An input type with a serializer of the developer's own over a hidden-field model, and a value."""
    either: Any = pad | PlainLock
    shapes: dict[str, tuple[Any, Any]] = {
        "sorted-dict": (
            Annotated[dict[str, either], PlainSerializer(lambda d: dict(sorted(d.items())))],
            {"z": {"label": "a", "pin": PIN}, "a": PlainLock(label="b", pin="1111")},
        ),
        "reversed-list": (
            Annotated[list[either], PlainSerializer(lambda items: list(reversed(items)))],
            [{"label": "a", "pin": PIN}, PlainLock(label="b", pin="1111")],
        ),
        "reversed-tuple": (
            Annotated[tuple[pad, PlainLock], PlainSerializer(lambda t: list(reversed(t)))],
            ({"label": "a", "pin": PIN}, PlainLock(label="b", pin="1111")),
        ),
        "nested-reversed-list": (
            dict[str, Annotated[list[pad], PlainSerializer(lambda items: list(reversed(items)))]],
            {"k": [{"label": "1", "pin": PIN}, {"label": "2", "pin": "other"}]},
        ),
        "renamed-keys": (
            Annotated[dict[str, pad], PlainSerializer(lambda d: {k + "_x": {"p": v.pin} for k, v in d.items()})],
            {"a": {"label": "l", "pin": PIN}},
        ),
        "bare-values": (
            Annotated[list[pad], PlainSerializer(lambda items: [v.pin for v in items])],
            [{"label": "l", "pin": PIN}],
        ),
        "as-text": (Annotated[pad, PlainSerializer(lambda v: f"pin={v.pin}")], {"label": "l", "pin": PIN}),
    }  # fmt: skip
    return shapes[shape]


BELOW_SERIALIZER = [
    "sorted-dict", "reversed-list", "reversed-tuple", "nested-reversed-list", "renamed-keys", "bare-values", "as-text",
]  # fmt: skip


@both_drivers
@pytest.mark.parametrize("shape", BELOW_SERIALIZER)
async def test_a_hidden_field_below_a_serializer_of_your_own_is_refused(build: Build, shape: str) -> None:
    await build()
    kind, value = _below_serializer(shape, shop().PinPadInput)

    class SetsDoors(Job):
        """Take doors under a serializer of the developer's own."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, doors: kind) -> None:  # type: ignore[valid-type]
            return None

    with pytest.raises(InvalidInput, match="cannot be queued") as raised:
        await SetsDoors.dispatch(doors=value)
    assert PIN not in str(raised.value)
    assert await nothing_stored()


@both_drivers
async def test_a_hidden_model_an_untyped_field_holds_below_a_serializer_of_your_own_is_refused(build: Build) -> None:
    await build()
    pad_input = shop().PinPadInput

    class SetsAnything(Job):
        """Take anything, dumped as text."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, thing: Annotated[Any, PlainSerializer(lambda v: repr(v))]) -> None:
            return None

    with pytest.raises(InvalidInput, match="cannot be queued") as raised:
        await SetsAnything.dispatch(thing=[pad_input(label="l", pin=PIN)])
    assert PIN not in str(raised.value)
    assert await nothing_stored()


@both_drivers
async def test_a_plain_input_below_a_serializer_of_your_own_still_queues(build: Build) -> None:
    await build()
    seen: list[Any] = []

    class SetsLocks(Job):
        """Take plain locks, sorted when dumped."""

        policy = "jobs.anyone"

        async def handle(
            self, ctx: Context, locks: Annotated[dict[str, PlainLock], PlainSerializer(lambda d: dict(sorted(d.items())))],
            api: SecretStr,
        ) -> None:  # fmt: skip
            seen.append(sorted(locks))

    job_id = await SetsLocks.dispatch(locks={"z": {"label": "a", "pin": "1111"}}, api="LEAK-API")
    envelope = await stored_envelope(job_id)
    assert envelope.sealed is not None and envelope.inputs == {"locks": {"z": {"label": "a", "pin": "1111"}}, "api": "[redacted]"}
    assert await run_pending() == 1
    assert seen == [["z"]]


async def test_a_secret_an_untyped_field_holds_under_a_renaming_model_serializer_is_refused(build: Build) -> None:
    await build()

    class Wrapped(BaseModel):
        v: Any

        @model_serializer
        def _shown(self) -> dict[str, Any]:
            return {"value": self.v.get_secret_value() if isinstance(self.v, SecretStr) else self.v}

    class UsesWrapped(Job):
        """Take a wrapped value."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, w: Wrapped) -> None:
            return None

    with pytest.raises(InvalidInput) as raised:
        await UsesWrapped.dispatch(w={"v": SecretStr("TOKEN-LEAK-6642")})
    assert "TOKEN-LEAK-6642" not in str(raised.value)
    assert await nothing_stored()


async def test_the_schedule_check_refuses_a_hidden_model_below_a_serializer_of_your_own(build: Build) -> None:
    await build(NO_AUTH, app_key=None)  # refused for its shape, before any key is needed
    kind, value = _below_serializer("as-text", shop().PinPadInput)

    class SetsDoorAsText(Job):
        """Take a door dumped as text."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, door: kind) -> None:  # type: ignore[valid-type]
            return None

    entry = Schedule("door", SetsDoorAsText, "* * * * *", inputs={"door": value})
    with pytest.raises(ConfigurationError, match="'door'.*cannot be queued") as raised:
        check_schedule([entry], frozenset(NO_AUTH))
    assert PIN not in str(raised.value)
    assert raised.value.__cause__ is None and raised.value.__context__ is None


@both_drivers
async def test_a_serializer_on_a_sibling_field_does_not_refuse_a_hidden_model_it_does_not_cover(build: Build) -> None:
    await build()
    pad_input = shop().PinPadInput
    seen: list[tuple[str, int]] = []

    class Sibling(BaseModel):
        pad: pad_input  # type: ignore[valid-type]
        n: Annotated[int, PlainSerializer(str)]

    class SetsSibling(Job):
        """Record a pin and a number."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, w: Sibling) -> None:
            seen.append((getattr(w.pad, "pin"), w.n))

    job_id = await SetsSibling.dispatch(w={"pad": {"label": "door", "pin": PIN}, "n": 7})
    await assert_nowhere(PIN)
    envelope = await stored_envelope(job_id)
    assert envelope.sealed is not None
    assert envelope.inputs == {"w": {"pad": {"label": "door", "pin": "[redacted]"}, "n": "7"}}
    assert await run_pending() == 1
    assert seen == [(PIN, 7)]


def _untyped_holders(pad: Any) -> dict[str, Any]:
    """Models with a serializer of their own at the class level, each holding a hidden-field model."""

    class ShownPlain(BaseModel):
        inner: Any

        @model_serializer
        def _shown(self) -> dict[str, Any]:
            return {"z": getattr(self.inner, "pin", None)}

    class ShownWrap(BaseModel):
        inner: Any

        @model_serializer(mode="wrap")
        def _shown(self, handler: SerializerFunctionWrapHandler) -> str:
            return str(handler(self))

    shown_root = RootModel[Annotated[Any, PlainSerializer(lambda v: f"{v}")]]
    value = {"label": "door", "pin": PIN}
    return {
        "model-serializer": ShownPlain(inner=pad(**value)),
        "wrap-model-serializer": ShownWrap(inner=pad(**value)),
        "root-model-with-a-serialized-root": shown_root(pad(**value)),
    }


@both_drivers
@pytest.mark.parametrize("holder", ["model-serializer", "wrap-model-serializer", "root-model-with-a-serialized-root"])
async def test_a_hidden_model_below_a_class_level_serializer_in_an_untyped_place_is_refused(
    build: Build, holder: str
) -> None:
    await build()
    held = _untyped_holders(shop().PinPadInput)[holder]

    class TakesAnything(Job):
        """Take anything."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, thing: Any) -> None:
            return None

    with pytest.raises(InvalidInput, match="cannot be queued") as raised:
        await TakesAnything.dispatch(thing=held)
    assert PIN not in str(raised.value)
    assert await nothing_stored()


# --- a RootModel in an untyped place is walked through its root, whatever the root holds ------------


def _root_holders(held: Any) -> dict[str, Any]:
    return {
        "list": RootModel[list[Any]]([held]),
        "dict": RootModel[dict[str, Any]]({"k": held}),
        "tuple": RootModel[tuple[Any, ...]]((held,)),
    }


@both_drivers
@pytest.mark.parametrize("root", ["list", "dict", "tuple"])
@pytest.mark.parametrize("what", ["hidden-field-model", "secret-str"])
async def test_a_secret_in_a_root_model_in_an_untyped_place_is_sealed(build: Build, root: str, what: str) -> None:
    await build()
    pad_input = shop().PinPadInput
    held: Any = pad_input(label="door", pin=PIN) if what == "hidden-field-model" else SecretStr(PIN)
    seen: list[Any] = []

    class TakesAnything(Job):
        """Record anything."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, thing: Any) -> None:
            seen.append(thing)

    job_id = await TakesAnything.dispatch(thing=_root_holders(held)[root])
    await assert_nowhere(PIN)
    envelope = await stored_envelope(job_id)
    assert envelope.sealed is not None
    shown = {"label": "door", "pin": "[redacted]"} if what == "hidden-field-model" else "[redacted]"
    assert envelope.inputs["thing"] == ({"k": shown} if root == "dict" else [shown])
    assert await run_pending() == 1
    assert PIN in repr(seen)


@both_drivers
async def test_a_hidden_field_model_a_computed_field_returns_in_an_untyped_place_is_sealed(build: Build) -> None:
    await build()
    pad_input = shop().PinPadInput

    class Door(BaseModel):
        label: str

        @computed_field
        @property
        def pad(self) -> Any:
            return pad_input(label=self.label, pin=PIN)

    class TakesAnything(Job):
        """Take anything."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, thing: Any) -> None:
            return None

    job_id = await TakesAnything.dispatch(thing=Door(label="door"))
    await assert_nowhere(PIN)
    envelope = await stored_envelope(job_id)
    assert envelope.sealed is not None
    assert envelope.inputs["thing"] == {"label": "door", "pad": {"label": "door", "pin": "[redacted]"}}


# --- a container the walk does not know, in an untyped place: walked exactly, or refused ---------------


def _held(what: str) -> Any:
    return shop().PinPadInput(label="door", pin=PIN) if what == "hidden-field-model" else SecretStr(PIN)


def _takes_anything(seen: list[Any]) -> type[Job]:
    class TakesAnything(Job):
        """Take anything."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, thing: Any) -> None:
            seen.append(thing)

    return TakesAnything


@both_drivers
@pytest.mark.parametrize("what", ["hidden-field-model", "secret-str"])
async def test_a_secret_in_a_deque_in_an_untyped_place_is_sealed(build: Build, what: str) -> None:
    await build()
    seen: list[Any] = []
    job_id = await _takes_anything(seen).dispatch(thing=collections.deque([_held(what), "plain"]))
    await assert_nowhere(PIN)
    envelope = await stored_envelope(job_id)
    assert envelope.sealed is not None
    shown = {"label": "door", "pin": "[redacted]"} if what == "hidden-field-model" else "[redacted]"
    assert envelope.inputs["thing"] == [shown, "plain"]
    assert await run_pending() == 1
    assert PIN in repr(seen)


def _generator(held: Any) -> Any:
    yield held


@both_drivers
@pytest.mark.parametrize("holder", ["generator", "enum-member", "enum-member-in-a-list"])
@pytest.mark.parametrize("what", ["hidden-field-model", "secret-str"])
async def test_a_secret_in_a_container_the_walk_cannot_pair_is_refused(build: Build, holder: str, what: str) -> None:
    await build()
    held = _held(what)
    if holder == "generator":
        thing: Any = _generator(held)
    else:
        member = enum.Enum("Held", {"A": [held] if what == "secret-str" else held}).A  # pyright: ignore[reportAttributeAccessIssue]
        thing = [member] if holder == "enum-member-in-a-list" else member
    with pytest.raises(InvalidInput, match="cannot be queued") as raised:
        await _takes_anything([]).dispatch(thing=thing)
    assert PIN not in str(raised.value)
    assert "*" * 10 not in str(raised.value)
    assert await nothing_stored()


class _Colour(enum.Enum):
    RED = "red"


@both_drivers
async def test_typed_sets_deques_and_enums_beside_a_secret_still_queue(build: Build) -> None:
    await build()
    seen: list[Any] = []

    class TakesPlainThings(Job):
        """Take plain things beside a secret."""

        policy = "jobs.anyone"

        async def handle(
            self,
            ctx: Context,
            key: SecretStr,
            tags: set[str],
            colours: frozenset[_Colour],
            queue: collections.deque[str],
            colour: _Colour,
        ) -> None:
            seen.append((key.get_secret_value(), tags, colours, queue, colour))

    job_id = await TakesPlainThings.dispatch(
        key=SecretStr(PIN),
        tags={"a"},
        colours=frozenset({_Colour.RED}),
        queue=collections.deque(["b"]),
        colour=_Colour.RED,
    )
    await assert_nowhere(PIN)
    envelope = await stored_envelope(job_id)
    assert envelope.sealed is not None
    assert envelope.inputs["key"] == "[redacted]"
    assert (envelope.inputs["tags"], envelope.inputs["colours"]) == (["a"], ["red"])
    assert (envelope.inputs["queue"], envelope.inputs["colour"]) == (["b"], "red")
    assert await run_pending() == 1
    assert seen == [(PIN, {"a"}, frozenset({_Colour.RED}), collections.deque(["b"]), _Colour.RED)]


class _Mark(enum.Enum):
    BYTES = b"x"


@both_drivers
@pytest.mark.parametrize(
    "kind",
    [
        pytest.param((set[uuid.UUID], {uuid.UUID(int=5)}, [str(uuid.UUID(int=5))]), id="set-of-uuid"),
        pytest.param((frozenset[dt.datetime], frozenset({dt.datetime(2026, 1, 1)})), id="frozenset-of-datetime"),
        pytest.param((set[decimal.Decimal], {decimal.Decimal("1.5")}, ["1.5"]), id="set-of-decimal"),
        pytest.param((set[bytes], {b"ab"}, ["ab"]), id="set-of-bytes"),
    ],
)
async def test_typed_sets_of_plain_scalars_beside_a_secret_still_queue(build: Build, kind: tuple[Any, ...]) -> None:
    await build()
    annotation, given = kind[0], kind[1]
    seen: list[Any] = []

    async def handle(self: Any, ctx: Context, key: SecretStr, things: Any) -> None:
        seen.append((key.get_secret_value(), things))

    handle.__annotations__["things"] = annotation
    takes = type("TakesScalars", (Job,), {"__doc__": "Take plain scalars beside a secret.", "policy": "jobs.anyone", "handle": handle})
    job_id = await takes.dispatch(key=SecretStr(PIN), things=given)
    await assert_nowhere(PIN)
    envelope = await stored_envelope(job_id)
    assert envelope.sealed is not None
    assert len(envelope.inputs["things"]) == 1
    assert await run_pending() == 1
    assert seen == [(PIN, given)]


@both_drivers
@pytest.mark.parametrize(
    "thing",
    [
        pytest.param(({uuid.UUID(int=5)}, [str(uuid.UUID(int=5))]), id="set-of-uuid"),
        pytest.param(({_Mark.BYTES}, ["x"]), id="set-of-a-bytes-enum"),
        pytest.param((frozenset({dt.date(2026, 1, 1)}), ["2026-01-01"]), id="frozenset-of-date"),
    ],
)
async def test_a_set_of_plain_scalars_in_an_untyped_place_with_no_secret_queues(
    build: Build, thing: tuple[Any, Any]
) -> None:
    await build()
    job_id = await _takes_anything([]).dispatch(thing=thing[0])
    envelope = await stored_envelope(job_id)
    assert envelope.sealed is None
    assert envelope.inputs["thing"] == thing[1]


@both_drivers
@pytest.mark.parametrize("where", ["alone", "in-a-list", "in-a-dict", "as-a-dict-key"])
async def test_an_enum_member_wrapping_a_secret_is_refused(build: Build, where: str) -> None:
    await build()
    member = enum.Enum("Wrapped", {"A": SecretStr(PIN)}).A  # pyright: ignore[reportAttributeAccessIssue]
    thing = {"alone": member, "in-a-list": [member], "in-a-dict": {"k": member}, "as-a-dict-key": {member: 1}}[where]
    with pytest.raises(InvalidInput, match="cannot be queued") as raised:
        await _takes_anything([]).dispatch(thing=thing)
    assert PIN not in str(raised.value)
    assert "*" * 10 not in str(raised.value)
    assert await nothing_stored()


class _Text(str):
    pass


_TextColour = enum.Enum("_TextColour", {"A": _Text("x")})


@both_drivers
@pytest.mark.parametrize(
    "value",
    [
        pytest.param(AnyUrl("https://a.example/"), id="url"),
        pytest.param(fractions.Fraction(1, 3), id="fraction"),
        pytest.param(_Text("x"), id="str-subclass"),
    ],
)
async def test_an_enum_member_with_a_plain_value_in_an_untyped_place_with_no_secret_queues(
    build: Build, value: Any
) -> None:
    await build()
    member = enum.Enum("Plain", {"A": value}).A  # pyright: ignore[reportAttributeAccessIssue]
    job_id = await _takes_anything([]).dispatch(thing=member)
    envelope = await stored_envelope(job_id)
    assert envelope.sealed is None


@both_drivers
async def test_a_typed_enum_with_str_subclass_values_beside_a_secret_still_queues(build: Build) -> None:
    await build()
    seen: list[Any] = []

    class TakesColour(Job):
        """Take a colour beside a secret."""

        policy = "jobs.anyone"

        async def handle(self, ctx: Context, key: SecretStr, colour: _TextColour) -> None:  # pyright: ignore[reportInvalidTypeForm]
            seen.append((key.get_secret_value(), colour))

    job_id = await TakesColour.dispatch(key=SecretStr(PIN), colour=_TextColour.A)  # pyright: ignore[reportAttributeAccessIssue]
    await assert_nowhere(PIN)
    assert (await stored_envelope(job_id)).sealed is not None
    assert await run_pending() == 1
    assert seen == [(PIN, _TextColour.A)]  # pyright: ignore[reportAttributeAccessIssue]


@both_drivers
async def test_an_enum_member_whose_value_is_a_model_with_its_own_serializer_is_refused(build: Build) -> None:
    await build()

    class Shown(BaseModel):
        key: SecretStr

        @model_serializer
        def _shown(self) -> str:
            return self.key.get_secret_value()

    member = enum.Enum("Held", {"A": Shown(key=SecretStr(PIN))}).A  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(InvalidInput, match="cannot be queued") as raised:
        await _takes_anything([]).dispatch(thing=member)
    assert PIN not in str(raised.value)
    assert await nothing_stored()


@both_drivers
@pytest.mark.parametrize(
    "thing",
    [
        pytest.param(pathlib.PurePosixPath("/a"), id="pure-path"),
        pytest.param({pathlib.PurePosixPath("/a")}, id="set-of-pure-paths"),
        pytest.param(b"\xff", id="non-utf8-bytes"),
        pytest.param({b"\xff"}, id="set-of-non-utf8-bytes"),
    ],
)
async def test_an_input_pydantic_cannot_dump_as_json_is_refused_with_invalid_input(build: Build, thing: Any) -> None:
    await build()
    with pytest.raises(InvalidInput, match="cannot be queued") as raised:
        await _takes_anything([]).dispatch(thing=thing)
    assert "/a" not in str(raised.value)
    assert "xff" not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None  # the dump's error, which may quote the value, is not kept
    assert await nothing_stored()
