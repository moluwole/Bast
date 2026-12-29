"""Which action results are object outputs, and the GraphQL type name a class asks for.

An object output is a class whose instances an action may return as a typed result: a Pydantic model
(not a Bast `Model`, not a `RootModel`), a dataclass, or a TypedDict. Every door reads its fields; the
GraphQL door gives it a named object type.

This module imports no engine: it is the kernel's view of object outputs.
"""

import inspect
import keyword
import logging
import re
import sys
import types
import typing
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, fields, is_dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from functools import partial
from typing import TYPE_CHECKING, Annotated, Any, Final, Literal, cast
from uuid import UUID

# Pydantic's own collector of a class's decorators (`serializes_itself`), the one private module of Pydantic that Bast takes.
# Imported here, not on use: should a release of Pydantic move it, Bast does not start, where a later failure, or a rule of
# our own that finds less than Pydantic, would send a value that a serializer masks.
from pydantic._internal._decorators import DecoratorInfos
from pydantic_core import PydanticSerializationError, PydanticSerializationUnexpectedValue

from bast._lazy import is_model_class, offset_page_class, page_class
from bast.errors import ConfigurationError

if TYPE_CHECKING:
    from pydantic import BaseModel

logger = logging.getLogger(__name__)

_GRAPHQL_NAME: Final = re.compile(r"[_A-Za-z][_0-9A-Za-z]*")


def valid_graphql_name(name: str) -> bool:
    """Whether `name` is a GraphQL name a type may take: letters, digits and underscores, not starting with a
    digit nor with `__` (reserved for introspection)."""
    return bool(_GRAPHQL_NAME.fullmatch(name)) and not name.startswith("__")


def graphql_name[C: type](
    name: str | None = None, *, page: str | None = None, offset_page: str | None = None
) -> Callable[[C], C]:
    """A class decorator naming the GraphQL types a result class becomes: `@graphql_name("CreateProjectResult")`.

    `name` is the class's own type (without it, the class's name). `page` and `offset_page` are the types of a
    `Page` and an `OffsetPage` of it; they are for result classes only, not a Bast model nor an enum. Give at least
    one. `ConfigurationError` when one is not a string, or not a GraphQL name (see `valid_graphql_name`): a typo is
    refused here rather than turning the class into `JSON`."""
    given: dict[str, str] = {}
    for attribute, argument, value in (
        ("__bast_graphql_name__", "", name),
        ("__bast_graphql_page_name__", "page=", page),
        ("__bast_graphql_offset_page_name__", "offset_page=", offset_page),
    ):
        if value is not None:
            _check_graphql_name(argument, value)
            given[attribute] = value
    if not given:
        raise ConfigurationError("graphql_name takes at least one name: the type's own, page= or offset_page=")

    def decorate(cls: C) -> C:
        if (page is not None or offset_page is not None) and (is_model_class(cls) or issubclass(cls, Enum)):
            raise ConfigurationError(
                f"graphql_name(page=, offset_page=) names the pages of a result class, and {cls.__qualname__} is not one "
                "(a Pydantic model, a dataclass or a TypedDict)"
            )
        for attribute, value in given.items():
            setattr(cls, attribute, value)
        return cls

    return decorate


def _check_graphql_name(argument: str, value: object) -> None:
    """`ConfigurationError`, naming the `argument` of `graphql_name`, when `value` is not a GraphQL name."""
    if not isinstance(value, str):
        raise ConfigurationError(f"graphql_name takes the type name as a string, got {argument}{value!r}")
    if not valid_graphql_name(value):
        raise ConfigurationError(
            f"graphql_name takes a GraphQL name (letters, digits and underscores, not starting with a digit "
            f"nor with '__'), got {argument}{value!r}"
        )


def is_typeddict(tp: Any) -> bool:
    """`typing.is_typeddict`, also for `typing_extensions.TypedDict` classes (a different class on
    some Pythons): both are `dict` subclasses that know their required keys."""
    return isinstance(tp, type) and issubclass(tp, dict) and hasattr(cast(object, tp), "__required_keys__")


def is_object_output(tp: Any) -> bool:
    """Whether `tp` is an object output class: a Pydantic model that is not a Bast model nor a
    `RootModel`, a dataclass (not a `Page` nor an `OffsetPage`, which every door shows as a page), or a TypedDict. A class
    only, never an instance or a generic alias."""
    if not isinstance(tp, type):
        return False
    if is_model_class(tp) or _is_page(tp):
        return False
    if is_typeddict(tp) or is_dataclass(tp):
        return True
    from pydantic import BaseModel, RootModel  # lazy: the kernel's import of this module costs nothing

    return issubclass(tp, BaseModel) and not issubclass(tp, RootModel)


def _is_page(tp: Any) -> bool:
    """Whether `tp` is a `Page` or an `OffsetPage` (bare or of a model): each door shows it as a page."""
    for page in (page_class(), offset_page_class()):
        if page is not None and (tp is page or typing.get_origin(tp) is page):
            return True
    return False


def contains_object_output(tp: Any) -> bool:
    """Whether a result declared `tp` is written by its declared type: the annotation mentions an object output class at its
    root, in a union, in `Annotated`, in a PEP 695 type alias's value, or in the arguments of `list`, `tuple`, `dict` and
    other generics; or a `TypedDict` that hides a key sits in it in any other form (`_hides_by_type_alone`). A `Page` and a
    Bast model are not looked into: they render as they always have."""
    return _contains_object_output(tp, set()) or _hides_by_type_alone(tp)


def _contains_object_output(tp: Any, aliases: set[int]) -> bool:
    if is_object_output(tp):
        return True
    if is_model_class(tp) or _is_page(tp) or typing.get_origin(tp) is Literal:
        return False
    if isinstance(tp, typing.TypeAliasType):
        if id(tp) in aliases:  # a recursive alias: its value is being looked into already
            return False
        aliases.add(id(tp))
        return _contains_object_output(tp.__value__, aliases)
    if typing.get_origin(tp) is typing.Annotated:
        return _contains_object_output(typing.get_args(tp)[0], aliases)
    return any(_contains_object_output(arg, aliases) for arg in typing.get_args(tp))


def _hides_by_type_alone(tp: Any) -> bool:
    """Whether a `TypedDict` in `tp` hides a key and every other part of `tp` is known to be safe (`_is_safe`). Its value is
    a plain dict, which does not know its hidden keys: only the declared type can hide them. The value of any other class
    hides its own, and may hide more than its declared type says, so a result that holds one is written as it always was."""
    reached: set[tuple[Any, bool]] = set()
    return _is_safe(tp, (), reached) and any(_hides_a_key(named) for named, _ in reached if is_typeddict(named))


_SAFE: Final = (str, int, float, bool, bytes, type(None), date, datetime, time, timedelta, Decimal, UUID)
"""Plain values. Pydantic refuses any other value where one of these is declared. Where a `Literal` or a `Sequence` is, it
writes what it is given by guessing, so they are not here."""
_SAFE_CONTAINERS: Final = (list, tuple, dict, Mapping, typing.Union, types.UnionType)


def _is_safe(tp: Any, filled: tuple[Any, ...], reached: set[tuple[Any, bool]]) -> bool:
    """Whether a value declared `tp` shows no more when written by that type than as it is: every part is exactly one of the
    types named here, never a subclass, nor a type that is not known. `filled` are the type variables that stand for an
    argument (looked into where it is given); `reached` collects the classes and aliases, each with whether it had any."""
    if tp is None or any(tp is known for known in (*_SAFE, *filled)):
        return True
    origin, args = typing.get_origin(tp), typing.get_args(tp)
    if origin is Annotated:
        return all(map(_is_note, tp.__metadata__)) and _is_safe(args[0], filled, reached)
    if not all(_is_safe(arg, filled, reached) for arg in args if arg is not Ellipsis):
        return False
    if args and (origin in _SAFE_CONTAINERS or _is_page(tp)):
        return True
    named: Any = tp if origin is None else origin
    parts = _declared_parts(named)
    if parts is None:
        return False
    if (named, bool(args)) in reached:  # looked into already, or a recursive type
        return True
    reached.add((named, bool(args)))
    variables = getattr(named, "__parameters__", ())
    return all(_is_safe(part, variables if args else (), reached) for part in parts)


def _is_note(metadata: Any) -> bool:
    """Whether an `Annotated` item cannot change how Pydantic writes the value, but by hiding it: a `Field`, a limit, text."""
    from pydantic.fields import FieldInfo

    if type(metadata) is FieldInfo:
        return metadata.discriminator is None
    return type(metadata) is str or type(metadata).__module__ == "annotated_types"


def _declared_parts(named: Any) -> list[Any] | None:
    """The types that a type alias, a `NewType`, a `TypedDict` or a `NamedTuple` is made of. None for anything else, for a
    class that says itself how it is written, and for one with an annotation that is missing or cannot be read."""
    if hasattr(named, "__get_pydantic_core_schema__"):
        return None
    if isinstance(named, typing.NewType):
        return [named.__supertype__]
    try:
        if is_type_alias(named):
            return [named.__value__]
        if is_typeddict(named) and not _is_customized(named):
            return [strip_qualifiers(hint) for hint in typing.get_type_hints(named, include_extras=True).values()]
        if _is_named_tuple(named):
            hints = typing.get_type_hints(named, include_extras=True)
            return [hints[name] for name in named._fields]
    except Exception:  # noqa: BLE001  (a KeyError, a NameError, or whatever evaluating an annotation raises)
        pass
    return None


def _is_named_tuple(tp: Any) -> bool:
    return isinstance(tp, type) and issubclass(tp, tuple) and hasattr(cast(object, tp), "_fields")


