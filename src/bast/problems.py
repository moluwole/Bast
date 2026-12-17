"""Error codes an app returns inside a result, and the `UserError` each one becomes.

Bast has two kinds of error: a request-level error (`bast.errors`, lowercase codes such as `rate_limited`) is
raised and ends the request, while a problem (`Problem`, an UPPER_CASE code such as `SKU_TAKEN`) is returned in
an action's result as a `UserError`, for a form to show next to a field. docs/reference/errors.md has both.

An app declares its codes in a subclass of `ErrorCodes`, builds a `Problem` for each thing wrong with the input, and
returns `user_errors(problems)` in its result's field. Every way Bast offers to build a `UserError` (the
constructor, `UserError.from_problem`, `user_errors`, `UserError.model_construct`, `UserError.model_copy`,
`UserError.copy`) refuses a code no `ErrorCodes` class declares, so a typo is an app bug (`internal_error`), never
sent to a client.
`UserError`'s own docstring is its description in the GraphQL schema and the MCP outputSchema, so it is written for
an API client and names nothing in Python.
"""

import re
import sys
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Final, NoReturn, Self, cast

from pydantic import BaseModel, ConfigDict, Field, field_validator

from bast.errors import ConfigurationError
from bast.output_types import graphql_name

_CODE_NAME: Final = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*")

_INT_MAX: Final = 2_147_483_647
"""The largest GraphQL `Int` (32-bit): the longest `retry_after_seconds`."""

_declared: set[str] = set()
"""Every code of every `ErrorCodes` class defined so far."""


def is_declared(code: object) -> bool:
    """Whether `code` is a string that some `ErrorCodes` class defined so far declares."""
    return isinstance(code, str) and code in _declared


class _ErrorCodesMeta(type):
    """Checks an `ErrorCodes` class body when the class is defined, and lets the class be iterated."""

    __bast_codes__: tuple[str, ...]
    __bast_code_set__: frozenset[str]

    def __new__(
        mcs,
        name: str,
        bases: tuple[type, ...],
        namespace: dict[str, Any],
        /,
        **kwargs: Any,
    ) -> "_ErrorCodesMeta":
        inherited: dict[str, type] = {}  # each inherited code and the class it comes from
        for base in bases:
            if not isinstance(base, _ErrorCodesMeta):
                raise ConfigurationError(
                    f"{name} can only extend ErrorCodes classes, not {base.__qualname__}: it is a class of codes"
                )
            for code in base.__bast_codes__:
                inherited.setdefault(code, _origin(base, code))
        own = [key for key in namespace if not key.startswith("_")]
        for key in _annotated_names(namespace):
            if not key.startswith("_") and key not in namespace:
                raise ConfigurationError(
                    f'{name}.{key}: an annotation alone is not a code: give it its value, {key} = "{key}"'
                )
        for key in own:
            _check_code(name, key, namespace[key], inherited.get(key))
        codes = (*inherited, *(key for key in own if key not in inherited))
        cls = super().__new__(
            mcs,
            name,
            bases,
            {
                **namespace,
                "__bast_codes__": codes,
                "__bast_code_set__": frozenset(codes),
            },
            **kwargs,
        )
        _declared.update(codes)
        return cls

    def __iter__(cls) -> Iterator[str]:
        """Every code: the inherited ones first (bases in order), then the class's own as written."""
        return iter(cls.__bast_codes__)

    def __contains__(cls, code: object) -> bool:
        return isinstance(code, str) and code in cls.__bast_code_set__

    def __len__(cls) -> int:
        return len(cls.__bast_codes__)

    def __repr__(cls) -> str:
        return f"<error codes {cls.__module__}.{cls.__qualname__}: {len(cls)} codes>"

    def __setattr__(cls, name: str, value: object) -> NoReturn:
        raise AttributeError(f"{cls.__qualname__} is a class of error codes: its codes are set where it is defined")

    def __delattr__(cls, name: str) -> NoReturn:
        raise AttributeError(f"{cls.__qualname__} is a class of error codes: its codes are set where it is defined")

    def __call__(cls, *args: object, **kwargs: object) -> NoReturn:
        raise TypeError(
            f"{cls.__qualname__} is a class of error codes, not made into objects: use {cls.__qualname__}.CODE"
        )


