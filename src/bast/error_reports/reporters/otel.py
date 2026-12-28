"""The `otel` reporter (the `otel` extra): each event as one OpenTelemetry log record, in the trace it happened in.

It uses OpenTelemetry's public logs API and hands it a finished record. The SDK, its exporter and where that sends to are
the app's own, as they are for traces. The exception itself is never handed over: the SDK would read its message and the
full path of every file from it.
"""

import logging
import os
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from bast import __version__
from bast.error_reports.event import ErrorEvent, ErrorException, ErrorFrame
from bast.errors import ConfigurationError

if TYPE_CHECKING:
    from opentelemetry.context import Context
    from opentelemetry.logs import LoggerProvider

logger = logging.getLogger("bast.error_reports")

STACK_SIZE: Final = 24_000
"""Most bytes of the stack's text. It is in the record twice, and Grafana Loki refuses one with more than 64 KB."""
_CUT: Final = "\n[...]\n"
_NO_SDK: Final = (
    "The otel error reporter has nowhere to send errors: no OpenTelemetry SDK with a log exporter is set up. "
    "Set a LoggerProvider with one before the app starts, or take otel out of ERROR_REPORTERS"
)
_TWICE: Final = (
    "OpenTelemetry's own logging handler sends this app's errors too, so each arrives twice, and that copy holds the "
    "exception's message. Keep errors off it, handler.addFilter(lambda record: record.levelno < logging.ERROR), or take "
    "otel out of ERROR_REPORTERS"
)
_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)


class OtelReporter:
    """Emits each event through the app's logger provider: the global one, or `provider` for a test."""

    def __init__(self, *, provider: "LoggerProvider | None" = None) -> None:
        try:
            from opentelemetry import logs
        except ImportError:
            logs = None
        if logs is None:
            raise ConfigurationError(
                "ERROR_REPORTERS names otel, but opentelemetry-api 1.46 or later is not installed: "
                "pip install 'Bast[otel]'"
            )
        self._logs = logs
        self._provider = provider
        self._checked = False

    def check(self, *, refuse: bool) -> None:
        """Whether the app's OpenTelemetry is set up for errors, once serving starts. With no SDK the API drops every
        record without a word: ConfigurationError, or a warning with `refuse` False. A warning too when errors would
        arrive twice. Warns once."""
        if self._checked and not refuse:
            return
        self._checked = True
        from opentelemetry.logs import SeverityNumber

        if os.environ.get("OTEL_SDK_DISABLED", "").strip().lower() == "true":  # as the SDK reads it: off on purpose
            return
        if not self._logs.get_logger("bast", __version__, self._provider).enabled(severity_number=SeverityNumber.ERROR):
            if refuse:
                raise ConfigurationError(_NO_SDK)
            logger.warning("%s", _NO_SDK)
        elif _logs_sent_too():
            logger.warning("%s", _TWICE)

    def send(self, event: ErrorEvent) -> None:
        """Hand `event` to the app's SDK, which queues or sends it as the app set it up."""
        # Asked for each time: the app may set its SDK up after Bast.
        self._logs.get_logger("bast", __version__, self._provider).emit(**to_record(event))

    def close(self, timeout: float) -> None:
        """Ask the app's SDK to send what it holds. Shutting it down is left to the app, or to the SDK's exit handler."""
        flush = getattr(self._provider or self._logs.get_logger_provider(), "force_flush", None)  # not in the API
        if flush is None:
            return
        answer: list[object] = []

        def ask() -> None:
            try:
                answer.append(flush(int(timeout * 1000)))
            except Exception as exc:  # noqa: BLE001  # an exporter's own: its message may name what it could not send
                answer.append(False)
                logger.warning("OpenTelemetry's flush failed: %s", type(exc).__name__)

        # On a thread of its own: the SDK's flush takes as long as its exporter does, whatever timeout it is given.
        asking = threading.Thread(target=ask, name="bast-otel-flush", daemon=True)
        asking.start()
        asking.join(timeout)
        if not answer or answer[0] is False:
            logger.warning("OpenTelemetry did not confirm that the last error events were sent")


def _logs_sent_too() -> bool:
    """Whether a logging handler of OpenTelemetry's own (any class defined in one of its packages) takes errors."""
    loggers = [logging.getLogger(), *list(logging.root.manager.loggerDict.values())]
    handlers = {handler for each in loggers if isinstance(each, logging.Logger) for handler in each.handlers}
    return any(
        _takes_errors(handler)
        for handler in handlers
        if any(cls.__module__.startswith("opentelemetry.") for cls in type(handler).__mro__)
    )


