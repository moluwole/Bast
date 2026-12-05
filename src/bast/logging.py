"""Structured logs: one JSON object per line, carrying the request, the action and actor, the job and the trace.

Use it from your app's logging setup:

    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    handler.addFilter(ContextFilter())

`ContextFilter` adds what Bast knows about where the line was logged from (the request id, the current
action's context, the running job, the active trace span); `JsonFormatter` writes it out. Both only read:
neither raises, and neither imports anything the app did not already import.
"""

import json
import sys
from datetime import UTC, datetime
from logging import Filter, Formatter, LogRecord
from typing import Any, Final

from bast import _request_id
from bast._context import _current  # pyright: ignore[reportPrivateUsage]

CONTEXT_FIELDS: Final[tuple[str, ...]] = (
    "request_id", "action", "via", "actor_type", "actor_id", "organization_id",
    "job", "job_id", "attempt", "trace_id", "span_id",
)  # fmt: skip
"""The fields `ContextFilter` puts on a record (each only when it has a value), in the order they are written."""

_STANDARD: Final = frozenset(
    vars(LogRecord("", 0, "", 0, "", None, None))
) | {"message", "asctime", "taskName"}
"""The attributes every record has: anything else on a record came from `extra=`."""


class ContextFilter(Filter):
    """Sets `CONTEXT_FIELDS` on each record, only those that have a value here. Never filters a record out."""

    def filter(self, record: LogRecord) -> bool:
        try:
            self._add(record)
        except Exception:  # noqa: BLE001  # a log line must never fail because of what it is annotated with
            pass
        return True

    @staticmethod
    def _add(record: LogRecord) -> None:
        fields: dict[str, Any] = {}
        request = _request_id.request_id()
        if request is not None:
            fields["request_id"] = request
        ctx = _current.get()
        if ctx is not None:
            if ctx.label != "context":
                fields["action"] = ctx.label
            fields["via"] = ctx.via
            fields["actor_type"] = ctx.actor.type
            if ctx.actor.id is not None:
                fields["actor_id"] = ctx.actor.id
            if ctx.organization_id is not None:
                fields["organization_id"] = ctx.organization_id
        if "bast.jobs.runtime" in sys.modules:
            from bast.jobs.runtime import current_job

            job = current_job()
            if job is not None:
                fields["job"], fields["job_id"], fields["attempt"] = job
        if "opentelemetry.trace" in sys.modules:
            from opentelemetry import trace

            span = trace.get_current_span().get_span_context()
            if span.is_valid:
                fields["trace_id"] = format(span.trace_id, "032x")
                fields["span_id"] = format(span.span_id, "016x")
        for name, value in fields.items():
            setattr(record, name, value)


class JsonFormatter(Formatter):
    """One JSON object per line: `time` (UTC, milliseconds, `Z`), `level`, `logger`, `message`, the context
    fields, any `extra=` keys (a value JSON cannot hold is written as its `str()`), and for a record logged
    with an exception `exc_type` and `traceback`, and for one logged with `stack_info` the `stack`. Newlines in
    values are escaped, so a line stays one line."""

    def format(self, record: LogRecord) -> str:
        try:
            return self._line(record)
        except Exception:  # noqa: BLE001  # logging must not take the caller down with it
            return json.dumps({"level": "ERROR", "logger": "bast.logging", "message": "log record could not be formatted"})

    def _line(self, record: LogRecord) -> str:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001  # bad %-arguments
            message = str(record.msg)
        when = datetime.fromtimestamp(record.created, UTC)
        out: dict[str, Any] = {
            "time": when.strftime("%Y-%m-%dT%H:%M:%S.") + f"{when.microsecond // 1000:03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "message": message,
        }
        for name in CONTEXT_FIELDS:
            value = getattr(record, name, None)
            if value is not None:
                out[name] = value
        for name, value in vars(record).items():
            if name not in _STANDARD and name not in out:
                out[name] = value
        if record.exc_info and record.exc_info[0] is not None:
            out["exc_type"] = record.exc_info[0].__name__
            out["traceback"] = self.formatException(record.exc_info)
        if record.stack_info:
            out["stack"] = self.formatStack(record.stack_info)
        return json.dumps(out, default=str)
