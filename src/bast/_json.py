"""Bast's one JSON codec: every module decodes and encodes JSON values through `loads` and `dumps` here, so the
library underneath is named in this file only (tests/architecture/test_json_library.py). Records and pages are
the exception: their output models write them with Pydantic's own `dump_json` (`bast.serialization`).

The library is pydantic_core (`from_json`, `to_json`): Rust, maintained by Pydantic, and already what Bast's
models are validated and written with. It replaced orjson, which had four advisories with no fixed release
(ticket 17tnw2bu3tw). What clients see did not change (tests/test_json.py pins it), and the few places where
the two libraries differ are closed here:

- **Numbers past 64 bits.** An integer outside `[-2**63, 2**64 - 1]` is read as a float, and a number too
  large for a float (`1e400`, an integer of 309 digits) is refused, as before; pydantic_core alone keeps a
  large integer exact and reads `1e400` as infinity. A text that may hold such a number (a run of 19 digits, or
  an exponent of 3 digits) is found by a substring search in C. Then each such number is looked at in the text,
  not the value, so one refused under a repeated key (`{"a": 1e400, "a": 1}`) is still refused; an integer past
  64 bits is given `.0` in the text, and the text is decoded once. The cost is for each such number, not each
  value of the body. A text dense with them (past one for each 128 bytes) has all its numbers checked at once in
  Rust, and `.0` put after each integer past 64 bits in one pass over the text outside its strings, then is
  decoded once too. No 1 MiB body costs much more than the costliest ordinary one (tests/test_json_cost.py).
- **Not-a-number.** `NaN` and `Infinity` are refused on the way in and written as `null` on the way out.
- **Text with a lone surrogate** is refused as not JSON (pydantic_core raises a `TypeError` for it).
- **Exact fractions** (`loads(data, exact_fractions=True)`, for an action whose input holds a `Decimal`:
  `ActionSpec.takes_decimal`): each number with a fraction or an exponent, and each integer past 64 bits, is read
  as its text (`NumberText`), with no float made, and the door then settles the input with `exact_input`: a
  `Decimal` reads the text exactly and never through a float (decision D1; the owner's ruling (b), round 5), and
  anything else gets the float `loads` reads, made once. The decoder is the standard library's (pydantic_core
  keeps no number's text), with `loads`'s rules: `NaN` and `Infinity` refused, a number past a float's range
  refused (looked for only in a text that may hold one, as `loads` looks, before the read), strict UTF-8. A
  text with an escaped surrogate, or nested past 200 levels, is also read by `loads`, so it is refused as `loads`
  refuses it. A text with no such number is read by `loads` alone, and one with more containers and such numbers
  than the standard library reads within the cost bound is refused (`JSONTooCostly`), never read through a float.
  Every other request keeps `loads` (tests/test_json_cost.py bounds both).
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
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Final, NoReturn, cast
from uuid import UUID

from pydantic_core import PydanticSerializationError, SchemaValidator, core_schema, from_json, to_json

__all__ = [
    "TOO_COSTLY_MESSAGE",
    "JSONDecodeError",
    "JSONEncodeError",
    "JSONTooCostly",
    "JsonNumber",
    "canonical",
    "dumps",
    "loads",
    "loads_exact",
]


class JSONDecodeError(ValueError):
    """The text is not one JSON value. The message never quotes the text."""


TOO_COSTLY_MESSAGE: Final = "The request body holds too many values to read its decimals exactly"
"""What REST (a JSON body or a multipart field), MCP and the realtime WebSocket's `call` answer a body `JSONTooCostly`
refuses: it names no value."""


class JSONTooCostly(JSONDecodeError):
    """The text is JSON, but holds more containers and numbers than `loads(..., exact_fractions=True)` reads exactly
    (`_EXACT_MOST`). It is refused rather than read through a float."""


class JSONEncodeError(TypeError):
    """The value cannot be written as JSON."""


class NumberText(str):
    """A JSON number `loads(..., exact_fractions=True)` read: its text, and no float made from it (made in C, as a
    `str` is). It never leaves the door: `exact_input` (or `exact_field`) makes it what the input's schema reads
    there, before anything else sees the input."""

    __slots__ = ()


class JsonNumber(float):
    """A JSON number read for a part of an input whose validation may see the number itself (`exact_input`): a union
    holding a `Decimal`, a validator that runs before its type, a strict `Decimal`. It is the float `loads` reads,
    keeping the number's text, which `str()` gives, as every number of the exact read was before (round 5).
    Pydantic reads a float into a `Decimal` by `str()`, so a `Decimal` gets the number exactly; a `float` gets a
    plain float, and the pipeline makes one of any left where the input takes anything (`bast.pipeline`)."""

    __slots__ = ("text",)

    def __init__(self, text: str) -> None:  # pyright: ignore[reportInconsistentConstructor]  (`float.__new__` reads `text`)
        self.text = text

    def __str__(self) -> str:
        return self.text


# How `exact_input` settles a number read exactly, by what the input's schema reads at its place.
_DECIMAL: Final = "decimal"
"""A lax `Decimal`: the number's text is read into the `Decimal` (`Decimal(text)`), and no float is made."""
_FLOAT: Final = "float"
"""Anything else that reads a number by its value (`float`, `int`, `bool`, `str`, `Any`, a literal, a date):
each number below is made the float `loads` reads, once, from its text."""
_KEEP: Final = "keep"
"""Where validation may see the number itself (a union, a validator before its type, a strict `Decimal`, a schema
`exact_input` does not read): each number below is a `JsonNumber`, as each was before."""
_UNION: Final = "union"
"""A union holding a `Decimal` whose every arm reads a number by its value (`Decimal | int`, `float | Decimal`,
`Decimal | int | None`): each number is a `JsonNumber`, as at `_KEEP`, but one `Decimal` cannot hold
(`1e-99999999999999999999`) is `_UNHELD`, which every arm refuses, rather than a float another arm takes (the
owner's ruling, final wave: no type conversion the client did not ask for)."""
_UNION_ARMS: Final = frozenset({"decimal", "int", "float", "bool", "none"})
_UNHELD: Final = ""
"""What a number `Decimal` cannot hold is read as at a `_UNION`: no arm takes it (`decimal_parsing`,
`int_parsing`, `float_parsing`), and it repeats nothing the client sent."""
_CONVERTS: Final = frozenset(
    {
        "float", "int", "bool", "str", "bytes", "date", "time", "datetime", "timedelta", "literal", "enum", "uuid",
        "url", "multi-host-url", "none", "complex",
    }
)
"""Schemas that read a number by its value and keep nothing of the object given: a float and a `JsonNumber` read
the same."""


