# Logging and health checks

This page says what Bast logs, how to see those logs, what the `/health` endpoint does and does not
tell you, and what to watch in production.

Bast uses Python's standard `logging` module and nothing more. It has no structured (JSON) logging,
no metrics endpoint and no tracing. If you need those, add them in your own code or your platform;
anything that reads Python log records, or watches your processes, works with Bast.

## Loggers

Every logger Bast writes to is named under `bast`. Because they form a tree, configuring `bast`
configures them all, and you can set one subtree (`bast.jobs`) on its own.

| Logger | What it records |
|---|---|
| `bast` | Start-up warnings: no `config/app.py` found (so every feature is off), or `DATABASE_URL` set with the `database` feature off. Also a shutdown callback that failed. |
| `bast.rest` | A server error (5xx) from a REST request, with its traceback, and a request answered 503 because the database was busy (a lock wait timed out). |
| `bast.graphql` | An unhandled error in a GraphQL operation or field, with its traceback. |
| `bast.pipeline` | An audit entry that could not be written, and a follow-up of a failed action that failed. |
| `bast.events` | An event handler that raised. |
| `bast.database` | The start-up warning that `DATABASE_LOCK_TIMEOUT` is not set (PostgreSQL and SQL Server), other database warnings, and a request session that failed to close. |
| `bast.auth` | A password-reset mail that could not be queued. |
| `bast.mail` | A message that could not be sent, and (with the `console` mailer) each message it would have sent, at `INFO`. |
| `bast.storage` | The start-up warning that `APP_URL` is still the default, and a disk that failed to close. |
| `bast.jobs` | Worker and scheduler trouble: a job that could not be reserved or reported, a schedule entry that was skipped or not queued, a job handed out again. |

The clients never see these details. A server error is answered with the fixed message
`Internal server error` (code `internal_error`) and the real error goes to `bast.rest` or
`bast.graphql`. When a user reports a 500, the log is where the cause is.

!!! warning "Tracebacks are sensitive"
    A logged traceback can name your tables, paths and values. Keep application logs somewhere
    only your team can read, and do not send them to a third party without thinking about what is
    in them.

## Configure logging

Bast installs no handler. With no logging configuration, Python prints records at `WARNING` and
above, from any logger, to standard error, and drops `INFO`. That is enough to see server errors,
but with no timestamp and no level filtering.

Configure logging in `app.py`, before the `Bast(...)` object is built, so that it applies to every
process that imports the app: the server, the workers and the scheduler.

```python
# app.py
import logging.config

from bast import Bast

logging.config.dictConfig(
    {
        "version": 1,
        # Keep Granian's own loggers: it prints the "[INFO] Listening at" lines.
        "disable_existing_loggers": False,
        "formatters": {
            "plain": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"},
        },
        "handlers": {
            "stderr": {"class": "logging.StreamHandler", "formatter": "plain"},
        },
        "loggers": {
            "bast": {"level": "INFO", "handlers": ["stderr"], "propagate": False},
        },
    }
)

app = Bast(modules=["models", "policies", "actions"])
```

With that in place, a server error looks like this in the output of `panther run` (this one was
produced by pointing `DATABASE_URL` at a directory that does not exist and calling the login
route; the traceback that follows the first line is cut):

```text
2026-12-05 00:47:42,780 ERROR bast.rest Unhandled error in action login
Traceback (most recent call last):
  ...
```

The client received `{"error":{"code":"internal_error","message":"Internal server error","details":null}}`
with status 500.

Send the output to your platform. Under a process manager or a container runtime, standard error is
collected for you. To log in JSON, give `dictConfig` a JSON formatter class from a package you
choose; Bast does not ship one.

`panther worker` and `panther scheduler` also print to the console on purpose, apart from logging:
the worker prints one line to standard output for each job it finishes
(`<name> <id> <state> attempts=<n>`, never the inputs) and the scheduler one line for each job it
queues. Keep that output; it is your record of what ran.

