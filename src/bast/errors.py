"""Framework errors. Each carries a stable machine `code` and an HTTP `status`."""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Self, TypedDict, cast

if TYPE_CHECKING:
    from pydantic_core import ErrorDetails

    from bast._context import Actor, Context


AUDITED_NAME_LENGTH: Final = 200
"""The longest action name or follow-up label: the audit log's `action` column. A longer one is refused when it
is declared, rather than failing every audit write later."""


@dataclass(frozen=True)
class FollowUp:
    """Framework-internal: work an error carries out of a failing action (see `BastError.after_rollback`)."""

    work: "Callable[[Context], Awaitable[None]]"
    actor: "Actor"
    label: str
    org: int | None = None


@dataclass(frozen=True)
class DatabaseRefusal:
    """What a database refusal leaves on the error raised in its place (`BastError.database`): names and codes,
    never values. The refusal itself is not chained: SQLAlchemy's error holds every bound value of the statement
    (`.params`), and the driver's own error can quote the conflicting key."""

    error: str
    """SQLAlchemy's class for it: `IntegrityError`, `DataError`, `OperationalError`, `StatementError`."""
    code: str | None = None
    """The driver's code: the SQLSTATE (PostgreSQL, SQL Server), the extended result code's name (SQLite,
    `SQLITE_CONSTRAINT_UNIQUE`) or the error number (MySQL, `1062`); None if it gives none."""
    constraint: str | None = None
    """The constraint refused, where the driver names it apart from the values: PostgreSQL's constraint name,
    SQLite's `table.column` list (or a CHECK constraint's name), and for a duplicate key the key's name that MySQL and
    MariaDB end their message with (`table.key` on MySQL) and SQL Server's unique index name, read from the fixed
    part of the text only. None for any other MySQL or SQL Server refusal: they quote the row's values in the same
    text."""


class BastError(Exception):
    """The base of every Bast error: a message, a stable machine `code` and an HTTP `status`.

    The doors turn it into the error response (REST) or error entry (GraphQL) with that code.
    """

    code: str = "internal_error"
    status: int = 500
    database: DatabaseRefusal | None = None
    """For an error raised in place of a database refusal (a constraint violation, a rejected value, a lock
    timeout): what it was, with no values. Set by Bast where it translates one; None otherwise. It is set after
    the error is built, so a pickled or copied error does not keep it."""

    def __init__(self, message: str = "") -> None:
        super().__init__(message or self.default_message)
        self.message: str = message or self.default_message
        self.follow_ups: list[FollowUp] = []

    default_message: str = "Internal error"

    def after_rollback(
        self, work: "Callable[[Context], Awaitable[None]]", *, actor: "Actor", label: str, org: int | None = None
    ) -> Self:
        """Framework-internal: not public API, and it may change without notice (Bast's own `Refresh` is its
        only caller). Carry `work` out of the action: once the pipeline has rolled the action's context back, it runs
        `work` in a context of its own (for `actor` in `org`, committed), then audits the action. For what
        must outlast a refusal (Refresh revokes a reused token's family): the action's own writes never do.

        - `work` must be idempotent: a job whose action fails is retried, and each attempt runs it again.
        - The follow-ups of one failed action share one time budget: what is left of the action's time
          limit, but at least `bast.pipeline.FOLLOW_UP_FLOOR` (5 s) and at most `FOLLOW_UP_TIMEOUT` (30 s).
        - It is audited as `label` (with the action's door): succeeded when it wrote, failed (with the
          error's class) whenever it fails. An Exception is logged and the next follow-up runs; the action's
          error stands. A cancellation propagates after the action's own audit entry is written; the
          follow-ups after it are skipped (and logged as skipped).
        - The events it emits are dispatched after the action is audited and its request connection released.
        - Only the follow-ups of the error that leaves the action run, recorded as it leaves (and those of
          the errors inside it, for an exception group). An error the action catches runs none; one it
          converts in an `except` block runs none either: only the new error's own follow-ups run. If the
          time limit ends during the rollback, the recorded follow-ups still run (under the floor).
        - It runs once per raised error, however many pipelines the error passes through. In a nested pipeline
          (an action that runs another through `run_action`) it runs when the inner action fails, while the
          outer action's transaction is still open: it must not need rows that transaction has locked.
        - Inside a REST request it runs on the request's own connection (the rollback has just freed it), in a
          transaction of its own; elsewhere the action's session is already closed, and it opens its own."""
        if len(label) > AUDITED_NAME_LENGTH:
            raise ConfigurationError(f"A follow-up label is at most {AUDITED_NAME_LENGTH} characters (the audit log's)")
        self.follow_ups.append(FollowUp(work, actor, label, org))
        return self


