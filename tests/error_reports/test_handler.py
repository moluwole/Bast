"""Which log records reach error reporting, whatever the app's logging setup."""

import logging
import logging.config
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from bast import report_error
from bast.error_reports import flush
from bast.error_reports.handler import attach
from bast.errors import ConfigurationError
from tests.support.error_reports import Events, reported, reporting_app, reporting_settings

pytestmark = pytest.mark.usefixtures("fresh_process")  # only Bast's own models, as in an app of its own

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def events() -> Iterator[Events]:
    with reported() as found:
        yield found


@pytest.fixture(autouse=True)
def logging_setup() -> Iterator[None]:
    """Each test may change the logging setup: loggers and handlers are put back after."""
    names = ["", "bast", "bast.rest", "shop", "shop.orders"]
    loggers = [logging.getLogger(name) for name in names]
    before = [(each.handlers[:], each.propagate, each.disabled, each.level) for each in loggers]
    yield
    for each, (handlers, propagate, disabled, level) in zip(loggers, before, strict=True):
        each.handlers[:], each.propagate, each.disabled, each.level = handlers, propagate, disabled, level


def quiet(*names: str) -> dict[str, Any]:
    """The docs' own logging setup, with each of `names` not propagating."""
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "handlers": {"null": {"class": "logging.NullHandler"}},
        "loggers": {name: {"handlers": ["null"], "propagate": False} for name in names},
        "root": {"handlers": ["null"]},
    }


def test_an_error_on_an_app_logger_is_one_event(events: Events) -> None:
    reporting_app()
    logging.getLogger("shop.orders").error("x")
    logging.getLogger("shop.orders").critical("y")
    assert [(e.logger, e.level) for e in events.sent()] == [("shop.orders", "error"), ("shop.orders", "critical")]


def test_a_warning_is_no_event(events: Events) -> None:
    reporting_app()
    logging.getLogger("bast.rest").warning("x")
    assert events.sent() == []


@pytest.mark.parametrize("names", [("bast",), ("bast", "shop"), ("bast", "bast.rest")])
def test_loggers_that_do_not_propagate_are_heard_once(events: Events, names: tuple[str, ...]) -> None:
    logging.config.dictConfig(quiet(*names))
    reporting_app()
    logging.getLogger("bast.rest").error("x")
    logging.getLogger("shop.orders").error("y")
    assert [e.logger for e in events.sent()] == ["bast.rest", "shop.orders"]


async def test_a_logging_setup_after_the_app_is_built_is_heard_once_it_serves(events: Events) -> None:
    app = reporting_app()
    logging.config.dictConfig(quiet("bast"))
    async with app._starlette.router.lifespan_context(app._starlette):  # pyright: ignore[reportPrivateUsage]
        logging.getLogger("bast.rest").error("x")
        logging.getLogger("shop").error("y")
        assert [e.logger for e in events.sent()] == ["bast.rest", "shop"]


def test_a_logger_that_propagates_again_is_heard_once(events: Events) -> None:
    logging.config.dictConfig(quiet("bast"))
    reporting_app()
    logging.getLogger("bast").propagate = True
    attach()
    attach()
    logging.getLogger("bast.rest").error("x")
    assert len(events.sent()) == 1


def test_disabled_bast_loggers_are_refused(events: Events) -> None:
    logging.getLogger("bast.rest").disabled = True
    with pytest.raises(ConfigurationError) as caught:
        reporting_app()
    assert str(caught.value) == (
        "Error reporting reads Bast's log, but your logging setup disabled bast.rest: "
        "set \"disable_existing_loggers\": False in it"
    )


def test_disabled_bast_loggers_are_fine_without_a_reporter() -> None:
    from bast import Bast

    logging.getLogger("bast.rest").disabled = True
    Bast(features=[])


def test_report_error_is_one_event_and_one_log_line(events: Events, caplog: pytest.LogCaptureFixture) -> None:
    reporting_app()
    try:
        raise KeyError("x")
    except KeyError as exc:
        report_error(exc)
        report_error(exc)
    [event] = events.sent()
    assert (event.type, event.logger, event.message) == ("KeyError", "bast.error_reports.app", "Error reported by the app")
    assert "Error reported by the app" in caplog.text


def test_report_error_without_a_reporter_only_logs(caplog: pytest.LogCaptureFixture) -> None:
    report_error(KeyError("x"))
    assert "Error reported by the app" in caplog.text and flush() is True


