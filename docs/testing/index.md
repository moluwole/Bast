# Testing a Bast app

Bast has no test framework of its own and no test client. A Bast app is an ASGI application, so you
test it with the tools every async Python project uses: `pytest`, `pytest-asyncio` and `httpx`.
This page sets that up. The pages after it show what to assert:

- [Testing over HTTP](http.md): REST and GraphQL requests, tokens and the error body.
- [Auth, policies and tenancy](auth-and-tenancy.md): who is allowed, and what another organization sees.
- [Jobs, mail and storage](jobs-mail-storage.md): the in-process queue, the memory mailer and a temporary disk.

Every example in this section was run, as written, against the finished notes app from the
[tutorial](../tutorial/index.md) (`examples/notes`): copy the files into its `tests/` folder (the
tutorial's own [tests](../tutorial/testing.md) are already there) and run `pytest`. Where an example
needs a file the app does not have, the page says so and gives it.

## Install the test tools

=== "venv"

    ```sh
    python -m pip install pytest pytest-asyncio httpx
    ```

=== "uv"

    ```sh
    uv pip install pytest pytest-asyncio httpx
    ```

`httpx` is not a dependency of Bast itself (only the optional Mailgun, Resend and SES mail
transports use it), so install it for your tests. Use the same Bast extras your app uses, with
`sqlite` for the test database (from a checkout: `pip install -e ".[sqlite,auth,jobs]"`).

Configure pytest in `pytest.ini` (or the `[tool.pytest.ini_options]` table of `pyproject.toml`):

```ini
# pytest.ini
[pytest]
asyncio_mode = auto
asyncio_default_fixture_loop_scope = function
pythonpath = .
testpaths = tests
```

- `asyncio_mode = auto` lets you write `async def test_...` and `async def` fixtures with no marker.
- `asyncio_default_fixture_loop_scope = function` gives every test its own event loop. It also
  silences a pytest-asyncio warning that appears when the setting is missing.
- `pythonpath = .` puts the project directory on the import path, so tests can `import app` and
  `from models.notes import Note`, the way the app does.

## Build the app with a factory

Tests need to build the app with settings of their own. The notes app's `app.py` already has a
factory next to the module-level `app` that `panther run` serves (the tutorial wrote it for its
[tests](../tutorial/testing.md)):

```python title="app.py"
--8<-- "examples/notes/app.py"
```

`Bast(settings=...)` takes explicit settings, and `Bast(features=[...])` takes the feature list in
code instead of reading `config/app.py`, so a test can choose exactly what is on (add a `features`
parameter to the factory if you want that). An app given `features=` in code reads no
`config/schedule.py`; pass `config_package="myapp.config"` as well if a test needs the schedule.
`panther run` can serve the factory too: `panther --app app:create_app run`.

Keep the `register_transport("outbox", ...)` line above the factory when you edit `app.py`: the notes
app's `outbox` mailer needs it, and the mailers are built with the app.

!!! warning "`app = create_app()` runs when `app.py` is imported"
    That builds an app from the environment and `.env`, and on a checkout with neither it fails with
    `ConfigurationError: DATABASE_URL is not set`. A test file that does `from app import create_app`
    imports `app.py`, so the variables must be set **before** that import. The `conftest.py` below sets
    them at the top, before any other import of the project. A real environment variable wins over
    `.env`, so the import also never reads a developer's own database.

## One database per test

This `tests/conftest.py` builds a fresh app on a fresh SQLite file for every test:

```python
# tests/conftest.py
import os

# Before `app` is imported: importing it builds the app from the environment (see the warning above).
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ["APP_KEY"] = "test-key-at-least-32-bytes-long-xxxx"
os.environ["QUEUE_DRIVER"] = "memory"
os.environ["MAIL_MAILER"] = "memory"

from collections.abc import AsyncIterator  # noqa: E402
from pathlib import Path  # noqa: E402

import httpx  # noqa: E402
import pytest  # noqa: E402
from pydantic import SecretStr  # noqa: E402

from bast import Bast, Settings  # noqa: E402
from bast.mail import register_transport  # noqa: E402
from bast.mail.transports.memory import MemoryTransport  # noqa: E402
from bast.models import registry  # noqa: E402

from app import create_app  # noqa: E402


@pytest.fixture
def outbox() -> MemoryTransport:
    """Every message the app sends lands in `outbox.sent`."""
    transport = MemoryTransport()
    register_transport("memory", lambda config: transport)
    return transport


@pytest.fixture
async def app(tmp_path: Path, outbox: MemoryTransport) -> AsyncIterator[Bast]:
    settings = Settings(
        _env_file=None,  # a developer's own .env must not reach the tests
        database_url=f"sqlite+aiosqlite:///{tmp_path}/test.db",
        app_key=SecretStr("test-key-at-least-32-bytes-long-xxxx"),
        queue_driver="memory",
        mail_mailer="memory",
        storage_root=str(tmp_path / "storage"),
        app_url="http://notes.test",
    )
    built = create_app(settings)
    async with built.database.engine.begin() as conn:
        await conn.run_sync(registry.metadata.create_all)
    try:
        yield built
    finally:
        await built.database.engine.dispose()


@pytest.fixture
async def client(app: Bast) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
```

What each choice does:

- **Settings in code, not the environment.** `Settings(_env_file=None, ...)` ignores any `.env` in
  the working directory (a `.env` from `panther new` would otherwise reach the tests). A setting you
  leave out is still read from the real environment. See
  [Configuration and secrets](../deployment/configuration.md) for every setting.
- **`tmp_path` for the database and for files.** pytest gives each test its own directory, so a test
  never sees another test's rows or files. `storage_root` is relative to the working directory
  unless it is absolute, so pass an absolute path.
- **Tables from the models.** `registry.metadata.create_all` creates every table the app's models
  and enabled features declare. It does not run your migrations: check those separately, for
  example with `panther migration:run` against an empty database in CI.
- **`queue_driver="memory"`** keeps jobs in the process and runs none of them until your test says
  so. The default queue, Redis, would need a server.
- **`mail_mailer="memory"`** and the `outbox` fixture keep every message in a list you can read.
- **`engine.dispose()`** closes the connections, so no test holds the next test's file open.

The features are the ones in the app's `config/app.py` (database, auth, organizations, jobs, mail and
storage). A test that needs a different set builds its own app with `Bast(features=[...])`, as
[the mail tests](jobs-mail-storage.md#mail) do. Building `Bast(...)` once per test is fine.

!!! tip "Also run the suite on the database you deploy to"
    SQLite is the quickest test database. It has one writer, and it compares strings differently from
    the other databases (see [Connect PostgreSQL](../how-to/connect-postgres.md#what-differs-between-databases)).
    If you deploy on PostgreSQL, MySQL, MariaDB or SQL Server, run the suite against it in CI too:
    read its URL from an environment variable in the `app` fixture, with the SQLite file as the
    fallback (`os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path}/test.db"`).
    Bast's own suite does this. `create_all` keeps tables and rows that already exist, so a shared
    server database needs `registry.metadata.drop_all` in the fixture's `finally` block (run it with
    `conn.run_sync` before `dispose()`).

## What is shared between tests

Bast keeps some state for the whole process, not per app. This matters when one `pytest` run builds
the app many times.

| Process-wide state | What it means for your tests |
|---|---|
| The model registry (`bast.models.registry`) | Models register when their module is first imported. Building another `Bast` configures the same classes again, which is safe. |
| Actions, policies, scopes and event handlers | They register at import too. Every `Bast` built afterwards serves every action registered so far, and registering `@policy("x")` twice raises `Policy 'x' is already registered`. |
| Settings (`bast.settings.get_settings()`) | `Bast(settings=...)` makes its settings the process-wide ones. The app built last wins. |
| The database behind `bast.context(...)` and `bast.run_action(...)` | It is the database of the app built last. Build the app (the `app` fixture) before you open a context. |
| The mail transport registry (`register_transport`) | A registered name stays registered. Register again in each test, as the `outbox` fixture does. |

How that shapes your tests:

- **Do not declare models, actions, policies or event handlers inside a test function.** If a test
  needs one, declare it at the top of a test module. pytest imports every test module before it runs
  the first test, so an action declared in any test module is served by every app the session builds.
  Prefer testing your real ones.
- **Do not `importlib.reload` a module that registers policies or actions.** It registers them a
  second time, and the app will not start.
- **Use one built app at a time.** Two `app` fixtures in one test would leave `bast.context` pointing
  at whichever was built last.
- **Without a built app there is no database.** `bast.context(...)` then `Note(...).save()` in a plain
  script raises `ConfigurationError: this needs the 'database' feature`.

Bast's own test suite does more, because it builds apps from many small test domains that reuse the
same model and policy names: its `tests/conftest.py` snapshots and restores the registries around
every test. That is internal machinery for the framework's tests (it reaches into private modules),
and an app does not need it. If you find you do, the better fix is to stop declaring conflicting
definitions across tests.

## Test layout

```text
notes/
├── app.py
├── config/
├── models/  actions/  policies/  mailers/
├── pytest.ini
└── tests/
    ├── __init__.py
    ├── conftest.py                 the app, client and outbox fixtures above
    ├── helpers.py                  register(): register a user, return the request headers
    ├── test_notes.py               the tutorial's end-to-end tests of the notes app
    ├── test_policies.py            plain functions: no app, no database
    ├── test_actions.py             actions through bast.run_action
    ├── test_http.py                REST and GraphQL through the client
    ├── test_auth_tenancy.py        401, 403, 404 and organization isolation
    ├── test_jobs_mail_storage.py   the queue, the outbox and a temporary disk
    ├── test_quote.py               an external HTTP call replaced by a mock
    └── test_contracts.py           transport and disk contract suites
```

Test at the lowest level that shows the behaviour:

1. **A policy or a scope** is a function. Call it with an `Actor` and an unsaved model. No app.
2. **An action** runs through `bast.run_action` as the actor you choose, so you test its logic and its
   policy without HTTP.
3. **The doors** (routes, status codes, the error body, GraphQL names) need the client.
4. **A few end-to-end flows**: register, act, read back.

## Unit-test a policy

```python
# tests/test_policies.py
from bast import Actor

from models.notes import Note
from policies.notes import can_edit

ADA = Actor("user", "1")
BOB = Actor("user", "2")
KEY_1 = Actor("api_key", "1")  # the same id as Ada, but an API key


def test_only_the_author_edits_an_unpinned_note() -> None:
    note = Note(notebook_id=1, title="Plan", author_id="1")
    assert can_edit(ADA, note)
    assert not can_edit(BOB, note)
    assert not can_edit(KEY_1, note)
    note.pinned = True
    assert not can_edit(ADA, note)
```

`Note(...)` builds an instance without saving it, so the test needs no fixture. A policy that is
`async` because it queries the database needs the `app` fixture and `bast.context`; see
[Auth, policies and tenancy](auth-and-tenancy.md).

## Unit-test an action

`bast.run_action(spec, input, actor=..., organization_id=..., via=...)` runs one action through the
whole [pipeline](../architecture/action-pipeline.md): validation, record loading, the policy, your
`handle`, the commit and the audit entry. It skips HTTP, so there is no route and no JSON. An
`ActionSpec` is what the app built for each action; find yours in `app.specs` by its name, which is
the class name in snake case (`CreateNote` is `create_note`):

```python
# tests/test_actions.py
import pytest

import bast
from bast import Actor, Bast, InvalidInput, PolicyDenied

from models.notes import Note, Notebook

ADA = Actor("user", "1")
KEY_1 = Actor("api_key", "1")


def spec(app: Bast, name: str) -> bast.ActionSpec:
    return next(s for s in app.specs if s.name == name)


async def test_create_note_records_the_author(app: Bast) -> None:
    async with bast.context(actor=bast.system("seed"), org=1):
        await Notebook(name="Work").save()

    note = await bast.run_action(
        spec(app, "create_note"),
        {"notebook_id": 1, "title": "Plan"},
        actor=ADA,
        organization_id=1,
        via="internal",
    )

    assert note.author_id == "1"
    async with bast.context(actor=bast.system("check"), org=1):
        assert await Note.query().count() == 1


async def test_a_duplicate_title_is_refused(app: Bast) -> None:
    async with bast.context(actor=bast.system("seed"), org=1):
        notebook = Notebook(name="Work")
        await notebook.save()
        await Note(notebook_id=notebook.id, title="Plan", author_id="1").save()

    with pytest.raises(InvalidInput):
        await bast.run_action(
            spec(app, "create_note"),
            {"notebook_id": 1, "title": "Plan"},
            actor=ADA,
            organization_id=1,
            via="internal",
        )


async def test_an_api_key_may_not_create_notes(app: Bast) -> None:
    async with bast.context(actor=bast.system("seed"), org=1):
        await Notebook(name="Work").save()

    with pytest.raises(PolicyDenied):
        await bast.run_action(
            spec(app, "create_note"),
            {"notebook_id": 1, "title": "Plan"},
            actor=KEY_1,
            organization_id=1,
            via="internal",
        )
```

Three things to notice:

- **`bast.context(actor=..., org=...)` is how a test writes data.** It opens a session and a
  transaction that commits when the block ends. Use `bast.system("seed")` as the actor: a system
  actor holds every role and skips scopes, so it can seed anything. With `organizations` on, `org` is
  the organization id the rows belong to; with it off, pass `org=None`.
- **`run_action` checks the policy** for the actor you give it and raises the same errors the doors
  turn into responses: `InvalidInput` (422), `PolicyDenied` (403), `NotFound` (404). The input is a
  plain dict, validated like a request body, so `{"notebook_id": 1}` with no title is `InvalidInput`.
- **An action's record parameters are named `<param>_id`.** `CreateNote` takes `notebook: Notebook`,
  so its input has `notebook_id`.

See [Write scripts and seeds](../how-to/scripts-and-seeds.md) for `bast.context` in more detail.

## Run the tests

```sh
pytest -q
```

```text
.......................................................................  [100%]
71 passed in 2.09s
```

That is the notes app's own tests (the tutorial's `test_notes.py`) plus every file on these pages: the
pages' `test_policies.py` replaces the tutorial's, and `test_contracts.py` counts for 34 of the 71. The
time is from one run and will differ on your machine. If pytest cannot import `app` or `models`, check
that `pythonpath = .` is in the configuration and that you run `pytest` from the project directory.

## Related

- [Testing over HTTP](http.md)
- [Auth, policies and tenancy](auth-and-tenancy.md)
- [Jobs, mail and storage](jobs-mail-storage.md)
- [Write scripts and seeds](../how-to/scripts-and-seeds.md)