def bare_copy[E: BaseException](exc: E) -> E:
    """A copy of `exc` made without calling its `__init__` (an app's error may take keywords only), with no
    traceback and no chain (`__cause__`, `__context__`): what the frames held, a token or a database error's
    values, stays out of it. Its attributes are the same objects as `exc`'s (a shallow copy)."""
    copied = type(exc).__new__(type(exc), *exc.args)
    copied.__dict__.update(vars(exc))
    copied.__suppress_context__ = True
    return copied


class Unauthenticated(BastError):
    """No valid caller: missing, bad or expired credentials, or an inactive account (401, `unauthenticated`)."""

    code = "unauthenticated"
    status = 401
    default_message = "Authentication required"


class CredentialExpired(Unauthenticated):
    """The credential was valid once and has run out: a session past its lifetime or a token past its expiry
    (401, `session_expired`). An `Unauthenticated` to everything that catches that, and audited as one; only its
    code differs, so a client can tell "sign in again" from "you never signed in"."""

    code = "session_expired"
    default_message = "Your session has expired; sign in again"

    def __init__(self, message: str = "", *, credential: str | None = None) -> None:
        super().__init__(message)
        self.credential: str | None = credential
        """The name of the credential that expired, when it has one worth recording; never sent to the client."""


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


ROOT_FIELD: Final = "__root__"
"""The `InvalidInput.details` key for a problem with the input as a whole rather than one field (an action input's
`model_validator`, say)."""


class FieldError(TypedDict):
    """One problem with one field in `InvalidInput.details`: a stable machine `code` (snake_case, such as
    `string_too_short` or `already_registered`) and a readable `message`."""

    code: str
    message: str


DEFAULT_CODE: Final = "invalid"
"""The code of an `InvalidInput.details` entry given as a bare message."""

TOO_MANY_ERRORS: Final = "too_many_errors"
"""The code of the `ROOT_FIELD` entry that counts the problems past `MAX_DETAILED_ERRORS`."""


class InvalidInput(BastError):
    """The input was refused (422, `validation_error`); `details` says which fields and why.

    `details` has one shape, on every door: an object from field path to a list of entries, each a `FieldError`
    (`{"code": ..., "message": ...}`), such as `{"email": [{"code": "already_registered", "message": "Already
    registered"}]}` (a path joins its fields and list indexes with `.`, as in `items.0.name`; `__root__` is the
    input as a whole), or None when the request as a whole is refused. Give each field a message, a `FieldError`,
    or a list of them; a bare message gets the code `DEFAULT_CODE` (`invalid`). Any other shape is a `TypeError`
    here, where it is raised."""

    code = "validation_error"
    status = 422
    default_message = "Invalid input"

    def __init__(
        self,
        message: str = "",
        details: "Mapping[str, str | FieldError | Sequence[str | FieldError]] | None" = None,
    ) -> None:
        super().__init__(message)
        self.details: dict[str, list[FieldError]] | None = None if details is None else _field_errors(details)


def _field_errors(details: object) -> dict[str, list[FieldError]]:
    """`details` as field path to entries, a copy; TypeError for any other shape."""
    if not isinstance(details, Mapping):
        raise TypeError(f"InvalidInput details must map field paths to messages, not {type(details).__name__}")
    shaped: dict[str, list[FieldError]] = {}
    for field, given in cast(Mapping[object, object], details).items():
        if not isinstance(field, str):
            raise TypeError(f"InvalidInput details keys are field paths (str), not {type(field).__name__}")
        listed: object = [cast(object, given)] if isinstance(given, str | Mapping) else given
        if not isinstance(listed, Sequence) or isinstance(listed, str | bytes) or not listed:
            raise TypeError(f"InvalidInput details for {field!r} must be a message, an entry or a non-empty list of them")
        shaped[field] = [_field_error(field, one) for one in cast(Sequence[object], listed)]
    return shaped


def _field_error(field: str, given: object) -> FieldError:
    if isinstance(given, str) and given:
        return FieldError(code=DEFAULT_CODE, message=given)
    if isinstance(given, Mapping):
        entry = cast(Mapping[object, object], given)
        code, message = entry.get("code"), entry.get("message")
        if len(entry) == 2 and isinstance(code, str) and code and isinstance(message, str) and message:
            return FieldError(code=code, message=message)
    raise TypeError(
        f"InvalidInput details for {field!r}: each must be a message or a {{'code', 'message'}} entry of non-empty str"
    )