## The health endpoint

`GET /health` always exists, needs no authentication and returns:

```http
HTTP/1.1 200 OK
content-type: application/json

{"status":"ok"}
```

It is a **liveness check only**. It returns `200` as long as the process is accepting requests. It
does not query the database, does not ping Redis, and does not look at workers, the scheduler, the
mail provider or the storage disk. An app whose database is down still answers `/health` with `200`,
and so does a process that starts with an unreachable database: starting does not require it.

Use it to answer "is this process up and serving?": for a load balancer's health check, a
container's liveness probe or an uptime monitor. Do not read it as "the service works". To know
that, watch for errors in your logs and proxy (below), or add a check of your own: a read-only
action over a cheap query, or a script that calls an authenticated route.

Bast has no `/ready` endpoint. A GraphQL schema with no queries gets a `health` field that returns
`ok`; it is only there so the schema is valid, and says nothing about the app.

## What to monitor

| Watch | How | Why |
|---|---|---|
| The app process is up | `GET /health` from the load balancer or an uptime monitor | A dead or hung process. |
| Server errors | The 5xx rate at your proxy, and `ERROR` records from `bast.rest` and `bast.graphql` | A bug, or a dependency (database, Redis) that is down. |
| 503 responses | The proxy's 503 count; `bast.rest` warnings about a busy database; `bast.rate_limits` warnings that the rate-limit store is unavailable | The database is holding locks longer than `DATABASE_LOCK_TIMEOUT`, or the [rate-limit store](../features/rate-limiting.md) is unreachable and a limit fails closed (the built-in sign-in limits do). Both carry a `Retry-After` header. The store outage is logged at most once a minute, not per request. |
| The worker is running | Your process manager's state for `panther worker`, and the console lines it prints for finished jobs | Queued jobs and mail run only while a worker is. A stopped worker is silent. |
| The scheduler is running | Your process manager's state for `panther scheduler` | Recurring jobs are only queued while it runs. |
| Failed jobs | `panther jobs:failed`, run on a schedule | A job that failed for good is parked and waits for a person. |
| Redis | Redis's own monitoring: memory, connections, whether it answers | The queue lives there. If it is down when an action queues a job after the commit, the job is lost and the failure is logged (`bast.jobs`). |
| Disk space for local storage | Your host's monitoring | A local disk is a directory on one host. |

### Failed jobs

A job that fails for good, or whose policy refuses it, is parked. It is not retried, and nothing
tells you unless you look. `panther jobs:failed` lists the parked jobs (it reads Redis, so it needs
`QUEUE_DRIVER=redis` and the same settings as the app):

```sh
panther jobs:failed
```

```text
No parked jobs
```

When something is parked it prints a header and one line per job:

```text
ID NAME STATE ERROR ATTEMPTS FINISHED
```

Run it from a scheduled task in your platform and alert when the output is anything but `No parked
jobs`. The `ERROR` column is the exception's class name, never its message. Find the cause in the
`bast.jobs` log (the worker logs the failure with its class, and the job's own logging says the
rest), fix it, and run `panther jobs:retry JOB_ID`. See [Jobs](../features/jobs.md).

!!! note "Not run for this page"
    The empty-list message and the header line are the ones the command prints (see
    [Commands](../cli/commands.md#jobsfailed)). They need a Redis server, and none was available
    when this page was written.

### What Bast does not watch for you

Bast has no queue-depth command, no per-job metrics and no alerting. A job's status can be read with
the `job_status` action (see [Jobs](../features/jobs.md)); statuses are kept for
`JOB_STATUS_RETENTION` seconds (seven days by default). For queue depth, use Redis's own tools.

## Related

- [Production checklist](checklist.md)
- [Deploying](../deploying.md)
- [The Panther CLI: `jobs:failed`](../cli/commands.md#jobsfailed)
- [Jobs](../features/jobs.md)
