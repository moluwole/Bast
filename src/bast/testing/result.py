"""`Result`: what a call through any door gives back, in one shape."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from bast.errors import BastError

if TYPE_CHECKING:
    import httpx

type Via = Literal["rest", "graphql", "tool", "websocket", "internal"]
"""The doors an action is served through; `internal` is the in-process pipeline."""

ALL_DOORS: tuple[Via, ...] = ("rest", "graphql", "tool", "websocket", "internal")


def _subclasses(cls: type[BastError]) -> list[type[BastError]]:
    found: list[type[BastError]] = []
    for sub in cls.__subclasses__():
        found.append(sub)
        found.extend(_subclasses(sub))
    return found


def status_for(code: str) -> int:
    """The HTTP status of the `BastError` whose `code` is `code`; 500 for a code no error carries. A code the
    `ERROR_CODES` setting maps Bast's to is read as the first of Bast's codes mapped to it."""
    from bast.settings import get_settings  # not at import: the settings module imports the errors module

    code = next((own for own, shown in get_settings().error_codes.items() if shown == code), code)
    for error in (BastError, *_subclasses(BastError)):
        if error.code == code:
            return error.status
    return 500


@dataclass(frozen=True)
class Result:
    """The outcome of one call: `data` on success, or `error` (a code) with its `message` and `details`.

    `status` is the HTTP status for `rest` and 200 for the doors that carry errors in the body.
    `raw` is the HTTP response, for the doors that have one.
    """

    via: Via
    data: Any = None
    error: str | None = None
    message: str | None = None
    details: Any = None
    status: int = 200
    raw: "httpx.Response | None" = None

    def ok(self) -> Any:
        """The data, or an `AssertionError` naming the error code and message."""
        if self.error is not None:
            raise AssertionError(f"expected success via {self.via}, got {self.error} ({self.status}): {self.message}")
        return self.data

    def failed_with(self, code: str) -> bool:
        """Whether the call failed with `code`; over REST the status must also be the code's own."""
        if self.error != code:
            return False
        return self.via != "rest" or self.status == status_for(code)

    def assert_error(self, code: str, *, details: Any = None) -> None:
        """Assert the call failed with `code` (and, if given, exactly these `details`)."""
        assert self.failed_with(code), f"expected {code} via {self.via}, got {self.error!r} ({self.status}): {self.message}"
        if details is not None:
            assert self.details == details, f"expected details {details!r} via {self.via}, got {self.details!r}"