def _origin(cls: _ErrorCodesMeta, code: str) -> type:
    """The class in `cls`'s MRO that first declares `code`: the most basic one."""
    for klass in reversed(cls.__mro__):
        if code in vars(klass) and isinstance(klass, _ErrorCodesMeta):
            return klass
    return cls


def _annotated_names(namespace: dict[str, Any]) -> list[str]:
    """The names a class body annotates, with or without a value. Before Python 3.14 the body's namespace holds
    them as `__annotations__`; from 3.14 they are lazy, behind the body's annotate function, which is called in
    the forward-reference format so an annotation naming something not defined yet is no error."""
    annotations = namespace.get("__annotations__")
    if isinstance(annotations, dict):
        return [str(key) for key in cast(dict[object, object], annotations)]
    if sys.version_info >= (3, 14):
        import annotationlib

        annotate = annotationlib.get_annotate_from_class_namespace(namespace)
        if annotate is not None:
            return list(annotationlib.call_annotate_function(annotate, annotationlib.Format.FORWARDREF))
    return []


def _is_helper(value: object) -> bool:
    """Whether `value` is a function, method, property or other descriptor (or any callable): never a code."""
    return callable(value) or hasattr(type(value), "__get__")


def _check_code(cls: str, name: str, value: object, inherited_from: type | None) -> None:
    if _is_helper(value):
        raise ConfigurationError(
            f"{cls}.{name}: an ErrorCodes class holds only codes, not functions, methods or properties; name a "
            f"helper with a leading _, such as _{name}"
        )
    if not _CODE_NAME.fullmatch(name):
        if name.lower() == name:
            raise ConfigurationError(
                f"{cls}.{name}: an error code is UPPER_CASE, such as {name.upper()}. Lowercase codes are Bast's "
                f"request-level codes (BastError.code, renamed with ERROR_CODES), which are raised, not returned"
            )
        raise ConfigurationError(f"{cls}.{name}: an error code is UPPER_CASE with underscores, such as SKU_TAKEN")
    if type(value) is not str:
        raise ConfigurationError(f'{cls}.{name}: a code is the string of its name, {name} = "{name}"')
    if value != name and inherited_from is not None:
        raise ConfigurationError(
            f"{cls}.{name}: {name} is inherited from {inherited_from.__qualname__} and cannot take another value"
        )
    if value != name:
        raise ConfigurationError(f'{cls}.{name}: a code is the string of its name, {name} = "{name}"')


class ErrorCodes(metaclass=_ErrorCodesMeta):
    """Bast's shared error codes for problems an action returns in its result. Extend it with your own:

        class ErrorCode(bast.ErrorCodes):
            SKU_TAKEN = "SKU_TAKEN"

    `ErrorCode` then has every shared code and `SKU_TAKEN`. Iterate it for every code; `"SKU_TAKEN" in ErrorCode`
    and `len(ErrorCode)` work. A code is an UPPER_CASE name whose value is that name; anything else in the class
    body (a lowercase name, another value, a code inherited with a different value) is a `ConfigurationError` when
    the class is defined, and so is a public function, method or property (name a helper with a leading `_`) or
    an annotation without its value (`SKU_TAKEN: str`). Names starting with `_` are not codes. The class cannot be
    changed or instantiated.
    A code is an API contract clients switch on: never rename one.
    """

    # General.
    INVALID_INPUT = "INVALID_INPUT"
    RATE_LIMITED = "RATE_LIMITED"
    PERMISSION_NOT_HELD = "PERMISSION_NOT_HELD"
    # Identity.
    INVALID_EMAIL = "INVALID_EMAIL"
    EMAIL_TAKEN = "EMAIL_TAKEN"
    INVALID_PASSWORD = "INVALID_PASSWORD"
    PASSWORD_MISMATCH = "PASSWORD_MISMATCH"
    INVALID_CREDENTIALS = "INVALID_CREDENTIALS"
    LOGIN_LOCKED = "LOGIN_LOCKED"
    # One-time codes.
    INVALID_CODE = "INVALID_CODE"
    CODE_EXPIRED = "CODE_EXPIRED"
    TOO_MANY_ATTEMPTS = "TOO_MANY_ATTEMPTS"
    # Contact details.
    INVALID_PHONE_NUMBER = "INVALID_PHONE_NUMBER"
    INVALID_COUNTRY = "INVALID_COUNTRY"
    # Uploads.
    UNSUPPORTED_FILE_TYPE = "UNSUPPORTED_FILE_TYPE"
    FILE_TOO_LARGE = "FILE_TOO_LARGE"
    TOO_MANY_FILES = "TOO_MANY_FILES"
    UPLOAD_NOT_FOUND = "UPLOAD_NOT_FOUND"
    UPLOAD_EXPIRED = "UPLOAD_EXPIRED"
    STORAGE_UNAVAILABLE = "STORAGE_UNAVAILABLE"
    # Invitations.
    INVALID_ROLE = "INVALID_ROLE"
    INVITE_EXISTS = "INVITE_EXISTS"
    INVITE_EXPIRED = "INVITE_EXPIRED"


