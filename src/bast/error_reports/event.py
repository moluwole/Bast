"""What an error event holds, and the one place that decides it.

An event is built field by field from a log record, its exception and a few facts about where it happened. Nothing is
copied from a request, a frame's locals or an exception's text, so there is nothing to remove afterwards: a value is
in an event only if a line here puts it there. The app may ask for five more items (`Include`); the rest cannot be
turned on.
"""

import linecache
import socket
import sys
import sysconfig
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from logging import CRITICAL, ERROR, LogRecord
from pathlib import Path, PurePosixPath
from types import FrameType, TracebackType
from typing import Any, Final, Literal, cast
from weakref import WeakKeyDictionary

from bast.errors import CAUSE

type Include = Literal["exception_messages", "log_arguments", "source_lines", "actor_ids", "server_name"]
"""What an app may add to its events (`ERROR_REPORTS_INCLUDE`)."""

_CHAIN: Final = 10
"""Most exceptions taken from one chain of causes and contexts."""
_GROUP: Final = 15
"""Most members taken from one exception group."""
_EXCEPTIONS: Final = 50
"""Most exceptions in one event, whatever its groups hold."""
_FIRST_FRAMES: Final = 20
_LAST_FRAMES: Final = 80
"""A longer traceback keeps its first 20 frames and its last 80."""
_TEXT: Final = 1000
"""Most characters of a message the app asked to keep."""
_SOURCE: Final = 200
"""Most characters of a source line the app asked to keep."""


@dataclass(frozen=True)
class ErrorFrame:
    """One frame of a traceback: where the code is, never what it held."""

    file: str
    """The file from its top package down (`shop/actions.py`), never its full path."""
    function: str
    line: int | None
    module: str | None
    in_app: bool
    """False for Bast's own code, the standard library and installed packages."""
    source: str | None = None
    """The line of code, only with `source_lines` in `ERROR_REPORTS_INCLUDE`."""


@dataclass(frozen=True)
class ErrorException:
    """One exception of a chain or group: its class and frames."""

    type: str
    """The class's qualified name, without its module."""
    module: str | None
    """The class's module; None for a built-in."""
    frames: tuple[ErrorFrame, ...]
    """The outermost call first, the line that raised last."""
    message: str | None = None
    """The exception's text, only with `exception_messages` in `ERROR_REPORTS_INCLUDE`."""


@dataclass(frozen=True)
class ErrorEvent:
    """One error, as every reporter gets it. A field is None when it does not apply where the error happened."""

    id: str
    """32 hex characters."""
    time: datetime
    """When it was logged, in UTC."""
    level: Literal["error", "critical"]
    logger: str
    """The name of the logger it was logged on."""
    message: str
    """The log call's template, its arguments left out; `<logger>: (message removed)` for a logger that is neither
    Bast's own nor named in `ERROR_REPORTS_LOGGERS`, and for a record made in another process."""
    type: str | None
    """The class of the outermost exception, or the name Bast gives an error that has no exception."""
    exceptions: tuple[ErrorException, ...]
    """The outermost first, then its cause or context, and so on; a group's members come right after the group."""
    service: str
    """`APP_NAME`."""
    environment: str
    """`SENTRY_ENVIRONMENT`, else `APP_ENV`."""
    logged_in: ErrorFrame | None = None
    """The log call, for an error with no frames of its own: no exception, or one that was never raised."""
    release: str | None = None
    """`SENTRY_RELEASE`."""
    server_name: str | None = None
    """This machine's name, only with `server_name` in `ERROR_REPORTS_INCLUDE`."""
    action: str | None = None
    """The action that failed, or the label of the context it failed in."""
    door: str | None = None
    """How the work arrived: `rest`, `graphql`, `tool`, `page`, `websocket`, `job` or `internal`."""
    actor_type: str | None = None
    actor_id: str | None = None
    """Who it ran as, only with `actor_ids` in `ERROR_REPORTS_INCLUDE`."""
    organization_id: str | None = None
    """The organization it ran in, only with `actor_ids` in `ERROR_REPORTS_INCLUDE`."""
    job: str | None = None
    job_id: str | None = None
    attempt: int | None = None
    """Which attempt of the job failed, counted from 1."""
    request_id: str | None = None
    trace_id: str | None = None
    span_id: str | None = None
    trace_sampled: bool | None = None
    """Whether the trace is one that is kept, as far as this process knows; None without a trace."""
    repeats: int = 0
    """How many errors like this one were held back since the last one sent (`ERROR_REPORTS_WINDOW`)."""
    tags: Mapping[str, str] = field(default_factory=dict[str, str])
    """What the app's `error_report_hook` added."""