def _is_customized(cls: Any) -> bool:
    """Whether the `TypedDict` `cls`, or one it extends, holds anything but its keys (a setting or a serializer for
    Pydantic, a method), takes keys that it does not declare, or extends a generic one by another type than its own
    variables (`Row[int]`): the keys it inherits then name a variable that is filled already."""
    from typing_extensions import NoExtraItems  # lazy: comes with Pydantic, which the kernel imports on use

    if getattr(cls, "__closed__", None) or getattr(cls, "__extra_items__", NoExtraItems) is not NoExtraItems:
        return True
    if any(name.startswith("__pydantic") or not name.startswith("__") for name in cast(dict[str, Any], vars(cls))):
        return True
    for base in types.get_original_bases(cls):
        parent, args = typing.get_origin(base) or base, typing.get_args(base)
        if is_typeddict(parent) and (args and args != parent.__parameters__ or _is_customized(parent)):
            return True
    return False


def _hides_a_key(cls: Any) -> bool:
    return any(item.excluded or item.exclude_if is not None for item in object_fields(cls) or [])


def is_type_alias(tp: Any) -> bool:
    """Whether `tp` is a type alias (`type X = ...`), made by `typing` or by `typing_extensions` (`JsonValue`): two
    classes, on Pythons before 3.14."""
    from typing_extensions import TypeAliasType  # lazy: comes with Pydantic, which the kernel imports on use

    return isinstance(tp, typing.TypeAliasType | TypeAliasType)


@dataclass(frozen=True, slots=True)
class ObjectField:
    """One field of an object output class, as Pydantic dumps it: its name, its annotation (without
    `Required`, `NotRequired` or `ReadOnly`; `Annotated` kept), whether it may be missing (a TypedDict key
    that is not required), its Pydantic field info (a `FieldInfo`, a computed field's `ComputedFieldInfo`, or
    None) and whether it is a computed field."""

    name: str
    annotation: Any
    may_be_missing: bool
    info: Any
    computed: bool = False

    @property
    def excluded(self) -> bool:
        """Whether Pydantic always leaves the field out of a dump (`exclude=True`)."""
        return self.info is not None and getattr(self.info, "exclude", None) is True

    @property
    def exclude_if(self) -> Callable[[Any], bool] | None:
        """The field's `exclude_if`: Pydantic leaves it out of a dump whenever this says so of its value."""
        return None if self.info is None else getattr(self.info, "exclude_if", None)


_QUALIFIERS: Final = ("Required", "NotRequired", "ReadOnly")


def strip_qualifiers(tp: Any) -> Any:
    """`tp` without the TypedDict qualifiers `Required`, `NotRequired` and `ReadOnly` (also inside `Annotated`)."""
    while True:
        origin = typing.get_origin(tp)
        if getattr(origin, "_name", None) in _QUALIFIERS:
            tp = typing.get_args(tp)[0]
        elif origin is Annotated and getattr(typing.get_origin(typing.get_args(tp)[0]), "_name", None) in _QUALIFIERS:
            inner = typing.get_args(tp)[0]
            tp = Annotated[(strip_qualifiers(inner), *tp.__metadata__)]  # pyright: ignore[reportUnknownMemberType]
        else:
            return tp


def _qualifier(tp: Any) -> str | None:
    """`Required` or `NotRequired` when the annotation of a TypedDict key says so (through `Annotated` and
    `ReadOnly`), else None."""
    while True:
        origin = typing.get_origin(tp)
        name = getattr(origin, "_name", None)
        if name in ("Required", "NotRequired"):
            return cast(str, name)
        if name == "ReadOnly" or origin is Annotated:
            tp = typing.get_args(tp)[0]
            continue
        return None


def typeddict_required_keys(cls: type, hints: dict[str, Any]) -> frozenset[str]:
    """The required keys of the TypedDict `cls`, whose resolved annotations (`get_type_hints(...,
    include_extras=True)`) are `hints`: `__required_keys__`, corrected by each key's own `Required` or
    `NotRequired`. Under `from __future__ import annotations` the class cannot see those (its annotations are
    strings when it is made), so `__required_keys__` alone lists a `NotRequired` key of a total class."""
    required = set(getattr(cls, "__required_keys__", hints))
    for name, annotation in hints.items():
        qualifier = _qualifier(annotation)
        if qualifier == "NotRequired":
            required.discard(name)
        elif qualifier == "Required":
            required.add(name)
    return frozenset(required)


def _field_info(annotation: Any, default: Any) -> Any:
    """The Pydantic `FieldInfo` Pydantic builds for a dataclass field or a TypedDict key: from `Field(...)`
    in its `Annotated` metadata and its default; None when neither gives one."""
    from pydantic.fields import FieldInfo
    from pydantic_core import PydanticUndefined

    annotated = typing.get_origin(annotation) is Annotated and any(
        isinstance(item, FieldInfo) for item in annotation.__metadata__
    )
    if not annotated and not isinstance(default, FieldInfo):
        return None
    return FieldInfo.from_annotated_attribute(annotation, default if isinstance(default, FieldInfo) else PydanticUndefined)


def _is_type(value: Any) -> bool:
    return isinstance(value, type) or typing.get_origin(value) is not None


def _dataclass_types(cls: type) -> dict[str, Any]:
    """The type of each field of the dataclass `cls`, as Pydantic reads it: the one its field holds, in the names of the
    nearest dataclass that annotates it. `get_type_hints(cls)` gives the nearest annotation, which may be of a class that
    adds no field (a mix-in or a child with no decorator) or of a field that another parent replaced."""
    left = {item.name: item.type for item in fields(cast(Any, cls))}
    found: dict[str, Any] = {}
    for base in cls.__mro__:
        if not is_dataclass(cast(Any, base)):
            continue
        own = {name: left.pop(name) for name in inspect.get_annotations(base) if name in left}
        if own:
            # A stand-in class, so that `get_type_hints` reads these types and not the annotations of `base`.
            holder = type(base.__name__, (), {"__annotations__": own, "__module__": base.__module__})
            names = {**vars(base), **{param.__name__: param for param in getattr(base, "__type_params__", ())}}
            module = getattr(sys.modules.get(base.__module__), "__dict__", {})
            # The names of the class body win, as for Pydantic, but not a field's default that is no type: a field may be
            # named as its type (`date: "date | None" = None`).
            defaults = {item.name for item in fields(base)}
            body = {name: value for name, value in names.items() if name not in defaults or _is_type(value)}
            found |= typing.get_type_hints(holder, names, {**module, **body}, include_extras=True)
    return {**left, **found}


def object_fields(cls: Any) -> list[ObjectField] | None:
    """The fields of an object output class, as Pydantic dumps them (excluded ones included: see
    `ObjectField.excluded`): a Pydantic model's fields then its computed fields, a dataclass's fields, a
    TypedDict's keys (a key not required, by `NotRequired` or `total=False`, may be missing). None for a
    dataclass or TypedDict whose annotations cannot be resolved."""
    from pydantic import BaseModel  # lazy: the kernel's import of this module costs nothing

    if isinstance(cls, type) and issubclass(cls, BaseModel):
        found = [ObjectField(name, info.annotation, False, info) for name, info in cls.model_fields.items()]
        computed = cls.model_computed_fields.items()
        return found + [ObjectField(name, info.return_type, False, info, computed=True) for name, info in computed]
    plain = cast(type, cls)
    a_dataclass = is_dataclass(cast(Any, cls))
    try:
        hints = typing.get_type_hints(plain, include_extras=True)
        if a_dataclass:
            hints = _dataclass_types(plain)
    except Exception:  # noqa: BLE001  (a forward reference that names nothing, an annotation that is not a type)
        return None
    if a_dataclass:
        # A Pydantic dataclass's own. A standard child has none: `getattr` would find its parent's, which does not say what
        # the child marks.
        known = cast(dict[str, Any], vars(plain).get("__pydantic_fields__") or {})
        return [
            ObjectField(item.name, hints[item.name], False,
                        known.get(item.name) or _field_info(hints[item.name], item.default))
            for item in fields(cast(Any, plain))
        ]
    required = typeddict_required_keys(plain, hints)
    return [
        ObjectField(name, strip_qualifiers(annotation), name not in required, _field_info(strip_qualifiers(annotation), None))
        for name, annotation in hints.items()
    ]


# --- a serializer of the app's own, anywhere in a return type ------------------------------------------


LIBRARY_WRITERS: Final = frozenset(
    {
        "pydantic._internal._generate_schema.GenerateSchema._ip_schema.<locals>.ser_ip",
        "pydantic._internal._generate_schema.GenerateSchema._mapping_schema.<locals>.<lambda>",
        "pydantic._internal._generate_schema.GenerateSchema._path_schema.<locals>.ser_path",
        "pydantic._internal._serializers.serialize_sequence_via_list",
        "pydantic.functional_validators.InstanceOf.__get_pydantic_core_schema__.<locals>.<lambda>",
        "pydantic.functional_validators.SkipValidation.__get_pydantic_core_schema__.<locals>.<lambda>",
        "pydantic.networks._BaseMultiHostUrl.serialize_url",
        "pydantic.networks._BaseUrl.serialize_url",
        "pydantic.types.EncodedBytes.encode",
        "pydantic.types.EncodedStr.encode_str",
        "pydantic.types.ImportString._serialize",
        "pydantic.types._serialize_secret",
        "pydantic.types._serialize_secret_field",
        "bast.models.base.Model.__get_pydantic_core_schema__.<locals>.record_json",
        "bast.types.bigint_text",
    }
)
"""The functions that Pydantic writes its own types with (tests/test_masked_returns.py pins them), and Bast its own: every
door writes those types already. Any other function counts as the app's (`app_serializer`)."""
_CLASSES: Final = ("model", "dataclass")
_LOOSE: Final = ("any", "is-instance", "is-subclass", "callable", "function-plain")
"""The kinds of schema that say nothing of how a value is written: Pydantic then writes it as it guesses."""
_JSON_ONLY: Final = ("json", "json-unless-none")

type _Schema = dict[str, Any]