@dataclasses.dataclass(slots=True, eq=False)
class _Items:
    """A list, set or tuple: `items` for each item, or `each[i]` for the i-th (a tuple's own), `items` past them."""

    items: Any
    each: tuple[Any, ...] = ()


@dataclasses.dataclass(slots=True, eq=False)
class _Values:
    """A dict: `values` for each value (a key is never a number)."""

    values: Any


@dataclasses.dataclass(slots=True, eq=False)
class _Fields:
    """An object read into named fields (a model, a TypedDict, a dataclass): `fields[key]` for each key the input
    reads a field from, `extra` for any other key."""

    fields: dict[str, Any] = dataclasses.field(default_factory=lambda: {})
    extra: Any = _FLOAT


_PLANS: Final[dict[type[Any], _Fields]] = {}
"""Each input model's plan, made when the model is first read exactly (a model is made once, when its action is)."""


def exact_input(model: type[Any], value: Any) -> Any:
    """`value`, read by `loads(..., exact_fractions=True)` for an input validated by `model` (a Pydantic model), with
    each number (`NumberText`) made what `model` reads at its place, in place in dicts and lists: a `Decimal` where
    the input takes one, from the number's text, never through a float (the owner's ruling (b), round 5); the float
    `loads` reads where it takes a `float`, an `int`, anything (`Any`) or anything else, made once and all at once
    (`_Floats`); a `JsonNumber`
    where validation may see the number itself (a union holding a `Decimal`, which Pydantic reads as before: `float
    | Decimal` takes the float, `Decimal | str` the exact `Decimal`; a validator before its type; a strict
    `Decimal`). A value of the wrong shape, or under a key the input does not take, has its numbers made floats. No
    `NumberText` is left: what any step, log or check after the door sees is what each saw before, but for a
    `Decimal`'s place, which holds the `Decimal`."""
    floats = _Floats()
    settled = _settle(_plan(model), value, floats)
    floats.made()
    return settled


def exact_field(model: type[Any], name: str, value: Any) -> Any:
    """`exact_input` for one field's value, `name` (a form field's JSON, `bast.uploads.multipart`)."""
    plan = _plan(model)
    floats = _Floats()
    settled = _settle(plan.fields.get(name, plan.extra), value, floats)
    floats.made()
    return settled


def _plan(model: type[Any]) -> _Fields:
    plan = _PLANS.get(model)
    if plan is None:
        made = _Planner().plan(model.__pydantic_core_schema__, strict=False, seen=False)
        plan = made if isinstance(made, _Fields) else _Fields(extra=made)
        _PLANS[model] = plan
    return plan


type _Schema = dict[str, Any]