@dataclass(frozen=True)
class EventRules:
    """What the app's settings say about every event."""

    service: str
    environment: str
    release: str | None = None
    include: frozenset[Include] = frozenset()
    loggers: tuple[str, ...] = ()
    """The app's loggers whose message templates may be sent, each with those under it."""


_TEMPLATES: Final[WeakKeyDictionary[LogRecord, str]] = WeakKeyDictionary()
"""The template each record was made with. `record.msg` cannot be trusted by the time an event is built: a filter that
redacts, or a `QueueHandler`, writes the finished text into it, values and all."""


def keep_template(record: LogRecord, template: object = None) -> None:
    """Remember the template `record` was made with (`record.msg` unless given), before any filter sees the record."""
    given = record.msg if template is None else template
    if isinstance(given, str):
        try:
            _TEMPLATES[record] = given
        except TypeError:  # an app's own record class that cannot be a key: its events have no message
            pass


class TemplateKeeper:
    """A log record factory that keeps the template of each ERROR record, around the factory that was set before."""

    def __init__(self, factory: Callable[..., LogRecord]) -> None:
        self._factory = factory

    def __call__(self, name: str, level: int, pathname: str, lineno: int, msg: object, *rest: Any, **named: Any) -> LogRecord:
        record = self._factory(name, level, pathname, lineno, msg, *rest, **named)
        # `logging.makeLogRecord` makes a record with an empty message and no level, and fills it in later.
        if isinstance(msg, str) and msg and level >= ERROR:
            keep_template(record, msg)
        return record


def build_event(
    record: LogRecord,
    facts: Mapping[str, Any],
    rules: EventRules,
    *,
    error: BaseException | None,
    error_type: str | None = None,
    withhold: bool = False,
) -> ErrorEvent:
    """The event for `record`. `facts` are the fields of `bast.logging.CONTEXT_FIELDS` that have a value.

    `error_type` names an error that has no exception. `withhold` keeps every exception message out even when the app
    asked for them, and the log call's arguments too: the call left the message out because it can hold a password or
    a URL, and an argument may say more than the class (the paths in a driver's traceback)."""
    include = rules.include
    messages = "exception_messages" in include and not withhold
    exceptions = () if error is None else _exceptions(error, messages, "source_lines" in include)
    ids = "actor_ids" in include
    return ErrorEvent(
        id=uuid.uuid4().hex,
        time=datetime.fromtimestamp(record.created, UTC),
        level="critical" if record.levelno >= CRITICAL else "error",
        logger=record.name,
        message=_message(record, rules, arguments="log_arguments" in include and not withhold),
        type=exceptions[0].type if exceptions else error_type,
        exceptions=exceptions,
        service=rules.service,
        environment=rules.environment,
        logged_in=None if any(each.frames for each in exceptions) else _logged_in(record),
        release=rules.release,
        server_name=socket.gethostname() if "server_name" in include else None,
        action=_text(facts.get("action")),
        door=_text(facts.get("via")),
        actor_type=_text(facts.get("actor_type")),
        actor_id=_text(facts.get("actor_id")) if ids else None,
        organization_id=_text(facts.get("organization_id")) if ids else None,
        job=_text(facts.get("job")),
        job_id=_text(facts.get("job_id")),
        attempt=facts.get("attempt"),
        request_id=_text(facts.get("request_id")),
        trace_id=_text(facts.get("trace_id")),
        span_id=_text(facts.get("span_id")),
        trace_sampled=facts.get("trace_sampled"),
    )


def _text(value: object) -> str | None:
    return None if value is None else str(value)


def under(name: str, *parents: str) -> bool:
    """Whether the logger `name` is one of `parents` or under one."""
    return any(name == parent or name.startswith(parent + ".") for parent in parents)


def _message(record: LogRecord, rules: EventRules, *, arguments: bool) -> str:
    """The template of a trusted logger. An app's own template may be an f-string with the value already in it, so it
    is kept only for a logger the app names. A record whose template is not known (made in another process, or copied
    by a queue) has none, and one the app has rewritten since keeps the first, without arguments."""
    template = _TEMPLATES.get(record)
    if template is None or not under(record.name, "bast", *rules.loggers):
        return f"{record.name}: (message removed)"
    if arguments and record.msg == template:
        try:
            return record.getMessage()[:_TEXT]
        except Exception:  # noqa: BLE001  # arguments that do not fit the template
            pass
    return template


