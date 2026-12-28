"""Error reporting: each error the app logs, sent to an error tracker with nothing personal in it.

`ErrorEvent` is what a reporter is given."""

from bast.error_reports.event import ErrorEvent, ErrorException, ErrorFrame

__all__ = ["ErrorEvent", "ErrorException", "ErrorFrame"]
