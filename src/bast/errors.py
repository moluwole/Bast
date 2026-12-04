"""Framework errors. Each carries a stable machine `code` and an HTTP `status`."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Self

if TYPE_CHECKING:
    from bast._context import Actor, Context


@dataclass(frozen=True)
class FollowUp:
    """Work an error carries out of a failing action (see `BastError.after_rollback`)."""

    work: "Callable[[Context], Awaitable[None]]"
    actor: "Actor"
    label: str
    org: int | None = None


class BastError(Exception):
    code: str = "internal_error"
    status: int = 500

    def __init__(self, message: str = "") -> None:
        super().__init__(message or self.default_message)
        self.message: str = message or self.default_message
        self.follow_ups: list[FollowUp] = []

    default_message: str = "Internal error"

    def after_rollback(
        self, work: "Callable[[Context], Awaitable[None]]", *, actor: "Actor", label: str, org: int | None = None
    ) -> Self:
        """Carry `work` out of the action: once the pipeline has rolled the action's context back, it runs
        `work` in a context of its own (for `actor` in `org`, committed), then audits the action. For what
        must outlast a refusal (Refresh revokes a reused token's family): the action's own writes never do.

        - `work` must be idempotent: a job whose action fails is retried, and each attempt runs it again.
        - It runs within the action's remaining time limit, or `bast.pipeline.FOLLOW_UP_TIMEOUT` when
          the action has none.
        - It is audited as `label` (with the action's door): succeeded when it wrote, failed (with the
          error's class) whenever it fails. An Exception is logged and the action's error stands; a
          cancellation propagates, after the action's own audit entry is written.
        - The events it emits are dispatched after the action is audited and its request connection released.
        - It runs once per raised error, however many pipelines the error passes through. While it runs it
          holds a pooled connection of its own (inside a REST request, a second one)."""
        self.follow_ups.append(FollowUp(work, actor, label, org))
        return self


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