class _Planner:
    """Makes the plan for a Pydantic core schema (`exact_input`): `_DECIMAL`, `_FLOAT`, `_KEEP`, or a container's
    shape. `strict`: a strict config holds it. `seen`: a validator after its type sees what the schema leaves as it
    was given (`Any`), so a number there is the `JsonNumber` it saw before. A schema not known here is `_KEEP`."""

    def __init__(self) -> None:
        self.definitions: dict[str, _Schema] = {}
        self.made: dict[tuple[str, bool, bool], Any] = {}

    def plan(self, schema: _Schema, *, strict: bool, seen: bool) -> Any:
        kind = schema.get("type")
        if kind == "definitions":
            for definition in cast(list[_Schema], schema["definitions"]):
                self.definitions[definition["ref"]] = definition
            return self.plan(schema["schema"], strict=strict, seen=seen)
        if kind == "definition-ref":
            target = self.definitions.get(schema["schema_ref"])
            return _KEEP if target is None else self.plan(target, strict=strict, seen=seen)
        ref = schema.get("ref")
        if ref is None:
            return self._node(schema, strict=strict, seen=seen)
        key = (cast(str, ref), strict, seen)
        if key in self.made:
            return self.made[key]
        if kind not in ("model", "typed-dict", "dataclass"):
            self.made[key] = _KEEP  # a schema that reaches itself through no object: not read
            made = self.made[key] = self._node(schema, strict=strict, seen=seen)
            return made
        fields = self.made[key] = _Fields()  # an object may hold itself: made before it is filled
        filled = self._node(schema, strict=strict, seen=seen)
        if isinstance(filled, _Fields):
            fields.fields, fields.extra = filled.fields, filled.extra
            return fields
        self.made[key] = filled
        return filled

    def _node(self, schema: _Schema, *, strict: bool, seen: bool) -> Any:  # noqa: C901, PLR0911, PLR0912
        kind = schema.get("type")
        strict = strict or bool(schema.get("strict"))
        if kind == "decimal":
            return _KEEP if strict else _DECIMAL
        if kind in _CONVERTS:
            return _FLOAT
        if kind == "any":
            return _KEEP if seen else _FLOAT
        if kind in ("nullable", "default"):
            return self.plan(schema["schema"], strict=strict, seen=seen)
        if kind == "function-after":
            return self.plan(schema["schema"], strict=strict, seen=True)
        if kind in ("list", "set", "frozenset", "generator"):
            items = schema.get("items_schema")
            return _Items(self._any(seen) if items is None else self.plan(items, strict=strict, seen=seen))
        if kind == "tuple":
            each = tuple(self.plan(item, strict=strict, seen=seen) for item in schema.get("items_schema", []))
            variadic = cast(int | None, schema.get("variadic_item_index"))
            if variadic is None:
                return _Items(_FLOAT, each)  # past its items, a tuple is refused
            if any(item is not each[variadic] for item in each[variadic + 1 :]):
                return _KEEP  # items after the repeated one, read otherwise: not read here
            return _Items(each[variadic], each[:variadic])
        if kind == "dict":
            values = schema.get("values_schema")
            return _Values(self._any(seen) if values is None else self.plan(values, strict=strict, seen=seen))
        config = cast(_Schema, schema.get("config") or {})
        strict = strict or bool(config.get("strict"))
        if kind == "model":
            if schema.get("custom_init"):
                return _KEEP  # its own `__init__` sees the value
            inner = cast(_Schema, schema["schema"])
            if schema.get("root_model") or inner.get("type") != "model-fields":
                return self.plan(inner, strict=strict, seen=seen)
            return self._fields(inner, config, strict=strict, seen=seen)
        if kind in ("model-fields", "typed-dict"):
            return self._fields(schema, config, strict=strict, seen=seen)
        if kind == "dataclass":
            args = cast(_Schema, schema["schema"])
            if args.get("type") != "dataclass-args" or schema.get("custom_init"):
                return _KEEP
            named = [(field["name"], field) for field in cast(list[_Schema], args["fields"])]
            return _Fields(self._keys(named, config, strict=strict, seen=seen))
        if kind == "union" and not seen:
            choices = cast(list[_Schema | tuple[_Schema, str]], schema["choices"])
            arms = [_bare_arm(choice[0] if isinstance(choice, tuple) else choice) for choice in choices]
            if "decimal" in arms and _UNION_ARMS.issuperset(arms):
                return _UNION
        return _KEEP

    def _any(self, seen: bool) -> Any:
        return _KEEP if seen else _FLOAT

    def _fields(self, schema: _Schema, config: _Schema, *, strict: bool, seen: bool) -> _Fields:
        """A model's or a TypedDict's fields; any other key by its extras' schema, if it keeps them (else `Any`,
        and a float: a key it refuses or drops is read by nothing)."""
        named = cast(dict[str, _Schema], schema["fields"]).items()
        extra = cast(_Schema | None, schema.get("extras_schema"))
        rest = _FLOAT if extra is None else self.plan(extra, strict=strict, seen=seen)
        return _Fields(self._keys(named, config, strict=strict, seen=seen), rest)

    def _keys(self, named: Any, config: _Schema, *, strict: bool, seen: bool) -> dict[str, Any]:
        """The plan for each key fields are read from: a field's alias (each of its choices; a path's first key
        keeps its numbers, `_KEEP`), and its name where it has no alias. Where the model reads names too, a field's
        name beside its alias keeps its numbers: Pydantic reads it for the field, or, when the alias is given too,
        keeps it as an extra key. A key two fields read differently keeps its numbers."""
        by_name = bool(config.get("validate_by_name") or config.get("populate_by_name"))
        plans: dict[str, Any] = {}

        def add(key: str, plan: Any) -> None:
            plans[key] = plan if plans.get(key, plan) is plan else _KEEP

        for name, field in cast(list[tuple[str, _Schema]], list(named)):
            plan = self.plan(field["schema"], strict=strict, seen=seen)
            alias: object = field.get("validation_alias")
            if alias is None:
                add(name, plan)
            elif by_name:
                add(name, _KEEP)
            if isinstance(alias, str):
                add(alias, plan)
            elif isinstance(alias, list):  # a path (`["a", 0]`), or its choices (`[["b"], ["c", "d"]]`)
                paths = cast(list[object], alias)
                for path in cast(list[list[object]], paths if paths and isinstance(paths[0], list) else [paths]):
                    if path and isinstance(path[0], str):
                        add(path[0], plan if len(path) == 1 else _KEEP)
        return plans


class _Floats:
    """The numbers `_settle` makes floats, made at once by pydantic_core (`made`): its float is the one `float()`
    makes, bit for bit (subnormals, halfway cases and integers past 64 bits included: tests/test_exact_input.py), in
    Rust, with no work for each in Python, where `float()` takes up to half a microsecond for a short number such as
    `2e-308` (dtoa's slow path: review round 5, Vera H1). `places` holds each number's place (a dict or a list and
    its key, or a list all of whose items are numbers, and None); `texts` each number, in the same order. `kept`
    counts the `JsonNumber`s made instead (`keep`)."""

    __slots__ = ("kept", "places", "texts")

    def __init__(self) -> None:
        self.places: list[tuple[Any, Any]] = []
        self.texts: list[str] = []
        self.kept = 0

    def keep(self, text: str) -> "JsonNumber":
        """`text` as a `JsonNumber`, counted: one Python call each, whose float `float()` makes (up to half a
        microsecond for `2e-308`), and validation of a union or a validator then sees each (review round 6, Vera
        H1); past `_KEEP_MOST` of them the input is refused (`JSONTooCostly`), as a body past the cap is."""
        self.kept += 1
        if self.kept > _KEEP_MOST:
            raise JSONTooCostly("The text holds too many values to read its numbers exactly")
        return JsonNumber(text)

    def made(self) -> None:
        if not self.texts:
            return
        floats: list[float] = _FLOATS.validate_json(("[" + ",".join(self.texts) + "]").encode())
        at = 0
        for container, key in self.places:
            if key is None:  # a list of numbers only
                count = len(container)
                container[:] = floats[at : at + count]
                at += count
            else:
                container[key] = floats[at]
                at += 1


_FLOATS: Final = SchemaValidator(core_schema.list_schema(core_schema.float_schema()))


def _bare_arm(schema: _Schema) -> object:
    """A union arm's schema type, through `nullable` and `default`."""
    while schema.get("type") in ("nullable", "default"):
        schema = cast(_Schema, schema["schema"])
    return schema.get("type")


