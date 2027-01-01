# Troubleshooting the CLI

These are the errors `panther` prints, with what causes each and how to fix it. The messages are
exact, so you can search this page for the text you see. They were produced by running the
commands, except the ones in these sections, which are copied from the source because they need a
server that was not available: the migration failure messages, the schedule refusals, the TLS hint
and the Redis "not parked" message.

Two rules help you read them:

- **Exit code 2** is a usage problem: Panther could not load the app, a feature is off, or an
  option has a bad value. It prints a `Usage:` line, then `Error: ...`.
- **Exit code 1** is a command that started and then failed. It prints `Error: ...` only.

Panther never prints a database URL, a Redis URL, a password or an `APP_KEY` in an error. When it
withholds details, it says so. To see the full error, reproduce the failure in a Python shell with
your own settings.

## Loading the app

### Cannot import app module

```text
Error: Cannot import app module 'nope': No module named 'nope' (pass --app module:attr or set APP_MODULE)
```

**Cause.** Panther looked for the module `nope` and did not find it. By default it looks for
`app.py` in the current directory.

**Fix.** Run `panther` from the project root, or pass the right module with `--app`:
`panther --app shop.main:app run`. Remember that `--app` goes before the command, and that
`APP_MODULE` must be a real environment variable, not a line in `.env`.

### Invalid app

```text
Error: Invalid app 'foo': expected 'module:attr' (e.g. 'shop.main:app').
```

**Cause.** `--app` or `APP_MODULE` has no colon, or one side of it is empty.

**Fix.** Write it as `module:attr`.

### Importing the app module failed

```text
Error: Importing app module 'broken' failed: RuntimeError: boom
```

**Cause.** Importing the module raised an error. The line gives the error class and message.
Settings errors and feature errors (below) arrive in this form too.

**Fix.** Fix the error it names. Import the module yourself to see a full traceback:
`python -c "import app"`.

### The module has no such attribute

```text
Error: Module 'app' has no attribute 'nothing'.
```

**Cause.** The module imported, but has no object with the name after the colon.

**Fix.** Check the spelling of `attr` in `--app module:attr`.

### Not a Bast app

```text
Error: 'notapp:x' is not a Bast app or a factory returning one.
```

**Cause.** The target is neither a `Bast` instance nor a function that returns one.

**Fix.** Point `--app` at the `Bast(...)` object, or at a function that takes no arguments and
returns it.

### The app factory failed

```text
Error: The app factory 'boom:make' failed: ValueError: bad
```

**Cause.** Panther called your factory and it raised an error.

**Fix.** Fix the error in the factory. It is called with no arguments.

### No app given

```text
Error: No app given: pass --app module:attr or set APP_MODULE.
```

**Cause.** `--app` was given an empty string. (An empty `APP_MODULE` is ignored, and the default `app:app` is used.)

**Fix.** Give `--app` a `module:attr` value, or leave it out.

### Unknown command

```text
Error: No such command 'nope'.
```

**Fix.** Run `panther --help`. Command names include a colon: `migration:run`, not `migration run`.

## Features and settings

### A command needs a feature

```text
Error: This command needs the 'database' feature: add it to features in config/app.py
```

