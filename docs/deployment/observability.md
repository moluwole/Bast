# Observability

This page says what Bast logs, how to get those logs as JSON, how to send traces and metrics to an
OpenTelemetry backend, what the `/health` and `/ready` endpoints tell you, and what to watch in
production.

Bast logs through Python's standard `logging` module. The JSON formatter and the log context filter are
always available: they need no feature and no extra. The opt-in `observability` feature, off until you
list it, adds the `/ready` endpoint, OpenTelemetry spans and metrics for jobs (with `jobs` on) and the
database pool gauge (with `database` on). Anything that reads Python log records, or watches your
processes, works with Bast with or without it.

## Turn it on

List the feature in `config/app.py` (or in `features=` when you build `Bast(...)`) and install the
`otel` extra, which adds `opentelemetry-api`:

```sh
pip install "Bast[otel]"
```

With `observability` on, Bast adds `GET /ready`; with `jobs` also on, it records a span and metrics for
every job a worker runs; with `database` also on, it reports the database pool's connections. Bast depends only on the OpenTelemetry **API**. Until your
app sets up an SDK (see [OpenTelemetry](#opentelemetry)), every span and metric is a no-op that goes
nowhere. With the feature off, Bast imports no OpenTelemetry code, adds no route and records nothing.

Listing the feature without the extra refuses to start, with a message that names the fix:

```text
ConfigurationError: 'observability' needs: pip install 'Bast[otel]'
```

The JSON log formatter does not need the feature or the extra: `bast.logging` uses only the standard
library, and it adds a trace id to a line only if your app has already imported OpenTelemetry.

!!! note "What comes later"
    A request id on every HTTP request, an HTTP span and request duration, and an action span and
    duration will arrive with Bast's request and action middleware. They do not exist yet: nothing
    here sets a `request_id`, and no HTTP or action instrument is recorded.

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
| `bast.health` | With `observability`: a `/ready` check that failed, as `Readiness check database failed: OperationalError` (the check's name and the exception's class, at `WARNING`). |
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
collected for you. For one JSON object per line, use Bast's own formatter, below.

## JSON logs

`bast.logging.JsonFormatter` writes each record as one JSON object on one line, and
`bast.logging.ContextFilter` adds what Bast knows about where the line was logged from. Use them
together in the same `dictConfig`, in `app.py` before `Bast(...)`:

```python
# app.py
import logging.config

from bast import Bast

logging.config.dictConfig(
    {
        "version": 1,
        "disable_existing_loggers": False,
        "filters": {"context": {"()": "bast.logging.ContextFilter"}},
        "formatters": {"json": {"()": "bast.logging.JsonFormatter"}},
        "handlers": {
            "stderr": {
                "class": "logging.StreamHandler",
                "formatter": "json",
                "filters": ["context"],
            },
        },
        "loggers": {
            "bast": {"level": "INFO", "handlers": ["stderr"], "propagate": False},
        },
    }
)

app = Bast(features=["observability", "database"])
```

The filter belongs on the **handler**, so it runs for records from every `bast.*` logger. Logging
from a script, inside `bast.context(actor=bast.system("seed"), org=None, label="seed")`, with
`log.info("seeding", extra={"rows": 3})` and then `log.exception("seed failed")` after a
`ZeroDivisionError`, printed these lines (the traceback's file path and line are shortened):

```text
{"time": "2026-12-05T10:43:54.420Z", "level": "INFO", "logger": "bast.demo", "message": "starting"}
{"time": "2026-12-05T10:43:54.420Z", "level": "INFO", "logger": "bast.demo", "message": "seeding", "action": "seed", "via": "internal", "actor_type": "system", "actor_id": "seed", "rows": 3}
{"time": "2026-12-05T10:43:54.421Z", "level": "ERROR", "logger": "bast.demo", "message": "seed failed", "action": "seed", "via": "internal", "actor_type": "system", "actor_id": "seed", "exc_type": "ZeroDivisionError", "traceback": "Traceback (most recent call last):\n  File \"app.py\", line 32, in main\n    1 / 0\n    ~~^~~\nZeroDivisionError: division by zero"}
```

Every line has these fields:

| Field | Value |
|---|---|
| `time` | UTC, to the millisecond, ending in `Z`. |
| `level` | The level name, such as `INFO`. |
| `logger` | The logger's name, such as `bast.rest`. |
| `message` | The formatted message. |

The filter adds these fields, each only when it has a value at that point:

| Field | Value |
|---|---|
| `request_id` | The id of the HTTP request being served. Not set yet: it comes with the request middleware. |
| `action` | The context's label: the action's name inside an action; another label (`scheduler`, `cli.users.grant`, or the `label=` you gave `bast.context`) in other contexts. Absent in a plain `bast.context()` with the default label. |
| `via` | How the work arrived: `rest`, `graphql`, `tool`, `internal` or `job`. |
| `actor_type` | `user`, `api_key`, `agent`, `system` or `anonymous`. |
| `actor_id` | `Actor.id`, as it is: a numeric id for users and API keys, the name for a system actor. Absent for an anonymous actor. |
| `organization_id` | The organization the context acts in. |
| `job`, `job_id`, `attempt` | The job a worker is running: its name, its id and the attempt number, counted from 1. Only inside a job. |
| `trace_id`, `span_id` | The active OpenTelemetry span, as lowercase hex (32 and 16 characters). Only when a span is active and your app has imported OpenTelemetry. |

On a line logged inside a span, with an SDK set up, the last two look like this (from a small script):

```text
{"time": "2026-12-05T10:44:08.707Z", "level": "INFO", "logger": "bast.demo", "message": "inside a span", "trace_id": "9b738d22b7429ccf28d8277fec2b2b9b", "span_id": "3c81fa9663122f59"}
```

A record logged with an exception also gets `exc_type` (the exception's class name) and `traceback`.
Any other key you pass in `extra=` is written as given; a value JSON cannot hold is written as its
`str()`. Newlines in values are escaped, so a line is always one line. If a record cannot be
formatted at all, the line is `{"level": "ERROR", "logger": "bast.logging", "message": "log record
could not be formatted"}` rather than an error in your code.

### What Bast does not put in a log field

The fields and log calls Bast adds never carry action inputs, headers, tokens, email addresses, record
contents, exception messages or URLs with credentials. The `ERROR` lines Bast writes name the exception's
class, and `/ready` failures log only the check's name and the class. Three things are yours to keep
safe:

- **`traceback` is standard traceback text**, and it can include exception messages and values. It is
  as sensitive as the tracebacks in the "Tracebacks are sensitive" warning above.
  Keep these logs private.
- **Values you pass in `extra=` are written as given.** Never pass inputs, headers, tokens or emails
  there.
- **`actor_id` is `Actor.id` as it is.** A custom actor resolver must keep `Actor.id` an opaque
  identifier, never an email address.

The context field names (`request_id`, `action`, `via`, `actor_type`, `actor_id`, `organization_id`,
`job`, `job_id`, `attempt`, `trace_id`, `span_id`) are reserved. An `extra=` key with one of those names
is kept only when the context has no value for it, so do not use them in `extra=`.

`panther worker` and `panther scheduler` also print to the console on purpose, apart from logging:
the worker prints one line to standard output for each job it finishes
(`<name> <id> <state> attempts=<n>`, never the inputs) and the scheduler one line for each job it
queues. Keep that output; it is your record of what ran.

## OpenTelemetry

With `observability` on, Bast records through the OpenTelemetry API: a tracer and a meter, both named
`bast` and versioned with Bast's package version. Spans are started from the global tracer provider
each time. The job instruments and the pool gauge are created when `Bast(...)` is built, and
OpenTelemetry's proxy hands them to an SDK set up later. Still, set the SDK up first, before
`Bast(...)`, as below. Bast does not choose an SDK, an exporter or a backend. That is your decision, made in `app.py` before
`Bast(...)` is built, so it applies to the server, the workers and the scheduler alike.

This sets up the SDK to send traces and metrics over OTLP/HTTP. It needs two more packages,
`opentelemetry-sdk` and `opentelemetry-exporter-otlp-proto-http`:

```python
# app.py
from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from bast import Bast

# The endpoint and headers come from OTEL_EXPORTER_OTLP_ENDPOINT and OTEL_EXPORTER_OTLP_HEADERS.
resource = Resource.create({"service.name": "shop-api"})

tracer_provider = TracerProvider(resource=resource)
tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
trace.set_tracer_provider(tracer_provider)

metrics.set_meter_provider(
    MeterProvider(resource=resource, metric_readers=[PeriodicExportingMetricReader(OTLPMetricExporter())])
)

app = Bast(features=["observability", "database"])
```

!!! note "Not run for this page"
    This block was run with the two packages installed and `OTEL_EXPORTER_OTLP_ENDPOINT` pointing at
    an address where nothing listens: it built the providers and the app without error, and the
    exporter reported that it could not connect. No collector was available, so nothing was received
    by a backend. The same setup applies to the worker (`panther worker`) because it imports the same
    `app.py`.

A span carries the active trace into your logs: with the [JSON log setup](#json-logs), every line logged
inside a span has its `trace_id` and `span_id`, so you can go from a log line to its trace.

### Spans

Phase one records one kind of span, for jobs that a worker runs:

| Span | Kind | Attributes |
|---|---|---|
| `job <name>` | consumer | `bast.job` (the job's name), `bast.attempt` (counted from 1), `bast.job.state` (the state the run ended in) and, if the run raised, `error.type` (the exception's class name) |

The span's status is `ERROR` when the job ended `failed` or the run raised. It never has a status
description and never records the exception: the message of an exception can hold anything the job
saw, so only its class name is kept. The span the job's action opens is its child.

Job spans and metrics cover jobs run by `panther worker`. They do not cover `bast.jobs.run_pending()`,
which is meant for tests and scripts.

### Metrics

| Instrument | Type | Unit | Attributes | What it counts |
|---|---|---|---|---|
| `bast.jobs.duration` | histogram | `s` | `bast.job`, `bast.job.state` | How long a job run took, in seconds. |
| `bast.jobs.completed` | counter | `{job}` | `bast.job`, `bast.job.state` | Job runs that ended. |
| `bast.jobs.enqueued` | counter | `{job}` | `bast.job` | Jobs actually put on the queue. A job with an id that already exists is not queued, and is not counted. |
| `bast.db.pool.connections` | gauge | `{connection}` | `bast.db.pool.state` | The database pool's connections: `in_use` (checked out), `idle` (checked in) and `overflow` (beyond the pool size, never negative). |
| `http.server.request.duration` | histogram | `s` | method, route template, status code | With the request and action middleware. Not recorded yet. |
| `bast.action.duration` | histogram | `s` | action, `via`, outcome | With the request and action middleware. Not recorded yet. |

The attributes are bounded: job and action names, route templates and a few fixed values. No metric
attribute is ever an organization, user, record, job or request id. `bast.job.state` is the state the
job was left in (for example `succeeded`, `retrying`, `failed` or `denied`, or `unknown` when the status
could not be read).

The pool gauge reports the app of the process (in a process that builds several apps with `database`,
the last one). A pool that cannot say reports nothing: in-memory SQLite has no pool to report, while
file SQLite and server databases report all three states.

There is no queue-depth metric. For the length of the queue, use Redis's own tools.

## The health and ready endpoints

### `/health`: is the process up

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
container's liveness probe or an uptime monitor. Do not read it as "the service works". For that, use
`/ready` (below, with `observability` on), or watch for errors in your logs and proxy.

A GraphQL schema with no queries gets a `health` field that returns `ok`; it is only there so the schema
is valid, and says nothing about the app.

### `/ready`: can it do its work

With the `observability` feature on, `GET /ready` also exists. It needs no authentication, and it
checks the dependencies that the app's features use:

| Check | Runs when | What it does |
|---|---|---|
| Database | `database` is on | Opens a connection and runs `SELECT 1`. |
| Redis | `jobs` is on with `QUEUE_DRIVER=redis` | Sends a `PING`. |

With nothing to check (neither condition holds), `/ready` answers `200`. The checks run together, and each
has `READY_TIMEOUT` seconds (a number above 0; `2` unless you set it). A check that fails, or does not
answer in time, makes the answer a `503`. The answer is one of exactly two bodies, always with
`Cache-Control: no-store`:

| Status | Body | Meaning |
|---|---|---|
| `200` | `{"status":"ready"}` | Every check passed. |
| `503` | `{"status":"unavailable"}` | At least one check failed or timed out. |

The body never says which check failed or why: an exception's message can carry a connection URL, and
`/ready` is open to anyone who can reach it. The reason goes to the `bast.health` logger instead, at
`WARNING`, as the check's name and the exception's class only. With a database that cannot be opened:

```text
WARNING bast.health Readiness check database failed: OperationalError
```

Here is `/ready` and `/health` on an app with `observability` and `database` and a working SQLite file,
called in-process with `httpx` and an ASGI transport:

```text
/ready 200 {"status":"ready"} cache-control: no-store
/health 200 {"status":"ok"} cache-control: None
```

and with `DATABASE_URL` pointing into a directory that does not exist:

```text
WARNING bast.health Readiness check database failed: OperationalError
/ready 503 {"status":"unavailable"} cache-control: no-store
/health 200 {"status":"ok"} cache-control: None
```

`/health` stays `200` in both. Use `/ready` for a readiness probe, which decides whether to send traffic
to an instance, and `/health` for a liveness probe, which decides whether to restart it. Do not use
`/ready` as a liveness probe: a database outage would then restart every instance for something a restart
does not fix. `/ready` checks the database and Redis only. It does not look at workers, the scheduler,
the mail provider or the storage disk.

The Redis check, run against `redis:7-alpine` with `observability` and `jobs`, `QUEUE_DRIVER=redis`,
`READY_TIMEOUT=2` and a `REDIS_URL` that contains a password. With Redis up:

```text
200 {"status":"ready"} cache-control: no-store
```

With the Redis container stopped:

```text
WARNING bast.health Readiness check redis failed: ConnectionError
503 {"status":"unavailable"} cache-control: no-store
```

The password appeared in neither the log line nor the response.

## What to monitor

| Watch | How | Why |
|---|---|---|
| The app process is up | `GET /health` from the load balancer or an uptime monitor | A dead or hung process. |
| The app can reach its dependencies | `GET /ready` (with `observability`), as a readiness probe | The database or Redis is down or too slow. `bast.health` warnings name which. |
| Server errors | The 5xx rate at your proxy, and `ERROR` records from `bast.rest` and `bast.graphql` | A bug, or a dependency (database, Redis) that is down. |
| 503 responses | The proxy's 503 count; `bast.rest` warnings about a busy database | The database is holding locks longer than `DATABASE_LOCK_TIMEOUT`. They carry a `Retry-After` header. |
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

Bast has no queue-depth command and no alerting. With `observability` it records [job metrics](#metrics), but nothing reads them for you. A job's status can be read with
the `job_status` action (see [Jobs](../features/jobs.md)); statuses are kept for
`JOB_STATUS_RETENTION` seconds (seven days by default). For queue depth, use Redis's own tools.

## Related

- [Production checklist](checklist.md)
- [Configuration and secrets: `READY_TIMEOUT`](configuration.md#ready_timeout)
- [Deploying](../deploying.md)
- [The Panther CLI: `jobs:failed`](../cli/commands.md#jobsfailed)
- [Jobs](../features/jobs.md)
