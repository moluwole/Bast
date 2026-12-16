# Observability

This page says what Bast logs, how to get those logs as JSON, how to send traces and metrics to an
OpenTelemetry backend, what the `/health` and `/ready` endpoints tell you, and what to watch in
production.

Bast logs through Python's standard `logging` module. The JSON formatter and the log context filter are
always available: they need no feature and no extra. The opt-in `observability` feature, off until you
list it, adds a request id and a request duration for every request, an HTTP span for every request
except `/health` and `/ready`, an action span and duration for every action a door runs, the `/ready`
endpoint, OpenTelemetry spans and metrics for jobs (with `jobs` on) and the database pool gauge (with `database` on). Anything that reads Python log
records, or watches your processes, works with Bast with or without it.

## Turn it on

List the feature in `config/app.py` (or in `features=` when you build `Bast(...)`) and install the
`otel` extra, which adds `opentelemetry-api`:

```sh
pip install "Bast[otel]"
```

With `observability` on, Bast gives every HTTP request an [id](#the-request-id) and a duration, gives
every request except `/health` and `/ready` a span, gives every action a door runs a span, and adds
`GET /ready`. With `jobs` also on, it records a span and metrics for
every job a worker runs. With `database` also on, it reports the database pool's connections.

Bast depends only on the OpenTelemetry **API**. Until your app sets up an SDK (see
[OpenTelemetry](#opentelemetry)), every span and metric is a no-op that goes nowhere; the request id
still works. With the feature off, Bast imports no OpenTelemetry code, adds no route, adds no
middleware and records nothing.

Listing the feature without the extra refuses to start, with a message that names the fix:

```text
ConfigurationError: 'observability' needs: pip install 'Bast[otel]'
```

The JSON log formatter does not need the feature or the extra: `bast.logging` uses only the standard
library, and it adds a trace id to a line only if your app has already imported OpenTelemetry.

## The request id

With `observability` on, every HTTP request has an id, and the id is on every response and in every
[JSON log line](#json-logs) written while the request is served, when the context filter is on the
handler.

- If the request has an `X-Request-ID` header whose value is 1 to 64 letters, digits, `_` or `-`, Bast
  uses it. This lets a proxy or a caller pass its own id through.
- Otherwise (no header, or a value that is empty, longer than 64 characters or has any other
  character), Bast makes a new one: a random UUID as 32 hex characters.
- The id comes back as the `X-Request-ID` header on every HTTP response: the `404` and `405` answers,
  the `500`s, the answers to `OPTIONS` and the `/health` and `/ready` probes included, but not a CORS
  preflight that [built-in CORS](../how-to/cors.md#where-it-runs) answers, which never reaches it. A header of that
  name that your own code or middleware set on the response is replaced.
- The same id is the `request_id` field of the [JSON log lines](#json-logs) written during the request,
  and the `bast.request_id` attribute of the request's [span](#spans). The field exists only with the
  feature on; without it no line has `request_id`.

Bast does not check that a caller's id is unique or trusted: any caller can choose it. Use it to follow
one request through your logs and traces, not to identify a caller. Treat a `request_id` in a log line
as caller-influenced. To have your own id on every request, set the header at the proxy, which replaces
whatever the caller sent. With nginx:

```nginx
proxy_set_header X-Request-ID $request_id;
```

## Loggers

Every logger Bast writes to is named under `bast`. Because they form a tree, configuring `bast`
configures them all, and you can set one subtree (`bast.jobs`) on its own.

| Logger | What it records |
|---|---|
| `bast` | Start-up warnings: no `config/app.py` found (so every feature is off), or `DATABASE_URL` set with the `database` feature off. Also a shutdown callback that failed. |
| `bast.rest` | A server error (5xx) from a REST request, with its traceback, and a request answered 503 because the database was busy (a lock wait or a statement timed out). |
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
    A logged traceback can name your tables, paths and values. A database integrity error can echo
    the value that conflicted, such as a customer's email address. A driver or HTTP client error can
    echo a URL that carries credentials or a token. JSON logs are often shipped to a third-party
    log service. Bast's own formatters leave every exception's message out by default (see
    [Exception messages](#exception-messages)), but a traceback still names your files and functions,
    and a formatter that is not Bast's writes the message. Keep application logs somewhere only your
    team can read, and send them to a third party only after you have thought about what is in them.

### Error reporters and frame locals

When Bast answers a client error in place of a database or mail error, it raises that error with
no `__cause__` and no `__context__`. A database refusal (a unique or foreign-key violation, a value
the database rejects, a lock wait that timed out) becomes `InvalidInput` or `Busy`. A failed SMTP send
becomes a `MailError`. The original is not kept because it holds values: SQLAlchemy's error holds every
bound value of the statement in `.params`, such as a user's email and password hash. smtplib's errors
hold the recipients' addresses and the server's reply. What an operator needs is on the error instead.
A database refusal's `database` names its class, the driver's code and the constraint
(see [Errors](../reference/errors.md#a-database-refusal)). A mail error's message names smtplib's
class and the SMTP reply code.

An error reporter can still find those values in another place: the local variables of each frame of
a traceback. While the error was handled, the row, the statement's parameters and the recipient list
were local variables. A reporter that captures frame locals sends them with the report.
Sentry captures them by default. Turn that off, together with the request bodies, the SQL parameters
on database spans, GraphQL variables and personal data. The option names changed in Sentry's SDK 3.0,
and an option an SDK does not know stops `sentry_sdk.init` with a `TypeError`, so use the block for
your version:

=== "sentry-sdk 3.x"

    ```python title="app.py"
    import sentry_sdk

    sentry_sdk.init(
        dsn="...",
        max_request_body_size="never",  # request bodies: passwords, tokens, form values
        data_collection={
            "stack_frame_variables": False,  # frame locals: the rows, inputs and addresses being handled
            "database_query_data": False,  # the SQL parameters on database spans: the row's values
            "http_bodies": [],  # request and response bodies
            "graphql": {"variables": False},  # GraphQL variables: a mutation's inputs, passwords included
            "user_info": False,  # the user's IP address and identity
        },
    )
    ```

=== "sentry-sdk 2.x"

    ```python title="app.py"
    import sentry_sdk

    sentry_sdk.init(
        dsn="...",
        include_local_variables=False,  # frame locals: the rows, inputs and addresses being handled
        max_request_body_size="never",  # request bodies: passwords, tokens, form values
        send_default_pii=False,  # the 2.x default: no cookies, user IPs or SQL parameters on spans
    )
    ```

Other reporters have the same switch under another name. Look for "local variables", "frame locals"
or "capture locals" in their settings, and turn it off.

## Configure logging

Bast installs no handler. With no logging configuration, Python prints records at `WARNING` and
above, from any logger, to standard error, and drops `INFO`. That is enough to see server errors,
but with no timestamp and no level filtering.

Configure logging in `app.py`, before the `Bast(...)` object is built, so that it applies to every
process that imports the app: the server, the workers and the scheduler.

<!-- skip: next "needs a project's models, policies and actions packages" -->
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
            "plain": {
                "()": "bast.logging.TextFormatter",
                "format": "%(asctime)s %(levelname)s %(name)s %(message)s",
            },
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

`bast.logging.TextFormatter` is the standard `logging.Formatter`, with the same arguments and the same
output, except that it writes an exception without its message (see
[Exception messages](#exception-messages)). With that in place, a server error looks like this in the
output of `panther run` (the frames between are cut here):

```text
2026-12-05 00:47:42,780 ERROR bast.rest Unhandled error in action login
Traceback (most recent call last):
  File ".../bast/rest.py", line 197, in endpoint
  ...
  File ".../app/actions/login.py", line 31, in handle
RuntimeError
```

The client received `{"error":{"code":"internal_error","message":"Internal server error","details":null}}`
with status 500.

Send the output to your platform. Under a process manager or a container runtime, standard error is
collected for you. For one JSON object per line, use Bast's own formatter, below.

## JSON logs

`bast.logging.JsonFormatter` writes each record as one JSON object on one line, and
`bast.logging.ContextFilter` adds what Bast knows about where the line was logged from. Use them
together in the same `dictConfig`, in `app.py` before `Bast(...)`:

<!-- skip: next "needs DATABASE_URL (the database feature is on)" -->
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

The filter belongs on the **handler**, so it runs for records from every `bast.*` logger. For example,
`log.info("seeding", extra={"rows": 3})` and then `log.exception("seed failed")` after a
`ZeroDivisionError`, inside `bast.context(actor=bast.system("seed"), org=None, label="seed")`, give these
lines (the traceback's file path and line are shortened):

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

The filter adds these fields when they apply, each only when it has a value at that point:

| Field | Value |
|---|---|
| `request_id` | The id of the HTTP request being served (see [The request id](#the-request-id)). Only with `observability` on, and only while a request is being served. |
| `action` | The context's label: the action's name inside an action; another label (`scheduler`, `cli.users.grant`, or the `label=` you gave `bast.context`) in other contexts. Absent in a plain `bast.context()` with the default label. |
| `via` | How the work arrived: `rest`, `graphql`, `tool`, `internal` or `job`. |
| `actor_type` | `user`, `api_key`, `agent`, `system` or `anonymous`. |
| `actor_id` | `Actor.id`, as it is: a numeric id for users and API keys, the name for a system actor. Absent for an anonymous actor. |
| `organization_id` | The organization the context acts in. |
| `job`, `job_id`, `attempt` | The job a worker is running: its name, its id and the attempt number, counted from 1. Only inside a job. |
| `trace_id`, `span_id` | The active OpenTelemetry span (a request's, an action's or a job's), as lowercase hex (32 and 16 characters). Only when a span is active and your app has imported OpenTelemetry. |

On a line logged inside a span, with an SDK set up, the last two look like this:

```text
{"time": "2026-12-05T10:44:08.707Z", "level": "INFO", "logger": "bast.demo", "message": "inside a span", "trace_id": "9b738d22b7429ccf28d8277fec2b2b9b", "span_id": "3c81fa9663122f59"}
```

A record logged with an exception also gets `exc_type` (the exception's class name) and `traceback`
(without the exception's message unless you turn messages on; see
[Exception messages](#exception-messages)).
A record logged with `stack_info=True` gets a `stack` field with the stack text.
Any other key you pass in `extra=` is written as given; a value JSON cannot hold is written as its
`str()`. Newlines in values are escaped, so a line is always one line. If a record cannot be
formatted at all, the line is `{"level": "ERROR", "logger": "bast.logging", "message": "log record
could not be formatted"}` rather than an error in your code.

### What Bast does not put in a log field

The fields and log calls Bast adds never carry action inputs, headers, tokens, email addresses, record
contents, exception messages or URLs with credentials. The `ERROR` lines Bast writes name the exception's
class, and `/ready` failures log only the check's name and the class. Three things are yours to keep
safe:

- **`traceback` and `stack` name your files and functions.** `traceback` holds no exception message
  while `LOG_EXCEPTION_MESSAGES` is off (the default), but turned on it holds every message in the
  chain, which can quote values. Keep these logs private.
- **Values you pass in `extra=` are written as given.** Never pass inputs, headers, tokens or emails
  there.
- **`actor_id` is `Actor.id` as it is.** Anything that builds an `Actor` (your caller steps, an actor
  resolver, `bast.system(name)`) must keep the id an opaque identifier, never an email address, a
  token or a secret.

The context field names (`request_id`, `action`, `via`, `actor_type`, `actor_id`, `organization_id`,
`job`, `job_id`, `attempt`, `trace_id`, `span_id`) are reserved. An `extra=` key with one of those names
is kept only when the context has no value for it, so do not use them in `extra=`.

`panther worker` and `panther scheduler` also print to the console on purpose, apart from logging:
the worker prints one line to standard output for each job it finishes
(`<name> <id> <state> attempts=<n>`, never the inputs) and the scheduler one line for each job it
queues. Keep that output; it is your record of what ran.

## Exception messages

An exception's message can hold what the code was handling: a database error quotes the row that
failed, an SMTP error the recipient's address, an HTTP client error a URL with a token in it. So by
default Bast's two formatters, `JsonFormatter` and `TextFormatter`, write each exception as its
qualified class and its frames, and never its message. This holds for every record they format: the
REST, GraphQL, MCP, views and realtime doors, the job runner, event handlers, mail and your own
`log.exception(...)` calls alike, because it is done in the formatter, not where the record is logged.

The setting is `LOG_EXCEPTION_MESSAGES` (`false` by default). With it off, a traceback:

- keeps every frame as its file, line and function (`File "app/actions/login.py", line 31, in handle`),
  but not the frame's source line, since a literal in the code can be a value too;
- writes each exception's line as its class alone, with its module (`RuntimeError`,
  `sqlalchemy.exc.IntegrityError`, `app.errors.QuotaExceeded`), with no message and no notes
  (`add_note`); a `SyntaxError` loses the source text it quotes;
- keeps the chain: a `raise ... from` cause, an exception raised while another was handled, and the
  members of an exception group, each written the same way, with Python's own sentences between them
  ("The above exception was the direct cause of the following exception:") and a group's members
  laid out much as Python lays them out;
- cuts a frame repeated in a row (deep recursion) to three and a count, as Python does
  (`[Previous line repeated 197 more times]`).

A failed attempt of a job whose `handle` raised `RuntimeError("card declined for ada@example.com")` is
logged as this JSON line (the paths are shortened):

```text
{"time": "2026-12-16T03:09:32.341Z", "level": "ERROR", "logger": "bast.jobs", "message": "Job charge_card (id 3GFvNvhgzg3amTJK8DH6lw) attempt 1 failed: RuntimeError", "exc_type": "RuntimeError", "traceback": "Traceback (most recent call last):\n  File \".../bast/jobs/runner.py\", line 139, in run_one\n  File \".../bast/pipeline.py\", line 195, in run_action\n  File \".../app/jobs/charge.py\", line 18, in handle\nRuntimeError"}
```

Set `LOG_EXCEPTION_MESSAGES=true` for local development, where the message is usually what you need
and the data is your own. In production, keep it off and find the values another way: the action's
[audit entry](../features/audit.md), the frame that raised, or a reproduction.

To decide per handler instead, give the formatter `exception_messages`: `True` keeps messages and
`False` leaves them out, whatever the setting says. Left out (`None`), the formatter follows the setting,
read each time it formats a record with an exception (so `Bast(settings=...)` counts, even though logging
was set up first). If the settings cannot be read, the message is left out. For example, a file only your
team can read that keeps messages, beside standard error, which does not:

<!-- skip: next "replaces the process's logging setup and writes to /var/log/app" -->
```python
logging.config.dictConfig(
    {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "json": {"()": "bast.logging.JsonFormatter"},
            "json_with_messages": {"()": "bast.logging.JsonFormatter", "exception_messages": True},
        },
        "handlers": {
            "stderr": {"class": "logging.StreamHandler", "formatter": "json"},
            "private": {"class": "logging.FileHandler", "filename": "/var/log/app/errors.log",
                        "formatter": "json_with_messages", "level": "ERROR"},
        },
        "loggers": {"bast": {"level": "INFO", "handlers": ["stderr", "private"], "propagate": False}},
    }
)
```

### What the setting does not cover

It changes what Bast's formatters write, and nothing else. The record itself still carries the
exception, message and all, for anything else that reads it.

**A formatter that is not Bast's.** Python's `logging.Formatter` (the default when a handler has none,
and the one `logging.basicConfig` uses) and formatters from other libraries write the message. Put
`TextFormatter` or `JsonFormatter` on every handler. That includes a `QueueHandler` and a
`SocketHandler`: they format the record before they send it on (a `QueueHandler` sends only the text,
traceback included), so with no formatter of their own they use Python's, and the message is in what they
send. `TextFormatter` does not reuse the traceback text that a standard formatter on another handler
caches on the record (`exc_text`), and does not leave its own. It never raises either: a log call whose
arguments do not fit its message is written as its template and the withheld traceback, where Python's
formatter would raise and `Handler.handleError` would print the logged exception, message and all, to
standard error.

**Messages Bast writes itself.** The `message` field is the log call's own text. Bast's log calls never
put an exception's message there: they pass the class (the job runner writes `failed: RuntimeError`), and a
test checks that no log call in Bast's source writes a caught exception as text. Your own
`log.error("failed: %s", exc)` writes `str(exc)` into it, and the setting cannot see that: log the class
(`type(exc).__qualname__`) and pass `exc_info=exc` instead.

**Sentry.** Its logging integration turns each `ERROR` record into an event built from the exception
itself, so the event's exception value is the message, whatever the formatter does. The same goes for
the exceptions Sentry captures on its own, such as an error that escapes the app. To leave messages out
of Sentry too, clear them in `before_send`, alongside the [frame locals](#error-reporters-and-frame-locals).
Sentry's frames also carry the source lines around each frame (`context_line`, `pre_context` and
`post_context`); the example clears those too, as Bast's formatters leave source lines out:

<!-- skip: next "needs sentry-sdk" -->
```python
import sentry_sdk


def without_messages(event, hint):
    for value in event.get("exception", {}).get("values", []):
        value["value"] = ""  # the exception's message; its class stays in "type"
        for frame in (value.get("stacktrace") or {}).get("frames", []):
            for key in ("context_line", "pre_context", "post_context"):
                frame.pop(key, None)  # source lines: a literal in the code can be a value
    return event


sentry_sdk.init(dsn="...", before_send=without_messages)
```

**OpenTelemetry.** Bast's own spans never record an exception (see [Spans](#spans)), so they carry no
message. Two other things can:

- OpenTelemetry's logging handler (`LoggingHandler`, which logging auto-instrumentation installs for you;
  where it is imported from has moved between SDK versions) reads the record's exception itself and
  sends `exception.message` and an `exception.stacktrace` that holds every message in the chain. It does
  not use your formatter. To send logs to an OpenTelemetry backend without messages, write JSON lines with
  `JsonFormatter` and have the collector read them (its `filelog` receiver) instead.
- Instrumentation you add yourself (an ASGI, HTTP client or database instrumentor), and any span you
  start with `start_as_current_span` (which records an exception that leaves it by default), may call
  `record_exception` and set the span's status. `record_exception` puts the message in the span event's
  `exception.message` attribute and every message in the chain in its `exception.stacktrace`; the status
  description is `ExcType: message`. Bast's own spans turn both off. For the rest, remove those two
  attributes and the status description before export, in the collector (its `transform` processor), or
  start your own spans with `record_exception=False, set_status_on_exception=False`.

## Where the middleware sits

The request middleware is the outermost of the feature middleware (`observability` is the first
feature) except built-in CORS, which, when `CORS_ALLOWED_ORIGINS` is set, goes outside it. Feature
middleware wraps the app's own `middleware=` entries. So the request id and the request span cover
everything inside: your own middleware and Bast's JSON `500` answers. A CORS preflight is answered by
the CORS layer before it reaches this middleware, so it has no request id, span or duration point; the
CORS headers are added outside it, to every other response. The action middleware is the outermost of the
feature action middleware, and your own action middleware runs inside it, so its time is part of the
action span and `bast.action.duration`. See [Order](../features/middleware.md#order) and
[Middleware from a feature](../features/middleware.md#middleware-from-a-feature).

## OpenTelemetry

With `observability` on, Bast records through the OpenTelemetry API: a tracer and a meter, both named
`bast` and versioned with Bast's package version. Spans are started from the global tracer provider
each time. The request duration histogram, the job instruments and the pool gauge are created when
`Bast(...)` is built, and OpenTelemetry's proxy hands them to an SDK set up later. Still, set the SDK
up first, before `Bast(...)`, as below. Bast does not choose an SDK, an exporter or a backend. That is
your decision, made in `app.py` before `Bast(...)` is built, so it applies to the server, the workers
and the scheduler alike.

This sets up the SDK to send traces and metrics over OTLP/HTTP. It needs two more packages,
`opentelemetry-sdk` and `opentelemetry-exporter-otlp-proto-http`:

<!-- skip: next "needs the OTLP exporter package (opentelemetry-exporter-otlp-proto-http)" -->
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

The same setup applies to the worker (`panther worker`) and the scheduler, because they import the
same `app.py`. If the collector cannot be reached, the exporter reports that it could not connect, and
the app keeps serving.

### Logs and traces

With an SDK set up and the [JSON log setup](#json-logs), every line logged inside a span has that
span's `trace_id` and `span_id`. A line logged while a request is served carries the ids of the
innermost active span: the action's span inside an action, the request's span elsewhere in the request.
Both are in the request's trace, so you can go from a log line to its trace and back, and a
`request_id` in the same line ties it to the response header the caller saw. A line logged by a
worker inside a job carries the job span's ids. Without an SDK nothing is recorded, and a line has a
`trace_id` only when the request carried a `traceparent` header, in which case it is the caller's
trace id.

The trace context comes from the caller: `traceparent`, `tracestate` and `baggage` are read from the
request, so treat a `trace_id` in a log line as caller-influenced too. A caller that sends a
`traceparent` with the sampled flag set can force sampling if your sampler follows the parent's
decision (a parent-based sampler). At the proxy, strip these three headers from untrusted clients, or
use a sampler that ignores the caller's sampled flag. With nginx:

```nginx
proxy_set_header traceparent "";
proxy_set_header tracestate "";
proxy_set_header baggage "";
```

### Spans

| Span | Kind | Attributes |
|---|---|---|
| `{METHOD} {route}`, for example `GET /api/orders/{id}` | server | `http.request.method`, `http.route`, `http.response.status_code`, `url.scheme` and `bast.request_id` |
| the action's name, for example `create_order` | internal | `bast.action` (the name), `bast.via` (`rest`, `graphql` or `tool`), `bast.actor_type` (`user`, `api_key`, `agent`, `system` or `anonymous`), `bast.outcome` and, for a failure, `error.type` |
| `job <name>` | consumer | `bast.job` (the name of a registered job, else `_OTHER`), `bast.attempt` (counted from 1) and `bast.job.state` (the state the run ended in) |

**The request span** is one per HTTP request, for every door: REST, GraphQL, MCP and storage links. Its
name is the method and the route template as the router matched it, never the path a caller sent, so
`/api/orders/7` is `GET /api/orders/{id}`. A request no route matched (a `404`) has only the method as
its name and no `http.route`. A method outside `GET`, `HEAD`, `POST`, `PUT`, `DELETE`, `PATCH`,
`OPTIONS`, `CONNECT` and `TRACE` is recorded as `_OTHER`, because a client picks that text. If the
request has a W3C `traceparent` header, the span is a child of that trace (Bast reads it with the
propagator you set globally with OpenTelemetry; the default one reads `traceparent`). `/health` and
`/ready` get no span, since they are polled, but they are counted in the duration histogram.

**The action span** is one per action a door runs: each REST request, each GraphQL root field (a query
with three root fields makes three) and each MCP tool call. It is a child of the request's span. Jobs get
no action span: a job run does not pass through action middleware, and the job span covers it. Neither
does an action you run from your own code with `run_action`, because that does not pass through action
middleware.

The outcome of an action is one of:

| `bast.outcome` | When | Span status |
|---|---|---|
| `succeeded` | The action returned. | Unset |
| `denied` | The caller was refused: `PolicyDenied` or `Unauthenticated`. | Unset |
| `invalid` | The input was refused: `InvalidInput` or `NotFound`. | Unset |
| `failed` | Any other error. | `ERROR`, with `error.type` set to the exception's class name |

A refusal is the caller's mistake, like a `4xx`, so it does not set an error status. The outcome
describes the action and the middleware inside it (your own action middleware); feature middleware outside it is
not part of it. An action's span includes the time your own action
middleware takes, because it runs inside.

**Errors** are the same on every span: the status is `ERROR` with no description and the exception is
not recorded. Where Bast has the exception it keeps only the class name as `error.type`, because the
message of an exception can hold anything the code saw. The request span is `ERROR` for a response with status `500` or above
(`error.type` is then the status code, such as `500`) and for an exception that escaped the app
(`error.type` is the class name). A caller that disconnects mid-request is not an error: the span has no error status,
and neither has an action that was cancelled.

**The job span** is one per job run in the worker. Its status is `ERROR` when the job was settled as
`failed` or `retrying`; it has no `error.type`, because the worker handles the job's exception before the
span ends. A job that is cancelled ends its span with no status and no `bast.job.state`, and records no
completed count and no duration. The job name in the span name and in `bast.job` (on the span and on all
three job metrics, `bast.jobs.enqueued` included) is the name of a registered job; an unregistered name
(a forged job in the queue, for example) is recorded as `_OTHER`.

Job spans and metrics cover jobs run by `panther worker`. They do not cover `bast.jobs.run_pending()`,
which is meant for tests and scripts.

### Metrics

| Instrument | Type | Unit | Attributes | What it counts |
|---|---|---|---|---|
| `bast.jobs.duration` | histogram | `s` | `bast.job`, `bast.job.state` | How long a job run took, in seconds. A cancelled run records none. |
| `bast.jobs.completed` | counter | `{job}` | `bast.job`, `bast.job.state` | Job runs that ended. A cancelled run is not counted. |
| `bast.jobs.enqueued` | counter | `{job}` | `bast.job` | Jobs actually put on the queue. A job with an id that already exists is not queued, and is not counted. |
| `bast.db.pool.connections` | gauge | `{connection}` | `bast.db.pool.state` | The database pool's connections: `in_use` (checked out), `idle` (checked in) and `overflow` (beyond the pool size, never negative). |
| `http.server.request.duration` | histogram | `s` | `http.request.method`, `http.route` (when a route matched), `http.response.status_code` (when a response started) | How long an HTTP request took to serve, in seconds. Every request is counted, `/health` and `/ready` included. |
| `bast.action.duration` | histogram | `s` | `bast.action`, `bast.via`, `bast.outcome` | How long an action took to run, in seconds, from entering Bast's action middleware, so including your own. |

An exception that escapes the app before any response starts is recorded in the request duration with
no status code. A request that is cancelled (the client went away) still records its duration; a
cancelled action records none.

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

With nothing to check (neither condition holds), `/ready` answers `200`. The checks run together, and
each may take up to `READY_TIMEOUT` seconds, a number above 0 (`2` unless you set it). A check that fails,
or does not answer in time, makes the answer a `503`. The answer is one of exactly two bodies, always
with `Cache-Control: no-store`:

| Status | Body | Meaning |
|---|---|---|
| `200` | `{"status":"ready"}` | Every check passed. |
| `503` | `{"status":"unavailable"}` | At least one check failed or timed out. |

Requests to `/ready` that arrive while a run of the checks is in progress (in one process) share it, so
they make one database query and one `PING` between them. Nothing is kept once the run finishes: the next
request starts a new run.

The body never says which check failed or why: an exception's message can carry a connection URL, and
`/ready` is open to anyone who can reach it. The reason goes to the `bast.health` logger instead, at
`WARNING`, as the check's name and the exception's class only. With a database that cannot be opened:

```text
WARNING bast.health Readiness check database failed: OperationalError
```

With the database reachable, `/ready` answers `200` and `/health` answers `200`:

```text
/ready 200 {"status":"ready"} cache-control: no-store
/health 200 {"status":"ok"} cache-control: None
```

With the database unreachable, `/ready` answers `503`, the failure is logged, and `/health` still
answers `200`:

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

When `jobs` uses Redis, the Redis check sends a `PING` to `REDIS_URL`. If Redis answers, `/ready` is
`200`. If the connection fails or the `PING` does not answer within `READY_TIMEOUT`, `/ready` answers
`503` and logs one line on `bast.health`:

```text
WARNING bast.health Readiness check redis failed: ConnectionError
```

The line names the check and the exception's class only. The `REDIS_URL`, which can hold a password, is
in neither the log line nor the response. Each run logs one `WARNING` for each check that
fails, and requests that share a run share those lines.

`/ready` is anonymous, and each run does a database query and a Redis `PING`. Serve it only to the
orchestrator or load balancer that probes it, on an internal port or with a proxy rule, or rate-limit
it at the proxy. With nginx:

```nginx
location = /ready {
    allow 10.0.0.0/8;
    deny all;
    proxy_pass http://bast_app;
}
```

## Health checks for workers and schedulers

A worker and a scheduler serve no port, so `/health` cannot tell you they are alive. Give each a
heartbeat file instead:

```sh
panther worker --heartbeat /tmp/worker.heartbeat
panther scheduler --heartbeat /tmp/scheduler.heartbeat
```

Each touches the file when it starts and every 10 seconds from a task on its event loop. The path can
also come from `BAST_HEARTBEAT_FILE`. The directory must exist and be writable, or the process
refuses to start. Without the option nothing is written.

A container or platform health check then runs `python -m bast.health` (the same check as
`panther health`, without loading the CLI, so it starts fast):

```sh
python -m bast.health --heartbeat /tmp/worker.heartbeat --max-age 60
```

It exits 0 when the file was touched in the last `--max-age` seconds (60 by default) and 1 when it is
missing or stale, with a line on standard error saying which. A stale file means the process stopped,
or its event loop was blocked for longer than `--max-age`. It does **not** mean Redis is reachable or
that jobs are succeeding: use [what to monitor](#what-to-monitor) for those. An unhealthy container
is only marked so: Docker and Compose do not restart it for that. The web app has no heartbeat: the
check with no options asks its own `/health`. See
[`health`](../cli/commands.md#health) and
[Deploy with Docker](../how-to/docker.md#health-checks-for-workers-and-schedulers).

## What to monitor

| Watch | How | Why |
|---|---|---|
| The app process is up | `GET /health` from the load balancer or an uptime monitor | A dead or hung process. |
| The app can reach its dependencies | `GET /ready` (with `observability`), as a readiness probe | The database or Redis is down or too slow. `bast.health` warnings name which. |
| Server errors | The 5xx rate at your proxy, `http.server.request.duration` by `http.response.status_code` (with `observability`), and `ERROR` records from `bast.rest` and `bast.graphql` | A bug, or a dependency (database, Redis) that is down. |
| Slow requests and actions | The `http.server.request.duration` and `bast.action.duration` histograms (with `observability` and an SDK), by route and by action | A slow route or action. Open a slow request's trace to see which action it ran. |
| One failing request | Its `X-Request-ID` response header, searched in your logs (the `request_id` field), or its `trace_id` | Finding the log lines and the trace of the request a user reports. |
| 503 responses | The proxy's 503 count; `bast.rest` warnings about a busy database; `bast.rate_limits` warnings that the rate-limit store is unavailable | The database is holding locks longer than `DATABASE_LOCK_TIMEOUT`, or the [rate-limit store](../features/rate-limiting.md) is unreachable and a limit fails closed (the built-in sign-in limits do). Both carry a `Retry-After` header. The store outage is logged at most once a minute, not per request. |
| The worker is running | Your process manager's state for `panther worker`, a [heartbeat check](#health-checks-for-workers-and-schedulers), and the console lines it prints for finished jobs | Queued jobs and mail run only while a worker is. A stopped worker is silent. |
| The scheduler is running | Your process manager's state for `panther scheduler`, or a [heartbeat check](#health-checks-for-workers-and-schedulers) | Recurring jobs are only queued while it runs. |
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

### What Bast does not watch for you

Bast has no queue-depth command and no alerting. With `observability` it records
[request, action and job metrics](#metrics), but nothing reads them for you. A job's status can be read
with the `job_status` action (see [Jobs](../features/jobs.md)); statuses are kept for
`JOB_STATUS_RETENTION` seconds (seven days by default). For queue depth, use Redis's own tools.

## Related

- [Production checklist](checklist.md)
- [Configuration and secrets: `READY_TIMEOUT`](configuration.md#ready_timeout)
- [Deploying](../deploying.md)
- [The Panther CLI: `jobs:failed`](../cli/commands.md#jobsfailed)
- [Jobs](../features/jobs.md)
