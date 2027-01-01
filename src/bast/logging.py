"""Structured logs: one JSON object per line, carrying the request, the action and actor, the job and the trace.

Use it from your app's logging setup:

    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    handler.addFilter(ContextFilter())

`ContextFilter` adds what Bast knows about where the line was logged from (the request id, the current
action's context, the running job, the active trace span); `JsonFormatter` writes it out, and `TextFormatter`
is the plain-text formatter for apps that do not want JSON. None of them raises, and the filter imports
nothing the app did not already import.

Both formatters write an exception's traceback without its message unless `LOG_EXCEPTION_MESSAGES` is on
(or the formatter is built with `exception_messages=True`): each exception in the chain, an exception
group's members included, is written as its qualified class and its frames (file, line and function), never
`str(exc)`, its notes or the frames' source lines.
"""

import json
import sys
import traceback
from datetime import UTC, datetime
from logging import Filter, Formatter, LogRecord
from types import TracebackType
from typing import Any, Final, Literal

from bast import _request_id
from bast._context import SpanIds, _current, context_facts  # pyright: ignore[reportPrivateUsage]

CONTEXT_FIELDS: Final[tuple[str, ...]] = (
    "request_id", "action", "via", "actor_type", "actor_id", "organization_id",
    "job", "job_id", "attempt", "trace_id", "span_id",
)  # fmt: skip
"""The fields `ContextFilter` puts on a record (each only when it has a value), in the order they are written."""

_STANDARD: Final = frozenset(
    vars(LogRecord("", 0, "", 0, "", None, None))
) | {"message", "asctime", "taskName", "bast_error"}
"""The attributes every record has, and the one `bast.errors.logged` adds for error reporting: anything else on a
record came from `extra=`."""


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
        for name, value in current_facts().items():
            setattr(record, name, value)


def current_facts() -> dict[str, Any]:
    """The `CONTEXT_FIELDS` that have a value where this is called."""
    fields: dict[str, Any] = {}
    request = _request_id.request_id()
    if request is not None:
        fields["request_id"] = request
    ctx = _current.get()
    if ctx is not None:
        fields.update(context_facts(ctx))
    if "bast.jobs.runtime" in sys.modules:
        from bast.jobs.runtime import current_job

        job = current_job()
        if job is not None:
            fields["job"], fields["job_id"], fields["attempt"] = job
    span = current_span()
    if span is not None:
        fields["trace_id"], fields["span_id"], _ = span
    return fields


def current_span() -> SpanIds | None:
    """The ids of the active OpenTelemetry span; None without one."""
    if "opentelemetry.trace" not in sys.modules:
        return None
    from opentelemetry import trace

    span = trace.get_current_span().get_span_context()
    if not span.is_valid:
        return None
    return format(span.trace_id, "032x"), format(span.span_id, "016x"), span.trace_flags.sampled


_GROUP_WIDTH: Final = 15
"""Most members of one exception group written out, as the standard library's `traceback` does."""
_GROUP_DEPTH: Final = 10
"""Deepest nesting of exception groups written out, as the standard library's `traceback` does."""

_RECURSIVE_CUTOFF: Final = 3
"""Times one frame repeated in a row is written before the rest are counted, as the standard library's `traceback` does."""

_CAUSE: Final = "\nThe above exception was the direct cause of the following exception:\n\n"
_CONTEXT: Final = "\nDuring handling of the above exception, another exception occurred:\n\n"


def _messages_on() -> bool:
    """`LOG_EXCEPTION_MESSAGES`, read when a record is formatted (so `configure_settings` after the logging
    setup counts). Settings that cannot be read withhold the message: fail closed. Before an app configures its
    settings, `get_settings` reads them from the environment and `.env` and keeps them, as any first use does;
    `Bast(...)` replaces them. Invalid settings are read again for each record with an exception, and withheld."""
    try:
        from bast.settings import get_settings

        return get_settings().log_exception_messages is True
    except Exception:  # noqa: BLE001  # a log line must not fail because the settings are broken
        return False


def _class_name(cls: type[BaseException]) -> str:
    """The exception's class as the standard library's traceback names it: `module.QualName`, the module left
    out for builtins and `__main__`."""
    module = getattr(cls, "__module__", None)
    name = getattr(cls, "__qualname__", None) or getattr(cls, "__name__", "?")
    return name if module in (None, "builtins", "__main__") else f"{module}.{name}"


def _withheld(exc: BaseException) -> str:
    """The traceback of `exc` as `traceback.format_exception` writes it, chain and groups included, but each
    frame as its file, line and function alone (no source line: a literal in the code can be a value too) and
    each exception's line cut down to its class: no message, no notes, no SyntaxError source text."""
    return "".join(_chain(exc, "", 0, set())).rstrip("\n")


def _chain(exc: BaseException, indent: str, depth: int, seen: set[int]) -> list[str]:
    links: list[tuple[BaseException, str]] = []  # outermost first: (exception, the sentence that follows it)
    current: BaseException | None = exc
    separator = ""
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        links.append((current, separator))
        if current.__cause__ is not None:
            current, separator = current.__cause__, _CAUSE
        elif current.__context__ is not None and not current.__suppress_context__:
            current, separator = current.__context__, _CONTEXT
        else:
            current = None
    lines: list[str] = []
    for link, separator in reversed(links):  # the root cause first, as Python prints it
        lines.extend(_one(link, indent, depth, seen))
        if separator:
            lines.extend(indent + part for part in separator.splitlines(keepends=True))
    return lines


