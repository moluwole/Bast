"""What happens to an event between the log call and the reporters: once, the throttle, the hook and the queue."""

import json
import logging
import os
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from starlette.requests import ClientDisconnect
from starlette.websockets import WebSocketDisconnect

from bast._context import context
from bast import system
from bast import hooks as bast_hooks
from bast.error_reports import ErrorEvent
from bast.error_reports.event import EventRules
from bast.error_reports.reporters.memory import MemoryReporter
from bast.error_reports.runtime import QUEUE_SIZE, ErrorReports
from bast.errors import caused_by, logged

MARK = "s3cret-mark"


class Clock:
    now = 100.0

    def __call__(self) -> float:
        return self.now


class Case:
    """A runtime with a clock moved by hand and a reporter that keeps its events."""

    def __init__(self, *, window: float = 60, hook: Any = None, reporters: dict[str, Any] | None = None) -> None:
        self.clock = Clock()
        self.memory = MemoryReporter()
        self.reports = ErrorReports(
            {"memory": self.memory} if reporters is None else reporters,
            EventRules(service="shop", environment="test"),
            window=window, hook=hook, clock=self.clock,
        )  # fmt: skip

    def log(self, exc: BaseException | None, name: str = "bast.rest", *, line: int = 1, **extra: Any) -> None:
        info = None if exc is None else (type(exc), exc, exc.__traceback__)
        record = logging.LogRecord(name, logging.ERROR, __file__, line, "Unhandled error", (), info)
        vars(record).update(extra)
        self.reports.capture(record)

    @property
    def sent(self) -> list[ErrorEvent]:
        assert self.reports.flush(5)
        return self.memory.events


def one_place(exc: BaseException | None = None) -> BaseException:
    try:
        raise exc or KeyError(MARK)
    except BaseException as caught:  # noqa: BLE001
        return caught


def another_place(exc: BaseException | None = None) -> BaseException:
    try:
        raise exc or KeyError(MARK)
    except BaseException as caught:  # noqa: BLE001
        return caught


def test_an_error_becomes_one_event() -> None:
    case = Case()
    case.log(one_place())
    assert [(e.type, e.service, e.repeats) for e in case.sent] == [("KeyError", "shop", 0)]


@pytest.mark.parametrize("seconds,events", [(0, 1), (4.9, 1), (5.1, 2)])
def test_one_exception_object_is_one_event_for_five_seconds(seconds: float, events: int) -> None:
    case, exc = Case(window=0), one_place()
    case.log(exc)
    case.clock.now += seconds
    case.log(exc, name="granian")
    assert len(case.sent) == events


def test_a_cached_exception_raised_for_hours_is_still_reported() -> None:
    case, exc = Case(window=60), KeyError(MARK)
    for _ in range(10):
        case.log(one_place(exc))
        case.clock.now += 3600
    assert len(case.sent) == 10


def test_an_exception_that_refuses_attributes_is_one_event_too() -> None:
    class Closed(Exception):
        def __setattr__(self, name: str, value: object) -> None:
            raise AttributeError(name)

    case, exc = Case(window=0), one_place(Closed())
    case.log(exc)
    case.log(exc)
    assert len(case.sent) == 1


def test_the_throttle_sends_the_first_and_counts_the_rest() -> None:
    case = Case(window=60)
    for _ in range(5):
        case.log(one_place())
    case.clock.now += 61
    case.log(one_place())
    case.log(one_place())
    assert [e.repeats for e in case.sent] == [0, 4]


def test_a_window_of_zero_sends_every_error() -> None:
    case = Case(window=0)
    for _ in range(3):
        case.log(one_place())
    assert [e.repeats for e in case.sent] == [0, 0, 0]


def test_two_places_that_raise_one_class_do_not_hide_each_other() -> None:
    case = Case()
    case.log(one_place())
    case.log(another_place())
    assert len(case.sent) == 2


def _parses(text: str) -> BaseException:
    try:
        json.loads(text)
    except ValueError as exc:
        return exc
    raise AssertionError("did not raise")


def _parses_too(text: str) -> BaseException:
    try:
        json.loads(text)
    except ValueError as exc:
        return exc
    raise AssertionError("did not raise")


