"""From a log record to the reporters: one event per exception, throttled, through the app's hook, then a queue that
one background thread empties.

`capture` runs where the error was logged (a request, a job, a garbage collection), so it never raises, does no I/O
and never waits for a reporter. Two rules follow, and a change here must keep them:

- **It can run inside itself.** Python may collect garbage at any allocation, and an object collected then can log an
  error on the same thread ("Task exception was never retrieved"). So the lock is re-entrant, no code under it depends
  on the state staying put between two lines, and the queue is a `SimpleQueue`, whose `put` may be re-entered.
- **The process may fork** after the app is built. The child has no reporting thread, and a lock another thread held
  stays held in it for ever: the first error in a new process starts with a new lock, queue and thread.
"""

import logging
import os
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from logging import LogRecord
from queue import Empty, SimpleQueue
from typing import Any, Final, cast

from bast._context import origin_of, take_span
from bast.error_reports.event import ErrorEvent, EventRules, ErrorException, build_event, frame_in_app, keep_template, outline, under
from bast.error_reports.reporter import ErrorReporter, ErrorReportHook
from bast.errors import CAUSE, LoggedError
from bast.logging import current_facts, current_span

logger = logging.getLogger("bast.error_reports")

APP_LOGGER: Final = "bast.error_reports.app"
"""Where `bast.report_error` logs."""
QUEUE_SIZE: Final = 100
"""Events that may wait for the reporting thread; more are dropped, and counted."""
ONCE_FOR: Final = 5.0
"""Seconds one exception object counts as the failure already reported: a server logs again what Bast logged. After
that it is a new failure (an app may keep an exception and raise it again and again)."""
MAX_THROTTLED: Final = 1000
"""Places the throttle remembers; the oldest is forgotten first."""
WARN_EVERY: Final = 60.0
"""Seconds between two warnings about the same trouble."""
MAX_TAGS: Final = 20
MAX_TAG: Final = 200

_IGNORED: Final = ("bast.error_reports", "sentry_sdk", "urllib3", "opentelemetry", "_granian.utils")
"""Loggers of the reporters' own tools: a tracker that cannot be reached must not report that to itself. Granian uses
its one only for an error that left the app, as text with no exception: `escaped` has already reported it."""
_REPORTED: Final = "__bast_reported__"
_GONE: Final = frozenset({("starlette.requests", "ClientDisconnect"), ("starlette.websockets", "WebSocketDisconnect")})
"""The client went away: no error of the app's, and anyone could make as many as they like. By name: only the doors
import the web framework."""


@dataclass
class _Throttled:
    since: float
    held: int = 0
    event: ErrorEvent | None = None
    """The last event sent from this place; None before there is one."""


@dataclass
class _Close:
    until: float
    done: threading.Event


type _Item = ErrorEvent | threading.Event | _Close


