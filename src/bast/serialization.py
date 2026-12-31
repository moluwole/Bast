"""Turning action results into JSON: what every door sends back.

`to_jsonable` converts a result into plain JSON values (dict, list, str, int, float, bool, None):

- a `Model` through its output model (`Model.output_model()`), so only declared fields leave;
- a `Page` as `{"items": [...], "next_cursor": ...}`, and an `OffsetPage` as
  `{"items": [...], "total_count": ..., "page": ..., "page_size": ..., "has_next_page": ...}`;
- `Decimal` as a string (no float rounding), never with an exponent (`decimal_text`); a `BigInt` result as its
  base-10 string; `datetime` as ISO-8601 with its offset, UTC as `Z` (a naive datetime is taken to be UTC); `date`
  as ISO-8601;
- a pydantic `BaseModel` via `model_dump(mode="json")`, and a dataclass instance through
  `TypeAdapter(type(value))`; a record held in either dumps through its output model;
- dicts (string keys), lists and tuples recursively.

Anything else is a `TypeError`: a result the framework does not know how to show is a bug, never
something to guess at (`repr` could leak internals).

`_datetime` is the one place that decides how a datetime is written, on every door. A typed result (an action
declared to return a Pydantic model, a dataclass or a TypedDict) is rendered by its `JsonRenderer`: dumped once
in Python mode by the declared type, then turned into JSON values by these same rules (`json_values`), so a
naive datetime in it is UTC with `Z` too, and encoded by `encode`, as `dumps` encodes.

`to_python` is the same conversion for a page template (`bast.views`): the same fields leave (a model's output
model, so never a hidden field, also for a record held in a `BaseModel` or a dataclass), but `Decimal`,
`datetime` and `date` stay as they are, for a template to format.
"""

from collections.abc import Callable
from dataclasses import dataclass, is_dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from dis import get_instructions
import types
import typing
from typing import TYPE_CHECKING, Annotated, Any, Final, Literal, cast

from pydantic import BaseModel, TypeAdapter
from pydantic_core import PydanticSerializationError, SchemaSerializer, to_jsonable_python

from bast import _json
from bast._lazy import is_model_class, is_model_instance, offset_page_class, page_class

if TYPE_CHECKING:
    from bast.actions import ActionSpec
    from bast.models.base import Model
    from bast.models.query import OffsetPage, Page
    from bast.output_types import TypedPage


def to_jsonable(value: object) -> Any:
    """`value` as plain JSON values; `TypeError` for anything not listed in the module docstring."""
    if value is None or isinstance(value, bool | int | float | str):
        return value
    # Models and pages exist only once the model layer is loaded; the kernel never imports it.
    if is_model_instance(value):
        return type(value).output_model().model_validate(value).model_dump(mode="json")
    page_type = page_class()
    if page_type is not None and isinstance(value, page_type):
        page = cast("Page[Model]", value)
        return {"items": _models(page.items), "next_cursor": page.next_cursor}
    numbered = _offset_page(value)
    if numbered is not None:
        return {"items": _models(numbered.items), **_offset_fields(numbered)}
    if isinstance(value, Decimal):
        return decimal_text(value)
    if isinstance(value, datetime):
        return _datetime(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in cast(dict[object, object], value).items():
            if not isinstance(key, str):
                raise TypeError(f"Cannot serialize a dict key of type {type(key).__name__}")
            out[key] = to_jsonable(item)
        return out
    if isinstance(value, list | tuple):
        return [to_jsonable(item) for item in cast(list[object] | tuple[object, ...], value)]
    if _is_dataclass_instance(value):  # after the dict and list checks: they are the common nodes
        return _dataclass_adapter(type(value)).dump_python(value, mode="json")
    raise TypeError(f"Cannot serialize a value of type {type(value).__name__}")


def stored_jsonable(value: object) -> Any:
    """`value` as `to_jsonable` gives it, but a `Decimal` (also in a dict, list or tuple) as `str(value)`: the
    spelling of stored state built from JSON values (the cache's value form, the report cache key), which a
    door's spelling (`decimal_text`) must not change, nor merge (`Decimal("1E+3")` and `Decimal("1000")` keep
    their own)."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in cast(dict[object, object], value).items():
            if not isinstance(key, str):
                raise TypeError(f"Cannot serialize a dict key of type {type(key).__name__}")
            out[key] = stored_jsonable(item)
        return out
    if isinstance(value, list | tuple):
        return [stored_jsonable(item) for item in cast(list[object] | tuple[object, ...], value)]
    return to_jsonable(value)


DECIMAL_TEXT_MOST: Final = 1000
"""The most characters a `Decimal` may take written out (`decimal_text`, sign and point included): a longer one is
refused at every door, on the way in (a validation error) and on the way out (an internal error). Writing out a
client's exponent costs a character for each unit of it (`1E+999999999` is a gigabyte), so the length is computed
first (`decimal_text_length`), never by writing it."""


def decimal_text_length(value: Decimal) -> int:
    """How many characters `decimal_text` writes for `value`, from its digits and exponent alone (`as_tuple`), at
    the same cost for `1E+999999999` as for `1`. A value that is not finite is its `str`'s length."""
    sign, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int):
        return len(str(value))
    count = len(digits)
    if exponent >= 0:
        body = 1 if digits == (0,) else count + exponent  # a zero is written `0`, whatever its exponent
    elif count + exponent > 0:
        body = count + 1  # the point among the digits
    else:
        body = 2 - exponent  # `0.`, then a figure for each place
    return body + sign


def decimal_text(value: Decimal) -> str:
    """A `Decimal` as every door writes it, the one place that decides it: `format(value, "f")`, never an exponent
    (`Decimal("1E+3")` is `"1000"`), its scale and a `-0` kept as Python gives them. Not the spelling of stored
    state (`bast._json.canonical`: the cache keys, the audit entries), which stays `str`.

    A value longer than `DECIMAL_TEXT_MOST` written out is a `ResultMismatch` naming no value, before anything is
    written: a door refuses the result as any result that does not match its type.

    A `str` with no exponent is that text already (`str` writes an exponent only past six leading zeros or for a
    positive exponent): it is returned as it is, its length the guard. Only a value with an exponent is measured
    from its digits (`decimal_text_length`) and then written by `format`."""
    text = str(value)
    if "E" not in text and "e" not in text:
        if len(text) > DECIMAL_TEXT_MOST:
            raise ResultMismatch(f"The result holds a Decimal longer than {DECIMAL_TEXT_MOST} characters written out")
        return text
    if decimal_text_length(value) > DECIMAL_TEXT_MOST:
        raise ResultMismatch(f"The result holds a Decimal longer than {DECIMAL_TEXT_MOST} characters written out")
    return format(value, "f")


def to_python(value: object) -> Any:
    """`value` as `to_jsonable` gives it, except that `Decimal`, `datetime` and `date` values are kept (a model
    dumped in python mode): what a page's `run` hands its template. `TypeError` for anything `to_jsonable` refuses."""
    if value is None or isinstance(value, bool | int | float | str | Decimal | date):
        return value
    if is_model_instance(value):
        return type(value).output_model().model_validate(value).model_dump(mode="python")
    page_type = page_class()
    if page_type is not None and isinstance(value, page_type):
        page = cast("Page[Model]", value)
        if not page.items:
            return {"items": [], "next_cursor": page.next_cursor}
        model = _one_model(page.items)
        if model is None:
            items = [to_python(item) for item in page.items]
        else:
            adapter = model.output_list_adapter()
            items = adapter.dump_python(adapter.validate_python(page.items, from_attributes=True), mode="python")
        return {"items": items, "next_cursor": page.next_cursor}
    numbered = _offset_page(value)
    if numbered is not None:
        return {"items": _python_models(numbered.items), **_offset_fields(numbered)}
    if isinstance(value, BaseModel):
        if _may_hold_records(type(value)):
            return _held_records(value.model_dump(mode="python"))
        return value.model_dump(mode="python", fallback=_no_record)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in cast(dict[object, object], value).items():
            if not isinstance(key, str):
                raise TypeError(f"Cannot serialize a dict key of type {type(key).__name__}")
            out[key] = to_python(item)
        return out
    if isinstance(value, list | tuple):
        return [to_python(item) for item in cast(list[object] | tuple[object, ...], value)]
    if _is_dataclass_instance(value):
        adapter = _dataclass_adapter(type(value))
        if _may_hold_records(type(value)):
            return _held_records(adapter.dump_python(value, mode="python"))
        return adapter.dump_python(value, mode="python", fallback=_no_record)
    raise TypeError(f"Cannot serialize a value of type {type(value).__name__}")


