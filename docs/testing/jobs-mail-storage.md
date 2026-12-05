# Testing jobs, mail and storage

Jobs, mail and files all reach outside the request: a queue, a provider, a disk. Bast gives each a
test double that needs no server: an in-process queue, a memory mailer and a local disk in a
temporary directory. This page uses the `app`, `client` and `outbox` fixtures from
[Testing a Bast app](index.md#one-database-per-test).

## Jobs

Set `queue_driver="memory"` (the fixture does). The queue then lives in the process that dispatches,
and **nothing runs until your test calls `run_pending`**:

```python
# tests/test_jobs_mail_storage.py
import httpx

import bast
from bast.jobs import run_pending
from bast.storage import disk

from tests.helpers import sign_up


async def write_note(client: httpx.AsyncClient, headers: dict[str, str]) -> None:
    await client.post("/api/notebooks", json={"name": "Work"}, headers=headers)
    await client.post(
        "/api/notes", json={"notebook_id": 1, "title": "Plan", "body": "Ship it"}, headers=headers
    )


async def test_a_queued_export_writes_the_file(client: httpx.AsyncClient) -> None:
    headers = await sign_up(client, "ada@example.com", "Acme")
    await write_note(client, headers)

    queued = await client.post("/api/notes/1/queue-export", headers=headers)
    job_id = queued.json()["job_id"]

    status = await client.post("/api/jobs/status", json={"job_id": job_id}, headers=headers)
    assert status.json()["state"] == "queued"  # nothing runs until you say so

    assert await run_pending() == 1

    status = await client.post("/api/jobs/status", json={"job_id": job_id}, headers=headers)
    assert status.json()["state"] == "succeeded"
    async with bast.context(actor=bast.system("test"), org=1):
        assert await disk().read("exports/note-1.txt") == b"Ship it"
```

The job under test (`ExportNote`, queued by the `QueueExport` action) is:

```python
# actions/share.py (the export part)
class ExportNote(Job):
    """Write a note's body to the disk as a text file."""

    policy = "notes.export"

    async def handle(self, ctx: Context, note: Note) -> None:
        await disk().put(f"exports/note-{note.id}.txt", note.body.encode(), content_type="text/plain")


class QueueExport(Action):
    """Queue the export of a note."""

    policy = "notes.export"

    async def handle(self, ctx: Context, note: Note) -> dict[str, str]:
        return {"job_id": await ExportNote.dispatch(note_id=note.id)}
```

What `run_pending` does, and does not do:

- `await run_pending()` runs every **due** job on the `default` queue until none is left and returns how
  many ran. `run_pending(queues=["default", "mail"])` serves more queues. A job on a queue you do not
  name stays queued.
- **A job that is not due stays queued.** A job dispatched with `delay=60`, and a failed job waiting
  out its backoff, are not run, so a test sees them as not yet run. The clock is the real one; do not
  sleep in a test, assert on the first attempt.
- A job runs through the same pipeline as any action: its policy applies, it is audited, and it runs as
  the actor that queued it, in the organization it was queued in. Outside any context, a dispatch runs
  as the system actor `dispatch` in no organization.
- Read the outcome with the job-status endpoint (`POST /api/jobs/status`), as above, or in GraphQL with
  `jobStatus(jobId: ...)`. The states are `queued`, `running`, `retrying`, `succeeded`, `failed` and
  `denied`. Only the actor that queued the job (or an owner or admin) may read it.
- `panther worker`, `panther scheduler` and `panther jobs:failed` need Redis and refuse the memory
  driver, so a test cannot start them. Test the job's `handle` through `run_pending`; test scheduling
  separately by reading `config/schedule.py` (see [Schedule a recurring job](../how-to/recurring-job.md)).

A job's failure and retries look like this from a test:

```python
@policy("tests.explode")
def _explode_policy(actor: bast.Actor, record: object | None = None) -> bool:
    return True


class Explode(Job):
    """A job that always fails (declared here because only this test needs it)."""

    policy = "tests.explode"
    retries = 2

    async def handle(self, ctx: Context, label: str) -> None:
        raise RuntimeError("boom")


async def test_a_failed_job_waits_for_its_backoff(app: bast.Bast) -> None:
    await Explode.dispatch(label="x")  # outside any context: runs as a system actor

    assert await run_pending() == 1  # the first attempt fails
    assert await run_pending() == 0  # the retry is not due for several seconds

    await Explode.dispatch(label="later", delay=60)
    assert await run_pending() == 0  # a delayed job is not due either
```

A job declared in a test module is served by every app the session builds (see
[what is shared between tests](index.md#what-is-shared-between-tests)), so declare one at the top of the
module, once, and only when a real job cannot show the case.

## Mail

With `mail_mailer="memory"` the app sends through `MemoryTransport`, which keeps every message in its
`sent` list as `(message, sender)` pairs. To hold on to that transport, register your own instance under
the name `memory` before building the app. This is the `outbox` fixture in the setup page:

```python
@pytest.fixture
def outbox() -> MemoryTransport:
    """Every message the app sends lands in `outbox.sent`."""
    transport = MemoryTransport()
    register_transport("memory", lambda config: transport)
    return transport
```

(`register_transport` replaces a built-in name, and `MemoryTransport` lives in
`bast.mail.transports.memory`.) Build the `app` fixture after `outbox`, which the setup page's fixture
already does by taking `outbox` as a parameter.

**Where the message goes depends on the `jobs` feature.** With it on, a message is queued as a job on
the `mail` queue and a worker sends it, so a test must run that queue:

```python
async def test_mail_is_queued_on_the_mail_queue(client: httpx.AsyncClient, outbox: MemoryTransport) -> None:
    headers = await sign_up(client, "ada@example.com", "Acme")
    await write_note(client, headers)

    await client.post("/api/notes/1/share", json={"email": "bob@example.com"}, headers=headers)
    assert outbox.sent == []  # queued, not sent

    assert await run_pending() == 0  # the default queue is empty
    assert await run_pending(queues=["mail"]) == 1

    message, _sender = outbox.sent[0]
    assert message.to == ("bob@example.com",)
    assert message.subject == "Note: Plan"
    assert message.text == "Ship it"
```

The action under test sends with `bast.mail.send`:

```python
class ShareNote(Action):
    """Email a note to someone."""

    policy = "notes.share"

    async def handle(self, ctx: Context, note: Note, email: str) -> dict[str, bool]:
        await send(email, f"Note: {note.title}", note.body or "(empty)")
        return {"sent": True}
```

Without `jobs`, the message is sent in the request, after the action commits, so the outbox is full as
soon as the response comes back and no `run_pending` is needed. This test builds its own app without
`jobs`:

```python
async def test_without_jobs_mail_goes_out_after_the_commit(tmp_path: Path, outbox: MemoryTransport) -> None:
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{tmp_path}/nojobs.db",
        app_key=SecretStr("test-key-at-least-32-bytes-long-xxxx"),
        mail_mailer="memory",
        storage_root=str(tmp_path / "storage"),
    )
    app = create_app(settings, features=["database", "auth", "organizations", "mail", "storage"])
    async with app.database.engine.begin() as conn:
        await conn.run_sync(registry.metadata.create_all)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            headers = await sign_up(client, "ada@example.com", "Acme")
            await write_note(client, headers)
            await client.post("/api/notes/1/share", json={"email": "bob@example.com"}, headers=headers)
        assert len(outbox.sent) == 1  # no queue, no run_pending
    finally:
        await app.database.engine.dispose()
```

### A failing provider

Set `outbox.fail_with` to a mail error and the transport raises it instead of recording the message:

```python
async def test_a_failing_provider_sends_nothing(client: httpx.AsyncClient, outbox: MemoryTransport) -> None:
    headers = await sign_up(client, "ada@example.com", "Acme")
    await write_note(client, headers)
    outbox.fail_with = RetryableMailError("the provider is down")

    response = await client.post("/api/notes/1/share", json={"email": "bob@example.com"}, headers=headers)
    assert response.status_code == 200  # the request does not wait on the provider
    await run_pending(queues=["mail"])

    assert outbox.sent == []
```

- `RetryableMailError` (a network error, a timeout, a 429 or 5xx): the queued job is retried with
  backoff, so after one `run_pending` it is waiting for its retry.
- `PermanentMailError` (a refused recipient, bad credentials): the job is parked at once, with no
  retries.
- Without `jobs`, a failed send is logged and not raised, so the request still succeeds.

The memory transport sends from `""` when no `MAIL_FROM_ADDRESS` is set; set `mail_from_address` in the
test settings if you assert on the sender. See [Send an email](../how-to/send-email.md).

## Storage

Point `storage_root` at a directory under `tmp_path` (the fixture does) and the default `local` disk
writes there and nowhere else. `disk()` works inside an action, a job or a `bast.context` block. With
`organizations` on, a context with `org=1` sees organization 1's view of the disk, so a file written by
a job queued in that organization is read back with `org=1`:

```python
async with bast.context(actor=bast.system("test"), org=1):
    assert await disk().read("exports/note-1.txt") == b"Ship it"
```

Without an organization, `disk()` fails closed (`PolicyDenied`) in a context that came through a
door; a context you open yourself with `bast.system(...)` and `org=None` sees the whole disk. See
[Upload and download files](../how-to/files.md).

Links are signed URLs served by the app itself (`GET` and `PUT /storage/<disk>/<path>`), so the client
can follow them. The link's host (`APP_URL`) is ignored by the ASGI transport; only the path and query
count:

```python
async def test_the_local_disk_serves_upload_and_download_links(client: httpx.AsyncClient) -> None:
    await sign_up(client, "ada@example.com", "Acme")

    async with bast.context(actor=bast.system("test"), org=1):
        upload = await disk().upload_link("avatars/ada.txt", content_type="text/plain", max_bytes=100)
    sent = await client.put(upload.url, content=b"hello", headers=dict(upload.headers))
    assert sent.status_code == 200

    async with bast.context(actor=bast.system("test"), org=1):
        assert await disk().read("avatars/ada.txt") == b"hello"
        url = await disk().download_link("avatars/ada.txt", filename="ada.txt")
    fetched = await client.get(url)
    assert fetched.content == b"hello"
    assert fetched.headers["content-disposition"].startswith('attachment; filename="ada.txt"')
```

The upload must send exactly the `Content-Type` the link was made for (here, from `upload.headers`), and
a body larger than `max_bytes` is refused with `413`.

For S3, Spaces or R2, do not point tests at the real service. Test your code against the local disk,
and run the same checks against MinIO when you need the S3 behaviour (presigned POST fields, size
limits): see [Use S3, Spaces or MinIO](../how-to/s3.md#test-against-minio).

## External services

Bast has nothing to mock for your own HTTP calls, so the way to test them is yours to choose. The
simplest is one function that builds the client, which a test replaces:

```python
# actions/quote.py
import httpx

from bast import Action, Context

from models.notes import Note


def quotes_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url="https://quotes.example.com", timeout=5)


class QuoteNote(Action):
    """Look up a quote to go with a note."""

    policy = "notes.get"
    mutates = False

    async def handle(self, ctx: Context, note: Note) -> dict[str, str]:
        async with quotes_client() as client:
            response = await client.get("/random", params={"topic": note.title})
        response.raise_for_status()
        return {"quote": response.json()["text"]}
```

```python
from actions import quote


async def test_an_external_call_is_replaced_by_a_mock(client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    headers = await sign_up(client, "ada@example.com", "Acme")
    await write_note(client, headers)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"text": "A plan is a guess"})

    monkeypatch.setattr(
        quote,
        "quotes_client",
        lambda: httpx.AsyncClient(base_url="https://quotes.example.com", transport=httpx.MockTransport(handler)),
    )

    response = await client.post("/api/notes/1/quote", headers=headers)

    assert response.json() == {"quote": "A plan is a guess"}
    assert str(seen[0].url) == "https://quotes.example.com/random?topic=Plan"
```

`httpx.MockTransport` answers from a function and never opens a socket. Patch the name where the action
looks it up (`quote.quotes_client`), not where it is defined. Third-party libraries such as `respx` or
`pytest-httpx` do the same job with less wiring; Bast does not depend on them and these examples were not
run with them.

## Contract suites

Two kinds of code can be tested against the same suite Bast's own implementations pass:

- **A mail transport** you write: subclass `bast.mail.testing.TransportContract` and implement five
  hooks. `panther create:mailer Postmark` generates this file for you (see
  [Write a mail transport](../how-to/mail-transport.md)).
- **A disk** that implements the `bast.storage.Disk` protocol: subclass `bast.storage.testing.DiskContract`
  and implement `make_disk`, which must return a disk over empty, isolated storage.

```python
# tests/test_contracts.py
from pathlib import Path
from typing import Literal

import pytest

from bast.mail import Message, Transport
from bast.mail.testing import TransportContract
from bast.storage import Disk
from bast.storage.local import LocalDisk
from bast.storage.testing import DiskContract

from mailers.postmark import PostmarkTransport


class TestPostmark(TransportContract):
    def make_transport(self) -> Transport:
        return PostmarkTransport()

    def make_failing_transport(self, kind: Literal["retryable", "permanent"]) -> Transport:
        return PostmarkTransport(fail=kind)

    def delivered(self, transport: Transport) -> list[Message]:
        assert isinstance(transport, PostmarkTransport)
        return [message for message, _ in transport.sent]

    def delivered_senders(self, transport: Transport) -> list[str]:
        assert isinstance(transport, PostmarkTransport)
        return [sender for _, sender in transport.sent]


class TestLocalDiskContract(DiskContract):
    @pytest.fixture(autouse=True)
    def _root(self, tmp_path: Path) -> None:
        self.root = tmp_path / "disk"

    def make_disk(self) -> Disk:
        return LocalDisk("local", self.root, url="http://localhost:8000", signing_key=b"k" * 32)
```

The transport half is what `panther create:mailer` writes, with the generated in-memory fake in
`mailers/postmark.py`. The disk half runs the suite against Bast's own `LocalDisk` (an internal class,
imported here only to show the shape); you would put your own `Disk` there. Note that Bast builds disks
only from the `local` and `s3` drivers in `config/storage.py`: there is no way to register a custom disk
class with the app, so `DiskContract` is for a disk you use directly or contribute to Bast.

Both suites need only `pytest` and `pytest-asyncio`, and run without the `app` fixture.

## Related

- [Testing a Bast app](index.md)
- [Testing over HTTP](http.md)
- [Run a background job](../how-to/background-job.md)
- [Send an email](../how-to/send-email.md)
- [Upload and download files](../how-to/files.md)