def _settle(plan: Any, value: Any, floats: _Floats) -> Any:  # noqa: C901, PLR0911, PLR0912
    """`value` settled by `plan` (`exact_input`), in place in a dict or a list: a number made a `Decimal` or a
    `JsonNumber` at once, and given to `floats` to be made a float."""
    kind: type[Any] = type(cast(object, value))
    if kind is NumberText:  # alone: not in a container
        if plan is _DECIMAL:
            return _decimal(value)
        if plan is _UNION:
            return _UNHELD if _unheld(value) else JsonNumber(value)
        return JsonNumber(value) if plan is _KEEP else float(value)
    if kind is dict:
        mapping = cast(dict[str, Any], value)
        if type(plan) is _Fields:
            fields, extra = plan.fields, plan.extra
            for key, item in mapping.items():
                if type(item) not in _SETTLED:
                    _settle_at(fields.get(key, extra), mapping, key, item, floats)
            return mapping
        each = plan.values if type(plan) is _Values else _KEEP if plan is _KEEP else _FLOAT
        for key, item in mapping.items():
            if type(item) not in _SETTLED:
                _settle_at(each, mapping, key, item, floats)
        return mapping
    if kind is list:
        items = cast(list[Any], value)
        if type(plan) is _Items:
            own, rest = plan.each, plan.items
        else:
            own, rest = (), _KEEP if plan is _KEEP or type(plan) is _Fields else _FLOAT
        if not own and (rest is _DECIMAL or rest is _FLOAT) and _holders_only(items):  # in C: the usual list of numbers
            if rest is _DECIMAL:
                try:
                    items[:] = map(Decimal, items)
                except InvalidOperation:  # one `Decimal` cannot hold: each read alone (`_decimal`)
                    items[:] = [_decimal(item, floats) for item in items]
            else:
                floats.places.append((items, None))
                floats.texts.extend(items)
            return items
        for at, item in enumerate(items):
            if type(item) not in _SETTLED:
                _settle_at(own[at] if at < len(own) else rest, items, at, item, floats)
        return items
    return value


def _decimal(text: str, floats: "_Floats | None" = None) -> Decimal | JsonNumber:
    """The `Decimal` of a number's text; for one with an exponent past what `Decimal` holds
    (`1e-99999999999999999999`, which a float holds as 0.0: review round 5, Shadow M1), the `JsonNumber` it was
    before, which validation refuses (`decimal_parsing`), naming no value, as it did; counted (`_Floats.keep`)."""
    try:
        return Decimal(text)
    except InvalidOperation:
        return JsonNumber(text) if floats is None else floats.keep(text)


def _unheld(text: str) -> bool:
    """Whether `Decimal` cannot hold the number `text`: only an exponent of more than 18 digits, so a text of more
    than 20 characters (`1e-` and 19 digits is 22), is tried."""
    if len(text) <= 20:
        return False
    try:
        Decimal(text)
    except InvalidOperation:
        return True
    return False


def _settle_at(plan: Any, container: Any, key: Any, item: Any, floats: _Floats) -> None:
    """`item`, at `key` in `container`, settled by `plan`."""
    if type(item) is NumberText:
        if plan is _DECIMAL:
            container[key] = _decimal(item, floats)
        elif plan is _KEEP:
            container[key] = floats.keep(item)
        elif plan is _UNION:
            kept = floats.keep(item)
            container[key] = _UNHELD if _unheld(item) else kept
        else:
            floats.places.append((container, key))
            floats.texts.append(item)
    else:
        _settle(plan, item, floats)


_SETTLED: Final = frozenset({str, int, bool, type(None)})
"""What a JSON value holds that `_settle` leaves as it is."""
_ONLY_HOLDERS: Final = {NumberText}


def _holders_only(items: list[Any]) -> bool:
    """Whether each of `items` is a `NumberText`, by a check in C."""
    return bool(items) and set(map(type, items)) == _ONLY_HOLDERS


_INT_MIN: Final = -(2**63)
_INT_MAX: Final = 2**64 - 1
_MOST: Final = str(_INT_MAX).encode()  # 20 digits
_LEAST: Final = str(-_INT_MIN).encode()  # 19 digits, after the minus
_DIGITS_AS_ZERO: Final = bytes.maketrans(b"123456789E+", b"000000000ee")
"""Every digit made `0`, and `E` and `+` made `e`. A number that may be past 64 bits has a run of 19 digits; one that
may be past a float's range has a 3-digit exponent that is not negative (`e000`, or `e+000` made `ee000`). In the
translated body each is a substring, found by a search in C (a fraction of a nanosecond a byte)."""
_MAY_OVERFLOW: Final = (b"0" * 19, b"e000")
_BOUNDS: Final = bytes(i if chr(i) in "0123456789.-+eE" else 32 for i in range(256))
"""A character of a number kept, every other byte made a space: a number is then a run between spaces."""
_PAST_A_FLOAT: Final = (b"e000", b"0" * 210)
"""In the digit-zeroed text: a 3-digit exponent that is not negative, or 210 digits in a row: the only numbers that
can be past a float's range. With an exponent of two figures or fewer a number is past it only with 210 digits or
more before the point (`1` and 220 zeros `e99`: review round 5, Cody H1); 209 digits and `e99` come to under 1e308."""
_PAST_64_BITS: Final = (b"0" * 20, b"-" + b"0" * 19)
"""In the digit-zeroed text: 20 digits in a row, or a minus and 19: the only integers that can be outside
`[-2**63, 2**64 - 1]` (`0` * 20 also finds every run of 309)."""
_LONG_RUN: Final = re.compile(b"0" * 19 + b"+")
"""In the digit-zeroed text, a run of 19 digits or more: the only integers that may be past 64 bits. The search is
for a fixed prefix, in C; a run is found from its first digit."""
_FRACTION_OR_EXPONENT: Final = (b".", b"e")
_JOIN: Final = b"\x03"
"""What the parts of a text outside its strings are joined with while `_past_64_bits` reads them: no quote, and,
like the two marks below, never part of a text that is JSON."""
_ESCAPED_BACKSLASH: Final = b"\x01\x01"
_ESCAPED_QUOTE: Final = b"\x02\x02"
"""What an escaped backslash and an escaped quote are made while the quotes of a text are counted or split at: the
same length, and no quote. JSON holds no raw control character, so neither is part of a text that is decoded."""
_FEW: Final = 256
_BYTES_A_NUMBER: Final = 128
"""Up to `_FEW` numbers that may overflow (or strings that look like them), or one for each `_BYTES_A_NUMBER` bytes of
the text if that is more, are looked at one by one, at under a microsecond each; past it, all the numbers of the text
at once (`_many`). Tuned so that no 1 MiB body costs more than about 1.5 times what the costliest ordinary 1 MiB body
(many small, nested containers) costs to decode: up to about 1.1 times measured below the switch and 0.9 past it, both
decoded by pydantic_core (review round 7; tests/test_json_cost.py)."""
_AS_LIST: Final = bytes.maketrans(b"{}:", b"[],")
_FINITE: Final = SchemaValidator(core_schema.list_schema(core_schema.float_schema(allow_inf_nan=False)))
"""Every number of a text, as a list of floats: refused when one is past a float's range."""
_INFINITY: Final = float("inf")
_TOO_DEEP: Final = object()
_UNREAD: Final = object()