MAX_DETAILED_ERRORS: Final = 100
"""The most problems `validation_details` names one by one; the rest are counted under `ROOT_FIELD` ("…and 5 more
problems"). Each costs a walk of its path, and a body can hold hundreds of thousands of them. (Pydantic's own
`errors()`, built before, still lists them all.)"""

_VALUE_ERROR_PREFIX: Final = "Value error, "
"""What Pydantic puts before the message of a `ValueError` raised in a validator."""


def validation_details(errors: "Sequence[ErrorDetails]", submitted: object) -> dict[str, list[FieldError]]:
    """Pydantic's `errors` (`ValidationError.errors(include_input=False)`) in `InvalidInput.details`' shape: each field
    path (see `field_path`) to its entries, in Pydantic's order, each Pydantic's `type` as the code and its message
    without the "Value error, " prefix. Call it after the `except` block, so nothing it raises chains the
    `ValidationError` (which holds the input). `submitted` is only walked to tell a field from a union's branch. At
    most `MAX_DETAILED_ERRORS` are named; the rest are counted under `ROOT_FIELD` (code `TOO_MANY_ERRORS`)."""
    details: dict[str, list[FieldError]] = {}
    for error in errors[:MAX_DETAILED_ERRORS]:
        message = error["msg"].removeprefix(_VALUE_ERROR_PREFIX)
        path = field_path(error["loc"], submitted, presence=error["type"] in _PRESENCE)
        details.setdefault(path, []).append(FieldError(code=error["type"], message=message))
    if (more := len(errors) - MAX_DETAILED_ERRORS) > 0:
        counted = f"…and {more} more problem{'' if more == 1 else 's'}"
        details.setdefault(ROOT_FIELD, []).append(FieldError(code=TOO_MANY_ERRORS, message=counted))
    return details


_PRESENCE: Final = frozenset({"missing", "extra_forbidden"})
"""Pydantic's error types about a field's presence: the last part of their `loc` is a field that was not sent, or
one the input does not take, so it cannot index into the submitted value and is kept all the same."""


def field_path(loc: "Sequence[str | int]", submitted: object, *, presence: bool = False) -> str:
    """Framework-internal: `loc` as a field path, its parts joined with `.` (`items.0.name`), or `ROOT_FIELD` when it
    names none.

    Pydantic also puts in a part for each branch of a union it tried (`either.int`, `either.str`) and `[key]` for
    a dict key's own error; neither is a field. A part is kept when it indexes into the submitted value (a key of
    the object there, an index of the list), or, for an error about a field's `presence` (missing, or not taken),
    when it is the last part, a name under an object or an index under a list; the rest are dropped."""
    parts: list[str] = []
    here: object = submitted  # JSON from a door (dicts and lists), or a trusted caller's mapping
    last = len(loc) - 1
    for at, part in enumerate(loc):
        if (mapping := _as_mapping(here)) is not None:
            if part in mapping:
                here = mapping[part]
                parts.append(str(part))
                continue
            kept = presence and at == last and type(part) is str
        elif (items := _as_items(here)) is not None:
            if type(part) is int and 0 <= part < len(items):
                here = items[part]
                parts.append(str(part))
                continue
            kept = presence and at == last and type(part) is int
        else:
            kept = False
        if kept:
            parts.append(str(part))
    return ".".join(parts) or ROOT_FIELD


def _as_mapping(value: object) -> "Mapping[object, object] | None":
    """`value` when it is a mapping (a JSON object, at once), else None."""
    kind = type(value)
    if kind is dict or (kind is not list and kind is not tuple and isinstance(value, Mapping)):
        return cast(Mapping[object, object], value)
    return None


def _as_items(value: object) -> "Sequence[object] | None":
    """`value` when it is a list or a tuple (a JSON array), else None."""
    return cast(Sequence[object], value) if isinstance(value, list | tuple) else None


class TooLarge(BastError):
    """The request body is larger than the action accepts (413, `too_large`): refused on its
    `Content-Length`, or the moment the bytes read pass the cap. The message names no file or path."""

    code = "too_large"
    status = 413
    default_message = "The request body is too large"

    def __init__(self, message: str = "", *, max_bytes: int | None = None) -> None:
        super().__init__(message)
        self.max_bytes = max_bytes
        """The cap the body passed, when known (the MCP door's error data carries it)."""


class UnsupportedMediaType(BastError):
    """The action does not take a body of the request's content type (415, `unsupported_media_type`):
    multipart sent to an action without an upload, say."""

    code = "unsupported_media_type"
    status = 415
    default_message = "This action does not accept a body of this content type"


