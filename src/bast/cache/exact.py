"""Whether a typed result can be cached as its JSON: only when that JSON reads back identical to it.

A result's JSON is written for clients (hidden fields left out, secrets masked, names changed) and reading it runs
validation, written for untrusted input (defaults, aliases, validators): nothing makes one undo the other. So each
result is checked before it is stored (`ExactReader.refusal`), never guessed from the shape of its class:

- its JSON is read back by its declared type's own Pydantic schema with every default taken out, so a value the
  JSON does not hold can never be filled in (a default may depend on something that changes);
- `difference` compares the two, never by `==`: the same class at every position (asyncpg's own UUID class counts as
  `uuid.UUID`), and a closed list of types whose whole state it knows. Anything else is a difference, so a type nobody thought of is not cached, never cached wrong.

A hit is read by the same reader (`ExactReader.read`): the ordinary one may pick another member of a union.
"""

import dataclasses
import inspect
import ipaddress
import math
import struct
import types
import uuid
from collections.abc import Callable
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from enum import Enum
from functools import cache, cached_property
from pathlib import PosixPath, PurePosixPath, PureWindowsPath, WindowsPath
from typing import Any, Final, cast, get_args

from pydantic import BaseModel, ByteSize, RootModel, TypeAdapter, ValidationError
from pydantic import networks as pydantic_networks
from pydantic_core import SchemaValidator, TzInfo
from pydantic_core.core_schema import ErrorType


def _url_types() -> list[type]:
    """Pydantic's own URL classes (`AnyUrl`, `HttpUrl`, `PostgresDsn`, ...), not an app's subclass of one."""
    named = cast(dict[str, Any], vars(pydantic_networks))
    return [
        held
        for name, held in named.items()
        if name.endswith(("Url", "Dsn")) and isinstance(held, type) and held.__module__ == pydantic_networks.__name__
    ]


_POINTER: Final = struct.calcsize("P")
_FIXED_OFFSETS: Final = frozenset({timezone, TzInfo})
_EQUAL: Final[frozenset[type]] = frozenset(
    {
        type(None), bool, int, str, bytes, uuid.UUID, date, timedelta, ByteSize,
        ipaddress.IPv4Address, ipaddress.IPv6Address, ipaddress.IPv4Interface, ipaddress.IPv6Interface,
        ipaddress.IPv4Network, ipaddress.IPv6Network,
        *_url_types(),
    }
)  # fmt: skip
"""Types whose `==`, between two values of exactly that type, says they are the same value."""
_PATHS: Final = frozenset({PurePosixPath, PureWindowsPath, PosixPath, WindowsPath})
"""Compared as written: a Windows path's `==` ignores case."""


class _Differs(Exception):
    """Where two values differ: a class, a field and a reason, never a value nor a dict key."""


def difference(before: object, after: object) -> str | None:
    """None when `after` is identical to `before`, else where and why it is not (naming classes and fields only)."""
    try:
        _same(before, after, "the result")
    except _Differs as exc:
        return str(exc)
    return None


def _same(before: Any, after: Any, where: str) -> None:
    kind, read = type(cast(object, before)), type(cast(object, after))
    if kind is not read:
        if read is uuid.UUID and _is_driver_uuid(kind) and before.int == after.int:
            return
        raise _Differs(f"{where} holds a {kind.__name__}, which reads back from its JSON as a {read.__name__}")
    if kind in _EQUAL:
        same = before == after
    elif kind in _PATHS:
        same = str(before) == str(after)
    elif kind is list or kind is tuple or _is_named_tuple(kind):
        same = len(before) == len(after)
        if same:
            for one, other in zip(before, after, strict=True):
                _same(one, other, where)
    elif kind is dict:
        same = len(before) == len(after)
        if same:
            for (key, one), (other_key, other) in zip(before.items(), after.items(), strict=True):
                _same(key, other_key, where)
                _same(one, other, where)
    elif kind is float:
        same = before == after and math.copysign(1, before) == math.copysign(1, after)
    elif kind is Decimal:
        same = before.as_tuple() == after.as_tuple()
    elif kind is datetime or kind is time:
        same = _same_clock(before, after)
    elif isinstance(before, Enum):
        same = before is after
    elif kind is set or kind is frozenset:
        found = {item: item for item in after}
        same = len(before) == len(after) and all(item in found for item in before)
        if same:
            for item in before:
                _same(item, found[item], where)
    else:
        slots = _state_of(kind)
        if slots is None:
            raise _Differs(f"{where} holds a {kind.__name__}, which the cache cannot compare")
        _same_object(before, after, slots)
        return
    if not same:
        raise _Differs(f"{where} does not read back from its JSON as it was")


@cache
def _is_driver_uuid(kind: type[Any]) -> bool:
    """asyncpg's UUID, what every UUID column gives on PostgreSQL: `uuid.UUID` with another way to build it. Found by
    name, as the driver is optional."""
    return kind.__module__ == "asyncpg.pgproto.pgproto" and kind.__name__ == "UUID" and issubclass(kind, uuid.UUID)