_LIBRARY: Final = tuple(
    f"{each}/".replace("\\", "/") for each in (Path(__file__).parents[1], sysconfig.get_path("stdlib"))
)
"""Bast's own directory and the standard library's: a record names its file, but not the module."""


def _logged_in(record: LogRecord) -> ErrorFrame | None:
    """The frame of the log call; None for a record that does not say."""
    if not record.pathname:
        return None
    path = record.pathname.replace("\\", "/")
    return ErrorFrame(
        file=_file(path, None),
        function=record.funcName or "",
        line=record.lineno,
        module=None,
        in_app=not path.startswith(_LIBRARY) and _in_app(path, None),
    )


def outline(error: BaseException, rules: EventRules) -> tuple[ErrorException, ...]:
    """The classes and frames of `error` and its causes, without their messages, whatever `rules` say."""
    return _exceptions(error, False, "source_lines" in rules.include)


def _exceptions(error: BaseException, messages: bool, source: bool) -> tuple[ErrorException, ...]:
    found: list[ErrorException] = []
    _chain(error, messages, source, found, set())
    return tuple(found)


def _chain(
    error: BaseException, messages: bool, source: bool, found: list[ErrorException], seen: set[int]
) -> None:
    """`error`, its causes and contexts as Python's own traceback follows them, and each group's members."""
    current: BaseException | None = error
    for _ in range(_CHAIN):
        if current is None or id(current) in seen or len(found) >= _EXCEPTIONS:
            return
        seen.add(id(current))
        found.append(_one(current, messages, source))
        if isinstance(current, BaseExceptionGroup):
            members = cast("BaseExceptionGroup[BaseException]", current).exceptions
            for member in members[:_GROUP]:
                _chain(member, messages, source, found, seen)
        kept: tuple[ErrorException, ...] | None = vars(current).get(CAUSE)
        if kept is not None:
            found.extend(kept[: _EXCEPTIONS - len(found)])
            return
        if current.__cause__ is not None:
            current = current.__cause__
        else:
            current = None if current.__suppress_context__ else current.__context__


def _one(error: BaseException, messages: bool, source: bool) -> ErrorException:
    cls = type(error)
    message: str | None = None
    if messages:
        try:
            message = str(error)[:_TEXT]
        except Exception:  # noqa: BLE001  # an app's own `__str__`
            message = None
    module = cls.__module__
    return ErrorException(
        type=cls.__qualname__,
        module=None if module in ("builtins", "__main__") else module,
        frames=_frames(error.__traceback__, source),
        message=message,
    )


def _frames(tb: TracebackType | None, source: bool) -> tuple[ErrorFrame, ...]:
    calls: list[tuple[FrameType, int | None]] = []
    while tb is not None:
        calls.append((tb.tb_frame, tb.tb_lineno))
        tb = tb.tb_next
    if len(calls) > _FIRST_FRAMES + _LAST_FRAMES:
        calls = calls[:_FIRST_FRAMES] + calls[-_LAST_FRAMES:]
    return tuple(_frame(frame, line, source) for frame, line in calls)


def _frame(frame: FrameType, line: int | None, source: bool) -> ErrorFrame:
    path = frame.f_code.co_filename.replace("\\", "/")
    name = frame.f_globals.get("__name__")
    module = name if isinstance(name, str) else None
    text: str | None = None
    if source and line is not None:
        text = linecache.getline(frame.f_code.co_filename, line, frame.f_globals).strip()[:_SOURCE] or None
    return ErrorFrame(
        file=_file(path, module),
        function=frame.f_code.co_name,
        line=line,
        module=module,
        in_app=_in_app(path, module),
        source=text,
    )


def _file(path: str, module: str | None) -> str:
    """`path` from the module's top package down, or its last part alone: a full path often holds a person's name."""
    pure = PurePosixPath(path)
    if module is not None:
        tail = module.split(".")
        if pure.stem == "__init__":
            tail.append("__init__")
        if [*pure.parts[:-1], pure.stem][-len(tail) :] == tail:
            return "/".join(pure.parts[-len(tail) :])
    return pure.name


def frame_in_app(frame: FrameType) -> bool:
    """Whether `frame` runs the app's own code."""
    name = frame.f_globals.get("__name__")
    return _in_app(frame.f_code.co_filename.replace("\\", "/"), name if isinstance(name, str) else None)


def _in_app(path: str, module: str | None) -> bool:
    top = "" if module is None else module.partition(".")[0]
    if top == "bast" or (top in sys.stdlib_module_names and top != "__main__") or path.startswith("<frozen"):
        return False
    return "/site-packages/" not in path and "/dist-packages/" not in path