def _is_retry(value: object) -> bool:
    return value is None or (isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= _INT_MAX)


def _check_declared(owner: str, code: object) -> None:
    """Refuse `code` unless some `ErrorCodes` class declares it: `owner` (`Problem`, `UserError`) names the builder.
    A string is quoted (codes are constants); anything else is named by its type only, never shown."""
    if not is_declared(code):
        shown = repr(code) if isinstance(code, str) else f"of type {type(code).__name__}"
        raise ConfigurationError(
            f"{owner} code {shown} is not declared by any ErrorCodes class: add it to your subclass of bast.ErrorCodes"
        )


def _plain_code(owner: str, code: object) -> str:
    """`code` as a plain `str`, once it is declared: a missing one is refused, and a `str` subclass is made a plain
    `str` first so it is checked by its real text, whatever its `__eq__` and `__hash__` claim."""
    if code is None:
        raise ConfigurationError(f"{owner} needs a code")
    text = str.__str__(code) if isinstance(code, str) else code
    _check_declared(owner, text)
    return cast(str, text)


def _check_retry(owner: str, value: object) -> None:
    """Refuse a `retry_after_seconds` that is not `None` or an int from 0 to the largest GraphQL `Int`. An int out
    of range is shown; for anything else only its type is."""
    if not _is_retry(value):
        shown = repr(value) if isinstance(value, int) and not isinstance(value, bool) else type(value).__name__
        raise ConfigurationError(
            f"{owner} retry_after_seconds must be None or an int from 0 to {_INT_MAX}, got {shown}"
        )


def _checked_update(update: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """`update` for a copy of a `UserError`, refused if it holds an undeclared code or a bad retry; its code is
    made a plain `str`."""
    if update is None:
        return None
    checked = dict(update)
    if "code" in checked:
        checked["code"] = _plain_code("UserError", checked["code"])
    if "retry_after_seconds" in checked:
        _check_retry("UserError", checked["retry_after_seconds"])
    return checked


@dataclass(frozen=True)
class Problem:
    """An expected problem an action returns rather than raises, such as a SKU already taken.

    `code` is declared by an `ErrorCodes` class; `field` is the API's camelCase name of the input it is about;
    `retry_after_seconds` says when trying again may work. A code no `ErrorCodes` class declares, or a value of the
    wrong type, is a `ConfigurationError`: an app bug, never sent to a client. `user_errors` turns problems into
    the `UserError`s a result carries.
    """

    code: str
    message: str
    field: str | None = None
    retry_after_seconds: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.code, str):  # pyright: ignore[reportUnnecessaryIsInstance]  (for untyped callers)
            raise ConfigurationError(f"Problem code must be a string, got {type(self.code).__name__}")
        _check_declared("Problem", self.code)
        if not isinstance(self.message, str):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ConfigurationError(f"Problem {self.code} message must be a string, got {type(self.message).__name__}")
        if self.field is not None and not isinstance(self.field, str):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ConfigurationError(
                f"Problem {self.code} field must be a string or None, got {type(self.field).__name__}"
            )
        _check_retry(f"Problem {self.code}", self.retry_after_seconds)