def _run(code: str) -> str:
    """What a new process running `code` writes to standard error (pytest puts handlers of its own on this one)."""
    script = "import logging\nfrom tests.support.error_reports import *\n" + textwrap.dedent(code)
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60, cwd=ROOT)
    assert done.returncode == 0, done.stderr
    return done.stderr


def test_an_app_with_no_logging_setup_still_prints_its_errors() -> None:
    """Python prints warnings and errors itself only while no handler is found, and reporting adds one."""
    code = """
        from bast.error_reports.handler import attach
        with reported() as events:
            app = reporting_app(){attach}
            logging.getLogger("shop").warning("careful")
            logging.getLogger("shop").error("broken")
            logging.getLogger("shop").info("quiet")
            print("events", len(events.sent()))
    """
    assert _run(code.format(attach="; attach()")) == "careful\nbroken\n"


def test_an_app_that_logs_elsewhere_prints_nothing() -> None:
    code = """
        with reported():
            logging.getLogger("shop").addHandler(logging.NullHandler())
            app = reporting_app()
            logging.getLogger("shop").error("broken")
    """
    assert _run(code) == ""


def test_basic_config_after_the_app_is_built_still_works() -> None:
    """`logging.basicConfig` does nothing when the root logger already has a handler."""
    code = """
        with reported():
            app = reporting_app()
            logging.basicConfig(format="configured %(message)s")
            logging.getLogger("shop").error("broken")
    """
    assert _run(code) == "configured broken\n"


def test_a_slow_hook_does_not_hold_up_other_threads_logs(events: Events) -> None:
    import threading

    inside, let_go = threading.Event(), threading.Event()

    def hook(event: Any, error: Any) -> Any:
        if event.logger == "shop":
            inside.set()
            let_go.wait(10)
        return event

    reporting_app(error_report_hook=hook)
    slow = threading.Thread(target=lambda: logging.getLogger("shop").error("x"), daemon=True)
    slow.start()
    assert inside.wait(5)
    other = threading.Thread(target=lambda: logging.getLogger("bast.rest").error("y"), daemon=True)
    other.start()
    other.join(2)
    blocked = other.is_alive()
    let_go.set()
    slow.join(5)
    assert not blocked


def test_a_filter_that_rewrites_the_record_puts_no_value_in_the_event(events: Events) -> None:
    """A redaction filter finishes the text itself, and may miss something: only the first template is sent."""

    def redact(record: logging.LogRecord) -> bool:
        record.msg, record.args = record.getMessage(), ()
        return True

    logger, root = logging.getLogger("bast.mail"), logging.getLogger()
    logger.addFilter(redact)
    try:
        reporting_app()
        attach()
        logger.error("Could not send mail %r", "s3cret-mark")
    finally:
        logger.removeFilter(redact)
    handler = logging.NullHandler()
    handler.addFilter(redact)
    root.handlers.insert(0, handler)
    logger.error("Could not send mail %r", "s3cret-mark")
    assert [event.message for event in events.sent()] == ["Could not send mail %r"] * 2


def test_report_error_does_not_raise_when_bast_loggers_are_disabled(events: Events) -> None:
    """The app is in its `except` block: a logging setup made after start-up must not fail it."""
    reporting_app()
    logging.getLogger("bast.rest").disabled = True
    report_error(KeyError("x"))
    assert [event.type for event in events.sent()] == ["KeyError"]


def test_report_error_calls_are_told_apart_by_their_caller(events: Events) -> None:
    reporting_app(settings=reporting_settings(error_reports_window=60))
    report_error(KeyError("x"))
    report_error(KeyError("y"))
    assert len(events.sent()) == 2


def test_an_app_served_without_its_lifespan_reports_from_the_first_request() -> None:
    """Mounted in another app, or behind a server with the lifespan off. No handler is on the root logger yet."""
    code = """
        import asyncio
        async def message(*_): return {"type": "http.request", "body": b"", "more_body": False}
        async def send(_): pass
        with reported() as events:
            app = reporting_app()
            scope = {"type": "http", "method": "GET", "path": "/health", "headers": [], "query_string": b""}
            asyncio.run(app(scope, message, send))
            logging.getLogger("shop").error("broken")
            assert [event.logger for event in events.sent()] == ["shop"]
    """
    assert _run(code) == "broken\n"
