# Scheduling

Scheduling runs a [job](jobs.md) on a clock: every ten minutes, every Monday at seven, on the first of
the month. It is part of the `jobs` feature, not a feature of its own: you declare recurring jobs in
`config/schedule.py`, run `panther scheduler` next to your workers, and the scheduler queues each
job when its cron matches. A worker then runs it like any other job.

Use it for sweeps, reports and reminders. Bast has no other way to run something on a clock: there
is no in-app timer, and no cron daemon is started for you.

## Turning it on

Turn on `jobs` ([how](jobs.md#turning-it-on)) with `QUEUE_DRIVER=redis`: `panther scheduler`, like the
worker, refuses the memory driver. Then add `config/schedule.py` beside `config/app.py`. It needs
no other setting, but `JOB_STATUS_RETENTION` must be at least `3600` once the file has entries
(start-up refuses less: `JOB_STATUS_RETENTION must be at least 3600 seconds (the scheduler's
catch-up hour) when config/schedule.py has entries; it is 60`).

Run both, beside the app:

```sh
panther worker          # runs the jobs
panther scheduler       # queues them when their cron matches
```

## A basic example

The shop queues `CountPendingOrders` at the top of every hour, once for each organization. The job:

```python title="examples/shop/actions.py"
--8<-- "examples/shop/actions.py:schedule-count-pending"
```

and its schedule:

```python title="examples/shop/config/schedule.py"
--8<-- "examples/shop/config/schedule.py:schedule-entry"
```

## Recurring jobs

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
| `cron` | five fields (minute hour day-of-month month day-of-week; `*`, lists, ranges and steps; `mon` and `jan` names; Vixie rules for day-of-month and day-of-week together), or a helper. A cron that can never fire, such as `0 0 30 2 *` (no February has a 30th), stops the app at startup; a leap day (`0 0 29 2 *`) is accepted |
| `inputs` | the job's inputs, checked when the app starts (default none) |
| `timezone` | an IANA name such as `Europe/London` (default `UTC`) |
| `organization` | queue the job in this organization (needs `organizations`) |
| `per_organization` | queue one job in every organization (needs `organizations`); not together with `organization` |

### Cron helpers

The helpers return a cron string: `every_minutes(n)`, `hourly(minute=0)`, `daily(at="00:00")`,
`weekly(day, at="00:00")` (`"mon"` to `"sun"`) and `monthly(day=1, at="00:00")`. What they return:

```text
every_minutes(10) -> */10 * * * *      daily("08:30")  -> 30 8 * * *
hourly()          -> 0 * * * *         weekly("mon", "07:00") -> 0 7 * * 1
hourly(15)        -> 15 * * * *        monthly(15, "02:00")   -> 0 2 15 * *
daily()           -> 0 0 * * *         monthly()              -> 0 0 1 * *
```

### Mistakes stop the app at start-up

A bad entry (an unknown job, a cron that does not parse, an unknown time zone, inputs the job refuses,
secret inputs in an app without a usable `APP_KEY`, a name used twice, a field of the wrong type such
as a helper passed uncalled (`daily` for `daily()`), `inputs` that are not a mapping, an `organization` that is not a positive id, or a
`per_organization` that is not `True` or `False`) stops the app at start-up with a message naming
the entry, not at the first fire:

```text
config/schedule.py: schedule entry 'a': cron '61 * * * *' is not valid: invalid minute field '61': '61' is outside 0-59
config/schedule.py: schedule entry 'b': unknown time zone 'Mars/Base'
config/schedule.py: schedule entry 'c': cron must be a string (five fields, or a helper such as daily("06:00")), got <function daily ...>
config/schedule.py: schedule entry 'd': per_organization needs the 'organizations' feature: add it to features in config/app.py
config/schedule.py: schedule entry 'a': the name is used more than once
```

`panther scheduler` also refuses to start when an entry's `organization` does not exist, naming the
entry and the id.

## The scheduler process

`panther scheduler` needs `QUEUE_DRIVER=redis`, like the worker, and refuses the memory driver. On
start it prints one line per entry (name, cron, time zone, next fire in UTC; `-` when it has none
within a year) and `Scheduler serving N entries` (`1 entry`) to stderr, then `queued NAME as job
ID` for each job it queues, as it queues it. With no entries it stops with `config/schedule.py has no entries: nothing to
schedule`; in an app that gives its features in code without a `config_package`, no schedule is
read, and it says so (`config/schedule.py was not read: ...`). `SIGTERM` or `SIGINT` stops it after
the current pass, or while it is still connecting to Redis at start (exit 0); a second signal quits
at once (exit 130). If Redis cannot be reached at start it stops with the same withheld-details
message as the worker.

### Once per fire

The scheduler wakes every minute. For each fire it first claims it in Redis,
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

### One entry never holds up another

Each pass runs the entries side by side, each with up to 50
seconds of its own. An entry whose organizations cannot be read, or whose claims or queue fail, is
logged (`schedule entry 'NAME': skipped this pass`, with the error's class only) and tried again
next pass; the other entries carry on. Each read of organization ids is bounded by the time left in
the entry's 50 seconds: a read that hangs is logged as `skipped this pass (TimeoutError)`, and the
scheduler keeps its once-a-minute passes (the hung read gets half a second to clean up, then
finishes in the background, so even a database that stops answering cannot hold the pass). A `per_organization` entry reads the organization ids 1,000
at a time and queues up to 32 of its jobs at once; if it runs out of time it logs that and the next
pass carries on where the claims show it stopped.

### Daylight saving

Fires follow the entry's time zone. A local time that does not exist (clocks
going forward) never fires: in `Europe/London`, `30 1 * * *` skips the March night the clocks jump
from 01:00 to 02:00. A local time that happens twice (clocks going back) fires once if the hour is
fixed (the same entry fires once the October night 01:30 comes round twice), and in both passes if
the hour field starts with `*` (`hourly`, `every_minutes`, `*/15 * * * *`), so a frequent entry
never goes quiet for an hour. Use `UTC` when a schedule must not move.

### Who runs it

A scheduled job runs as the system actor `schedule:<name>` (`schedule:weekly-sales`),
which holds every role, so the job's policy passes; the audit trail names it. With `organization`
or `per_organization` it runs in that organization (a job per organization, for the second);
otherwise in none. Nobody queued it, so with `auth` on its status is readable only by owners and
admins (holders of `jobs.view`) of the job's organization. A scheduled job that has no organization
therefore has no reader through `job_status`; have it write what you need to read.

## Security considerations

- **A scheduled job holds every role.** Its actor is a system actor, so its policy always passes.
  Check inside the job what it may touch, and keep `inputs` free of secrets (they sit in the app's
  code and in the queue).
- **Set `APP_KEY`.** It signs the queued job and derives the fire's job id, which stops a retried fire
  from being queued twice.
- **Keep scheduler hosts' clocks close** (within two hours; NTP does far better), or a fire could be
  queued twice.

## Limitations

- At most once per fire, and not made up when no scheduler runs; catch-up is at most 60 minutes.
- Resolution is one minute: nothing runs more often than every minute.
- Redis only: no scheduling with `QUEUE_DRIVER=memory`.
- Entries are code, read at start-up: change the schedule, restart the app, workers and scheduler.
- A scheduled job that has no organization has no reader through `job_status`.
- Seconds in a cron are not supported (five fields).
- No run-now, pause or history command: use [`panther jobs:failed`](jobs.md#what-becomes-of-a-job) for parked runs.

## Common errors

| Message | Cause and fix |
|---|---|
| `config/schedule.py: schedule entry 'NAME': cron '...' is not valid: ...` | the cron does not parse; fix the field it names |
| `config/schedule.py: schedule entry 'NAME': unknown time zone '...'` | use an IANA name such as `Europe/London` |
| `config/schedule.py: schedule entry 'NAME': the name is used more than once` | entry names must be unique |
| `config/schedule.py: schedule entry 'NAME': JOB takes a secret input: set APP_KEY ...` | the entry's inputs carry a secret (a hidden field or a `SecretStr`), which is queued encrypted: set `APP_KEY` ([secret inputs](jobs.md#secret-inputs)) |
| `config/schedule.py: schedule entry 'NAME': per_organization needs the 'organizations' feature: ...` | add `organizations`, or drop the option |
| `JOB_STATUS_RETENTION must be at least 3600 seconds (the scheduler's catch-up hour) when config/schedule.py has entries; it is N` | raise `JOB_STATUS_RETENTION` |
| `config/schedule.py has no entries: nothing to schedule` | add entries to `schedule` |
| `config/schedule.py was not read: ...` | the app gives its features in code without a `config_package`; pass one |
| `Could not reach Redis: ConnectionError (details withheld: they may contain the Redis URL)` | start Redis, check `REDIS_URL` |
| `schedule entry 'NAME': skipped this pass` (log) | its organizations, claims or queue failed this minute; it is tried again next pass |

## Settings

Scheduling has no setting of its own. It uses the `jobs` settings: `QUEUE_DRIVER=redis`,
`REDIS_URL`, `APP_KEY` (for the fire ids), and `JOB_STATUS_RETENTION` (at least `3600`). See
[Jobs: Settings](jobs.md#settings).

## Related

- Reference: [`bast.jobs`](../reference/jobs.md) (`Schedule`, the cron helpers), [settings](../reference/settings.md).
- Guides: [schedule a recurring job](../how-to/recurring-job.md), [run a background job](../how-to/background-job.md).
- Concepts: [jobs](jobs.md), [how jobs are delivered](../architecture/jobs.md),
  [organizations](organizations.md) (`per_organization`).