def writer_name(function: Any) -> str:
    """The name that `LIBRARY_WRITERS` knows a serializer's function by."""
    return f"{getattr(function, '__module__', None)}.{getattr(function, '__qualname__', None)}"


def _is_library(node: _Schema, function: Any) -> bool:
    """Whether `function` writes `node` for Pydantic or for Bast, and runs no code of the app's."""
    if writer_name(function) in LIBRARY_WRITERS:
        encoder = getattr(getattr(function, "__self__", None), "encoder", None)  # of `EncodedStr` and `EncodedBytes`
        return encoder is None or str(getattr(encoder, "__module__", "")).startswith("pydantic.")
    if function is int:  # Pydantic's `ByteSize`
        return writer_name(node.get("function", {}).get("function")) == "pydantic.types.ByteSize._validate"
    # Pydantic's `re.Pattern`: an `attrgetter`, which has no name.
    return repr(function) == "operator.attrgetter('pattern')" and node["serialization"].get("when_used") == "json"


def _is_written_by_app(node: _Schema) -> bool:
    """Whether a serializer of the app's own writes the core schema `node`."""
    found: Any = node.get("serialization")
    if not isinstance(found, dict):
        return False
    writer = cast(_Schema, found)
    kind = writer.get("type")
    if kind in ("function-plain", "function-wrap"):
        return not _is_library(node, writer["function"])
    if kind == "to-string":  # in JSON mode only: as Pydantic writes a `Fraction`, a `Color` or an address
        return writer.get("when_used", "json-unless-none") not in _JSON_ONLY
    return kind in ("format", "include-exclude-dict", "include-exclude-sequence")


def _is_own_writer(node: _Schema) -> bool:
    """Whether the class that `node` is of writes `node` with its own `model_serializer`."""
    writer, cls = node.get("serialization"), node.get("cls")
    if not isinstance(writer, dict) or not isinstance(cls, type):
        return False
    function = cast(_Schema, writer).get("function")
    return any(function == own.func for own in _decorators(cls).model_serializers.values())


def _nodes(schema: Any, definitions: dict[str, _Schema], enter: Callable[[_Schema], bool]) -> Iterator[_Schema]:
    """Every node that a core schema writes with, once each, the outer before the inner; what `enter` refuses is not looked
    into. A definition is met where it is used, not where Pydantic keeps it. `definitions` collects them."""
    seen: set[int] = set()
    pending: list[Any] = [schema]
    while pending:
        node = pending.pop()
        if isinstance(node, list | tuple):
            pending.extend(cast(list[Any], node))
        elif isinstance(node, dict) and id(cast(object, node)) not in seen:
            found = cast(_Schema, node)
            seen.add(id(found))
            if found.get("type") == "definitions":
                definitions.update({item["ref"]: item for item in found["definitions"]})
                pending.append(found["schema"])
                continue
            yield found
            if enter(found):
                pending.extend(found.values())
                if found.get("type") == "definition-ref":
                    pending.append(definitions.get(found["schema_ref"]))


def app_serializer(tp: Any, *, in_classes: bool = True) -> bool:
    """Whether Pydantic runs a serializer of the app's own where it writes a value declared `tp`, and only the declared type
    knows it: every door then writes the result by that type. It is read in the schema that Pydantic builds of `tp`, so each
    form that Pydantic follows is found.

    An instance of a class writes itself, with the serializers of its class, so a class is looked into only when the type
    says more than the instance knows: a `TypedDict` (its value is a plain dict) and a generic class (`Box[Masked]`). With
    `in_classes=False` no class but a page is looked into, only what is around them.

    `ConfigurationError` when a serializer in `tp` would not apply (`_loses_serializer`), or when Pydantic cannot build the
    schema of a type that is seen to hold one."""
    if any(tp is known for known in _PLAIN) or is_model_class(tp):
        return False
    schema = _schema_of(tp)
    lost = _loses_serializer(tp, {})
    if lost is None and schema is None and _holds_serializer(tp, set()):
        lost = "Pydantic cannot build a schema of the type. Check the names in it, or declare a list, a dict or a class"
    if lost is not None:
        raise ConfigurationError(f"The return type {type_label(tp)} holds a serializer that would not apply: {lost}")

    def enter(node: _Schema) -> bool:
        cls = node.get("cls")
        if node.get("type") not in (*_CLASSES, "typed-dict") or not isinstance(cls, type) or _is_page(cls):
            return True
        if not in_classes:
            return False
        return node["type"] == "typed-dict" or _is_generic(cls)

    found = _nodes(schema, {}, enter)
    return any(_is_written_by_app(node) and (not _is_own_writer(node) or (in_classes and enter(node))) for node in found)


def _is_generic(cls: type) -> bool:
    generic = cast(dict[str, Any], getattr(cls, "__pydantic_generic_metadata__", None) or {})
    return bool(getattr(cls, "__parameters__", ()) or generic.get("args"))


_PLAIN: Final = (*_SAFE, Any, None, object, list, tuple, set, frozenset, dict)


def _schema_of(tp: Any) -> Any:
    """Pydantic's core schema of `tp`; None when it cannot build one. A class that Pydantic does not know is no reason."""
    from pydantic import ConfigDict, TypeAdapter

    for config in (None, ConfigDict(arbitrary_types_allowed=True)):
        try:
            adapter: Any = TypeAdapter(tp, config=config)
            if not adapter.pydantic_complete:
                adapter.rebuild(raise_errors=True)
            return adapter.core_schema
        except Exception:  # noqa: BLE001, S112  (whatever building a schema raises, the app's own hooks included)
            continue
    return None


def _holds_serializer(tp: Any, seen: set[int]) -> bool:
    """Whether a serializer, or a mark that may set one, can be seen in the annotation `tp`, with no help from Pydantic."""
    if id(tp) in seen:
        return False
    seen.add(id(tp))
    if typing.get_origin(tp) is Annotated and any(has_serializer(item) or _is_hook(item) for item in tp.__metadata__):
        return True
    named = typing.get_origin(tp) or tp
    return any(_holds_serializer(part, seen) for part in (*typing.get_args(tp), *(_declared_parts(named) or ())))


def _loses_serializer(tp: Any, seen: dict[int, Any]) -> str | None:
    """Where `tp` holds a serializer that Pydantic drops, and what to write in its place; None when it drops none. Pydantic
    does not look into a class that it does not know (`Collection[Masked]`), an unpacked tuple in an action's return type or
    the bound of a type variable, and `SerializeAsAny` turns its serializer off."""
    from pydantic import PlainSerializer, SerializeAsAny
    from typing_extensions import NoDefault  # lazy: comes with Pydantic; `typing` has it from Python 3.13

    as_any: Any = SerializeAsAny
    if id(tp) in seen:
        return None
    seen[id(tp)] = tp
    named, args = typing.get_origin(tp) or tp, typing.get_args(tp)
    if named is Literal:
        return None
    if isinstance(tp, typing.TypeVar):
        bound, default = cast(Any, tp).__bound__, getattr(tp, "__default__", NoDefault)
        if bound is None or default is not NoDefault or not _runs_serializer(bound):
            return None
        return f"Pydantic does not write a type variable ({tp.__name__}) by its bound. Declare the type itself"
    if (named is typing.Unpack or getattr(tp, "__unpacked__", False)) and any(map(_runs_serializer, args)):
        return "it is in an unpacked tuple. Declare a list, or a tuple with each item written out"
    if named is Annotated:
        marks = cast(tuple[Any, ...], tp.__metadata__)
        last = max((at for at, item in enumerate(marks) if type(item) is as_any), default=None)
        if last is not None and not any(map(has_serializer, marks[last:])):  # a later serializer applies
            if _runs_serializer(Annotated[(args[0], *marks[:last])] if last else args[0]):
                return "SerializeAsAny turns it off. To let it apply, leave it out"
        if any(isinstance(item, PlainSerializer) for item in marks):
            return None  # it writes the whole value, and is given what is in it
        args = args[:1]
    parts = _declared_parts(named) or ()
    if args and isinstance(named, type) and named not in _KNOWN and any(map(_runs_serializer, args)):
        whole = _schema_of(tp)
        if whole is not None and whole.get("type") == "is-instance":
            return f"Pydantic does not know what is in {type_label(named)}. Declare a list, a dict or a Sequence"
    # A variable that `args` fill in is not looked at in the parts: `args` are.
    filled: dict[int, Any] = {id(item): item for item in cast(Any, named).__parameters__} if parts and args else {}
    inside = {**seen, **filled}
    found = (*(_loses_serializer(part, seen) for part in args), *(_loses_serializer(part, inside) for part in parts))
    return next(filter(None, found), None)


_KNOWN: Final = (list, tuple, dict, set, frozenset, types.UnionType)


def _runs_serializer(tp: Any) -> bool:
    """Whether a serializer of the app's writes `tp`, where Pydantic is asked of `tp` alone."""

    def enter(node: _Schema) -> bool:
        cls = node.get("cls")
        return node.get("type") not in _CLASSES or not isinstance(cls, type) or _is_page(cls) or _is_generic(cls)

    schema = _schema_of(tp)
    if schema is None:
        return _holds_serializer(tp, set())
    return any(_is_written_by_app(node) and not _is_own_writer(node) for node in _nodes(schema, {}, enter))


def _is_hook(metadata: Any) -> bool:
    library = str(type(metadata).__module__).partition(".")[0] in ("pydantic", "bast")
    return hasattr(metadata, "__get_pydantic_core_schema__") and not library


# A result that is written by its type only for a serializer in it was written by its instances before. What an
# instance hides is then lost where Pydantic writes it by the fields of another class (a child of the declared one), or field
# by field as it is (a standard dataclass at a loose place, `Any`, or where a record or a `Literal` is declared). So the
# schema that writes such a result is Pydantic's own with a function at each of these places: `_ClassCheck`, `_by_instance`
# and `_only`.


