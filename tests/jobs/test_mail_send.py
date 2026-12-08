"""`bast.mail.send` with the `jobs` feature: mail is queued, after commit, as a job on the `mail` queue,
and retried when the provider fails (not when it refuses for good)."""

import asyncio
import base64
import json
import logging
import subprocess
import sys
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from bast import Bast, Settings, hooks
from bast._context import Context, system
from bast.actions import Action, spec_for
from bast.actors import ref_of
from bast.errors import ConfigurationError, InvalidInput
from bast.jobs import run_pending
from bast.jobs.envelope import Envelope, JobStatus
from bast.jobs.runtime import runtime
from bast.mail import MAX_QUEUED_ATTACHMENT_BYTES, Attachment, send
from bast.mail.job import SendMail
from bast.mail.message import Message
from bast.mail.sealed import seal, unseal
from bast.mail.transport import PermanentMailError, RetryableMailError
from bast.mail.transports.memory import MemoryTransport
from bast.jobs.job import queue_as
from bast.pipeline import run_action
from tests.jobs.conftest import JOBS, SYSTEM, Build, Clock, audit_entries, both_drivers, nothing_stored, queued

MAIL = (*JOBS, "mail")
TOKEN = "SECRET-BODY-TOKEN-1234"


async def build_mail(build: Build, **settings: Any) -> Bast:
    return await build(MAIL, mail_mailer="memory", **settings)


def memory() -> MemoryTransport:
    mailers = hooks.get_hooks().mail
    assert mailers is not None
    transport = mailers.get().transport
    assert isinstance(transport, MemoryTransport)
    return transport


async def status_of(job_id: str) -> JobStatus:
    status = await runtime().driver.get_status(job_id)
    assert status is not None
    return status


async def run_mail() -> int:
    return await run_pending(queues=("mail",))


@both_drivers
async def test_send_with_jobs_queues_mail_job(build: Build) -> None:
    await build_mail(build)
    await send("a@example.com", "Hi", "Body", sender="me@example.com")

    [envelope] = await queued()
    assert (envelope.name, envelope.queue) == ("mail.send", "mail")
    assert (envelope.actor.type, envelope.actor.id, envelope.organization_id) == ("system", "mail", None)
    assert (envelope.max_retries, envelope.timeout) == (5, 120.0)
    assert set(envelope.inputs) == {"message", "mailer"}  # the message and the mailer's name, nothing else
    assert envelope.inputs["mailer"] == "memory"
    assert Message.from_json(unseal(envelope.inputs["message"])).subject == "Hi"
    assert memory().sent == []  # queued, not delivered

    assert await run_mail() == 1
    [(message, sender)] = memory().sent
    assert (message.subject, message.text, sender) == ("Hi", "Body", "me@example.com")
    assert (await status_of(envelope.job_id)).state == "succeeded"


@both_drivers
async def test_default_worker_queue_does_not_take_mail(build: Build) -> None:
    await build_mail(build)
    await send("a@example.com", "Hi", "Body")
    assert await run_pending() == 0  # the "default" queue is not the "mail" queue
    assert len(await queued()) == 1


@both_drivers
async def test_after_commit_the_job_is_queued_and_a_rollback_queues_nothing(build: Build) -> None:
    await build_mail(build)
    queued_during_handle: list[int] = []

    class Notify(Action):
        """Send a message, recording whether a job existed before the commit."""

        policy = "public"

        async def handle(self, ctx: Context, fail: bool = False) -> None:
            await send("a@example.com", "Hi", "Body")
            queued_during_handle.append(len(await queued()))
            if fail:
                raise RuntimeError("boom")

    spec = spec_for(Notify)
    with pytest.raises(RuntimeError):
        await run_action(spec, {"fail": True}, actor=SYSTEM, organization_id=None, via="internal")
    assert await nothing_stored()

    await run_action(spec, {}, actor=SYSTEM, organization_id=None, via="internal")
    assert queued_during_handle == [0, 0]
    assert [e.name for e in await queued()] == ["mail.send"]


