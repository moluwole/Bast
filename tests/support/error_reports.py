"""An app whose errors go to a list the test reads."""

from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

from bast import Bast
from bast.error_reports import ErrorEvent, MemoryReporter, flush, register_error_reporter
from bast.error_reports import reporter as reporter_module
from bast.settings import Settings


class Events:
    """The events an app reported."""

    def __init__(self) -> None:
        self.reporter = MemoryReporter()

    def sent(self) -> list[ErrorEvent]:
        """Every event so far, oldest first, once the reporting thread has them all."""
        assert flush(5)
        return self.reporter.events


@contextmanager
def reported() -> Generator[Events]:
    """Inside, an app built with `ERROR_REPORTERS=memory` (`reporting_settings`) reports to the yielded events."""
    events = Events()
    before = dict(reporter_module._registered)  # pyright: ignore[reportPrivateUsage]
    register_error_reporter("memory", lambda settings: events.reporter)
    try:
        yield events
    finally:
        reporter_module._registered.clear()  # pyright: ignore[reportPrivateUsage]
        reporter_module._registered.update(before)  # pyright: ignore[reportPrivateUsage]


def reporting_settings(**values: Any) -> Settings:
    """Settings with the memory reporter on and the throttle off, unless `values` say otherwise."""
    given: dict[str, Any] = {"error_reporters": ["memory"], "error_reports_window": 0, **values}
    return Settings(**given)


def reporting_app(**arguments: Any) -> Bast:
    """A kernel-only app that reports its errors, unless `arguments` say otherwise."""
    given: dict[str, Any] = {"features": [], "settings": reporting_settings(), **arguments}
    return Bast(**given)