def _one(exc: BaseException, indent: str, depth: int, seen: set[int]) -> list[str]:
    lines: list[str] = []
    if exc.__traceback__ is not None:
        lines.append(indent + "Traceback (most recent call last):\n")
        lines.extend(indent + line for line in _frames(exc.__traceback__))
    lines.append(indent + _class_name(type(exc)) + "\n")
    if isinstance(exc, BaseExceptionGroup):
        members: tuple[BaseException, ...] = exc.exceptions  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        if depth >= _GROUP_DEPTH:
            lines.append(indent + f"  ... (max_group_depth is {_GROUP_DEPTH})\n")
            return lines
        for number, member in enumerate(members[:_GROUP_WIDTH], 1):
            lines.append(indent + f"  +---------------- {number} ----------------\n")
            lines.extend(_chain(member, indent + "    | ", depth + 1, seen))
        if len(members) > _GROUP_WIDTH:
            lines.append(indent + "  +---------------- ... ----------------\n")
            lines.append(indent + f"    | and {len(members) - _GROUP_WIDTH} more exceptions\n")
        lines.append(indent + "  +------------------------------------\n")
    return lines


def _frames(tb: TracebackType) -> list[str]:
    """Each frame as `File "...", line N, in name`, a run of one frame repeated (recursion) cut to three and a
    count, as `traceback.StackSummary.format` does."""
    lines: list[str] = []
    last: tuple[str, int | None, str] | None = None
    repeated = 0
    for frame in traceback.StackSummary.extract(traceback.walk_tb(tb), lookup_lines=False):
        where = (frame.filename, frame.lineno, frame.name)
        if where == last:
            repeated += 1
            if repeated >= _RECURSIVE_CUTOFF:
                continue
        else:
            if repeated >= _RECURSIVE_CUTOFF:
                lines.append(_repeated(repeated - _RECURSIVE_CUTOFF + 1))
            last, repeated = where, 0
        lines.append(f'  File "{frame.filename}", line {frame.lineno}, in {frame.name}\n')
    if repeated >= _RECURSIVE_CUTOFF:
        lines.append(_repeated(repeated - _RECURSIVE_CUTOFF + 1))
    return lines


def _repeated(count: int) -> str:
    return f"  [Previous line repeated {count} more time{'s' if count > 1 else ''}]\n"


class _ExceptionText(Formatter):
    """`formatException` with the message withheld unless `exception_messages` (or, when that is `None`,
    `LOG_EXCEPTION_MESSAGES`) says to keep it."""

    def __init__(
        self,
        fmt: str | None = None,
        datefmt: str | None = None,
        style: Literal["%", "{", "$"] = "%",
        validate: bool = True,
        *,
        defaults: dict[str, Any] | None = None,
        exception_messages: bool | None = None,
    ) -> None:
        super().__init__(fmt, datefmt, style, validate, defaults=defaults)
        self.exception_messages = exception_messages
        """Keep exception messages (`True`), withhold them (`False`), or follow `LOG_EXCEPTION_MESSAGES` (`None`)."""

    def formatException(self, ei: Any) -> str:  # noqa: N802  # the standard library's name
        keep = _messages_on() if self.exception_messages is None else self.exception_messages
        if keep:
            return super().formatException(ei)
        exc: object = ei[1] if isinstance(ei, tuple) else None  # pyright: ignore[reportUnknownVariableType]
        return _withheld(exc) if isinstance(exc, BaseException) else ""


class TextFormatter(_ExceptionText):
    """`logging.Formatter`, with the same arguments and output, except that a record's exception is written
    without its message unless `LOG_EXCEPTION_MESSAGES` is on (or `exception_messages=True`). It neither reads
    nor leaves the record's cached `exc_text`, which a standard formatter on another handler fills with the
    message, and it never raises: a record it cannot format (arguments that do not fit the message) is written
    as its template and withheld traceback, not handed to `Handler.handleError`, which prints the message."""

    def format(self, record: LogRecord) -> str:
        cached = record.exc_text
        record.exc_text = None
        try:
            return super().format(record)
        except Exception:  # noqa: BLE001  # never raise: `handleError` would print the logged exception, message and all
            return self._fallback(record)
        finally:
            record.exc_text = cached

    def _fallback(self, record: LogRecord) -> str:
        """The line for a record the format could not take (%-arguments that do not fit the message, say): the
        level, the logger, the call's template and the traceback, withheld as usual."""
        try:
            line = f"{record.levelname} {record.name} {record.msg!s} (log arguments did not fit the message)"
            if record.exc_info and record.exc_info[1] is not None:
                line += "\n" + self.formatException(record.exc_info)
            return line
        except Exception:  # noqa: BLE001
            return "ERROR bast.logging log record could not be formatted"


class JsonFormatter(_ExceptionText):
    """One JSON object per line: `time` (UTC, milliseconds, `Z`), `level`, `logger`, `message`, the context
    fields, any `extra=` keys (a value JSON cannot hold is written as its `str()`), and for a record logged
    with an exception `exc_type` and `traceback` (without the exception's message unless
    `LOG_EXCEPTION_MESSAGES` is on, or the formatter is built with `exception_messages=True`), and for one logged
    with `stack_info` the `stack`. Newlines in values are escaped, so a line stays one line."""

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