def _may_hold_records(cls: type) -> bool:
    """`output_types.may_hold_records`: whether the dump of a `cls` instance must be walked for records."""
    from bast import output_types  # on use: the kernel takes no feature module at import

    return output_types.may_hold_records(cls)


# Each dataclass keeps its adapter in its own `__dict__`, built on first use: the class and its adapter
# go away together (a cache keyed by the class would keep the class alive through the adapter). A class
# that refuses the attribute gets a new adapter on each use.
_ADAPTER_ATTR: Final = "__bast_type_adapter__"


def _is_dataclass_instance(value: object) -> bool:
    return is_dataclass(value) and not isinstance(value, type)


def _dataclass_adapter(cls: type) -> "TypeAdapter[Any]":
    adapter = cls.__dict__.get(_ADAPTER_ATTR)  # this class's own, never a base dataclass's
    if adapter is None:
        adapter = TypeAdapter(cls)
        try:
            setattr(cls, _ADAPTER_ATTR, adapter)
        except (AttributeError, TypeError):  # a class that refuses new attributes: used uncached
            pass
    return cast("TypeAdapter[Any]", adapter)


def _held_records(value: Any) -> Any:
    """A python-mode dump with each record it holds (python mode keeps a record itself) replaced by
    `to_python(record)`, its output model's fields; every other value as it is."""
    if is_model_instance(value):
        return to_python(value)
    if isinstance(value, dict):
        return {key: _held_records(item) for key, item in cast(dict[Any, Any], value).items()}
    if isinstance(value, list):
        return [_held_records(item) for item in cast(list[Any], value)]
    if isinstance(value, tuple):
        return tuple(_held_records(item) for item in cast(tuple[Any, ...], value))
    if isinstance(value, set | frozenset):
        items = cast(set[Any] | frozenset[Any], value)
        if not any(_holds_a_record(item) for item in items):
            return items
        return [_held_records(item) for item in items]  # a record's fields are a dict, which no set can hold
    return value


def _no_record(value: Any) -> Any:
    """The backstop behind `output_types.may_hold_records`, run by Pydantic itself (a dump's `fallback`): called
    with each value of a type Pydantic does not know, met where a dump the declared type says holds no record
    infers the type (an `Any` the shortcut missed, an extra field, a serializer's output), it returns the value as
    it is, except a live record, which is refused (`TypeError`): a template never gets one, whose hidden fields it
    could read."""
    if is_model_instance(value):
        raise TypeError("A live record is left in a page template's values: refused (its hidden fields would show)")
    return value


def _holds_a_record(value: Any) -> bool:
    """Whether a python-mode dump `value` holds a record anywhere (`_held_records` would replace it)."""
    if is_model_instance(value):
        return True
    if isinstance(value, dict):
        return any(_holds_a_record(item) for item in cast(dict[Any, Any], value).values())
    if isinstance(value, list | tuple | set | frozenset):
        return any(_holds_a_record(item) for item in cast(list[Any], value))
    return False


def _one_model(items: "list[Model]") -> "type[Model] | None":
    """The model of every item, if they are all records of one model (a page from a query always
    is; a page built by hand may hold anything, and is then written item by item)."""
    first = items[0]
    if not is_model_instance(first):
        return None
    model = type(first)
    return model if all(type(item) is model for item in items) else None


def _models(items: "list[Model]") -> list[Any]:
    """A page's records as JSON values: one validation and one dump for the whole list (the same
    output as `to_jsonable` on each record)."""
    if not items:
        return []
    model = _one_model(items)
    if model is None:
        return [to_jsonable(item) for item in items]
    adapter = model.output_list_adapter()
    return adapter.dump_python(adapter.validate_python(items, from_attributes=True), mode="json")


def dumps(value: object) -> bytes:
    """`value` encoded as JSON bytes: the same bytes as `encode(to_jsonable(value))`.

    A record, or a page of records of one model, is written by its output model straight to JSON
    (no intermediate dicts, as `to_jsonable` builds); anything else goes through `to_jsonable`.
    """
    if is_model_instance(value):
        adapter = type(value).output_adapter()
        return adapter.dump_json(adapter.validate_python(value, from_attributes=True))
    page = _page_json(value)
    if page is not None:
        return page
    if isinstance(value, BaseModel):  # what `to_jsonable` gives one (a record and a page are not BaseModels)
        return encode(value.model_dump(mode="json"))
    return encode(to_jsonable(value))


def encode(values: Any) -> bytes:
    """Plain JSON values (what `to_jsonable` and `json_values` give) as JSON bytes: the one encoder of this module.
    An `int` beyond 64 bits is written as a number, as Pydantic's JSON writes it (`bast._json.dumps` writes it as
    its digits). It gets plain values only: a key that is not a string, bytes or a set would be written as
    pydantic_core writes them, where orjson refused them."""
    return _json.dumps(values)


# --- a Python-mode dump as JSON values -----------------------------------------------------------------