def _same_clock(before: Any, after: Any) -> bool:
    """The same clock reading, both naive or both at the same fixed offset (a named zone is more than its offset)."""
    if before.replace(tzinfo=None) != after.replace(tzinfo=None) or before.fold != after.fold:
        return False
    if before.tzinfo is None or after.tzinfo is None:
        return before.tzinfo is after.tzinfo
    if type(before.tzinfo) not in _FIXED_OFFSETS or type(after.tzinfo) not in _FIXED_OFFSETS:
        return False
    return before.utcoffset() == after.utcoffset()


def _same_object(before: Any, after: Any, slots: tuple[tuple[str, Any], ...]) -> None:
    kind = cast(type[Any], type(before))
    name = kind.__name__
    if isinstance(before, BaseModel):
        if before.__pydantic_private__ or after.__pydantic_private__:
            raise _Differs(f"{name} has private attributes, which its JSON does not hold")
        _same(before.__pydantic_extra__, after.__pydantic_extra__, f"{name}'s extra fields")
    held, read = getattr(before, "__dict__", {}), getattr(after, "__dict__", {})
    for field in held.keys() | read.keys():
        if field == _MADE_AS:
            continue
        memo = _is_memo(kind, field)
        if not memo and field not in _declared(kind):  # its name may be a user's text
            raise _Differs(f"{name} holds an attribute it does not declare")
        if memo and field in held:  # worked out when first read, the dump included: worked out again here
            _same(held[field], getattr(after, field), f"{name}.{field}")
            continue
        if field not in held or field not in read:
            raise _Differs(f"{name}.{field} does not read back from its JSON as it was")
        _same(held[field], read[field], f"{name}.{field}")
    for field, member in slots:
        try:
            one, other = member.__get__(before), member.__get__(after)
        except AttributeError:  # never set, on one of them
            raise _Differs(f"{name}.{field} is not set") from None
        _same(one, other, f"{name}.{field}")


_MADE_AS: Final = "__orig_class__"
"""What `typing` notes on an instance made as `Box[int](1)`: the annotation it was made through, no part of its value."""


def _declared(kind: type[Any]) -> Any:
    """The names of a Pydantic model's or a dataclass's fields."""
    return kind.model_fields if issubclass(kind, BaseModel) else getattr(kind, "__dataclass_fields__", {})


@cache
def _is_memo(kind: type[Any], name: str) -> bool:
    """Whether the class declares `name` as a `cached_property`."""
    return isinstance(inspect.getattr_static(kind, name, None), cached_property)


@cache
def _is_named_tuple(kind: type[Any]) -> bool:
    """A NamedTuple with no state but its items."""
    return (
        hasattr(kind, "_fields")
        and issubclass(kind, tuple)
        and kind.__basicsize__ == tuple.__basicsize__
        and kind.__dictoffset__ == 0
    )


@cache
def _state_of(kind: type[Any]) -> tuple[tuple[str, Any], ...] | None:
    """The slots of a Pydantic model or a dataclass whose whole state is its `__dict__` and those slots; None for any
    other class. One built on another type (a dict, an exception) holds more than that, which shows in its size."""
    if kind.__itemsize__ != 0:
        return None
    if issubclass(kind, BaseModel):
        return () if kind.__basicsize__ == BaseModel.__basicsize__ else None
    if not hasattr(kind, "__dataclass_fields__"):
        return None
    slots = tuple(
        (name, member) for cls in kind.__mro__ for name, member in vars(cls).items() if type(member) is types.MemberDescriptorType
    )
    return slots if kind.__basicsize__ == object.__basicsize__ + _POINTER * len(slots) else None


# --- reading back ---------------------------------------------------------------------------------------------------


_NOT_SCHEMA: Final = frozenset({"cls", "metadata", "expected", "members", "serialization"})
"""Keys of a schema node (it has a `type`) that hold no schema to validate with. A mapping of fields has none, and may
have a field of any of these names."""


def _in_order(value: Any, read: Callable[[Any], Any]) -> Any:
    """A TypedDict's keys in the order the JSON has them, the order it was built in: Pydantic gives the declared one."""
    made = read(value)
    if type(value) is dict and made.keys() == value.keys():  # pyright: ignore[reportUnknownMemberType]
        return {key: made[key] for key in cast(dict[str, Any], value)}
    return made


def _without_defaults(node: Any) -> Any:
    """A Pydantic core schema with every default taken out (a missing value is refused, or stays missing) and each
    TypedDict's keys kept in order."""
    if type(node) is dict:
        held = cast(dict[str, Any], node)
        if held.get("type") == "default" and "schema" in held:
            return _without_defaults(held["schema"])
        skipped: frozenset[str] = _NOT_SCHEMA if isinstance(held.get("type"), str) else frozenset()
        kept = {key: value if key in skipped else _without_defaults(value) for key, value in held.items()}
        if held.get("type") != "typed-dict":
            return kept
        ref = {"ref": kept.pop("ref")} if "ref" in kept else {}
        return {"type": "function-wrap", "function": {"type": "no-info", "function": _in_order}, "schema": kept, **ref}
    if type(node) is list:
        return [_without_defaults(item) for item in cast(list[Any], node)]
    if type(node) is tuple:
        return tuple(_without_defaults(item) for item in cast(tuple[Any, ...], node))
    return node