@graphql_name("UserError")
class UserError(BaseModel):
    """A problem with the input that stopped an action, returned in its result for a form to show; the request
    itself succeeded. `code` is a stable UPPER_CASE code to switch on, such as `SKU_TAKEN`. `field` is the input the
    problem is about, by its name in this API, or null when it is about the request as a whole. `message` is for a
    person to read; it may change, so never switch on it. `retryAfterSeconds` is how many seconds to wait before
    trying again may work, or null.
    """

    # Every key is always sent, so a serialization schema (the MCP outputSchema) marks all four required.
    model_config = ConfigDict(
        frozen=True, json_schema_serialization_defaults_required=True, hide_input_in_errors=True
    )

    code: str
    field: str | None = None
    message: str
    retry_after_seconds: Annotated[int | None, Field(strict=True, ge=0, le=_INT_MAX)] = None

    @field_validator("code")
    @classmethod
    def _declared_code(cls, code: str) -> str:
        if not is_declared(code):
            raise ValueError(f"{str.__str__(code)!r} is not declared by any ErrorCodes class")
        return str.__str__(code)  # a plain str, even from a str subclass such as a StrEnum member

    @classmethod
    def model_construct(cls, _fields_set: set[str] | None = None, **values: Any) -> Self:
        """Pydantic's build without validation, which still refuses an undeclared code or an out-of-range
        `retry_after_seconds` (`ConfigurationError`), so a `UserError` built this way cannot send a typo either."""
        code = _plain_code("UserError", values.get("code"))
        _check_retry("UserError", values.get("retry_after_seconds"))
        return super().model_construct(_fields_set, **{**values, "code": code})

    def model_copy(self, *, update: Mapping[str, Any] | None = None, deep: bool = False) -> Self:
        """Pydantic's copy, which does not validate `update`; an undeclared code or an out-of-range
        `retry_after_seconds` in it is still refused (`ConfigurationError`)."""
        return super().model_copy(update=_checked_update(update), deep=deep)

    def copy(  # pyright: ignore[reportIncompatibleMethodOverride]  (Pydantic's deprecated copy, kept checked)
        self,
        *,
        include: Any = None,
        exclude: Any = None,
        update: Mapping[str, Any] | None = None,
        deep: bool = False,
    ) -> Self:
        """Pydantic's deprecated `copy`, which does not validate `update` either; it is checked as `model_copy`'s."""
        return super().copy(  # pyright: ignore[reportDeprecated]
            include=include, exclude=exclude, update=_checked_update(update), deep=deep
        )

    @classmethod
    def from_problem(cls, problem: Problem) -> "UserError":
        """The `UserError` for `problem`, field for field: what `user_errors` builds for each problem. GraphQL
        selects it as `UserError { code field message retryAfterSeconds }`; REST, MCP and the WebSocket send the
        same four fields snake_case. A code no `ErrorCodes` class declares fails validation, so a typo is never sent.
        """
        return cls(
            code=problem.code,
            field=problem.field,
            message=problem.message,
            retry_after_seconds=problem.retry_after_seconds,
        )


def user_errors(problems: Iterable[Problem]) -> list[UserError]:
    """The `UserError`s for `problems`, in order: what a result's `user_errors` field holds. Any iterable of
    `Problem` works (a list, a generator); anything else in it is a `ConfigurationError`."""
    errors: list[UserError] = []
    for index, problem in enumerate(problems):
        if not isinstance(problem, Problem):  # pyright: ignore[reportUnnecessaryIsInstance]  (for untyped callers)
            raise ConfigurationError(
                f"user_errors takes Problem values, got {type(problem).__name__} at position {index}"
            )
        errors.append(UserError.from_problem(problem))
    return errors
