# Error reporting

Bast can send your app's errors to a tracking tool: Sentry, a server that takes Sentry's events, the OpenTelemetry
backend you already use, or a tool of your own. You set one variable. Every door, job and schedule is covered, and an event holds nothing personal unless you
ask for it.

It is off until you set it up, and it needs no entry in `features`.

## Turn it on

```sh
pip install "Bast[sentry]"
```

```sh
SENTRY_DSN=https://KEY@HOST/PROJECT
```

Copy the DSN from your project's settings, under "Client Keys". Restart the app, the workers and the scheduler: each
reports its own errors.

Do not call `sentry_sdk.init` for errors as well. Bast has a client of its own, so an app with both sends each error
twice, and the second copy is not scrubbed by Bast. To send traces to Sentry, see [Traces](#traces).

A DSN that is not valid stops the app at start-up, and so does a DSN without the `sentry` extra. The message never
quotes the DSN.

## Send errors through OpenTelemetry

If your logs and traces already go to a backend through OpenTelemetry, send the errors there too:

```sh
pip install "Bast[otel]"
```

```sh
ERROR_REPORTERS=otel
```

Each error becomes one OpenTelemetry log record, named `exception`, with severity `ERROR` or `FATAL`.
`ERROR_REPORTERS=sentry,otel` sends to both. It is the same event under the same rules: [no message](#what-an-event-holds)
unless you ask for it, [throttled](#repeated-errors), and passed through [your function](#add-tags-or-drop-an-event).

Your app picks the SDK and the exporter, as it does for [traces](observability.md#opentelemetry). Set up a logger
provider before the app starts, in the server, the worker and the scheduler alike. This needs two more packages,
`opentelemetry-sdk` and `opentelemetry-exporter-otlp-proto-http`:

<!-- skip: next "needs the OTLP exporter package (opentelemetry-exporter-otlp-proto-http)" -->
```python
from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
from opentelemetry.logs import set_logger_provider
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.resources import Resource

# The endpoint and headers come from OTEL_EXPORTER_OTLP_ENDPOINT and OTEL_EXPORTER_OTLP_HEADERS.
provider = LoggerProvider(resource=Resource.create({"service.name": "shop"}))
provider.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter()))
set_logger_provider(provider)
```

Or let OpenTelemetry set one up. Install `opentelemetry-distro` beside the same exporter package, and start the app with
its command:

```sh
export OTEL_LOGS_EXPORTER=otlp
export OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
export OTEL_PYTHON_LOG_AUTO_INSTRUMENTATION=false
opentelemetry-instrument panther run
```

The last variable is explained [below](#keep-opentelemetrys-own-handler-off-errors).

Without one, OpenTelemetry drops every record and says nothing. So the server, the worker and the scheduler refuse to
start, and a command that does one thing and ends (`panther users:grant`) runs with a warning.
`OTEL_SDK_DISABLED=true` turns OpenTelemetry off on purpose: the app starts, and no error is sent through it.

### Keep OpenTelemetry's own handler off errors

OpenTelemetry has a logging handler (`LoggingHandler`) that sends every log line to the same place.
`opentelemetry-instrument` installs it unless you say otherwise. With it, each error arrives twice, and its copy holds
the exception's message and the full paths of your files, whatever `ERROR_REPORTS_INCLUDE` says. Bast warns about it at
start-up. Choose one:

- Started with `opentelemetry-instrument`: set `OTEL_PYTHON_LOG_AUTO_INSTRUMENTATION=false`. Your other log lines are
  then not sent through OpenTelemetry.
- You add the handler yourself: keep errors off it, with
  `handler.addFilter(lambda record: record.levelno < logging.ERROR)`.
- You want its copy: take `otel` out of `ERROR_REPORTERS`.

Bast sees only a handler added to a logger directly. One behind a queue (`QueueHandler`) or a buffer needs the same
filter, and you get no warning. Nor can Bast see a collector that reads your log file: if one does, each error reaches
the backend as a log line as well.

### What the record holds

| Attribute | What it is |
|---|---|
| `exception.type`, `exception.stacktrace` | The class, and a traceback Bast writes from the event: files from their package down, and no source line or message unless you ask. It is cut in the middle at 24,000 bytes |
| `exception.message` | Only with `exception_messages` |
| `error.kind`, `error.message`, `error.stack` | The same three, under the names Datadog reads |
| `code.file.path`, `code.line.number`, `code.function.name` | For an error without a traceback: where it was logged |
| `bast.*` | The other fields of the event: `bast.action`, `bast.via`, `bast.job`, `bast.request_id`, `bast.release` and so on |
| Your tags | Under the names you gave them. A tag cannot replace an attribute of Bast's |

The record's body is the log call's template, as [in every event](#your-own-log-messages). The resource (`service.name`,
host, process) comes from your SDK, and Bast does not scrub it.

### Backends

Bast was run against Grafana's `otel-lgtm` image (Loki and Tempo), over OTLP/HTTP, in December 2026. Each error arrived
as one log line with its trace and span ids, and Tempo had the trace. Loki writes the dots in names as underscores:
`exception_type`.

The others below are from each vendor's documentation, read in December 2026. **They were not tried**, so send yourself
one error first.

| Backend | What it says |
|---|---|
| [Datadog](https://docs.datadoghq.com/opentelemetry/setup/otlp_ingest/logs.md) | Takes OTLP logs. Error Tracking for Logs, once you turn it on, groups logs with status `ERROR`, a service, and `error.kind` or `error.stack` |
| [New Relic](https://docs.newrelic.com/docs/opentelemetry/best-practices/opentelemetry-best-practices-logs/) | Takes OTLP logs and links them to their trace. Its errors inbox is documented for spans, not for logs, so look for these among your logs |
| [Honeycomb](https://docs.honeycomb.io/send-data/standardize/map-data) | Takes OTLP logs. Its exception views ask for `exception.message` too, which is sent only with `exception_messages` |

## What is reported

Every `ERROR` and `CRITICAL` log record becomes one event: those Bast writes, those of your own code
(`log.exception(...)`) and those of the libraries you use, apart from the reporting tools' own (`sentry_sdk`, `urllib3`,
`opentelemetry`). That includes:

- an unexpected error (a 500) on REST, GraphQL, MCP, a page, or a WebSocket;
- an error in your middleware, an event handler or a subscription;
- a job that failed for good, or a schedule entry that could not be queued;
- an exception in an asyncio task that nothing awaited.

A client's mistake (a 4xx: invalid input, not signed in, not allowed, not found) is no event, nor is a client that goes
away, nor a 503 that asks the client to try again. Nor is a job attempt that
will be retried: a job sends one event, when it is finally parked as `failed`, with the number of attempts. A job
whose policy refuses it is a refusal, so it sends none.

One failure is one event. The web server may log an error again after Bast did, but the same exception logged twice
within 5 seconds is reported once. Where Bast logs what went wrong and then raises an error of its own (an AI call whose
driver failed, say), the error it raises is the event, with the cause's class and frames in it. If your code catches that
error, there is no event: report it yourself if you want one.

For an error your code handles but you still want to hear about, call `report_error`. It logs the error and reports it:

<!-- skip: next "part of an action" -->
```python
import bast

try:
    await warehouse.reserve(order)
except WarehouseDown as exc:
    bast.report_error(exc)
    order.status = "waiting"
```

!!! note "Bast reads the log, so the log must be on"
    If your logging setup leaves out `"disable_existing_loggers": False`, Python switches Bast's loggers off, and
    their errors with them. With error reporting on, the app refuses to start and names the loggers.

    Set logging up when the app is imported, a log record factory of your own included. Bast adds a handler to the root
    logger once the app serves, and `logging.basicConfig(...)` does nothing after that.

!!! note "A script of your own"
    An app reports once it serves or runs a `panther` command. A script that only imports the app reports what it hands
    to `report_error`; call `bast.error_reports.flush()` before it ends. With two apps in one process, the settings of
    the one built last decide for both.

## What an event holds

Bast builds each event itself, field by field, before any tool sees it. It never copies a request, a local variable
or an exception's text, so there is nothing to remove afterwards.

| Always in the event | Only if you ask for it | Never, whatever you set |
|---|---|---|
| Each exception's class and module, with its causes and group members | `exception_messages`: the exceptions' text | Local variables |
| Each frame's file (from its package down, never the full path), function and line, and whether it is your code | `source_lines`: the line of code of each frame | Request headers, bodies, cookies, query strings and form values |
| The logger, and the log call's template for Bast's loggers (`Unhandled error in action %s`) | `log_arguments`: the values put into the template | SQL statements, GraphQL documents and variables, job inputs |
| The action, how the work arrived (`rest`, `graphql`, `tool`, `page`, `websocket`, `job`, `internal`) and the actor's type | `actor_ids`: the actor's id and the organization's | The client's address, user agent and email |
| The job, its id and the attempt | `server_name`: the machine's name | Notes added to an exception (`add_note`) |
| The request id, trace id and span id, the service, environment and release, and how many repeats were held back | | |
| For an error without frames, the file and line of the log call | | |

Ask with `ERROR_REPORTS_INCLUDE`:

```sh
ERROR_REPORTS_INCLUDE=actor_ids,source_lines
```

!!! warning "Exception messages can hold anything"
    `exception_messages` sends the text of every exception, which can quote a row, an address, a token or, for a
    database error, the parameters of the SQL statement. "Never" in the table is about what Bast collects: with this
    item on, those values can still arrive inside a message. The same goes for `log_arguments` and the values your code
    logs. `LOG_EXCEPTION_MESSAGES` does not turn messages on here: a private log and another company's server are
    different places. Where Bast itself logged only an error's class, because its text can hold a password or a URL,
    the text is left out even with this item on, and so are the values that call logged.

A client may choose its own request id and trace id (the `X-Request-ID` and `traceparent` headers), so those two hold
what it sent.

### Your own log messages

The template of your own `log.error(...)` is left out, and the event says `shop.orders: (message removed)`. In
`log.error(f"no stock for {customer}")` the value is already in the template, and Bast cannot tell. The exception and
its frames are still there.

Name the loggers whose calls keep values out of the template, and their templates are sent:

```sh
ERROR_REPORTS_LOGGERS=shop
```

`shop` covers `shop.orders` and every logger under it. Their arguments still stay out: `log.error("no stock for %s",
customer)` is sent as `no stock for %s`. A filter of yours that rewrites the message changes nothing here: the event
has the template the call was made with. A record that comes from another process has no message.

## Repeated errors

A database that goes down can fail a thousand requests a minute. Bast sends the first error from a line of code and
counts the others for `ERROR_REPORTS_WINDOW` seconds (60). The next event after that carries the count in `repeats`, and
counts still held are sent when the app stops. Two errors are the same when four things are: the logger, the
exception's class, the line that raised it, and the last line of your own code on the way there. Without a traceback, the
line of the log call counts instead. `0` sends every one.

Each process counts for itself: four workers can send four events a minute for one broken line.

## Slow or unreachable tools

Reporting never slows a request. Events wait in a queue, and one background thread sends them. When 100 are waiting, new
ones are dropped, and the logger `bast.error_reports` warns with the number so far, at most once a minute. A tool that
fails is logged there too, by the class of its error. So is an event Sentry does not take: `status_403` for a wrong key,
`network` when it cannot be reached. When the app stops, it waits at most 2 seconds for the last events, and logs how many
were not sent.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `SENTRY_DSN` | none | The project to send to. Unset or blank: the `sentry` reporter is off |
| `SENTRY_ENVIRONMENT` | `APP_ENV` | The environment named in each event |
| `SENTRY_RELEASE` | none | The release named in each event, such as a version or a commit |
| `ERROR_REPORTERS` | `sentry` | Where events go, comma-separated: `sentry`, `otel` ([OpenTelemetry](#send-errors-through-opentelemetry)), `memory` (for tests) or [your own](#your-own-reporter). `[]`: nowhere |
| `ERROR_REPORTS_INCLUDE` | none | What to add to events: `exception_messages`, `log_arguments`, `source_lines`, `actor_ids`, `server_name` |
| `ERROR_REPORTS_WINDOW` | `60` | Seconds in which errors from one line are sent once; `0` sends every one |
| `ERROR_REPORTS_LOGGERS` | none | Your loggers whose message templates may be sent |

`SENTRY_ENVIRONMENT` and `SENTRY_RELEASE` name the environment and release for every reporter, not only Sentry. The
service is `APP_NAME`.

Bast sets every option of the Sentry SDK itself, so the SDK's other `SENTRY_*` variables (`SENTRY_DEBUG`,
`SENTRY_SPOTLIGHT`) have no effect on it. One does: `SENTRY_PRINT_ENVELOPES=1` makes the SDK print each event it sends.

## Add tags, or drop an event

Give the app a function. It gets the event and the exception, and returns the event, with tags added, or `None` to
drop it:

```python title="config/app.py"
from dataclasses import replace

from bast.error_reports import ErrorEvent


def error_report_hook(event: ErrorEvent, error: BaseException | None) -> ErrorEvent | None:
    if event.type == "ClientWentAway":
        return None
    team = "payments" if (event.action or "").startswith("charge") else "core"
    return replace(event, tags={**event.tags, "team": team})
```

`Bast(error_report_hook=...)` takes the same function.

- Only the tags are taken from what you return, at most 20, each name and value cut at 200 characters. A change to any
  other field is ignored.
- `error` is the real exception, with its message. Do not copy its text into a tag: tags are sent as they are.
- It runs where the error was logged, so keep it quick. It cannot be async.
- After an event you drop, the next error from that line comes to your function again.
- If it raises, the event is sent without its tags, and with the tag `hook_failed`.

## Your own reporter

A reporter is a class with two methods. Register it by a name, before the app is built, and put the name in
`ERROR_REPORTERS`:

```python
import httpx

from bast.error_reports import ErrorEvent, register_error_reporter


class TeamChat:
    def send(self, event: ErrorEvent) -> None:
        text = f"{event.type} in {event.action or event.job or event.logger} ({event.environment})"
        httpx.post("https://chat.example.com/hooks/errors", json={"text": text}, timeout=5)

    def close(self, timeout: float) -> None:
        pass


register_error_reporter("team_chat", lambda settings: TeamChat())
```

```sh
ERROR_REPORTERS=sentry,team_chat
```

Bast calls both methods on its background thread, so plain blocking code is right (an async method stops the app at
start-up), but give each call a timeout: while
one event is being sent, the others wait. An exception from either is logged by its class and stops nothing else. The
event has already been scrubbed and throttled, and is the same for every reporter.
[`ErrorEvent`](../reference/bast.md#error-reporting) lists its fields.

A package can add a reporter without being imported by the app: publish the factory as an entry point in the group
`bast.error_reporters`.

## In a test

The `memory` reporter keeps the events. `flush()` waits until every event so far has arrived:

```python
from bast import Bast, report_error
from bast.error_reports import MemoryReporter, flush, register_error_reporter
from bast.settings import Settings

reporter = MemoryReporter()
register_error_reporter("memory", lambda settings: reporter)
app = Bast(settings=Settings(error_reporters=["memory"]))

report_error(LookupError("order 7 of ada@example.com"))

assert flush()
[event] = reporter.events
assert event.type == "LookupError"
assert "ada@example.com" not in repr(event)
```

## Other tools that take a Sentry DSN

These say they accept events from the Sentry SDK, so their DSN goes into `SENTRY_DSN`. This is from their documentation,
read in December 2026. Bast is tested against the bytes the SDK sends, not against these servers, so send yourself one
error first.

| Tool | What it says |
|---|---|
| [GlitchTip](https://glitchtip.com/sdkdocs/python) | Works with the Sentry SDK for Python |
| [Bugsink](https://www.bugsink.com/connect-any-application/) | Works with the Sentry SDK; errors only, no traces |
| [Better Stack](https://betterstack.com/docs/errors/collecting-errors/sentry-sdk/) | Sentry SDK for Python 2.0.0 or later; Bast uses 3.x |
| [Datadog](https://docs.datadoghq.com/error_tracking/guides/sentry_sdk/) | A DSN from Datadog, with Error Tracking for Logs on. They tested 2.26.1, and Bast uses 3.x. It needs a `service` tag, which Bast sends: set `APP_NAME` |

## Traces

Bast sends errors to Sentry, not traces. For traces, turn on the [`observability`
feature](observability.md#opentelemetry), whose spans hold no values, and point its OpenTelemetry exporter at Sentry,
which [takes them directly](https://docs.sentry.io/concepts/otlp/direct/).

An error event carries the trace id and span id of the action or job that failed or, outside one, of the request. An
action your code ran with `run_action` has no span, so its error names the span of the action around it. Some errors
belong to no span, so their events have no trace: in a realtime subscription, on a WebSocket connection outside an
action, and in the scheduler.

## Related

- [Observability](observability.md): logs, request ids, metrics and health checks.
- [Failed jobs](observability.md#failed-jobs)
- [Settings reference](../reference/settings.md#error-reporting)