class ErrorReports:
    """The running app's error reporting (`Hooks.error_reports`): its reporters, throttle, hook and queue."""

    def __init__(
        self,
        reporters: Mapping[str, ErrorReporter],
        rules: EventRules,
        *,
        window: float,
        hook: ErrorReportHook | None = None,
        clock: Callable[[], float] = time.monotonic,
        reopen: Callable[[], Mapping[str, ErrorReporter]] | None = None,
    ) -> None:
        self.reporters = reporters
        self._rules = rules
        self._window = window
        self._hook = hook
        self._clock = clock
        self._reopen = reopen
        self._closed = False
        self._busy = threading.local()
        """`on` while this thread runs the app's hook or a reporter: an error either logs is not reported."""
        self._throttled: dict[tuple[str | int | None, ...], _Throttled] = {}
        self._warned: dict[str, float] = {}
        self._new_process()

    def _new_process(self) -> None:
        self._lock = threading.RLock()
        self._queue: SimpleQueue[_Item] = SimpleQueue()
        self._thread: threading.Thread | None = None
        self._dropped = 0
        self._sending: ErrorEvent | None = None
        self._pid = os.getpid()  # last: from here on another thread may use the rest

    def start(self) -> None:
        """Serving starts: after a `close` (an app served twice in one process) the reporters are built again."""
        if self._closed and self._reopen is not None:
            self.reporters = self._reopen()
            self._closed = False

    def outline(self, error: BaseException) -> tuple[ErrorException, ...]:
        """What an event would say of `error`, for `bast.errors.caused_by`."""
        return outline(error, self._rules)

    def capture(self, record: LogRecord) -> None:
        """Report the error `record` tells of, unless it is one of the reporters' own, already reported, held back by
        the throttle or dropped by the app's hook. Never raises."""
        if self._closed or getattr(self._busy, "on", False):
            return
        if record.name != APP_LOGGER and under(record.name, *_IGNORED):
            return
        try:
            self._capture(record)
        except Exception as exc:  # noqa: BLE001  # the app's own error handling goes on
            self._warn("capture", "An error could not be reported: %s", type(exc).__name__)

    def escaped(self, error: Exception) -> None:
        """`error` is about to leave the app for its server, which logs it in its own way. Nothing in Bast may have
        logged it (an error in a middleware on a WebSocket), so it is reported here; one already reported is not."""
        about = (type(error), error, error.__traceback__)
        record = LogRecord("bast", logging.ERROR, __file__, 0, "An error left the app", None, about)
        keep_template(record)
        self.capture(record)

    def _capture(self, record: LogRecord) -> None:
        handed = getattr(record, "bast_error", None)
        given = handed if isinstance(handed, LoggedError) else None
        if given is not None and not given.report:
            return
        error = record.exc_info[1] if record.exc_info else None
        if error is None and given is not None:
            error = given.error
        if os.getpid() != self._pid:
            self._new_process()
        now = self._clock()
        if error is not None and (_client_left(error) or self._reported(error, now)):
            return
        error_type = None if given is None else given.type
        facts = _facts(error, given)
        key = _place(record, error, error_type, facts)
        with self._lock:
            repeats = self._due(key, now)
        if repeats is None:
            return
        # Handed over by a call that wrote the class alone: its message may hold a password or a URL. A call that logged
        # the exception itself has the message in its traceback, so there the app's own setting decides.
        withhold = given is not None and not record.exc_info
        event = build_event(record, facts, self._rules, error=error, error_type=error_type, withhold=withhold)
        event = self._hooked(replace(event, repeats=repeats), error)
        throttled = self._throttled.get(key)
        if event is None:
            if throttled is not None:  # nothing was sent: the next one, which may differ, is not held back
                throttled.since = now - self._window
                throttled.held += repeats
            return
        if throttled is not None:
            throttled.event = event
        self._put(event)

    @staticmethod
    def _reported(error: BaseException, now: float) -> bool:
        """Whether this very exception was reported in the last `ONCE_FOR` seconds; if not, it now is."""
        last = vars(error).get(_REPORTED)
        if last is not None and now - last < ONCE_FOR:
            return True
        BaseException.__setattr__(error, _REPORTED, now)  # past a class's own `__setattr__` (a frozen dataclass)
        return False

    def _due(self, key: tuple[str | int | None, ...], now: float) -> int | None:
        """How many errors from this place were held back since the last one sent; None: hold this one back too."""
        if self._window <= 0:
            return 0
        known = self._throttled.get(key)
        if known is not None and now - known.since < self._window:
            known.held += 1
            return None
        self._throttled.pop(key, None)  # so the place is the newest again
        self._throttled[key] = _Throttled(now, event=None if known is None else known.event)
        while len(self._throttled) > MAX_THROTTLED:
            self._throttled.pop(next(iter(self._throttled)), None)
        return 0 if known is None else known.held

    def _hooked(self, event: ErrorEvent, error: BaseException | None) -> ErrorEvent | None:
        """`event` with the tags the app's hook gave it; None when the hook dropped it. Only the tags are taken: a hook
        cannot put anything else back into the event."""
        if self._hook is None:
            return event
        self._busy.on = True
        try:
            answer = cast(object, self._hook(event, error))
            if answer is None:
                return None
            if not isinstance(answer, ErrorEvent):
                raise TypeError("error_report_hook must return the event or None")
            tags = _tags(answer.tags)
        except Exception as exc:  # noqa: BLE001
            self._warn("hook", "The error_report_hook failed; the event is sent without its tags: %s", type(exc).__name__)
            tags = {"hook_failed": "true"}
        finally:
            self._busy.on = False
        return replace(event, tags=tags)

    def _put(self, event: ErrorEvent) -> None:
        if self._queue.qsize() >= QUEUE_SIZE:
            self._dropped += 1
            self._warn("queue", "The error reporters are too slow: %d events were dropped so far", self._dropped)
            return
        self._send(event)

    def _send(self, item: _Item) -> None:
        self._queue.put(item)
        with self._lock:
            if self._thread is not None:
                return
            thread = self._thread = threading.Thread(
                target=self._run, args=(self._queue, self.reporters), name="bast-error-reports", daemon=True
            )
        try:
            thread.start()  # not under the lock: it waits for the new thread, which may log an error before it runs
        except RuntimeError as exc:  # no thread to be had just now: what is queued waits for the next error's try
            self._thread = None
            self._warn("thread", "The error reporting thread could not start: %s", type(exc).__name__)

    def _run(self, items: "SimpleQueue[_Item]", reporters: Mapping[str, ErrorReporter]) -> None:
        """The reporting thread: hands each event to every reporter, until a close. It keeps to the reporters it began
        with: one that hangs past a close must not close those of the next serving."""
        self._busy.on = True
        while True:
            item = items.get()
            if isinstance(item, ErrorEvent):
                self._sending = item
                for name, reporter in reporters.items():
                    self._call(name, reporter.send, item)
                if self._sending is item:
                    self._sending = None
            elif isinstance(item, threading.Event):
                item.set()
            else:
                for done, (name, reporter) in enumerate(reporters.items()):
                    left = max(0.0, item.until - time.monotonic())
                    self._call(name, reporter.close, left / (len(reporters) - done))  # one that is slow leaves the rest time
                item.done.set()
                return

    def _call(self, name: str, method: Callable[[Any], None], argument: object) -> None:
        try:
            method(argument)
        except BaseException as exc:  # noqa: BLE001  # nothing a reporter raises may end the thread
            self._warn(name, "The error reporter %r failed: %s", name, type(exc).__name__)

    def flush(self, timeout: float) -> bool:
        """Wait until every event queued so far was handed to the reporters; False when `timeout` seconds pass first."""
        if os.getpid() != self._pid:
            self._new_process()
        done = threading.Event()
        self._send(done)
        return done.wait(timeout)

    def close(self, timeout: float) -> None:
        """Send the counts still held back, let the reporters finish and close them, in at most `timeout` seconds."""
        if self._closed:
            return
        self._closed = True
        if os.getpid() != self._pid:
            self._new_process()
        with self._lock:
            held, self._throttled = list(self._throttled.values()), {}
        for place in held:
            if place.held and place.event is not None:
                self._send(replace(place.event, id=uuid.uuid4().hex, repeats=place.held))
        closing = _Close(time.monotonic() + timeout, threading.Event())
        self._send(closing)
        thread = self._thread
        lost = self._dropped
        if closing.done.wait(timeout):
            if thread is not None:
                thread.join(max(0.0, closing.until - time.monotonic()))
        else:
            lost += self._abandon(closing)
        if lost:
            logger.warning("The app stopped with %d error events not sent", lost)
        self._thread = None  # a reporter that still hangs keeps its thread, which ends with the process
        self._queue = SimpleQueue()
        self._dropped = 0
        self._sending = None

    def _abandon(self, closing: _Close) -> int:
        """Take what still waits out of the queue, and say how many events that was. The thread gets `closing` alone,
        so it ends if its reporter ever comes back."""
        waiting = int(self._sending is not None)
        try:
            while True:
                waiting += isinstance(self._queue.get_nowait(), ErrorEvent)
        except Empty:
            self._queue.put(closing)
        return waiting

    def _warn(self, about: str, message: str, *args: object) -> None:
        now = self._clock()
        last = self._warned.get(about)
        if last is None or now - last >= WARN_EVERY:
            self._warned[about] = now
            logger.warning(message, *args)


