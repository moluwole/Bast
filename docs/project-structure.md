# Your project

This page walks through what `panther new` creates, file by file, and what each file is for.
It ends with your first endpoint. The guides that follow (Configuration, Models, Actions and
Policies) grow that same project into a small **notes** app, one piece at a time.

You need Python 3.12+ and Bast installed with the `panther` command on your path, plus `curl` and
[`jq`](https://jqlang.org/) for the API calls. Step 1 of the
[Quickstart](quickstart.md#1-install) shows how. The walkthrough below uses
`pip install -e ".[sqlite,auth]"` from a Bast checkout, so the later guides need nothing else.

## What `panther new` does

Run it from a folder outside the Bast checkout (`cd ..` first, as the quickstart does), so the project is
not made inside Bast's own repository.

```sh
panther new notes
```

```text
Created notes/ with a new APP_KEY in notes/.env
Next: cd notes && panther run   (features are chosen in config/app.py)
```

In order, the command:

1. **Checks the name.** `NAME` is one directory name, not a path. It may contain letters, digits,
   `.`, `_` and `-`, starts with a letter or digit, does not end with `.`, is at most 255
   characters long, and is not a Windows device name (`con`, `nul`, `com1`, ...). It does not have
   to be a Python identifier: `my-notes` is fine.
2. **Checks the directory.** It is created in the current directory. An existing *empty* directory
   is used as it is. An existing directory with files in it, a file, or a symbolic link is refused,
   and nothing is written.
3. **Writes the project files** listed below. They are the same for every project: the name you
   gave appears nowhere inside them.
4. **Creates `.env`** as a copy of `.env.example`, readable only by you (mode `0600`), with a fresh
   random `APP_KEY` and `DEBUG=true` (this machine is for development, so the GraphiQL playground is
   on). The key is never printed.

A name that is a path is refused with a message that says what to do instead:

```sh
panther new my/app
```

```text
Error: 'my/app' is a path; give one directory name and run `panther new` from the folder it should go in.
```

(Command-line errors are printed after a `Usage:` line and a `Try '... --help'` line, which these
pages leave out.)

`panther new` does **not** create a virtual environment, run `git init`, install packages, create
a database or switch any feature on. A new project is a plain action server: no database, nobody
signed in. You turn on what you need in [`config/app.py`](configuration.md).

## The files

```text
notes/
├── app.py              the application object `panther run` serves
├── config/
│   ├── __init__.py
│   └── app.py          which features are on (all off to start)
├── models/
│   └── __init__.py     your models (database tables) go here
├── actions/
│   └── __init__.py     your actions (API operations) go here
├── policies/
│   └── __init__.py     your policies (who may do what) go here
├── notifications/
│   └── __init__.py     your notifications (mail and in-app) go here
├── tests/
│   ├── __init__.py
│   ├── conftest.py     test setup: a fresh app and a `client` for each test
│   └── test_health.py  a first test
├── pytest.ini
├── pyproject.toml      the project's dependencies for uv: Bast, and where to fetch it from
├── .env                settings and secrets for this machine; never commit it
├── .env.example        every setting, documented; commit it
└── .gitignore
```

### `app.py`

<!-- skip: next "needs a project's models, policies and actions packages" -->
```python
"""The application: `panther run` serves `app`.

Features (database, auth, ...) are chosen in config/app.py. Every .py file in the packages listed
below is imported at start-up, so models, policies, actions and notifications you add there need no
registration.
"""

from bast import Bast, Settings


def create_app(settings: Settings | None = None) -> Bast:
    """The app. `settings` default to the environment and .env; tests pass their own."""
    return Bast(modules=["models", "policies", "actions", "notifications"], settings=settings)


app = create_app()
```

This is the whole application. `Bast(modules=[...])` imports each package you list, **and every
`.py` file inside it, including in subfolders that are packages** (folders with an `__init__.py`).
A subfolder without an `__init__.py` is skipped silently, so give every subfolder one. Importing a
file registers what it defines: a class that subclasses `Model` or `Action` registers itself, and
so does a function decorated with `@policy`, `@scope` or `@bast.on`. That is why there is no
routes file and no registry to keep up to date: drop `actions/archive_note.py` into `actions/` and it is served at the next start.

The other side of that rule: code in a module **outside** those packages is never imported, so
anything it defines is silently missing. Keep models, actions, policies, notifications and event
handlers inside the four packages, or add your own package to the list (`modules=["models", "policies",
"actions", "notifications", "events"]`).

`panther run` serves `app:app` by default: the `app` object in `app.py`, found from the directory
you run it in. To serve another object, set `APP_MODULE=module:attr` or pass `--app` *before* the
command: `panther --app shop.app:app run`. `--app` belongs to `panther` itself, so every command
that loads the app (migrations, workers) takes it the same way. `panther run` also takes `--host` (default
`127.0.0.1`), `--port` (default `8000`) and `--reload`.

Once running, the app answers on three kinds of path:

- `GET /health` for health checks
- `/api/...` for REST
- `POST /graphql` for GraphQL, and `GET /graphql` for the GraphiQL playground: served when `DEBUG` is on
  unless `GRAPHQL_IDE=false`, or when `GRAPHQL_IDE=true`; `panther run` prints its address

### `config/`

`config/app.py` holds one setting, the list of features the app uses:

```python
features: list[str] = []
```

Its docstring lists every feature and what it needs. Everything is off until you add its name:
`features = ["database", "auth"]`. [Configuration](configuration.md) covers features and settings
in full.

`config/` is a Python package, so other configuration files can join it when you need them:

- `config/mail.py`: named mailers, for the `mail` feature
- `config/storage.py`: named disks, for the `storage` feature
- `config/schedule.py`: recurring jobs, for the `jobs` feature

### `models/`

Each model is a class that describes one database table, and through it one REST resource and
GraphQL type. Models need the `database` feature. See [Models](models.md).

### `actions/`

An action is one operation your API offers, such as "pin a note" or "check out a basket". Bast
serves each action over REST and GraphQL, and runs it through the same pipeline either way. See
[Actions](actions.md).

### `policies/`

A policy is a named rule that answers "may this caller do this, to this record?". Every action
names one, and so does every model operation you expose. If a name has no policy behind it, the
app refuses to start. See [Policies](policies.md).

### `notifications/`

A notification is a class that says what a user is told, by mail and in the app's in-app list. It needs the
`notifications` feature; `panther create:notification NAME` writes one here. See
[Notifications](features/notifications.md).

### `tests/` and `pytest.ini`

A first test and the setup that gives every test a fresh app with a throwaway database. See
[Testing](testing/index.md).

### `pyproject.toml`

`pyproject.toml` is for [uv](https://docs.astral.sh/uv/) and for `panther docker`. It names the project,
asks for Python 3.12 or newer, and depends on Bast from PyPI, pinned to the release that made it:

```toml
dependencies = ["Bast[sqlite]==2.0.0a1"]
```

The pin is exact because Bast 2 is a pre-release, and uv and pip skip a pre-release unless the
requirement names one. A plain `Bast[sqlite]` would resolve to the old 1.x. Move to a newer release by
changing the version, then run `uv lock`.

A `panther new` from a development build of Bast (a checkout, a git install, or a version with a dev or
local segment such as `2.0.0a2.dev0`) cannot pin a release. Its project depends on `Bast[sqlite]` and has a
`[tool.uv.sources]` entry that fetches Bast from its GitHub repository instead. That entry is pinned to the commit you installed
from when that is a GitHub install, otherwise to the `main` branch, with a comment to pin a commit.
Nothing reads `pyproject.toml` until you build an image: see [Deploy with Docker](how-to/docker.md).

### `.env`, `.env.example` and `.gitignore`

Settings are plain environment variables: `DATABASE_URL`, `APP_KEY` and so on. When the app starts,
it also reads `.env` from the directory it runs in. A real environment variable wins over the same
name in `.env`.

- **`.env.example`** lists nearly every setting Bast reads, with its default and what it is for. Most are
  commented out. Commit it: it is the reference for whoever sets up the project next.
- **`.env`** is this machine's copy, with real values. It starts as a copy of `.env.example` plus a
  generated `APP_KEY` and `DEBUG=true`, which is for development only: keep `DEBUG` off anywhere else.
  **Never commit it.** `APP_KEY` signs access tokens and links, and anyone who has it can forge them.
- **`.gitignore`** already lists `.env`, `.venv/`, `__pycache__/` and `*.db` (SQLite database
  files).

To change the key, run `panther key:rotate`: a planned rotation keeps tokens and links working. See
[Rotating `APP_KEY`](deployment/configuration.md#rotating-app_key). `panther generate:key --force`
replaces it and keeps no copy of the old one, so what it signed is refused (users are not signed out:
their refresh tokens still work).

## Folders that appear later

Some files are created by the command that first needs them:

| Path | Created by | Holds |
|---|---|---|
| `migrations/` | `panther migration:create` | database migrations (see [Migrations and databases](orm/migrations.md)) |
| `actions/<name>.py`, `policies/<name>.py` | `panther create:action NAME` | a new action and its policy |
| `models/<name>.py` | `panther create:model NAME` | a new model |
| `policies/<name>.py` | `panther create:policy NAME` | a new policy |
| `notifications/<name>.py` | `panther create:notification NAME` | a new notification |
| `mailers/`, `tests/test_<name>_mailer.py` | `panther create:mailer NAME` | a custom mail transport and its test |

None of the `create:*` commands ever overwrites a file. If the file exists, they say so and write
nothing.

## How a request reaches your code

Every call, whether it comes in over REST or GraphQL, goes through the same steps in the same
order. When a step refuses, your code does not run, nothing is written, and no events are
delivered:

1. **The caller is identified** from the `Authorization: Bearer` token or the `X-API-Key` header.
   No credentials means the anonymous caller. Credentials that are present but invalid are
   refused with `401 unauthenticated`.
2. **The input is checked** against the action's parameters. Wrong types, missing values or
   unknown fields are refused with `422 validation_error`.
3. **Records are loaded.** An action that takes a record, such as `note: Note`, receives
   `note_id`, and Bast loads that row first. A row that does not exist, or that this caller may
   not see, is `404 not_found`.
4. **The policy decides.** If it says no, the call is refused with `403 forbidden`.
5. **Your code runs**: the action's `handle` method, inside a database transaction.
6. **The transaction commits**, or rolls back if anything raised.
7. **The call is audited**, if the `audit` feature is on and the action changes data (or sets
   `audit_reads`). One entry records whether it succeeded, was denied (steps 1 and 4) or failed
   (step 5), or is `unknown` (cancelled in step 6, with no answer from the database). Calls refused at step 2 or 3 are not audited, because nothing was attempted. See
   [When access is refused](policies.md#when-access-is-refused).
8. **Events are delivered** to their handlers, only after a successful commit.

The guides refer back to these steps. For example, "only the first record goes to the policy"
means step 3 hands one record to step 4.

## Your first endpoint

The quickest way to add an action is to generate one. From inside the project:

```sh
cd notes
panther create:action Ping
```

```text
Created actions/ping.py
Created policies/ping.py
```

The command writes two files: the action, and a policy for it.

```python
# actions/ping.py
"""The Ping action: served by REST and GraphQL, and run through the one action pipeline."""

from bast import Action, Context


class Ping(Action):
    """Describe what Ping does; this text is its description in the API."""

    # Who may run it. "ping" is a placeholder: register a policy under that name in
    # policies/ (`panther create:policy Ping` writes one), or use "public" or "authenticated".
    policy = "ping"
    # Add `mutates = False` below the policy for an action that only reads.

    async def handle(self, ctx: Context) -> dict[str, bool]:
        # Add inputs as parameters (`name: str`) and records as Model parameters (`order: Order`).
        return {"ok": True}
```

```python
# policies/ping.py
"""The "ping" policy: who may do what. Registered when the app starts."""

from typing import Any

from bast import Actor, policy


@policy("ping")
def ping(actor: Actor, record: Any | None = None) -> bool:
    """Allow any signed-in caller; tighten this (roles, ownership of `record`) before shipping."""
    return actor.type != "anonymous"
```

The policy name comes from the class name: the first word is the verb and the rest is the noun,
made plural. So `PinNote` gets `notes.pin`, and a one-word name like `Ping` gets just `ping`.
Always read the `policy = "..."` line the command writes: that is the name your rule must be
registered under.

Start the server, and call the action from a second terminal:

```sh
panther run
```

```sh
curl -s -X POST localhost:8000/api/ping
```

```json
{"error":{"code":"forbidden","message":"You are not allowed to do this","details":null}}
```

The action works, but the generated policy only lets signed-in callers through, and nobody can
sign in yet because the `auth` feature is off. To make `Ping` open to everyone, change its policy
to the built-in `public`, which always says yes:

```python
    policy = "public"
```

Restart `panther run` (or start it with `--reload`) and call it again. Stop the old one with ++ctrl+c++
first: a second `panther run` on the same port starts without an error and your calls may reach the old
server ([troubleshooting](project/troubleshooting.md#a-stale-server-still-answers)).

```sh
curl -s -X POST localhost:8000/api/ping
```

```json
{"ok":true}
```

The same action is also a GraphQL mutation, `ping`:

```sh
curl -s localhost:8000/graphql -H 'content-type: application/json' -d '{"query":"mutation { ping }"}'
```

```json
{"data":{"ping":{"ok":true}}}
```

`policies/ping.py` is now unused, which is harmless. Delete it if you like.

**Next:** [Configuration](configuration.md) turns on the database and sign-in, so the notes app
can store notes and know who wrote them.
