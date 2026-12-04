# Features (opt-in modules)

Bast is a small kernel plus feature modules. The kernel is always there: settings, actions,
policies, the pipeline, the REST and GraphQL doors, validation, errors, in-process events and the
`panther` command. Everything else is **off until you list it** in your project's `config/app.py`:

```python
# config/app.py
features = ["database", "auth", "organizations", "audit", "jobs", "mail"]
```

A project with no `config/app.py` (or an empty list) is a kernel-only app: plain actions that take
and return typed values, no database, no accounts. A feature that is off is not imported, adds no
middleware or routes, runs no queries and creates no tables.

`Bast(...)` checks the list when the app is built, before anything is imported, and refuses to
start with a message naming the fix. It never waits for the first request:

| Mistake | What Bast says (abridged) |
|---|---|
| A misspelled feature | `Unknown feature 'databse': the features are database, auth, organizations, audit, jobs, mail` |
| A missing dependency | `'auth' needs 'database': add it to features in config/app.py` |
| A missing setting | `DATABASE_URL is not set: the 'database' feature needs it` |
| A weak or missing key | `APP_KEY is not set: it signs access tokens`, `APP_KEY must be at least 32 bytes long` |
| A missing install extra | `'auth' needs: pip install 'Bast[auth]'` |
| A missing queue setting | `'jobs' needs REDIS_URL (or QUEUE_DRIVER=memory)` |
| A missing database driver | `'database' needs: pip install 'Bast[sqlite]' (DATABASE_URL uses aiosqlite)` |
| A `Model` with `database` off | `... needs the 'database' feature: add it to features in config/app.py` |

One case only warns: `DATABASE_URL` set while `database` is not in `features` (usually a copied
`.env`). The app starts and logs that nothing uses the URL.

Settings are plain environment variable names, read from the environment and from a `.env` file
in the working directory; real environment variables win. `panther new` writes `.env.example`
and a `.env` with a fresh `APP_KEY`.

## At a glance

| Feature | Needs | Install extra | Settings |
|---|---|---|---|
| `database` | `DATABASE_URL` | `Bast[database]`, plus a driver: `Bast[postgres]` or `Bast[sqlite]` | `DATABASE_URL` |
| `auth` | `database` | `Bast[auth]` | `APP_KEY` (at least 32 bytes), `ACCESS_TOKEN_TTL`, `REFRESH_TOKEN_TTL` |
| `organizations` | `auth` | none beyond `auth` | `ORGANIZATION_HEADER` |
| `audit` | `database` | none beyond `database` | none |
| `jobs` | nothing (`database` for jobs with record parameters) | `Bast[jobs]` with `QUEUE_DRIVER=redis` (the default); none with `memory` | `QUEUE_DRIVER`, `REDIS_URL`, `JOB_STATUS_RETENTION`, `JOB_VISIBILITY_MARGIN` |
| `mail` | nothing (a delivering mailer needs a from address) | none for console and SMTP; `Bast[mailgun]`, `Bast[resend]` or `Bast[ses]` for those | `MAIL_MAILER`, `MAIL_FROM_ADDRESS`, `APP_KEY` (with `jobs`), `MAIL_HOST`, `MAIL_PORT`, `MAIL_USERNAME`, `MAIL_PASSWORD`, `MAILGUN_*`, `RESEND_KEY`, `SES_*` |

The kernel's own settings (`APP_NAME`, `DEBUG`, `DEFAULT_PAGE_SIZE`, `MAX_PAGE_SIZE`,
`GRAPHQL_MAX_DEPTH`, `GRAPHQL_MAX_ROOT_FIELDS`, `GRAPHQL_MAX_RELATION_LOADS`, `GRAPHQL_IDE`) apply
whatever is on; `.env.example` lists them with their defaults.

## `database`

**Gives you:** models (`bast.Model`), the query API, a session and one transaction per action,
record parameters on actions (an action that takes an `Order` is handed the loaded, policy-checked
record), and `panther migration:*`.

**Needs:** `DATABASE_URL`, `pip install "Bast[database]"` and the driver for your URL:

- `postgresql+asyncpg://user:password@host/dbname` with `pip install "Bast[postgres]"`
- `sqlite+aiosqlite:///app.db` with `pip install "Bast[sqlite]"` (development and tests: one writer)

Migrations: `panther migration:create -m "message"` writes a migration for the difference between
your models and the database, `panther migration:run` applies it, `migration:rollback` undoes the
latest and `migration:reset` undoes all of them (it asks first).

## `auth`

**Gives you:** users, register, login with rotating refresh tokens, API keys, and an actor on every
request, so policies can ask who is calling and which roles they hold.

**Needs:** `database`, `APP_KEY` (at least 32 bytes; it signs access tokens; `panther generate:key`
writes one), `pip install "Bast[auth]"`. `ACCESS_TOKEN_TTL` (default 900 seconds) and
`REFRESH_TOKEN_TTL` (default 2592000) are the token lifetimes.

