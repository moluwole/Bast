"""Error reporting: each error the app logs, sent to an error tracker with nothing personal in it.

`ErrorEvent` is what a reporter is given; `ErrorReporter` is the class to write for a tracker of your own, and
`register_error_reporter` gives it its name for `ERROR_REPORTERS`. `report_error` (also `bast.report_error`) reports an error your code
handles."""

from bast.error_reports.event import ErrorEvent, ErrorException, ErrorFrame
from bast.error_reports.handler import flush, report_error
from bast.error_reports.reporter import ErrorReporter, register_error_reporter
from bast.error_reports.reporters.memory import MemoryReporter

__all__ = [
    "ErrorEvent",
    "ErrorException",
    "ErrorFrame",
    "ErrorReporter",
    "MemoryReporter",
    "flush",
    "register_error_reporter",
    "report_error",
]
