"""Framework errors. Each carries a stable machine `code` and an HTTP `status`."""

import dataclasses
import functools
import re
import typing
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Self, TypedDict, cast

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
    """SQLAlchemy's class for it: `IntegrityError`, `DataError`, `OperationalError`, `ProgrammingError`, `DBAPIError`,
    `StatementError`. The drivers differ in which they raise for the same mistake."""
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


class OrganizationRequired(PolicyDenied):
    """The call needs an organization and names none (403, `organization_required`).

    Raised for a signed-in caller of a door (REST, GraphQL, MCP, the WebSocket, a page) whose call reaches an
    organization's records; it depends only on the missing organization, never on whether a record exists. See
    `Action.needs_organization`."""

    code = "organization_required"
    default_message = "This action needs an organization"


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


_VALUE_FREE: Final[Mapping[str, tuple[str, str]]] = {
    "json_invalid": ("Invalid JSON", "Invalid JSON"),
    "get_attribute_error": ("Error extracting attribute", "Error extracting attribute"),
    "iteration_error": ("Error iterating over object", "Error iterating over object"),
    "mapping_type": ("Input should be a valid mapping", "Input should be a valid mapping"),
    "no_such_attribute": ("Object has no such attribute", "Object has no such attribute"),
    "date_parsing": ("Input should be a valid date in the format YYYY-MM-DD", "Input should be a valid date in the format YYYY-MM-DD"),
    "date_from_datetime_parsing": ("Input should be a valid date or datetime", "Input should be a valid date or datetime"),
    "time_parsing": ("Input should be in a valid time format", "Input should be in a valid time format"),
    "datetime_parsing": ("Input should be a valid datetime", "Input should be a valid datetime"),
    "datetime_object_invalid": ("Invalid datetime object", "Invalid datetime object"),
    "datetime_from_date_parsing": ("Input should be a valid datetime or date", "Input should be a valid datetime or date"),
    "time_delta_parsing": ("Input should be a valid timedelta", "Input should be a valid timedelta"),
    "url_parsing": ("Input should be a valid URL", "Input should be a valid URL"),
    "url_syntax_violation": ("Input violated strict URL syntax rules", "Input violated strict URL syntax rules"),
    "uuid_parsing": ("Input should be a valid UUID", "Input should be a valid UUID"),
    "bytes_invalid_encoding": ("Data should be valid {encoding}", "Data is not valid in the expected encoding"),
    "union_tag_invalid": (
        "Input tag found using {discriminator} does not match any of the expected tags: {expected_tags}",
        "Input tag does not match any of the expected tags",
    ),
    "timezone_offset": ("Timezone offset of {tz_expected} required", "Another timezone offset is required"),
    "too_short": ("{field_type} should have at least {min_length} item{plural} after validation", "Too few items"),
    "too_long": ("{field_type} should have at most {max_length} item{plural} after validation", "Too many items"),
    # pydantic's own (its Python layer, outside pydantic_core's catalogue)
    "zoneinfo_str": ("Input should be a valid IANA time zone", "Input should be a valid IANA time zone"),
    "byte_size_unit": ("Could not interpret the byte unit", "Could not interpret the byte unit"),
    "import_error": ("Invalid python path", "Invalid python path"),
    "base64_decode": ("Base64 decoding error", "Base64 decoding error"),
    "payment_card_number_brand": (
        "Card number has the wrong length for its brand",
        "Card number has the wrong length for its brand",
    ),
}
"""Bast's message for each Pydantic error type whose own message fills in text taken from the input (a character of
a UUID, the tag sent, the length sent, a parser's note on the input): the template's rule, filled from the schema's
side of the error's `ctx` only, and the bare wording when that `ctx` is not there (`errors(include_context=False)`).
`plural` is `s` unless the length in the rule is 1. Any type not here keeps Pydantic's message, which holds no
input (a test over pydantic_core's catalogue keeps it so); the app's own `value_error` and `assertion_error` text
is the app's (the docs ask it never to put the value there)."""


_INPUT_DERIVED: Final = frozenset(
    {"error", "tag", "tz_actual", "actual_length", "encoding_error", "attribute", "value", "unit", "brand", "required_length"}
)
"""The `ctx` keys of the `_VALUE_FREE` types that Pydantic fills from the input. An error of one of those types whose
`ctx` has none of them is a `PydanticCustomError` reusing the type (a public id's "Input should be a valid Order id
(a UUID)"): its message is its author's, and kept. One with no `ctx` at all cannot be told from Pydantic's own
error read without its context, so it gets the bare wording: give a custom error reusing a listed type a `ctx`."""


_EMAIL_INVALID: Final = "value is not a valid email address"
"""The start of pydantic's `EmailStr` / `NameEmail` refusal, kept without its `: {reason}`."""