def loads_exact(data: bytes) -> Any:
    """JSON that Bast wrote itself (`dumps`), read with an integer past 64 bits kept exact: the MCP door's structured
    content is the same JSON as its text item. Not for text a client sent, which `loads` reads with orjson's rules."""
    try:
        return from_json(data, allow_inf_nan=False, cache_strings=False)  # `NaN` refused: Bast never writes it
    except ValueError:
        pass
    raise JSONDecodeError("The text is not valid JSON")  # outside the handler: the error holding the text is not kept


def loads(data: bytes | bytearray | memoryview | str, *, exact_fractions: bool = False) -> Any:
    """The JSON value `data` holds (UTF-8 bytes, or text); `JSONDecodeError` for anything that is not one. With
    `exact_fractions`, each number with a fraction or an exponent, and each integer past 64 bits, is its text (a
    `NumberText`: `_exact`), which `exact_input` settles for the input it is read for."""
    if exact_fractions:
        return _exact(data)
    # On every request: no isinstance checks and no extra calls on the way through. Text, bytes, a bytearray and a
    # memoryview are told apart by the error each raises.
    raw: Any = data
    zeroed: Any = None
    try:
        b"" in raw  # pyright: ignore[reportUnusedExpression]: a TypeError for text
        zeroed = raw.translate(_DIGITS_AS_ZERO)  # an AttributeError for a memoryview
    except (TypeError, AttributeError):
        pass
    if zeroed is None:  # outside the handler: a refusal below keeps no error behind it
        return loads(_other(raw))
    if _MAY_OVERFLOW[0] in zeroed or _MAY_OVERFLOW[1] in zeroed:
        return _careful(bytes(raw), zeroed)
    try:  # `_decoded`, inline: one call less on every request
        value = from_json(raw, allow_inf_nan=False, cache_strings=False)
    except ValueError as exc:
        if not str(exc).startswith("recursion limit exceeded"):
            raise JSONDecodeError("The text is not valid JSON") from None
        value = _TOO_DEEP  # read below, outside the handler: a refusal there keeps no error behind it
    return _deep(data) if value is _TOO_DEEP else value


_EXACT_MOST: Final = 1 << 17
"""The most containers and numbers with a fraction or an exponent (all numbers, in a text that may hold an integer
past 64 bits), outside its strings, a text read exactly may hold: the standard library reads it, at up to about
half what the costliest ordinary 1 MiB body costs `loads` here, so that a CPU where it is twice as slow (#180) stays
under the bound (tests/test_json_cost.py). Counted in C before the read; past it the text is refused (`JSONTooCostly`)."""
_KEEP_MOST: Final = 1 << 13
"""The most numbers an input settled exactly (`exact_input`) may hold where validation sees the number itself (a
union holding a `Decimal`, a validator before its type: `_KEEP`), or that `Decimal` cannot hold: each is a
`JsonNumber`, made in Python, whose float `float()` makes, and Pydantic's union reads each in turn, so a body
of them at the cap costs up to about 2.8 times the costliest ordinary 1 MiB request (review round 6, Vera H1).
The budget counts within the cap, beside numbers read for a `Decimal` filling the rest of it (Vera round 6 M1:
1.43 to 1.57 with a quarter of the cap), so it is a sixteenth: the worst such body stays within the bound
(tests/test_json_cost.py). Past it the input is refused (`JSONTooCostly`), as a text past the cap is."""
_CHECKED_DEPTH: Final = 200
"""Past this many levels a text read exactly is first read by `loads`, which refuses it as it refuses any text
nested too deeply for it (about 255 levels)."""
_NUMBER_STARTS: Final = tuple(bytes((sep,)) + b"0" for sep in b",:[ \t\n\r-")
"""In the digit-zeroed text, where a number starts (some strings too: the count is only a bound)."""


