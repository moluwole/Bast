# Testing jobs, mail and storage

Jobs, mail and files all reach outside the request: a queue, a provider, a disk. Bast gives each a
test double that needs no server: an in-process queue, a memory mailer and a local disk in a
temporary directory. This page tests the notes app's own jobs and files, with the `app`, `client` and
`outbox` fixtures from [Testing a Bast app](index.md#one-database-per-test): the digest job
(`MailDigest`, queued by `RequestDigest` and when a note is pinned), the invitation mail and the file
attachments.

## Jobs

Set `queue_driver="memory"` (the fixture does). The queue then lives in the process that dispatches,
and **nothing runs until your test calls `run_pending`**. The job under test is the notes app's
`MailDigest` (the [tutorial](../tutorial/background-work.md) wrote it):

```python
--8<-- "examples/notes/actions/digest.py:job"
```

and the action that queues it:

```python
--8<-- "examples/notes/actions/digest.py:action"
```

```python
# tests/test_jobs_mail_storage.py
import httpx
import pytest

import bast
from bast import Actor
from bast.jobs import run_pending
from bast.mail import RetryableMailError
from bast.mail.transports.memory import MemoryTransport
from bast.storage import disk

from actions.digest import MailDigest
from models.files import NoteFile
from tests.helpers import register


async def write_note(client: httpx.AsyncClient, headers: dict[str, str]) -> int:
    notebook = await client.post("/api/notebooks", json={"name": "Work"}, headers=headers)
    note = await client.post(
        "/api/notes", json={"notebook_id": notebook.json()["id"], "title": "Plan", "body": "Ship it"}, headers=headers
    )
    return note.json()["id"]


async def test_a_requested_digest_runs_when_you_say_so(client: httpx.AsyncClient) -> None:
    headers = await register(client, "ada@example.com", "Acme")

    queued = await client.post("/api/notes/digest", headers=headers)
    job_id = queued.json()["job_id"]

    status = await client.post("/api/jobs/status", json={"job_id": job_id}, headers=headers)
    assert status.json()["state"] == "queued"  # nothing runs until you say so

    assert await run_pending() == 1

    status = await client.post("/api/jobs/status", json={"job_id": job_id}, headers=headers)
    assert status.json()["state"] == "succeeded"
    assert status.json()["done"] == status.json()["total"]  # the job reported its progress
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

Two more cases from the same job: one that is not due, and one the pipeline refuses.

```python
# tests/test_jobs_mail_storage.py (continued)
async def test_a_delayed_job_is_not_due(client: httpx.AsyncClient) -> None:
    await register(client, "ada@example.com", "Acme")

    async with bast.context(actor=Actor("user", "1"), org=1, label="test"):
        await MailDigest.dispatch(delay=60)  # queued when the block commits

    assert await run_pending() == 0  # a delayed job is not due yet


async def test_a_job_for_someone_who_does_not_exist_is_denied(client: httpx.AsyncClient) -> None:
    headers = await register(client, "ada@example.com", "Acme")

    async with bast.context(actor=Actor("user", "99"), org=1, label="test"):  # there is no user 99
        job_id = await MailDigest.dispatch()

    assert await run_pending() == 1
    status = await client.post("/api/jobs/status", json={"job_id": job_id}, headers=headers)
    assert status.json()["state"] == "denied"
```

Prefer real jobs, as here, to jobs declared inside a test. A job declared in a test module is served by
every app the session builds (see [what is shared between tests](index.md#what-is-shared-between-tests)),
so when a real job cannot show the case, declare one at the top of the module, once.

## Mail

With `mail_mailer="memory"` the app sends through `MemoryTransport`, which keeps every message in its
`sent` list as `(message, sender)` pairs. To hold on to that transport, register your own instance under
the name `memory` before building the app. This is the `outbox` fixture in the [setup page](index.md#one-database-per-test):

```python
@pytest.fixture
def outbox() -> MemoryTransport:
    """Every message the app sends lands in `outbox.sent`."""
    transport = MemoryTransport()
    register_transport("memory", lambda config: transport)
    return transport
```

(`register_transport` replaces a built-in name, and `MemoryTransport` lives in
`bast.mail.transports.memory`.) The `app` fixture takes `outbox` as a parameter, so the transport is
registered before the app is built.

**Where the message goes depends on the `jobs` feature.** With it on, a message is queued as a job on
the `mail` queue and a worker sends it, so a test must run that queue. The notes app mails a digest when
a note is pinned: the `note.pinned` handler queues `MailDigest`, and the job queues the mail.

```python
# tests/test_jobs_mail_storage.py (continued)
async def test_pinning_mails_a_digest_through_the_mail_queue(
    client: httpx.AsyncClient, outbox: MemoryTransport
) -> None:
    headers = await register(client, "ada@example.com", "Acme")
    note_id = await write_note(client, headers)

    await client.post(f"/api/notes/{note_id}/pin", headers=headers)
    assert await run_pending() == 1  # the MailDigest job, on the default queue
    assert outbox.sent == []  # it queued the mail, which waits on the mail queue

    assert await run_pending(queues=["mail"]) == 1

    message, _sender = outbox.sent[0]
    assert message.to == ("ada@example.com",)
    assert message.subject == "Your pinned notes"
    assert "- Plan" in (message.text or "")
```

Without `jobs`, the message is sent in the request, after the action commits, so the outbox is full as
soon as the response comes back and no `run_pending` is needed. This test builds its own app without
`jobs`, and uses an invitation (which `auth` sends by mail) because the digest needs the queue:

```python
# tests/test_jobs_mail_storage.py (continued)
from pathlib import Path

from pydantic import SecretStr

from bast import Bast, Settings
from bast.models import registry


async def test_without_jobs_mail_goes_out_after_the_commit(tmp_path: Path, outbox: MemoryTransport) -> None:
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{tmp_path}/nojobs.db",
        app_key=SecretStr("test-key-at-least-32-bytes-long-xxxx"),
        mail_mailer="memory",
        storage_root=str(tmp_path / "storage"),
    )
    app = Bast(
        modules=["models", "policies", "actions"],
        features=["database", "auth", "organizations", "mail", "storage"],
        settings=settings,
    )
    async with app.database.engine.begin() as conn:
        await conn.run_sync(registry.metadata.create_all)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            headers = await register(client, "ada@example.com", "Acme")
            invited = await client.post(
                "/api/auth/invitations", json={"email": "bob@example.com", "role": "member"}, headers=headers
            )
            assert invited.status_code == 200
        assert len(outbox.sent) == 1  # no queue, no run_pending
    finally:
        await app.database.engine.dispose()