def _message(error: "ErrorDetails") -> str:
    """`error`'s message in `details`: Pydantic's, without "Value error, ", or Bast's value-free one (`_VALUE_FREE`)."""
    kind = error["type"]
    if kind == "value_error" and "reason" in (error.get("ctx") or {}) and error["msg"].startswith(_EMAIL_INVALID):
        return _EMAIL_INVALID  # pydantic's EmailStr passes email-validator's reason on, which can quote the address
    if (replaced := _VALUE_FREE.get(kind)) is None:
        return error["msg"].removeprefix(_VALUE_ERROR_PREFIX)
    given = error.get("ctx")
    if given is not None and not _INPUT_DERIVED & given.keys():  # a custom error reusing the type: its own message
        return error["msg"].removeprefix(_VALUE_ERROR_PREFIX)
    template, bare = replaced
    ctx = dict(given or {})
    length = ctx.get("min_length", ctx.get("max_length"))
    ctx["plural"] = "" if length == 1 else "s"
    try:
        return template.format_map(ctx)
    except (KeyError, ValueError, IndexError):
        return bare


def validation_details(
    errors: "Sequence[ErrorDetails]", submitted: object, *, declared: "Collection[str]" = ()
) -> dict[str, list[FieldError]]:
    """Pydantic's `errors` (`ValidationError.errors(include_input=False)`) in `InvalidInput.details`' shape: each field
    path (see `field_path`) to its entries, in Pydantic's order, each Pydantic's `type` as the code and its message
    without the "Value error, " prefix, or Bast's value-free message where Pydantic's would repeat part of the input
    (`_VALUE_FREE`; pass `include_context=True` to keep the schema's part of the rule). Call it after the `except`
    block, so nothing it raises chains the `ValidationError` (which holds the input). `submitted` is only walked to
    tell a field from a union's branch. `declared` are the names the input declares (`input_names`): any other key in
    a path is the caller's and is named only when `shown_name` allows it (`field_path`). At most
    `MAX_DETAILED_ERRORS` are named; the rest are counted under `ROOT_FIELD` (code `TOO_MANY_ERRORS`)."""
    details: dict[str, list[FieldError]] = {}
    for error in errors[:MAX_DETAILED_ERRORS]:
        message = _message(error)
        path = field_path(error["loc"], submitted, presence=error["type"] in _PRESENCE, declared=declared)
        details.setdefault(path, []).append(FieldError(code=error["type"], message=message))
    if (more := len(errors) - MAX_DETAILED_ERRORS) > 0:
        counted = f"…and {more} more problem{'' if more == 1 else 's'}"
        details.setdefault(ROOT_FIELD, []).append(FieldError(code=TOO_MANY_ERRORS, message=counted))
    return details


_PRESENCE: Final = frozenset({"missing", "extra_forbidden"})
"""Pydantic's error types about a field's presence: the last part of their `loc` is a field that was not sent, or
one the input does not take, so it cannot index into the submitted value and is kept all the same."""


@functools.cache
def input_names(model: type) -> frozenset[str]:
    """Framework-internal: every name `model` declares for its input, nested types included: each field's name, its
    `alias` and the strings of its `validation_alias`, through Pydantic models, dataclasses and TypedDicts anywhere in
    the annotations (inside lists, unions, dicts' values). The names a `details` path may show as they are
    (`field_path`)."""
    from pydantic import BaseModel  # here: `bast.errors` is imported before anything else
    from pydantic.fields import FieldInfo

    names: set[str] = set()
    seen: set[int] = set()

    def walk(tp: object) -> None:
        if id(tp) in seen:
            return
        seen.add(id(tp))
        if isinstance(tp, typing.TypeAliasType) or type(tp).__name__ == "TypeAliasType":  # `type X = ...`, or
            walk(getattr(tp, "__value__", None))  # typing_extensions' own class of it
        for arg in typing.get_args(tp):
            walk(arg)
        if isinstance(tp, FieldInfo):  # `Annotated[..., Field(alias=...)]` (a TypedDict's or a dataclass's)
            if isinstance(tp.alias, str):
                names.add(tp.alias)
            names.update(_alias_strings(tp.validation_alias))
            return
        pydantic_fields: object = getattr(tp, "__pydantic_fields__", None) if isinstance(tp, type) else None
        if isinstance(pydantic_fields, dict) and not (isinstance(tp, type) and issubclass(tp, BaseModel)):
            for name, info in cast("dict[str, FieldInfo]", pydantic_fields).items():  # a pydantic dataclass
                names.add(name)
                walk(info)
                walk(info.annotation)
            return
        if isinstance(tp, type) and issubclass(tp, BaseModel):
            for name, info in tp.model_fields.items():
                names.add(name)
                if isinstance(info.alias, str):
                    names.add(info.alias)
                names.update(_alias_strings(info.validation_alias))
                walk(info.annotation)
        elif isinstance(tp, type) and (typing.is_typeddict(tp) or dataclasses.is_dataclass(tp)):
            try:
                hints = typing.get_type_hints(tp, include_extras=True)
            except Exception:  # an unresolvable annotation: its names stay unknown, so shown only as names
                hints = {}
            names.update(hints)
            for hint in hints.values():
                walk(hint)
            if dataclasses.is_dataclass(tp):  # a stdlib dataclass's `x: str = Field(alias=...)`
                for field in dataclasses.fields(tp):
                    walk(field.default)

    walk(model)
    return frozenset(names)


