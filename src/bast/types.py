"""Types an API names: `BigInt`, `Id`, and the `Int32` and `AsString` markers.

This module owns three rows of the type table. `BigInt` is a 64-bit integer (`-2**63` to `2**63 - 1`): a
Python `int` in code, and a base-10 string in JSON and GraphQL, because a JSON number loses integers past
`2**53`. `Int32` marks an `int` field as a 32-bit integer (`-2**31` to `2**31 - 1`), and refuses any other on
the way in. `AsString` marks a field whose value is carried as a string. `AsString` is the one explicit
conversion: nothing else turns a number into a string, and no door does it silently.

`Id` is a string that is an identifier: a plain `str` in Python, validated, written and described as one on every
door, and shown as `ID` on GraphQL. It adds no check and no conversion.

`Int32` and `AsString` are markers: `Annotated[int, Int32]`, read by a door with `api_marker`. `AsString` carries
no behaviour here; `Int32` also checks the range when Pydantic validates the value. Their names are provisional
and live only in this module.

This module imports no engine.
"""

from dataclasses import dataclass
from typing import Annotated, Any, Final, Literal, LiteralString, TypeAlias, get_args, get_origin

from pydantic import (
    GetCoreSchemaHandler,
    GetJsonSchemaHandler,
    ValidatorFunctionWrapHandler,
)
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema, PydanticCustomError, core_schema

from bast.errors import ConfigurationError

BIGINT_MIN: Final = -(2**63)
BIGINT_MAX: Final = 2**63 - 1
INT32_MIN: Final = -(2**31)
INT32_MAX: Final = 2**31 - 1


@dataclass(frozen=True)
class ApiMarker:
    """A marker in an `Annotated` that tells a door how to present the value: `kind` is `"bigint"`, `"int32"`,
    `"string"` or `"id"`."""

    kind: Literal["bigint", "int32", "string", "id"]


_BIGINT_DIGITS_MOST: Final = 20
"""The most digits a `BigInt` string may have after its sign and its leading zeros (2**63 has 19): past it, the
string is refused on its length, before it is read."""


_BIGINT_FLOAT_MOST: Final = float(2**63)
"""Where a float holding a whole number is past 64 bits: `-2**63` too, as `-9223372036854775809` rounds to it."""
_BIGINT_RANGE: Final = "A BigInt fits 64 bits, as a signed integer"
"""Why a `BigInt` outside 64 bits is refused (detail code `bigint_range`; any other refusal is `bigint_type`)."""


def parse_bigint(value: object) -> int:
    """The `int` a `BigInt` takes from an `int` or from a string of base-10 digits (an optional leading `-`).

    A `bool`, a float, a string with spaces, a sign `+`, an underscore or an exponent, and a number outside
    64 bits are refused with a `ValueError` that holds no part of the value. A string of more than 20 digits after
    its sign and leading zeros is refused on its length, before it is read, and a float holding a whole number at
    least 2**63 in size (a JSON integer past 64 bits, as REST reads it) for not fitting."""
    if isinstance(value, bool):
        raise ValueError("A BigInt is an integer, not a boolean")  # noqa: TRY004 (Pydantic turns a ValueError into the refusal)
    if isinstance(value, str):
        digits = value.removeprefix("-")
        if not (digits.isascii() and digits.isdigit()):
            raise ValueError("A BigInt is an integer, or a string of base-10 digits")
        significant = digits.lstrip("0")  # linear, and bounded by the request's size
        if len(significant) > _BIGINT_DIGITS_MOST:  # never read: `int()` costs the square of the length, unbounded
            raise ValueError(_BIGINT_RANGE)
        number = int(significant or "0")
        if value.startswith("-"):
            number = -number
    elif isinstance(value, int):
        number = int(value)  # an `int` subclass (an `IntEnum` member) becomes a plain `int`
    elif isinstance(value, float) and value.is_integer() and abs(value) >= _BIGINT_FLOAT_MOST:
        # A JSON integer past 64 bits, which REST's `loads` reads as a float (a 64-bit one is read as an `int`).
        raise ValueError(_BIGINT_RANGE)
    else:
        raise ValueError("A BigInt is an integer, or a string of base-10 digits")  # noqa: TRY004
    if not BIGINT_MIN <= number <= BIGINT_MAX:
        raise ValueError(_BIGINT_RANGE)
    return number


def bigint_text(value: int) -> str:
    """A `BigInt` as the base-10 string JSON and GraphQL carry (the function of its JSON-mode serializer, and of
    every door's writer): an `int` subclass (an `IntEnum` member, a `bool`) as its number. A number outside 64 bits
    is a `ValueError` holding no part of it: a door refuses the result, never writes it."""
    number = int(value)
    if not BIGINT_MIN <= number <= BIGINT_MAX:
        raise ValueError(_BIGINT_RANGE)
    return str(number)


