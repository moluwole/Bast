"""Framework errors. Each carries a stable machine `code` and an HTTP `status`."""

from typing import Any


class BastError(Exception):
    code: str = "internal_error"
    status: int = 500

    def __init__(self, message: str = "") -> None:
        super().__init__(message or self.default_message)
        self.message: str = message or self.default_message

    default_message: str = "Internal error"


class Unauthenticated(BastError):
    code = "unauthenticated"
    status = 401
    default_message = "Authentication required"


class PolicyDenied(BastError):
    code = "forbidden"
    status = 403
    default_message = "You are not allowed to do this"


class NotFound(BastError):
    code = "not_found"
    status = 404
    default_message = "Not found"


class InvalidInput(BastError):
    code = "validation_error"
    status = 422
    default_message = "Invalid input"

    def __init__(self, message: str = "", details: Any = None) -> None:
        super().__init__(message)
        self.details: Any = details


class MissingContextError(BastError):
    code = "internal_error"
    status = 500
    default_message = "No active Bast context; wrap the call in `async with context(...)`"


class ConfigurationError(BastError):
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
