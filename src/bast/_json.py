"""Bast's one JSON codec: every module decodes and encodes JSON through `loads` and `dumps` here, so the library
underneath is named in this file only (tests/architecture/test_json_library.py).

The library is pydantic_core (`from_json`, `to_json`): Rust, maintained by Pydantic, and already what Bast's
models are validated and written with. It replaced orjson, which had four advisories with no fixed release
(ticket 17tnw2bu3tw). What clients see did not change (tests/test_json.py pins it), and the few places where
the two libraries differ are closed here:

- **Numbers past 64 bits.** An integer outside `[-2**63, 2**64 - 1]` is read as a float, and a number too
  large for a float (`1e400`, an integer of 309 digits) is refused, as before; pydantic_core alone keeps a
  large integer exact and reads `1e400` as infinity. The decoded value is walked for such numbers only when
  the text could hold one (a run of 19 digits, or an exponent of 3), a C-level scan of the text.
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
import re
from collections.abc import Callable
from datetime import date, datetime, time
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
_MAY_OVERFLOW_BYTES: Final = re.compile(rb"[0-9]{19}|[eE]\+?[0-9]{3}")
_MAY_OVERFLOW_TEXT: Final = re.compile(r"[0-9]{19}|[eE]\+?[0-9]{3}", re.ASCII)
_INFINITY: Final = float("inf")


def loads(data: bytes | bytearray | memoryview | str) -> Any:
    """The JSON value `data` holds (UTF-8 bytes, or text); `JSONDecodeError` for anything that is not one."""
    # On every request: no isinstance checks on the way through, only where an error already sends it.
    try:
        value = from_json(data, allow_inf_nan=False, cache_strings=False)  # pyright: ignore[reportArgumentType]: a memoryview lands below
    except ValueError:
        raise JSONDecodeError("The text is not valid JSON") from None
    except TypeError:
        if isinstance(data, memoryview):
            return loads(data.tobytes())
        if isinstance(data, str):  # a lone surrogate: the text has no UTF-8 form
            raise JSONDecodeError("The text is not valid UTF-8") from None
        raise
    may_overflow: re.Match[Any] | None
    try:
        may_overflow = _MAY_OVERFLOW_BYTES.search(data)  # pyright: ignore[reportArgumentType, reportCallIssue, reportUnknownVariableType]
    except TypeError:  # text
        may_overflow = _MAY_OVERFLOW_TEXT.search(data)  # pyright: ignore[reportArgumentType, reportCallIssue, reportUnknownVariableType]
    return value if may_overflow is None else _within_64_bits(value)


def _within_64_bits(value: Any) -> Any:
    """`value` with every integer past 64 bits made a float; `JSONDecodeError` for a number too large for one."""
    root = [value]
    stack: list[list[Any] | dict[str, Any]] = [root]
    while stack:
        container = stack.pop()
        items = container.items() if isinstance(container, dict) else enumerate(container)
        for key, item in list(items):  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
            if isinstance(item, dict | list):
                stack.append(cast("list[Any] | dict[str, Any]", item))
            elif isinstance(item, float):
                if item in (_INFINITY, -_INFINITY):
                    raise JSONDecodeError("A number in the text is too large")
            elif isinstance(item, int) and not isinstance(item, bool) and not _INT_MIN <= item <= _INT_MAX:
                try:
                    container[key] = float(item)  # pyright: ignore[reportArgumentType, reportCallIssue, reportUnknownVariableType]
                except OverflowError:
                    raise JSONDecodeError("A number in the text is too large") from None
    return root[0]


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
    64 bits) as they are; an enum as its value; a `dict` (string keys) and a `list` or `tuple` item by item; a
    `datetime`, `date` or `time` in ISO 8601 (`isoformat`); a `UUID` as its text; a dataclass instance as a dict of
    its fields; anything else as what `default` returns for it, made canonical in turn.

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
    if value is None or isinstance(value, bool | float):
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
    if isinstance(value, list | tuple):
        return [_canonical(item, default, non_str_keys) for item in cast(list[Any], value)]
    if isinstance(value, datetime | date | time):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _canonical(getattr(value, f.name), default, non_str_keys) for f in dataclasses.fields(value)}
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
        return key.isoformat()
    if isinstance(key, UUID):
        return str(key)
    raise JSONEncodeError(f"Cannot write a dict key of type {type(key).__name__}")


def _refuse(value: Any) -> Any:
    raise JSONEncodeError(f"Cannot write a value of type {type(value).__name__}")