def _alias_strings(alias: object) -> "list[str]":
    """The strings of a `validation_alias`: itself, an `AliasPath`'s parts, an `AliasChoices`' choices."""
    from pydantic import AliasChoices, AliasPath

    if isinstance(alias, str):
        return [alias]
    if isinstance(alias, AliasPath):
        return [part for part in alias.path if isinstance(part, str)]
    if isinstance(alias, AliasChoices):
        return [found for choice in alias.choices for found in _alias_strings(choice)]
    return []


_SHOWN_NAME: Final = re.compile(r"[_A-Za-z][_0-9A-Za-z]{0,63}")


def shown_name(key: object) -> bool:
    """Framework-internal: whether a key the caller chose (one the input does not take, or a key of a mapping it
    does) may be named in an error answer: a GraphQL-style name of at most 64 characters. Any other key could be data
    (an email, a token), so it is left out: the error is reported under the key's parent."""
    return type(key) is str and _SHOWN_NAME.fullmatch(key) is not None


def field_path(
    loc: "Sequence[str | int]", submitted: object, *, presence: bool = False, declared: "Collection[str]" = ()
) -> str:
    """Framework-internal: `loc` as a field path, its parts joined with `.` (`items.0.name`), or `ROOT_FIELD` when it
    names none.

    Pydantic also puts in a part for each branch of a union it tried (`either.int`, `either.str`) and `[key]` for
    a dict key's own error; neither is a field. A part is kept when it indexes into the submitted value (a key of
    the object there, an index of the list), or, for an error about a field's `presence` (missing, or not taken),
    when it is the last part, a name under an object or an index under a list; the rest are dropped.

    A key is named only when the input declares it (one of `declared`, its field names and aliases) or `shown_name`
    allows it: a key of a mapping the input takes, or one it does not take, is the caller's, and could be data (an
    email). At the first that may not be named the path stops, so the problem is under that key's parent."""
    parts: list[str] = []
    here: object = submitted  # JSON from a door (dicts and lists), or a trusted caller's mapping
    last = len(loc) - 1
    for at, part in enumerate(loc):
        caller_key = (held := _as_mapping(here)) is not None and (part in held or (presence and at == last))
        if caller_key and type(part) is str and part not in declared and not shown_name(part):
            break  # a key the caller chose (not a union branch's label, which is not in what was sent)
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


class TransactionRolledBack(BastError):
    """The context was used, or ended normally, after a statement in it had failed (500, `internal_error`).

    When the database refuses a statement, everything the context did is rolled back, and every later use of it raises
    this, until your own `ctx.session.rollback()`. Let the first error leave the context, or open a new one. To try
    something and go on when it is refused, run it in a savepoint: `async with ctx.session.begin_nested():`. A block that
    catches the refusal itself raises this as it ends.

    `database` says what the first refusal was, with no values; it is None when the failure was not a refusal (a
    statement that was cancelled)."""

    code = "internal_error"
    status = 500
    default_message = (
        "An earlier statement failed, so its transaction was rolled back. Let the first error leave the context, "
        "or open a new one"
    )


class RelationNotLoaded(BastError):
    """A relation attribute was read before it was loaded, with `await obj.related(name)` or `Query.with_related(name)`.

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
        "organization_required",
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


class LoggedError:
    """An error handed to error reporting by a log call that writes only its class (see `logged`). Whatever formats the
    record sees the class name: the call left the message out because it can hold a password, a token or a URL."""

    __slots__ = ("error", "facts", "report", "type")

    def __init__(self, error: BaseException | str, report: bool, facts: Mapping[str, object]) -> None:
        self.error = None if isinstance(error, str) else error
        self.type = error if isinstance(error, str) else type(error).__name__
        self.report = report
        """False: the log line stands, and no event is made of it."""
        self.facts = facts
        """What the log call knows of where it failed, by the names of `bast.logging.CONTEXT_FIELDS`."""

    def __repr__(self) -> str:
        return self.type

    def __reduce__(self) -> tuple[Any, ...]:
        """A record sent to another process takes the class's name with it: the exception may not pickle, and its
        message must not travel."""
        return str, (self.type,)


CAUSE: Final = "__bast_cause__"


def caused_by[E: BaseException](error: E, cause: BaseException) -> E:
    """`error`, raised in the place of `cause`, whose text may quote a prompt or a password and must go no further.
    While the app reports its errors, `error` keeps the class and frames of `cause` for them, as plain values: never
    its text, nor the exception itself. The log call beside it says `logged(cause, report=False)`: whoever logs
    `error` in the end reports the failure, once, and knows whether a job is to be retried."""
    from bast.hooks import get_hooks  # bast.hooks imports this module

    reports = get_hooks().error_reports
    if reports is not None:
        BaseException.__setattr__(error, CAUSE, reports.outline(cause))  # past a class's own `__setattr__`
    return error


def logged(error: BaseException | str, *, report: bool = True, **facts: object) -> dict[str, LoggedError]:
    """The `extra=` of a log call that names an error by its class alone: error reporting gets the exception's frames
    from it, and never sends its message. `error` is a name where there is no exception."""
    return {"bast_error": LoggedError(error, report, facts)}