def guarded_schema(schema: Any, write: Callable[[Any], Any]) -> Any:
    """The core schema `schema` with each declared class refusing an object of any other class (`ResultMismatch`), and each
    instance of a class in a loose place, or that a serializer returns, written by `write`, as where no type is
    declared."""
    definitions: dict[str, _Schema] = {}
    for _ in _nodes(schema, definitions, _always):
        pass  # collects the definitions
    loose = {"type": "function-plain", "function": partial(_by_instance, write)}

    def copied(value: Any) -> Any:
        if isinstance(value, list):
            return [copied(item) for item in cast(list[Any], value)]
        if isinstance(value, tuple):
            return tuple(copied(item) for item in cast(tuple[Any, ...], value))
        if not isinstance(value, dict):
            return value
        node = cast(_Schema, value)
        made: _Schema = {key: copied(item) for key, item in node.items()}
        if _is_loose(node):
            return {**made, "serialization": loose}
        if node.get("type") == "literal" and "serialization" not in node:
            return {**made, "serialization": _only(partial(_is_one_of, node["expected"]))}
        if node.get("type") == "is-instance" and is_model_class(node["cls"]) and not _is_written_by_app(node):
            return {**made, "serialization": _only(partial(_is_a, node["cls"]))}
        if _is_function_writer(node):
            made.setdefault("return_schema", {"type": "any", "serialization": loose})
        if _allows_extra(node) and node["type"] == "typed-dict" and "extras_schema" not in node:
            made["extras_schema"] = {"type": "any", "serialization": loose}
        if node.get("type") == "generator" and "serialization" not in node:
            return {**made, "serialization": _as_list(Iterable, made.get("items_schema", {"type": "any", "serialization": loose}))}
        if node.get("type") in ("set", "frozenset") and "serialization" not in node:
            if any(_is_class(item) for item in _nodes(node["items_schema"], definitions, _always)):
                kind = set if node["type"] == "set" else frozenset
                return {**made, "serialization": _as_list(kind, made["items_schema"])}
        if not _is_class(node):
            return made
        outer: _Schema = {"type": "any"}
        if "ref" in made:
            outer["ref"] = made.pop("ref")
        check = _ClassCheck(node["cls"])
        return {**outer, "serialization": {"type": "function-wrap", "function": check, "schema": made}}

    return copied(schema)


def _as_list(kind: type, items: Any) -> _Schema:
    """The serializer that writes a `kind` as a list: a set of instances, since each is written as a dict, which no set can
    hold, and an `Iterable[...]`, since Pydantic alone takes nothing but a generator there. An iterator is refused: a result
    is read more than once (the check before the commit, then the door), and it would be empty the second time."""
    from pydantic import BaseModel

    def listed(value: Any) -> list[Any]:
        if not isinstance(value, kind) or isinstance(value, str | bytes | Mapping | Iterator | BaseModel):
            raise PydanticSerializationUnexpectedValue(f"Expected {kind.__name__}")
        return list(cast(Iterable[Any], value))

    return {"type": "function-plain", "function": listed, "return_schema": {"type": "list", "items_schema": items}}


def _only(is_right: Callable[[Any], bool]) -> _Schema:
    """The serializer of a place that Pydantic checks in JSON mode only (a record) or never (a `Literal`): in Python mode it
    writes whatever object is there. The value is kept as it is, and any other is refused."""

    def kept(value: Any) -> Any:
        if not is_right(value):
            raise PydanticSerializationUnexpectedValue("Expected another value")
        return value

    return {"type": "function-plain", "function": kept}


def _is_a(cls: type, value: Any) -> bool:
    return isinstance(value, cls)


def _is_one_of(expected: list[Any], value: Any) -> bool:
    return (value is None or isinstance(value, str | int | bytes | Enum)) and value in expected


def _always(node: _Schema) -> bool:
    return True


def _is_function_writer(writer: Any) -> bool:
    """Whether `writer` is a serializer function; a validator, of the same types, holds its function in a dict."""
    return writer.get("type") in ("function-plain", "function-wrap") and callable(writer.get("function"))


def _is_replaced(node: _Schema) -> bool:
    """Whether a function writes `node` in place of the schema below it."""
    return cast(_Schema, node.get("serialization") or {}).get("type") == "function-plain"


def _is_class(node: _Schema) -> bool:
    """Whether `node` writes the instances of a class as that class says."""
    cls = node.get("cls")
    if node.get("type") not in _CLASSES or "schema" not in node or not isinstance(cls, type):
        return False
    return not _is_replaced(node) or _is_own_writer(node)


def _is_loose(node: _Schema) -> bool:
    writer = node.get("serialization")
    if isinstance(writer, dict):  # `SerializeAsAny`
        return cast(_Schema, writer) == {"type": "any"}
    if node.get("type") == "json":  # a bare `Json`
        return "schema" not in node
    return node.get("type") in _LOOSE and not _is_function_writer(node)


_OTHER_LEAVES: Final = (Decimal, date, bytearray, complex, re.Pattern)


def _by_instance(write: Callable[[Any], Any], value: Any) -> Any:
    """`value`, found where its type is loose, with each instance of a class in it written by `write`; so is anything not
    known here, which `write` refuses: an iterator too, since a result is read more than once."""
    from bast.serialization import is_plain_leaf  # on use: it imports this module on use

    if value is None or isinstance(value, str | int | float) or is_model_class(type(cast(object, value))):
        return value
    if isinstance(value, dict):
        items = cast(dict[Any, Any], value).items()
        return {_by_instance(write, key): _by_instance(write, item) for key, item in items}
    if isinstance(value, tuple):
        return tuple(_by_instance(write, item) for item in cast(tuple[Any, ...], value))
    if isinstance(value, list | set | frozenset | deque):
        return [_by_instance(write, item) for item in cast(list[Any], value)]
    if isinstance(value, _OTHER_LEAVES) or is_plain_leaf(type(cast(object, value))):
        return cast(Any, value)
    if isinstance(value, Enum):
        return _by_instance(write, value.value)
    return write(value)


def _allows_extra(node: _Schema) -> bool:
    config = cast(_Schema, node.get("config") or {})
    return node.get("extra_behavior") == "allow" or config.get("extra_fields_behavior") == "allow"


class _ClassCheck:
    """The function that writes the instances of the declared class `cls`: it refuses an object of any other class, a child
    too. The fields of `cls` would write it, and show what the other class hides."""

    __slots__ = ("allowed", "cls", "whole")

    def __init__(self, cls: type) -> None:
        self.cls = cls
        self.allowed = (cls, _origin(cls))  # `Box(1)` is a `Box`, also where `Box[int]` is declared
        self.whole = writes_children_whole(cls)

    def __call__(self, value: Any, write: Callable[[Any], Any]) -> Any:
        found: type = type(cast(object, value))
        plain = found.__module__ == "builtins" and not hasattr(value, "__dict__")  # a `str` or a `dict`: Pydantic refuses it
        if found not in self.allowed and not plain:
            # Pydantic writes a real child of a polymorphic class by the child's own fields.
            if not (self.whole and issubclass(found, self.cls) and "__pydantic_serializer__" in vars(found)):
                raise _refused_class(found, self.cls)
        try:
            return write(value)
        except PydanticSerializationError as exc:
            from bast.serialization import ResultMismatch  # on use: it imports this module on use

            if isinstance(exc.__cause__, ResultMismatch):
                raise exc.__cause__ from None  # of a class in this one: Pydantic would keep its text alone
            raise


def _origin(cls: Any) -> Any:
    """The generic class that `cls` fills in, for a Pydantic model (`Box` for `Box[int]`); else `cls`."""
    held = cast(dict[str, Any], cast(Any, vars(cls)).get("__pydantic_generic_metadata__") or {})
    return held.get("origin") or cls


def _refused_class(cls: type, declared: type) -> Exception:
    from bast.serialization import ResultMismatch  # on use: it imports this module on use

    return ResultMismatch(
        f"The result holds a {cls.__qualname__} where {declared.__qualname__} is declared, whose fields would show anything that "
        f"{cls.__qualname__} hides. Declare {cls.__qualname__} in the return type, or return a {declared.__qualname__}"
    )


# --- a page of a result class -----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TypedPage:
    """A whole return type that is a page of a result class: `page` (`Page` or `OffsetPage`), `item` (the class of
    its rows) and whether it is declared `| None`."""

    page: type
    item: type
    nullable: bool


def typed_page(tp: Any) -> TypedPage | None:
    """The page of a result class that the whole return type `tp` is (`Page[Row]`, `OffsetPage[Row]`, or one of them
    `| None`), through `Annotated` and plain type aliases of the page and of the row; None for anything else: a page
    of a Bast model, of a value, of `Row | None` or of a union, a page inside a list or another class (ask of the
    whole type only), a subclass of a page, and a page or row with a serializer of its own (`reshapes`).

    Every door asks this one question, so they show the same pages as typed."""
    found = _named_type(tp)
    nullable = False
    if typing.get_origin(found) in (typing.Union, types.UnionType):
        rest = [arg for arg in typing.get_args(found) if arg is not type(None)]
        if len(rest) != 1:
            return None
        nullable = True
        found = _named_type(rest[0])
    args = typing.get_args(found)
    if not _is_page(found) or len(args) != 1:
        return None
    item = _named_type(args[0])
    return TypedPage(cast(type, typing.get_origin(found)), item, nullable) if is_object_output(item) else None


def _named_type(tp: Any) -> Any:
    """What `tp` names, through `Annotated` and plain type aliases; None when a serializer of its own reshapes it, or
    for an alias that is only itself."""
    seen: set[int] = set()
    while True:
        if typing.get_origin(tp) is Annotated:
            if any(reshapes(item) for item in tp.__metadata__):
                return None
            tp = typing.get_args(tp)[0]
        elif isinstance(tp, typing.TypeAliasType):
            if id(tp) in seen:
                return None
            seen.add(id(tp))
            tp = tp.__value__
        else:
            return tp