**Cause.** The command needs a feature that your app has off. The name in the message is the
feature to add. See [commands that need a feature](index.md#commands-that-need-a-feature).

**Fix.** Add the feature to `features` in `config/app.py`. The same message appears for `auth`
(`users:grant`), `jobs` (`worker`, `scheduler`, `jobs:failed`, `jobs:retry`) and `organizations`
(`organizations:backfill`).

### A model needs the database feature

```text
Error: Importing app module 'app' failed: ConfigurationError: Note needs the 'database' feature: add it to features in config/app.py
```

**Cause.** `models/` has a model, and the `database` feature is off. This is what you see after
`panther create:model` on a new project, because every command loads the app.

**Fix.** Add `"database"` to `features` in `config/app.py` and set `DATABASE_URL`.

### A feature needs another feature

```text
Error: Importing app module 'app' failed: ConfigurationError: 'auth' needs 'database': add it to features in config/app.py
```

**Fix.** Add the feature it names. `auth` needs `database`; `organizations` needs `auth`; `audit`
needs `database`.

### DATABASE_URL is not set

```text
Error: Importing app module 'app' failed: ConfigurationError: DATABASE_URL is not set: the 'database' feature needs it (set it in the environment or .env)
```

**Fix.** Set `DATABASE_URL` in `.env` or the environment, such as
`sqlite+aiosqlite:///app.db`. If it is set but malformed you get this instead:

```text
Error: Importing app module 'app' failed: ConfigurationError: DATABASE_URL could not be read as a database URL (dialect+driver://...)
```

### APP_KEY is missing or too short

```text
Error: Importing app module 'app' failed: ConfigurationError: APP_KEY must be at least 32 bytes long
```

**Cause.** A feature that signs things (`auth`, and `storage` on a local disk) needs `APP_KEY`, and it is
unset or shorter than 32 bytes.

**Fix.** Run `panther generate:key`, or set `APP_KEY` to at least 32 random bytes in the
environment. See [Configuration and secrets](../deployment/configuration.md).

### REDIS_URL is not set

```text
Error: Importing app module 'app' failed: ConfigurationError: 'jobs' needs REDIS_URL (or QUEUE_DRIVER=memory): set it in the environment or .env
```

**Fix.** Set `REDIS_URL` (for example `redis://:PASSWORD@host:6379/0`). For tests and scripts you
can use `QUEUE_DRIVER=memory`, but `panther worker` refuses it (see below).

### A setting is invalid

```text
Error: Importing app module 'app' failed: invalid settings for database_lock_timeout (values withheld)
```

**Cause.** A setting has a value of the wrong type or outside its range. The message names the
setting (lower-case, as the field is named in [Settings](../reference/settings.md)) and never its
value.

**Fix.** Correct the environment variable. `DATABASE_LOCK_TIMEOUT=0`, for example, is refused: it
must be above 0.

## Migrations

### No migrations directory

```text
Error: No migrations directory here; run `panther migration:create` first.
```

**Cause.** `migration:run`, `migration:rollback` or `migration:reset` ran in a folder without
`migrations/env.py`, either because there is no migration yet or because you are in the wrong
folder.

**Fix.** Run the command from the project root. In a new project, run `panther migration:create`
first.

### Target database is not up to date

```text
Error: Target database is not up to date. Run `panther migration:run` first.
```

**Cause.** `migration:create` compares your models with the database, and migrations are waiting
to be applied.

**Fix.** Run `panther migration:run`, then `panther migration:create` again.

### No changes detected

```text
No changes detected
```

This is not an error (exit code 0). The models and the database already match, so no file was
written. Two things look like this and are not: a model that is not in `models/` (so Bast never
imports it), and a table in the database that no model declares. Panther leaves that table alone
unless you pass `--allow-drop-tables`.

### The rollback of a dropped column can't be written

```text
Error: Cannot write the rollback of dropping legacy.photo: the database read its type back as no type SQLAlchemy knows, so no database could be given it back. Drop it in a revision you write yourself.
```

The revision drops a table or a column (here with `--allow-drop-tables`), and its downgrade would have to put
back a column whose type the database did not say: SQLite reads back a column declared with no type with no type
at all. The same refusal names a column that counts by itself but is not its table's key (a PostgreSQL `serial` or
`bigserial`, a MySQL or MariaDB AUTO_INCREMENT), or a PostgreSQL column whose default draws on a sequence it owns
(a `smallserial`): put back, it would no longer count, or would name a sequence dropped with it. Panther wrote no revision, so
the other changes in your models wait too. See
[Dropped tables and columns](commands.md#dropped-tables-and-columns).

**Fix.** Drop that table or column in a revision you write yourself (`migrations/versions/`), with the downgrade
your databases need. Or, in an earlier revision, change the column to a type SQLAlchemy knows, then run
`migration:create` again.

### This rollback was generated on another database

```text
$ panther migration:rollback
Error: This rollback was generated on PostgreSQL and puts back columns as PostgreSQL stores them, so it runs only there. This database is SQLite.
```

The revision dropped a column with no form that works on every database (a native enum, say), and
`migration:create` warned that its rollback puts it back as the database it was generated on stores it. Nothing
was changed: the check runs before any of the rollback. The comments at the top of the revision's `downgrade()`
list the columns. See [Dropped tables and columns](commands.md#dropped-tables-and-columns).

**Fix.** Roll it back on the database it was generated on. To roll it back here, edit the revision's
`downgrade()`: give those columns a type this database has, and remove the check.

### Can't locate revision

```text
Error: Can't locate revision identified by 'nosuch'
```

**Fix.** Use `head`, `base`, or a revision id from a file in `migrations/versions/`.

### Turning on organizations needs a backfill

```text
Error: Turning on organizations for existing tables needs a backfill: run 'panther organizations:backfill --name <organization name>'
```

**Cause.** `organizations` is on, and `migration:create` would add `organization_id` to a table
that already exists, and one of those tables, or `users` or `user_roles`, has a row. A row needs an organization, a
user needs a membership, and an app-wide role would be lost. When all of them are empty, the command
writes the ordinary revision instead.

**Fix.** Run `panther organizations:backfill --name "Your organization"`, review the migration it
writes and run `panther migration:run`. See
[Add organizations to an existing app](../how-to/add-organizations.md). This exits with code 2.

### The organizations revision finds rows

```text
Error: Tables with rows: customers. This revision turns organizations on for empty tables only. Delete it and run `panther organizations:backfill --name <organization name>` instead.
```

**Cause.** `migration:create` wrote the revision that turns `organizations` on while the tables were
empty. The database it runs on now has rows in the tables it names: another database (staging,
production), or rows added since. The upgrade checks before it changes anything, so on PostgreSQL,
SQL Server and SQLite the database is as it was. `migration:run` exits with code 1.

**Fix.** On any database where the revision already ran (development, CI), run
`panther migration:rollback` first, while the file is still there. Then delete the revision from
`migrations/versions/`, run
`panther organizations:backfill --name "Your organization"`, and run `panther migration:run`. See
[Add organizations to an existing app](../how-to/add-organizations.md).

**On MySQL and MariaDB.** These commit each change on its own, so the check cannot lock the tables for
the whole run: stop writes to the app while this migration runs. Each table is checked again right
before its `organization_id` is added. If a row arrived after the first check, the run stops there and
the message adds `On MySQL and MariaDB, the changes this revision made before this table stay`. A row
written in the instant between that check and the column gets `organization_id = 0`, and the run stops
at the foreign key with `Error: Migration failed: IntegrityError: ...`. Either way the database is
part-way: the organizations tables exist and some tables have the column, but `alembic_version` still
names the previous revision, so `panther migration:rollback` does not undo it. Restore the backup you
took before the run. Without one, undo by hand what the upgrade did before it stopped: read the upgrade
from the top to the line that stopped it, and reverse each step in reverse order (drop the
`organization_id` columns and their indexes and foreign keys, then the tables it created). Then delete
the revision and use the backfill, as above.

### Could not reach the database

```text
Error: Could not reach the database: OSError (details withheld: they may contain the database URL)
```

**Cause.** Panther could not connect. The class name (`OSError`, `ConnectionRefusedError`, ...)
is shown; the details are not, because they can hold the URL and password.

**Fix.** Check that the database is running, and that the host, port and credentials in
`DATABASE_URL` are right. For a TLS or certificate problem the message adds a hint about it.

!!! note
    `panther run` does not fail when the database is down at start-up. It starts and each request
    that needs the database fails. Check [`/health`](../deployment/observability.md): it does not
    test the database.

### A migration failed

```text
Error: Migration failed: OperationalError: <the database's message>
```

**Cause.** The database refused a statement. The text after the class name is the driver's own
message, with any URL or password replaced by `***`. The first word changes with the command:
`Could not generate the migration`, `Migration failed`, `Rollback failed` or `Reset failed`.

**Fix.** Read the message, fix the data or the migration file, and run again. On MySQL, MariaDB and
Oracle, DDL is not transactional: a migration that failed part-way may have left some tables
changed, so restore from a backup or finish the change by hand.

### Invalid name, slug or role

```text
Error: --name must be 1 to 200 printable characters.
Error: --slug must be lower-case letters and digits joined by '-' (at most 100).
Error: Invalid role: Must be a role name: a letter, then letters, digits, '_' or '-' (at most 64)
```

**Fix.** Use a name, slug or role of the shape the message gives.

## Users

### No user with the email

```text
Error: No user with the email nobody@example.com
```

**Cause.** `users:grant` gives a role to a user that exists. It does not create one. It
lower-cases the address you give before looking.

**Fix.** Register the user first (the `auth` feature's register endpoint), then grant the role.

### Organization options

```text
Error: This app has organizations: pass --organization SLUG.
Error: --organization needs the 'organizations' feature: add it to features in config/app.py
Error: No organization with the slug acme
```

**Fix.** With `organizations` on, always pass `--organization SLUG`, and make sure the
organization exists. Without it, leave the option off.

## Project and key files

### Names that `panther new` refuses

```text
Error: '../x' is a path; give one directory name and run `panther new` from the folder it should go in.
Error: 'con' cannot be a project name: Windows reserves it for a device.
Error: notes already exists and is not an empty directory.
```

Other refusals are for a name longer than 255 characters, a name with characters outside letters,
digits, `.`, `_` and `-`, and a symbolic link. **Fix.** Give a single, new directory name.

### Files already exist

```text
Error: models/note.py already exists; nothing was written.
Error: mailers/postmark.py, tests/test_postmark_mailer.py already exists; nothing was written.
```

**Cause.** The `create:*` commands never overwrite. **Fix.** Pick another name, or delete or move
the file. (`create:action` keeps an existing policy file and says `Kept existing policies/<name>.py`.)

### A policy name is a built-in

```text
Error: 'Public' would name its policy 'public', a built-in policy; pick another name.
Error: 'smtp' is a built-in transport name; pick another.
```

**Fix.** Choose a different name. Built-in policies are `public`, `authenticated`, `jobs.view`, `jobs.status`,
`mail.send`, `mcp_tokens.manage` and `oauth.consent`;
built-in mail transports are `console`, `memory`, `smtp`, `mailgun`, `resend`, `ses` and
`failover`.

### A policy name is one Bast already has

```text
Error: 'InviteMember' would name its policy 'members.invite', a policy Bast already has; pick another name. To replace Bast's rule with your own, write @policy("members.invite") in a file of policies/ yourself: a generated stub would let any signed-in caller through.
```

**Cause.** `members.invite`, `members.manage`, `api_keys.create`, `api_keys.manage`, `roles.assign` and `roles.grant`
have a default (owner or admin). A stub would quietly replace it with "anyone signed in". **Fix.** Pick another name
for your own action, or write the policy by hand: see [Replacing Bast's own policies](../policies.md#replacing-basts-own-policies).

### APP_KEY is already set

```text
Error: APP_KEY is already set in .env; pass --force to replace it (this invalidates tokens).
```

**Fix.** `--force` replaces the key and keeps no copy of the old one, so what it signed is refused. To
change a key in a running system, use [`key:rotate`](commands.md#keyrotate) instead: see
[rotating `APP_KEY`](../deployment/configuration.md#rotating-app_key).

## The server

### A second `panther run` starts on a port that is in use

There is no error. `panther run` prints its usual lines (`Listening at: http://127.0.0.1:8000`) even
when another server already listens there, and both servers then answer on the same port. This was
checked by starting two on one port and listing the listeners with
`lsof -nP -iTCP:<port> -sTCP:LISTEN`.

**Cause.** The listeners share the port (Granian lets a second process bind it), and Panther does not
check first.

**Fix.** Stop the old server (++ctrl+c++) before you start a new one. To run two apps, give each its
own `--port`, and set `APP_URL` to match when the app uses the `storage` feature.

## Jobs

### The memory driver

```text
Error: the memory driver keeps jobs in one process and runs nothing by itself; use QUEUE_DRIVER=redis for a worker
Error: the memory driver keeps jobs in one process; use QUEUE_DRIVER=redis for the scheduler
Error: the memory driver keeps jobs in one process, so this command cannot see them; use QUEUE_DRIVER=redis
```

**Cause.** `worker`, `scheduler` and `jobs:*` run in their own process. With `QUEUE_DRIVER=memory`
the queue lives in the process that queued the job, so these commands would see nothing.

**Fix.** Use `QUEUE_DRIVER=redis` and set `REDIS_URL`. The memory driver is for tests and scripts.

### Could not reach Redis

```text
Error: Could not reach Redis: ConnectionError (details withheld: they may contain the Redis URL)
Error: Could not list the parked jobs: ConnectionError (details withheld: they may contain the Redis URL)
Error: Could not queue the job again: ConnectionError (details withheld: they may contain the Redis URL)
```

**Cause.** The first form is the `worker` or `scheduler` failing at start. The others are
`jobs:failed` and `jobs:retry`. If Redis goes away while a worker runs, the worker logs the error
class and keeps trying.

**Fix.** Check that Redis or Valkey 7+ is running, and that `REDIS_URL` has the right host, port
and password.

### The scheduler has nothing to schedule

```text
Error: config/schedule.py has no entries: nothing to schedule
```

**Cause.** `config/schedule.py` is missing, or its `schedule` list is empty.

**Fix.** Add `Schedule(...)` entries. See [Scheduling](../features/scheduling.md).

A second form appears for an app built in code without a config package:

```text
Error: config/schedule.py was not read: the app gives its features in code without a config_package (pass config_package to Bast to read a schedule)
```

Another refusal names an organization that does not exist:

```text
Error: config/schedule.py: schedule entry 'pending-orders': organization 7 does not exist
```

(These two come from the source and were not run: they need an app without a config package, and
Redis.)

### No parked job with that id

```text
Error: No parked job with that id
```

**Cause.** `jobs:retry` only takes jobs that `jobs:failed` lists. A job that is still retrying, or
that finished, is not parked.

**Fix.** Copy the id from `panther jobs:failed`.

`jobs:retry` says something else when the id is parked but cannot be queued:

```text
Error: Job ID is parked, but its entry is not a job envelope: it cannot be retried (or resealed), as there is no job to run
Error: Job ID is no longer parked: someone else already queued it again (or removed it) meanwhile
```

The first is an entry a worker could not read: there is nothing to run. The second means another
command queued the job between the check and the write; `panther jobs:failed` shows where it is now.

### Bad option values

```text
Error: Invalid value for '--concurrency': 0 is not in the range 1<=x<=256.
Error: Invalid value for '--limit': 0 is not in the range x>=1.
Error: --queue needs a name.
```

**Fix.** Give a value in range, and a non-empty queue name.

## Serving

### The server is up but nothing answers

`panther run` listens on `127.0.0.1` unless you pass `--host`. A container, a proxy on another
machine or a phone cannot reach that address. Start it with `panther run --host 0.0.0.0` and put a
proxy in front: see [Reverse proxy and HTTPS](../deployment/reverse-proxy.md).

### `DATABASE_LOCK_TIMEOUT is not set`

```text
DATABASE_LOCK_TIMEOUT is not set: on PostgreSQL a statement waits for a lock with no limit, so a stuck transaction can hang requests. Set it (in seconds) to bound lock waits
```

This is a warning, not an error, printed by `panther run` on PostgreSQL and SQL Server. Set
`DATABASE_LOCK_TIMEOUT` (for example `5`). See [Deploying](../deploying.md#settings).

### `APP_URL is still the default`

```text
APP_URL is still the default (http://127.0.0.1:8000): the links of local disk 'local' point there. Set APP_URL to where the app is reached
```

A warning from the `storage` feature. Set `APP_URL` to the public address.

## Related

- [Commands](commands.md)
- [The Panther CLI](index.md)
- [Troubleshooting the project](../project/troubleshooting.md)
