"""`bast.error_reports.event`: what an error event holds, and what never gets into one."""

import logging
import logging.handlers
import queue
import sys
import types
from collections.abc import Callable, Mapping
from dataclasses import fields
from pathlib import Path
from typing import Any, get_args

import pytest

import bast
from bast.error_reports.event import ErrorEvent, EventRules, Include, TemplateKeeper, build_event, keep_template

MARK = "s3cret-mark"
ITEMS: tuple[Any, ...] = get_args(Include.__value__)
OPT_IN_FIELDS = {"log_arguments": "message", "server_name": "server_name"}


def raises(exc: BaseException) -> None:
    held = MARK + "-local"
    if held:
        raise exc  # s3cret-mark-source


def raising(exc: BaseException) -> BaseException:
    try:
        raises(exc)
    except BaseException as caught:  # noqa: BLE001
        return caught
    raise AssertionError("did not raise")


def built(
    exc: BaseException | None,
    *,
    logger: str = "bast.rest",
    msg: object = "Unhandled error in action %s",
    args: tuple[object, ...] = ("orders.create",),
    facts: Mapping[str, Any] | None = None,
    include: frozenset[Any] = frozenset(),
    loggers: tuple[str, ...] = (),
    error_type: str | None = None,
    withhold: bool = False,
    rewrite: Callable[[logging.LogRecord], object] | None = None,
) -> ErrorEvent:
    record = logging.LogRecord(logger, logging.ERROR, __file__, 1, msg, args, None)
    keep_template(record)
    if rewrite is not None:
        rewrite(record)
    rules = EventRules(service="shop", environment="test", release="1.2", include=include, loggers=loggers)
    return build_event(record, facts or {}, rules, error=exc, error_type=error_type, withhold=withhold)


def test_an_event_has_the_class_and_the_frames() -> None:
    event = built(raising(ValueError(MARK)))
    assert (event.type, event.exceptions[0].type, event.exceptions[0].module) == ("ValueError", "ValueError", None)
    last = event.exceptions[0].frames[-1]
    assert (last.file, last.function, last.module, last.in_app) == (
        "tests/error_reports/test_event.py", "raises", "tests.error_reports.test_event", True,
    )  # fmt: skip
    assert last.line is not None and last.line > 1


def test_an_event_has_no_value_by_default() -> None:
    exc = ValueError(MARK)
    exc.add_note(MARK)
    assert MARK not in repr(built(raising(exc), args=(MARK,), facts={"actor_id": MARK, "organization_id": MARK}))


def test_an_event_holds_no_absolute_path() -> None:
    assert __file__.rsplit("/tests/", 1)[0] not in repr(built(raising(ValueError())))


def test_an_event_says_where_it_happened() -> None:
    event = built(
        None,
        error_type="AttemptsExhausted",
        facts={
            "action": "orders.create", "via": "job", "actor_type": "user", "job": "orders.create", "job_id": "j1",
            "attempt": 3, "request_id": "r1", "trace_id": "t1", "span_id": "s1",
        },
    )  # fmt: skip
    assert (event.type, event.exceptions) == ("AttemptsExhausted", ())
    assert (event.service, event.environment, event.release) == ("shop", "test", "1.2")
    assert (event.action, event.door, event.actor_type) == ("orders.create", "job", "user")
    assert (event.job, event.job_id, event.attempt) == ("orders.create", "j1", 3)
    assert (event.request_id, event.trace_id, event.span_id) == ("r1", "t1", "s1")
    assert (event.logger, event.level, event.message) == ("bast.rest", "error", "Unhandled error in action %s")


def test_a_cause_and_a_context_are_in_the_chain() -> None:
    try:
        try:
            try:
                raise KeyError("a")
            except KeyError as first:
                raise ValueError("b") from first
        except ValueError:
            raise RuntimeError("c")  # noqa: B904
    except RuntimeError as exc:
        assert [e.type for e in built(exc).exceptions] == ["RuntimeError", "ValueError", "KeyError"]


def test_from_none_cuts_the_chain() -> None:
    try:
        try:
            raise KeyError("a")
        except KeyError:
            raise ValueError("b") from None
    except ValueError as exc:
        assert [e.type for e in built(exc).exceptions] == ["ValueError"]


def test_a_groups_members_follow_it() -> None:
    group = ExceptionGroup(MARK, [KeyError(MARK), OSError(MARK)])
    event = built(group)
    assert [e.type for e in event.exceptions] == ["ExceptionGroup", "KeyError", "OSError"]
    assert MARK not in repr(event)


@pytest.mark.parametrize(
    "logger,kept",
    [("bast", True), ("bast.rest", True), ("bastion", False), ("shop", False), ("root", False), ("asyncio", False)],
)
def test_only_a_trusted_loggers_template_is_kept(logger: str, kept: bool) -> None:
    message = built(None, logger=logger, msg=f"failed for {MARK}", args=()).message
    assert message == (f"failed for {MARK}" if kept else f"{logger}: (message removed)")