def json_values(value: Any) -> Any:
    """A Python-mode Pydantic dump as plain JSON values, by `to_jsonable`'s rules: a `datetime` through
    `_datetime` (a naive one taken as UTC, UTC written `Z`), a `date` in ISO 8601, a `Decimal` as `decimal_text`, a
    record through its output model (a Python-mode dump keeps a record itself), dicts, lists, tuples and sets
    recursively (a set as a list); anything else by pydantic-core's `to_jsonable_python` (an enum's value, a
    `UUID`, a `timedelta` in ISO 8601, `bytes` as UTF-8), which refuses a value it does not know
    (`PydanticSerializationError`). The dump's own containers are reused (a dump is always a fresh copy)."""
    kind = type(value)  # pyright: ignore[reportUnknownVariableType]  (no `cast`: a real call, on every node)
    if kind is str or kind is int or kind is float or kind is bool or value is None:
        return value
    if kind is dict:
        held = cast(dict[Any, Any], value)
        for key, item in held.items():
            plain = type(item)  # pyright: ignore[reportUnknownVariableType]
            if plain is str or plain is int or item is None or plain is bool or plain is float:
                continue
            held[key] = json_values(item)
        if all(type(key) is str for key in held):
            return held
        return {key if type(key) is str else _json_key(key): item for key, item in held.items()}
    if kind is list:
        items = cast(list[Any], value)
        for index, item in enumerate(items):
            plain = type(item)  # pyright: ignore[reportUnknownVariableType]
            if plain is str or plain is int or item is None or plain is bool or plain is float:
                continue
            items[index] = json_values(item)
        return items
    if isinstance(value, datetime):
        return _datetime(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return decimal_text(value)
    if is_model_instance(value):
        return to_jsonable(value)
    if isinstance(value, str | int | float):  # a `StrEnum` or `IntEnum` member: JSON writes its value as it is
        return value
    if isinstance(value, dict):
        return json_values(dict(cast(dict[Any, Any], value)))
    if isinstance(value, list | tuple | set | frozenset):
        return [json_values(item) for item in cast(list[Any], value)]
    return to_jsonable_python(value)


def _json_key(key: Any) -> str:
    """A dict key that is not a string, as JSON spells it: a `datetime` through `_datetime`, anything else as
    pydantic-core writes the key."""
    if isinstance(key, datetime):
        return _datetime(key)
    return cast(str, next(iter(to_jsonable_python({key: None}))))


_SERIALIZERS: Final = ("function-plain", "function-wrap", "format")
_JSON_ONLY: Final = ("json", "json-unless-none")
_SER_JSON_DEFAULTS: Final = {"ser_json_timedelta": "iso8601", "ser_json_temporal": "iso8601", "ser_json_bytes": "utf8", "ser_json_inf_nan": "null"}


def _is_bigint_serializer(serializer: dict[str, Any]) -> bool:
    """`BigInt`'s own JSON-mode serializer: a typed result keeps the `int` in Python mode, and a door writes it as a string."""
    from bast.types import bigint_text

    return serializer.get("function") is bigint_text


def is_record(schema: dict[str, Any]) -> bool:
    """Whether a core schema node is a record written by its own hook, with no serializer of the app's around it."""
    writer = cast(dict[str, Any], schema.get("serialization") or {})
    function = writer.get("function")
    return is_model_class(schema.get("cls")) and (not writer or getattr(function, "__module__", None) == "bast.models.base")


def json_only_serializer(core_schema: Any, *, extras_only: bool = False) -> str | None:
    """What, in the core schema of a declared type, Pydantic applies only in JSON mode, which a typed result does
    not (it is dumped in Python mode, then turned into JSON values by `json_values`): a `field_serializer`,
    `model_serializer`, `PlainSerializer` or `WrapSerializer` with `when_used="json"` or `"json-unless-none"`, or a
    `ser_json_*` setting other than the default in a model's, dataclass's or TypedDict's config. Named with the
    class it belongs to; None when there is none. The record hook (`Model.__get_pydantic_core_schema__`, a
    record's output model in JSON mode) is Bast's own: `json_values` writes a record the same way.

    So too a serializer of the app whose own code looks at `info.mode`: it is told "python" (`_looks_at_the_mode`), and one for a
    value that the class does not declare: Pydantic runs it on no extra value (`_unused_on_extras`).
    `extras_only`: that last one alone, for a result that Pydantic dumps in JSON mode."""
    seen: set[int] = set()
    pending: list[tuple[Any, str | None]] = [(core_schema, None)]
    while pending:
        node, owner = pending.pop()
        if isinstance(node, list):
            pending.extend((item, owner) for item in cast(list[Any], node))
            continue
        if not isinstance(node, dict):
            continue
        schema = cast(dict[str, Any], node)
        if id(schema) in seen:
            continue
        seen.add(id(schema))
        kind = schema.get("type")
        if is_record(schema):
            continue  # its output model, in either mode
        if kind == "union" and isinstance(schema.get("choices"), list):  # a member beside its `Tag` is a tuple
            pending.extend((cast(Any, choice)[0], owner) for choice in cast(list[Any], schema["choices"]) if isinstance(choice, tuple))
        if kind in ("model", "dataclass", "typed-dict") and isinstance(schema.get("cls"), type):
            owner = cast(type, schema["cls"]).__qualname__
            config = cast(dict[str, Any], schema.get("config") or {})
            if schema.get("extra_behavior", config.get("extra_fields_behavior")) == "allow":
                unused = _unused_on_extras(schema["cls"])
                if unused is not None:
                    return unused
            for key, default in _SER_JSON_DEFAULTS.items():
                if not extras_only and config.get(key, default) != default:
                    return f"{owner} sets {key}={config[key]!r}, which Pydantic applies in JSON mode only{_NOT_APPLIED}"
        serialization = schema.get("serialization")
        if isinstance(serialization, dict) and not extras_only:
            serializer = cast(dict[str, Any], serialization)
            if (
                serializer.get("type") in _SERIALIZERS
                and serializer.get("when_used", "json-unless-none" if serializer["type"] == "format" else "always") in _JSON_ONLY
                and not _is_bigint_serializer(serializer)
            ):
                where = owner or type_label_of(core_schema)
                return (
                    f"{where} has a serializer with when_used={serializer.get('when_used', 'json-unless-none')!r}, which Pydantic applies in "
                    f"JSON mode only{_NOT_APPLIED}"
                )
            if serializer.get("info_arg") and _looks_at_the_mode(serializer.get("function")):
                function = serializer["function"]
                named = getattr(function, "__qualname__", type(function).__qualname__)
                return (
                    f"{owner or type_label_of(core_schema)} has a serializer, {named}, that looks at the mode. "
                    "In a typed result it is never told that the answer is JSON, so what it does for JSON would not apply. Let it do the "
                    "same in every mode: to mask a value, mask it always"
                )
        for key, item in schema.items():
            if key in ("default", "metadata") and isinstance(kind, str):
                continue  # the app's own values, not schemas; `kind` is no string where the keys are field names
            if isinstance(item, dict | list):
                pending.append((cast(Any, item), owner))
    return None


_NOT_APPLIED: Final = (
    "; a typed result is dumped in Python mode, so it would not apply. Use when_used='always' (or 'unless-none'), or the default setting"
)


def _unused_on_extras(cls: type) -> str | None:
    """Why `cls`, a model or a `TypedDict` that takes extra values, is refused: its `field_serializer` is for every field (`"*"`) or
    for a name it does not declare, and Pydantic sends an extra value without it. None when it has no such serializer, or
    writes itself. (A dataclass's extra values are never sent.)"""
    from pydantic import BaseModel  # lazy, as below

    from bast.output_types import decorators_of, is_typeddict, serialized_fields

    if (is_dataclass(cast(Any, cls)) and not issubclass(cls, BaseModel)) or serialized_fields(cls) is None:
        return None
    decorators = decorators_of(cls)
    a_row: Any = cls if is_typeddict(cls) else None
    fields = cast(Any, cls).model_fields if a_row is None else a_row.__required_keys__ | a_row.__optional_keys__
    declared = {*fields, *decorators.computed_fields}
    for name, serializer in decorators.field_serializers.items():
        for field in serializer.info.fields:
            if field not in declared:
                a_star = field == "*"
                named = "every field ('*')" if a_star else repr(field)
                extras = "extra_items=..." if a_row is not None else "__pydantic_extra__: dict[str, ...]"
                around = " (its own setting, or that of the class around it)" if a_row is not None else ""
                return (
                    f"{cls.__qualname__} takes extra fields{around}, and its serializer {name} is for {named}. Pydantic does not run it "
                    f"on an extra field, which would be sent as it is. {'Name' if a_star else 'Declare the field, or name'} the declared "
                    f"fields in the serializer and give the extra ones a type that has a serializer ({extras})"
                    + ("; '*' also covers a field that a child class adds, so mask each of those" if a_star else "")
                )
    return None


def _looks_at_the_mode(function: Any) -> bool:
    """Whether the own code of the serializer `function` reads `mode` or `mode_is_json` of its `info`, the last argument that Pydantic
    gives it. False for Pydantic's own serializers, which write the same in both modes once `json_values` has run, and for a
    callable without Python code of its own (a built-in, a `partial`). A helper that `function` calls is not seen."""
    if not isinstance(function, types.FunctionType | types.MethodType):
        function = getattr(cast(Any, type(function)), "__call__", None)  # an object of a class that writes its own
    if isinstance(function, types.MethodType):
        function = function.__func__
    if not isinstance(function, types.FunctionType) or str(function.__globals__.get("__name__")).startswith("pydantic."):
        return False
    given = function.__code__.co_argcount - len(function.__defaults__ or ())
    info = function.__code__.co_varnames[max(given - 1, 0) : given]  # its name, in a tuple; empty for a function without one
    pending = [function.__code__]
    loaded: Any = None
    while pending:
        code = pending.pop()
        pending.extend(item for item in code.co_consts if isinstance(item, types.CodeType))  # a lambda or a generator in it
        for step in get_instructions(code):
            name: Any = step.argval
            if name in ("mode", "mode_is_json") and step.opname == "LOAD_ATTR" and loaded in info:
                return True
            if step.opname == "LOAD_ATTR":
                loaded = None  # `value.info` is not the argument `info`
            elif step.opname != "EXTENDED_ARG":
                loaded = cast(Any, name[-1] if isinstance(name, tuple) and name else name)  # one step can load two names from Python 3.13 on
    return False


def type_label_of(core_schema: Any) -> str:
    """The class a core schema is of, else its kind (for `json_only_serializer`'s message)."""
    schema = cast(dict[str, Any], core_schema) if isinstance(core_schema, dict) else {}
    cls = schema.get("cls")
    return cls.__qualname__ if isinstance(cls, type) else str(schema.get("type", "the type"))


# How a declared type's Python-mode dump becomes JSON values, compiled once per type (`_Converter`) into a plan
# of these nodes, then generated into Python source (`_generate_converter`): one function per object class, with
# its fields' conversions inlined.


@dataclass(frozen=True, slots=True)
class _Leaf:
    """A leaf position of a declared kind: `int` (a `bool` written as a number), `float` (an `int` or a `bool`
    written as a float), `bigint` (a `BigInt`: its base-10 string), `datetime`, `date`, `Decimal`, `record` (through
    its output model), `json` (a plain leaf `json_values` writes, see `is_plain_leaf`) or `any` (`json_values`,
    whole: a dump the type does not foretell)."""

    kind: str


@dataclass(frozen=True, slots=True)
class _List:
    """A `list[...]` (converted in place), each item by `item`."""

    item: "_ConvertNode"


@dataclass(frozen=True, slots=True)
class _AsList:
    """A `set`, `frozenset` or `tuple[..., ...]`, written as a list, each item by `item` (if any)."""

    item: "_ConvertNode | None"


@dataclass(frozen=True, slots=True)
class _DictValues:
    """A `dict[str, ...]` (converted in place), each value by `item`."""

    item: "_ConvertNode"


@dataclass(frozen=True, slots=True)
class _Fields:
    """An object class whose dump is a dict of its declared fields: `_Converter.objects[cls]`."""

    cls: type


@dataclass(frozen=True, slots=True)
class _Tuple:
    """A fixed `tuple[A, B, ...]` holding a `BigInt`, written as a list, each position by its node (if any)."""

    items: "tuple[_ConvertNode | None, ...]"


@dataclass(frozen=True, slots=True)
class _Union:
    """A union holding a `BigInt`: its value converted by the first member whose dump it can be, told apart by the
    dump's class (`int`: a `BigInt` member, so any `int` there is its string; `list`; `dict`, when one member alone
    dumps one; another sequence), anything else by `json_values`."""

    choices: "tuple[tuple[str, _ConvertNode], ...]"


type _ConvertNode = _Leaf | _List | _AsList | _DictValues | _Fields | _Tuple | _Union

_ANY: Final = _Leaf("any")


def is_plain_leaf(cls: type) -> bool:
    """Whether a value of `cls` is a leaf whose JSON Pydantic writes as `json_values` writes it, never holding a
    datetime (a `UUID`, an enum of plain values, a `timedelta`, `bytes`, a path...): `json` in the plan."""
    from enum import Enum
    from ipaddress import IPv4Address, IPv4Interface, IPv4Network, IPv6Address, IPv6Interface, IPv6Network
    from pathlib import PurePath
    from uuid import UUID

    from pydantic import AnyUrl, SecretBytes, SecretStr
    from pydantic_core import Url

    if issubclass(cls, Enum):
        return all(type(member.value) in (str, int, float, bool) for member in cls)
    plain = (UUID, timedelta, time, bytes, PurePath, SecretStr, SecretBytes, Url, AnyUrl, IPv4Address, IPv6Address,
             IPv4Interface, IPv6Interface, IPv4Network, IPv6Network)
    return issubclass(cls, plain) and not issubclass(cls, datetime)


class _Converter:
    """Compiles, from a declared type, how its Python-mode dump becomes JSON values: only the positions whose
    dump can hold something JSON does not write as it is (a `datetime`, a `date`, a `Decimal`, a record, a set, a
    `bool` at an `int`, an `int` at a `float`, a value of a type it does not know) are visited; a position of
    `str`, `bool` or `None` is skipped. A position whose dump the declared type cannot foretell (`Any`, an
    unresolved annotation, a custom serializer's output, `SerializeAsAny`, an extra field, a class that renames its
    keys) goes through `json_values` whole.

    With `verify`, only what can refuse a value is compiled: the positions `json_values` runs on whole (a
    `datetime`, a `date`, a `Decimal`, a number or a record is always written), for the check before the commit
    (`JsonRenderer.verify`)."""

    def __init__(self, verify: bool) -> None:
        self.verify = verify
        self.objects: dict[type, list[tuple[str, _ConvertNode]]] = {}
        self.loose: set[type] = set()
        """The object classes whose dump may hold more than their fields' types say (`output_types.dump_unforeseen`)."""
        self.open: set[type] = set()
        self.aliases: set[int] = set()  # the type aliases and named tuples being compiled, by id
        self.open_ended = False
        """Whether a position is written by `json_values` whole (see `any`)."""

    def converter(self, output_type: Any) -> Callable[[Any], Any] | None:
        """The compiled converter of a dump of `output_type` (not `None`), or None when it is JSON as it is."""
        from bast.output_types import typed_page  # on use: the kernel takes no feature module at import

        found = typed_page(output_type)
        root = self.compile(output_type) if found is None else self.page(found)
        return None if root is None else _generate_converter(root, self.objects, self.loose)

    def page(self, found: "TypedPage") -> _ConvertNode | None:
        """The node of a page of a result class: its fields, each row by its class. Only a whole return type is one
        (`typed_page`); a page inside another type is written by `json_values` whole."""
        from bast.output_types import page_fields

        held = page_fields(found)
        converts = [(field.name, node) for field in held if (node := self.compile(field.annotation)) is not None]
        self.objects[found.page] = converts
        return _Fields(found.page) if converts else None

    def leaf(self, kind: str) -> _Leaf | None:
        return None if self.verify else _Leaf(kind)

    def any(self) -> _Leaf:
        """A position written by `json_values` whole: its dump is not foretold by its type (so a datetime in it is
        not seen by the shape scan: see `JsonRenderer.fast`)."""
        self.open_ended = True
        return _ANY

    def compile(self, tp: Any) -> _ConvertNode | None:  # noqa: C901, PLR0911, PLR0912  (one branch per kind of annotation)
        from bast.output_types import bare, is_object_output, reshapes

        while typing.get_origin(tp) is Annotated:
            if any(reshapes(item) for item in tp.__metadata__):
                return self.any()
            if any(is_bigint_marker(item) for item in tp.__metadata__):  # its JSON-only serializer, applied here
                return self.leaf("bigint")
            tp = typing.get_args(tp)[0]
        if isinstance(tp, typing.TypeAliasType):
            if id(tp) in self.aliases:
                return self.any()  # a recursive alias: written whole where it meets itself
            self.aliases.add(id(tp))
            try:
                return self.compile(tp.__value__)
            finally:
                self.aliases.discard(id(tp))
        if tp is type(None) or tp is None or tp is str or tp is bool:
            return None
        if tp is int:  # Pydantic's JSON mode writes a `bool` at an `int` as a number; its Python mode keeps it
            return self.leaf("int")
        if tp is float:  # and an `int` or a `bool` at a `float` as a float
            return self.leaf("float")
        origin = typing.get_origin(tp)
        args = typing.get_args(tp)
        if origin is Literal:
            plain = all(item is None or type(item) in (str, int, bool) for item in args)
            return None if plain else self.any()
        if origin is typing.Union or origin is types.UnionType:
            converts = [self.compile(arg) for arg in args if arg is not type(None)]
            if all(convert is None for convert in converts):
                return None
            if len(converts) == 1:
                return converts[0]
            written_whole = self.any()  # Pydantic's JSON picks a member its own way (`int | BigInt`: a number)
            return written_whole if self.verify or not holds_bigint(tp) else _union(converts)
        if tp is datetime:
            return self.leaf("datetime")
        if tp is date:
            return self.leaf("date")
        if tp is Decimal:
            return self.leaf("Decimal")
        if is_model_class(tp):
            return self.leaf("record")
        if _is_named_tuple(tp):  # written as the fixed tuple of its fields
            fields = _named_tuple_fields(tp)
            if fields is None or id(tp) in self.aliases:  # unresolved, or meeting itself: written whole
                return self.any()
            self.aliases.add(id(tp))
            try:
                return self.compile(tuple[fields])  # pyright: ignore[reportInvalidTypeArguments]
            finally:
                self.aliases.discard(id(tp))
        if isinstance(tp, type) and is_plain_leaf(tp):
            return self.leaf("json")
        if isinstance(tp, type) and is_object_output(tp):
            return self.object(tp)
        if origin is list and len(args) == 1:
            item = self.compile(args[0])
            return None if item is None else _List(item)
        if origin is tuple and args and args[-1] is not Ellipsis and args != ((),):
            written_whole = self.any()
            if self.verify or not holds_bigint(tp):
                return written_whole
            return _Tuple(tuple(self.compile(arg) for arg in args))
        if origin in (set, frozenset) or (origin is tuple and len(args) == 2 and args[1] is Ellipsis):
            item = self.compile(args[0])
            return None if item is None and self.verify else _AsList(item)
        if origin is dict and len(args) == 2 and bare(args[0]) is str:
            value = self.compile(args[1])
            return None if value is None else _DictValues(value)
        return self.any()

    def object(self, cls: type) -> _ConvertNode | None:
        from bast.output_types import dump_unforeseen

        if cls in self.open:  # a class that holds itself: its converter is being compiled
            return _Fields(cls)
        if cls in self.objects:
            return _Fields(cls) if self.objects[cls] or cls in self.loose else None
        loose = dump_unforeseen(cls)
        fields = None if loose and self.verify else _dump_fields(cls)
        if fields is None:
            return self.any()
        if loose:  # its other keys are written whole: see `_generate_converter`
            self.any()
            self.loose.add(cls)
        self.objects[cls] = []
        self.open.add(cls)
        try:
            converts = [(key, convert) for key, annotation in fields if (convert := self.compile(annotation)) is not None]
        finally:
            self.open.discard(cls)
        self.objects[cls] = converts
        return _Fields(cls) if converts or loose else None


def _union(members: "list[_ConvertNode | None]") -> _Union:
    """The `_Union` of a union's members' nodes (see `_Union`): a `BigInt` member first, so an `int` is its string."""
    kinds: list[tuple[str, _ConvertNode]] = []
    for node in members:
        match node:
            case _Leaf("bigint"):
                kinds.insert(0, ("int", node))
            case _List():
                kinds.append(("list", node))
            case _Fields() | _DictValues():
                kinds.append(("dict", node))
            case _AsList() | _Tuple():
                kinds.append(("sequence", node))
            case _:
                pass  # a leaf `json_values` writes as its member's would (a datetime, a Decimal, a record...)
    dicts = [item for item in kinds if item[0] == "dict"]
    if len(dicts) > 1:  # two members dump a dict: which one this is cannot be told, so `json_values` writes it
        kinds = [item for item in kinds if item[0] != "dict"]
    seen: set[str] = set()
    choices = [item for item in kinds if not (item[0] in seen or seen.add(item[0]))]
    return _Union(tuple(choices))


_INLINE: Final = {"date": ("_DATE", "_date"), "Decimal": ("_DECIMAL", "_decimal_text")}


def _generate_converter(
    root: _ConvertNode, objects: dict[type, list[tuple[str, _ConvertNode]]], loose: set[type]
) -> Callable[[Any], Any]:
    """The plan as Python source, compiled once: one function per object class (its fields' conversions inlined,
    `if x.__class__ is Decimal: d["price"] = _decimal_text(x)`) and per container, and one for the root. Each takes
    `p`, the datetimes met so far (container, key, value, flat): the root writes them all at once (`_datetimes`), as
    `_datetime` writes each."""
    namespace: dict[str, Any] = {
        "_json_values": json_values, "_record": to_jsonable, "_datetime": _datetime, "_date": date.isoformat,
        "_DATETIME": datetime, "_DATE": date, "_DECIMAL": Decimal, "_bool": bool, "_int": int, "_float": float,
        "_list": list, "_dict": dict, "_sequences": (list, tuple, set, frozenset), "_enumerate": enumerate,
        "_datetimes": _datetimes, "_zip": zip, "_decimal_text": decimal_text, "_str": str,
    }
    lines: list[str] = []
    names: dict[type, str] = {cls: f"_object{index}" for index, cls in enumerate(objects)}
    containers: list[str] = []

    def call(node: _ConvertNode, var: str) -> str:
        """A call that converts the non-`None` value `var` of `node` and returns it."""
        name = function(node)
        return f"{name}({var}, p)" if name.startswith(("_object", "_container")) else f"{name}({var})"

    def function(node: _ConvertNode) -> str:
        """The name of a function that converts a non-`None` value of `node` and returns it (taking `p` too when
        it is generated here)."""
        match node:
            case _Fields(cls):
                return names[cls]
            case _Leaf("int"):
                return "_int_value"
            case _Leaf("float"):
                return "_float_value"
            case _Leaf("datetime"):
                return "_datetime_value"
            case _Leaf("date"):
                return "_date_value"
            case _Leaf("Decimal"):
                return "_decimal_value"
            case _Leaf("bigint"):
                return "_bigint_value"
            case _Leaf("record"):
                return "_record"
            case _Leaf():
                return "_json_values"
            case _Tuple(items):
                name = f"_container{len(containers)}"
                containers.append(name)
                body = [f"def {name}(v, p):",
                        f"    if not isinstance(v, _sequences) or len(v) != {len(items)}: return _json_values(v)",
                        "    v = _list(v)"]
                for index, item in enumerate(items):
                    if item is not None:
                        body += assign(item, f"v[{index}]", f"v[{index}]", 1, ("v", str(index)))
                body.append("    return v")  # a position with no node holds JSON as it is
                lines.extend(body)
                return name
            case _Union(choices):
                name = f"_container{len(containers)}"
                containers.append(name)
                tests = {
                    "int": "v.__class__ is not _bool and isinstance(v, _int)",
                    "list": "v.__class__ is _list",
                    "dict": "v.__class__ is _dict",
                    "sequence": "isinstance(v, _sequences)",
                }
                body = [f"def {name}(v, p):"]
                for kind, node in choices:
                    if kind in tests:
                        body.append(f"    if {tests[kind]}: return {call(node, 'v')}")
                body.append("    return _json_values(v)")
                lines.extend(body)
                return name
            case _List(item):
                name = f"_container{len(containers)}"
                containers.append(name)
                body = [f"def {name}(v, p):", "    if v.__class__ is not _list: return _json_values(v)",
                        "    for _i, _e in _enumerate(v):"]
                body += assign(item, "_e", "v[_i]", 2, ("v", "_i"))
                body.append("    return v")
                lines.extend(body)
                return name
            case _DictValues(item):
                name = f"_container{len(containers)}"
                containers.append(name)
                body = [f"def {name}(v, p):", "    if v.__class__ is not _dict: return _json_values(v)",
                        "    for _k, _e in v.items():"]
                body += assign(item, "_e", "v[_k]", 2, ("v", "_k"))
                body.append("    return v")
                lines.extend(body)
                return name
            case _AsList(item):
                name = f"_container{len(containers)}"
                containers.append(name)
                body = [f"def {name}(v, p):", "    if not isinstance(v, _sequences): return _json_values(v)"]
                if item is None:
                    body.append("    return _list(v)")
                else:
                    body.append(f"    return [None if _e is None else {call(item, '_e')} for _e in v]")
                lines.extend(body)
                return name

    def assign(node: _ConvertNode, var: str, target: str, indent: int, where: tuple[str, str]) -> list[str]:
        """Statements that convert `var` (any value, `None` included) of `node` into `target`, which is
        `where` (container, key): a datetime is kept in `p`, written by the root."""
        pad = "    " * indent
        match node:
            case _Leaf("datetime"):
                container, key = where
                return [f"{pad}if {var}.__class__ is _DATETIME: p += ({container}, {key}, {var})",
                        f"{pad}elif {var} is not None: {target} = _datetime_value({var})"]
            case _Leaf("int"):
                return [f"{pad}if {var}.__class__ is _bool: {target} = _int({var})"]
            case _Leaf("bigint"):
                from bast.types import BIGINT_MAX, BIGINT_MIN  # on use: the kernel takes no feature module at import

                return [f"{pad}if {var}.__class__ is _int and {BIGINT_MIN} <= {var} <= {BIGINT_MAX}: {target} = _str({var})",
                        f"{pad}elif {var} is not None: {target} = _bigint_value({var})"]
            case _Leaf("float"):
                return [f"{pad}if {var}.__class__ is _int or {var}.__class__ is _bool: {target} = _float({var})"]
            case _Leaf(kind) if kind in _INLINE:
                cls, convert = _INLINE[kind]
                return [f"{pad}if {var}.__class__ is {cls}: {target} = {convert}({var})",
                        f"{pad}elif {var} is not None: {target} = _json_values({var})"]
            case _:
                return [f"{pad}if {var} is not None: {target} = {call(node, var)}"]

    for cls, fields in objects.items():
        body = [f"def {names[cls]}(d, p):", "    if d.__class__ is not _dict: return _json_values(d)"]
        for key, node in fields:
            body.append(f"    x = d.get({key!r})")
            body += assign(node, "x", f"d[{key!r}]", 1, ("d", repr(key)))
        # What a serializer or a child wrote, and extra fields: whole, as `json_values` writes (JSON values stay as they are).
        body.append("    return _json_values(d)" if cls in loose else "    return d")
        lines.extend(body)
    lines += [
        "def _root(v):",
        "    p = []",
        f"    v = {call(root, 'v')}",
        "    if p:",
        "        for _c, _k, _s in _zip(p[0::3], p[1::3], _datetimes(p[2::3])): _c[_k] = _s",
        "    return v",
    ]
    namespace.update(
        _int_value=_int_value, _float_value=_float_value, _datetime_value=_datetime_value, _date_value=_date_value,
        _decimal_value=_decimal_value, _bigint_value=_bigint_value,
    )
    exec(compile("\n".join(lines), "<bast.serialization converter>", "exec"), namespace)  # noqa: S102  (source built here from the declared type only)
    return cast(Callable[[Any], Any], namespace["_root"])


def _dump_fields(cls: type) -> list[tuple[str, Any]] | None:
    """The (key, annotation) of each field the Python-mode dump of the object class `cls` holds as its type says, or None
    when the declared fields cannot foretell any: a `model_serializer` of the app's own, keys renamed by an alias (a
    dataclass or TypedDict), or annotations that cannot be resolved. A field that a `field_serializer` writes is not here;
    its key, and any other the dump may hold, is written as it is (`output_types.dump_unforeseen`)."""
    from bast.output_types import object_fields, reshapes, serialized_fields

    written = serialized_fields(cls)
    if written is None:
        return None
    config = cast(dict[str, Any], getattr(cls, "model_config", None) or getattr(cls, "__pydantic_config__", None) or {})
    by_alias = config.get("serialize_by_alias") is True
    if not issubclass(cls, BaseModel) and (by_alias or config.get("alias_generator") is not None):
        return None
    found = object_fields(cls)
    if found is None:
        return None
    fields: list[tuple[str, Any]] = []
    for item in found:
        if item.excluded or item.name in written or "*" in written:
            continue
        info = item.info
        alias = None if info is None else (getattr(info, "serialization_alias", None) or getattr(info, "alias", None))
        if not issubclass(cls, BaseModel) and alias not in (None, item.name):
            return None
        key = (alias or item.name) if by_alias else item.name
        metadata = cast(list[Any], getattr(info, "metadata", None) or [])
        annotation = item.annotation
        if any(reshapes(entry) for entry in metadata):
            annotation = Any
        elif any(is_bigint_marker(entry) for entry in metadata):  # Pydantic moved a field's own `BigInt` marker here
            annotation = Annotated[annotation, next(entry for entry in metadata if is_bigint_marker(entry))]
        fields.append((key, annotation))
    return fields


def _int_value(value: Any) -> Any:
    return int(value) if type(value) is bool else value


def _float_value(value: Any) -> Any:
    return float(value) if type(value) is int or type(value) is bool else value


def _decimal_value(value: Any) -> Any:
    return decimal_text(value) if isinstance(value, Decimal) else json_values(value)


def _bigint_value(value: Any) -> Any:
    """A `BigInt` position's value: an `int` as its base-10 string, refused (`ResultMismatch`, naming no value)
    outside 64 bits, as GraphQL's `BigInt` refuses it; anything else by `json_values`."""
    from bast.types import BIGINT_MAX, BIGINT_MIN  # on use: the kernel takes no feature module at import

    if isinstance(value, int):
        number = int(value)
        if not BIGINT_MIN <= number <= BIGINT_MAX:
            raise ResultMismatch("The result holds a BigInt that does not fit 64 bits, as a signed integer")
        return str(number)
    return json_values(value)


def is_bigint_marker(metadata: Any) -> bool:
    """Whether an `Annotated` item is `BigInt`'s (`bast.types.BigIntSpec`)."""
    from bast.types import BigIntSpec  # on use: the kernel takes no feature module at import

    return isinstance(metadata, BigIntSpec)


def _is_named_tuple(tp: Any) -> bool:
    return isinstance(tp, type) and hasattr(tp, "_fields") and issubclass(tp, tuple)


def _named_tuple_fields(tp: Any) -> tuple[Any, ...] | None:
    """The annotations of a named tuple's fields, in order (`Any` for one not annotated: `collections.namedtuple`);
    None when they cannot be resolved (a name imported only for type checking): the tuple is then written whole,
    as any unresolved annotation is."""
    try:
        hints = typing.get_type_hints(tp, include_extras=True)
    except Exception:  # noqa: BLE001  (a NameError, or whatever evaluating an annotation raises)
        return None
    names: tuple[str, ...] = tp._fields
    return tuple(hints.get(name, Any) for name in names)


def holds_bigint(tp: Any) -> bool:
    """Whether an annotation holds a `BigInt` anywhere outside an object class (at its root, in a `list`, a `dict`,
    a union or a named tuple): its result is then rendered by a `JsonRenderer`, so a door writes the base-10
    string."""
    pending: list[Any] = [tp]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if typing.get_origin(current) is Annotated:
            if any(is_bigint_marker(item) for item in current.__metadata__):
                return True
            pending.append(typing.get_args(current)[0])
            continue
        if isinstance(current, typing.TypeAliasType):
            pending.append(current.__value__)
            continue
        if _is_named_tuple(current):
            pending.extend(_named_tuple_fields(current) or ())
            continue
        pending.extend(typing.get_args(current))
    return False


def _datetime_value(value: Any) -> Any:
    return _datetime(value) if isinstance(value, datetime) else json_values(value)


def _date_value(value: Any) -> Any:
    return value.isoformat() if isinstance(value, date) and not isinstance(value, datetime) else json_values(value)


class ResultMismatch(TypeError):
    """An action's result does not match its declared return type. Its message names types only, never a
    value: the doors log it as an internal error."""


def result_mismatch(output_type: Any, value: object) -> ResultMismatch:
    """The `ResultMismatch` for `value`, which Pydantic refused to dump as `output_type`. The message is built
    from the declared type and the type of the value found where it fails (`output_types.locate_mismatch`),
    never from Pydantic's own message, which quotes the value."""
    from bast.output_types import locate_mismatch  # on use: the kernel takes no feature module at import

    return cast(ResultMismatch, locate_mismatch(output_type, value))


def not_utf8(output_type: Any) -> ResultMismatch:
    """The `ResultMismatch` for a `bytes` value that is not UTF-8, which JSON cannot spell: it names the declared
    type only, never the bytes (a `UnicodeDecodeError` names the bad byte and holds the whole value)."""
    from bast.output_types import type_label  # on use: the kernel takes no feature module at import

    return ResultMismatch(
        f"The result cannot be written as JSON: a bytes value in it is not UTF-8 (declared {type_label(output_type)})"
    )


class JsonRenderer:
    """An action result as the JSON of its declared return type, and the one check that the result matches that
    type, made on every door (REST, MCP and the WebSocket render with it; the pipeline runs `verify` for GraphQL
    and calls from code, see `declared_check`).

    The result is dumped once, by `TypeAdapter(output_type).dump_python(value, mode="python",
    warnings="error")`, so only the declared fields leave (a TypedDict key the class does not declare is
    dropped, a missing `NotRequired` key stays missing), and a leaf of the wrong type or a dict where a Pydantic
    model or a dataclass is declared is refused. `output_types.shape_check` then refuses what Pydantic's
    serializer lets through: `None` at a position that is not optional, a TypedDict missing a required key, a
    non-list at `list[...]` and a non-instance at a record. The dump is turned into JSON values by `to_jsonable`'s
    rules (`json_values`, compiled per type by `_Converter`): a `datetime` through `_datetime`, so a naive one is
    UTC and written `Z` as in a plain result, a record through its output model. A refused value raises a
    `ResultMismatch` naming types only. An instance of a subclass dumps the declared fields only; where the result
    holds a serializer that only its type knows, such an instance is refused (`masked_results.guarded_schema`).

    A serializer Pydantic applies only in JSON mode (`when_used="json"`, a `ser_json_*` setting) would not apply
    to that dump: a declared type holding one is a `ConfigurationError` (`json_only_serializer`). Build one per
    action (see `renderer_of`), not per call."""

    __slots__ = ("adapter", "check", "convert", "fast", "guarded", "output_type", "page", "scan", "serializer", "verified")

    def __init__(self, output_type: Any) -> None:
        from bast.errors import ConfigurationError
        from bast.masked_results import app_serializer  # on use: the kernel takes no feature module at import
        from bast.output_types import shape_check, typed_page  # on use: the kernel takes no feature module at import

        self.output_type: Any = output_type
        self.adapter: TypeAdapter[Any] = TypeAdapter(output_type)
        page = typed_page(output_type)
        self.page = None if page is None else page.page
        if not self.adapter.pydantic_complete:  # a page, or a class with `defer_build`: it has no schema to check yet
            self.adapter.rebuild(raise_errors=page is not None)  # a page's names the annotation: else every call would fail
        self.serializer = self.adapter.serializer
        refused = json_only_serializer(self.adapter.core_schema)
        if refused is not None:
            raise ConfigurationError(refused)
        self.check = shape_check(output_type)
        self.guarded = app_serializer(output_type)
        """Whether the result holds a serializer that only its type knows, and so is written by `writer`."""
        if self.guarded:
            self.serializer = self.writer(to_jsonable)
        converter = _Converter(verify=False)
        self.convert = converter.converter(output_type)
        self.verified = _Converter(verify=True).converter(output_type)
        self.fast = not converter.open_ended and not self.guarded
        """Whether a result may be written by Pydantic's JSON dump: every position the type foretells, so the shape
        scan sees every datetime (see `__call__`), and nothing in it is written by its instance (`writer`)."""
        self.scan = None if self.check is None or not self.fast else self.check.scan

    def __call__(self, value: object) -> bytes:
        """The JSON bytes of `value`, checked. Pydantic's JSON dump and `_datetime` write every value alike but a
        naive datetime (`Z` here, none there; JSON-only serializers are refused at start): a result the shape scan
        passes (it matches, and holds no naive datetime) is written by `dump_json`, in one pass; any other, or a
        type whose datetimes the scan cannot all see, by the Python-mode path (`slow`). One body: the pipeline's
        hottest typed call."""
        if self.fast:
            scan = self.scan
            if scan is not None:
                try:
                    scan(value)
                except Exception:  # noqa: BLE001  (refused, a naive datetime, a value holding itself: the other path says which)
                    return self.slow(value)
            try:
                return self.serializer.to_json(value, warnings="error")
            except PydanticSerializationError:
                pass  # a mismatch the scan does not see, or a value no writer can encode: the slow path says which
        return self.slow(value)

    def writer(self, write: Callable[[Any], Any]) -> SchemaSerializer:
        """What writes a result that holds a serializer only its type knows: Pydantic's serializer, with a check of each
        class, and what a serializer returns written by `write` (`masked_results.guarded_schema`)."""
        from bast.masked_results import guarded_schema  # on use: the kernel takes no feature module at import

        # `_use_prebuilt`: a class's own prebuilt serializer knows nothing of the changed schema.
        return SchemaSerializer(guarded_schema(self.adapter.core_schema, write), None, _use_prebuilt=False)

    def takes_fast_path(self, value: object) -> bool:
        """Whether `__call__` writes `value` by Pydantic's JSON dump (for tests and benchmarks)."""
        if not self.fast:
            return False
        if self.scan is not None:
            try:
                self.scan(value)
            except Exception:  # noqa: BLE001
                return False
        return True

    def slow(self, value: object) -> bytes:
        """The Python-mode path: `values`, encoded."""
        return encode(self.values(value))

    def dump(
        self, value: object, fallback: Callable[[Any], Any] | None = None, serializer: SchemaSerializer | None = None
    ) -> Any:
        """`value` dumped in Python mode by the declared type, checked (`ResultMismatch`); `fallback` is called with
        each value Pydantic does not know, and `serializer` writes in place of the renderer's own (see
        `TemplateRenderer`)."""
        try:
            if self.guarded:
                dumped = (serializer or self.serializer).to_python(value, mode="python", warnings="error", fallback=fallback)
            else:
                dumped = self.adapter.dump_python(value, mode="python", warnings="error", fallback=fallback)
        except PydanticSerializationError as exc:
            raise self.refused(exc, value) from None
        except AttributeError:
            if self.page is None or isinstance(value, self.page):
                raise  # the app's own (a computed field)
            raise result_mismatch(self.output_type, value) from None  # the other kind of page: a field it lacks
        if self.check is not None:
            self.check(value)
        return dumped

    def refused(self, error: PydanticSerializationError, value: object) -> ResultMismatch:
        """Why Pydantic refused `value`: an object of another class (`masked_results.guarded_schema`), or a value of another type."""
        cause = error.__cause__
        return cause if isinstance(cause, ResultMismatch) else result_mismatch(self.output_type, value)

    def values(self, value: object) -> Any:
        """`value` as the JSON values of the declared type, checked."""
        dumped = self.dump(value)
        if self.convert is None or dumped is None:
            return dumped
        try:
            return self.convert(dumped)
        except PydanticSerializationError as exc:
            raise self.refused(exc, value) from None
        except UnicodeDecodeError:  # (its message names the byte, and it holds the value)
            raise not_utf8(self.output_type) from None

    def verify(self, value: object) -> None:
        """The check alone, for a door that does not render with this (GraphQL, calls from code): the dump, the
        shape check, and the part of the conversion that can refuse a value (`_Converter` with `verify`)."""
        dumped = self.dump(value)
        if self.verified is not None and dumped is not None:
            try:
                self.verified(dumped)
            except PydanticSerializationError as exc:
                raise self.refused(exc, value) from None
            except UnicodeDecodeError:
                raise not_utf8(self.output_type) from None

    def __repr__(self) -> str:
        return f"JsonRenderer({self.output_type!r})"


class JsonValues:
    """`JsonRenderer.values` as a renderer: the JSON values REST sends, checked (`bast.testing`'s calls from code
    render with it, so `data` is the same on every door)."""

    __slots__ = ("json",)

    def __init__(self, json: JsonRenderer) -> None:
        self.json = json

    def __call__(self, value: object) -> Any:
        return self.json.values(value)


class TemplateRenderer:
    """A typed result as a page template sees it: dumped once in Python mode by the declared type and checked, as
    `JsonRenderer` checks it (only the declared fields, `Decimal`, `datetime` and `date` kept), each record it
    holds as its output model's fields (`to_python`), never the live record. Built once per action
    (`template_renderer_of`)."""

    __slots__ = ("json", "serializer", "walk")

    def __init__(self, json: JsonRenderer) -> None:
        from bast import output_types

        self.json = json
        self.serializer = json.writer(to_python) if json.guarded else None
        self.walk = output_types.annotation_may_hold_records(json.output_type)  # else the dump holds no record: not walked

    def __call__(self, value: object) -> Any:
        if self.walk:
            return _held_records(self.json.dump(value, serializer=self.serializer))
        return self.json.dump(value, fallback=_no_record, serializer=self.serializer)

    def __repr__(self) -> str:
        return f"TemplateRenderer({self.json.output_type!r})"


def renderer_for(output_type: Any) -> Callable[[object], bytes]:
    """How a door that sends JSON renders an action declared to return `output_type`: a `JsonRenderer` when
    the annotation mentions an object output class (a Pydantic model, a dataclass or a TypedDict; see
    `bast.output_types`), is a page of one (`typed_page`), holds a `BigInt` (`holds_bigint`: its base-10 string comes from its
    declared type) or holds a serializer of the app's own (`app_serializer`), else `dumps` itself, so every other result is
    sent as it always was. A new `JsonRenderer` is built on each call: call it once per action. `ConfigurationError` when a
    class in it has an annotation that cannot be read, or when a serializer in it would not apply."""
    from bast.errors import ConfigurationError
    from bast.masked_results import app_serializer  # on use: the kernel takes no feature module at import
    from bast.output_types import refuse_unreadable

    named = refuse_unreadable(output_type)

    # `app_serializer` first: it refuses a type in which a serializer would not apply.
    if app_serializer(output_type) or always_typed(output_type):
        return JsonRenderer(output_type)
    for tp in (output_type, *named):  # each class too: the whole type may hold one that Pydantic cannot describe
        try:
            adapter: TypeAdapter[Any] = TypeAdapter(tp)
            if not adapter.pydantic_complete:
                adapter.rebuild(raise_errors=True)
            schema = adapter.core_schema
        except Exception:  # noqa: BLE001  (no schema: `dumps` writes such a value by its class, as ever)
            continue
        refused = json_only_serializer(schema, extras_only=True)
        if refused is not None:
            raise ConfigurationError(refused)
    return dumps


def always_typed(output_type: Any) -> bool:
    """Whether a result declared `output_type` is written by that type, whatever serializers it holds: it names an object
    output class, is a page of one or holds a `BigInt`."""
    from bast.output_types import contains_object_output, typed_page  # on use: the kernel takes no feature module at import

    return contains_object_output(output_type) or typed_page(output_type) is not None or holds_bigint(output_type)


_renderers: dict[str, tuple["ActionSpec", Callable[[object], bytes]]] = {}
_templates: dict[str, tuple["ActionSpec", Callable[[object], Any]]] = {}


def renderer_of(spec: "ActionSpec") -> Callable[[object], bytes]:
    """The renderer (see `renderer_for`) of `spec`'s declared return type, built once per spec: what every door
    that sends JSON renders with. Kept by action name, so it never outgrows the registry; a name declared again
    (a test's registry reset) builds a new one. `ConfigurationError`, naming the action, when Pydantic cannot
    build a serializer for the type or the type holds a serializer that runs only in JSON mode (the app refuses
    to start: see `Bast`)."""
    held = _renderers.get(spec.name)
    if held is not None and held[0] is spec:
        return held[1]
    try:
        render = renderer_for(spec.output_type)
    except Exception as exc:  # noqa: BLE001  (any error Pydantic raises building the schema)
        from bast.errors import ConfigurationError
        from bast.output_types import type_label

        reason = (str(exc).splitlines() or [type(exc).__name__])[0]
        raise ConfigurationError(
            f"Action {spec.action_cls.__name__} ({spec.name}): its return type {type_label(spec.output_type)} "
            f"cannot be rendered as JSON: {reason}"
        ) from exc
    _renderers[spec.name] = (spec, render)
    return render


def template_renderer_of(spec: "ActionSpec") -> Callable[[object], Any]:
    """How a page hands `spec`'s result to its template: a `TemplateRenderer` for a typed result (see
    `renderer_for`), else `to_python`. Built once per spec, kept by action name as `renderer_of` is."""
    held = _templates.get(spec.name)
    if held is not None and held[0] is spec:
        return held[1]
    render = renderer_of(spec)
    template = TemplateRenderer(render) if isinstance(render, JsonRenderer) else to_python
    _templates[spec.name] = (spec, template)
    return template


def values_renderer_of(spec: "ActionSpec") -> Callable[[object], Any]:
    """The JSON values a door sends for `spec`'s result, as `renderer_of` renders them, checked: a `JsonValues`
    for a typed result, else `to_jsonable` (what `dumps` writes)."""
    render = renderer_of(spec)
    return JsonValues(render) if isinstance(render, JsonRenderer) else to_jsonable


CHECKING_RENDERERS: Final = (JsonRenderer, JsonValues, TemplateRenderer)
"""The renderers that check a typed result as they render it (see `declared_check`)."""


def declared_check(spec: "ActionSpec", render: Callable[[Any], Any] | None) -> Callable[[object], object] | None:
    """What the pipeline runs on `spec`'s result to refuse one that does not match its declared type before the
    action commits, when `render` does not already (a `JsonRenderer`, `JsonValues` or `TemplateRenderer` checks it
    as it renders): the action's `JsonRenderer.verify`, with no conversion to JSON nor encoding. None for a result
    that is not typed."""
    if isinstance(render, CHECKING_RENDERERS):
        return None
    declared = renderer_of(spec)
    return declared.verify if isinstance(declared, JsonRenderer) else None


def _offset_page(value: object) -> "OffsetPage[Model] | None":
    """`value` if it is an `OffsetPage`, else None."""
    offset_type = offset_page_class()
    if offset_type is not None and isinstance(value, offset_type):
        return cast("OffsetPage[Model]", value)
    return None


def _offset_fields(page: "OffsetPage[Model]") -> dict[str, Any]:
    """An offset page's fields after `items`, in the order every door shows them."""
    return {"total_count": page.total_count, "page": page.page, "page_size": page.page_size, "has_next_page": page.has_next_page}


def _python_models(items: "list[Model]") -> list[Any]:
    """A page's records as `to_python` gives them: those of one model dumped in python mode by its output model in
    one pass, anything else item by item."""
    if not items:
        return []
    model = _one_model(items)
    if model is None:
        return [to_python(item) for item in items]
    adapter = model.output_list_adapter()
    return adapter.dump_python(adapter.validate_python(items, from_attributes=True), mode="python")


def _page_json(value: object) -> bytes | None:
    """A page (a `Page` or an `OffsetPage`) of records of one model as JSON bytes, written by the output model;
    else None."""
    numbered = _offset_page(value)
    if numbered is not None:
        model = _one_model(numbered.items) if numbered.items else None
        if model is None:
            return None
        adapter = model.output_list_adapter()
        items = adapter.dump_json(adapter.validate_python(numbered.items, from_attributes=True))
        return b'{"items":' + items + b"," + encode(_offset_fields(numbered))[1:]
    page_type = page_class()
    if page_type is None or not isinstance(value, page_type):
        return None
    page = cast("Page[Model]", value)
    model = _one_model(page.items) if page.items else None
    if model is None:
        return None
    adapter = model.output_list_adapter()
    items = adapter.dump_json(adapter.validate_python(page.items, from_attributes=True))
    return b'{"items":' + items + b',"next_cursor":' + encode(page.next_cursor) + b"}"


def _datetimes(values: list[datetime]) -> list[str]:
    """Many datetimes, each written as `_datetime` writes it, in one pass: naive and UTC ones formatted together
    by pydantic-core, whose naive ISO 8601 is `isoformat`'s, then `Z`; any other offset by `_datetime`."""
    plain: list[datetime | None] = []
    others: list[int] = []
    for index, value in enumerate(values):
        zone = value.tzinfo
        if zone is None:
            plain.append(value)
        elif zone is UTC:
            plain.append(value.replace(tzinfo=None))
        else:
            plain.append(None)
            others.append(index)
    texts = [text + "Z" for text in cast(list[str], to_jsonable_python([value for value in plain if value is not None]))]
    for index in others:
        texts.insert(index, _datetime(values[index]))
    return texts


def _datetime(value: datetime) -> str:
    """A `datetime` as every door writes it, the one place that decides it: ISO 8601 with its offset, a naive one
    taken as UTC, UTC written `Z` (the spelling Pydantic uses for an aware UTC value). `_datetimes` writes many
    at once by the same rules."""
    zone = value.tzinfo
    if zone is None:
        return value.isoformat() + "Z"
    if zone is UTC:
        return value.replace(tzinfo=None).isoformat() + "Z"
    text = value.isoformat()
    return text[:-6] + "Z" if text.endswith("+00:00") else text
