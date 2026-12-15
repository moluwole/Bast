# Shipping

!!! note "Where we are in the notes app"
    **Start:** the end of [Testing](testing.md): the notes app works on your machine, on SQLite, with
    the outbox folder for mail. **End of this page:** it is ready for production settings. It runs on
    PostgreSQL, sends mail by SMTP, runs three processes (the app, a worker and a scheduler), and a
    nightly job removes the records of uploads that never happened. Arriving here first? Copy
    [`examples/notes`](https://github.com/moluwole/Bast/tree/main/examples/notes) and read this
    chapter against it.

This chapter does not deploy to a particular host. It changes what the notes app needs to change,
and points to the pages that cover each host. [Deploying](../deploying.md) is the full guide and
[the checklist](../deployment/checklist.md) is what to tick before you go live.

## A nightly clean-up job

[Attachments](attachments.md) left one loose end: an upload link can be made and never used, so a
`NoteFile` record can point at nothing. A **scheduled job** removes them. A job that the scheduler
queues has no caller, so it runs as a **system actor**. Three small files:

```python title="actions/prune.py"
--8<-- "examples/notes/actions/prune.py"
```

```python title="policies/prune.py"
--8<-- "examples/notes/policies/prune.py"
```

```python title="config/schedule.py"
--8<-- "examples/notes/config/schedule.py"
```

- The job deletes records more than a day old whose file is not on the disk. A day is much longer than
  the ten minutes an upload link lives, so no live upload is touched.
- The policy lets only the system run it. Nobody can queue it through the API, because it is a job
  and not an action.
- `per_organization=True` queues one run for each organization, each in its own organization, so the
  disk view and the `where` are scoped to it. Without it the job would run once in no organization.
- `daily("03:00")` is in UTC unless you pass a time zone.

Start the scheduler and read what it says:

```sh
panther scheduler
```

```text
prune-files 0 3 * * * UTC 2026-12-05T03:00:00Z
Scheduler serving 1 entry
```

It lists each entry with its schedule, its time zone and its next run, and then waits. The scheduler
only queues jobs. A worker has to be running to run them. One is enough. You may run more than one for availability: each
fire is claimed in Redis and queued once, so a second scheduler does not run a job twice.

!!! note "Not shown here"
    The nightly job itself waits for 03:00. The chapter's example was checked by the project's own
    tests (the run with and without a file on the disk), not by waiting for the clock.

## Production settings

Production differs from your laptop in five settings. All come from the environment, and a real
environment variable beats `.env`. Never commit the production values.

| Setting | Development | Production |
|---|---|---|
| `APP_KEY` | the key `panther generate:key` wrote | a new key, from your secret store. Rotate it with `APP_KEY_NEXT` and `APP_KEY_PREVIOUS` and nothing breaks; a key that is replaced or leaked refuses what it signed. See [Rotating `APP_KEY`](../deployment/configuration.md#rotating-app_key) |
| `DATABASE_URL` | `sqlite+aiosqlite:///notes.db` | `postgresql+asyncpg://user:password@host/notes` (needs the `postgres` extra) |
| `REDIS_URL` | `redis://localhost:6379/0` | your managed Redis or Valkey |
| `APP_URL` | `http://127.0.0.1:8000` | `https://notes.example.com`, the public address: links point at it |
| `MAIL_MAILER` | `outbox` | `smtp` |

Two more are worth setting for a busy database: `DATABASE_LOCK_TIMEOUT` (seconds a statement waits on a
lock before it fails; unset means the database's own default) and `STORAGE_ROOT`, the folder of the
local disk, if you keep one. A local disk is for one machine: with a worker on another host, use
[S3](../how-to/s3.md).

### Mail by SMTP

`config/mail.py` defines the `smtp` mailer only when `MAIL_HOST` is set, so a typo cannot send real
mail from a development machine. This is the part that does it:

```python title="config/mail.py"
--8<-- "examples/notes/config/mail.py:smtp"
```

Then set the environment, with your provider's values:

```sh
MAIL_MAILER=smtp
MAIL_HOST=smtp.example.com
MAIL_PORT=587
MAIL_USERNAME=notes
MAIL_PASSWORD=change-me
MAIL_FROM_ADDRESS="Notes <notes@example.com>"
```

If a piece is missing, the app refuses to start and names it. Nothing is guessed:

```text
bast.errors.ConfigurationError: MAIL_MAILER=smtp names no mailer in config/mail.py (defined: console, memory, outbox): set MAIL_MAILER to one of them
bast.errors.ConfigurationError: config/mail.py: mailer 'smtp' has no sender: add 'from' to it, or set MAIL_FROM_ADDRESS
```

The first is `MAIL_HOST` missing; the second is `MAIL_FROM_ADDRESS` missing. Mail that fails to
send is retried by the worker like any job. Other providers (Mailgun, Resend, SES) are covered in
[Send email](../how-to/send-email.md). The SMTP settings were checked by starting the app; no real
mail server was used for this page.

## Move to PostgreSQL

Install the extra, then point `DATABASE_URL` at an empty database. Migrations are the same files you
have been creating, so run them there:

```sh
pip install -e ".[postgres,auth,jobs]"
panther migration:run
```

```text
Migrated to head
```

Run this once for each release, before the new version starts serving. Not from every app process.
The notes app's migrations were run on PostgreSQL 16 for this chapter.
[Connect PostgreSQL](../how-to/connect-postgres.md) covers pools, TLS and the other databases.

!!! warning "Existing rows and organizations"
    If your database holds notes made before [Teams](organizations.md), run
    `panther organizations:backfill` to write the migration that moves them into an organization,
    and read its output before you apply it.

## Three processes

All three start from the same code and the same environment:

```sh
panther run --host 0.0.0.0 --port 8000
panther worker
panther scheduler
```

| Process | Does | How many |
|---|---|---|
| `panther run` | serves REST, GraphQL, the WebSocket door (with `realtime`) and the local disk's links | as many as you need |
| `panther worker` | runs jobs: digests, mail, anything you queue | one or more; restart it on every deploy |
| `panther scheduler` | queues the recurring jobs | one or more |

Put a reverse proxy (nginx, Caddy or your host's) in front of `panther run` for TLS: Bast does not
terminate TLS ([Reverse proxy](../deployment/reverse-proxy.md)).
Keep them running with your platform's supervisor; [Docker](../how-to/docker.md) and the pages under
[Deployment](../deployment/checklist.md) show the shapes. Give people a role the way you did in
[Teams](organizations.md): `panther users:grant EMAIL ROLE --organization SLUG`.

## What the notes app does not have

Read [Limitations](../limitations.md) before you promise anything to users. For this app, the ones
that matter most:

- No deep health check, metrics or tracing unless you turn on `observability` (see [Observability](../deployment/observability.md)): by default, watch the process and the logs.
- Rate limiting is the opt-in [`rate_limits`](../features/rate-limiting.md) feature, off in this app. CORS is built in;
  name your front end's origin in `CORS_ALLOWED_ORIGINS` ([how](../how-to/cors.md)).
- No sign-in with another provider. (Password reset and email verification exist, with `auth` and `mail`.)
- A Redis outage can lose a job that a committed action tried to queue ([Background work](background-work.md#what-bast-does-not-do-here)).

## The notes app so far

```text
notes/
├── actions/prune.py        PruneUnuploadedFiles (job)
├── policies/prune.py       note_files.prune: the system only
├── config/schedule.py      prune-files, daily at 03:00 UTC, once for each organization
├── config/mail.py          the smtp mailer, defined when MAIL_HOST is set
└── .env.example            every setting the app reads
```

That is the whole app: [the finished code](https://github.com/moluwole/Bast/tree/main/examples/notes)
holds the work of all 11 chapters, and its tests pass.

**Where to go next**

- [Deploying](../deploying.md) and [the checklist](../deployment/checklist.md) for the full path to production.
- [Features](../features/index.md), for each of the seventeen features in depth.
- [How-to guides](../how-to/index.md), for one task at a time.