@pytest.mark.parametrize("logger,kept", [("shop", True), ("shop.orders", True), ("shopping", False)])
def test_a_named_logger_is_trusted_with_those_under_it(logger: str, kept: bool) -> None:
    message = built(None, logger=logger, msg="template %s", loggers=("shop",)).message
    assert message == ("template %s" if kept else f"{logger}: (message removed)")


def test_a_message_that_is_not_text_is_removed() -> None:
    assert built(None, msg=ValueError(MARK), args=()).message == "bast.rest: (message removed)"


def test_exception_messages_can_be_turned_on() -> None:
    event = built(raising(ValueError(MARK)), include=frozenset({"exception_messages"}))
    assert event.exceptions[0].message == MARK
    assert built(raising(ValueError("x" * 5000)), include=frozenset({"exception_messages"})).exceptions[0].message == "x" * 1000


def test_source_lines_can_be_turned_on() -> None:
    event = built(raising(ValueError()), include=frozenset({"source_lines"}))
    assert event.exceptions[0].frames[-1].source == "raise exc  # s3cret-mark-source"


def test_log_arguments_can_be_turned_on() -> None:
    assert built(None, include=frozenset({"log_arguments"})).message == "Unhandled error in action orders.create"


def test_log_arguments_of_an_untrusted_logger_stay_out() -> None:
    assert MARK not in repr(built(None, logger="shop", msg="%s", args=(MARK,), include=frozenset({"log_arguments"})))


def test_log_arguments_that_do_not_fit_leave_the_template() -> None:
    assert built(None, args=(), msg="a %s %s", include=frozenset({"log_arguments"})).message == "a %s %s"
    assert built(None, args=("x",), msg="a %s %s", include=frozenset({"log_arguments"})).message == "a %s %s"


def test_actor_ids_can_be_turned_on() -> None:
    event = built(None, facts={"actor_id": 7, "organization_id": 9}, include=frozenset({"actor_ids"}))
    assert (event.actor_id, event.organization_id) == ("7", "9")


def test_the_server_name_can_be_turned_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("socket.gethostname", lambda: "ada-laptop")
    assert built(None).server_name is None
    assert built(None, include=frozenset({"server_name"})).server_name == "ada-laptop"


@pytest.mark.parametrize("item", ITEMS)
def test_each_opt_in_changes_only_its_own_item(item: str) -> None:
    changes = {
        "exception_messages": {"exceptions"}, "log_arguments": {"message"}, "source_lines": {"exceptions"},
        "actor_ids": {"actor_id", "organization_id"}, "server_name": {"server_name"},
    }[item]  # fmt: skip
    exc, facts = raising(ValueError(MARK)), {"actor_id": 1, "organization_id": 2}
    plain, more = built(exc, facts=facts), built(exc, facts=facts, include=frozenset({item}))
    differ = {f.name for f in fields(ErrorEvent) if getattr(plain, f.name) != getattr(more, f.name)}
    assert differ - {"id", "time"} == changes


def test_withhold_keeps_messages_out_even_when_they_are_on() -> None:
    event = built(raising(ValueError(MARK)), include=frozenset({"exception_messages"}), withhold=True)
    assert event.exceptions[0].message is None and event.exceptions[0].frames


def test_an_exception_whose_str_raises_is_still_an_event() -> None:
    class Broken(Exception):
        def __str__(self) -> str:
            raise RuntimeError(MARK)

    event = built(raising(Broken()), include=frozenset({"exception_messages"}))
    assert event.type is not None and event.type.endswith("Broken") and event.exceptions[0].message is None


def test_a_chain_that_loops_ends() -> None:
    a, b = ValueError(), KeyError()
    a.__cause__, b.__cause__ = b, a
    assert [e.type for e in built(a).exceptions] == ["ValueError", "KeyError"]


def test_a_long_chain_and_a_wide_group_are_cut() -> None:
    first = previous = ValueError()
    for _ in range(50):
        previous.__cause__ = previous = ValueError()
    assert len(built(first).exceptions) == 10
    assert len(built(ExceptionGroup("g", [ValueError() for _ in range(40)])).exceptions) == 16


def test_groups_in_groups_are_cut() -> None:
    group: Exception = ValueError()
    for _ in range(4):
        group = ExceptionGroup("g", [group, *(ExceptionGroup("h", [ValueError() for _ in range(15)]) for _ in range(14))])
    assert len(built(group).exceptions) == 50


def test_a_very_deep_traceback_keeps_both_ends() -> None:
    def deep(n: int) -> None:
        if n:
            deep(n - 1)
        else:
            raises(ValueError())

    try:
        deep(300)
    except ValueError as exc:
        frames = built(exc).exceptions[0].frames
    assert len(frames) == 100
    assert (frames[0].function, frames[-1].function) == ("test_a_very_deep_traceback_keeps_both_ends", "raises")


