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


def _own_status(code: str) -> int | None:
    """The HTTP status of the `BastError` whose own `code` is `code`; None if none carries it."""
    for error in (BastError, *_subclasses(BastError)):
        if error.code == code:
            return error.status
    return None


def _shown_as(code: str) -> list[str]:
    """Bast's codes the `ERROR_CODES` setting shows as `code`, in the setting's order."""
    from bast.settings import get_settings  # not at import: the settings module imports the errors module

    return [own for own, shown in get_settings().error_codes.items() if shown == code]


def status_for(code: str) -> int:
    """The HTTP status of the `BastError` whose `code` is `code`; 500 for a code no error carries. A code the
    `ERROR_CODES` setting maps Bast's to is read as the first of Bast's codes mapped to it, so it is ambiguous
    under a many-to-one mapping (two codes shown as one) and under a mapping onto another of Bast's codes
    (`forbidden` shown as `not_found`): `statuses_for` answers every status the code may come with. A tool call's
    `Result.status` is this inference (the tool door answers 200), so it is ambiguous in the same cases."""
    shown = _shown_as(code)
    status = _own_status(shown[0] if shown else code)
    return 500 if status is None else status


def statuses_for(code: str) -> frozenset[int]:
    """Every HTTP status a refusal shown as `code` may come with: those of each of Bast's codes the `ERROR_CODES`
    setting shows as `code`, and that of `code` itself as an error's code; {500} if no error carries any."""
    found = {status for own in (*_shown_as(code), code) if (status := _own_status(own)) is not None}
    return frozenset(found or {500})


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
        """Whether the call failed with `code`; over REST the status must also be the code's own (one of them,
        `statuses_for`, when `ERROR_CODES` shows several codes as `code`)."""
        if self.error != code:
            return False
        return self.via != "rest" or self.status in statuses_for(code)

    def assert_error(self, code: str, *, details: Any = None) -> None:
        """Assert the call failed with `code` (and, if given, exactly these `details`)."""
        assert self.failed_with(code), f"expected {code} via {self.via}, got {self.error!r} ({self.status}): {self.message}"
        if details is not None:
            assert self.details == details, f"expected details {details!r} via {self.via}, got {self.details!r}"