def _exact(data: bytes | bytearray | memoryview | str) -> Any:
    """`data` with each number with a fraction or an exponent, and each integer past 64 bits, as its text (a
    `NumberText`, made in C: no float made, and none checked one by one); refused exactly where `loads` refuses it.

    A text with neither (by a substring search in C on the digit-zeroed text) is what `loads` reads: pydantic_core
    alone. Any other is read by the standard library's decoder (pydantic_core keeps no number's text), unless it
    holds more than `_EXACT_MOST` containers and such numbers: then it is refused (`JSONTooCostly`), once `loads`
    has refused it if it is not JSON. Only a text that may hold a number past a float's range has each such number
    checked before the read (a few one by one, `_few_and_finite`; past them, all at once, `_finite_values`), and only
    one that may hold an integer past 64 bits has its integers read through Python, as `loads` looks only where it
    may have to. A text with an escaped surrogate, or nested past `_CHECKED_DEPTH`, is read by `loads` first: it
    refuses a lone surrogate (in a key, or under a key that is repeated, too) and a text nested too deeply as it
    refuses them everywhere. Past the count on the raw text, it is counted again outside its strings: a decimal sent
    as a string needs no exact read, so a text whose numbers outside strings have no fraction is what `loads` reads,
    and only one with too many containers and such numbers outside strings is refused."""
    raw: Any = data if isinstance(data, bytes | bytearray) else _other(data)
    zeroed = whole = raw.translate(_DIGITS_AS_ZERO)
    past_64_bits = _PAST_64_BITS[0] in zeroed or _PAST_64_BITS[1] in zeroed
    fractions = zeroed.count(b"0.") + zeroed.count(b"0e")  # `E` and `+` are `e` there: `1E+5` is `0ee0`
    if not fractions and not past_64_bits:
        return loads(raw)
    if raw.count(b"[") + raw.count(b"{") + _numbers(zeroed, fractions, past_64_bits) > _EXACT_MOST:
        # Counted again outside the strings: a decimal sent as a string (`"1.10"`), or a bracket in a string,
        # needs no exact read. Only a text past the count pays for cutting its strings out.
        outside = _outside_strings(raw)
        zeroed = outside.translate(_DIGITS_AS_ZERO)
        past_64_bits = _PAST_64_BITS[0] in zeroed or _PAST_64_BITS[1] in zeroed
        fractions = zeroed.count(b"0.") + zeroed.count(b"0e")
        if not fractions and not past_64_bits:
            return loads(raw)
        if outside.count(b"[") + outside.count(b"{") + _numbers(zeroed, fractions, past_64_bits) > _EXACT_MOST:
            loads(raw)  # a text that is not JSON is refused as such
            raise JSONTooCostly("The text holds too many values to read its numbers exactly")
    from bast.json_depth import too_deep  # here: the kernel loads no other module when imported (tests/architecture)

    if b"\\ud" in raw or b"\\uD" in raw or too_deep(raw, _CHECKED_DEPTH):
        loads(raw)  # refuses a lone surrogate, or a text nested too deeply, as `loads` does
    if _PAST_A_FLOAT[0] in zeroed or _PAST_A_FLOAT[1] in zeroed:
        data = bytes(raw)
        if not _few_and_finite(data, whole) and not _finite_values(_outside(data)[1]):
            _refused()  # a number past a float's range: refused as `loads` refuses it
    value: Any = _UNREAD
    try:
        value = json.loads(
            raw.decode("utf-8"),
            parse_float=NumberText,  # in C: no float is made, and none is checked
            parse_int=_exact_int if past_64_bits else None,
            parse_constant=_no_constant,
        )
    except (ValueError, RecursionError):
        pass
    if value is _UNREAD:  # outside the handler: the error holding the text is not kept
        _refused()
    return value


def _numbers(zeroed: bytes, fractions: int, past_64_bits: bool) -> int:
    """The numbers the exact read counts in `zeroed` (a digit-zeroed text): those with a fraction or an exponent, or
    every number when one may be an integer past 64 bits (each integer is then read through Python)."""
    return sum(zeroed.count(start) for start in _NUMBER_STARTS) if past_64_bits else fractions


def _outside_strings(text: bytes) -> bytes:
    """`text` with its strings cut out (each made a space), in C: escaped backslashes and quotes are masked first,
    so a split on the quotes finds every string. Only for counting: a text that is not JSON is refused by the read."""
    if b"\\" in text:
        text = text.replace(b"\\\\", _ESCAPED_BACKSLASH).replace(b'\\"', _ESCAPED_QUOTE)
    return b" ".join(text.split(b'"')[0::2])