class _Refused:
    """Stands in for a refused value in the validation error, so Pydantic's `input_value` shows no part of it, with
    the refusal's detail code and reason."""

    def __init__(self, code: LiteralString, reason: str) -> None:
        self.code: LiteralString = code
        self.reason = reason

    def __repr__(self) -> str:
        return "<refused>"


def _refused(value: "_Refused") -> PydanticCustomError:
    # The reason is passed as context, never as the template: it is Bast's own text, but a template reads braces.
    return PydanticCustomError(value.code, "{reason}", {"reason": value.reason})


def _refuse(value: object) -> int:
    assert isinstance(value, _Refused)
    raise _refused(value)


def _validate_bigint(value: object, handler: ValidatorFunctionWrapHandler) -> int:
    try:
        return parse_bigint(value)
    except ValueError as exc:
        refused = _Refused("bigint_range", str(exc)) if str(exc) == _BIGINT_RANGE else _Refused("bigint_type", str(exc))
        return handler(refused)  # raises: the error then names the stand-in, not the value


@dataclass(frozen=True)
class BigIntSpec(ApiMarker):
    """The `ApiMarker` of `BigInt`, which also teaches Pydantic to validate and serialize it."""

    kind: Literal["bigint", "int32", "string", "id"] = "bigint"

    def __get_pydantic_core_schema__(self, source: Any, handler: GetCoreSchemaHandler) -> CoreSchema:
        return core_schema.no_info_wrap_validator_function(
            _validate_bigint,
            core_schema.no_info_plain_validator_function(_refuse),
            serialization=core_schema.plain_serializer_function_ser_schema(bigint_text, when_used="json"),
        )

    def __get_pydantic_json_schema__(self, schema: CoreSchema, handler: GetJsonSchemaHandler) -> JsonSchemaValue:
        return {"type": "string", "format": "int64", "pattern": r"^-?[0-9]+$"}


INT32_RULE: Final = f"An Int32 is a whole number from {INT32_MIN} to {INT32_MAX}"


def _refuse_stand_in(value: object, handler: ValidatorFunctionWrapHandler) -> int:
    if isinstance(value, _Refused):
        raise _refused(value)
    return handler(value)


def _validate_int32(value: object, handler: ValidatorFunctionWrapHandler) -> int:
    # Pydantic's own `int` rules first: a string of digits in lax mode, never a float part.
    number: int = handler(value)
    if INT32_MIN <= number <= INT32_MAX:
        return number
    return handler(_Refused("int32_range", INT32_RULE))  # raises: the error then names the stand-in, not the value


@dataclass(frozen=True)
class Int32Spec(ApiMarker):
    """The `ApiMarker` of `Int32`, which also teaches Pydantic to refuse an `int` outside 32 bits on the way in, on
    every input door (a model field and an action parameter alike): a value sent through a door or a job, or passed
    to an action, then fits GraphQL's `Int`. A value the app saves itself is not checked. The refusal holds no part
    of the value."""

    kind: Literal["bigint", "int32", "string", "id"] = "int32"

    def __get_pydantic_core_schema__(self, source: Any, handler: GetCoreSchemaHandler) -> CoreSchema:
        inner = core_schema.no_info_wrap_validator_function(_refuse_stand_in, handler(source))
        return core_schema.no_info_wrap_validator_function(_validate_int32, inner)

    def __get_pydantic_json_schema__(self, schema: CoreSchema, handler: GetJsonSchemaHandler) -> JsonSchemaValue:
        return {**handler(schema), "minimum": INT32_MIN, "maximum": INT32_MAX}


BigInt: TypeAlias = Annotated[int, BigIntSpec()]  # noqa: UP040 (`api_marker` reads an `Annotated`, not a `type` alias)
Int32: Final = Int32Spec()
AsString: Final = ApiMarker("string")
Id: TypeAlias = Annotated[str, ApiMarker("id")]  # noqa: UP040 (read by `api_marker`, as `BigInt`)


def api_marker(annotation: Any) -> ApiMarker | None:
    """The one `ApiMarker` in an `Annotated` annotation, or `None` when it holds none (or is not `Annotated`).

    Two markers on one annotation are a `ConfigurationError`."""
    if get_origin(annotation) is not Annotated:
        return None
    found = [meta for meta in get_args(annotation)[1:] if isinstance(meta, ApiMarker)]
    if len(found) > 1:
        raise ConfigurationError("An annotation carries one of BigInt, Int32, AsString and Id, not several")
    return found[0] if found else None
