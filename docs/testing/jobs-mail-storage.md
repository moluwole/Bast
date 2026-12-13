# Testing jobs, mail and storage

Jobs, mail and files all reach outside the request: a queue, a provider, a disk. Bast gives each a
stand-in that needs no server: an in-process queue, a memory mailer and a local disk in a temporary
directory. The plugin turns them on, and three fakes read them, so a test asserts on what the app really
did. This page tests the notes app's own jobs, mail and files, with the `client`, `jobs`, `mail` and
`storage` fixtures from [Testing a Bast app](index.md).

| Fake | Fixture | Reads | Needs |
|---|---|---|---|
| `JobsFake` | `jobs` | The memory queue | `jobs` on, `QUEUE_DRIVER=memory` |
| `MailFake` | `mail` | The memory mail transport | `mail` on, `MAIL_MAILER=memory` |
| `StorageFake` | `storage` | The app's local disks | `storage` on |

Each is made from the app with `Fake.for_app(app)`. It raises `ConfigurationError`, saying what to
change, when the feature is off or the driver is not the memory one.

When an assertion fails, the `AssertionError` lists what was actually queued, sent or stored, so the
failure explains itself. It never prints a message body or the payload of a queued mail job: both hold
what the message says (a reset token, say).

## Jobs

With the memory queue, the queue lives in the process that dispatches, and **nothing runs until your
test says so**. The job under test is the notes app's `MailDigest` (the
[tutorial](../tutorial/background-work.md) wrote it), queued when a note is pinned:

```python
--8<-- "examples/notes/actions/digest.py:job"
```

```python title="examples/notes/tests/test_fakes.py"
--8<-- "examples/notes/tests/test_fakes.py:jobs"
```

| Method | What it does |
|---|---|
| `queued(job=None)` | The envelopes waiting, due or not, oldest first. `job` is a class or a name. |
| `assert_queued(job, **payload_subset)` | The last queued run of `job` whose inputs include every item you give; else it fails and lists the queue. |
| `assert_nothing_queued()` | Fails, listing the jobs, unless nothing waits. |
| `await run_all(limit=100, raise_failures=True)` | Runs every due job, and the jobs they queue, until none is due. Returns how many ran. |

What `run_all` does and does not do:

- It serves every queue that has a job on it, and the `default` and `mail` queues. That includes the
  mail job a job queues, which is why the example above ran two jobs: the digest, then its mail.
- **A job that is not due stays queued.** A job dispatched with `delay=60`, and a failed job waiting out
  its backoff, are not run. The clock is the real one: do not sleep in a test, assert on the first
  attempt.
- It stops at `limit` jobs and raises `AssertionError` if another is still due, so a job that queues
  itself for ever fails the test instead of hanging it.
- **A failing job is never silent.** When the queue drains, `run_all` raises `AssertionError` naming
  each job whose last run ended `failed` or `denied`, or that is still waiting to be retried, with
  its error class. A job that failed and then succeeded on a retry is not reported. Pass
  `raise_failures=False` to read the outcome from the job's status yourself.
- A queued payload is shown in a failure, except a mail job's. `assert_queued` with a payload subset on
  `mail.send` raises `ValueError`: assert on what was sent with `MailFake` instead.
