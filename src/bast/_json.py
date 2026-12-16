"""Bast's one JSON codec: every module decodes and encodes JSON values through `loads` and `dumps` here, so the
library underneath is named in this file only (tests/architecture/test_json_library.py). Records and pages are
the exception: their output models write them with Pydantic's own `dump_json` (`bast.serialization`).

The library is pydantic_core (`from_json`, `to_json`): Rust, maintained by Pydantic, and already what Bast's
models are validated and written with. It replaced orjson, which had four advisories with no fixed release
(ticket 17tnw2bu3tw). What clients see did not change (tests/test_json.py pins it), and the few places where
the two libraries differ are closed here:

- **Numbers past 64 bits.** An integer outside `[-2**63, 2**64 - 1]` is read as a float, and a number too
  large for a float (`1e400`, an integer of 309 digits) is refused, as before; pydantic_core alone keeps a
  large integer exact and reads `1e400` as infinity. A text that may hold such a number (19 digits before any
  point, or an exponent of 3 digits) is found by a substring search in C, then a scan of the few that match;
  only such a text is read again, by the standard library's decoder with orjson's rules. It reads the text, not
  the value, so a number refused under a repeated key (`{"a": 1e400, "a": 1}`) is still refused.
- **Not-a-number.** `NaN` and `Infinity` are refused on the way in and written as `null` on the way out.
- **Text with a lone surrogate** is refused as not JSON (pydantic_core raises a `TypeError` for it).
- **No shared string cache.** Strings decoded for one request are never kept for the next
  (`cache_strings=False`).
- **Sorted keys** (`dumps(value, sort_keys=True)`): dict keys are sorted at every level before encoding, for the
  canonical spellings that name stored state (a cached action's input digest, a rate-limit counter, a GraphQL
  subscription's share key). Callers pass plain JSON values with string keys there.
- **Canonical values** (`canonical`): the spellings that name stored state were written by orjson from Python
  values (a datetime, a UUID, an enum, a dataclass), and pydantic_core spells some of them otherwise (an aware
  UTC datetime as `Z`, not `+00:00`) or masks them (a `SecretStr` inside a model). `canonical` turns a value
  into plain JSON values spelled as orjson spelled them, handing anything else to the caller's `default`, so
  a cached result or a rate-limit counter keeps its key across the switch.

`dumps` writes what pydantic_core writes for the types it knows: callers hand it plain JSON values (`dict` with
string keys, `list`, `tuple`, `str`, `int`, `float`, `bool`, `None`). A value it cannot write, one nested past
255 levels, or a string with a lone surrogate raises `JSONEncodeError`, a `TypeError`.

How deeply JSON may nest on the way in is the doors' check (`bast.json_depth`), made before `loads`; pydantic_core
itself decodes to about 200 levels, the most `REQUEST_MAX_JSON_DEPTH` allows.
"""

import dataclasses
import json
import re
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from enum import Enum
from typing import Any, Final, cast
from uuid import UUID

from pydantic_core import PydanticSerializationError, from_json, to_json

__all__ = ["JSONDecodeError", "JSONEncodeError", "canonical", "dumps", "loads"]


class JSONDecodeError(ValueError):
    """The text is not one JSON value. The message never quotes the text."""


class JSONEncodeError(TypeError):
    """The value cannot be written as JSON."""


_INT_MIN: Final = -(2**63)
_INT_MAX: Final = 2**64 - 1
_DIGITS_AS_ZERO: Final = bytes.maketrans(b"123456789E", b"000000000e")
"""Every digit made `0` and `E` made `e`. A number that may be past 64 bits has a run of 19 digits before any point;
one that may be past a float's range has a 3-digit exponent that is not negative. In the translated body each is one
of these substrings, found by a search in C (a fraction of a nanosecond a byte for most bodies)."""
_MAY_OVERFLOW: Final = (b"0" * 19, b"e000", b"e+000")
_CLASSES: Final = bytes(
    b"0"[0]
    if chr(i) in "0123456789"
    else b"e"[0]
    if chr(i) in "eE"
    else b"."[0]
    if chr(i) in ".-+"
    else b","[0]
    if chr(i) in "[:,"
    else b" "[0]
    if chr(i) in " \t\n\r"
    else b"x"[0]
    for i in range(256)
)
"""Each byte by what it is next to a number: `0` a digit, `e` an exponent, `.` a sign or a point, `,` what a number
follows, ` ` whitespace, `x` anything else (a quote, a letter, a brace, a byte of UTF-8)."""
_IN_A_NUMBER: Final = re.compile(rb",[ ]*+\.?+(?:0{19}|0++(?:\.0++)?+e\.?+000)")
"""In the classes of `,` and the body: a number (after the start, `[`, `:` or `,` and whitespace) that may overflow.
A UUID or a hash in a string can hold `e` and three digits, but follows a quote or a letter, not one of these.
Possessive, so linear in the body."""
_INFINITY: Final = float("inf")
_TOO_DEEP: Final = object()


