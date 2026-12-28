"""The `memory` reporter: keeps the events, for tests."""

from bast.error_reports.event import ErrorEvent


class MemoryReporter:
    """Keeps every event in `events` and sends nothing. For a test: register one instance
    (`register_error_reporter("memory", lambda settings: reporter)`), build the app with `ERROR_REPORTERS=memory`,
    then read `reporter.events` after `bast.error_reports.flush()`."""

    def __init__(self) -> None:
        self.events: list[ErrorEvent] = []
        """The events sent so far, oldest first."""

    def send(self, event: ErrorEvent) -> None:
        """Keep `event`."""
        self.events.append(event)

    def close(self, timeout: float) -> None:
        """Nothing to close: the events stay."""