@both_drivers
async def test_permanent_failure_parks_without_retry(build: Build) -> None:
    await build_mail(build)
    memory().fail_with = PermanentMailError("recipient refused")
    await send("a@example.com", "Hi", "Body")

    assert await run_mail() == 1
    [envelope] = await runtime().driver.parked()
    assert (envelope.state, envelope.attempts, envelope.error) == ("failed", 1, "PermanentMailError")  # retries = 5, none used
    assert await queued() == []


@both_drivers
async def test_retryable_failure_is_retried(build: Build, clock: Clock) -> None:
    await build_mail(build)
    memory().fail_with = RetryableMailError("provider down")
    await send("a@example.com", "Hi", "Body")
    [envelope] = await queued()

    assert await run_mail() == 1
    status = await status_of(envelope.job_id)
    assert (status.state, status.attempts, status.error) == ("retrying", 1, "RetryableMailError")
    clock.advance(29.9)
    assert await run_mail() == 0  # backoff = 30 s
    clock.advance(0.1)
    memory().fail_with = None  # the provider is back
    assert await run_mail() == 1

    status = await status_of(envelope.job_id)
    assert (status.state, status.attempts, status.error) == ("succeeded", 2, None)
    assert [m.subject for m, _ in memory().sent] == ["Hi"]


@both_drivers
async def test_a_mail_that_keeps_failing_parks_after_its_retries(build: Build, clock: Clock) -> None:
    await build_mail(build)
    memory().fail_with = RetryableMailError("provider down")
    await send("a@example.com", "Hi", "Body")
    for _ in range(6):  # the first run and 5 retries
        await run_mail()
        clock.advance(3600)
    [parked] = await runtime().driver.parked()
    assert (parked.state, parked.attempts, parked.error) == ("failed", 6, "RetryableMailError")