def loads(data: bytes | bytearray | memoryview | str) -> Any:
    """The JSON value `data` holds (UTF-8 bytes, or text); `JSONDecodeError` for anything that is not one."""
    # On every request: no isinstance checks on the way through, only where an error already sends it.
    try:
        value = from_json(data, allow_inf_nan=False, cache_strings=False)  # pyright: ignore[reportArgumentType]: a memoryview lands below
    except ValueError as exc:
        if not str(exc).startswith("recursion limit exceeded"):
            raise JSONDecodeError("The text is not valid JSON") from None
        value = _TOO_DEEP  # read below, outside the handler: a refusal there keeps no error behind it
    except TypeError:
        if isinstance(data, memoryview):
            return loads(data.tobytes())
        if isinstance(data, str):  # a lone surrogate: the text has no UTF-8 form
            raise JSONDecodeError("The text is not valid UTF-8") from None
        raise
    if value is _TOO_DEEP:
        return _deep(data)
    try:
        b"" in data  # pyright: ignore[reportOperatorIssue, reportUnusedExpression]  # noqa: B015: a TypeError for text, before it is translated
    except TypeError:
        return _checked(value, data.encode())  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownArgumentType]
    zeroed: Any = data.translate(_DIGITS_AS_ZERO)  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]: a memoryview was made bytes above
    if not (_MAY_OVERFLOW[0] in zeroed or _MAY_OVERFLOW[1] in zeroed or _MAY_OVERFLOW[2] in zeroed):
        return value
    return _reread(data) if _number_may_overflow(data) else value  # pyright: ignore[reportArgumentType]


def _checked(value: Any, data: bytes) -> Any:
    """For text, what `loads` does for bytes: `value`, decoded from `data`; or, when `data` may hold a number past
    64 bits or past a float's range, `data` read again by the standard library's decoder with orjson's rules."""
    zeroed = data.translate(_DIGITS_AS_ZERO)
    if not (_MAY_OVERFLOW[0] in zeroed or _MAY_OVERFLOW[1] in zeroed or _MAY_OVERFLOW[2] in zeroed):
        return value
    return _reread(data) if _number_may_overflow(data) else value


def _number_may_overflow(data: bytes | bytearray) -> bool:
    """Whether a run of 19 digits or a 3-digit exponent found in `data` is in a number that may overflow, not in a
    string. The text is valid JSON (it was decoded), so such a number is always found; a string that holds `, 1e400`
    is found too, and then the text is read again for nothing. Runs only where the substrings are found, as the scan
    costs several times what finding them does (about a nanosecond a byte)."""
    return _IN_A_NUMBER.search(b"," + data.translate(_CLASSES)) is not None


def _deep(data: bytes | bytearray | memoryview | str) -> Any:
    """A text nested past what pydantic_core decodes (about 200 levels) but no deeper than `dumps` writes (255):
    read by the standard library's decoder with the same rules (no `NaN` or `Infinity`, integers past 64 bits as
    floats, a number too large for a float refused, strict UTF-8, no lone surrogate). The doors refuse text this
    deep before decoding it (`REQUEST_MAX_JSON_DEPTH` is at most 200): this reads back a value Bast wrote itself,
    a cached result or a broker message."""
    value = _reread(data)
    try:
        to_json(value)  # a lone surrogate, or deeper than `dumps` writes
    except (ValueError, PydanticSerializationError):
        pass
    else:
        return value
    raise JSONDecodeError("The text is not valid JSON")  # outside the handler: the error, which holds the text, is not kept


def _reread(data: bytes | bytearray | memoryview | str) -> Any:
    """`data` read by the standard library's decoder with orjson's rules: no `NaN` or `Infinity`, an integer past
    64 bits as a float, a number too large for a float refused, strict UTF-8, the last of a repeated key winning.
    Faster than walking the value pydantic_core decoded, and it reads the text: a number under a repeated key is
    still read. pydantic_core has already decoded `data` (or refused it only for
    its depth), so the rest of the text is valid JSON."""
    try:
        text = data if isinstance(data, str) else bytes(data).decode("utf-8")
        return json.loads(text, parse_constant=_no_constant, parse_int=_int, parse_float=_float)
    except (ValueError, RecursionError):
        pass
    raise JSONDecodeError("The text is not valid JSON")  # outside the handler: the error, which holds the text, is not kept


def _no_constant(name: str) -> Any:
    raise ValueError("NaN and Infinity are not JSON")


def _int(text: str) -> int | float:
    value = int(text)
    return value if _INT_MIN <= value <= _INT_MAX else _float(text)


def _float(text: str) -> float:
    value = float(text)
    if value in (_INFINITY, -_INFINITY):
        raise ValueError("A number in the text is too large")
    return value


