"""Where errors come in: a handler on the app's loggers, and `report_error`."""

import inspect
import logging
from typing import TYPE_CHECKING, Any, Final, cast

from bast.error_reports.event import EventRules, Include, under
from bast.error_reports.reporter import ErrorReporter, ErrorReportHook, reporter_factory
from bast.error_reports.runtime import APP_LOGGER, ErrorReports
from bast.errors import ConfigurationError
from bast.hooks import get_hooks

if TYPE_CHECKING:
    from bast.settings import Settings

CLOSE_TIMEOUT: Final = 2.0
"""Seconds a stopping app waits for its last events to be sent."""


class ReportHandler(logging.Handler):
    """Hands each ERROR record to the running app's error reporting, if it has any."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)

    def handle(self, record: logging.LogRecord) -> bool:
        """As `logging.Handler.handle`, without its lock: the app's hook runs in here, and one thread's slow hook must
        not hold up every other thread's log call."""
        reports = get_hooks().error_reports
        if reports is not None and record.levelno >= logging.ERROR:
            reports.capture(record)
        fallback = logging.lastResort
        if fallback is not None and record.levelno >= fallback.level and not _heard(record.name):
            fallback.handle(record)  # Python prints a record itself only when no handler is found, and it found this one
        return True


_HANDLER: Final = ReportHandler()


def _heard(name: str) -> bool:
    """Whether a record on the logger `name` reaches a handler other than Bast's."""
    current: logging.Logger | None = logging.getLogger(name)
    while current is not None:
        if any(handler is not _HANDLER for handler in current.handlers):
            return True
        current = current.parent if current.propagate else None
    return False


def attach(*, root: bool = True) -> None:
    """Put the handler where every record passes exactly once: on the root logger and on each logger that does not
    propagate. Called again whenever serving starts, since the app may set its logging up after the app is built.

    With `root` False the root logger gets it only if it has a handler already: `logging.basicConfig` does nothing on
    a root logger with a handler, so an app that calls it after `Bast(...)` would lose its logging.

    ConfigurationError when the app's logging setup disabled a logger of Bast's: its errors would never be seen."""
    if get_hooks().error_reports is None:
        return
    top = logging.getLogger()
    loggers = [each for each in list(logging.root.manager.loggerDict.values()) if isinstance(each, logging.Logger)]
    disabled = sorted(each.name for each in loggers if each.disabled and under(each.name, "bast"))
    if disabled:
        raise ConfigurationError(
            f"Error reporting reads Bast's log, but your logging setup disabled {', '.join(disabled[:5])}: "
            'set "disable_existing_loggers": False in it'
        )
    for each in loggers:
        if each.propagate:
            each.removeHandler(_HANDLER)
        else:
            each.addHandler(_HANDLER)  # does nothing when it is there
    if root or top.handlers:
        top.addHandler(_HANDLER)


def serving() -> None:
    """The app starts to serve (or a `panther` command to work): open the reporters again if they were closed, and find
    the loggers the app has set up since it was built."""
    reports = get_hooks().error_reports
    if reports is not None:
        reports.start()
        attach()


def checked_hook(hook: object) -> ErrorReportHook | None:
    """`hook` if error reporting can call it; ConfigurationError otherwise."""
    if hook is None:
        return None
    if not callable(hook) or inspect.isclass(hook) or inspect.iscoroutinefunction(hook):
        raise ConfigurationError(
            "error_report_hook must be a function, not async: def hook(event, error) -> event, or None to drop it"
        )
    return cast("ErrorReportHook", hook)


def build_error_reports(settings: "Settings", hook: ErrorReportHook | None) -> ErrorReports | None:
    """The app's error reporting, as its settings say; None when no reporter is on."""

    def open_() -> dict[str, ErrorReporter]:
        built = {name: reporter_factory(name)(settings) for name in dict.fromkeys(settings.error_reporters)}
        return {name: reporter for name, reporter in built.items() if reporter is not None}

    reporters = open_()
    if not reporters:
        return None
    rules = EventRules(
        service=settings.app_name,
        environment=settings.sentry_environment or settings.app_env,
        release=settings.sentry_release,
        include=frozenset(cast("list[Include]", settings.error_reports_include)),
        loggers=tuple(settings.error_reports_loggers),
    )
    return ErrorReports(reporters, rules, window=settings.error_reports_window, hook=hook, reopen=open_)


async def close_on_shutdown() -> None:
    """The app's last shutdown callback, so it also reports what the others logged."""
    import asyncio

    reports = get_hooks().error_reports
    if reports is not None:
        await asyncio.to_thread(reports.close, CLOSE_TIMEOUT)


def report_error(error: BaseException) -> None:
    """Log `error` and report it: for an error your code handles but you still want to hear about.

    Bast already reports every error it logs, and every error your code logs with `log.exception(...)`; this is the
    same in one call, on the logger `bast.error_reports.app`. With no reporter on, it only logs."""
    attach()
    logging.getLogger(APP_LOGGER).error("Error reported by the app", exc_info=error)


def flush(timeout: float = 5.0) -> bool:
    """Wait until every event so far was handed to the reporters: for a test, or a script about to end. False when
    `timeout` seconds pass first; True at once with no reporter on."""
    reports: Any = get_hooks().error_reports
    return True if reports is None else reports.flush(timeout)