Without `organizations`, roles are **app-wide**: a user holds a set of roles that apply
everywhere (the `user_roles` table), and an API key is an app-wide key with one role.
Registering creates a user with **no roles**, so nobody can do anything role-guarded yet. Bootstrap
the first owner from the command line, then grant others over the API:

```sh
panther users:grant ada@example.com owner
```

```sh
# an owner (or an admin, for any role but owner) assigns a role to a user id
curl -s localhost:8000/api/auth/roles -H "Authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"user_id": 2, "role": "manager"}'
```

(`AssignRole` is `POST /api/auth/roles`.) With `organizations` on, roles come from memberships
instead and `users:grant` takes `--organization SLUG`.

**Password reset.** With `mail` on, `POST /api/auth/password-reset/request` mails a one-hour reset token and
always answers `{"ok": true}`, known account or not: the answer's body is identical either way, but
its timing is not. For a known address the request writes the token and hands the mail over before
it answers; with `jobs` off it waits on the provider too, so a slow response can tell a known address
from an unknown one. With `jobs` on, handing over is one Redis write. An account saved with an address the mail module
cannot send to (one it would now refuse at registration) still signs in but cannot reset its password
by mail; an admin can change the address.

## `organizations`

**Gives you:** tenancy. Every tenant model gets an `organization_id` column, every query and save
is confined to the caller's organization (named by the `X-Organization` header; change the name
with `ORGANIZATION_HEADER`), and another organization's record is `not_found`, never `forbidden`.
Registering creates an organization and makes the registrant its owner; roles are per
organization, and invitations bring in others.

**Needs:** `auth` (and so `database`).