def test_two_bugs_that_fail_inside_one_library_line_do_not_hide_each_other() -> None:
    case = Case()
    case.log(_parses("{"))
    case.log(_parses("{"))
    case.log(_parses_too("{"))
    assert len(case.sent) == 2


def test_errors_without_a_traceback_are_told_apart_by_the_line_that_logs_them() -> None:
    case = Case()
    for line in (1, 2, 1, 2):
        case.log(None, line=line)
        case.log(KeyError(MARK), line=line)
    assert len(case.sent) == 4


def test_errors_without_an_exception_are_told_apart_by_job() -> None:
    case = Case()
    for job in ("a", "b", "a"):
        case.log(None, **logged("AttemptsExhausted", job=job))
    assert [(e.type, e.job) for e in case.sent] == [("AttemptsExhausted", "a"), ("AttemptsExhausted", "b")]


def test_held_back_counts_are_sent_at_close() -> None:
    case = Case()
    for _ in range(3):
        case.log(one_place())
    case.log(another_place())
    case.reports.close(5)
    assert [e.repeats for e in case.memory.events] == [0, 0, 2]
    assert len({e.id for e in case.memory.events}) == 3


def test_the_throttle_remembers_a_bounded_number_of_places() -> None:
    case = Case()
    for number in range(1500):
        case.log(None, **logged("X", job=str(number)))
    assert len(case.reports._throttled) == 1000  # pyright: ignore[reportPrivateUsage]


def test_the_hook_adds_tags_and_nothing_else() -> None:
    def hook(event: ErrorEvent, error: BaseException | None) -> ErrorEvent:
        assert isinstance(error, KeyError)
        return replace(event, message=MARK, service=MARK, tags={"team": "a", "n": 1, 2: "x", "long": "y" * 500})  # type: ignore[dict-item]

    case = Case(hook=hook)
    case.log(one_place())
    [event] = case.sent
    assert event.tags == {"team": "a", "long": "y" * 200} and MARK not in repr(event)


def test_the_hook_adds_at_most_twenty_tags() -> None:
    case = Case(hook=lambda event, error: replace(event, tags={str(n): "x" for n in range(50)}))  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    case.log(one_place())
    assert len(case.sent[0].tags) == 20


def test_the_hook_can_drop_an_event_and_its_count() -> None:
    case = Case(hook=lambda event, error: None)  # pyright: ignore[reportUnknownLambdaType]
    case.log(one_place())
    case.log(one_place())
    case.reports.close(5)
    assert case.memory.events == []


def _broken(event: ErrorEvent, error: BaseException | None) -> ErrorEvent:
    raise RuntimeError(MARK)


def _wrong(event: ErrorEvent, error: BaseException | None) -> Any:
    return "event"


@pytest.mark.parametrize("hook", [_broken, _wrong])
def test_a_hook_that_fails_does_not_lose_the_event(hook: Any, caplog: pytest.LogCaptureFixture) -> None:
    case = Case(hook=hook)
    case.log(one_place())
    assert case.sent[0].tags == {"hook_failed": "true"} and case.sent[0].type == "KeyError"
    assert MARK not in caplog.text


def test_a_hook_that_logs_an_error_does_not_loop() -> None:
    calls: list[int] = []

    def hook(event: ErrorEvent, error: BaseException | None) -> ErrorEvent:
        calls.append(1)
        case.log(another_place())
        return event

    case = Case(hook=hook, window=0)
    case.log(one_place())
    assert (len(case.sent), len(calls)) == (1, 1)


class Hanging:
    def __init__(self) -> None:
        self.let_go = threading.Event()

    def send(self, event: ErrorEvent) -> None:
        self.let_go.wait(20)

    def close(self, timeout: float) -> None:
        self.let_go.wait(20)


def test_a_hanging_reporter_blocks_neither_the_app_nor_its_shutdown() -> None:
    hanging = Hanging()
    case = Case(window=0, reporters={"hanging": hanging})
    try:
        started = time.monotonic()
        for _ in range(50):
            case.log(one_place())
        assert time.monotonic() - started < 1
        started = time.monotonic()
        case.reports.close(0.2)
        assert time.monotonic() - started < 1
    finally:
        hanging.let_go.set()