def dumps(value: Any, *, sort_keys: bool = False) -> bytes:
    """`value` as compact UTF-8 JSON bytes; dict keys sorted at every level when `sort_keys`."""
    try:
        return to_json(_sorted(value) if sort_keys else value, inf_nan_mode="null")
    except (PydanticSerializationError, RecursionError) as exc:
        raise JSONEncodeError(f"Cannot write the value as JSON: {type(exc).__name__}") from None


def _sorted(value: Any) -> Any:
    if isinstance(value, dict):
        mapping = cast(dict[Any, Any], value)
        return {key: _sorted(mapping[key]) for key in sorted(mapping)}
    if isinstance(value, list | tuple):
        return [_sorted(item) for item in cast(list[Any], value)]
    return value


def canonical(value: Any, default: Callable[[Any], Any], *, non_str_keys: bool = False) -> Any:
    """`value` as plain JSON values, spelled as orjson spelled them: `None`, `bool`, `str`, `float` and `int` (within
    64 bits) as they are; an enum as its value; a `dict` (string keys), a `list` and a `tuple` (not a subclass of
    it) item by item; a `datetime`, `date` or `time` in ISO 8601 (`_iso`); a `UUID` as its text; a dataclass
    instance as a dict of the fields `__init__` takes whose names do not start with `_`; anything else (a `float`
    or `tuple` subclass included) as what `default` returns for it, made canonical in turn. Checked against
    orjson 3.13 on these and on every whole-second offset within two hours. Where it cannot match: keys orjson
    would have written twice (`1` and `"1"`) are refused.

    `JSONEncodeError` (a `TypeError`) for an integer past 64 bits, a key that is not a string (unless
    `non_str_keys`: then an int, float, bool, None, enum, date, time, datetime or UUID key is written as its JSON
    text, and keys that would then repeat are refused), or a value nested too deeply."""
    try:
        return _canonical(value, default, non_str_keys)
    except RecursionError:
        raise JSONEncodeError("Cannot write the value as JSON: nested too deeply") from None


def _canonical(value: Any, default: Callable[[Any], Any], non_str_keys: bool) -> Any:
    if isinstance(value, Enum):
        return _canonical(value.value, default, non_str_keys)
    if value is None or isinstance(value, bool) or type(value) is float:
        return value
    if isinstance(value, str):
        return str.__str__(value)
    if isinstance(value, int):
        if not _INT_MIN <= value <= _INT_MAX:
            raise JSONEncodeError("Cannot write an integer past 64 bits")
        return int(value)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in cast(dict[Any, Any], value).items():
            text = _key(key, non_str_keys)
            if text in out:
                raise JSONEncodeError("Two keys are written alike")
            out[text] = _canonical(item, default, non_str_keys)
        return out
    if isinstance(value, list) or type(value) is tuple:
        return [_canonical(item, default, non_str_keys) for item in cast(list[Any], value)]
    if isinstance(value, datetime | date | time):
        return _iso(value)
    if isinstance(value, UUID):
        return str(value)
    if "__dataclass_fields__" in type(value).__dict__:  # a dataclass; a plain subclass of one goes to `default`
        return {
            f.name: _canonical(getattr(value, f.name), default, non_str_keys)
            for f in dataclasses.fields(value)
            if f.init and not f.name.startswith("_")
        }
    return _canonical(default(value), default, non_str_keys)


def _key(key: Any, non_str_keys: bool) -> str:
    if isinstance(key, str):
        return str.__str__(key)
    if not non_str_keys:
        raise JSONEncodeError("A dict key must be a string")
    if isinstance(key, Enum):
        return _key(key.value, non_str_keys)
    if key is None or isinstance(key, bool | int | float):
        return dumps(_canonical(key, _refuse, non_str_keys)).decode()
    if isinstance(key, datetime | date | time):
        return _iso(key)
    if isinstance(key, UUID):
        return str(key)
    raise JSONEncodeError(f"Cannot write a dict key of type {type(key).__name__}")


def _iso(value: datetime | date | time) -> str:
    """ISO 8601 as orjson wrote it: an offset of whole minutes as `isoformat` writes it; an offset with seconds
    (old local mean times in the tz database) rounded to the nearest minute, half up, after dropping any fraction
    of a second downwards, as `+HH:MM` with the minutes not carried into the hours (`+00:60`). A `time` with a time zone is refused, as orjson refused it."""
    if not isinstance(value, datetime | time):
        return value.isoformat()
    offset = value.utcoffset()
    if isinstance(value, time) and value.tzinfo is not None:
        raise JSONEncodeError("Cannot write a time with a time zone")
    if offset is None or not (offset.seconds % 60 or offset.microseconds):
        return value.isoformat()
    seconds = offset.days * 86400 + offset.seconds  # a fraction of a second dropped downwards, as orjson did
    sign = "-" if offset < timedelta(0) else "+"
    total = abs(seconds)
    return f"{value.replace(tzinfo=None).isoformat()}{sign}{total // 3600:02}:{(total % 3600 + 30) // 60:02}"


def _refuse(value: Any) -> Any:
    raise JSONEncodeError(f"Cannot write a value of type {type(value).__name__}")