@both_drivers
async def test_queued_attachment_cap(build: Build) -> None:
    await build_mail(build)
    over = Attachment(filename="big.bin", content=bytes(MAX_QUEUED_ATTACHMENT_BYTES + 1))
    with pytest.raises(InvalidInput, match="10"):
        await send("a@example.com", "Hi", "Body", attachments=[over])
    two = [Attachment(filename="a.bin", content=bytes(MAX_QUEUED_ATTACHMENT_BYTES // 2 + 1))] * 2
    with pytest.raises(InvalidInput):  # the cap is on the total
        await send("a@example.com", "Hi", "Body", attachments=two)
    assert await nothing_stored()

    exact = Attachment(filename="ok.bin", content=bytes(MAX_QUEUED_ATTACHMENT_BYTES))
    await send("a@example.com", "Hi", "Body", attachments=[exact])
    assert len(await queued()) == 1


@both_drivers
async def test_the_cap_applies_inside_an_action_at_send_time(build: Build) -> None:
    await build_mail(build)

    class Notify(Action):
        """Send a message that is too large to queue."""

        policy = "public"

        async def handle(self, ctx: Context) -> None:
            await send("a@example.com", "Hi", "Body", attachments=[Attachment("big.bin", bytes(MAX_QUEUED_ATTACHMENT_BYTES + 1))])

    with pytest.raises(InvalidInput):
        await run_action(spec_for(Notify), {}, actor=SYSTEM, organization_id=None, via="internal")
    assert await nothing_stored()


@both_drivers
async def test_unknown_mailer_refused_at_send_with_jobs(build: Build) -> None:
    await build_mail(build)
    with pytest.raises(ConfigurationError, match="'nope'"):
        await send("a@example.com", "Hi", "Body", mailer="nope")
    assert await nothing_stored()


@both_drivers
async def test_a_queued_message_that_is_malformed_parks_without_retry(build: Build) -> None:
    await build_mail(build)
    queued_job = await queue_as(SendMail, {"message": seal({"to": "a@example.com"}), "mailer": "memory"}, ref_of(system("mail"), None))
    assert queued_job.queued
    job_id = queued_job.job_id
    assert await run_mail() == 1
    status = await status_of(job_id)
    assert (status.state, status.attempts, status.error) == ("failed", 1, "InvalidInput")
    assert memory().sent == []


@both_drivers
async def test_a_queued_mailer_that_no_longer_exists_parks_without_retry(build: Build) -> None:
    await build_mail(build)
    message = seal(Message(to=("a@example.com",), subject="Hi", text="Body").to_json())
    queued_job = await queue_as(SendMail, {"message": message, "mailer": "gone"}, ref_of(system("mail"), None))
    assert queued_job.queued
    job_id = queued_job.job_id
    assert await run_mail() == 1
    status = await status_of(job_id)
    assert (status.state, status.attempts, status.error) == ("failed", 1, "ConfigurationError")


@both_drivers
async def test_the_job_runs_without_a_sender_for_a_non_delivering_mailer_and_resolves_the_message_sender_first(build: Build) -> None:
    await build_mail(build, mail_from_address="shop@example.com")
    await send("a@example.com", "Own", "Body", sender="own@example.com")
    await send("a@example.com", "Default", "Body")
    assert await run_mail() == 2
    assert sorted((m.subject, sender) for m, sender in memory().sent) == [
        ("Default", "shop@example.com"),
        ("Own", "own@example.com"),
    ]


@both_drivers
async def test_logs_never_contain_the_body_or_the_job_inputs(build: Build, caplog: pytest.LogCaptureFixture, clock: Clock) -> None:
    await build_mail(build)
    attachment = Attachment(filename="a.txt", content=TOKEN.encode())
    memory().fail_with = RetryableMailError("provider down")
    with caplog.at_level(logging.DEBUG):
        await send("a@example.com", "Hi", f"token {TOKEN}", html=f"<p>{TOKEN}</p>", attachments=[attachment])
        await run_mail()  # fails, is retried
        clock.advance(60)
        memory().fail_with = None
        await run_mail()
    assert [m.subject for m, _ in memory().sent] == ["Hi"]
    assert TOKEN not in caplog.text
    assert base64.b64encode(TOKEN.encode()).decode() not in caplog.text


@both_drivers
async def test_the_audit_log_never_holds_the_message(build: Build, clock: Clock) -> None:
    await build_mail(build)
    attachment = Attachment(filename="a.txt", content=TOKEN.encode())
    memory().fail_with = RetryableMailError("provider down")
    await send("a@example.com", "Hi", f"token {TOKEN}", attachments=[attachment])
    await run_mail()  # a failed attempt
    clock.advance(60)
    memory().fail_with = None
    await run_mail()  # a successful one
    assert len(memory().sent) == 1
    entries = await audit_entries()
    assert TOKEN not in repr([(e.action, e.inputs, e.error) for e in entries])
    assert base64.b64encode(TOKEN.encode()).decode() not in repr([e.inputs for e in entries])


def test_a_mail_job_through_an_http_transport_works_in_a_fresh_loop(
    fresh_process: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The app is built, and mail sent, in one event loop; the worker path runs the job in another."""
    loops: dict[str, set[asyncio.AbstractEventLoop]] = {"clients": set(), "requests": set()}  # the loops themselves: a closed loop's id can be reused
    requests: list[httpx.Request] = []
    real_client = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        loops["requests"].add(asyncio.get_running_loop())
        requests.append(request)
        return httpx.Response(200, json={"id": "<1@mg.example.com>"})

    def client_on_a_fake_network(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        loops["clients"].add(asyncio.get_running_loop())
        return real_client(*args, transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_on_a_fake_network)
    app = Bast(
        features=["jobs", "mail"],
        settings=Settings(
            app_key=SecretStr("jobs-tests-secret-key-at-least-32-bytes-long"),
            queue_driver="memory",
            mail_mailer="mailgun",
            mailgun_domain="mg.example.com",
            mailgun_secret=SecretStr("key-SECRET"),
            mail_from_address="shop@example.com",
        ),
    )
    mailers = hooks.get_hooks().mail
    assert mailers is not None and app.features >= {"jobs", "mail"}

    async def first_loop() -> str:
        # The app's own loop: a message goes through the transport (its client is made here) and one is queued.
        await mailers.get().transport.send(Message(to=("a@example.com",), subject="Direct", text="Body"), sender="shop@example.com")
        await send("a@example.com", "Queued", "Body")
        return "ok"

    async def worker_loop() -> int:
        return await run_pending(queues=("mail",))

    asyncio.run(first_loop())
    assert asyncio.run(worker_loop()) == 1  # a fresh loop: no "Event loop is closed"

    assert len(requests) == 2
    assert len(loops["clients"]) == 2 and len(loops["requests"]) == 2  # a client per loop, never reused across them
    assert sys.modules.get("httpx") is httpx


WORKER_SCRIPT = """
import asyncio, json
from pydantic import SecretStr
from bast import Bast, Settings
from bast._context import system
from bast.actors import ref_of
from bast.hooks import get_hooks
from bast.jobs import run_pending
from bast.jobs.envelope import Envelope, sign
from bast.jobs.runtime import runtime
from bast.mail.message import Message
from bast.mail.sealed import seal

Bast(
    features=["jobs", "mail"],
    settings=Settings(
        app_key=SecretStr("jobs-tests-secret-key-at-least-32-bytes-long"), queue_driver="memory", mail_mailer="memory"
    ),
)


async def main():
    jobs = runtime()
    now = jobs.clock()
    message = seal(Message(to=("a@example.com",), subject="From a worker", text="Body").to_json())
    envelope = sign(Envelope(
        job_id="j1", name="mail.send", queue="mail", inputs={"message": message, "mailer": "memory"},
        actor=ref_of(system("mail"), None), organization_id=None, max_retries=5, timeout=120.0,
        enqueued_at=now, not_before=now,
    ))
    await jobs.enqueue(envelope)
    ran = await run_pending(queues=("mail",))
    status = await jobs.driver.get_status("j1")
    sent = get_hooks().mail.get().transport.sent
    print(json.dumps({"ran": ran, "state": status.state, "error": status.error, "subjects": [m.subject for m, _ in sent]}))


asyncio.run(main())
"""


def test_a_worker_that_never_calls_send_still_runs_mail_jobs() -> None:
    """A worker builds the app and runs whatever is queued: `mail.send` must be registered by the app's
    features alone, not by a `send()` call or a hand-made import of `bast.mail.job`."""
    done = subprocess.run([sys.executable, "-c", WORKER_SCRIPT], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout.splitlines()[-1]) == {
        "ran": 1,
        "state": "succeeded",
        "error": None,
        "subjects": ["From a worker"],
    }


@both_drivers
async def test_a_queue_failure_after_commit_is_logged_and_leaks_no_message(
    build: Build, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    await build_mail(build)

    async def broken(envelope: Any) -> None:
        raise RuntimeError("queue is down")

    monkeypatch.setattr(runtime(), "enqueue", broken)

    class Notify(Action):
        """Send a message while the queue is down."""

        policy = "public"

        async def handle(self, ctx: Context) -> str:
            attachment = Attachment(filename="a.txt", content=TOKEN.encode())
            await send("a@example.com", "Hi there", f"token {TOKEN}", html=f"<p>{TOKEN}</p>", attachments=[attachment])
            return "done"

    with caplog.at_level(logging.DEBUG):
        result = await run_action(spec_for(Notify), {}, actor=SYSTEM, organization_id=None, via="internal")
    assert result == "done"  # the action had already committed
    assert "Could not send mail 'Hi there' to 1 recipient(s)" in caplog.text
    assert TOKEN not in caplog.text
    assert base64.b64encode(TOKEN.encode()).decode() not in caplog.text
    assert "mail.send" not in caplog.text and '"mailer"' not in caplog.text  # nor the job's inputs


# --- queued mail is encrypted (AES-256-GCM, key from APP_KEY) and needs APP_KEY ---------------------------


async def stored_text() -> str:
    """Everything the queue stores, as text: what someone with read access to it could see."""
    from bast.jobs.drivers.memory import MemoryDriver

    queue = runtime().driver
    if isinstance(queue, MemoryDriver):
        return repr(vars(queue))
    from bast.jobs.drivers.redis import RedisDriver

    assert isinstance(queue, RedisDriver)
    chunks: list[str] = []
    async for key in queue.redis.scan_iter(match=f"{queue.prefix}*"):
        kind = await queue.redis.type(key)  # pyright: ignore[reportGeneralTypeIssues]
        kind = kind.decode() if isinstance(kind, bytes) else kind
        if kind == "hash":
            chunks.append(repr(await queue.redis.hgetall(key)))  # pyright: ignore[reportGeneralTypeIssues]
        elif kind == "string":
            chunks.append(repr(await queue.redis.get(key)))
        elif kind == "list":
            chunks.append(repr(await queue.redis.lrange(key, 0, -1)))  # pyright: ignore[reportGeneralTypeIssues]
        elif kind == "zset":
            chunks.append(repr(await queue.redis.zrange(key, 0, -1)))
    return "\n".join(chunks)


@both_drivers
async def test_a_queued_password_reset_mail_is_not_readable_in_the_queue(build: Build) -> None:
    from bast.auth.actions import RequestPasswordReset
    from tests.jobs.conftest import make_user

    await build_mail(build, mail_from_address="shop@example.com")
    await make_user("owner@example.com")
    await run_action(spec_for(RequestPasswordReset), {"email": "owner@example.com"}, actor=SYSTEM, organization_id=None, via="internal")
    [envelope] = await queued()
    stored = await stored_text()

    assert await run_mail() == 1
    [(message, _)] = memory().sent
    assert message.text is not None
    token = message.text.split("token: ", 1)[1].split()[0]
    for secret in (token, "Reset your password", "Someone asked to reset", "owner@example.com"):
        assert secret not in stored
        assert secret not in json.dumps(envelope.inputs)
    status = await status_of(envelope.job_id)
    assert token not in repr(status)


@both_drivers
async def test_a_mail_job_round_trips_through_the_encrypted_inputs(build: Build) -> None:
    await build_mail(build)
    attachment = Attachment(filename="a.txt", content=TOKEN.encode(), content_type="text/plain")
    await send("a@example.com", "Hi", f"token {TOKEN}", html=f"<p>{TOKEN}</p>", attachments=[attachment], tags={"k": "v"})
    [envelope] = await queued()
    assert set(envelope.inputs) == {"message", "mailer"}
    assert isinstance(envelope.inputs["message"], str)  # the ciphertext, not the message's fields
    assert TOKEN not in json.dumps(envelope.inputs) and base64.b64encode(TOKEN.encode()).decode() not in json.dumps(envelope.inputs)

    assert await run_mail() == 1
    [(message, _)] = memory().sent
    assert (message.text, message.html, message.attachments, message.tags) == (
        f"token {TOKEN}", f"<p>{TOKEN}</p>", (attachment,), {"k": "v"}
    )


@both_drivers
async def test_a_ciphertext_that_does_not_decrypt_parks_at_once_and_is_never_logged(
    build: Build, caplog: pytest.LogCaptureFixture
) -> None:
    await build_mail(build)
    good = seal(Message(to=("a@example.com",), subject="Hi", text="Body").to_json())
    raw = bytearray(base64.b64decode(good))
    raw[-1] ^= 1  # one bit of the tag
    forged = base64.b64encode(bytes(raw)).decode()
    with caplog.at_level(logging.DEBUG):
        queued_job = await queue_as(SendMail, {"message": forged, "mailer": "memory"}, ref_of(system("mail"), None))
        assert queued_job.queued
        job_id = queued_job.job_id
        assert await run_mail() == 1
    status = await status_of(job_id)
    assert (status.state, status.attempts) == ("failed", 1)  # retries = 5, none used
    assert memory().sent == []
    assert forged not in caplog.text and forged[:24] not in caplog.text


@both_drivers
async def test_a_tampered_queued_mail_is_refused(build: Build) -> None:
    from tests.jobs.conftest import tamper

    await build_mail(build)
    await send("a@example.com", "Hi", "Body")
    [envelope] = await queued()
    raw = bytearray(base64.b64decode(envelope.inputs["message"]))
    raw[20] ^= 1
    await tamper(envelope.job_id, {"inputs": {**envelope.inputs, "message": base64.b64encode(bytes(raw)).decode()}})
    assert await run_mail() == 1
    [parked] = await runtime().driver.parked()
    assert (parked.state, parked.error) == ("failed", "EnvelopeRejected")
    assert memory().sent == []


def test_ciphertext_is_bound_to_app_key_and_purpose(monkeypatch: pytest.MonkeyPatch) -> None:
    from bast import settings as settings_module

    def use_key(key: str) -> None:
        monkeypatch.setattr(settings_module, "_settings", Settings(app_key=SecretStr(key)))

    use_key("k" * 32)
    data = {"subject": "Hi", "text": TOKEN}
    sealed = seal(data)
    assert unseal(sealed) == data
    assert seal(data) != sealed  # a fresh nonce every time
    use_key("j" * 32)
    with pytest.raises(ValueError):
        unseal(sealed)
    with pytest.raises(ValueError):
        unseal("not base64!")
    with pytest.raises(ValueError):
        unseal(base64.b64encode(b"short").decode())


@pytest.mark.parametrize("app_key", [None, "", "x" * 31])
def test_mail_with_jobs_needs_an_app_key_of_32_bytes(fresh_process: None, app_key: str | None) -> None:
    with pytest.raises(ConfigurationError, match="APP_KEY") as info:
        Bast(
            features=["jobs", "mail"],
            settings=Settings(app_key=None if app_key is None else SecretStr(app_key), queue_driver="memory", mail_mailer="memory"),
        )
    assert "panther generate:key" in str(info.value)


def test_mail_without_jobs_needs_no_app_key(fresh_process: None) -> None:
    app = Bast(features=["mail"], settings=Settings(app_key=None, mail_mailer="memory"))
    assert "mail" in app.features


@both_drivers
async def test_an_unsigned_mail_job_is_rejected_and_nothing_is_sent(build: Build) -> None:
    from dataclasses import replace

    await build_mail(build)
    jobs = runtime()
    now = jobs.clock()
    message = seal(Message(to=("victim@example.com",), subject="Hi", text="Body", sender="ceo@example.com").to_json())
    envelope = Envelope(
        job_id="unsigned-1", name="mail.send", queue="mail", inputs={"message": message, "mailer": "memory"},
        actor=ref_of(system("mail"), None), organization_id=None, max_retries=5, timeout=120.0,
        enqueued_at=now, not_before=now,
    )
    await jobs.enqueue(replace(envelope, signature=None))
    assert await run_mail() == 1
    status = await status_of("unsigned-1")
    assert (status.state, status.error) == ("failed", "EnvelopeRejected")
    assert memory().sent == []


def test_mail_with_jobs_without_cryptography_names_the_extra(fresh_process: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "cryptography", None)  # import fails as if it were not installed
    monkeypatch.setitem(sys.modules, "cryptography.hazmat.primitives.ciphers.aead", None)
    with pytest.raises(ConfigurationError, match=r"Bast\[jobs\]"):
        Bast(
            features=["jobs", "mail"],
            settings=Settings(app_key=SecretStr("k" * 32), queue_driver="memory", mail_mailer="memory"),
        )


async def test_a_refused_push_is_an_error_never_a_silently_lost_mail(build: Build, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """`queue_as` reports a push the queue refused (a job with that id already existed) as
    `queued=False`: the mail was not queued, so `send` must not pretend it was."""
    await build_mail(build)

    async def refused(envelope: Any) -> bool:
        return False

    monkeypatch.setattr(runtime(), "enqueue", refused)
    with pytest.raises(RuntimeError, match="not queued"):
        await send("a@example.com", "Hi", f"token {TOKEN}")  # outside any action: raised

    class Notify(Action):
        """Send a message the queue refuses."""

        policy = "public"

        async def handle(self, ctx: Context) -> str:
            await send("a@example.com", "Hi there", f"token {TOKEN}")
            return "done"

    with caplog.at_level(logging.DEBUG):
        assert await run_action(spec_for(Notify), {}, actor=SYSTEM, organization_id=None, via="internal") == "done"
    assert "Could not send mail 'Hi there' to 1 recipient(s)" in caplog.text  # after commit: logged
    assert TOKEN not in caplog.text


# --- idempotency key and max age (a replayed or very late mail) --------------------------------------


def record_keys(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    """The idempotency key each delivery through the memory mailer saw."""
    from bast.mail.transport import idempotency_key

    transport = memory()
    seen: list[str | None] = []
    original = transport.send

    async def send_recording(message: Message, *, sender: str) -> Any:
        seen.append(idempotency_key())
        return await original(message, sender=sender)

    monkeypatch.setattr(transport, "send", send_recording)
    return seen


@both_drivers
async def test_every_attempt_of_a_mail_job_carries_the_same_idempotency_key(
    build: Build, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    await build_mail(build)
    keys = record_keys(monkeypatch)
    memory().fail_with = RetryableMailError("timed out, but the provider took it")
    await send("a@example.com", "Hi", "Body")
    [envelope] = await queued()
    assert await run_mail() == 1
    clock.advance(30)
    memory().fail_with = None
    assert await run_mail() == 1
    assert keys == [f"bast-mail-{envelope.job_id}"] * 2


async def test_mail_sent_without_jobs_carries_no_idempotency_key(build: Build, monkeypatch: pytest.MonkeyPatch) -> None:
    await build((*(f for f in JOBS if f != "jobs"), "mail"), mail_mailer="memory")
    keys = record_keys(monkeypatch)
    await send("a@example.com", "Hi", "Body")
    assert keys == [None]


@both_drivers
async def test_a_mail_job_older_than_its_max_age_is_parked_and_never_sent(build: Build, clock: Clock) -> None:
    await build_mail(build)
    await send("a@example.com", "Hi", "Body")
    [envelope] = await queued()
    clock.advance(86_400.5)  # the default MAIL_JOB_MAX_AGE, a day
    assert await run_mail() == 1
    assert memory().sent == []
    status = await status_of(envelope.job_id)
    assert (status.state, status.error) == ("failed", "MailExpired")
    assert [p.id for p in await runtime().driver.parked()] == [envelope.job_id]


@both_drivers
async def test_a_mail_job_within_its_max_age_is_sent(build: Build, clock: Clock) -> None:
    await build_mail(build, mail_job_max_age=7200)
    await send("a@example.com", "Hi", "Body")
    clock.advance(7199)
    assert await run_mail() == 1
    assert [m.subject for m, _ in memory().sent] == ["Hi"]


@both_drivers
async def test_a_retry_past_the_max_age_is_parked(build: Build, clock: Clock) -> None:
    await build_mail(build, mail_job_max_age=3600)
    memory().fail_with = RetryableMailError("provider down")
    await send("a@example.com", "Hi", "Body")
    [envelope] = await queued()
    assert await run_mail() == 1
    clock.advance(3601)
    memory().fail_with = None
    assert await run_mail() == 1
    assert memory().sent == []
    assert (await status_of(envelope.job_id)).error == "MailExpired"


def test_mail_job_max_age_is_at_least_an_hour() -> None:
    from pydantic import ValidationError

    assert Settings(mail_job_max_age=3600).mail_job_max_age == 3600
    with pytest.raises(ValidationError):
        Settings(mail_job_max_age=3599)


@both_drivers
async def test_jobs_retry_of_an_expired_mail_expires_it_again_and_the_error_says_how_to_recover(
    build: Build, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    from bast import cli

    await build_mail(build)
    await send("a@example.com", "Hi", "Body")
    [envelope] = await queued()
    clock.advance(86_401)
    with caplog.at_level(logging.ERROR):
        assert await run_mail() == 1
    await cli._requeue(envelope.job_id)  # pyright: ignore[reportPrivateUsage]
    assert await run_mail() == 1  # `enqueued_at` is signed and kept: it is still too old
    assert memory().sent == []
    assert (await status_of(envelope.job_id)).error == "MailExpired"
    assert "MAIL_JOB_MAX_AGE" in caplog.text


@both_drivers
async def test_raising_mail_job_max_age_lets_an_expired_mail_be_retried(build: Build, clock: Clock) -> None:
    from bast import cli
    from bast.settings import get_settings

    await build_mail(build)
    await send("a@example.com", "Hi", "Body")
    [envelope] = await queued()
    clock.advance(86_401)
    assert await run_mail() == 1
    get_settings().mail_job_max_age = 2 * 86_400  # the operator raises it, as the error says
    await cli._requeue(envelope.job_id)  # pyright: ignore[reportPrivateUsage]
    assert await run_mail() == 1
    assert [m.subject for m, _ in memory().sent] == ["Hi"]


async def test_send_mail_outside_a_worker_refuses_rather_than_skip_the_age_check() -> None:
    with pytest.raises(ConfigurationError, match="worker"):
        await SendMail().handle(None, "x", None)  # type: ignore[arg-type]