```

### A failing provider

Set `outbox.fail_with` to a mail error and the transport raises it instead of recording the message:

```python
# tests/test_jobs_mail_storage.py (continued)
async def test_a_failing_provider_sends_nothing(client: httpx.AsyncClient, outbox: MemoryTransport) -> None:
    headers = await register(client, "ada@example.com", "Acme")
    note_id = await write_note(client, headers)
    outbox.fail_with = RetryableMailError("the provider is down")

    pinned = await client.post(f"/api/notes/{note_id}/pin", headers=headers)
    assert pinned.status_code == 200  # the request does not wait on the provider
    await run_pending()  # the digest job queues the mail
    assert await run_pending(queues=["mail"]) == 1  # the first attempt fails

    assert outbox.sent == []
    assert await run_pending(queues=["mail"]) == 0  # the retry is not due for several seconds
```

- `RetryableMailError` (a network error, a timeout, a 429 or 5xx): the queued job is retried with
  backoff, so after one `run_pending` it is waiting for its retry, as above.
- `PermanentMailError` (a refused recipient, bad credentials): the job is parked at once, with no
  retries.
- Without `jobs`, a failed send is logged and not raised, so the request still succeeds.

The memory transport sends from `""` when no `MAIL_FROM_ADDRESS` is set; set `mail_from_address` in the
test settings if you assert on the sender. See [Send an email](../how-to/send-email.md).

## Storage

Point `storage_root` at a directory under `tmp_path` (the fixture does) and the default `local` disk
writes there and nowhere else. `disk()` works inside an action, a job or a `bast.context` block. With
`organizations` on, a context with `org=1` sees organization 1's view of the disk, so a file written
through a link made for a request in that organization is read back with `org=1`. The notes app's
`AttachFile` action answers with an upload link; a test follows it and reads the file from the disk:

```python
# tests/test_jobs_mail_storage.py (continued)
async def test_an_attached_file_lands_on_the_disk(client: httpx.AsyncClient) -> None:
    headers = await register(client, "ada@example.com", "Acme")
    note_id = await write_note(client, headers)

    ticket = (
        await client.post(
            f"/api/notes/{note_id}/attach-file",
            json={"filename": "agenda.txt", "content_type": "text/plain"},
            headers=headers,
        )
    ).json()
    sent = await client.put(ticket["url"], content=b"Mon: write docs", headers=ticket["headers"])
    assert sent.status_code == 200

    async with bast.context(actor=bast.system("test"), org=1):
        record = await NoteFile.find_or_fail(ticket["file_id"])
        assert await disk().read(record.path) == b"Mon: write docs"
```

Without an organization, `disk()` fails closed (`PolicyDenied`) in a context that came through a
door; a context you open yourself with `bast.system(...)` and `org=None` sees the whole disk. See
[Upload and download files](../how-to/files.md).

Links are signed URLs served by the app itself (`GET` and `PUT /storage/<disk>/<path>`), so the client
can follow them. The link's host (`APP_URL`) is ignored by the ASGI transport; only the path and query
count. To test a link on its own, make it in a context:

```python
# tests/test_jobs_mail_storage.py (continued)
async def test_the_local_disk_serves_upload_and_download_links(client: httpx.AsyncClient) -> None:
    await register(client, "ada@example.com", "Acme")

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
simplest is one function that builds the client, which a test replaces. Add this action to the notes
app (the app has no such action; the example needs a file of its own):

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
# tests/test_quote.py
import httpx
import pytest

from actions import quote
from tests.helpers import register


async def test_an_external_call_is_replaced_by_a_mock(client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    headers = await register(client, "ada@example.com", "Acme")
    notebook = await client.post("/api/notebooks", json={"name": "Work"}, headers=headers)
    created = await client.post(
        "/api/notes", json={"notebook_id": notebook.json()["id"], "title": "Plan"}, headers=headers
    )
    note_id = created.json()["id"]
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"text": "A plan is a guess"})

    monkeypatch.setattr(
        quote,
        "quotes_client",
        lambda: httpx.AsyncClient(base_url="https://quotes.example.com", transport=httpx.MockTransport(handler)),
    )

    response = await client.post(f"/api/notes/{note_id}/quote", headers=headers)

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
  hooks. `panther create:mailer Postmark` generates this file for you, with `mailers/postmark.py`
  beside it (see [Write a mail transport](../how-to/mail-transport.md)); run it in the notes app before
  the example below.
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
