# Testing

!!! note "Where we are in the notes app"
    **Start:** the end of [Attachments](attachments.md): every feature of the notes app works when you
    call it by hand. **End of this page:** a `tests/` folder holds 15 tests that run the real app in
    memory: policy rules, calls through REST, GraphQL and the in-process door, organization isolation, a
    digest mail from a job, and a file upload. `pytest` runs them in about a second, with no server, no
    Redis and no mail server. Arriving here first? Copy
    [`examples/notes`](https://github.com/moluwole/Bast/tree/main/examples/notes) and read this
    chapter against it.

Bast has a test client of its own, in `bast.testing`. It runs your app in the test process and calls an
action through any of its doors, with the real pipeline behind it (validation, policy, handler, database,
events). It is not a mock. This chapter uses it for the notes app. The
[Testing section](../testing/index.md) covers all of it.

## Install the test tools

```sh
python -m pip install "bast[sqlite,auth,jobs,testing]"
```

(From a checkout of Bast: `pip install -e ".[sqlite,auth,jobs,testing]"`.) The `testing` extra adds
`httpx`, `pytest` and `pytest-asyncio`. Tests that call `async` code need `pytest-asyncio` to run
every `async def test_...` without a marker:

```ini title="pytest.ini"
--8<-- "examples/notes/pytest.ini"
```

## One app for each test

A test should start from nothing: an empty database, a queue that nobody else filled, and no real
mail. Bast ships a pytest plugin that does it. It is opt-in: you load it in `tests/conftest.py`.

1. **The app comes from a factory.** `create_app` takes a `Settings` object. The notes app has one in
   `app.py`, next to the module-level `app` that `panther run` serves, so nothing changes for the
   server:

    ```python title="app.py"
    --8<-- "examples/notes/app.py"
    ```

2. **The plugin builds that app for each test**, with settings of its own, not from `.env`: a new
   SQLite file in pytest's temporary folder, `queue_driver="memory"` (jobs stay in the process, and the
   test chooses when they run), `mail_mailer="memory"` (mail goes to a list) and files under the
   temporary folder. The plugin creates the tables from the models and drops them after.

```python title="tests/conftest.py"
--8<-- "examples/notes/tests/conftest.py"
```

Two details are worth knowing:

- **The environment is set before `app` is imported.** Importing `app.py` builds the module-level
  `app` from the environment, and a real environment variable beats `.env`. Setting `DATABASE_URL`
  first means the tests can never touch your development database, even by accident.
- **The plugin finds the factory at `app:create_app`.** If yours is elsewhere, set `bast_app_factory`
  in `pytest.ini`.

The plugin gives each test these fixtures: `client` (a running `TestClient`), `jobs`, `mail`,
`storage` and `events`.

A shared helper makes a user who owns a new organization and a view of the client that calls as them,
so each test says only what it is about:

```python title="tests/helpers.py"
--8<-- "examples/notes/tests/helpers.py"
```

`client.orgs.create` and `client.users.create` seed the database directly, so a test that is about pinning
a note does not depend on sign-up working. `client.as_user(user, org)` is a view: the same app, calling
with that user's access token in that organization.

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

Every other test calls an action with `view.call(name, inputs, via=...)`. The inputs are what REST takes:
snake_case, and a record as `<param>_id`. `via` is `"rest"` (the default), `"graphql"`, `"tool"`,
`"websocket"` or `"internal"`; the notes app has no tool door, because it does not turn `mcp` on. `.ok()` gives the data of
a call that worked, and fails the test, with the error code and message, if it did not. Read the file
once, then the notes below it:

```python title="tests/test_notes.py"
--8<-- "examples/notes/tests/test_notes.py"
```

```sh
python -m pytest
```

```text
tests/test_notes.py ...........                                          [ 73%]
tests/test_policies.py ....                                              [100%]

============================== 15 passed in 0.63s ==============================
```

(Your timings will differ.) What each group shows:

- **Both doors.** `test_create_a_note_over_rest` and `test_the_same_note_over_graphql` call actions
  through `/api` and `/graphql`, and `test_every_door_gives_the_same_answer` checks that REST,
  GraphQL and the in-process door return the same data. A change that breaks one door and not the
  others shows up here.
- **Errors are data.** `test_invalid_input_is_refused_with_details` asserts on the error code and on
  `details`, the contract a client codes against ([Validation and errors](validation-and-errors.md)).
- **Organization isolation.** `test_one_organization_never_sees_another` is the test to keep for
  any app with organizations. It checks reads, lists and the attempt to act in an organization you
  do not belong to.
- **Files.** `test_attach_upload_and_download_a_file` goes through the whole three-step flow and
  checks that another organization gets a `not_found`.

## Jobs and mail without a worker

With `QUEUE_DRIVER=memory`, nothing runs a job until your test says so. The `jobs` fixture runs what is
queued, and the `mail` fixture reads what was sent:

```python
jobs.assert_queued("mail_digest")  # queued by the note.pinned handler
mail.assert_nothing_sent()  # nothing runs until the test says so
await jobs.run_all()  # the digest job, then the mail job it queued
mail.assert_sent(to="ada@example.com", subject="Your pinned notes", count=1)
```

That is `test_pinning_mails_a_digest` in the file above. `run_all` runs every due job, the ones they queue
too, and returns how many ran. With `jobs` on, every mail is a job, so a test that sends mail must run
the queue before it looks at what was sent. `test_an_invitation_is_mailed_and_accepted` does this to read
the invitation token out of the mail, then accepts it. That is how a test signs a second person into an
organization.

`run_all` is for tests only. With the Redis driver, `panther worker` runs the jobs. A job that ends
failed or denied makes `run_all` fail the test, naming it, so a broken job is not silent.

## What these tests do not cover

- **A real worker, a real Redis, or a real mail server.** The memory drivers are a stand-in. The
  tutorial itself ran against Redis in [Background work](background-work.md); do the same before you
  ship.
- **S3.** The upload test uses the local disk, which serves its own links. An S3 disk's links go to
  the bucket, so an upload test against one needs the bucket (or a local S3 server such as SeaweedFS).
- **Migrations.** The plugin builds tables from the models, so a migration that does not match them
  is not caught here. [Shipping](shipping.md) runs the real migrations on the real database.
- **Time.** Link expiry and job timeouts are not tested here.

## The notes app so far

```text
notes/
├── app.py                  create_app(settings), and app = create_app()
├── pytest.ini              asyncio_mode = auto
└── tests/
    ├── conftest.py         env first, then the bast.testing.pytest plugin
    ├── helpers.py          sign_up(client, email, organization), make_note(who)
    ├── test_policies.py    4 tests, no app
    └── test_notes.py       11 tests through REST, GraphQL and the in-process door
```

The finished example also has `test_factories.py`, `test_fakes.py` and `test_failing_mail.py`. They
are the examples of the [Testing section](../testing/index.md): factories, the fakes for jobs, mail and
storage, and a failing mail provider.

**Next:** [Shipping](shipping.md) moves the app to production settings, runs the worker and the
scheduler, and cleans up after unfinished uploads.