def _client_left(error: BaseException) -> bool:
    return any((cls.__module__, cls.__qualname__) in _GONE for cls in type(error).__mro__)


def _facts(error: BaseException | None, given: LoggedError | None) -> dict[str, Any]:
    """Where the error happened: what the log call says, then the context the exception failed in, then the one it is
    logged in. The last two are never mixed: one action's name with another's actor would be wrong.

    The log call knows how the work arrived, so its `via` wins over that of an action run by another (`internal`). The
    context knows best which action failed, so the log call's `action` counts only when no context was open."""
    facts: dict[str, Any] = current_facts()
    origin: Mapping[str, str | int] = {} if error is None else origin_of(error)
    if origin:
        for name in ("action", "via", "actor_type", "actor_id", "organization_id"):
            facts.pop(name, None)
        facts.update(origin)
    span = current_span() if error is None else take_span(error, current_span())
    if span is not None:  # the action's span if it failed in one, though that has ended; else the one it is logged in
        facts["trace_id"], facts["span_id"], facts["trace_sampled"] = span
    if given is not None:
        facts = {**given.facts, **facts, **{name: value for name, value in given.facts.items() if name != "action"}}
    return facts


def _place(
    record: LogRecord, error: BaseException | None, error_type: str | None, facts: Mapping[str, Any]
) -> tuple[str | int | None, ...]:
    """What the throttle counts as one error: the logger, the exception's class, the line that raised it and the app's
    own line that led there (two bugs may fail on one line of a library), and what it stands for (`caused_by`). Without a traceback, the line of the log
    call; without an exception, the error's name and the job too."""
    if error is None:
        return (record.name, error_type, facts.get("job"), record.pathname, record.lineno)
    cls = type(error)
    raised: tuple[str | int | None, ...] = (record.pathname, record.lineno)
    ours: tuple[str | int | None, ...] = (None, None)
    tb = error.__traceback__
    while tb is not None:
        raised = (tb.tb_frame.f_code.co_filename, tb.tb_lineno)
        if frame_in_app(tb.tb_frame):
            ours = raised
        tb = tb.tb_next
    kept: tuple[ErrorException, ...] = vars(error).get(CAUSE, ())
    return (record.name, cls.__module__, cls.__qualname__, *raised, *ours, *(each.type for each in kept[:1]))


def _tags(given: Mapping[Any, Any]) -> dict[str, str]:
    kept: dict[str, str] = {}
    for key, value in given.items():
        if isinstance(key, str) and isinstance(value, str) and len(kept) < MAX_TAGS:
            kept[key[:MAX_TAG]] = value[:MAX_TAG]
    return kept