- **A job with secret inputs** ([secret inputs](../features/jobs.md#secret-inputs)) is stored with
  `"[redacted]"` in place of each secret, and that is what `queued()` returns and a failure shows.
  `assert_queued` matches on the inputs the job will run with instead, so
  `assert_queued(SetApiToken, token="tok-123")` matches the real value, as JSON (a `SecretStr` as its
  text). This needs the test app's `APP_KEY`, which opens them.
- The job runs through the same pipeline as any action: its policy applies, it is audited, and it runs as
  the actor that queued it, in the organization it was queued in. Outside any context, a dispatch runs as
  the system actor `dispatch` in no organization.

A delayed job, and one that is denied:

```python title="examples/notes/tests/test_fakes.py"
--8<-- "examples/notes/tests/test_fakes.py:delayed"
```

```python title="examples/notes/tests/test_fakes.py"
--8<-- "examples/notes/tests/test_fakes.py:failed"
```

Read a job's outcome with the notes app's `job_status` action, as the last line does. The states are
`queued`, `running`, `retrying`, `succeeded`, `failed` and `denied`. Only the actor that queued the job
(or an owner or admin) may read it.

`panther worker`, `panther scheduler` and `panther jobs:failed` need Redis and refuse the memory
driver, so a test cannot start them. Test the job's `handle` with `run_all`; test scheduling by reading
`config/schedule.py` (see [Schedule a recurring job](../how-to/recurring-job.md)).

`bast.jobs.run_pending` also runs queued jobs on the memory queue. It runs only the queues you name
(`default` unless told otherwise) and answers how many ran. Use it in a script, or when you want to run
one queue at a time. It does not report failures the way `run_all` does.

## Mail

With `MAIL_MAILER=memory` the app sends through a memory transport that keeps every message. `MailFake`
reads it.

**Where the message goes depends on the `jobs` feature.** With it on, a message is queued as a job on the
`mail` queue and a worker sends it, so a test must run the queue before it looks. Without `jobs`, the
memory transport gets the message in the request, after the action commits, so it is there as soon as
the call returns. (A transport that talks to a provider, your own fake of one included, is sent to in a
background task after the commit instead: `await bast.mail.flush()` before you look.)

```python title="examples/notes/tests/test_fakes.py"
--8<-- "examples/notes/tests/test_fakes.py:mail"
```

| Member | What it does |
|---|---|
| `sent` | Every message sent so far, oldest first. |
| `assert_sent(to=None, subject=None, count=None)` | The last message sent to `to` (one of its recipients, case does not matter) with `subject`, when there is one, and exactly `count` of them when you give it. |
| `assert_nothing_sent()` | Fails, listing the messages, unless nothing was sent. |
| `last(to=None)` | The last message sent (to `to`, when given). |

A `Message` has `to`, `subject`, `text` and the rest of what was sent. The notes app's invitation flow
reads the token out of a mail, then accepts it:

```python title="examples/notes/tests/test_notes.py"
--8<-- "examples/notes/tests/test_notes.py:invitation"
```

### A failing provider

To make the provider fail, the test holds the transport itself. Register your own
`MemoryTransport` under the name `memory` before the app is built: `bast_app` is built from
`bast_settings`, so a fixture that `bast_settings` asks for runs first. Then set `fail_with` and the
transport raises it in place of recording the message.

```python title="examples/notes/tests/test_failing_mail.py"
--8<-- "examples/notes/tests/test_failing_mail.py:outbox"
```

```python title="examples/notes/tests/test_failing_mail.py"
--8<-- "examples/notes/tests/test_failing_mail.py:failing"
```

- `RetryableMailError` (a network error, a timeout, a 429 or 5xx): the queued job is retried with
  backoff, so it waits for its retry, as above.
- `PermanentMailError` (a refused recipient, bad credentials): the job is parked at once, with no
  retries.
- Without `jobs`, a failed send is logged and not raised, so the request still succeeds.

A registered transport name stays registered for the whole process, which is why the fixture puts the
plain one back. See [Send an email](../how-to/send-email.md).

## Storage

With the plugin, every disk in `config/storage.py` is a local disk under `tmp_path`, so the default
`local` disk writes there and nowhere else, and an S3 disk becomes a local one. `StorageFake` reads the
files:

```python title="examples/notes/tests/test_fakes.py"
--8<-- "examples/notes/tests/test_fakes.py:storage"
```

| Method | What it does |
|---|---|
| `await files(disk=None, org=None)` | The paths of every file on the disk, sorted. Local disks only: another driver raises `ConfigurationError`. |
| `await assert_stored(path, disk=None, org=None, content=None)` | A file is stored at `path`, with exactly `content` when you give it; else it fails and lists the stored files. |
| `await assert_missing(path, disk=None, org=None)` | Nothing is stored at `path`. |

`disk` names a disk (the default one when `None`). With `organizations` on, `org` is an organization's
view of the disk: paths as that organization sees them. Without `org`, you see the whole disk, with
paths as stored (`org-<id>/...` for an organization's files). The methods are `async`.

The links an action hands out are signed URLs served by the app itself (`GET` and `PUT
/storage/<disk>/<path>`), so the client follows them with `client.rest`, as the notes app's test does:

```python title="examples/notes/tests/test_notes.py"
--8<-- "examples/notes/tests/test_notes.py:upload"
```

The link's host (`APP_URL`) is ignored; only the path and query count. The upload must send exactly the
`Content-Type` the link was made for (it is in the ticket's `headers`), and a body larger than the link's
`max_bytes` is refused with `413`.

Without an organization, `disk()` fails closed (`PolicyDenied`) in a context that came through a door;
a context you open yourself with `bast.system(...)` and `org=None` sees the whole disk. See
[Upload and download files](../how-to/files.md).

For S3, Spaces or R2, do not point tests at the real service. Test your code against the local disk,
and run the same checks against a local S3 server (SeaweedFS) when you need the S3 behaviour (presigned POST fields, size
limits): see [Use S3, Spaces or MinIO](../how-to/s3.md#test-against-seaweedfs).

### Files sent to an action

An action that takes an `Upload` ([Uploads in actions](../features/storage.md#uploads-in-actions)) is
tested through `client.call(...)` like any other. Two helpers from `bast.testing` give it a file:

- **`TestFile(content, content_type, filename=None)`** is a file sent inside the request. Through
  `via="rest"` it goes as a multipart part named after the input, with the other inputs in the `_json`
  part; through `via="graphql"` it goes by the GraphQL multipart request spec. A `TestFile` with no
  filename and no bytes is a browser's empty file input, which counts as not sent. For a `list[Upload]`
  input, give a list of them. A request over `REQUEST_UPLOAD_MAX_BYTES` is a `Result` with `error ==
  "too_large"` and status `413` through both doors, so one test can loop over `("rest", "graphql")`.
- **`await upload_reference(path, content, *, content_type, actor, organization_id, disk=None,
  max_bytes=None)`** puts `content` at `path` in that organization's files and returns a reference to
  it for `actor`, as an upload link made in their context would. It lasts `UPLOAD_REFERENCE_LIFETIME`,
  and `max_bytes` defaults to `UPLOAD_MAX_BYTES`. The anonymous actor never gets a reference
  (`ValueError`).

MCP tools and internal calls take references only: a `TestFile` through `via="tool"` or
`via="internal"` is a `ValueError`. A reference works through every door.

These tests are for the `AttachPdf` action of
[Upload and download files](../how-to/files.md#take-the-file-in-an-action), added to the notes app as
`actions/pdf.py` (the app has no such action):

```python title="tests/test_pdf.py"
import pytest

from bast import Actor
from bast.testing import TestClient, TestFile, upload_reference

from tests.helpers import make_note

PDF = b"%PDF-1.4 demo"


async def test_attach_a_pdf_sent_with_the_request(client: TestClient) -> None:
    acme = await client.orgs.create("Acme")
    ada = client.as_user(await client.users.create(email="ada@example.com", org=acme, role="owner"), acme)
    note_id = await make_note(ada)

    pdf = TestFile(PDF, "application/pdf", "contract.pdf")
    for via in ("rest", "graphql"):  # sent as multipart
        result = await ada.call("attach_pdf", {"note_id": note_id, "file": pdf}, via=via)
        assert result.ok() == {"path": f"attachments/note-{note_id}.pdf", "size": len(PDF)}

    text = TestFile(b"hello", "text/plain", "hello.txt")
    refused = await ada.call("attach_pdf", {"note_id": note_id, "file": text}, via="rest")
    assert refused.failed_with("validation_error")
    assert refused.message == "The upload's content type is not accepted"


async def test_attach_a_pdf_by_reference(client: TestClient) -> None:
    acme = await client.orgs.create("Acme")
    user = await client.users.create(email="ada@example.com", org=acme, role="owner")
    ada = client.as_user(user, acme)
    note_id = await make_note(ada)

    reference = await upload_reference(
        "incoming/contract.pdf",
        PDF,
        content_type="application/pdf",
        actor=Actor(type="user", id=str(user.id)),
        organization_id=acme.id,
    )
    for via in ("rest", "graphql", "internal"):  # a reference goes through every door
        result = await ada.call("attach_pdf", {"note_id": note_id, "file": reference}, via=via)
        assert result.ok()["size"] == len(PDF)

    with pytest.raises(ValueError):  # internal calls (and MCP) take references only
        await ada.call("attach_pdf", {"note_id": note_id, "file": TestFile(PDF, "application/pdf")}, via="internal")
```

`upload_reference` needs the actor as an `Actor`: a user's is `Actor(type="user", id=str(user.id))`. A
reference for another actor, or another organization, is refused as it would be in production, with
`The upload reference is not valid`.

## External services

Bast has nothing to mock for your own HTTP calls, so the way to test them is yours to choose. The
simplest is one function that builds the client, which a test replaces. Add this action to the notes
app (the app has no such action; the example needs a file of its own):

```python title="actions/quote.py"
--8<-- "examples/notes/extras/quote_action.py"
```

```python title="tests/test_quote.py"
--8<-- "examples/notes/extras/quote_tests.py"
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

```python title="tests/test_contracts.py"
--8<-- "examples/notes/extras/contract_tests.py"
```

The transport half is what `panther create:mailer` writes, with the generated in-memory fake in
`mailers/postmark.py`. The disk half runs the suite against Bast's own `LocalDisk` (an internal class,
imported here only to show the shape); you would put your own `Disk` there. Note that Bast builds disks
only from the `local` and `s3` drivers in `config/storage.py`: there is no way to register a custom disk
class with the app, so `DiskContract` is for a disk you use directly or contribute to Bast.

Both suites need only `pytest` and `pytest-asyncio`, and run without the `app` fixture.

## Related

- [Testing a Bast app](index.md)
- [Calling actions through every door](http.md)
- [Audit and events](audit-and-events.md)
- [Run a background job](../how-to/background-job.md)
- [Send an email](../how-to/send-email.md)
- [Upload and download files](../how-to/files.md)
