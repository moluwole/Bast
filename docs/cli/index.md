# The Panther CLI

`panther` is Bast's command line. It starts a project, writes starter files, manages database
migrations, serves the app, runs background workers and does a few jobs that need the app's own
settings, such as giving a user a role.

You never run Alembic or Granian yourself. Panther builds the Alembic configuration in memory and
starts Granian with the right options, so a project has no `alembic.ini` and no server script.

!!! info "Pages in this section"
    - **This page**: what Panther is, how it finds your app and the workflows you will repeat.
    - [Commands](commands.md): every command, its arguments and options, with real output.
    - [Troubleshooting](troubleshooting.md): the error messages Panther prints and what to do about each.

## Install it

Panther comes with Bast: installing Bast puts the `panther` command on your path. Bast 2 is a
pre-release on PyPI, so name the version, as the [installation page](../get-started/installation.md)
shows (or install from a checkout, `pip install -e ".[sqlite,auth]"`):

```sh
pip install -e ".[sqlite,auth]"
panther --help
```

The package also installs a second command, `bast`. It is the old name, kept for now. It does the
same as `panther`, and prints this notice to standard error each time you use it:

```text
'bast' is now 'panther'; the 'bast' command will be removed in the next release.
```

Use `panther` in scripts, Dockerfiles and process manager units, so they keep working when `bast`
goes.

`panther --help` lists the commands:

```text
Usage: panther [OPTIONS] COMMAND [ARGS]...

  Panther: migrations, keys, roles and the development server.

Options:
  --app TEXT  The app as module:attr (or set APP_MODULE).  [default: app:app]
  --help      Show this message and exit.

Commands:
  create:action           Write actions/<name>.py with an action class...
  create:mailer           Write mailers/<name>.py (a mail transport) and...
  create:model            Write models/<name>.py with a model class NAME.
  create:policy           Write policies/<name>.py with the policy for...
  generate:key            Write a new random APP_KEY into ./.env.
  jobs:failed             List the parked jobs: id, name, state, error,...
  jobs:retry              Queue the parked job JOB_ID again, its attempts...
  migration:create        Write a migration for the changes in your models.
  migration:reset         Undo every migration (drops the tables they...
  migration:rollback      Undo the latest migration.
  migration:run           Apply migrations to the database.
  new                     Create a project directory NAME with no...
  organizations:backfill  Write the migration that moves existing rows...
  run                     Serve the app with Granian.
  scheduler               Queue the recurring jobs of config/schedule.py...
  users:grant             Give the user EMAIL the role ROLE (app-wide, or...
  worker                  Run queued jobs until SIGTERM or SIGINT...
```

Run `panther COMMAND --help` for one command. The [commands page](commands.md) covers all of them.

## How Panther finds your app

Most commands load your app, because they need its models, features and settings. Panther takes
the app from, in order:

1. the `--app` option, written `module:attr`;
2. the `APP_MODULE` environment variable;
3. the default, `app:app`: the `app` object in `app.py` in the current directory, which is what
   `panther new` creates.

`--app` belongs to `panther`, not to the command, so it goes before the command name:

```sh
panther --app shop.main:app migration:run
```

`attr` is either a `Bast` instance or a factory: a function that takes no arguments and returns
one. Panther calls a factory once per command. `panther run` tells Granian that the target is a
factory, so each server process builds its own app.

The current directory is importable, as it is with uvicorn. You run `panther` from the project
root, and `app`, `config`, `models` and the rest import without any path setup.

!!! note "`APP_MODULE` is not read from `.env`"
    Panther reads `APP_MODULE` from the real environment only. The rest of the settings can live
    in `.env`, but this one is needed before the app (and so its settings) is loaded. Set it in
    your shell or process manager, or pass `--app`.