def _validator(core_schema: Any) -> SchemaValidator:
    # Without the option, a nested class is read by the validator it was built with, defaults and all.
    return SchemaValidator(_without_defaults(core_schema), _use_prebuilt=False)


_REBUILDS: Final = frozenset({"model", "dataclass", "typed-dict", "named-tuple"})


def schema_of(adapter: TypeAdapter[Any]) -> Any:
    """The adapter's core schema, built now if a class put it off (`defer_build`)."""
    adapter.rebuild()
    return adapter.core_schema


def rebuilds(node: Any) -> bool:
    """Whether reading a core schema's JSON builds an object of a class, or runs a function (an app's validator, say):
    what may give another value than the one stored."""
    if type(node) is dict:
        held = cast(dict[str, Any], node)
        kind = held.get("type")
        if not isinstance(kind, str):  # a mapping of fields
            return any(rebuilds(value) for value in held.values())
        if kind in _REBUILDS or kind.startswith("function-"):
            return True
        return any(rebuilds(value) for key, value in held.items() if key not in _NOT_SCHEMA)
    if type(node) is list or type(node) is tuple:
        return any(rebuilds(item) for item in cast(list[Any], node))
    return False


class _CanaryInner(BaseModel):
    flag: bool = False


@dataclasses.dataclass
class _CanaryCard:
    flag: bool = False


class _Canary(BaseModel):
    inner: _CanaryInner
    card: _CanaryCard


@cache
def defaults_stay_out() -> bool:
    """Whether pydantic-core still builds a validator that leaves a nested class's defaults out: its option for that
    (`_use_prebuilt`) is not a promised one, so one that is refused, or accepted and ignored, is found here."""
    try:
        _validator(_Canary.__pydantic_core_schema__).validate_json(b'{"inner":{},"card":{}}')
    except ValidationError as exc:
        return exc.error_count() == 2  # each of them
    except Exception:  # noqa: BLE001  (the option refused: whatever pydantic-core raises)
        return False
    return False


class ExactReader:
    """Reads a typed result's stored JSON back (`read`), and says whether it may be stored (`refusal`). Built once per
    action. When no reader without defaults can be built, every result is refused."""

    __slots__ = ("_validator",)

    def __init__(self, adapter: TypeAdapter[Any]) -> None:
        self._validator: SchemaValidator | None = None
        if defaults_stay_out():
            try:
                self._validator = _validator(schema_of(adapter))
            except Exception:  # noqa: BLE001  (a schema pydantic-core cannot build so: nothing is stored)
                pass

    def read(self, payload: bytes) -> Any:
        if self._validator is None:
            raise RuntimeError("this result type cannot be read back exactly")
        return self._validator.validate_json(payload)

    def refusal(self, payload: bytes, value: object) -> str | None:
        """None when `payload` reads back identical to `value`, else why not: never a value nor a dict key."""
        if self._validator is None:
            return "its type cannot be read back without its defaults"
        try:
            return difference(value, self._validator.validate_json(payload))
        except ValidationError as exc:
            return _unreadable(value, exc)
        except Exception as exc:  # noqa: BLE001  (the app's own code, or a value nested too deep: answered, not stored)
            return f"comparing it raised {type(exc).__name__}"


_PYDANTIC_ERRORS: Final[frozenset[str]] = frozenset(get_args(ErrorType))


def _unreadable(value: Any, exc: ValidationError) -> str:
    """Where the JSON was refused, found by walking the result itself: Pydantic's message quotes values, and its
    location holds dict keys."""
    error = exc.errors(include_url=False, include_context=False, include_input=False)[0]
    at = value
    said = "the result"
    for step in error["loc"]:
        while isinstance(at, RootModel):  # its value is the JSON itself: no step names it
            at = cast(Any, at).root
        if isinstance(at, BaseModel) or (dataclasses.is_dataclass(at) and not isinstance(at, type)):
            said = type(at).__name__
            if step not in getattr(type(at), "model_fields", getattr(type(at), "__dataclass_fields__", ())):
                break  # an alias, or a union's member
            said = f"{said}.{step}"
            at = getattr(at, cast(str, step), None)
        elif _is_named_tuple(cast(type[Any], type(at))):
            row = cast(tuple[Any, ...], at)
            at = getattr(row, step, None) if isinstance(step, str) else row[step] if step < len(row) else None
        elif type(at) is list or type(at) is tuple or type(at) is dict:  # not a subclass: a defaultdict would gain an entry
            try:
                at = cast(Any, at)[step]
            except (LookupError, TypeError):
                break
        else:
            break
    if isinstance(at, BaseModel) and "." not in said:
        said = type(at).__name__
    kind = error["type"] if error["type"] in _PYDANTIC_ERRORS else "custom error"  # an app names its own as it likes
    return f"{said} cannot be read back from its JSON ({kind})"
