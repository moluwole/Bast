"""Framework errors. Each carries a stable machine `code` and an HTTP `status`."""

from typing import Any


class BastError(Exception):
    """The base of every Bast error: a message, a stable machine `code` and an HTTP `status`.

    The doors turn it into the error response (REST) or error entry (GraphQL) with that code.
    """

    code: str = "internal_error"
    status: int = 500

    def __init__(self, message: str = "") -> None:
        super().__init__(message or self.default_message)
        self.message: str = message or self.default_message

    default_message: str = "Internal error"


class Unauthenticated(BastError):
    """No valid caller: missing, bad or expired credentials, or an inactive account (401, `unauthenticated`)."""

    code = "unauthenticated"
    status = 401
    default_message = "Authentication required"


class PolicyDenied(BastError):
    """The caller may not do this: a policy said no (403, `forbidden`).

    A record outside the caller's organization or scopes is `NotFound` instead, never this.
    """

    code = "forbidden"
    status = 403
    default_message = "You are not allowed to do this"


class NotFound(BastError):
    """The record does not exist, or the caller cannot see it (404, `not_found`)."""

    code = "not_found"
    status = 404
    default_message = "Not found"


class InvalidInput(BastError):
    """The input was refused (422, `validation_error`); `details` says which fields and why."""

    code = "validation_error"
    status = 422
    default_message = "Invalid input"

    def __init__(self, message: str = "", details: Any = None) -> None:
        super().__init__(message)
        self.details: Any = details


class MissingContextError(BastError):
    """Database code ran outside a Bast context; wrap it in `async with bast.context(...)` (500)."""

    code = "internal_error"
    status = 500
    default_message = "No active Bast context; wrap the call in `async with context(...)`"


class ConfigurationError(BastError):
    """The app is set up wrongly, such as a feature that is off or a missing setting (500).

    Most are raised when the app is built, naming the fix, not at the first request.
    """

    code = "internal_error"
    status = 500
    default_message = "Bast is not configured correctly"


class RelationNotLoaded(BastError):
    """A relation attribute was read directly; relations load only through `await obj.related(name)`.

    Relations are never loaded implicitly, so every load goes through the scoped query API.
    """

    code = "internal_error"
    status = 500
    default_message = "Relations are not loaded implicitly; use `await obj.related(name)`"


class NotRetryable:
    """Marker base class: an error that retrying cannot fix.

    The job runner parks a job that fails with a `NotRetryable` error at once instead of retrying
    it (the runner applies this rule alongside its other never-retry errors). Subclass it next to
    the exception base, e.g. `class Refused(MyError, NotRetryable)`.
    """