def page_fields(found: TypedPage) -> list[ObjectField]:
    """The fields of a typed page, as `object_fields` gives a class's: `items` a list of its row class."""
    hints = typing.get_type_hints(found.page)
    hints["items"] = list[found.item]
    return [ObjectField(item.name, hints[item.name], False, None) for item in fields(found.page)]


def object_field_types(cls: Any) -> list[Any] | None:
    """The annotations of an object class's fields (`object_fields`). None for a dataclass or TypedDict whose
    annotations cannot be resolved: a caller that must be sure what it holds (the cache) then assumes the
    worst."""
    found = object_fields(cls)
    return None if found is None else [item.annotation for item in found]


# --- the shape of a result -------------------------------------------------------------------------

type Check = Callable[[Any], None]
"""Refuses a value that does not have the shape of its declared type (`_Refused`); returns nothing."""


class _Refused(Exception):
    """A value that does not have its declared shape, with where it sits (declared field names and list
    positions only: never a key or anything else of the value)."""

    def __init__(self, expected: str, got: str) -> None:
        super().__init__(expected, got)
        self.expected = expected
        self.got = got
        self.path: list[str] = []


class _Failed(Exception):
    """Raised by a generated checker (`ShapeCheck.fast`): the value does not have its declared shape. It says
    nothing more; the interpreted check (`ShapeCheck.slow`) then finds where, for the message."""


def type_label(tp: Any) -> str:
    """A type as a mismatch message names it: a class by its qualified name, anything else as written."""
    return tp.__qualname__ if isinstance(tp, type) else repr(tp).replace("typing.", "")


# What a typed result must hold, compiled once from its declared type (`_Compiler`) into a plan of these nodes.
# The plan is the one statement of what "matches" means: it is generated into a checker per class (`_generate`,
# the fast predicate every result goes through) and interpreted into closures (`_interpret`, run only once the
# predicate refused a value, to say where).


@dataclass(frozen=True, slots=True)
class _NotNone:
    """Anything but `None` (a leaf: Pydantic's dump checks the rest of it)."""

    label: str


@dataclass(frozen=True, slots=True)
class _Stamp:
    """A `datetime`, `date` or `Decimal` position: anything but `None` here, as `_NotNone`. The scan
    (`ShapeCheck.scan`) also refuses a naive `datetime` (any `datetime`, at a `date`), and a `Decimal` Python
    spells with an exponent: Pydantic's JSON writes one differently from the doors."""

    label: str
    day: bool
    decimal: bool = False


@dataclass(frozen=True, slots=True)
class _Text:
    """A `bytes` position: anything but `None`, and `bytes` there valid UTF-8, the only bytes JSON can hold (REST
    writes them as text). Checked before the commit, so a value no door can write rolls back on GraphQL too, whose
    presenter writes after it."""

    label: str


@dataclass(frozen=True, slots=True)
class _OneOf:
    """One of a `Literal`'s values (Pydantic's Python-mode dump lets any value through there): equal to one, and
    of its type (`True` is not `1`)."""

    values: tuple[Any, ...]
    label: str


@dataclass(frozen=True, slots=True)
class _OrNone:
    """`None`, or a value `inner` accepts."""

    inner: "_Node"


@dataclass(frozen=True, slots=True)
class _IsInstance:
    """An instance of `cls` (a record's position: Pydantic's dump checks the instance only in JSON mode)."""

    cls: type
    label: str


@dataclass(frozen=True, slots=True)
class _Each:
    """An instance of `kind` (`list`, `tuple`, `set` or `frozenset`), each item accepted by `item` (if any)."""

    kind: type
    label: str
    item: "_Node | None"


@dataclass(frozen=True, slots=True)
class _Values:
    """Anything but `None`; when it is a `dict` (Pydantic's dump refused anything else), each value accepted by
    `item`."""

    label: str
    item: "_Node"


@dataclass(frozen=True, slots=True)
class _Object:
    """A value of the object output class `cls`: its `_Plan`."""

    cls: type


type _Node = _NotNone | _Stamp | _Text | _OneOf | _OrNone | _IsInstance | _Each | _Values | _Object


@dataclass(frozen=True, slots=True)
class _Field:
    """A field of an object class that needs more than "not `None`": its further check of a value that is not
    `None`, whether `None` may stand there, its `exclude_if`, whether it may be missing and its label."""

    name: str
    inner: _Node | None
    nullable: bool
    exclude_if: Callable[[Any], bool] | None
    may_be_missing: bool
    label: str


class _Plan:
    """What a value of the object class `cls` must hold, in three kinds of field so the common case is cheap:
    `required` (a TypedDict's keys that must be present, checked at once), `plain` (a value that may not be
    `None` and needs no other check, with its label) and `rest` (anything else). Only the fields a dump sends
    (not `exclude=True`) are here."""

    __slots__ = ("cls", "label", "mapping", "plain", "required", "rest")

    def __init__(self, cls: type, label: str, mapping: bool) -> None:
        self.cls = cls
        self.label = label
        self.mapping = mapping
        self.required: frozenset[str] = frozenset()
        self.plain: list[tuple[str, str]] = []
        self.rest: list[_Field] = []


def shape_check(output_type: Any) -> "ShapeCheck | None":
    """What a typed result must hold beyond what Pydantic's serializer checks (`warnings="error"` refuses a leaf
    of the wrong type, a dict for a model, a tuple for a list, a cycle), compiled once from the declared type
    `output_type`; None when there is nothing to check.

    Pydantic's serializer takes `None` anywhere and a TypedDict without its required keys. This refuses, as
    GraphQL refuses them at a non-null field:

    - `None` where the declared type is not optional (a `NotRequired` key may hold `None`: it is nullable);
    - a TypedDict value missing a required key;
    - anything but a `list` at a `list[...]`, and anything but an instance (a `dict`, for a TypedDict) at an
      object class or a record.

    Only the fields a dump sends are read (not `exclude=True`, not a field its `exclude_if` leaves out), a
    computed field included; a field typed with a PEP 695 type alias is checked as the alias's value. Call it on
    a value Pydantic dumped without a warning: a value holding itself is refused by that dump, never reached
    here."""
    compiler = _Compiler()
    root = compiler.root(output_type)
    if root is None:
        return None
    plans = compiler.plans
    return ShapeCheck(
        output_type, _generate(root, plans, scan=False), _Interpreter(plans).check(root), _generate(root, plans, scan=True)
    )


class ShapeCheck:
    """A compiled `shape_check`: `fast`, a checker generated per class with its field reads inlined (raises
    `_Failed`), and `slow`, the same plan interpreted (raises `_Refused` with where), run only once `fast`
    refused a value, to build the message. Calling it refuses a value that does not match with a
    `ResultMismatch`.

    `scan` is the generated checker that also refuses a naive `datetime` (and any `datetime` at a `date`) and a
    `Decimal` Python spells with an exponent or that is too long written out, raising `_Failed`: a value it passes
    may be written by Pydantic's JSON dump (see `serialization.JsonRenderer`). Unlike `fast`, it may run before Pydantic dumped the value: a value holding
    itself recurses, and anything it raises means "take the other path"."""

    __slots__ = ("fast", "output_type", "scan", "slow")

    def __init__(self, output_type: Any, fast: Callable[[Any], None], slow: Check, scan: Callable[[Any], None]) -> None:
        self.output_type: Any = output_type
        self.fast = fast
        self.slow = slow
        self.scan = scan

    def __call__(self, value: Any) -> None:
        try:
            self.fast(value)
        except _Failed:
            run_check(self.slow, self.output_type, value)
            # Both run one plan, so the interpreted check refuses too; should it not, the value is still refused.
            raise mismatch(self.output_type, type_label(self.output_type), type(value).__qualname__) from None