def test_a_full_queue_drops_events_and_says_so(caplog: pytest.LogCaptureFixture) -> None:
    hanging = Hanging()
    case = Case(window=0, reporters={"hanging": hanging, "memory": MemoryReporter()})
    try:
        for _ in range(QUEUE_SIZE + 50):
            case.log(one_place())
    finally:
        hanging.let_go.set()
    assert case.reports.flush(5)
    said = [r for r in caplog.records if r.name == "bast.error_reports"]
    assert [r.levelname for r in said] == ["WARNING"] and "dropped" in said[0].getMessage()


def test_a_failing_reporter_does_not_stop_the_others(caplog: pytest.LogCaptureFixture) -> None:
    class Failing(MemoryReporter):
        def send(self, event: ErrorEvent) -> None:
            raise RuntimeError(MARK)

    memory = MemoryReporter()
    case = Case(window=0, reporters={"failing": Failing(), "memory": memory})
    case.log(one_place())
    case.log(one_place())
    assert case.reports.flush(5) and len(memory.events) == 2
    said = [r.getMessage() for r in caplog.records if r.name == "bast.error_reports"]
    assert said == ["The error reporter 'failing' failed: RuntimeError"]


def test_a_reporter_that_logs_an_error_does_not_loop() -> None:
    class Chatty(MemoryReporter):
        def send(self, event: ErrorEvent) -> None:
            super().send(event)
            case.log(another_place(), name="shop.tracker")

    memory = Chatty()
    case = Case(window=0, reporters={"chatty": memory})
    case.log(one_place())
    assert case.reports.flush(5) and case.reports.flush(5) and len(memory.events) == 1


@pytest.mark.parametrize(
    "name,events",
    [("sentry_sdk.errors", 0), ("urllib3.connectionpool", 0), ("opentelemetry.sdk", 0), ("bast.error_reports", 0),
     ("bast.error_reports.app", 1), ("urllib3x", 1)],
)  # fmt: skip
def test_a_tools_own_errors_are_ignored(name: str, events: int) -> None:
    case = Case()
    case.log(one_place(), name=name)
    assert len(case.sent) == events


def test_a_log_call_can_keep_its_error_to_the_log() -> None:
    case = Case()
    exc = one_place()
    case.log(exc, **logged(exc, report=False))
    assert case.sent == []


def test_a_handed_over_exception_has_frames_and_facts() -> None:
    case = Case()
    case.log(None, **logged(one_place(), job="orders.sync", job_id="j1", attempt=2))
    [event] = case.sent
    assert (event.type, event.job, event.job_id, event.attempt) == ("KeyError", "orders.sync", "j1", 2)
    assert event.exceptions[0].frames[-1].function == "one_place"


def test_a_handed_over_exceptions_message_is_never_sent() -> None:
    memory = MemoryReporter()
    rules = EventRules(service="shop", environment="test", include=frozenset({"exception_messages"}))
    case = Case()
    case.reports = ErrorReports({"memory": memory}, rules, window=0, clock=case.clock)
    case.log(None, **logged(one_place()))
    case.log(another_place())
    assert case.reports.flush(5)
    assert [e.exceptions[0].message for e in memory.events] == [None, repr(MARK)]


async def test_the_context_it_failed_in_beats_the_one_it_is_logged_in() -> None:
    case = Case()
    bast_hooks.get_hooks().error_reports = case.reports
    try:
        async with context(actor=system("inner"), org=None, label="inner"):
            raise KeyError(MARK)
    except KeyError as exc:
        async with context(actor=system("outer"), org=None, label="outer"):
            case.log(exc)
            case.log(None)
    assert [e.action for e in case.sent] == ["inner", "outer"]


def test_a_record_that_cannot_be_read_does_not_raise() -> None:
    class Bad(Exception):
        @property
        def __traceback__(self) -> Any:  # type: ignore[override]
            raise RuntimeError(MARK)

    case = Case()
    record = logging.LogRecord("bast.rest", logging.ERROR, __file__, 1, "x", (), None)
    record.exc_info = (Bad, Bad(), None)
    case.reports.capture(record)
    assert case.sent == []