def _few_and_finite(data: bytes, zeroed: bytes) -> bool:
    """Whether `data` (`zeroed`, digit-zeroed) holds few numbers that may be past a float's range (by
    `_PAST_A_FLOAT`), as `_careful` counts few, each looked at one by one and within it: then nothing else of the
    text is checked. One outside a string past it is refused, as `loads` refuses it; what looks like one in a string
    is passed over, by the count of the quotes before it. False past the few: then all of them are checked at once
    (`_finite_values`)."""
    few = max(_FEW, len(data) // _BYTES_A_NUMBER)
    if zeroed.count(_PAST_A_FLOAT[0]) + zeroed.count(_PAST_A_FLOAT[1]) > few:  # in C: no finding them one by one
        return False
    bounds = data.translate(_BOUNDS)
    numbers: dict[int, bytes] = {}
    for needle in _PAST_A_FLOAT:  # what both find counts once
        numbers.update(_numbers_at(data, zeroed, bounds, needle, few + 1))
    if len(numbers) > few:
        return False
    text = data.replace(b"\\\\", _ESCAPED_BACKSLASH).replace(b'\\"', _ESCAPED_QUOTE) if b"\\" in data else data
    quotes = before = 0
    for start in sorted(numbers):
        quotes += text.count(b'"', before, start)
        before = start
        if not quotes % 2 and not _finite(numbers[start]):
            return _refused()  # past a float's range, or not a number
    return True


def _exact_int(text: str) -> int | NumberText:
    """An integer within 64 bits as an int; past them, its text (a `NumberText`), which `exact_input` makes the
    float `loads` reads, or a `Decimal` where the input takes one (checked within a float's range before the read)."""
    value = int(text)
    return value if _INT_MIN <= value <= _INT_MAX else NumberText(text)


def _other(data: Any) -> bytes:
    """Text as UTF-8, or a memoryview's bytes; a `TypeError`, as pydantic_core gave, for anything else."""
    if isinstance(data, memoryview):
        return data.tobytes()
    if not isinstance(data, str):
        raise TypeError("Expected bytes, bytearray or str")
    try:
        return data.encode()
    except UnicodeEncodeError:  # a lone surrogate: the text has no UTF-8 form
        pass
    raise JSONDecodeError("The text is not valid UTF-8")


def _decoded(text: bytes | bytearray, data: Any = None) -> Any:
    """`text` decoded by pydantic_core; a text deeper than it decodes read by `_deep` from `data` (`text` itself,
    or the text `text` was written from), or, when `data` is `_TOO_DEEP`, `_TOO_DEEP` returned for the caller."""
    try:
        value = from_json(text, allow_inf_nan=False, cache_strings=False)
    except ValueError as exc:
        if not str(exc).startswith("recursion limit exceeded"):
            raise JSONDecodeError("The text is not valid JSON") from None
        value = _TOO_DEEP  # read below, outside the handler: a refusal there keeps no error behind it
    if value is not _TOO_DEEP or data is _TOO_DEEP:
        return value
    return _deep(text if data is None else data)


def _careful(data: bytes, zeroed: bytes) -> Any:
    """`data`, which may hold a number past 64 bits or past a float's range, decoded once, with orjson's rules.

    Each such number is looked at: one past a float's range is refused, wherever it is in the text (one under a key
    that is repeated too, though the value would not hold it); after each integer past 64 bits the text is given
    `.0`, which pydantic_core reads as the nearest float, as orjson did. Then the text is decoded. What looks like
    such a number in a string is passed over, by the count of the quotes before it. Past the cap, `_many`.
    Linear in the body, with no work for each of its values."""
    numbers: dict[int, bytes] = {}
    few = max(_FEW, len(data) // _BYTES_A_NUMBER)
    if zeroed.count(_MAY_OVERFLOW[0]) + zeroed.count(_MAY_OVERFLOW[1]) > few:  # in C: no finding them one by one
        return _many(data)
    bounds = data.translate(_BOUNDS)
    for needle in _MAY_OVERFLOW:  # `0` * 19 finds every integer that may be past 64 bits; what both find counts once
        numbers.update(_numbers_at(data, zeroed, bounds, needle, few + 1))
        if len(numbers) > few:
            return _many(data)
    text = data.replace(b"\\\\", _ESCAPED_BACKSLASH).replace(b'\\"', _ESCAPED_QUOTE) if b"\\" in data else data
    ends: list[int] = []
    quotes = before = 0
    for start in sorted(numbers):
        quotes += text.count(b'"', before, start)
        before = start
        if quotes % 2:
            continue  # in a string
        number = numbers[start]
        if b"e" in number or b"E" in number or b"." in number:
            if _finite(number):
                continue
            return _refused()  # past a float's range, or not a number
        digits = number[1:] if number[:1] == b"-" else number
        if not digits.isdigit() or (len(digits) > 308 and not _finite(number)):
            return _refused()  # not a number, or an integer too large for a float
        # Past 64 bits, by its digits against the bound's: digit strings of one length compare as their numbers do.
        bound = _MOST if digits is number else _LEAST
        if len(digits) > len(bound) or (len(digits) == len(bound) and digits > bound):
            ends.append(start + len(number))
    return _decoded(_as_floats(data, ends), data)


def _many(data: bytes) -> Any:
    """`_careful` for a text with many numbers that may overflow, or many strings that look like them. Where its
    numbers outside strings may be past a float's range, every one of them is checked at once by pydantic_core (a
    list of them as floats); where they may be past 64 bits, `.0` is put after each integer past 64 bits outside
    strings, in one pass over the text with its strings taken out (`_past_64_bits`); then it is decoded by
    pydantic_core, as every other text is, which refuses a lone surrogate (keys too); a text deeper than it decodes
    is read by `_deep`, once its strings are checked for one. No standard library decoder and no round trip for any
    text pydantic_core decodes: what the text costs against the costliest ordinary one does not depend on how the two
    decoders compare on a given CPU (#180, the owner's decision). Each check that refuses only refuses: a text that
    is not JSON is refused by the decode after it."""
    masked = b"\\" in data
    parts, outside = _outside(data)
    zeroed = outside.translate(_DIGITS_AS_ZERO)
    if (_PAST_A_FLOAT[0] in zeroed or _PAST_A_FLOAT[1] in zeroed) and not _finite_values(outside):
        return _refused()
    if _PAST_64_BITS[0] not in zeroed and _PAST_64_BITS[1] not in zeroed:
        return _decoded(data)
    if b"\x01" in data or b"\x02" in data or b"\x03" in data:
        return _refused()  # a raw control character is never JSON; the marks below are then only the ones made here
    strings = parts[1::2]
    parts[0::2] = _past_64_bits(outside, zeroed).split(_JOIN)  # as many: no mark is left in the text, `.0` holds none
    text = b'"'.join(parts)
    if masked:
        text = text.replace(_ESCAPED_QUOTE, b'\\"').replace(_ESCAPED_BACKSLASH, b"\\\\")
    value = _decoded(text, _TOO_DEEP)
    if value is not _TOO_DEEP:
        return value
    # Past what pydantic_core decodes: `_deep` reads it, and drops the value of a key that is repeated, so a lone
    # surrogate is looked for in every string first, as pydantic_core refuses it (review round 7, Cody L1).
    if b"\\ud" in data or b"\\uD" in data:
        quoted = b'["' + b'","'.join(strings) + b'"]'
        quoted = quoted.replace(_ESCAPED_QUOTE, b'\\"').replace(_ESCAPED_BACKSLASH, b"\\\\")
        valid = True
        try:
            from_json(quoted, cache_strings=False)
        except ValueError:
            valid = False
        if not valid:  # outside the handler: the refusal keeps no error behind it
            return _refused()
    return _deep(data)


def _past_64_bits(outside: bytes, zeroed: bytes) -> bytes:
    """`outside` (what is outside the strings of a text) with `.0` after each integer past 64 bits. Each run of 19
    digits or more is found by a search in C in `zeroed` (`outside`, digit-zeroed); one that is part of a fraction or
    an exponent, or that is not past 64 bits by its digits against the bound's, is left as it is."""
    pieces: list[bytes] = []
    start = 0
    for found in _LONG_RUN.finditer(zeroed):
        at, end = found.span()
        if zeroed[end : end + 1] in _FRACTION_OR_EXPONENT:
            continue  # a float: within a float's range, as `_FINITE` found
        sign = zeroed[at - 1 : at]
        if sign in _FRACTION_OR_EXPONENT:
            continue  # the digits of a fraction or of an exponent
        if sign == b"-":
            if zeroed[at - 2 : at - 1] == b"e":
                continue  # a negative exponent
            bound = _LEAST
        else:
            bound = _MOST
        digits = end - at
        if digits < len(bound) or (digits == len(bound) and outside[at:end] <= bound):
            continue  # within 64 bits (digit strings of one length compare as their numbers do)
        pieces += (outside[start:end], b".0")
        start = end
    pieces.append(outside[start:])
    return b"".join(pieces)


def _refused() -> NoReturn:
    raise JSONDecodeError("The text is not valid JSON")


def _as_floats(text: bytes, ends: list[int]) -> bytes:
    """`text` with `.0` after each integer that ends at one of `ends`."""
    if not ends:
        return text
    pieces: list[bytes] = []
    start = 0
    for end in ends:
        pieces += (text[start:end], b".0")
        start = end
    pieces.append(text[start:])
    return b"".join(pieces)


def _finite(number: bytes) -> bool:
    """Whether `number` is within a float's range (a text that is not a number is not)."""
    try:
        return float(number) not in (_INFINITY, -_INFINITY)
    except ValueError:
        return False


def _outside(data: bytes) -> tuple[list[bytes], bytes]:
    """`data` split at its quotes (escaped backslashes and quotes masked first), and the text outside its strings,
    each string made a mark (`_JOIN`)."""
    text = data.replace(b"\\\\", _ESCAPED_BACKSLASH).replace(b'\\"', _ESCAPED_QUOTE) if b"\\" in data else data
    parts = text.split(b'"')
    return parts, _JOIN.join(parts[0::2])


def _finite_values(outside: bytes) -> bool:
    """Whether every number of `outside` (a text outside its strings, each string a mark: `_outside`) is within a
    float's range, checked at once by pydantic_core (a list of them as floats), with no work for each in Python. A
    text that is not JSON may be found not to be: it is refused either way."""
    # One list of every value: strings and literals made `0`, objects made lists, no whitespace, empty lists made
    # `0`, then no brackets. In JSON no number then joins another.
    flat = outside.replace(_JOIN, b"0").replace(b"true", b"0").replace(b"false", b"0").replace(b"null", b"0")
    flat = flat.translate(_AS_LIST, b" \t\n\r").replace(b"[]", b"0").translate(None, b"[]")
    try:
        _FINITE.validate_json(b"[" + flat + b"]")
    except ValueError:
        return False
    return True


def _numbers_at(data: bytes, zeroed: bytes, bounds: bytes, needle: bytes, most: int) -> dict[int, bytes]:
    """Up to `most` numbers of `data` that hold `needle` (in `zeroed`), by where each starts."""
    found: dict[int, bytes] = {}
    at = zeroed.find(needle)
    while at != -1 and len(found) < most:
        start = bounds.rfind(b" ", 0, at) + 1
        end = bounds.find(b" ", at)
        if end == -1:
            end = len(bounds)
        found[start] = data[start:end]
        at = zeroed.find(needle, end)
    return found


def _deep(data: bytes | bytearray | memoryview | str) -> Any:
    """A text nested past what pydantic_core decodes (about 200 levels) but no deeper than `dumps` writes (255),
    read by the standard library's decoder with the same rules (no `NaN` or `Infinity`, integers past 64 bits as
    floats, a number too large for a float refused, strict UTF-8, no lone surrogate). The doors refuse text this deep
    before decoding it (`REQUEST_MAX_JSON_DEPTH` is at most 200): at this depth it reads back a value Bast wrote
    itself, a cached result or a broker message. A lone surrogate under a key that is repeated, which the value does
    not keep, is not looked for at this depth (Bast never writes one)."""
    value = _reread(data)
    try:
        to_json(value)  # a lone surrogate, or deeper than `dumps` writes
    except (ValueError, PydanticSerializationError):
        pass
    else:
        return value
    raise JSONDecodeError("The text is not valid JSON")  # outside the handler: the error holding the text is not kept


def _reread(data: bytes | bytearray | memoryview | str) -> Any:
    """`data` read by the standard library's decoder with orjson's rules: no `NaN` or `Infinity`, an integer past
    64 bits as a float, a number too large for a float refused, strict UTF-8, the last of a repeated key winning.
    Faster than walking the value pydantic_core decoded, and it reads the text: a number under a repeated key is
    still read. pydantic_core refused `data` only for its depth, and the decoder's own grammar refuses what is not
    JSON."""
    try:
        text = data if isinstance(data, str) else bytes(data).decode("utf-8")
        return json.loads(text, parse_constant=_no_constant, parse_int=_int, parse_float=_float)
    except (ValueError, RecursionError):
        pass
    raise JSONDecodeError("The text is not valid JSON")  # outside the handler: the error holding the text is not kept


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
        reason = "a string is not valid UTF-8" if "surrogates not allowed" in str(exc) else type(exc).__name__
    raise JSONEncodeError(f"Cannot write the value as JSON: {reason}")  # outside the handler: the error naming the
    # character is not kept; the reason names no value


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
    if type(value) is JsonNumber:  # a number read exactly is spelled as the float `loads` reads
        return float(value)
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
    of a second downwards, as `+HH:MM` with the minutes not carried into the hours (`+00:60`). A `time` with a time
    zone is refused, as orjson refused it."""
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