class _Compiler:
    """Compiles a declared type into its plan: `compile` gives the root node (None: nothing to check) and
    `plans` the plan of every object class it reaches (registered before its fields, so recursive classes end)."""

    def __init__(self) -> None:
        self.plans: dict[type, _Plan] = {}
        self.aliases: set[int] = set()
        """The PEP 695 type aliases whose value is being compiled: one met again inside its own value ends there."""

    def root(self, output_type: Any) -> _Node | None:
        """The node of a whole return type. Only here is a page of a result class looked into (`typed_page`): one
        inside another type is "not `None`", as Pydantic's dump leaves it."""
        found = typed_page(output_type)
        if found is None:
            return self.compile(output_type)
        page = self.object(found.page, page_fields(found))
        return _OrNone(page) if found.nullable else page

    def compile(self, tp: Any) -> _Node | None:  # noqa: C901  (one branch per kind of annotation)
        while typing.get_origin(tp) is Annotated:
            tp = typing.get_args(tp)[0]
        if tp is Any or tp is object or tp is type(None) or tp is None or isinstance(tp, str | typing.ForwardRef | typing.TypeVar):
            return None
        if isinstance(tp, typing.TypeAliasType):
            # Checked as its value. A recursive alias is checked as far as it is not recursive: where it meets
            # itself the check ends (Pydantic's dump still checks the leaves below).
            if id(tp) in self.aliases:
                return None
            self.aliases.add(id(tp))
            try:
                return self.compile(tp.__value__)
            finally:
                self.aliases.discard(id(tp))
        origin = typing.get_origin(tp)
        args = typing.get_args(tp)
        if origin is typing.Union or origin is types.UnionType:
            rest = [arg for arg in args if arg is not type(None)]
            nullable = len(rest) < len(args)
            if len(rest) == 1:
                inner = self.compile(rest[0])
                if not nullable:
                    return inner
                return None if inner is None or isinstance(inner, _NotNone) else _OrNone(inner)

            return None if may_be_null(tp, written=False) else _NotNone(type_label(tp))
        if origin is Literal:
            values = tuple(arg for arg in args if arg is not None)
            check = _OneOf(values, type_label(tp))
            return _OrNone(check) if None in args else check
        if tp is datetime or tp is date:
            return _Stamp(type_label(tp), tp is date)
        if tp is Decimal:
            return _Stamp(type_label(tp), False, decimal=True)
        if tp is bytes:
            return _Text("bytes (UTF-8)")
        if isinstance(tp, type) and is_object_output(tp):
            return self.object(tp)
        if is_model_class(tp):
            return _IsInstance(tp, type_label(tp))
        if origin in (list, set, frozenset) or (origin is tuple and len(args) == 2 and args[1] is Ellipsis):
            item = self.compile(args[0]) if args else None
            return _Each(cast(type, origin), type_label(tp), item)
        if origin is dict and len(args) == 2:
            value = self.compile(args[1])
            return _NotNone(type_label(tp)) if value is None else _Values(type_label(tp), value)
        # Anything else, a generic alias or `typing_extensions`' own alias (`JsonValue`) too: checked for `None` only.
        return None if may_be_null(tp, written=False) else _NotNone(type_label(tp))

    def object(self, cls: type, held: list[ObjectField] | None = None) -> _Object:
        """The node of `cls`, its plan compiled from its fields (`held`, for a page: its class does not say its rows)."""
        if cls in self.plans:
            return _Object(cls)
        mapping = is_typeddict(cls)
        plan = _Plan(cls, type_label(cls), mapping)
        self.plans[cls] = plan
        required: set[str] = set()
        for field in held or object_fields(cls) or ():
            if field.excluded:
                continue
            inner = self.compile(field.annotation)
            nullable = field.may_be_missing or inner is None or isinstance(inner, _OrNone)
            if isinstance(inner, _NotNone):
                inner = None  # "not None" is the field's own check
            elif isinstance(inner, _OrNone):
                inner = inner.inner
            label = type_label(bare(field.annotation))
            if mapping and not field.may_be_missing:
                required.add(field.name)
            if nullable and inner is None:
                continue  # nothing to check
            if not nullable and inner is None and field.exclude_if is None:
                plan.plain.append((field.name, label))
            else:
                plan.rest.append(_Field(field.name, inner, nullable, field.exclude_if, field.may_be_missing, label))
        plan.required = frozenset(required)
        return _Object(cls)


def bare(tp: Any) -> Any:
    """`tp` without its `Annotated` wrappers."""
    while typing.get_origin(tp) is Annotated:
        tp = typing.get_args(tp)[0]
    return tp


type _Given = Mapping[Any, Callable[[], bool]]
"""What each type variable of a generic alias stands for, as whether it may be `null` (`may_be_null`)."""
_NOTHING_GIVEN: Final[_Given] = {}


def may_be_null(tp: Any, *, written: bool = True, given: _Given = _NOTHING_GIVEN, seen: frozenset[int] = frozenset()) -> bool:
    """Whether a result of the type `tp` may be `null`: it allows `None` anywhere but inside a container (`Any`,
    `object`, a union or a `Literal` with `None`, a type alias of one, such as `JsonValue`, an unbound type variable),
    or, unless `written` is False, Bast writes one of its values as `null` (a `RootModel` of such a type, an enum with a
    `None` member): there `None` itself is no value of the type. The GraphQL schema asks the first, the result check
    (`_Compiler`) the second. A type that cannot be read (a name still written as a string) may be. `given` is what the
    type variables of the generic alias being read stand for; `seen` holds the aliases and `RootModel`s being read, for
    one naming itself."""
    tp = bare(tp)
    if tp is None or tp is type(None) or tp is Any or tp is object or isinstance(tp, str | typing.ForwardRef):
        return True
    if isinstance(tp, typing.TypeVar):
        if tp in given:
            return given[tp]()
        limits = tp.__constraints__ or ((tp.__bound__,) if tp.__bound__ is not None else ())
        return not limits or any(may_be_null(limit, written=written) for limit in limits)
    origin = typing.get_origin(tp)
    args = typing.get_args(tp)
    if origin is typing.Union or origin is types.UnionType:
        return any(may_be_null(arg, written=written, given=given, seen=seen) for arg in args)
    if origin is Literal:
        return None in args
    alias: Any = tp if origin is None else origin
    inside = seen | {id(alias)}
    try:  # a type alias: read so, `typing_extensions`' own class of it (`JsonValue`) counts too
        value = getattr(alias, "__value__", alias)
    except Exception:  # noqa: BLE001  (evaluated only now, it names something that does not exist)
        return True
    if value is not alias:
        if id(alias) in seen:
            return False
        # Each argument is read as the place that passes it reads it, not as the alias's own body.
        names = zip(alias.__type_params__, args, strict=False)
        passed = {name: partial(may_be_null, arg, written=written, given=given, seen=seen) for name, arg in names}
        return may_be_null(value, written=written, given=passed, seen=inside)
    if not written or not isinstance(tp, type):
        return False
    if issubclass(tp, Enum):
        return any(member.value is None for member in tp)
    from pydantic import RootModel

    if not issubclass(tp, RootModel) or id(alias) in seen:
        return False
    model = cast(Any, tp)
    resolve_references(model)
    return may_be_null(model.model_fields["root"].annotation, seen=inside)


def resolve_references(model: "type[BaseModel]") -> None:
    """Rebuild an incomplete `model` against its module and the namespace it was defined in; one that cannot be is left as it is."""
    if model.__pydantic_complete__:
        return
    try:
        # `_types_namespace` is private, but the only way to rebuild without Pydantic adding
        # the calling frame's locals (this function's) to the names it resolves. Should a
        # release drop it, the call raises and the fields stay `JSON`: never retried without it.
        model.model_rebuild(raise_errors=False, _types_namespace={})
    except Exception:  # noqa: BLE001  (any error evaluating an annotation: e.g. `NotGeneric[int]`)
        logger.debug("Could not resolve the forward references of %s", model.__qualname__, exc_info=True)


# --- the plan as a generated checker -------------------------------------------------------------------