def _within(seconds: float, work: Callable[[], None]) -> None:
    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), "deadlocked"


def test_an_error_logged_while_the_lock_is_held_does_not_deadlock() -> None:
    """Python may collect garbage at any line, and an object collected then can log an error on the same thread: here,
    at the throttle's look-up, which runs under the lock."""
    case = Case()

    class Collecting(dict[Any, Any]):
        nested = False

        def get(self, key: Any, default: Any = None) -> Any:
            if not self.nested:
                self.nested = True
                case.log(another_place(), name="asyncio")
            return super().get(key, default)

    case.reports._throttled = Collecting()  # pyright: ignore[reportPrivateUsage]
    _within(5, lambda: case.log(one_place()))
    assert [e.logger for e in case.sent] == ["asyncio", "bast.rest"]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
def test_a_forked_child_reports_its_own_errors(tmp_path: Path) -> None:
    out = tmp_path / "events"
    code = f"""
        import logging, os
        from bast.error_reports.event import EventRules
        from bast.error_reports.runtime import ErrorReports

        class Writing:
            def send(self, event):
                with open({str(out)!r}, "a") as file:
                    file.write(f"{{event.job}}\\n")
            def close(self, timeout): pass

        reports = ErrorReports({{"writing": Writing()}}, EventRules(service="s", environment="t"), window=0)
        def log(job):
            from bast.errors import logged
            record = logging.LogRecord("bast.jobs", 40, "", 1, "x", (), None)
            vars(record).update(logged("X", job=job))
            reports.capture(record)
            assert reports.flush(5)

        log("parent")
        reports._lock.acquire()  # held by some thread as the process forks
        pid = os.fork()
        if pid == 0:
            log("child")
            os._exit(0)
        reports._lock.release()
        assert os.waitpid(pid, 0)[1] == 0
    """
    done = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", textwrap.dedent(code)], capture_output=True, text=True, timeout=30
    )
    assert done.returncode == 0, done.stderr
    assert out.read_text().split() == ["parent", "child"]


def test_nothing_is_reported_after_close_until_it_starts_again() -> None:
    opened: list[MemoryReporter] = []

    def open_() -> dict[str, Any]:
        opened.append(MemoryReporter())
        return {"memory": opened[-1]}

    clock = Clock()
    reports = ErrorReports(open_(), EventRules(service="s", environment="t"), window=0, clock=clock, reopen=open_)
    case = Case()
    case.reports = reports
    reports.start()
    assert len(opened) == 1
    reports.close(5)
    case.log(one_place())
    reports.start()
    case.log(one_place())
    assert reports.flush(5)
    assert [len(memory.events) for memory in opened] == [0, 1]


def test_no_thread_runs_before_the_first_error() -> None:
    before = threading.active_count()
    case = Case()
    assert threading.active_count() == before
    case.log(one_place())
    assert case.sent and threading.active_count() == before + 1
    case.reports.close(5)
    assert threading.active_count() == before


def test_two_causes_behind_one_raising_line_do_not_hide_each_other() -> None:
    """Bast raises its own error for whatever failed underneath, from one line."""
    case = Case()
    bast_hooks.get_hooks().error_reports = case.reports
    try:
        for cause in (KeyError(MARK), ValueError(MARK), KeyError(MARK)):
            case.log(one_place(caused_by(RuntimeError(), another_place(cause))))
    finally:
        bast_hooks.get_hooks().error_reports = None
    assert [[each.type for each in event.exceptions] for event in case.sent] == [
        ["RuntimeError", "KeyError"], ["RuntimeError", "ValueError"],
    ]  # fmt: skip
    assert MARK not in repr(case.sent)


@pytest.mark.parametrize("gone", [ClientDisconnect(), WebSocketDisconnect()])
def test_a_client_that_went_away_is_no_event(gone: BaseException) -> None:
    case = Case()
    case.log(one_place(gone))
    assert case.sent == []


