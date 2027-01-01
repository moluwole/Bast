"""The public reporter interface: one small class that sends an event to a tracker.

A reporter is built by a factory from the app's settings. Names in `ERROR_REPORTERS` resolve in this order: those
registered with `register_error_reporter`, the built-ins (`sentry`, `otel`, `memory`), then Python entry points in the group
`bast.error_reporters`, so a separate package can add a reporter with no change to Bast.
"""

import importlib.metadata
from collections.abc import Callable
from typing import TYPE_CHECKING, Final, Protocol

from bast.error_reports.event import ErrorEvent
from bast.errors import ConfigurationError

if TYPE_CHECKING:
    from bast.settings import Settings

ENTRY_POINT_GROUP: Final = "bast.error_reporters"


class ErrorReporter(Protocol):
    """Where error events go: Sentry, OpenTelemetry, or your own class with these two methods.

    Bast calls both on its one reporting thread, so they may block; events wait in a queue meanwhile. An exception
    from either is logged by its class and stops nothing else."""

    def send(self, event: ErrorEvent) -> None:
        """Send one event. It is already scrubbed and throttled, and it cannot be changed."""
        ...

    def close(self, timeout: float) -> None:
        """The app is shutting down: finish sending within `timeout` seconds."""
        ...


type ErrorReporterFactory = Callable[["Settings"], ErrorReporter | None]
"""Builds a reporter from the app's settings, or returns None when they leave it off (`sentry` without a DSN)."""

type ErrorReportHook = Callable[[ErrorEvent, BaseException | None], ErrorEvent | None]
"""The app's `error_report_hook`: gets each event and its exception (None when there is none), and returns the event,
with `tags` added if it likes (`dataclasses.replace`), or None to drop it. Only the tags are taken from what it returns."""

_registered: dict[str, ErrorReporterFactory] = {}


def register_error_reporter(name: str, factory: ErrorReporterFactory) -> None:
    """Make `name` in `ERROR_REPORTERS` build its reporter with `factory`. Call it before the app is built. A name
    already registered or built in is replaced; entry points never shadow a built-in."""
    _registered[name] = factory


def _sentry(settings: "Settings") -> ErrorReporter | None:
    if settings.sentry_dsn is None:
        return None
    from bast.error_reports.reporters.sentry import sentry_factory

    return sentry_factory(settings)


def _otel(settings: "Settings") -> ErrorReporter:
    from bast.error_reports.reporters.otel import OtelReporter

    return OtelReporter()


def _memory(settings: "Settings") -> ErrorReporter:
    from bast.error_reports.reporters.memory import MemoryReporter

    return MemoryReporter()


_BUILT_IN: Final[dict[str, ErrorReporterFactory]] = {"memory": _memory, "otel": _otel, "sentry": _sentry}


def reporter_factory(name: str) -> ErrorReporterFactory:
    """The factory for the reporter `name`; ConfigurationError (naming it) when there is none."""
    if name in _registered:
        return _registered[name]
    if name in _BUILT_IN:
        return _BUILT_IN[name]  # before entry points: a package cannot shadow a built-in
    entry_points = importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
    for entry_point in entry_points:
        if entry_point.name == name:
            return entry_point.load()
    available = sorted({*_registered, *_BUILT_IN, *(e.name for e in entry_points)})
    raise ConfigurationError(f"Unknown error reporter {name!r} in ERROR_REPORTERS (available: {', '.join(available)})")
