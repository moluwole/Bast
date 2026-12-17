# Testing a Bast app

`bast.testing` runs your app in the test process and calls its actions the way a client would. One
call goes through any of the five doors (REST, GraphQL, the MCP tool door, the WebSocket door or an internal call) and
answers in one shape, so a test says what it expects once and runs it through every door.

What it gives you:

- **A client** that calls an action through any door and returns a `Result`. See
  [Calling actions through every door](http.md).
- **Views of the client** that act as a user, an API key, nobody, or a forged credential. See
  [Auth, policies and tenancy](auth-and-tenancy.md).
- **Fakes** for the queue, the mail and the disk. See [Jobs, mail and storage](jobs-mail-storage.md).
- **Factories** for records. See [Factories](factories.md).
- **Assertions** on the audit log and on events. See [Audit and events](audit-and-events.md).
- **A pytest plugin** that builds a fresh app and a clean database for each test. This page sets it up.

Every example in this section ran as written. The ones about users, organizations, jobs, mail and
files ran against the finished notes app of the [tutorial](../tutorial/index.md)
([`examples/notes`](https://github.com/moluwole/Bast/tree/main/examples/notes)). The ones about the audit
log and the tool door ran against [`examples/memos`](https://github.com/moluwole/Bast/tree/main/examples/memos),
a smaller app with those two features on. The names of the examples' files are on each block.

## Install

```sh
pip install "bast[sqlite,testing]"
```

The `testing` extra adds `httpx`, `pytest` and `pytest-asyncio`. `sqlite` is the driver of the default
test database; add the extras your app uses too (`auth`, `jobs`, `mcp` and so on). While Bast 2 is a pre-release, name
the version: `pip install "bast[sqlite,testing]==2.0.0a1"`. From a checkout of Bast:
`pip install -e ".[sqlite,auth,testing]"`.

`import bast.testing` imports no optional package. Building a `TestClient` is what needs `httpx`.

## A new project is ready

`panther new` writes a test setup. The project has no feature on yet, and its first test already
passes:

```sh
panther new shop
cd shop
python -m pip install "bast[sqlite,testing]"
python -m pytest
```

```text
.                                                                        [100%]
1 passed in 0.13s
```

The files it writes for tests are `pytest.ini`, `tests/__init__.py`, `tests/conftest.py` and
`tests/test_health.py`. See [`panther new`](../cli/commands.md#new). The rest of this page explains them.

## Set up an existing project

Three things: a factory that builds the app, a `conftest.py` that loads the plugin, and a pytest
configuration.

**1. A factory.** The plugin builds a fresh app for every test, so the app must be built by a function
that takes the settings. The notes app's `app.py` has one next to the module-level `app` that
`panther run` serves:

```python title="examples/notes/app.py"
--8<-- "examples/notes/app.py"
```

`Bast(settings=...)` takes explicit settings in place of the environment, and `Bast(features=[...])`
takes the feature list in code in place of `config/app.py`. By default the plugin calls
`app:create_app`. If your factory is somewhere else, set the `bast_app_factory` option in your pytest
configuration: `bast_app_factory = myshop.app:create_app`.

**2. A `conftest.py` that loads the plugin.** The plugin is opt-in. Bast does not register it for
you, so a project that does not ask for it sees no change:

```python title="examples/notes/tests/conftest.py"
--8<-- "examples/notes/tests/conftest.py"
```

Set the environment variables before anything is imported. `app.py` builds `app = create_app()` when it
is imported, and on a machine with no `.env` that raises
`ConfigurationError: DATABASE_URL is not set`. The variables are assigned, not defaulted, so one
exported in your shell cannot point the import at a real database. The settings the plugin builds never read
`.env`, and the plugin refuses a factory that would fall back to it (see below).

**3. pytest settings.**

```ini title="examples/notes/pytest.ini"
--8<-- "examples/notes/pytest.ini"
```

`asyncio_mode = auto` lets you write `async def test_...` and `async def` fixtures with no marker.
`asyncio_default_fixture_loop_scope = function` gives every test its own event loop. Add
`pythonpath = .` (as `panther new` does) so tests can `import app` and `from models.notes import Note`
the way the app does; or run `python -m pytest`, which puts the current folder on the path.

## Your first test

```python title="examples/notes/tests/helpers.py"
--8<-- "examples/notes/tests/helpers.py"
```

```python title="examples/notes/tests/test_notes.py (the first test)"
--8<-- "examples/notes/tests/test_notes.py:first"
```

`client` is a running `TestClient`. `sign_up` seeds a user who owns a new organization, and
`client.as_user(...)` makes a view of the client that calls as them. `call` runs the action
`get_note` through REST and answers a `Result`. `.ok()` gives its data, or fails the test with the
error code and message if the call failed.

## The fixtures

| Fixture | What it is |
|---|---|
| `client` | A running `TestClient` onto the app: the app's start-up has run, and its shutdown runs after the test. |
| `bast_app` | The app, built by the factory with `bast_settings`, on clean tables. |
| `bast_settings` | The `Settings` the app is built with. Override it to change one (see below). |
| `mail` | A `MailFake`: what the app sent. |
| `jobs` | A `JobsFake`: what the app queued, and a way to run it. |
| `storage` | A `StorageFake`: what the app stored. |
| `bast_cache` | The app's cache runtime, on memory stores that start empty each test. Raises `UsageError` when the app has no `cache` feature. |
| `events` | A `CapturedEvents` that records every event the test dispatches. |
| `bast_app_factory` | A string, where the app is built (the ini option). Override it to build another app. |

`mail`, `jobs` and `storage` raise `ConfigurationError` when the app does not have that feature, with
a message that says which feature to add.

To change one setting for a test module, override `bast_settings`:

```python
import pytest
from bast import Settings


@pytest.fixture
def bast_settings(bast_settings: Settings) -> Settings:
    return bast_settings.model_copy(update={"graphql_max_depth": 4})
```

## What every test gets

Each test starts from nothing:

- **A new app**, built by your factory with `bast_settings`. The settings use a throwaway database, the
  memory queue (`QUEUE_DRIVER=memory`), the memory mailer (`MAIL_MAILER=memory`), the memory realtime
  broker (`REALTIME_BROKER=memory`), files under pytest's `tmp_path`, an app key of the plugin's own and `APP_URL=http://test`. `.env` is not read.
- **Clean tables.** Ids start again at 1 in each test.
- **Storage under `tmp_path`.** Every disk in `config/storage.py`, an S3 one included, becomes a local
  disk under `tmp_path`, so a test never reaches a bucket.
- **Reset factory sequences.** The first record a factory makes is number 1 again.
- **No `DEBUG` or `GRAPHQL_IDE`** from your shell, which would turn the GraphiQL playground on.

An app without the `database` feature is fine: the plugin then creates and empties nothing.

## The test database

The plugin picks the database in this order:

1. `BAST_TEST_DATABASE_URL`, if set.
2. `TEST_DATABASE_URL`, if set.
3. A SQLite file under `tmp_path`.

An empty variable counts as unset. SQLite needs nothing running and each test gets a new file.

To run the suite on PostgreSQL, MySQL, MariaDB or SQL Server, point one of the variables at a server:

```sh
BAST_TEST_DATABASE_URL="postgresql+asyncpg://postgres:postgres@localhost/shop_test" python -m pytest
```

On a server database:

- **The name must have `test` in it** as a word: the whole name, or next to `_`, `-`, `.` or a digit.
  `shop_test`, `test_app` and `app-tests-2` pass; `latest` and `contest` do not. A name that fails
  stops the run before it touches the database, with an error that names the database and never shows
  the URL or password. This is what keeps a `DATABASE_URL` that leaked into the test run from emptying
  a real database. A name such as `myapptest` has no `test` word: rename the database, or set
  `BAST_TEST_ALLOW_ANY_DATABASE=1` to say that emptying it is fine.
- **The tables are created once** per session and **emptied after each test**, not dropped. They are
  dropped when the session ends.
- **Use one app shape per session.** The tables come from the models the app was built with and are
  created once per URL, so a session that builds two apps with different models on one database sees
  the first app's tables.

A SQLite database passes the check when it is in memory, when its file is under pytest's temporary
directory (the plugin's default is), or when its file name has the word `test` in it. Any other SQLite
file is refused, so a leaked `DATABASE_URL` at a real SQLite file is not emptied. A URL whose query
holds `database`, `db`, `dbname` or `odbc_connect` is refused too, because the driver would connect to
that database and not the one the path names.

The factory must build the app with the settings it is given. One that ignores them falls back to the
environment and `.env`, so the plugin compares the database the app really uses with the one it chose,
and stops with a `pytest.UsageError` before anything is created or emptied when they differ.

Under `pytest-xdist` (`-n`) the plugin gives each worker its own database on a server: for
`bast_test` the workers use `bast_test_gw0`, `bast_test_gw1`, and so on, created when missing
(`bast.testing.database.worker_database_url(url, worker)` does it, on PostgreSQL, MySQL, MariaDB and SQL
Server; the MySQL account needs the CREATE privilege, and the SQL Server login CREATE DATABASE). On SQL Server
each worker database is created with read committed snapshot isolation on, which Bast requires. They are kept
between runs. SQLite needs no splitting, since each test has its own file.

## What is shared between tests

Bast keeps some state for the whole process, not per app:

| Process-wide state | What it means for your tests |
|---|---|
| The model registry (`bast.models.registry`) | Models register when their module is first imported. Building another `Bast` configures the same classes again, which is safe. |
| Actions, policies, scopes and event handlers | They register at import too. Registering `@policy("x")` twice raises `Policy 'x' is already registered`. |
| Settings (`bast.settings.get_settings()`) | `Bast(settings=...)` makes its settings the process-wide ones. The app built last wins. |
| The database behind `bast.context(...)` | It is the database of the app built last. |
| The mail transport registry (`register_transport`) | A registered name stays registered. |

So: do not declare models, actions, policies or event handlers inside a test function (declare them at
the top of a test module, or better, test your real ones), do not `importlib.reload` a module that
registers them, and use one built app at a time.

## Without the plugin

The plugin does three things: builds the app, creates and drops the tables, and runs a `TestClient`.
You can do them yourself. This `conftest.py` is the whole of it:

```python title="examples/memos/manual/conftest.py"
--8<-- "examples/memos/manual/conftest.py"
```

```python title="examples/memos/manual/test_manual.py"
--8<-- "examples/memos/manual/test_manual.py"
```

`TestClient` is itself an `httpx` client onto the app (`client.rest`), with the app's start-up and
shutdown run around it. A bare `httpx.AsyncClient(transport=httpx.ASGITransport(app=app))` does not run
the lifespan, so anything that happens at start-up (a feature's own checks, the MCP tool door) does not
happen; `TestClient` does it for you.

## Test at the lowest level that shows the behaviour

1. **A policy or a scope** is a function. Call it with an `Actor` and an unsaved model. No app and no
   `async`.
2. **An action** runs through the client's internal door (`via="internal"`), as the caller you choose,
   with its policy and validation but no HTTP.
3. **The doors** (routes, status codes, the error body, GraphQL names) need the other `via` values.
4. **A few end-to-end flows**: sign up, act, read back.

A policy test, from the notes app:

```python title="examples/notes/tests/test_policies.py"
--8<-- "examples/notes/tests/test_policies.py"
```

`Note(...)` builds an instance without saving it, so the test needs no fixture. Cover the callers that are
easy to forget: an API key whose id equals a user's, the anonymous actor, and `None` as the record
(what a `list` or `create` policy receives). A system actor, `bast.system("name")`, holds every role,
so a policy that only tests roles lets one through; test that you intend it.

## Run the tests

```sh
python -m pytest -q
```

```text
........................                                                 [100%]
24 passed in 4.04s
```

That is the notes app's own tests. The time is from one run and will differ on your machine. If pytest
cannot import `app` or `models`, check that `pythonpath = .` is in the configuration, or run
`python -m pytest` from the project directory.

## Related

- [Calling actions through every door](http.md)
- [Auth, policies and tenancy](auth-and-tenancy.md)
- [Jobs, mail and storage](jobs-mail-storage.md)
- [Factories](factories.md)
- [Audit and events](audit-and-events.md)
- [Testing reference](../reference/testing.md)
- [Write scripts and seeds](../how-to/scripts-and-seeds.md)