def test_an_error_the_hook_drops_does_not_hold_back_the_next() -> None:
    case = Case(hook=lambda event, error: None if "harmless" in str(error) else event)  # pyright: ignore
    case.log(one_place(KeyError("harmless")))
    case.log(one_place(KeyError("corrupt")))
    assert len(case.sent) == 1


def test_every_count_is_sent_at_close_however_many_there_are() -> None:
    case, places = Case(), QUEUE_SIZE + 50
    for line in range(places):
        case.log(None, line=line)
        assert case.reports.flush(5)
        case.log(None, line=line)
    case.reports.close(5)
    assert sum(event.repeats for event in case.memory.events) == places


def test_a_close_says_how_many_events_were_lost(caplog: pytest.LogCaptureFixture) -> None:
    began, stop = threading.Event(), threading.Event()

    class Hangs(MemoryReporter):
        def send(self, event: ErrorEvent) -> None:
            began.set()
            stop.wait(5)

    case = Case(window=0, reporters={"slow": Hangs()})
    case.log(one_place())
    assert began.wait(5)
    for _ in range(QUEUE_SIZE + 7):
        case.log(one_place())
    case.reports.close(0.05)
    stop.set()
    assert f"The app stopped with {QUEUE_SIZE + 8} error events not sent" in caplog.text


def test_a_thread_that_cannot_start_is_tried_again(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(self: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    case = Case(window=0)
    with monkeypatch.context() as patched:
        patched.setattr(threading.Thread, "start", refuse)
        case.log(one_place())
    case.log(one_place())
    assert len(case.sent) == 2


def test_a_forked_child_can_flush_before_its_first_error(monkeypatch: pytest.MonkeyPatch) -> None:
    case = Case()
    case.log(one_place())
    assert case.reports.flush(5)
    old = case.reports._queue  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(os, "getpid", lambda: -1)  # as in a child, where the parent's thread does not run
    assert case.reports.flush(5) and case.reports._queue is not old  # pyright: ignore[reportPrivateUsage]


def test_a_dropped_event_leaves_the_count_for_the_next() -> None:
    case = Case(hook=lambda event, error: None if "noise" in str(error) else event)  # pyright: ignore
    for text in ("real", "real", "real"):
        case.log(one_place(KeyError(text)))
    case.clock.now += 61
    case.log(one_place(KeyError("noise")))
    case.log(one_place(KeyError("real")))
    assert [event.repeats for event in case.sent] == [0, 2]


def test_a_dropped_event_leaves_the_count_for_the_close() -> None:
    case = Case(hook=lambda event, error: None if "noise" in str(error) else event)  # pyright: ignore
    for text in ("real", "real"):
        case.log(one_place(KeyError(text)))
    case.clock.now += 61
    case.log(one_place(KeyError("noise")))
    case.reports.close(5)
    assert [event.repeats for event in case.memory.events] == [0, 1]


def test_a_reporter_that_comes_back_late_does_not_close_the_next_ones() -> None:
    began, stop = threading.Event(), threading.Event()

    class Slow(MemoryReporter):
        def send(self, event: ErrorEvent) -> None:
            began.set()
            stop.wait(5)

        def close(self, timeout: float) -> None:
            closed.append(self)

    closed: list[Slow] = []
    first, second = Slow(), Slow()
    case = Case(window=0, reporters={"slow": first})
    case.reports._reopen = lambda: {"slow": second}  # pyright: ignore[reportPrivateUsage]
    case.log(one_place())
    assert began.wait(5)
    thread = case.reports._thread  # pyright: ignore[reportPrivateUsage]
    assert thread is not None
    case.reports.close(0.05)
    case.reports.start()
    stop.set()
    thread.join(5)
    assert closed == [first]


def test_a_reporter_that_uses_all_its_time_to_close_leaves_time_for_the_next() -> None:
    given: list[float] = []

    class Slow(MemoryReporter):
        def close(self, timeout: float) -> None:
            time.sleep(timeout)

    class Next(MemoryReporter):
        def close(self, timeout: float) -> None:
            given.append(timeout)

    case = Case(window=0, reporters={"slow": Slow(), "next": Next()})
    case.log(one_place())
    case.reports.close(1)
    assert len(given) == 1 and given[0] > 0.2