With `organizations` **off**, models are plain tables with no `organization_id`, and a request
that carries the organization header is refused (422 `validation_error`, "organizations are not
enabled in this app"), so a client that expects tenancy never silently gets unscoped data.

### Turning organizations on later

If the project already has rows, switching `organizations` on is a data migration, not just a new
column. `panther migration:create` **refuses** (exit code 2) and points to the command that does
it:

```sh
panther organizations:backfill --name "Acme"
panther migration:run
```

`organizations:backfill --name NAME [--slug SLUG]` writes a migration that creates one
organization, puts every existing row and every user into it and makes the new column
`NOT NULL`. Each user becomes a member: a user with no app-wide roles becomes `member`, and a
user with several app-wide roles collapses to one (`owner` if held, else `admin`, else the first by name), which the migration
prints as it runs. The `user_roles` table is dropped. Review the generated migration before running it.

## `audit`

**Gives you:** one audit entry for every mutating action (create, update, any custom action),
whether it succeeded, was denied or failed, with the door (`rest` or `graphql`), the actor and the
record, in the `bast_audit_entries` table. Reads are not audited.

**Needs:** `database`. No settings.

## `jobs`

**Gives you:** background work. A `Job` is an action that is queued instead of run, and a worker
runs it later, outside the request. You get `Job.dispatch`, retries with backoff, a time limit,
progress reporting, a job status you can read over REST and GraphQL, recurring jobs declared in
`config/schedule.py`, and the `panther worker`, `panther scheduler`, `panther jobs:failed` and
`panther jobs:retry` commands.

**Needs:** nothing in `features` (add `database` if a job takes a record, and `auth` if jobs are
queued by signed-in users). With `QUEUE_DRIVER=redis` (the default) it needs `REDIS_URL` and
`pip install "Bast[jobs]"`. With `QUEUE_DRIVER=memory` it needs neither.

| Setting | Default | Meaning |
|---|---|---|
| `QUEUE_DRIVER` | `redis` | `redis` (shared by the app and its workers) or `memory` (this process only; nothing runs the jobs except `run_pending`) |
| `REDIS_URL` | none | for example `redis://localhost:6379/0`; kept secret in logs and errors |
| `JOB_STATUS_RETENTION` | `604800` | seconds a finished job's status can be read (seven days); at least `3600` when `config/schedule.py` has entries (startup refuses less) |
| `JOB_VISIBILITY_MARGIN` | `30` | seconds added to a job's time limit before a job nobody settled is handed out again |

Redis 7 (or Valkey 7 or 8), a single server: not a cluster.

### A job

```python
from bast import Context, Job

class ImportCustomers(Job):
    """Create customers from a list, reporting progress as it goes."""

    policy = "customers.import"
    timeout = 600      # seconds a run may take (default 300)
    retries = 2        # extra tries after a failure (default 3)

    async def handle(self, ctx: Context, customers: list[NewCustomer]) -> None:
        await ctx.progress(0, len(customers), "starting")
        for done, new in enumerate(customers, start=1):
            await Customer(name=new.name, email=new.email).save()
            await ctx.progress(done, len(customers), f"imported {new.name}")
```

A job is written like any other action: a docstring, a `policy`, and `handle(self, ctx, ...)` with
typed inputs. Its policy applies and every attempt writes an audit entry (the door is `job`). No
door serves it: the only way in is `dispatch`.

| Attribute | Default | Meaning |
|---|---|---|
| `queue` | `"default"` | the queue it waits in |
| `retries` | `3` | how many times a failed run is tried again |
| `backoff` | `5.0` | seconds before the first retry; retry *n* waits `backoff * 2**(n-1)`, at most an hour |
| `timeout` | `300.0` | seconds a run may take; then it is cancelled and counts as failed (`TimeoutError`) |

`delay` and `actor` are `dispatch`'s own arguments, so a job cannot take inputs with those names
(Bast refuses the class with `ImportCustomers.handle cannot take delay: dispatch() uses those
names`).

### Queueing a job

```python
job_id = await ImportCustomers.dispatch(customers=rows)            # as soon as a worker is free
job_id = await ImportCustomers.dispatch(customers=rows, delay=60)  # not before 60 seconds from now
```

`dispatch` returns the job's id. What happens depends on where you call it:

- **Inside an action** (or `bast.context()`): the inputs are checked now (`InvalidInput`, nothing
  queued) and so is the job's policy, for the caller (`PolicyDenied`, nothing queued). The job
  runs as that same actor, in that same organization, and is queued only after the action
  commits: if the action rolls back, the job never existed. A read-only action (`mutates = False`)
  cannot queue a job that writes: `dispatch` raises `ConfigurationError: lookup_customer is
  read-only: it cannot queue import_customers, which mutates`, nothing is queued, and the action
  is audited `failed` like any refused write. It may queue a job that is itself `mutates = False`.
- **Outside any context** (a script): the job is queued at once and runs as a system actor named
  `dispatch`, in no organization, or as the `actor=` you pass. Its policy is checked when it runs.
- **In an event handler**: handlers run with no context, so a job dispatched there is "outside any
  context": it runs as the system actor `dispatch`, which holds every role, in no organization,
  not as the user whose action raised the event. If the job should act for that user, wrap the
  dispatch in `bast.context(actor=...)` in the handler, or pass `actor=`.

`delay` must be a finite number of seconds, 0 or more (anything else is `InvalidInput`).

If Redis cannot be reached at the moment a committed action tries to queue its job, the failure is
logged (`Could not queue job NAME (id ID) on queue 'default': ConnectionError`) and the job is
lost. The action has already committed.

### Running jobs

```sh
panther worker                          # serves the "default" and "mail" queues, 4 jobs at once
panther worker --queue emails --queue default --concurrency 8
```

With no `--queue` a worker serves `default` and `mail` (the queue of the `mail` feature); `--queue`
can be repeated (earlier queues are served first) and replaces both; `--concurrency` is 1 to 256 (default
4). The worker prints `Worker serving default, mail (concurrency 4)` to stderr, then one line per
finished job on stdout:

```text
import_customers 7rQ2xk0V3m9uYb1HcPzE_A succeeded attempts=1
```

`SIGTERM` or `SIGINT` stops it: it stops taking jobs and waits for the running ones. A second
signal quits at once. If Redis cannot be reached at start, it stops with `Could not reach Redis:
ConnectionError (details withheld: they may contain the Redis URL)`. If Redis goes away while it
is running, it logs the error by class name and keeps trying.

Run as many workers as you like, on as many hosts as you like: a job is handed to one worker at a
time. A job handed to a worker that dies or hangs is handed out again once its `timeout` plus
`JOB_VISIBILITY_MARGIN` has passed.

Before each run, the worker looks the actor up again. If the user was deleted, deactivated or has
left the organization, the job does not run.

### What becomes of a job

| Outcome | State | Retried? |
|---|---|---|
| it returns | `succeeded` | |
| it raises an error (a timeout too) | `retrying`, then `failed` once the retries are used | yes, with backoff |
| its policy refuses the actor, or the actor is gone | `denied` | no |
| its inputs no longer validate, or a record it names is gone | `failed` | no |
| it hits a configuration error (for example a job that is `mutates = False` writes), or the actor cannot be looked up in this app | `failed` (`ConfigurationError`) | no: retrying cannot fix configuration |
| a feature it `requires` is off in the worker's app | `failed` (`ConfigurationError`), never run; audited as the system actor `jobs` | no: retrying cannot fix configuration |
| its signature is missing or wrong | `failed` (`EnvelopeRejected`) | no, and it is never run |

A job that is `failed` or `denied` is **parked**: set aside, not run again. List the parked jobs
and queue one again once the cause is fixed:

```sh
panther jobs:failed [--limit N]     # ID NAME STATE ERROR ATTEMPTS FINISHED, or "No parked jobs"
panther jobs:retry JOB_ID           # "Queued JOB_ID again with its attempts reset"
```

`jobs:retry` of an id that is not parked says `No parked job with that id`. Both commands read the
Redis queue, so they refuse `QUEUE_DRIVER=memory`.

The `ERROR` is always the class name (`TimeoutError`, `PolicyDenied`), never the message, since a
message can hold anything the job saw.

### Progress and status

Inside a job, `await ctx.progress(done, total=None, note=None)` records how far it has got.
Anywhere else it raises `ConfigurationError: progress is only available inside a running job`.

Anyone who may read a job can ask for its status with its id:

```sh
curl -s localhost:8000/api/jobs/status -H "Authorization: Bearer $TOKEN" -H "X-Organization: 1" \
  -H 'content-type: application/json' -d '{"job_id": "7rQ2xk0V3m9uYb1HcPzE_A"}'
```

```graphql
{ jobStatus(jobId: "7rQ2xk0V3m9uYb1HcPzE_A") }
```

```json
{"id": "7rQ2xk0V3m9uYb1HcPzE_A", "name": "import_customers", "state": "running", "attempts": 1,
 "done": 40, "total": 100, "note": "imported Grace", "error": null,
 "created_at": "2026-12-03T10:00:00Z", "finished_at": null}
```

`state` is `queued`, `running`, `retrying`, `succeeded`, `failed` or `denied`. The status never
shows the job's inputs, its queue or who queued it. Over GraphQL the whole status comes back as one
JSON value.

Who may read it:

- **without `auth`**: anyone who holds the job id;
- **with `auth`**: the actor that queued it (same type, id and organization), unless a system or
  anonymous actor queued it;
- **with `organizations`**: also an owner or admin of the job's organization (policy `jobs.view`).
  `jobs.view` is built in and cannot be overridden by your own policies.

Every refusal, an unknown id and an expired status all answer the same `not_found`, so nobody
learns which ids exist. A finished status can be read for `JOB_STATUS_RETENTION` seconds.

### Tests and scripts

With `QUEUE_DRIVER=memory` the queue lives in the process that dispatches, and nothing runs until
you say so:

```python
from bast.jobs import run_pending

await ImportCustomers.dispatch(customers=rows)
ran = await run_pending()          # runs every due job, returns how many
```

`run_pending` raises `QueueUnavailable` when the queue keeps failing, rather than answering "0 jobs"
for a queue it could not reach.

### Signed jobs, and rotating `APP_KEY`

With `APP_KEY` set, every queued job is signed (HMAC-SHA256, with a key derived from `APP_KEY`), and
the worker refuses a job whose signature is missing or wrong. Someone who can write to your Redis
but does not hold `APP_KEY` cannot change who a job runs as or what it is given. They can still
copy a job they have seen and queue it again (there is no nonce or expiry), and it runs again as
the same actor, as long as that actor is still valid.

**Rotating `APP_KEY` invalidates every job still waiting.** Each one is refused and parked as
`EnvelopeRejected`. Let the queue drain before you change the key, or queue the jobs again after.
`jobs:retry` does not help: the stored signature is for the old key.

Without `APP_KEY` (no `auth`), jobs are not signed and only system and anonymous actors exist.
**Anyone who can write to your Redis can then queue any job by hand and have it run as a system
actor, which holds every role** (the worker rebuilds a stored `system` actor without any check).
Keep that Redis private, or set `APP_KEY`. Job statuses are never signed, with or without it: they
tell `job_status` who may read a status, so write access to Redis already means reading every job
and its inputs.

### Retries, redelivery and time limits

A job is run at most `retries` + 1 times. A run that raises an ordinary error or times out is retried with backoff (a refused policy, a
missing record, invalid input or a configuration error parks it at once, as the table above says);
a worker that dies or hangs without settling the job gets it delivered again after its time limit
plus `JOB_VISIBILITY_MARGIN`, and that counts too: past the limit the job is parked as `failed`
with the error `AttemptsExhausted`, without running (see `panther jobs:failed`), and audited once:
a worker that hung on it and wakes after another worker parked it writes nothing. A failing run is
logged with its traceback at ERROR on the `bast.jobs` logger (the traceback can hold values, as
in the REST log; the job's inputs are never logged by Bast itself).

Delivery is at least once, so write jobs that can safely run twice. In particular, a job cancelled
at its time limit while its transaction is committing may already have committed: its attempt is
recorded as failed and the job is retried.

### Recurring jobs

Declare them in `config/schedule.py`, next to `config/app.py`, as a list named `schedule`.
The schedule is read from the same package as the features: `config` by default, or the one given
as `Bast(config_package="myshop.config")`. An app given `features=[...]` in code reads no schedule
unless it also passes `config_package` (so no `config/schedule.py` is imported from whatever
directory the process happens to start in).

```python
# config/schedule.py
from bast import Schedule, every_minutes, weekly

from myshop.jobs import SendWeeklySales, SweepExpired

schedule = [
    Schedule("weekly-sales", SendWeeklySales, weekly("mon", "07:00"), timezone="Europe/London"),
    Schedule("sweep", SweepExpired, every_minutes(10), inputs={"older_than_days": 30}),
]
```

Run `panther scheduler` next to the workers. It queues each entry's job whenever its cron matches;
a worker runs it like any other job. Each time an entry matches is a **fire**.

| Field | Meaning |
|---|---|
| `name` | unique; lowercase letters, digits, `_`, `.`, `-` (at most 64). Names the entry, its claims and its actor |
| `job` | the `Job` class |
| `cron` | five fields (minute hour day-of-month month day-of-week; `*`, lists, ranges and steps; `mon` and `jan` names; Vixie rules for day-of-month and day-of-week together), or a helper |
| `inputs` | the job's inputs, checked when the app starts (default none) |
| `timezone` | an IANA name such as `Europe/London` (default `UTC`) |
| `organization` | queue the job in this organization (needs `organizations`) |
| `per_organization` | queue one job in every organization (needs `organizations`); not together with `organization` |

The helpers return a cron string: `every_minutes(n)`, `hourly(minute=0)`, `daily(at="00:00")`,
`weekly(day, at="00:00")` (`"mon"` to `"sun"`) and `monthly(day=1, at="00:00")`. A bad entry (an
unknown job, a cron that does not parse, an unknown time zone, inputs the job refuses, a name
used twice, a field of the wrong type such as a helper passed uncalled (`daily` for `daily()`),
`inputs` that are not a mapping, an `organization` that is not a positive id, or a
`per_organization` that is not `True` or `False`) stops the app at start-up with a message naming
the entry, not at the first fire. `panther scheduler` also refuses to start when an entry's
`organization` does not exist, naming the entry and the id.

`panther scheduler` needs `QUEUE_DRIVER=redis`, like the worker, and refuses the memory driver. On
start it prints one line per entry (name, cron, time zone, next fire in UTC; `-` when it has none
within a year) and `Scheduler serving N entries` (`1 entry`) to stderr, then `queued NAME as job
ID` for each job it queues, as it queues it. With no entries it stops with `config/schedule.py has no entries: nothing to
schedule`; in an app that gives its features in code without a `config_package`, no schedule is
read, and it says so (`config/schedule.py was not read: ...`). `SIGTERM` or `SIGINT` stops it after
the current pass, or while it is still connecting to Redis at start (exit 0); a second signal quits
at once (exit 130). If Redis cannot be reached at start it stops with the same withheld-details
message as the worker.

**Once per fire.** The scheduler wakes every minute. For each fire it first claims it in Redis,
under the entry name and the fire's UTC minute (and the organization, for `per_organization`),
and only the scheduler that wins the claim queues the job. So running more than one scheduler is
safe, and is the way to keep fires going when one host is down: each fire is normally queued by
one of them. Claims last three hours: the 60-minute catch-up below plus two hours of allowance
for the schedulers' clocks to disagree. Keep the clocks of the hosts running schedulers within two
hours of each other (NTP does far better); further apart, a fire could be queued twice.

That is at most once, not exactly once:

- A scheduler that dies between claiming a fire and queuing it loses that fire.
- A queue that fails is logged and its claim released, and the next pass of the same scheduler
  tries that fire again (a minute later, and on each pass after, for as long as the fire is within
  the 60-minute catch-up); another scheduler may queue it first.
- If the queue fails after the job was in fact written (a timeout, for example), the claim is
  released too and the fire is tried again, but it is not queued twice: a fire's job id is derived
  from its claim (with a key derived from `APP_KEY`), and the queue refuses an id it already holds
  (waiting, running, parked, or finished with its status kept). Without an `APP_KEY` of at least
  32 bytes the ids are random, and in rare cases such a fire is queued again. The id is refused
  only while the job or its finished status is kept, so with a schedule `JOB_STATUS_RETENTION`
  must be at least `3600` (the catch-up hour): the app refuses to start with less. The retry is
  printed as `already queued NAME as job ID`. Write scheduled jobs so that a repeat is
  harmless, as with any job.
- Fires missed while no scheduler runs are not made up. A scheduler that starts part-way through a
  minute queues that minute's fires (it counts as running then), but none from before it started.
  A running scheduler that slept through some minutes (a stalled host, failed passes) catches up on
  at most the last 60 minutes, and logs a warning naming each entry and how many older fires it
  dropped (only fires that were never queued are counted).

**One entry never holds up another.** Each pass runs the entries side by side, each with up to 50
seconds of its own. An entry whose organizations cannot be read, or whose claims or queue fail, is
logged (`schedule entry 'NAME': skipped this pass`, with the error's class only) and tried again
next pass; the other entries carry on. Each read of organization ids is bounded by the time left in
the entry's 50 seconds: a read that hangs is logged as `skipped this pass (TimeoutError)`, and the
scheduler keeps its once-a-minute passes (the hung read gets half a second to clean up, then
finishes in the background, so even a database that stops answering cannot hold the pass). A `per_organization` entry reads the organization ids 1,000
at a time and queues up to 32 of its jobs at once; if it runs out of time it logs that and the next
pass carries on where the claims show it stopped.

**Daylight saving.** Fires follow the entry's time zone. A local time that does not exist (clocks
going forward) never fires: in `Europe/London`, `30 1 * * *` skips the March night the clocks jump
from 01:00 to 02:00. A local time that happens twice (clocks going back) fires once if the hour is
fixed (the same entry fires once the October night 01:30 comes round twice), and in both passes if
the hour field starts with `*` (`hourly`, `every_minutes`, `*/15 * * * *`), so a frequent entry
never goes quiet for an hour. Use `UTC` when a schedule must not move.

**Who runs it.** A scheduled job runs as the system actor `schedule:<name>` (`schedule:weekly-sales`),
which holds every role, so the job's policy passes; the audit trail names it. With `organization`
or `per_organization` it runs in that organization (a job per organization, for the second);
otherwise in none. Nobody queued it, so with `auth` on its status is readable only by owners and
admins (holders of `jobs.view`) of the job's organization. A scheduled job that has no organization
therefore has no reader through `job_status`; have it write what you need to read.

## `mail`

**Gives you:** outgoing mail through named mailers: invitations and password resets, and
`bast.mail.send` for your own messages. Your code never names a provider; configuration does.

**Needs:** nothing to start: `MAIL_MAILER` defaults to `console`, which records messages and logs
their recipients and subject (never the body) and delivers nothing. Real delivery needs a mailer
(below) and a from address. With `jobs` on as well, it needs `APP_KEY` (at least 32 bytes): queued
mail is signed and encrypted with it (see [Retries](#retries-jobs-and-the-mail-queue)).

### Sending

```python
from bast.mail import Attachment, send

await send("ada@example.com", "Welcome", "Hello Ada")
await send(
    ["a@example.com", "b@example.com"],
    "Your receipt",
    "Thanks for your order.",             # the text body; html="<p>..</p>" for an HTML one, or both
    html="<p>Thanks for your order.</p>",
    cc=["accounts@example.com"], bcc=[], reply_to=["help@example.com"],
    attachments=[Attachment("receipt.pdf", pdf_bytes, "application/pdf")],
    headers={"X-Order": "1042"}, tags={"campaign": "receipts"},   # tags: provider metadata, may be ignored
    mailer="billing",                      # a named mailer; the default (MAIL_MAILER) without it
    sender="Shop <orders@example.com>",    # overrides the mailer's from address
)
```

A message needs a recipient and at least one body. `send` raises `InvalidInput` (naming the field,
never the value) for a bad address, a line break in a header or no body, and `ConfigurationError`
for an unknown mailer; both before anything is sent. Inside an action `send` returns at once and the
message goes out once the action commits: never for a rolled-back action, never while it holds a
database transaction. Outside an action it goes out now.

### Mailers

A mailer is a transport plus its default from address. Without `config/mail.py`, `MAIL_MAILER`
names one built-in transport, configured from the environment:

| `MAIL_MAILER` | Needs | Optional |
|---|---|---|
| `console` (default) | nothing | |
| `memory` | nothing (keeps messages for tests) | |
| `smtp` | `MAIL_HOST`, `MAIL_FROM_ADDRESS` | `MAIL_PORT` (587), `MAIL_USERNAME`, `MAIL_PASSWORD` |
| `mailgun` | `MAILGUN_DOMAIN`, `MAILGUN_SECRET`, `MAIL_FROM_ADDRESS`; `pip install "Bast[mailgun]"` | `MAILGUN_ENDPOINT` (`https://api.mailgun.net`; the EU is `https://api.eu.mailgun.net`) |
| `resend` | `RESEND_KEY`, `MAIL_FROM_ADDRESS`; `pip install "Bast[resend]"` | |
| `ses` | `SES_REGION`, `MAIL_FROM_ADDRESS`; `pip install "Bast[ses]"`; credentials: `SES_KEY` + `SES_SECRET` (both), or AWS's credential chain (see below) | `SES_PROFILE` (an `~/.aws` profile for the chain) |

`MAIL_FROM_ADDRESS` is the default from address. A delivering mailer with no from address, a
from address that is not an address (`shop@example.com` or `Shop <shop@example.com>`; checked by
the same rule as every recipient), a missing credential or a missing extra stops startup with a
message naming what to set or install. An empty value counts as unset.

For several mailers, a custom one, or per-mailer options, add `config/mail.py`. It defines
`mailers`, a dict of name to options; `transport` is required, `from` is that mailer's from address
(else `MAIL_FROM_ADDRESS`), and the rest are the transport's options. `MAIL_MAILER` then names the
default among them.

```python
import os

mailers = {
    "console": {"transport": "console"},
    "mailgun": {"transport": "mailgun", "domain": "mg.example.com", "secret": os.environ["MAILGUN_SECRET"],
                "from": "Shop <shop@example.com>"},
    "smtp": {"transport": "smtp", "host": "smtp.example.com", "port": 587,
             "username": "shop", "password": os.environ["SMTP_PASSWORD"], "from": "shop@example.com"},
    "main": {"transport": "failover", "mailers": ["mailgun", "smtp"]},   # try mailgun, then smtp, each from its own address
}
```

Options by transport (each also takes `timeout`, in seconds, default 30, except `console`, `memory` and `failover`):

| Transport | Options |
|---|---|
| `console`, `memory` | none |
| `smtp` | `host` (required), `port` (587), `username`, `password` |
| `mailgun` | `domain`, `secret` (required), `endpoint` |
| `resend` | `key` (required), `endpoint` |
| `ses` | `region` (required); `key` and `secret` (both or neither), `token` (a session token), `profile` (with neither key nor secret), `endpoint` |
| `failover` | `mailers`: the list of mailer names to try, in order |

An `endpoint` (and `MAILGUN_ENDPOINT`) must be an `https://` URL; plain `http://` is accepted only
for this machine (`localhost`, `127.0.0.0/8`, `::1`: a local fake), and anything else stops startup,
since the API key or signature would travel in the clear.

SMTP uses implicit TLS on port 465, STARTTLS whenever the server offers it, and refuses to send
credentials over a connection without TLS. SES is called through the SES v2 API over `httpx`;
signing is Bast's own, and aiobotocore is used only to find AWS credentials (when no static keys are
given). Mailgun and Resend need only `httpx`.

SES credentials: with `SES_KEY` and `SES_SECRET` (a mailer's `key` and `secret`) Bast signs with
those. With neither, it reads AWS's standard credential chain through aiobotocore (installed by
`Bast[ses]`): the `AWS_ACCESS_KEY_ID` family of environment variables, the `~/.aws` profile named
by `SES_PROFILE` (a mailer's `profile`; else `AWS_PROFILE` or `default`), SSO, web-identity roles
(IRSA) and the EC2, ECS or Lambda role. Credentials that expire (roles, SSO) are re-read when they
near expiry, so a long-running app keeps signing with current ones; nothing is cached beyond what
aiobotocore itself refreshes. Precedence: static keys, then `SES_PROFILE` (botocore then ignores
the `AWS_*` key variables for that profile), then the default chain; a profile together with static
keys stops startup. Like the HTTP clients, the SES transport is used from one event loop at a time.
If the chain finds nothing at send time (a metadata lookup that failed quietly) the send is
retryable, not permanent. At startup Bast resolves the chain once and refuses to start,
naming `SES_KEY`/`SES_SECRET` or an AWS profile or role, if it finds nothing; that check gives up
after 10 seconds, so an instance-metadata lookup that stalls off AWS cannot hang startup. Secret
keys and session tokens never appear in an error, a log line or a `repr` (an access key ID may, when
SES quotes it: it identifies the key and is not a secret). A `failover` mailer tries each
listed mailer in turn and moves on after any failure; if all fail, the error is retryable when any
failure was retryable, else permanent. Each member sends from its own mailer's address (its `from`,
else `MAIL_FROM_ADDRESS`), since a backup provider would refuse the first one's verified sender; a
message's own `sender` overrides that for every member. The failover's own `from` (else
`MAIL_FROM_ADDRESS`) is only a fallback for a member without one, so a failover whose members all
have a `from`, as in the example above, needs no `MAIL_FROM_ADDRESS`. A failover that names itself,
an unknown mailer or forms a cycle stops startup.

### Retries: jobs and the `mail` queue

Without the `jobs` feature, mail is sent after the commit, in the request: a slow provider shows up
as request latency, and a failed send is logged (recipient count and subject, never the body), not
raised. With `jobs` on, every message is queued as a `mail.send` job on the `mail` queue and a
worker sends it, so the request never waits on a provider, and a failure is retried with backoff
(up to 5 retries, starting at 30 seconds). `panther worker` serves `default` and `mail` unless you
pass `--queue`, which replaces both: `panther worker --queue default` leaves mail unsent, and
`panther worker --queue mail` runs a worker for mail alone. Nothing sends queued mail but a worker.

A failure is either:

- **Retryable**: a network error, a timeout, HTTP 429 or 5xx, an SMTP 4xx reply (greylisting
  included). The job is tried again, and a failover mailer moves on to the next mailer.
- **Permanent**: a refused recipient or sender, bad credentials, any other HTTP 4xx, an SMTP 5xx
  reply. The job is parked at once, with no retries; `panther jobs:failed` lists it.

A message whose attachments total more than 10 MiB (`MAX_QUEUED_ATTACHMENT_BYTES`) is refused with
`InvalidInput` when `jobs` is on, because it travels base64-encoded in the job. Sent directly, Bast
sets no cap (the provider has its own). If Redis is down at the moment a committed action queues
its mail, the failure is logged and the mail is lost, as for any job.

What is never logged: a body, an attachment, an API key, a password, a secret access key or
session token, a URL holding credentials, or a raw response body. An AWS access key ID can appear
when SES echoes it in an error: it is an identifier, not a secret. A log line holds at most the recipients and the subject, and an HTTP
provider's failure line names the provider, the HTTP status and the provider's error code. It can also carry a short excerpt
of the provider's own JSON error text, capped at 200 characters with known keys and secrets masked.

Three things to know about queued mail. Mail jobs are not audited (`mutates = False`): sending mail
changes no data, the action that sent it is audited, and an audit row would store reset tokens.
The queued message is encrypted: the job's inputs are the mailer's name and the message (body,
addresses, attachments) as AES-256-GCM ciphertext under a key derived from `APP_KEY`, so someone who
can read Redis cannot read a reset token or a body, and a parked mail job keeps only ciphertext. A
ciphertext that does not decrypt parks the job at once, with no retries. And so `mail` with `jobs`
needs `APP_KEY` (at least 32 bytes; `panther generate:key`) and `Bast[jobs]` (which installs
`cryptography`): startup stops without them. Rotating `APP_KEY` leaves queued mail unreadable as
well as unsigned, so drain the `mail` queue first.

### Writing a transport

A transport is one small class (`bast.mail.Transport`): `async send(message, *, sender) -> Sent`
and `async close()`. It returns `Sent(provider_id=...)` on success and raises
`RetryableMailError` or `PermanentMailError` for a failure, never a return value.

```sh
panther create:mailer Postmark
```

writes `mailers/postmark.py`, a `PostmarkTransport` and a `make_postmark_transport(options)`
factory, and `tests/test_postmark_mailer.py` (plus an empty `tests/__init__.py` when there is none,
so plain `pytest` can import `mailers`). The generated transport records messages in memory,
so its test passes as generated; replace the marked TODO in `send` with the provider calls and
keep the test passing. The generated test needs `pytest` and `pytest-asyncio` in the project. The test is a subclass of `bast.mail.testing.TransportContract`, the same
suite the built-in transports pass: it checks every part of a message is delivered, that the two
failure kinds raise the right errors, that the message is not mutated, that ten concurrent sends
work, and that `close` can be called twice. It needs a fake backend for your provider (the
`make_transport`, `make_failing_transport`, `delivered` and `delivered_senders` hooks).
`create:mailer` never overwrites a file, and refuses the built-in names.

To use it, make the name available and name it in `config/mail.py` (`"transport": "postmark"`):

- in your app: `register_transport("postmark", make_postmark_transport)`
  (`from bast.mail import register_transport`), before `Bast(...)` is created: the mailers are built,
  and their transports looked up by name, when the app is; or
- from a package: declare an entry point in the group `bast.mail.transports` in its
  `pyproject.toml`, and installing the package makes the name available with no change to the app:

  ```toml
  [project.entry-points."bast.mail.transports"]
  postmark = "bast_mail_postmark:make_postmark_transport"
  ```

Names resolve in that order: registered, built-in, entry point. An entry point never replaces a
built-in name (a package cannot take over `smtp`); `register_transport` can, since it is your own
code. A transport must work from any event loop, one after another (the app's, a worker's).

### Password reset and unmailable addresses

Mail checks every address by one rule, and the `Email` input type used by registration and
invitations uses it too, so every address Bast accepts can be mailed. See the password reset note
under [`auth`](#auth).

## The `panther` command

| Command | Does | Needs |
|---|---|---|
| `panther new NAME` | create a project (no features on, a fresh `APP_KEY` in `.env`) | |
| `panther generate:key [--force]` | write a new `APP_KEY` into `.env` | |
| `panther create:model NAME` | write `models/<name>.py` | |
| `panther create:action NAME` | write `actions/<name>.py` and its policy stub | |
| `panther create:policy NAME` | write `policies/<name>.py` | |
| `panther create:mailer NAME` | write `mailers/<name>.py` (a mail transport) and its test | |
| `panther migration:create -m MSG` | write a migration for the model changes | `database` |
| `panther migration:run [--to REV]` | apply migrations | `database` |
| `panther migration:rollback` | undo the latest migration | `database` |
| `panther migration:reset [--yes]` | undo every migration | `database` |
| `panther run [--host H] [--port P] [--reload]` | serve with Granian | |
| `panther users:grant EMAIL ROLE [--organization SLUG]` | give a user a role | `auth` |
| `panther worker [--queue NAME ...] [--concurrency N]` | run queued jobs until stopped | `jobs`, `QUEUE_DRIVER=redis` |
| `panther scheduler` | queue the recurring jobs of `config/schedule.py` until stopped | `jobs`, `QUEUE_DRIVER=redis` |
| `panther jobs:failed [--limit N]` | list parked jobs | `jobs`, `QUEUE_DRIVER=redis` |
| `panther jobs:retry JOB_ID` | queue a parked job again | `jobs`, `QUEUE_DRIVER=redis` |
| `panther organizations:backfill --name NAME [--slug SLUG]` | migration for turning organizations on with data | `organizations` |

The app comes from `--app module:attr` or the `APP_MODULE` environment variable, default
`app:app` (`attr` may be a `Bast` instance or a factory that returns one). A command whose
feature is off exits with code 2 and says which feature to add to `config/app.py`. `bast` is a
deprecated alias of `panther`.

## Not here yet

Only the six features above exist. File storage, notifications and reports are planned but not built.