def _generate(root: _Node, plans: dict[type, _Plan], scan: bool) -> Callable[[Any], None]:
    """The plan as Python source, compiled once: one function per object class, its field reads inlined
    (`v.sku is None or v.qty is None`). It raises `_Failed` where the plan refuses; with `scan`, also at a naive
    `datetime` (any `datetime` at a `date`) and a `Decimal` with an exponent or longer than the limit
    (`serialization.DECIMAL_TEXT_MOST`). Returns the root's function itself (the root class's, when the
    root is one), so a call is one call."""
    names: dict[type, str] = {cls: f"_o{index}" for index, cls in enumerate(plans)}
    constants: dict[str, Any] = {
        "_Failed": _Failed, "_DATETIME": datetime, "_UTC": UTC, "_odd_offset": _odd_offset, "_one_of": _one_of,
        "_BYTES": bytes, "_utf8": _utf8, "_DECIMAL": Decimal,
    }
    lines: list[str] = []

    def constant(value: Any) -> str:
        name = f"_k{len(constants)}"
        constants[name] = value
        return name

    def read(plan: _Plan, name: str) -> str:
        if plan.mapping:
            return f"v[{name!r}]"
        return f"v.{name}" if name.isidentifier() and not keyword.iskeyword(name) else f"getattr(v, {name!r})"

    def effective(node: _Node | None) -> _Node | None:
        """What is left to check of a field's value that is not `None` (its own `None` is checked by the field):
        a `_Stamp` is nothing more without `scan`."""
        return None if isinstance(node, _Stamp) and not scan else node

    def item_check(node: _Node | None) -> _Node | None:
        """What is left to check of an item: an optional `_Stamp` is nothing without `scan`."""
        if not scan and isinstance(node, _OrNone) and isinstance(node.inner, _Stamp):
            return None
        return node

    def emit(node: _Node, var: str, indent: int, depth: int) -> None:
        pad = "    " * indent
        match node:
            case _NotNone():
                lines.append(f"{pad}if {var} is None: raise _Failed")
            case _Stamp(_, day, decimal):
                lines.append(f"{pad}if {var} is None: raise _Failed")
                if scan and decimal:  # `str` (Pydantic's JSON) and `decimal_text` (the doors') differ on it
                    from bast.serialization import DECIMAL_TEXT_MOST  # on use: each module takes the other on use

                    # Inlined, on every request that returns a Decimal: no function of ours, no Decimal method. With
                    # no exponent, `str` is the text written out, so a slice past the limit finds a value too long
                    # (the slow path refuses it), without a call.
                    lines.append(
                        f"{pad}if ({var}.__class__ is _DECIMAL or isinstance({var}, _DECIMAL)) and "
                        f"('E' in (_t := str({var})) or 'e' in _t or _t[{DECIMAL_TEXT_MOST}:]): raise _Failed"
                    )
                elif scan and day:
                    lines.append(f"{pad}if isinstance({var}, _DATETIME): raise _Failed")
                elif scan:
                    lines.append(  # naive, or an offset Pydantic's writer would cut to the minute (UTC: neither)
                        f"{pad}if isinstance({var}, _DATETIME) and {var}.tzinfo is not _UTC and _odd_offset({var}): raise _Failed"
                    )
            case _OrNone(inner):
                lines.append(f"{pad}if {var} is not None:")
                emit(inner, var, indent + 1, depth)
            case _IsInstance(cls):
                lines.append(f"{pad}if not isinstance({var}, {constant(cls)}): raise _Failed")
            case _Text():
                lines.append(f"{pad}if {var} is None: raise _Failed")
                lines.append(f"{pad}if {var}.__class__ is _BYTES and not _utf8({var}): raise _Failed")
            case _OneOf(values):
                lines.append(f"{pad}if not _one_of({var}, {constant(values)}): raise _Failed")
            case _Each(kind, _, item):
                lines.append(f"{pad}if not isinstance({var}, {constant(kind)}): raise _Failed")
                item = item_check(item)
                if item is not None:
                    each = f"_e{depth}"
                    lines.append(f"{pad}for {each} in {var}:")
                    emit(item, each, indent + 1, depth + 1)
            case _Values(_, item):
                lines.append(f"{pad}if {var} is None: raise _Failed")
                item = item_check(item)
                if item is not None:
                    each = f"_e{depth}"
                    lines.append(f"{pad}if isinstance({var}, dict):")
                    lines.append(f"{pad}    for {each} in {var}.values():")
                    emit(item, each, indent + 2, depth + 1)
            case _Object(cls):
                lines.append(f"{pad}{names[cls]}({var})")

    for cls, plan in plans.items():
        lines.append(f"def {names[cls]}(v):")
        kind = "dict" if plan.mapping else constant(cls)
        lines.append(f"    if not isinstance(v, {kind}): raise _Failed")
        if plan.required:
            lines.append(f"    if not {constant(plan.required)} <= v.keys(): raise _Failed")
        plain = [name for name, _ in plan.plain]
        rest: list[_Field] = []
        for field in plan.rest:
            inner = effective(field.inner)
            if inner is None and not field.nullable and not field.may_be_missing and field.exclude_if is None:
                plain.append(field.name)
            elif inner is not None or not (field.nullable or field.may_be_missing):
                rest.append(dataclasses_replace(field, inner))
        if plain:
            lines.append("    if " + " or ".join(f"{read(plan, name)} is None" for name in plain) + ": raise _Failed")
        for field in rest:
            pad = "    "
            if plan.mapping:
                lines.append(f"    if {field.name!r} in v:")
                pad = "        "
            lines.append(f"{pad}x = {read(plan, field.name)}")
            excluded = None if field.exclude_if is None else constant(field.exclude_if)
            if not (field.nullable or field.may_be_missing):
                lines.append(f"{pad}if x is None:")
                lines.append(f"{pad}    if {'True' if excluded is None else f'not {excluded}(x)'}: raise _Failed")
                if field.inner is not None:
                    lines.append(f"{pad}else:")
            elif field.inner is not None:
                lines.append(f"{pad}if x is not None:")
            if field.inner is not None:
                if excluded is not None:
                    lines.append(f"{pad}    if not {excluded}(x):")
                    emit(field.inner, "x", len(pad) // 4 + 2, 0)
                else:
                    emit(field.inner, "x", len(pad) // 4 + 1, 0)
        lines.append("    return None")
    if isinstance(root, _Object):
        entry = names[root.cls]
    else:
        entry = "_root"
        lines.append("def _root(v):")
        emit(root, "v", 1, 0)
        lines.append("    return None")
    filename = "<bast.output_types shape scan>" if scan else "<bast.output_types shape check>"
    exec(compile("\n".join(lines), filename, "exec"), constants)  # noqa: S102  (source built here from the declared type only)
    return cast(Callable[[Any], None], constants[entry])


def dataclasses_replace(field: _Field, inner: _Node | None) -> _Field:
    """`field` with `inner` as its further check."""
    return _Field(field.name, inner, field.nullable, field.exclude_if, field.may_be_missing, field.label)


# --- the plan interpreted, to say where a value is refused ----------------------------------------------


class _Interpreter:
    """The plan as closures that raise `_Refused` with the expected type, the type found and where."""

    def __init__(self, plans: dict[type, _Plan]) -> None:
        self.plans = plans
        self.objects: dict[type, Check] = {}

    def check(self, node: _Node) -> Check:
        match node:
            case _NotNone(label) | _Stamp(label):
                return _not_none(label)
            case _OrNone(inner):
                return _or_none(self.check(inner))
            case _IsInstance(cls, label):
                return _instance(cls, label)
            case _OneOf(values, label):
                return _literal(values, label)
            case _Text(label):
                return _text(label)
            case _Each(kind, label, item):
                return _collection(label, kind, None if item is None else self.check(item))
            case _Values(label, item):
                return _mapping_values(label, self.check(item))
            case _Object(cls):
                return self.object(self.plans[cls])

    def object(self, plan: _Plan) -> Check:
        known = self.objects.get(plan.cls)
        if known is not None:
            return known
        cls, label, mapping, required, plain = plan.cls, plan.label, plan.mapping, plan.required, plan.plain
        rest: list[tuple[_Field, Check | None]] = []

        def check(value: Any) -> None:
            if not (isinstance(value, dict) if mapping else isinstance(value, cls)):
                raise _Refused(label, type(value).__qualname__)
            if mapping and not required <= value.keys():
                name = next(name for name in sorted(required) if name not in value)
                refused = _Refused(f"its required key {name!r}", "no such key")
                refused.path.append(name)
                raise refused
            for name, field_label in plain:
                if (value[name] if mapping else getattr(value, name)) is None:
                    refused = _Refused(field_label, "NoneType")
                    refused.path.append(name)
                    raise refused
            for field, inner in rest:
                if mapping:
                    if field.name not in value:
                        continue  # a required key is present (checked above): this one may be missing
                    item = value[field.name]
                else:
                    item = getattr(value, field.name)
                exclude_if = field.exclude_if
                if item is None:
                    if field.nullable or field.may_be_missing or (exclude_if is not None and exclude_if(item)):
                        continue
                    refused = _Refused(field.label, "NoneType")
                    refused.path.append(field.name)
                    raise refused
                if inner is None or (exclude_if is not None and exclude_if(item)):
                    continue
                try:
                    inner(item)
                except _Refused as refused:
                    refused.path.append(field.name)
                    raise

        self.objects[cls] = check
        rest.extend((field, None if field.inner is None else self.check(field.inner)) for field in plan.rest)
        return check


def _or_none(inner: Check) -> Check:
    def check(value: Any) -> None:
        if value is not None:
            inner(value)

    return check


def _not_none(label: str) -> Check:
    def check(value: Any) -> None:
        if value is None:
            raise _Refused(label, "NoneType")

    return check


def _utf8(value: bytes) -> bool:
    """Whether `value` is valid UTF-8 (ASCII at once; the decode error, which names a byte, never leaves)."""
    if value.isascii():
        return True
    try:
        value.decode()
    except UnicodeDecodeError:
        return False
    return True


def _text(label: str) -> Check:
    def check(value: Any) -> None:
        if value is None or (value.__class__ is bytes and not _utf8(value)):
            raise _Refused(label, type(value).__qualname__)

    return check


def _odd_offset(value: datetime) -> bool:
    """Whether a datetime is naive (no offset) or its UTC offset is not a whole number of minutes: Pydantic's JSON
    writer spells a naive one without `Z` and drops the seconds and microseconds of an offset, so the scan sends
    such a value to the Python-mode path, whose writer does neither."""
    offset = value.utcoffset()
    return offset is None or bool(offset.seconds % 60 or offset.microseconds)


def _one_of(value: Any, values: tuple[Any, ...]) -> bool:
    """Whether `value` is one of a `Literal`'s `values`: equal to one of them and of its type, or, for a `str` or
    `int` value of the literal, of a subclass of it (a `StrEnum` or `IntEnum` member, as Pydantic accepts) that is
    not `bool` (`True` is not `1`)."""
    kind = type(value)  # pyright: ignore[reportUnknownVariableType]
    for item in values:
        base = type(item)  # pyright: ignore[reportUnknownVariableType]
        if kind is base or ((base is str or base is int) and kind is not bool and isinstance(value, base)):
            if value == item:
                return True
    return False


def _literal(values: tuple[Any, ...], label: str) -> Check:
    def check(value: Any) -> None:
        if value is None or not _one_of(value, values):
            raise _Refused(label, type(value).__qualname__)

    return check


def _instance(cls: type, label: str) -> Check:
    def check(value: Any) -> None:
        if not isinstance(value, cls):
            raise _Refused(label, type(value).__qualname__)

    return check


def _collection(label: str, kind: type, item: Check | None) -> Check:
    def check(value: Any) -> None:
        if not isinstance(value, kind):
            raise _Refused(label, type(value).__qualname__)
        if item is None:
            return
        for index, each in enumerate(cast(list[Any], value)):
            try:
                item(each)
            except _Refused as refused:
                refused.path.append(f"[{index}]" if kind is list or kind is tuple else "[]")
                raise

    return check


def _mapping_values(label: str, item: Check) -> Check:
    def check(value: Any) -> None:
        if value is None:
            raise _Refused(label, "NoneType")
        if not isinstance(value, dict):
            return  # Pydantic's dump refused it already
        for each in cast(dict[Any, Any], value).values():
            try:
                item(each)
            except _Refused as refused:
                refused.path.append("[…]")  # never the key: it is the value's
                raise

    return check


def run_check(check: Check, output_type: Any, value: Any) -> None:
    """`check(value)`, its refusal as a `ResultMismatch` naming the declared type, the type expected and the
    type found, and where (field names and list positions)."""
    try:
        check(value)
    except _Refused as refused:
        raise mismatch(output_type, refused.expected, refused.got, refused.path) from None


def mismatch(output_type: Any, expected: str, got: str, path: list[str] | None = None) -> Any:
    """The `ResultMismatch` for a result that does not match `output_type`: types and declared names only."""
    from bast.serialization import ResultMismatch

    where = "".join(f".{step}" if not step.startswith("[") else step for step in reversed(path or [])).lstrip(".")
    at = f" at {where}" if where else ""
    return ResultMismatch(
        f"The result does not match its declared type {type_label(output_type)}: expected {expected}, got {got}{at}"
    )


def locate_mismatch(output_type: Any, value: Any) -> Any:
    """The `ResultMismatch` for `value`, which Pydantic refused to dump as `output_type`: the first position
    whose value Pydantic refuses, found by walking the declared type, named by types and declared names only
    (Pydantic's own message quotes the value). It is the slow path: run only once a dump failed."""
    try:
        found = typed_page(output_type)
        if found is None:
            _locate(output_type, value, set())
        elif value is not None or not found.nullable:
            _locate_in_page(found, value)
    except _Refused as refused:
        return mismatch(output_type, refused.expected, refused.got, refused.path)
    return mismatch(output_type, type_label(output_type), type(value).__qualname__)


def _locate_in_page(found: TypedPage, value: Any) -> None:
    if not isinstance(value, found.page):
        raise _Refused(type_label(found.page), type(value).__qualname__)
    for field in page_fields(found):
        try:
            _locate(field.annotation, getattr(value, field.name), set())
        except _Refused as refused:
            refused.path.append(field.name)
            raise


def _locate(tp: Any, value: Any, seen: set[int]) -> None:  # noqa: C901  (one branch per kind of annotation)
    aliases: set[int] = set()
    while typing.get_origin(tp) is Annotated or (isinstance(tp, typing.TypeAliasType) and id(tp) not in aliases):
        if isinstance(tp, typing.TypeAliasType):
            aliases.add(id(tp))  # an alias whose value is itself ends here
            tp = tp.__value__
        else:
            tp = typing.get_args(tp)[0]
    origin = typing.get_origin(tp)
    args = typing.get_args(tp)
    if origin is typing.Union or origin is types.UnionType:
        rest = [arg for arg in args if arg is not type(None)]
        if value is None and len(rest) < len(args):
            return
        if len(rest) == 1:
            _locate(rest[0], value, seen)
            return
    if isinstance(tp, type) and is_object_output(tp):
        if not (isinstance(value, dict) if is_typeddict(tp) else isinstance(value, tp)):
            raise _Refused(type_label(tp), type(value).__qualname__)
        if id(value) in seen:
            raise _Refused(f"a value that does not hold itself ({type_label(tp)})", f"a {type(value).__qualname__} inside itself")
        seen.add(id(value))
        try:
            for field in object_fields(tp) or ():
                if field.excluded:
                    continue
                if is_typeddict(tp):
                    held = cast(dict[str, Any], value)
                    if field.name not in held:
                        continue
                    item = held[field.name]
                else:
                    item = getattr(value, field.name, None)
                try:
                    _locate(field.annotation, item, seen)
                except _Refused as refused:
                    refused.path.append(field.name)
                    raise
        finally:
            seen.discard(id(value))
        return
    if origin in (list, set, frozenset, tuple) and args and isinstance(value, origin):
        if origin is tuple and not (len(args) == 2 and args[1] is Ellipsis):
            return _leaf_locate(tp, value)
        for index, each in enumerate(cast(list[Any], value)):
            try:
                _locate(args[0], each, seen)
            except _Refused as refused:
                refused.path.append(f"[{index}]" if origin is list or origin is tuple else "[]")
                raise
        return
    if origin is dict and len(args) == 2 and isinstance(value, dict):
        for each in cast(dict[Any, Any], value).values():
            try:
                _locate(args[1], each, seen)
            except _Refused as refused:
                refused.path.append("[…]")
                raise
        return
    _leaf_locate(tp, value)


def _leaf_locate(tp: Any, value: Any) -> None:
    """Refuse `value` (`_Refused`) when Pydantic's serializer for `tp` warns about it."""
    from pydantic import ConfigDict, TypeAdapter

    try:
        adapter: Any = TypeAdapter(tp)
    except Exception:  # noqa: BLE001  (an annotation Pydantic cannot build alone)
        try:
            adapter = TypeAdapter(tp, config=ConfigDict(arbitrary_types_allowed=True))
        except Exception:  # noqa: BLE001
            return
    try:
        adapter.dump_python(value, mode="json", warnings="error")
    except PydanticSerializationError:
        raise _Refused(type_label(tp), type(value).__qualname__) from None
    except Exception:  # noqa: BLE001  (a serializer that fails outright: the leaf is the culprit)
        raise _Refused(type_label(tp), type(value).__qualname__) from None


_MAY_HOLD_RECORDS: Final = "__bast_may_hold_records__"


def may_hold_records(cls: type) -> bool:
    """Whether a Python-mode dump of an instance of the object class `cls` can hold a Bast record (a Pydantic
    dump keeps a record itself): a field typed with a `Model`, `Any`, `object`, an unparameterized container,
    a type variable, or an annotation that cannot be resolved, at any depth through unions, containers and
    other object classes; and anything whose dump the declared fields do not foretell: a class with
    `extra="allow"` (its extra fields are dumped as they are), a custom serializer (`field_serializer`,
    `model_serializer`, `PlainSerializer`, `WrapSerializer`) or `SerializeAsAny` (a subclass's own fields). Decided once per class and kept in the class's own `__dict__` (the class and the
    answer go away together); a class that refuses the attribute is decided on each call."""
    known = cls.__dict__.get(_MAY_HOLD_RECORDS)
    if isinstance(known, bool):
        return known
    found = _holds(cls, set())
    try:
        setattr(cls, _MAY_HOLD_RECORDS, found)
    except (AttributeError, TypeError):
        pass
    return found


def annotation_may_hold_records(tp: Any) -> bool:
    """`may_hold_records` for any annotation (an action's return type), decided on each call: call it once."""
    return _holds(tp, set())


_CONTAINERS: Final = (list, tuple, set, frozenset, dict)


def has_serializer(metadata: Any) -> bool:
    """Whether an `Annotated` item is a serializer of its own (`PlainSerializer`, `WrapSerializer`)."""
    from pydantic import PlainSerializer, WrapSerializer

    return isinstance(metadata, PlainSerializer | WrapSerializer)


def reshapes(metadata: Any) -> bool:
    """Whether an `Annotated` item makes a dump differ from what its type foretells: a serializer of its own,
    `SerializeAsAny` (a subclass's own fields). The one statement of it: `may_hold_records`, the JSON conversion
    (`serialization._Converter`) and the shape scan's reach all follow it."""
    from pydantic import SerializeAsAny

    return has_serializer(metadata) or isinstance(metadata, cast(type, SerializeAsAny))


def _decorators(cls: type) -> DecoratorInfos:
    """The Pydantic decorators of the class `cls`, its own and those it takes from a parent or a mix-in. A Pydantic model or
    dataclass keeps a record of them. A standard dataclass or a `TypedDict` has none (`getattr` may find one parent's, which
    does not know the others'): Pydantic collects them when it builds the serializer, and this asks it the same way."""
    known = cast("DecoratorInfos | None", vars(cls).get("__pydantic_decorators__"))
    return DecoratorInfos.build(cls, replace_wrapped_methods=False) if known is None else known


def serializes_itself(cls: type) -> bool:
    """Whether the class `cls` has a `model_serializer` or a `field_serializer`: its dump is that code's."""
    decorators = _decorators(cls)
    return bool(decorators.model_serializers or decorators.field_serializers)


def _config(cls: type) -> dict[str, Any]:
    return cast(dict[str, Any], getattr(cls, "model_config", None) or getattr(cls, "__pydantic_config__", None) or {})


def writes_children_whole(cls: type) -> bool:
    """Whether a child of `cls` is dumped by its own class where `cls` is declared (`polymorphic_serialization=True`)."""
    return _config(cls).get("polymorphic_serialization") is True


def dump_unforeseen(cls: type) -> bool:
    """Whether the dump of the object class `cls` can hold what its fields' types do not say: a custom serializer's
    output (`serializes_itself`), a child's own fields (`writes_children_whole`) or extra fields (`extra="allow"`)."""
    return serializes_itself(cls) or writes_children_whole(cls) or _config(cls).get("extra") == "allow"


def serialized_fields(cls: type) -> frozenset[str] | None:
    """The names of the fields of `cls` whose dump is a `field_serializer`'s (`"*"`: every field's). None when the whole dump
    is code of the app: a `model_serializer` that does not wrap Pydantic's own."""
    decorators = _decorators(cls)
    writers = list(decorators.model_serializers.values())
    if writers and writers[-1].info.mode != "wrap":  # Pydantic runs the last one
        return None
    return frozenset(name for each in decorators.field_serializers.values() for name in each.info.fields)


def _holds(tp: Any, seen: set[int]) -> bool:  # noqa: C901  (one branch per kind of annotation)
    while typing.get_origin(tp) is Annotated:
        if any(reshapes(item) for item in tp.__metadata__):
            return True
        tp = typing.get_args(tp)[0]
    if tp is Any or tp is object or isinstance(tp, str | typing.ForwardRef | typing.TypeVar | typing.TypeAliasType):
        return True
    if is_model_class(tp):
        return True
    if tp in _CONTAINERS or tp is typing.Union:
        return True  # unparameterized: holds anything
    if isinstance(tp, typing.NewType):
        return _holds(tp.__supertype__, seen)
    if _is_named_tuple(tp):
        parts = _declared_parts(tp)
        return parts is None or any(_holds(part, seen) for part in parts)
    origin = typing.get_origin(tp)
    if is_object_output(origin):
        return True  # a generic class: its own fields may hold one, whatever fills it
    if isinstance(origin, typing.TypeAliasType):
        return True  # a generic type alias, subscripted: as a plain one, assumed to hold one
    if origin is Literal:
        return False
    if isinstance(tp, type) and is_object_output(tp):
        if id(tp) in seen:
            return False
        seen.add(id(tp))
        if dump_unforeseen(tp):
            return True
        found = object_fields(tp)
        if found is None:
            return True
        for field in found:
            metadata = cast(list[Any], getattr(field.info, "metadata", None) or [])
            if any(reshapes(item) for item in metadata) or _holds(field.annotation, seen):
                return True
        return False
    if _is_page(tp):
        return True
    if origin is not None:
        return any(_holds(arg, seen) for arg in typing.get_args(tp) if arg is not Ellipsis)
    from pydantic import BaseModel

    if isinstance(tp, type) and issubclass(tp, BaseModel):  # a RootModel
        return True
    return False
