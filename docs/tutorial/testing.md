# Testing

!!! note "Where we are in the notes app"
    **Start:** the end of [Attachments](attachments.md): every feature of the notes app works when you
    call it by hand. **End of this page:** a `tests/` folder holds 13 tests that run the real app in
    memory: policy rules, REST and GraphQL calls, organization isolation, a digest mail from a job,
    and a file upload. `pytest` runs them in about a second, with no server, no Redis and no
    mail server. Arriving here first? Copy
    [`examples/notes`](https://github.com/moluwole/Bast/tree/main/examples/notes) and read this
    chapter against it.

Bast has no test client of its own. The app is an ASGI application, so you call it the way any ASGI
app is called in tests: with `httpx`, which can talk to an app in the same process. That is a real
call through the whole pipeline (validation, policy, handler, database, events), not a mock.

## Install the test tools

=== "venv"

    ```sh
    python -m pip install pytest pytest-asyncio httpx
    ```

=== "uv"

    ```sh
    uv pip install pytest pytest-asyncio httpx
    ```

Tests that call `async` code need `pytest-asyncio`. Tell it to run every `async def test_...`
without a marker:

```ini title="pytest.ini"
--8<-- "examples/notes/pytest.ini"
```

## One app for each test

A test should start from nothing: an empty database, a queue that nobody else filled, and no real
mail. Three things make that so.

1. **Settings come from the test, not from `.env`.** `create_app` takes a `Settings` object. The
   notes app gains it in `app.py`, in place of a bare `Bast(...)` call at the top level:

    ```python title="app.py"
    --8<-- "examples/notes/app.py"
    ```

    `panther run` still reads `app:app`, so nothing changes for the server.

2. **The memory drivers.** `queue_driver="memory"` keeps jobs in the process, and
   `mail_mailer="memory"` keeps mail in a list. No worker and no mail server are needed, and the
   tests choose when a job runs.
3. **A database per test.** The `app` fixture points at a new SQLite file in pytest's temporary
   folder and creates the tables from the models.

```python title="tests/conftest.py"
--8<-- "examples/notes/tests/conftest.py"
```

Four details are worth knowing:

- **The environment is set before `app` is imported.** Importing `app.py` builds the module-level
  `app` from the environment, and a real environment variable beats `.env`. Setting `DATABASE_URL`
  first means the tests can never touch your development database, even when a test forgets to build
  its own app.
- **`create_all` replaces migrations in tests.** It builds the tables from the models in one call.
  `bast.models.registry.metadata` is an internal handle, not a documented API, so it may move. The
  alternative is to run your migrations against the test database, which is slower and checks them as
  well.
- **`database.reset()` closes the book on the app.** The fixture disposes the engine and resets
  the database handle so that the next test can build its own app.
- **`outbox` is the memory mailer's transport.** The fixture registers its own `MemoryTransport`
  under the name `memory` with `register_transport` before the app is built, so the app sends
  through it. A test that asks for `outbox` reads what the app tried to send in `outbox.sent`, as
  `(message, sender)` pairs.

A shared helper registers a user with a new organization and returns the headers that act as them,
so each test says only what it is about:

```python title="tests/helpers.py"
--8<-- "examples/notes/tests/helpers.py"
```

## Test a policy without the app

A policy is a plain function of an actor and a record, so it needs no app, no database and no
`async`. These four tests are the policy tests from [Policies](../policies.md), kept in the project:

```python title="tests/test_policies.py"
--8<-- "examples/notes/tests/test_policies.py"
```

Run them:

```sh
python -m pytest tests/test_policies.py
```

```text
tests/test_policies.py ....                                              [100%]

============================== 4 passed in 0.01s ===============================
```

Use `python -m pytest` and not `pytest`: it puts the project folder on the import path, so
`from models.notes import Note` and `from app import create_app` work. Run it from the project's
root.

## Test the doors

Every other test goes through HTTP. Read the file once, then the notes below it:

```python title="tests/test_notes.py"
--8<-- "examples/notes/tests/test_notes.py"
```

```sh
python -m pytest
```

```text
tests/test_notes.py .........                                            [ 69%]
tests/test_policies.py ....                                              [100%]

============================== 13 passed in 0.63s ==============================
```

(Your timings will differ.) What each group shows:

- **Both doors.** `test_create_a_note_over_rest` and `test_the_same_note_over_graphql` call actions
  through `/api` and `/graphql`. A change that breaks one door and not the other shows up here.
- **Errors are data.** `test_invalid_input_is_refused_with_details` asserts on the status and on
  `details`, the contract a client codes against ([Validation and errors](validation-and-errors.md)).
- **Organization isolation.** `test_one_organization_never_sees_another` is the test to keep for
  any app with organizations. It checks reads, lists and the attempt to act in an organization you
  do not belong to.
- **Files.** `test_attach_upload_and_download_a_file` goes through the whole three-step flow and
  checks that another organization gets a `404`.

## Jobs and mail without a worker

With `QUEUE_DRIVER=memory`, nothing runs a job until your test says so. `run_pending` runs what is
queued and returns how many jobs it ran:

```python
from bast.jobs import run_pending

await client.post(f"/api/notes/{note_id}/pin", headers=ada)
assert await run_pending() == 1                  # the MailDigest job, on the default queue
assert outbox.sent == []                         # it queued the mail; it did not send it
assert await run_pending(queues=("mail",)) == 1  # the mail.send job, on the mail queue
```

`run_pending()` serves the `default` queue unless you name queues, which is why mail needs its own
call. With `jobs` on, every mail is a job, so a test that sends mail through the memory mailer must
run the `mail` queue before it looks in `outbox.sent`.
`test_an_invited_member_shares_notebooks_but_not_notes` does this to read the invitation token out
of the mail, then accepts it. That is how a test signs a second person into an organization.

`run_pending` is for tests only. With the Redis driver, `panther worker` runs the jobs.

## What these tests do not cover

- **A real worker, a real Redis, or a real mail server.** The memory drivers are a stand-in. The
  tutorial itself ran against Redis in [Background work](background-work.md); do the same before you
  ship.
- **S3.** The upload test uses the local disk, which serves its own links. An S3 disk's links go to
  the bucket, so an upload test against one needs the bucket (or MinIO).
- **Migrations.** `create_all` builds tables from the models, so a migration that does not match them
  is not caught here. [Shipping](shipping.md) runs the real migrations on the real database.
- **Time.** Link expiry and job timeouts are not tested here.

## The notes app so far

```text
notes/
├── app.py                  create_app(settings), and app = create_app()
├── pytest.ini              asyncio_mode = auto
└── tests/
    ├── conftest.py         env first, then the app, client and outbox fixtures
    ├── helpers.py          register(client, email, organization)
    ├── test_policies.py    4 tests, no app
    └── test_notes.py       9 tests through REST and GraphQL
```

**Next:** [Shipping](shipping.md) moves the app to production settings, runs the worker and the
scheduler, and cleans up after unfinished uploads.