If the app cannot be imported, or the target is not a Bast app, Panther stops with a usage error
that names the problem. Settings errors name the invalid settings and never their values, so a
database password cannot leak into a log. See
[troubleshooting](troubleshooting.md#cannot-import-app-module).

## Commands that need a feature

Some commands only make sense when a [feature](../features/index.md) is switched on in
`config/app.py`:

| Feature | Commands that need it |
|---|---|
| `database` | `migration:create`, `migration:run`, `migration:rollback`, `migration:reset`, `organizations:backfill` |
| `auth` | `users:grant` |
| `organizations` | `organizations:backfill` |
| `jobs` | `worker`, `scheduler`, `jobs:failed`, `jobs:retry` |

When the feature is off, the command says which feature to add and exits with code 2:

```text
$ panther migration:run
Usage: panther migration:run [OPTIONS]
Try 'panther migration:run --help' for help.

Error: This command needs the 'database' feature: add it to features in config/app.py
$ echo $?
2
```

Exit code 2 is how Panther reports a usage problem: a missing feature, a bad option value, an app
that cannot be loaded. Exit code 1 is a command that started and failed, such as a migration that
raised an error or a Redis server that could not be reached. Exit code 0 is success. In a deploy
script, any non-zero code should stop the script.

The four queue commands need more than the feature. `worker`, `scheduler`, `jobs:failed` and
`jobs:retry` also refuse `QUEUE_DRIVER=memory`, because the memory queue lives inside one process
and these commands run in another. They need `QUEUE_DRIVER=redis` and a reachable Redis server. See
[Jobs](../features/jobs.md).

## Everyday workflows

### Start a project and add the first model

```sh
panther new notes
cd notes
```

`panther new` writes a project with no features on and a fresh `APP_KEY` in `.env`. Turn on the
database in `config/app.py` and give it a URL in `.env`:

```python
# config/app.py
features = ["database"]
```

```text
# .env
DATABASE_URL=sqlite+aiosqlite:///app.db
```

Then generate the files, write the migration, apply it and serve:

```sh
panther create:model Note
panther create:action PinNote
panther migration:create -m "add notes"
panther migration:run
panther run
```

`create:model` writes `models/note.py`. `create:action` writes `actions/pin_note.py` and, unless it
exists, `policies/pin_note.py`. You edit these files; Bast imports every file in `models/`,
`actions/` and `policies/`, so nothing needs registering. The [tutorial](../tutorial/index.md)
builds this same notes app step by step.

### Change a model

1. Edit the model.
2. Run `panther migration:create -m "describe the change"`. It writes a revision into
   `migrations/versions/`.
3. Read the file. Panther writes what it sees, and you know the intent.
4. Run `panther migration:run` to apply it.
5. Commit the migration with the code.

`migration:create` compares your models with the database, so the database must be up to date
first. If it is not, you are told to run `migration:run`. See [Database](../features/database.md).

### Turn on a feature in a project that has data

Add the feature to `config/app.py`, then follow the feature's own page. For `organizations` in a
project that already has rows, `migration:create` refuses and points to
`panther organizations:backfill --name "Acme"`; see
[Add organizations to an existing app](../how-to/add-organizations.md).

### Give the first user a role

Registering a user creates one with no roles. Grant the first owner from the command line:

```sh
panther users:grant ada@example.com owner
```

With `organizations` on, add `--organization SLUG`. See
[Manage API keys and roles](../how-to/api-keys-and-roles.md).

### Run workers and the scheduler

With the `jobs` feature on and `QUEUE_DRIVER=redis`, queued jobs only run while a worker is
running, and recurring jobs are only queued while a scheduler is running. Each is its own process,
started with the same code and settings as the app:

```sh
panther worker
panther scheduler
```

In development, keep them in two more terminals. In production your process manager runs them; see
[Deploying](../deploying.md#workers). When a job fails for good, `panther jobs:failed` lists it
and `panther jobs:retry JOB_ID` queues it again.

### Deploy

On each release, run `panther migration:run` once, then start the new version of `panther run`.
The [deployment guide](../deploying.md) and the [production checklist](../deployment/checklist.md)
cover the rest.

## Related

- [Commands](commands.md)
- [Troubleshooting the CLI](troubleshooting.md)
- [Installation](../get-started/installation.md)
- [Deploying](../deploying.md)