def test_library_frames_are_not_the_apps(tmp_path: Any) -> None:
    def frame_of(module: str, filename: str) -> Any:
        namespace: dict[str, Any] = {"__name__": module}
        exec(compile("def go():\n    raise ValueError\n", filename, "exec"), namespace)  # noqa: S102
        try:
            namespace["go"]()
        except ValueError as exc:
            return built(exc).exceptions[0].frames[-1]

    assert frame_of("bast.rest", "/x/bast/rest.py").in_app is False
    assert frame_of("json.decoder", "/usr/lib/json/decoder.py").in_app is False
    lib = frame_of("httpx._client", "/x/site-packages/httpx/_client.py")
    assert (lib.in_app, lib.file) == (False, "httpx/_client.py")
    package = frame_of("shop", "/Users/ada/shop/__init__.py")
    assert (package.in_app, package.file) == (True, "shop/__init__.py")
    assert frame_of("__main__", "/Users/ada/run.py").file == "run.py"
    assert frame_of("shop.x", "C:\\Users\\ada\\other.py").file == "other.py"


def test_a_class_name_is_qualified_apart_from_its_module() -> None:
    module = types.ModuleType("shop.errors")
    error = type("OutOfStock", (Exception,), {"__module__": module.__name__})
    exception = built(error()).exceptions[0]
    assert (exception.type, exception.module) == ("OutOfStock", "shop.errors")


def test_the_builder_does_not_keep_the_exception() -> None:
    exc = raising(ValueError())
    before = sys.getrefcount(exc)
    event = built(exc)
    assert sys.getrefcount(exc) == before and event.type == "ValueError"


def _redacting(record: logging.LogRecord) -> None:
    record.msg, record.args = record.getMessage().replace("secret", "***"), ()


@pytest.mark.parametrize("include", [frozenset[Any](), frozenset({"log_arguments"})])
@pytest.mark.parametrize("logger", ["bast.mail", "shop"])
def test_a_record_the_app_has_rewritten_still_gives_the_template_alone(logger: str, include: frozenset[Any]) -> None:
    """A redaction filter puts the finished text into `msg`: it is no template any more."""
    event = built(None, logger=logger, loggers=("shop",), args=(MARK,), include=include, rewrite=_redacting)
    assert event.message == "Unhandled error in action %s"


def test_a_record_from_another_process_or_queue_has_no_message() -> None:
    """`QueueHandler.prepare` copies the record and puts the formatted text, traceback and all, into `msg`."""
    exc = raising(ValueError(MARK))
    record = logging.LogRecord("bast.jobs", logging.ERROR, __file__, 1, "Job %s failed", (MARK,), (type(exc), exc, None))
    keep_template(record)
    copied = logging.handlers.QueueHandler(queue.SimpleQueue()).prepare(record)
    rules = EventRules(service="shop", environment="test", include=frozenset({"log_arguments"}))
    event = build_event(copied, {}, rules, error=None)
    assert event.message == "bast.jobs: (message removed)" and MARK not in repr(event)


def test_a_call_that_logged_the_class_alone_sends_no_arguments() -> None:
    event = built(raising(ValueError()), args=(MARK,), include=frozenset({"log_arguments"}), withhold=True)
    assert event.message == "Unhandled error in action %s"


def test_an_error_without_an_exception_says_where_it_was_logged() -> None:
    event = built(None, logger="shop", msg=f"down: {MARK}")
    assert event.logged_in is not None
    assert (event.logged_in.file, event.logged_in.line, event.logged_in.in_app) == ("test_event.py", 1, True)
    assert built(raising(ValueError())).logged_in is None


@pytest.mark.parametrize(
    "path,in_app",
    [
        (__file__, True),
        (logging.__file__, False),
        (pytest.__file__, False),
        (str(Path(bast.__file__).parent / "rest.py"), False),
    ],
)
def test_a_log_call_is_the_apps_own_by_its_file_and_not_by_its_loggers_name(path: str, in_app: bool) -> None:
    """`report_error` logs on a logger of Bast's, and an app may name one `queue`."""
    for name in ("bast.error_reports.app", "queue", "shop"):
        record = logging.LogRecord(name, logging.ERROR, path, 1, "x", (), None)
        event = build_event(record, {}, EventRules(service="shop", environment="test"), error=None)
        assert event.logged_in is not None and event.logged_in.in_app is in_app


def test_a_record_that_cannot_be_remembered_does_not_fail_the_log_call() -> None:
    class Unhashable(logging.LogRecord):
        __hash__ = None  # pyright: ignore

    class NoTruth:
        def __bool__(self) -> bool:
            raise ValueError("ambiguous")

    TemplateKeeper(Unhashable)("shop", logging.ERROR, __file__, 1, "x", (), None)
    TemplateKeeper(logging.LogRecord)("shop", logging.ERROR, __file__, 1, NoTruth(), (), None)
