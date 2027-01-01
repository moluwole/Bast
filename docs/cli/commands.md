# Commands

This page lists every `panther` command, in the groups below. Each command has its own section
with the synopsis, arguments, options, what it does, the feature it needs and an example.

Global option, which belongs to `panther` itself (commands that do not load your app ignore it):

| Option | Default | Meaning |
|---|---|---|
| `--app module:attr` | `app:app` (or the `APP_MODULE` environment variable) | The app to load: a `Bast` instance, or a function that takes no arguments and returns one. Goes before the command name. See [how Panther finds your app](index.md#how-panther-finds-your-app). |

Commands marked "needs a feature" exit with code 2 when the feature is off. Every example below was
run against Bast 2.0.0.dev0 in a scratch project on SQLite, except where a section says it was not.

| Group | Commands |
|---|---|
| Project | [`new`](#new), [`generate:key`](#generatekey), [`key:rotate`](#keyrotate) |
| Starter files | [`create:model`](#createmodel), [`create:action`](#createaction), [`create:policy`](#createpolicy), [`create:mailer`](#createmailer), [`create:notification`](#createnotification) |
| Database | [`migration:create`](#migrationcreate), [`migration:run`](#migrationrun), [`migration:rollback`](#migrationrollback), [`migration:reset`](#migrationreset), [`organizations:backfill`](#organizationsbackfill) |
| Search | [`search:migration`](#searchmigration), [`search:reindex`](#searchreindex) |
| Server | [`run`](#run), [`health`](#health) |
| Users | [`users:grant`](#usersgrant) |
| Jobs | [`worker`](#worker), [`scheduler`](#scheduler), [`jobs:failed`](#jobsfailed), [`jobs:retry`](#jobsretry), [`jobs:reseal`](#jobsreseal) |

## `new`

Create a project directory.

```text
panther new NAME [--pages] [--sign-in]
```

| Argument | Meaning |
|---|---|
| `NAME` | One directory name, made of letters, digits, `.`, `_` and `-`. It starts with a letter or digit, does not end with `.`, and is at most 255 characters. Not a path, not a Windows device name (`con`, `nul`, `com1` and so on), and not `bast` in any spelling (the project would depend on itself). |

| Option | Meaning |
|---|---|
| `--pages` | Start with the [`views` feature](../features/views.md) on: `views/home.py` (a page at `/`), `templates/base.html`, `templates/home.html` and `static/app.css`, with `views` added to the app's `modules`. Install `Bast[views]`. |
| `--sign-in` | `--pages`, plus `database` and `auth` for the [cookie sign-in](../features/sign-in.md): the home page shows who is signed in and a sign-out button, and `.env` (not `.env.example`) gets `DATABASE_URL=sqlite+aiosqlite:///app.db`. Install `Bast[views,auth,sqlite]` and run the migrations. |

**Needs no feature.**

The directory is made in the current directory. An existing empty directory is used; a directory
that has files in it, a file, or a symbolic link is refused. The project has no features on, a
`.env` that holds a fresh `APP_KEY` (mode `0600`) and `DEBUG=true` (the local `.env` is for development;
`DEBUG=true` turns on the GraphiQL playground, see [`run`](#run)), a `.env.example` (with `DEBUG`
off), a `.gitignore`, a `pyproject.toml` for [uv](https://docs.astral.sh/uv/) (the project's name, Python 3.12 or
newer and a dependency on Bast. From a release of Bast installed from PyPI, that is the same release from PyPI with an
exact pin, such as `Bast[sqlite]==2.0.0a1`, and no `[tool.uv.sources]` entry. From a development build (an editable
checkout, a git install, any install that did not come from a package index, or a version with a dev or local
segment), it is `Bast[sqlite]` and a `[tool.uv.sources]` entry that fetches Bast from GitHub: pinned to the
commit you installed from when that is a GitHub install, otherwise to the `main` branch, with a comment to pin it),
`app.py` (with a `create_app(settings)` factory),
`config/app.py`, empty `models/`, `actions/`, `policies/` and `notifications/` packages (`app.py` lists all four in `modules`), and a test setup: `pytest.ini`
and a `tests/` package with a `conftest.py` that loads the `bast.testing.pytest` plugin and a passing
`test_health.py`. Install the test tools with `pip install "bast[sqlite,testing]"` and run
`python -m pytest`. See [Testing a Bast app](../testing/index.md).

```text
$ panther new notes
Created notes/ with a new APP_KEY in notes/.env
Next: cd notes && panther run   (features are chosen in config/app.py)
```

The files it writes:

```text
notes/
  .env
  .env.example
  .gitignore
  app.py
  pyproject.toml
  actions/__init__.py
  config/__init__.py
  config/app.py
  models/__init__.py
  policies/__init__.py
  pytest.ini
  tests/__init__.py
  tests/conftest.py
  tests/test_health.py
```

Refusals:

```text
$ panther new ../x
Error: '../x' is a path; give one directory name and run `panther new` from the folder it should go in.
$ panther new con
Error: 'con' cannot be a project name: Windows reserves it for a device.
$ panther new notes
Error: notes already exists and is not an empty directory.
```

Related: [Your project](../project-structure.md), [Quickstart](../quickstart.md).

## `generate:key`

Write a new random `APP_KEY` into `./.env`.

```text
panther generate:key [--force]
```

| Option | Default | Meaning |
|---|---|---|
| `--force` | off | Replace an `APP_KEY` that is already set. |

**Needs no feature**, and does not load your app. It edits `.env` in the current directory: it
sets the `APP_KEY=` line, adds one if there is none, and creates the file (mode `0600`) if it is
missing. The key is 48 random bytes in URL-safe base64. Panther never prints it.

```text
$ panther generate:key
Error: APP_KEY is already set in .env; pass --force to replace it (this invalidates tokens).
$ panther generate:key --force
Application key set in .env
```

`--force` keeps no copy of the old key, so everything it signed is refused. To change the key of a
running system, use [`key:rotate`](#keyrotate), which can keep the old key until you are done with it:
see [Rotating `APP_KEY`](../deployment/configuration.md#rotating-app_key).

## `key:rotate`

Change `APP_KEY` in `./.env`: stage a new key, promote it, or replace a leaked one.

```text
panther key:rotate [--stage | --leaked [--keep-previous] [--yes]]
```

| Option | Default | Meaning |
|---|---|---|
| `--stage` | off | Write a new key to `APP_KEY_NEXT`. `APP_KEY` stays as it is. Refused when a key is already staged. |
| `--leaked` | off | Replace `APP_KEY` at once and do not keep the old key. Every key in `APP_KEY_PREVIOUS` is removed too, and any staged key is cleared. Cannot be combined with `--stage`. |
| `--keep-previous` | off | With `--leaked` only: keep the `APP_KEY_PREVIOUS` keys other than the leaked one. Kept keys stay fully trusted (they still verify and decrypt), so keep them only if you are sure they were not exposed. |
| `--yes` | off | With `--leaked` only: do not ask before replacing the key (for scripts). Without a terminal, `--leaked` needs it. |

**Needs no feature**, and does not load your app. It edits `.env` in the current directory only,
and Panther never prints a key. The new key is 48 random bytes in URL-safe base64, the same as
[`generate:key`](#generatekey) writes.

It writes the whole file at once: to a temporary file beside it, then renamed over it, so a failure
part-way leaves the old `.env` as it was. The file keeps its owner permissions and loses any group or
other access. If it had any, it says so, with the modes before and after:

```text
.env was open to other users: its permissions were changed from 0644 to 0600 (owner only).
```

Run `key:rotate` as the user that owns `.env`: the new file belongs to whoever runs it. Group and
other read access is removed, so an app that reads `.env` through a shared group needs that access
restored.

After writing, it reads `.env` back the way your app will, and fails loudly if the keys are not what it
wrote.

The three forms are the steps of the two flows in [Rotating
`APP_KEY`](../deployment/configuration.md#rotating-app_key). Each prints what to do next.

**`--stage`** is step one of a planned rotation:

```text
$ panther key:rotate --stage
New key staged in .env as APP_KEY_NEXT.
Next: restart every process (staggered is fine), then run `panther key:rotate`.
```

**With no option** it promotes the staged key. `APP_KEY_NEXT` becomes `APP_KEY`, the old `APP_KEY` goes
to the front of `APP_KEY_PREVIOUS`, and `APP_KEY_NEXT` is cleared:

```text
$ panther key:rotate
Staged key promoted to APP_KEY in .env; the old key moved to APP_KEY_PREVIOUS.
Next: restart every process (staggered is fine), then run `panther key:reseal`, then `panther key:status`.
```

**`--leaked`** replaces the key in one step, for a key that has been exposed. The old key is dropped,
and so is every key in `APP_KEY_PREVIOUS`: whoever saw `.env` may have seen them too. It prints how many
it removed, never which. Queued mail, and the secret inputs of queued jobs, were sealed with the leaked key, and resealing them later needs that
key, so it says so and asks before changing anything. If mail or such jobs are queued, copy the current `APP_KEY`
somewhere safe before you answer:

```text
$ panther key:rotate --leaked
Queued mail and the secret inputs of queued jobs were sealed with the current APP_KEY: resealing them later (`panther jobs:reseal`) needs that old key, and this replaces it. If mail or jobs with secret inputs are queued, copy the current APP_KEY from .env somewhere safe first.
Replace APP_KEY now? [y/N]: y
APP_KEY replaced in .env; the old key was not kept.
Removed 2 previous keys from APP_KEY_PREVIOUS.
Next: stop every process and restart them together, then run `panther jobs:failed` and `panther jobs:reseal JOB_ID` to review parked jobs.
```

Without a terminal it does not ask: it refuses unless you pass `--yes`. With `--keep-previous` the
older keys stay listed:

```text
$ panther key:rotate --leaked --keep-previous --yes
Queued mail and the secret inputs of queued jobs were sealed with the current APP_KEY: resealing them later (`panther jobs:reseal`) needs that old key, and this replaces it. If mail or jobs with secret inputs are queued, copy the current APP_KEY from .env somewhere safe first.
APP_KEY replaced in .env; the old key was not kept.
Removed 1 previous key from APP_KEY_PREVIOUS.
Kept 1 previous key in APP_KEY_PREVIOUS: they stay fully trusted (they still verify and decrypt). Keep them only if you are sure they were not exposed; otherwise run `panther key:rotate --leaked` again without --keep-previous.
Next: stop every process and restart them together, then run `panther jobs:failed` and `panther jobs:reseal JOB_ID` to review parked jobs.
```

The refusals. Each leaves `.env` exactly as it was:

```text
$ panther key:rotate --stage          # no .env
Error: No ./.env to rotate; run `panther generate:key` first.
$ panther key:rotate                  # nothing staged
Error: No key is staged; run `panther key:rotate --stage` first.
$ panther key:rotate --stage          # a key is already staged
Error: A key is already staged in APP_KEY_NEXT; run `panther key:rotate` to promote it.
$ panther key:rotate --leaked         # no terminal to ask on
Error: No terminal to confirm on: pass --yes to replace the key. Nothing was changed
$ panther key:rotate                  # the staged key is too short, or the same as APP_KEY
Error: APP_KEY_NEXT is shorter than 32 bytes or the same as APP_KEY: fix it by hand, or run `panther key:rotate --leaked` to replace APP_KEY outright. Nothing was changed
$ panther key:rotate                  # APP_KEY has a comma or surrounding spaces
Error: APP_KEY has a comma or surrounding spaces, so it would not survive the move into the comma-separated APP_KEY_PREVIOUS: fix it by hand, or run `panther key:rotate --leaked` to replace it outright. Nothing was changed
```

`--stage` with `--leaked`, and `--keep-previous` or `--yes` without `--leaked`, are usage errors.

**It edits only plain `NAME=value` lines.** When `.env` sets `APP_KEY`, `APP_KEY_NEXT` or
`APP_KEY_PREVIOUS` twice (the last one wins), or in another form (`export APP_KEY=...`, spaces around
`=`, a comment after the value, a different case), it changes nothing and asks you to fix the line by
hand. Do not run `generate:key` to fix it: that adds another line.

```text
$ panther key:rotate --stage          # export APP_KEY=...
Error: The APP_KEY line in .env is in a form key:rotate does not edit (it edits plain APP_KEY=value lines: no export, no spaces around =, no comment after the value): fix it by hand. Nothing was changed
$ panther key:rotate --stage          # APP_KEY on two lines
Error: APP_KEY is set more than once in .env (the last one wins): keep one APP_KEY= line, by hand. Nothing was changed
```

**It refuses when a key is a real environment variable.** A variable set in the environment wins over
`.env`, so editing `.env` would change nothing. If any of `APP_KEY`, `APP_KEY_NEXT` or
`APP_KEY_PREVIOUS` is set there (in any case), it names the variable, never its value, and writes
nothing. Make the changes in your process manager or secret store instead: see [When the keys are real
environment variables](../deployment/configuration.md#when-the-keys-are-real-environment-variables).

```text
$ panther key:rotate --stage          # APP_KEY set in the environment
Error: APP_KEY is set in the environment, which wins over .env: key:rotate cannot rotate it. Set APP_KEY, APP_KEY_NEXT and APP_KEY_PREVIOUS where the environment is set, or unset them there and keep the keys in .env
```

Every output above was run for this page.

## `create:model`

Write `models/<name>.py` with a model class.

```text
panther create:model NAME
```

| Argument | Meaning |
|---|---|
| `NAME` | The class name, such as `Note` or `invoice_line`. Panther turns it into a class name (`InvoiceLine`) and a file name (`invoice_line.py`). A name that cannot be a Python class name is refused. |

It takes no options. **Needs no feature** to run, but a model needs the `database` feature to start:
if it is off, Panther warns on standard error.

It creates the `models/` package (with an empty `__init__.py`) if needed, and never overwrites a file.

```text
$ panther create:model Note
WARNING: the 'database' feature is off, so the app will not start with a model: add 'database' to features in config/app.py
Created models/note.py
$ panther create:model Note
Error: models/note.py already exists; nothing was written.
```

The file it writes:

```python
"""The Note model. Needs the "database" feature (config/app.py)."""

from bast import Model


class Note(Model):
    name: str

    # Serve it over REST and GraphQL by listing the operations to expose; each one needs a policy
    # named "<table>.<operation>" (for example "notes.list") registered in policies/.
    #
    # class Meta:
    #     expose = ["list", "get", "create"]
```

Related: [Models](../models.md).

## `create:action`

Write `actions/<name>.py` with an action class, and a policy stub for it.

```text
panther create:action NAME
```

| Argument | Meaning |
|---|---|
| `NAME` | The class name, such as `PinNote`. |

It takes no options. **Needs no feature.**

The policy is named `<plural noun>.<verb>`: the first word of `NAME` is the verb and the rest is the
noun, so `PinNote` is `notes.pin`, `ApproveOrder` is `orders.approve` and `ListOrders` is
`orders.list`. A last word that ends in `s` (but not `ss`, `us` or `is`) counts as already plural. A
one-word name such as `Ping` names the policy after itself: `ping`. A name that would be a
built-in policy's (`public`, `authenticated`, `jobs.view`, `jobs.status`, `mail.send`, `mcp_tokens.manage`, `oauth.consent`) is refused.
So is one of those an app may [replace](../policies.md#replacing-basts-own-policies) (`members.invite`, `members.manage`, `api_keys.create`,
`api_keys.manage`, `roles.assign`, `roles.grant`): the stub lets any signed-in caller through, so write that policy
yourself.

The command writes `actions/<name>.py`, then `policies/<name>.py` unless that file already exists
(it prints `Kept existing policies/<name>.py` then). It never overwrites an action file.

```text
$ panther create:action PinNote
Created actions/pin_note.py
Created policies/pin_note.py
$ panther create:action ListNotes
Created actions/list_notes.py
Created policies/list_notes.py
NOTE: 'notes.list' is also the policy of the list operation of a model whose plural is 'notes': if there is one, this stub guards that endpoint too.
```

The generated action and policy:

```python
# actions/pin_note.py
"""The PinNote action: served by REST and GraphQL, and run through the one action pipeline."""

from bast import Action, Context


class PinNote(Action):
    """Describe what PinNote does; this text is its description in the API."""

    # Who may run it. "notes.pin" is a placeholder: register a policy under that name in
    # policies/ (`panther create:policy PinNote` writes one), or use "public" or "authenticated".
    policy = "notes.pin"
    # Add `mutates = False` below the policy for an action that only reads.

    async def handle(self, ctx: Context) -> dict[str, bool]:
        # Add inputs as parameters (`name: str`) and records as Model parameters (`order: Order`).
        return {"ok": True}
```

```python
# policies/pin_note.py
"""The "notes.pin" policy: who may do what. Registered when the app starts."""

from typing import Any

from bast import Actor, policy


@policy("notes.pin")
def pin_note(actor: Actor, record: Any | None = None) -> bool:
    """Allow any signed-in caller; tighten this (roles, ownership of `record`) before shipping."""
    return actor.type != "anonymous"
```

The stub lets any signed-in caller run the action. Tighten it before you ship. Related:
[Actions](../actions.md), [Policies](../policies.md).

## `create:policy`

Write `policies/<name>.py` with a policy stub.

```text
panther create:policy NAME
```

| Argument | Meaning |
|---|---|
| `NAME` | The action or model operation the policy is for, named as in [`create:action`](#createaction): `ApproveNote` writes the policy `notes.approve`. |

It takes no options. **Needs no feature.** It refuses to overwrite `policies/<name>.py`, and refuses
a name that would be a built-in policy's:

```text
$ panther create:policy ApproveNote
Created policies/approve_note.py
$ panther create:policy Public
Error: 'Public' would name its policy 'public', a built-in policy; pick another name.
```

If the policy is also the policy of a model operation (`notes.list`, `notes.get`, `notes.create`,
`notes.update`, `notes.delete`), Panther says so on standard error: the stub guards that endpoint
too. Related: [Policies](../policies.md).

## `create:mailer`

Write a mail transport and the test for it.

```text
panther create:mailer NAME
```

| Argument | Meaning |
|---|---|
| `NAME` | The transport's name, such as `postmark`. The built-in names (`console`, `memory`, `smtp`, `mailgun`, `resend`, `ses`, `failover`) are refused. |

It takes no options. **Needs no feature** to run; the transport is used by the `mail` feature.

It writes `mailers/<name>.py` and `tests/test_<name>_mailer.py`, and an empty `__init__.py` in
`mailers/` and `tests/` if there is none. If either file exists, it writes neither.

```text
$ panther create:mailer Postmark
Created mailers/postmark.py
Created tests/test_postmark_mailer.py
```

The generated transport works as written: it records what it sends in memory, so the generated
test passes at once. You replace the body of `send` with real provider calls. It must also be
registered: call `register_transport` in your app code, or publish a `bast.mail.transports` entry
point. The comments at the top of the generated file show both. See
[Write a mail transport](../how-to/mail-transport.md).

## `create:notification`

Write a notification class.

```text
panther create:notification NAME
```

| Argument | Meaning |
|---|---|
| `NAME` | The class name, such as `InvoicePaid` (`invoice-paid` and `invoice_paid` give the same class). Not `Notification`, `MailContent`, `InAppContent` or `User`: the file imports those names. |

It takes no options. **Needs no feature** to run; the notification is used by the `notifications` feature.

It writes `notifications/<name>.py`, and an empty `notifications/__init__.py` if there is none. If the
file exists, it writes nothing. The class lists both channels (`mail` and `in_app`) and writes both `to_*`
methods; delete `"mail"` from `channels` and `to_mail` for an in-app-only notification.

```text
$ panther create:notification InvoicePaid
Created notifications/invoice_paid.py
```

It prints a `WARNING` (and still writes the file) in three cases:

- the `notifications` feature is off in `config/app.py`;
- the `mail` feature is off, because the generated class sends mail, and with `notifications` on the app refuses to start while `mail` is off;
- `app.py` does not list `"notifications"` in `modules`, which a project made before the feature existed
  does not. Add it to `Bast(modules=[...])`, or the file is not imported and the startup check for a mail
  notification cannot see the class.

See [Notifications](../features/notifications.md).

## `create:view`

Write a page and its template (the `views` feature).

```text
panther create:view NAME
```

| Argument | Meaning |
|---|---|
| `NAME` | The page's name, such as `OrderHistory` or `order_history`. |

It takes no options. **Needs no feature** to run; the page is served by the `views` feature.

It writes `views/<name>.py`, a page at `/<name-with-dashes>` (`OrderHistory` is `/order-history`), and
`templates/<name>.html`, which extends `base.html`. If either file exists, it writes neither. It warns when
the `views` feature is off, when `app.py` does not list `views` in `modules`, and when there is no
`templates/base.html`.

```text
$ panther create:view OrderHistory
Created views/order_history.py
Created templates/order_history.html
```

See [Pages and templates](../features/views.md).

## `migration:create`

Write a migration for the changes in your models.

```text
panther migration:create [-m MESSAGE] [--allow-drop-tables]
```

| Option | Default | Meaning |
|---|---|---|
| `-m`, `--message TEXT` | none | A short description of the change. It becomes part of the file name. |
| `--allow-drop-tables` | off | Also write `drop_table` for tables in the database that no model declares. Without it, such tables are left alone. |

**Needs the `database` feature.**

On first use it creates `migrations/` (`env.py`, `script.py.mako` and `versions/`) in the current
directory. It compares your registered models with the database and writes a revision into
`migrations/versions/`, named `<date>_<revision>_<message>.py`. It connects to the database to do
so, and the database must be up to date: if migrations are waiting, it stops and tells you to run
[`migration:run`](#migrationrun) first. When nothing differs, it writes nothing.

```text
$ panther migration:create -m "add notes"
Generating /home/you/notes/migrations/versions/20261205_4ff8b1c08aec_add_notes.py ...  done
Created migrations/versions/20261205_4ff8b1c08aec_add_notes.py
$ panther migration:run
Migrated to head
$ panther migration:create -m "nothing"
No changes detected
```

The `Generating ... done` line is Alembic's. Always read the file it writes before you run it.

A table in the database that no model declares is not dropped unless you ask. With the flag, the
revision drops it, and Panther warns on standard error:

```text
$ panther migration:create -m "drop legacy" --allow-drop-tables
Generating /home/you/notes/migrations/versions/20261205_16fc9ecae5f6_drop_legacy.py ...  done
Created migrations/versions/20261205_16fc9ecae5f6_drop_legacy.py
WARNING: this migration drops data: table legacy
Review it before running `panther migration:run`.
```

A revision that adds a `NOT NULL` column with no database default to a table that already exists also gets a
warning on standard error, one line per column: nothing fills the rows already there.

```text
WARNING: existing rows need a value for column users.bio: give it a database default or fill it in the revision
```

If you turned on `organizations` in a project whose tables already exist, the command checks them. It
refuses (exit code 2) and points to [`organizations:backfill`](#organizationsbackfill) if any table
that gains `organization_id`, or `users` or `user_roles`, has a row. When all of them are empty it
writes the ordinary revision. The revision's upgrade checks those tables again before it changes
anything, and stops if one has a row, because the database it runs on may not be the one it was
written against. See
[An app with no data](../how-to/add-organizations.md#an-app-with-no-data). If the database is
behind:

```text
$ panther migration:create -m "again"
Error: Target database is not up to date. Run `panther migration:run` first.
```

### Dropped tables and columns

The revision's downgrade puts a dropped table or column back, and it writes it with the types Bast's models
use, not the ones the database you generated on reads back. So a revision that drops a table or a column,
generated on any supported database (SQLite, PostgreSQL, MySQL or MariaDB, SQL Server), migrates, rolls back
with [`migration:rollback`](#migrationrollback) and migrates again on every one of them, as long as each dropped
column has a form that works on every database (most do: see below). Afterwards `migration:create` finds no
changes.

There is one exception, which has nothing to do with the dropped columns. A revision generated on PostgreSQL,
MySQL, MariaDB or SQL Server that also changes a column, or adds or drops a constraint, as turning `organizations` on does, does
not yet run on SQLite, neither up nor back: SQLite needs such a change in Alembic's batch mode, which
`migration:create` uses only when it runs on SQLite. Generate such a revision on SQLite and it runs everywhere.

A table of one of Bast's own modules, such as `user_roles` once
`organizations` is on, is rebuilt from Bast's own definition of it. Any other column gets the Bast type that is
stored the way the database reads it back: a timestamp is `DateTime(timezone=True)` with its MySQL, SQL Server
and Oracle forms, a string gets its collations, and a public id is a UUID. The primary key gets its name
(`pk_<table>`).

The restored column works on every database, but it may not be identical to the one that was dropped. A
database that has no type of its own for a UUID, or for JSON, stores one as text, and a column read back from it
is put back as what it reads back as. Off PostgreSQL, a 36-character string is taken for a public id only when it
has your app's public id name (`public_ids` in `config/app.py`), and then it comes back as a UUID even if that
public id was a `str` field. On MariaDB and SQL Server a JSON column comes back as text.

A column no Bast field is stored as gets SQLAlchemy's own type for it when that type is written back exactly as
the column was on the database you generated on: a plain INTEGER (`sa.Integer()`), a SMALLINT
(`sa.SmallInteger()`) or a binary column stored as that database's own binary type (`sa.LargeBinary()`: BLOB,
BYTEA, SQL Server's VARBINARY(max)). These roll back on every database too. On SQLite every integer is stored the
same way, so there an INTEGER comes back as a Bast id.

Some columns have no form that works on every database: a native enum (PostgreSQL, MySQL, MariaDB), SQL Server's
UNIQUEIDENTIFIER, a binary column with a length (VARBINARY(16)), a MySQL MEDIUMBLOB, a PostgreSQL INTERVAL or
array, an identity column that is not its table's id, and a database default Bast does not write (an expression, a
function call, or any default on a text, JSON or binary column). Such a column comes back whole as the database you
generated on stores it: its type, its default and its counting. A kept default is copied into the revision word
for word, and runs again when the rollback puts the column back. The revision is still written, with its other
changes. Three things tell you:

- `migration:create` prints a warning for each such column:

  ```text
  WARNING: the rollback of dropping legacy.kind puts it back as PostgreSQL stores it (its type, "ENUM('a', 'b', name='legacy_kind')", has no form that works on every database): this revision rolls back only on PostgreSQL
  ```

- the downgrade has a comment above the line that puts it back, and one at the top listing every such column;
- the downgrade starts with a check that stops it, before any change, on any other database, naming both. MySQL
  and MariaDB count as one database here (they share their own types). Each also has a few types and default
  spellings of its own (MariaDB's `uuid` and `inet6`), and a revision that uses one fails partway on the other.
  PostgreSQL and CockroachDB count as two: CockroachDB does not have all of PostgreSQL's types. See
  [This rollback was generated on another database](troubleshooting.md#this-rollback-was-generated-on-another-database).

On PostgreSQL a native enum's type stays in the database after its column is dropped, so the rollback uses it
again rather than creating it.

If your app generates revisions on one database and runs them on another (SQLite while developing, PostgreSQL in
production, say), such a revision rolls back only where it was generated. Generate it on the database it will run
on, or edit the downgrade yourself.

Two kinds of column are refused by name (exit code 1), and no revision is written:

- a column that counts by itself but is not its table's key: a PostgreSQL `serial` or `bigserial`, or a MySQL or
  MariaDB AUTO_INCREMENT column. Its sequence is dropped with it, and AUTO_INCREMENT goes only on a key, so the
  column the rollback put back would be a plain integer, with no value for the rows already there. A PostgreSQL
  column whose default draws on a sequence it owns (a `smallserial`, or a sequence `OWNED BY` it) is refused too,
  key or not: that sequence is dropped with it, so the default put back would name a sequence that is gone. A
  sequence the column does not own stays, and such a column falls back with its default. Write that drop by hand;
- a column the database reads back with no type at all (SQLite does, for a column declared with no type): no
  database could be given it back.

See
[The rollback of a dropped column can't be written](troubleshooting.md#the-rollback-of-a-dropped-column-cant-be-written).

Related: [Database](../features/database.md).

## `migration:run`

Apply migrations to the database.

```text
panther migration:run [--to REVISION]
```

| Option | Default | Meaning |
|---|---|---|
| `--to TEXT` | `head` | The revision to migrate to. `head` is the newest. `base` undoes every migration. |

**Needs the `database` feature**, and a `migrations/` directory (made by `migration:create`).

```text
$ panther migration:run
Migrated to head
$ panther migration:run --to base
Migrated to base
$ panther migration:run --to nosuch
Error: Can't locate revision identified by 'nosuch'
```

With no `migrations/` directory:

```text
$ panther migration:run
Error: No migrations directory here; run `panther migration:create` first.
```

A migration that fails in the database prints the driver's own message, with any database URL or
password in it replaced by `***`. On MySQL, MariaDB and Oracle a migration that fails part-way
leaves the tables half-migrated, because DDL is not transactional there: back up first. See
[Deploying](../deploying.md#migrations).

## `migration:rollback`

Undo the latest migration.

```text
panther migration:rollback
```

It takes no options. **Needs the `database` feature** and a `migrations/` directory. It undoes one
revision, whatever it was. Run it while the code that holds the migration file is still deployed:
the downgrade is in that file.

```text
$ panther migration:rollback
Rolled back one migration
```

## `migration:reset`

Undo every migration. This drops the tables the migrations created and their data.

```text
panther migration:reset [-y | --yes]
```

| Option | Default | Meaning |
|---|---|---|
| `-y`, `--yes` | off | Do not ask for confirmation. |

**Needs the `database` feature** and a `migrations/` directory. Without `--yes` it asks, and
anything other than `y` aborts with exit code 1:

```text
$ panther migration:reset
This undoes every migration and drops their tables and data. Continue? [y/N]: n
Aborted!
$ panther migration:reset --yes
Reset to base
```

Use it in development. Do not run it against a production database.

## `organizations:backfill`

Write the migration that moves every existing row and user into one organization.

```text
panther organizations:backfill --name NAME [--slug SLUG]
```

| Option | Default | Meaning |
|---|---|---|
| `--name TEXT` | required | The organization every existing row and user moves into: 1 to 200 printable characters. |
| `--slug TEXT` | made from the name | Its slug: lower-case letters and digits joined by `-`, at most 100 characters. |

**Needs the `database` and `organizations` features.** It is for a project that already has data
and is turning `organizations` on: [`migration:create`](#migrationcreate) refuses to add
`organization_id` to tables that have rows (or when `users` or `user_roles` has one) and points
here. An app with no rows needs no backfill. The command writes the migration; it does not run it.

```text
$ panther organizations:backfill --name "Acme Inc"
Generating /home/you/notes/migrations/versions/20261205_d45dc11511cf_organizations_backfill.py ...  done
Created migrations/versions/20261205_d45dc11511cf_organizations_backfill.py
Every existing row and user moves into the organization 'Acme Inc' (acme-inc).
Review it, then run `panther migration:run`.
```

On a database whose failed DDL cannot be rolled back (MySQL, MariaDB, Oracle) it also warns on
standard error. See [Add organizations to an existing app](../how-to/add-organizations.md).

## `audit:prune`

Delete the audit log entries (or, with `--change-log`, the change log entries) older than the retention.

```text
panther audit:prune [--older-than DAYS] [--change-log] [--dry-run] [--yes]
```

| Option | Default | Meaning |
|---|---|---|
| `--older-than DAYS` | `AUDIT_RETENTION_DAYS` (`CHANGE_LOG_RETENTION_DAYS` with `--change-log`), 365 | Delete entries older than this many days (at least 1). |
| `--change-log` | off | Prune `bast_changes` instead of `bast_audit_entries`. |
| `--dry-run` | off | Print how many entries would go; delete nothing. |
| `--yes` | off | MySQL and MariaDB, with `--change-log`: accept that the table is unguarded while each batch runs. |

**Needs the `database` and `audit` features.** Entries are deleted only when this command runs: schedule it (cron),
with `DATABASE_URL` naming the role that **owns** the tables, so the app's own role keeps `INSERT` and `SELECT` only.
A retention of `0` keeps entries for ever: the command then needs `--older-than`. It deletes 10,000 ids a
transaction; for the change log each transaction drops the append-only triggers, deletes and recreates them. A prune
that deleted leaves one audit entry, `audit.prune`. See
[Retention and pruning](../features/audit.md#retention-and-pruning).

```text
$ DATABASE_URL="$OWNER_DATABASE_URL" panther audit:prune
Deleted 1204 audit log entries older than 2025-12-22T03:00:00.312480+00:00.
$ DATABASE_URL="$OWNER_DATABASE_URL" panther audit:prune --change-log --dry-run
Would delete 88 change log entries older than 2025-12-22T03:00:01.004211+00:00.
```

## `search:migration`

Write the migration that creates the search tables.

```text
panther search:migration [--language NAME]
```

| Option | Default | Meaning |
|---|---|---|
| `--language NAME` | `language` in `config/search.py`, else `english` | The text-search language the full-text index uses. |

**Needs the `database` and `search` features.** The search tables (`search_entries`, `search_state`) are not
models, and autogenerate cannot write their full-text indexes, so this command writes their migration: the tables,
then each database's full-text DDL (on SQL Server outside the transaction). The migration imports nothing from
Bast. The command writes it; it does not run it.

```text
$ panther search:migration
Generating /home/you/notes/migrations/versions/20261214_8a0a59549942_search_tables.py ...  done
Created migrations/versions/20261214_8a0a59549942_search_tables.py
Review it, then run `panther migration:run`, then `panther search:reindex` for records saved before.
```

Run again for the same language, it refuses (exit code 1). After you change `language` (or pass `--language`), it
writes a migration that rebuilds only the full-text index in the new language, keeping every entry:

```text
$ panther search:migration
Generating /home/you/notes/migrations/versions/20261214_5b907d533299_search_language_simple.py ...  done
Created migrations/versions/20261214_5b907d533299_search_language_simple.py
Review it, then run `panther migration:run`.
```

On a database whose failed DDL cannot be rolled back (MySQL, MariaDB, Oracle) it also warns on standard error.
Until the migration has run, an app with the `database` search backend refuses to start.

## `search:reindex`

Rebuild search entries from the records.

```text
panther search:reindex [MODEL] [--organization ID]
```

| Argument or option | Default | Meaning |
|---|---|---|
| `MODEL` | every searchable model | The model to rebuild, by name. |
| `--organization ID` | every organization | Only this organization's records (needs `organizations`). |

**Needs the `database` and `search` features.** Run it after you change a model's `Meta.search` (the app warns at
startup until you do), and after writes Bast does not see, such as raw SQL. It runs as the system actor
`search:reindex`, 500 records at a time. With the `jobs` feature on Redis it queues the `search.reindex` job, which
waits in the `search` queue (run `panther worker --queue search`); otherwise it runs in the command:

```text
$ panther search:reindex
Note: 2 records
2/2
Reindexed 2 records
```

A name that is not a searchable model exits with code 2, naming the searchable ones.

## `run`

Serve the app with Granian.

```text
panther run [--host HOST] [--port PORT] [--reload]
```

| Option | Default | Meaning |
|---|---|---|
| `--host TEXT` | `127.0.0.1` | The address to listen on. The default is reachable only from this machine; use `0.0.0.0` (or a specific address) for a proxy or container to reach it. |
| `--port INTEGER` | `PORT`, else `8000` | The port to listen on. A platform that sets `PORT` (and the generated `Dockerfile`, which passes no `--port`) moves it there, where `panther health` asks too. |
| `--reload` | off | Restart when source files change. For development only. |

**Needs no feature.** With the `database` feature on, it first checks the database server's
settings (SQL Server without `READ_COMMITTED_SNAPSHOT`, or a TLS refusal), and a refusal is one
error line. An unreachable database does not stop the server from starting.

```text
$ panther run --port 8123
GraphiQL playground: http://127.0.0.1:8123/graphql
[INFO] Starting granian (main PID: 81528)
[INFO] Listening at: http://127.0.0.1:8123
[INFO] Spawning worker-1 with PID: 81538
[INFO] Started worker-1
```

The `GraphiQL playground:` line is printed only when GraphiQL is on: `GRAPHQL_IDE` when set,
otherwise `DEBUG` (which `panther new` sets in `.env`). Its host is the `--host` value, and `localhost`
when you pass `0.0.0.0`.

`panther run` speaks plain HTTP, with no TLS. `--host` and `--port` are the only server options it
passes on. Bast serves `GET /health`, REST under `/api` and GraphQL at `/graphql`:

```text
$ curl -si localhost:8123/health
HTTP/1.1 200 OK
content-length: 15
content-type: application/json
server: granian

{"status":"ok"}
```

Stop it with `Ctrl+C` (`SIGINT`) or `SIGTERM`. For production see [Deploying](../deploying.md) and
[Reverse proxy and HTTPS](../deployment/reverse-proxy.md).

## `views:check`

Compile every template, without rendering any.

```text
panther views:check
```

It takes no options. **Needs `views`.**

It compiles every template in `VIEWS_TEMPLATES_DIR` and Bast's own (hidden files such as `.DS_Store` are
skipped), and lists the problems with their lines: every unknown filter or test, and a template's first syntax
error or attempt to turn escaping off (`|safe`, `{% autoescape false %}`, an HTML template including a `.txt` one).
It exits 1 when there is one, so it can run in CI. It cannot know which variables a page passes; a missing one
fails when the page renders.

```text
$ panther views:check
orders/show.html:4: No filter named 'curency'.
```

See [Pages and templates](../features/views.md#templates).

## `sessions:purge`

Delete every ended cookie session.

```text
panther sessions:purge
```

It takes no options. **Needs `views` and `auth`.**

It deletes every session past its absolute or idle timeout from `browser_sessions` and says how many. An ended
session signs nobody in and is deleted when its browser comes back; this removes those of browsers that never
do, so the table does not grow forever. Run it on a schedule: daily is plenty. With `SESSION_STORE=redis` there is
nothing to delete (each session's key expires by itself), and it says so.

```text
$ panther sessions:purge
Deleted 312 ended sessions.
```

See [Cookie sign-in](../features/sign-in.md#how-the-session-works).

## `users:grant`

Give an existing user a role.

```text
panther users:grant EMAIL ROLE [--organization SLUG]
```

| Argument or option | Default | Meaning |
|---|---|---|
| `EMAIL` | required | The user's email. It is trimmed and lower-cased before the lookup. |
| `ROLE` | required | A role name: a letter, then letters, digits, `_` or `-`, at most 64 characters. |
| `--organization SLUG` | none | The organization to give the role in. Required when the `organizations` feature is on; refused when it is off. |

**Needs the `auth` feature** (and `organizations` for `--organization`). It runs as the system
actor `cli`, and does not create users: the user must have registered.

Without `organizations`, the role applies app-wide. Granting a role a user already has changes
nothing. With `organizations`, the user gets a membership in that organization with that role (an
existing membership has its role replaced).

```text
$ panther users:grant ADA@example.com owner
Granted owner to ada@example.com
$ panther users:grant nobody@example.com owner
Error: No user with the email nobody@example.com
```

Other refusals, as printed:

```text
Error: This app has organizations: pass --organization SLUG.
Error: --organization needs the 'organizations' feature: add it to features in config/app.py
Error: Invalid role: Must be a role name: a letter, then letters, digits, '_' or '-' (at most 64)
Error: No organization with the slug acme
```

See [Manage API keys and roles](../how-to/api-keys-and-roles.md).

## `worker`

Run queued jobs until you stop it.

```text
panther worker [--queue NAME ...] [--concurrency N] [--heartbeat PATH]
```

| Option | Default | Meaning |
|---|---|---|
| `--queue NAME` | `default` and `mail` | A queue to serve. Repeat it to serve several; earlier ones are served first. Giving any `--queue` replaces both defaults. |
| `--concurrency INTEGER` | `4` | Jobs to run at once, from 1 to 256. |
| `--heartbeat PATH` | `BAST_HEARTBEAT_FILE`, else none | A file to touch every 10 seconds while the worker runs, for [`panther health --heartbeat`](#health). The first touch is made before the worker takes a job, and it keeps touching while it finishes its jobs on shutdown. The directory must exist and be writable, or the worker refuses to start. Without it nothing is written. |

**Needs the `jobs` feature, with `QUEUE_DRIVER=redis`** and a reachable Redis or Valkey 7+ server.
`mail` is a built-in queue; the default serves it so queued mail is sent.

On start it prints one line to standard error. For each job it finishes it prints one line to
standard output, with the job name, id, final state and attempts, never its inputs. On `SIGTERM`
or `SIGINT` it stops taking jobs, lets the running ones finish and exits with code 0; a second
signal quits at once.

```text
Worker serving default, mail (concurrency 4)
import_customers 7rQ2xk0V3m9uYb1HcPzE_A succeeded attempts=1
Stopping: waiting for the running jobs to finish (signal again to quit now)
```

!!! note "Not run for this page"
    No Redis server was available when this page was written, so the lines above are the
    messages the source prints (and the first and last match what [Deploying](../deploying.md#workers)
    records from a run against Redis 7). The refusals below were run.

```text
$ panther worker      # QUEUE_DRIVER=memory
Error: the memory driver keeps jobs in one process and runs nothing by itself; use QUEUE_DRIVER=redis for a worker
$ panther worker      # Redis not reachable
Error: Could not reach Redis: ConnectionError (details withheld: they may contain the Redis URL)
$ panther worker --concurrency 0
Error: Invalid value for '--concurrency': 0 is not in the range 1<=x<=256.
$ panther worker --queue ""
Error: --queue needs a name.
$ panther worker --heartbeat /nonexistent/w.beat
Usage: panther worker [OPTIONS]
Try 'panther worker --help' for help.

Error: The heartbeat directory /nonexistent does not exist: create it or give another path.
```

Run as many workers as you need, on one host or several. Delivery is at least once, so write jobs
that can run twice. See [Jobs](../features/jobs.md) and [Run a background job](../how-to/background-job.md).

## `scheduler`

Queue the recurring jobs of `config/schedule.py` until you stop it.

```text
panther scheduler [--heartbeat PATH]
```

`--heartbeat PATH` (or `BAST_HEARTBEAT_FILE`) is the same file the [worker](#worker) touches, for
[`panther health --heartbeat`](#health). **Needs the `jobs` feature, with `QUEUE_DRIVER=redis`.** The scheduler only
queues jobs; a [worker](#worker) runs them. On start it prints one line per entry (name, cron,
time zone, next fire in UTC) and `Scheduler serving N entries` on standard error, then one line
for each job it queues. Several schedulers may run for availability: each fire is queued once.
`SIGTERM` or `SIGINT` stops it.

```text
pending-orders 0 * * * * UTC 2026-12-04T17:00:00Z
Scheduler serving 1 entry
```

!!! note "Not run for this page"
    Without Redis, only the refusals could be run. The lines above are from
    [Deploying](../deploying.md#the-scheduler), which records a run against Redis 7.

Refusals, as printed:

```text
Error: the memory driver keeps jobs in one process; use QUEUE_DRIVER=redis for the scheduler
Error: config/schedule.py has no entries: nothing to schedule
Error: Could not reach Redis: ConnectionError (details withheld: they may contain the Redis URL)
```

The second message was run; the first and third are the same checks as `worker`. See
[Scheduling](../features/scheduling.md) and [Schedule a recurring job](../how-to/recurring-job.md).

## `docker`

Write a `Dockerfile`, a `.dockerignore` and a `compose.yaml` that match the features in
`config/app.py`. Run it in the project's root.

```text
panther docker [--database postgres|mysql] [--force]
```

| Option | Default | Meaning |
|---|---|---|
| `--database postgres\|mysql` | `postgres` | The database server in `compose.yaml`, with the `database` feature. Without that feature it is ignored, with a warning. `sqlite`, `mssql` and `oracle` are refused. |
| `--force` | off | Replace the files when they exist. Without it, `panther docker` writes nothing if any of the three exists. |

**Needs no feature.** It reads `config/app.py` without starting the app, so it needs no settings.
The `Dockerfile` is multi-stage: `uv sync --locked` into a virtualenv, then a slim runtime image
that runs as user 10001, with a `HEALTHCHECK` that runs `python -m bast.health` (the check of
[`panther health`](#health), which starts faster). The
`compose.yaml` is for local development only: `DEBUG` is on and the passwords are throwaway. Every
image is pinned by digest. Which services it holds depends on the features:

| Feature | Services added |
|---|---|
| (always) | `app`, on `127.0.0.1:8000` |
| `database` | `db` (PostgreSQL 17, or MySQL 8.4 with `--database mysql`) and `migrate`, which runs `panther migration:run` once |
| `jobs` | `worker`, `redis`, and `scheduler` when `config/schedule.py` has entries (read as text; an empty schedule is left out, with a note). Worker and scheduler health checks use [`--heartbeat`](#worker) |
| `rate_limits` | `redis`, with `RATE_LIMIT_STORE=redis` |
| `cache` | `redis`, with `CACHE_STORE=redis`; with a `config/cache.py`, no `CACHE_STORE` (it would name none of that file's stores): name the default in a `compose.override.yaml`, as the command prints |
| `storage` | `s3` (SeaweedFS, on `127.0.0.1:8333`) and `s3-bucket`, which creates the bucket `bast-dev`. The app gets `STORAGE_ALLOW_HTTP_ENDPOINT=true`; see [S3 in the stack](../how-to/docker.md#s3-in-the-stack) |

The passwords come from `DB_PASSWORD`, `DB_ROOT_PASSWORD`, `REDIS_PASSWORD` and `S3_SECRET` in your
shell or in the `.env` next to the file, and default to `change-me`. `DB_PASSWORD` and `REDIS_PASSWORD`
go into URLs as they are, so use only letters, digits and `-`, `.`, `_`, `~` in them. `APP_KEY` is
required and comes from the same places.

```text
$ panther docker
Database: postgres (the default; pass --database mysql for MySQL).
Wrote Dockerfile, .dockerignore, compose.yaml
pyproject.toml: its Bast lacks extras these features need. Fix it with:
  uv add 'Bast[auth,jobs,postgres,s3,sqlite]'
Next: uv lock   (the image installs exactly what uv.lock pins)
Then: docker compose up --build
```

It never edits `pyproject.toml`. When the features need Bast extras the project does not ask for,
it prints the `uv add` line that adds them, keeping the requirement's version (`==2.0.0a1`) or reference.
When there is no `uv.lock` it says to run `uv lock`. A Bast requirement with no version and no
`[tool.uv.sources]` entry would get the old 1.x from PyPI, so for that it prints a `uv add` line that
pins the running release (`'Bast[jobs]==2.0.0a1'`), or, when the running Bast is a development build,
names Bast's git repository with `--rev` or `--branch main`, which uv turns into the
`[tool.uv.sources]` entry `panther new` would have written. The line is quoted for a shell.

The `Dockerfile` installs git in its build stage only when a dependency comes from git: a `git` entry in
`[tool.uv.sources]`, a `name @ git+...` requirement, or a git source in `uv.lock`. A project that takes
Bast from PyPI builds without git.

With `storage` and a `config/storage.py`, `compose.yaml` sets no `STORAGE_DISK` or `SPACES_*`.
It passes the server's address as `DEV_S3_*` variables, and `panther docker` prints a snippet to add
at the end of `config/storage.py` (a disk named `compose-s3` that exists only when those variables are
set) and a `compose.override.yaml` that makes it the default. The command never writes that file, and
`--force` never touches it. See [S3 in the stack](../how-to/docker.md#s3-in-the-stack).

Refusals, as printed:

```text
$ panther docker              # the files exist
Database: postgres (the default; pass --database mysql for MySQL).
Error: Dockerfile, .dockerignore, compose.yaml already exist; nothing was written. Pass --force to replace them.
$ panther docker --database sqlite
Usage: panther docker [OPTIONS]
Try 'panther docker --help' for help.

Error: --database: SQLite runs inside the app's own container, so Compose has no database server for it; use postgres or mysql.
$ panther docker --database mssql
Usage: panther docker [OPTIONS]
Try 'panther docker --help' for help.

Error: --database: SQL Server needs Microsoft's ODBC driver in the image, which the generated Dockerfile does not install; use postgres or mysql.
$ panther docker --force      # a directory named compose.yaml
Database: postgres (the default; pass --database mysql for MySQL).
Error: compose.yaml is a directory; remove it first. Nothing was written.
```

Every file is checked before any is written, so a refusal changes nothing. A symbolic link in place of
one of the files is refused, even with `--force`, and so is a file or folder it cannot write. With
`jobs` and a `config/schedule.py` that has no entries, it writes no `scheduler` and says so:

```text
config/schedule.py has no entries, so compose.yaml has no scheduler (it would exit at start). Add entries, then run `panther docker --force`.
```

See [Deploy with Docker](../how-to/docker.md).

## `health`

Check that the app, a worker or a scheduler is alive. It is what a container `HEALTHCHECK` runs.

```text
panther health [--url URL] [--timeout SECONDS]
panther health --heartbeat PATH [--max-age SECONDS]
```

| Option | Default | Meaning |
|---|---|---|
| `--url URL` | `http://127.0.0.1:$PORT/health` (`PORT` is 8000 when unset) | The health URL of the web app. Healthy means an HTTP 200 answer. |
| `--timeout SECONDS` | `3` | How long to wait for the app. |
| `--heartbeat PATH` | none | Check a heartbeat file of a worker or scheduler instead of the web app. |
| `--max-age SECONDS` | `60` | How old the heartbeat file may be. |

It exits 0 when healthy and 1 when not, with one line on standard error saying why, and 2 for a bad
option. It does not load your app or its settings, so it works with no environment. It asks the URL
directly (never through a proxy) and fetches only `http` and `https` URLs.

`python -m bast.health` runs the same check with the same options, exit codes and messages, without
loading the rest of the CLI: about 0.1 s of CPU against about 0.4 s for `panther health`. The generated
`Dockerfile` and `compose.yaml` use it, so a check stays well inside its timeout under a CPU limit.

For the web app, it asks `GET /health` for a `200` within `--timeout` seconds. For a heartbeat, the
file must exist and have been touched within `--max-age` seconds of now. A file dated in the future
counts only while it is no more than `--max-age` ahead, so a clock stepped back does not hide a stuck
process. The check proves the process is running. It does not check Redis, the database or the jobs.

```text
$ panther health --url http://127.0.0.1:9/health --timeout 1
Unhealthy: could not connect to http://127.0.0.1:9/health.
$ panther health --heartbeat /tmp/nope.beat
Unhealthy: the heartbeat /tmp/nope.beat is missing.
$ panther health --heartbeat /tmp/worker.beat --max-age 60
Unhealthy: the heartbeat /tmp/worker.beat is stale (older than 60 seconds).
```

All three were run for this page (the last on a file dated 2020). The other answers are
`Unhealthy: URL did not answer within 3 seconds.` (a slow app), `Unhealthy: URL answered 503, not 200.`
and `Unhealthy: URL is not an http or https URL with a host and a valid port.` A `PORT` that is not a
number from 1 to 65535 gives `Unhealthy: PORT must be a port number from 1 to 65535, not '...'.`, and a
heartbeat path that is not a regular file (a directory, say) is reported as missing. A healthy check prints
nothing and exits 0. The image's `HEALTHCHECK` runs `python -m bast.health`; Compose runs its heartbeat
form for the worker and the scheduler. See
[Deploy with Docker](../how-to/docker.md#health-checks-for-workers-and-schedulers).

## `jobs:failed`

List the parked jobs: jobs that failed for good or were denied, and will not run again unless you
queue them.

```text
panther jobs:failed [--limit N]
```

| Option | Default | Meaning |
|---|---|---|
| `--limit INTEGER` | `100` | The most jobs to list. At least 1. |

**Needs the `jobs` feature, with `QUEUE_DRIVER=redis`.** With none parked it prints `No parked
jobs`. Otherwise it prints a header and one line per job: id, name, state, error, attempts and
when it finished (UTC). The error is the exception's class name, never its message. A missing value
is `-`.

```text
ID NAME STATE ERROR ATTEMPTS FINISHED
```

!!! note "Not run for this page"
    The header line is from the source. No parked job could be listed without Redis, so there is
    no example row. The refusals were run:

```text
$ panther jobs:failed     # QUEUE_DRIVER=memory
Error: the memory driver keeps jobs in one process, so this command cannot see them; use QUEUE_DRIVER=redis
$ panther jobs:failed     # Redis not reachable
Error: Could not list the parked jobs: ConnectionError (details withheld: they may contain the Redis URL)
$ panther jobs:failed --limit 0
Error: Invalid value for '--limit': 0 is not in the range x>=1.
```

See [What becomes of a job](../features/jobs.md).

## `jobs:retry`

Queue a parked job again, with its attempts reset.

```text
panther jobs:retry JOB_ID
```

| Argument | Meaning |
|---|---|
| `JOB_ID` | The id from [`jobs:failed`](#jobsfailed). An id that starts with `-` works as it is; you do not need `--`. |

It takes no options. **Needs the `jobs` feature, with `QUEUE_DRIVER=redis`.** Fix the cause of the
failure first, or the job will park again. If a staged or previous key signed the job, it is
re-signed with `APP_KEY` first. On success it prints `Queued JOB_ID again with its attempts reset`.

It will not queue a job parked as `EnvelopeRejected`, or any job that no configured key verifies.
Anyone who held a leaked key could have written such a job, so queueing it unseen could run a
forgery. It says which of the two it is, and leaves the job parked. Review it with
[`jobs:reseal`](#jobsreseal):

```text
Error: Job JOB_ID was refused for its envelope when it ran (EnvelopeRejected): it was not queued again. Review it with `panther jobs:reseal JOB_ID`
Error: Job JOB_ID: no configured key verifies its envelope, so it may be forged: it was not queued again. Review it with `panther jobs:reseal JOB_ID`
```

If the job changed while it was being re-signed, it is not queued, and the error says to check
`panther jobs:failed` and try again. The other refusals:

```text
Error: No parked job with that id
Error: Job JOB_ID is parked, but its entry is not a job envelope: it cannot be retried (or resealed), as there is no job to run
Error: Job JOB_ID is no longer parked: someone else already queued it again (or removed it) meanwhile
```

The first is an id that is not parked. The second is a parked entry a worker could not read as a
job: there is nothing to queue. The third means another command queued the job first.

!!! note "Not run for this page"
    The messages above come from the source. The refusals for the memory driver and an
    unreachable Redis are the same as for `jobs:failed`, and the unreachable case was run:

```text
$ panther jobs:retry -abc
Error: Could not queue the job again: ConnectionError (details withheld: they may contain the Redis URL)
```

## `jobs:reseal`

Review one parked job, then re-sign it with `APP_KEY` and queue it again.

```text
panther jobs:reseal JOB_ID [--yes] [--old-key-stdin] [--show-inputs]
```

| Argument | Meaning |
|---|---|
| `JOB_ID` | The id from [`jobs:failed`](#jobsfailed). An id that starts with `-` works as it is; put the options before a `--` if you use one. |

| Option | Default | Meaning |
|---|---|---|
| `--yes` | off | Do not ask before re-signing, for scripts. The job is still shown. |
| `--old-key-stdin` | off | For a `mail.send` job, or a job with sealed inputs, read the old `APP_KEY` from the first line of standard input instead of a hidden prompt. On a terminal the key is still asked for hidden, so it is never echoed. |
| `--show-inputs` | off | Show the values of the job's inputs, whole, with control characters cleaned, instead of a digest of each. A sealed input (a job's secret input, or a `mail.send` job's message) is never shown. |

**Needs the `jobs` feature, with `QUEUE_DRIVER=redis`.** This is the way back for jobs refused after
a leaked key was replaced ([`key:rotate --leaked`](#keyrotate)). The old key is configured nowhere,
so whatever it signed is parked as `EnvelopeRejected`, and [`jobs:retry`](#jobsretry) refuses it.
Anyone who held the leaked key could have written such a job, so this command shows it first and
re-signs it only once you confirm.

It prints what the job is, then asks before it changes anything:

```text
Job: 7f3c...
Name (unverified): reports.build
Queue (unverified): default
Enqueued at (unverified): 2026-12-05T09:14:02Z
Attempts (unverified): 1
Parked as (unverified): failed EnvelopeRejected
Actor (unverified): user:12
Organization (unverified): 3
Inputs (unverified, sha256 digests): month=8c2e6d1a90b4, report_id=4e07408562be
No configured key verifies this job: what it claims may be forged (anyone who held the old key could have written it). Queue it again only if you expected exactly this job
Re-sign with the current key and queue it again? [y/N]:
```

Everything but the id comes from the stored envelope and its parked status, which nobody has
verified, so each line is marked `(unverified)`. Each input is shown by name with a digest of its
value: the first 12 hex digits of a SHA-256 over the value as compact JSON with sorted keys. That
tells two jobs apart, or matches a value you already know, without printing it. With
`--show-inputs` the values themselves are shown instead, each in full (nothing can hide past a
cut, since the job is re-signed exactly as shown):

```text
Inputs (unverified): month=2026-11, report_id=42
```

Control characters, and most punctuation, in what it prints become `?`. Only a yes re-signs the job
and queues it again, with its attempts reset, and then it prints `Re-signed JOB_ID with APP_KEY and
queued it again`. A no, or no answer, leaves it parked, unchanged.

A `mail.send` job's message was encrypted with the leaked key too. The command shows the job first,
with the message as `message=(sealed: not shown)`, then asks for the old `APP_KEY` with a
hidden prompt. It uses the key for this run only, and never prints or stores it (surrounding spaces
and the final newline are dropped). It then adds two lines, marked `(unverified)`: `Recipients` (to,
then cc and bcc, each marked) and `Subject`. It never shows the body, with or without
`--show-inputs`:

```text
Recipients (unverified): someone@example.com, copy@example.com (cc), hidden@example.com (bcc)
Subject (unverified): Reset your password
```

After you confirm, it encrypts the message again with `APP_KEY`. A key that does not open the message
stops the command, and nothing is changed. Without the old key the mail job cannot be resealed. A
parked mail job you will not reseal still holds a message anyone with the leaked key can read: delete
it, as [the leak steps](../deployment/configuration.md#a-leaked-key) show.

A job with secret inputs keeps them encrypted with the leaked key too. Each of them is shown as
`name=(sealed: not shown)`, with or without `--show-inputs`, and the command asks for the old
`APP_KEY` the same way. A job that has both a mail message and sealed inputs is asked for the key
once. A key that does not open them stops the command, and nothing is changed. The worker runs the
job with the encrypted inputs, not the ones shown, so before it asks you to confirm the command
checks that they are the inputs it showed, apart from the secrets: it builds the shown copy from them
again, the way queuing the job did, with `"[redacted]"` only where a secret sits. A job whose encrypted inputs say
anything else was forged, by whoever held the leaked key, to show you one job and run another: it is
refused, left parked and unchanged. So is a job with encrypted inputs whose name is not a job this
app runs: without it nothing can say which inputs were secret, and so is a job whose secret was
passed in an untyped field (a `SecretStr` in a `dict[str, Any]`), since nothing in its opened inputs
says that value was secret. After you confirm, the inputs are encrypted again with `APP_KEY`.

With no terminal, pass the key on standard input with `--old-key-stdin`, so it is never in the
command line or your shell history, for example
`panther jobs:reseal JOB_ID --old-key-stdin < old-key.txt`. Without either, the command stops
rather than wait for a key.

What is re-signed is exactly what was shown. If the job changed while you reviewed it, nothing is
queued and the command says so; run it again to review the job as it is now. An id that is not
parked is an error. A parked job that a configured key already verifies can be resealed too, after
the same confirmation. If it was parked for a failure, not for its envelope, the command says that
[`jobs:retry`](#jobsretry) would also queue it.

**Review each job.** `--yes` is for a script that reseals one job you have already looked at. Running
`jobs:reseal --yes` over every row of `jobs:failed` re-signs, unseen, whatever anyone holding the
leaked key wrote: that is the unreviewed bulk re-sign this command exists to prevent.

!!! note "Not run for this page"
    The example and messages above come from the source and the tests, not from a run against a
    real queue. The id, name, times, digests and values are made up.

## `key:status`

Report what in the queue still needs a staged or previous `APP_KEY`, after a rotation.

```text
panther key:status
```

It takes no options. **Needs the `jobs` feature, with `QUEUE_DRIVER=redis`.** It prints counts and
never a key. Run it after [`key:reseal`](#keyreseal), to see whether the old key can go:

```text
Staged key: no
Previous keys: 1
Jobs signed with APP_KEY: 42
Jobs that need a previous key (ready, delayed or parked): 0
Jobs that need a previous key (in flight): 0
Jobs no configured key verifies: 0
Jobs whose sealed inputs or mail no configured key opens: 0
Safe to remove APP_KEY_PREVIOUS from the queue's side
Also wait until access tokens signed with an old key have expired (900 seconds, ACCESS_TOKEN_TTL) and no storage link an old key signed is still needed (they last up to 7 days) before removing it
```

- `Jobs that need a previous key` counts jobs a staged or previous key signed. A `mail.send` job
  counts too when its message is still sealed with an old key, and so does a job whose sealed inputs
  are. Jobs a worker holds right now are
  counted on their own line.
- `Jobs no configured key verifies` are refused when they run, whichever keys you keep. After a leak,
  these are the jobs to review with [`jobs:failed`](#jobsfailed) and [`jobs:reseal`](#jobsreseal).
- `Jobs whose sealed inputs or mail no configured key opens` counts jobs whose envelope verifies but
  whose sealed inputs, or `mail.send` message, no configured key decrypts. They fail when they run
  too. [`key:reseal`](#keyreseal) counts them under the same name.
- While any job still needs a previous key, the safe line is replaced by `Not yet: run `panther
  key:reseal` (a job in flight moves to APP_KEY when it is retried or finishes), then `panther
  key:status` again`. With no previous keys configured it says `No previous keys are configured: there
  is nothing to remove` instead.

When some job no configured key verifies is counted, it adds a line about delayed jobs. A delayed job
signed with a key that is no longer configured is refused only when it comes due. Until then it is not
parked, so [`jobs:failed`](#jobsfailed) does not list it and [`jobs:reseal`](#jobsreseal) cannot
reseal it. Run `jobs:failed` again after the longest delay you queue.

"Safe" speaks for the queue only. The last line, printed while previous keys are configured, is there
because access tokens and storage links signed with the old key also need it until they expire. The
access-token part appears only when the `auth` feature is on, and the seconds are your
`ACCESS_TOKEN_TTL` (the number above is an example).

!!! note "Not run for this page"
    The example comes from the source, not from a run against a real queue. The counts are made up.

## `key:reseal`

Re-sign with `APP_KEY` every waiting or parked job a previous key signed.

```text
panther key:reseal
```

It takes no options. **Needs the `jobs` feature, with `QUEUE_DRIVER=redis`.** Run it after you
promote a key. It moves every ready, delayed or parked job that a staged or previous key signed to
`APP_KEY`. It also encrypts a job's sealed inputs, and a `mail.send` job's queued message, again with
`APP_KEY` first.

```text
Resealed: 42
Skipped (taken or changed meanwhile): 0
Jobs whose sealed inputs or mail no configured key opens: 0
Left for review (no configured key verifies them): 0
```

- Each job is written back only if nobody took or changed it in the meantime. One that was is
  counted as skipped. Run the command again.
- A job whose sealed inputs, or `mail.send` message, no configured key opens is left as it is, and
  counted under the same name [`key:status`](#keystatus) uses.
- Jobs in flight are left alone: the worker re-signs one when it retries or parks it.
- Jobs no configured key verifies are left for review, never re-signed in bulk. After a leak, use
  [`jobs:reseal`](#jobsreseal) for them.
- It never prints a key, a signature or a message. Running it again reseals nothing more.

Access tokens and storage links are not re-signed: they run out on their own.

!!! note "Not run for this page"
    The example comes from the source, not from a run against a real queue. The counts are made up.

## Related

- [The Panther CLI](index.md)
- [Troubleshooting the CLI](troubleshooting.md)
- [Deploying](../deploying.md)