class Busy(BastError):
    """The database could not give the request a lock in time (`DATABASE_LOCK_TIMEOUT`, or a busy SQLite),
    or something the request depended on changed while it ran (a member made an owner by `users:grant
    --organization`, say, while they were being removed): nothing was changed, and the same request may
    well succeed in a moment. REST answers 503 with `Retry-After`; it is not logged as a server error."""

    code = "busy"
    status = 503
    default_message = "The database is busy; try again in a moment"
    retry_after: int = 1
    """Seconds a client should wait before it retries (the `Retry-After` header)."""


class RateLimitUnavailable(Busy):
    """The rate-limit store could not be reached and a limit on the action fails closed: nothing ran, and the
    same request may well succeed in a moment. Answered exactly as `Busy` (503 `busy`, `Retry-After: 1`), but
    its own class so the doors do not log it as a database lock wait; the limiter logs the outage itself, at
    most once a minute."""

    default_message = "Rate limiting is unavailable; try again in a moment"


class RateLimited(BastError):
    """The caller is over a rate limit (429, `rate_limited`): nothing ran, and the same request will succeed
    once `retry_after` seconds have passed. The doors answer it like `Busy`: a `Retry-After` header (REST), and
    the same figure in `details` (REST, tools) or `extensions.retryAfter` (GraphQL)."""

    code = "rate_limited"
    status = 429
    default_message = "Too many requests"

    def __init__(self, retry_after: int) -> None:
        super().__init__()
        self.retry_after: int = max(1, retry_after)
        """Whole seconds before a retry can succeed; never below 1 (the `Retry-After` header)."""
        self.details: dict[str, int] = {"retry_after": self.retry_after}


class AiLimitReached(BastError):
    """The organization has reached its monthly AI usage limit (429, `ai_limit_reached`, no `Retry-After`):
    nothing was sent to a model; the rest of the app keeps working."""

    code = "ai_limit_reached"
    status = 429
    default_message = "This organization has reached its AI usage limit for the month"


class AiUnavailable(Busy):
    """The AI model could not answer within its retries and deadline (503, `ai_unavailable`): answered as it is,
    like `Busy`, with `Retry-After` when the provider said how long to wait. Its own class, so the doors do not
    log it as a database lock wait; `bast.ai` logs the outage itself."""

    code = "ai_unavailable"
    default_message = "The AI model is unavailable; try again in a moment"

    def __init__(self, message: str = "", *, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.retry_after: int | None = (  # pyright: ignore[reportIncompatibleVariableOverride]
            None if retry_after is None else max(1, retry_after)
        )
        """Whole seconds the provider asked for, never below 1; None when it did not say (no `Retry-After`)."""


class AiRefused(BastError):
    """The model declined to answer (422, `ai_refused`). The message never carries the provider's reason."""

    code = "ai_refused"
    status = 422
    default_message = "The AI model declined to answer"


class AiInvalidAnswer(BastError):
    """A typed answer (`ai.extract`) that did not validate, even after one corrective retry (502,
    `ai_invalid_answer`). A server error: every door answers it as its internal error and never shows the
    message (REST answers each status of 500 or more that is not `Busy` so)."""

    code = "ai_invalid_answer"
    status = 502
    default_message = "The AI model's answer did not match the expected type"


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


BAST_ERROR_CODES: Final = frozenset(
    {
        "unauthenticated",
        "session_expired",
        "forbidden",
        "not_found",
        "organization_not_found",
        "validation_error",
        "too_large",
        "unsupported_media_type",
        "busy",
        "rate_limited",
        "login_locked",
        "invitation_mail_limit",
        "ai_limit_reached",
        "ai_unavailable",
        "ai_refused",
        "ai_invalid_answer",
        "internal_error",
        "bad_request",
        "method_not_allowed",
        "unavailable",
        "too_many_connections",
        "conflict",
        "request_timeout",
    }
)
"""Every code Bast itself answers with: the keys the `ERROR_CODES` setting may rename."""


def public_code(code: str) -> str:
    """The code a client is shown for `code`: the app's choice in the `ERROR_CODES` setting, else `code` itself.
    Only Bast's codes are keys of the setting: a code an app sets on an error of its own that is not one of Bast's
    is never renamed, and comes back unchanged. The lookup is by the code, not the class: a subclass of one of
    Bast's errors that keeps its parent's code is renamed as the parent's is."""
    from bast.settings import get_settings  # not at import: the settings module imports this one

    return get_settings().error_codes.get(code, code)