def _takes_errors(handler: logging.Handler) -> bool:
    record = logging.LogRecord("bast", logging.ERROR, __file__, 0, "", None, None)
    try:
        return record.levelno >= handler.level and bool(handler.filter(record))
    except Exception:  # noqa: BLE001  # an app's filter that needs more of a record than this one has
        return True


def to_record(event: ErrorEvent) -> dict[str, Any]:
    """`event` as the arguments of `opentelemetry.logs.Logger.emit`."""
    from opentelemetry.logs import SeverityNumber

    fatal = event.level == "critical"
    return {
        "timestamp": (event.time - _EPOCH) // timedelta(microseconds=1) * 1000,
        "context": _context(event),
        "severity_number": SeverityNumber.FATAL if fatal else SeverityNumber.ERROR,
        "severity_text": "FATAL" if fatal else "ERROR",
        "body": _text(event.message),
        "event_name": None if event.type is None else "exception",
        "attributes": _attributes(event),
    }


def _context(event: ErrorEvent) -> "Context":
    """The event's own trace and span. Always said, none included: this is the reporting thread, and what is active on
    it is no concern of the event's."""
    from opentelemetry.context import Context
    from opentelemetry.trace import INVALID_SPAN, NonRecordingSpan, SpanContext, TraceFlags, set_span_in_context

    span = INVALID_SPAN
    if event.trace_id is not None and event.span_id is not None:
        flags = TraceFlags(TraceFlags.SAMPLED if event.trace_sampled else TraceFlags.DEFAULT)
        span = NonRecordingSpan(SpanContext(int(event.trace_id, 16), int(event.span_id, 16), False, flags))
    return set_span_in_context(span, Context())


def _attributes(event: ErrorEvent) -> dict[str, str | int]:
    """The hook's tags, then Bast's, which win: OpenTelemetry's names for the exception, Datadog's (`error.*`: it does
    not read the others), and for the rest `bast.*`, as on Bast's spans."""
    first = event.exceptions[0] if event.exceptions else None
    kind = event.type if first is None else _class(first)
    message = None if first is None else first.message
    stack = _stack(event.exceptions) if any(each.frames for each in event.exceptions) else None
    where = event.logged_in
    own: dict[str, str | int | None] = {
        "exception.type": kind,
        "exception.message": message,
        "exception.stacktrace": stack,
        "error.kind": kind,
        "error.message": message,
        "error.stack": stack,
        "code.file.path": None if where is None else where.file,
        "code.function.name": None if where is None else where.function,
        "code.line.number": None if where is None else where.line,
        "bast.event_id": event.id,
        "bast.logger": event.logger,
        "bast.service": event.service,
        "bast.environment": event.environment,
        "bast.release": event.release,
        "bast.server_name": event.server_name,
        "bast.action": event.action,
        "bast.via": event.door,
        "bast.actor_type": event.actor_type,
        "bast.actor_id": event.actor_id,
        "bast.organization_id": event.organization_id,
        "bast.job": event.job,
        "bast.job_id": event.job_id,
        "bast.attempt": event.attempt,
        "bast.request_id": event.request_id,
        "bast.repeats": event.repeats or None,
    }
    found = {**event.tags, **{name: value for name, value in own.items() if value is not None}}
    return {_text(name): value if isinstance(value, int) else _text(value) for name, value in found.items()}


def _text(value: str) -> str:
    """`value` as UTF-8 can hold it: one lone surrogate makes the exporter lose every record it sends with this one."""
    return value.encode("utf-8", "replace").decode("utf-8")


def _class(error: ErrorException) -> str:
    return error.type if error.module is None else f"{error.module}.{error.type}"


def _stack(exceptions: tuple[ErrorException, ...]) -> str:
    """The exceptions as Python prints them, the outermost last. Between two there is only an empty line: an event does
    not say whether one was the other's cause, its context or a member of its group. Too long a text loses its middle."""
    raw = "\n\n".join("\n".join(_lines(each)) for each in reversed(exceptions)).encode("utf-8", "replace")
    if len(raw) > STACK_SIZE:
        half = (STACK_SIZE - len(_CUT)) // 2
        # `ignore`: the cut may go through a character
        return raw[:half].decode("utf-8", "ignore") + _CUT + raw[-half:].decode("utf-8", "ignore")
    return raw.decode("utf-8")


def _lines(error: ErrorException) -> Iterator[str]:
    if error.frames:
        yield "Traceback (most recent call last):"
        for frame in error.frames:
            yield from _frame(frame)
    yield _class(error) if error.message is None else f"{_class(error)}: {error.message}"


def _frame(frame: ErrorFrame) -> Iterator[str]:
    yield f'  File "{frame.file}", line {frame.line}, in {frame.function}'
    if frame.source is not None:
        yield f"    {frame.source}"
