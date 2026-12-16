"""Which action results are object outputs, and the GraphQL type name a class asks for.

An object output is a class whose instances an action may return as a typed result: a Pydantic model
(not a Bast `Model`, not a `RootModel`), a dataclass, or a TypedDict. Every door reads its fields; the
GraphQL door gives it a named object type.

This module imports no engine: it is the kernel's view of object outputs.
"""

import re
import types
import typing
from collections.abc import Callable
from dataclasses import dataclass, fields, is_dataclass
from typing import Annotated, Any, Final, Literal, cast

from bast._lazy import is_model_class, page_class
from bast.errors import ConfigurationError

_GRAPHQL_NAME: Final = re.compile(r"[_A-Za-z][_0-9A-Za-z]*")


def valid_graphql_name(name: str) -> bool:
    """Whether `name` is a GraphQL name a type may take: letters, digits and underscores, not starting with a
    digit nor with `__` (reserved for introspection)."""
    return bool(_GRAPHQL_NAME.fullmatch(name)) and not name.startswith("__")


def graphql_name[C: type](name: str) -> Callable[[C], C]:
    """A class decorator naming the GraphQL type a result class becomes: `@graphql_name("CreateWarehouseResult")`.

    Without it the type is named after the class. `ConfigurationError` when `name` is not a string, or not a
    GraphQL name (see `valid_graphql_name`): a typo is refused here rather than turning the class into `JSON`."""
    if not isinstance(name, str):  # pyright: ignore[reportUnnecessaryIsInstance]  (a check for untyped callers)
        raise ConfigurationError(f"graphql_name takes the type name as a string, got {name!r}")
    if not valid_graphql_name(name):
        raise ConfigurationError(
            f"graphql_name takes a GraphQL name (letters, digits and underscores, not starting with a digit "
            f"nor with '__'), got {name!r}"
        )

    def decorate(cls: C) -> C:
        setattr(cls, "__bast_graphql_name__", name)  # noqa: B010
        return cls

    return decorate


def is_typeddict(tp: Any) -> bool:
    """`typing.is_typeddict`, also for `typing_extensions.TypedDict` classes (a different class on
    some Pythons): both are `dict` subclasses that know their required keys."""
    return isinstance(tp, type) and issubclass(tp, dict) and hasattr(cast(object, tp), "__required_keys__")


def is_object_output(tp: Any) -> bool:
    """Whether `tp` is an object output class: a Pydantic model that is not a Bast model nor a
    `RootModel`, a dataclass (not a `Page`, which every door shows as a page), or a TypedDict. A class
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
    page = page_class()
    return page is not None and (tp is page or typing.get_origin(tp) is page)


def contains_object_output(tp: Any) -> bool:
    """Whether the annotation `tp` mentions an object output class anywhere: at its root, in a union, in
    `Annotated`, in a PEP 695 type alias's value, or in the arguments of `list`, `tuple`, `dict` and other
    generics. A `Page` and a Bast model are not looked into: they render as they always have."""
    return _contains_object_output(tp, set())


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
    try:
        hints = typing.get_type_hints(plain, include_extras=True)
    except Exception:  # noqa: BLE001  (a forward reference that names nothing, an annotation that is not a type)
        return None
    if is_dataclass(plain):
        known = cast(dict[str, Any], getattr(plain, "__pydantic_fields__", None) or {})  # a Pydantic dataclass's own
        return [
            ObjectField(item.name, hints.get(item.name, item.type), False,
                        known.get(item.name) or _field_info(hints.get(item.name, item.type), item.default))
            for item in fields(plain)
        ]
    required = typeddict_required_keys(cast(type, plain), hints)
    return [
        ObjectField(name, strip_qualifiers(annotation), name not in required, _field_info(strip_qualifiers(annotation), None))
        for name, annotation in hints.items()
    ]


def object_field_types(cls: Any) -> list[Any] | None:
    """The annotations of an object class's fields (`object_fields`). None for a dataclass or TypedDict whose
    annotations cannot be resolved: a caller that must be sure what it holds (the cache) then assumes the
    worst."""
    found = object_fields(cls)
    return None if found is None else [item.annotation for item in found]


# --- the shape of a result -------------------------------------------------------------------------

type Check = Callable[[Any], None]
"""Refuses a value that does not have the shape of its declared type (`ResultMismatch`); returns nothing."""


class _Refused(Exception):
    """A value that does not have its declared shape, with where it sits (declared field names and list
    positions only: never a key or anything else of the value)."""

    def __init__(self, expected: str, got: str) -> None:
        super().__init__(expected, got)
        self.expected = expected
        self.got = got
        self.path: list[str] = []


def type_label(tp: Any) -> str:
    """A type as a mismatch message names it: a class by its qualified name, anything else as written."""
    return tp.__qualname__ if isinstance(tp, type) else repr(tp).replace("typing.", "")


def shape_check(output_type: Any) -> Check | None:
    """What a typed result must hold beyond what Pydantic's serializer checks (`warnings="error"` refuses a leaf
    of the wrong type, a dict for a model, a tuple for a list, a cycle), compiled once from the declared type
    `output_type`; None when there is nothing to check.

    Pydantic's serializer takes `None` anywhere and a TypedDict without its required keys. This refuses, as
    GraphQL refuses them at a non-null field:

    - `None` where the declared type is not optional (a `NotRequired` key may hold `None`: it is nullable);
    - a TypedDict value missing a required key;
    - anything but a `list` at a `list[...]`, and anything but an instance (a mapping, for a TypedDict) at an
      object class.

    Only the fields a dump sends are read (not `exclude=True`, not a field its `exclude_if` leaves out), a
    computed field included. Call it on a value Pydantic dumped without a warning: a value holding itself is
    refused by that dump, never reached here."""
    return _Compiler(output_type).compile(output_type)


class _Compiler:
    def __init__(self, root: Any) -> None:
        self.root = root
        self.objects: dict[type, Check] = {}
        self.labels: dict[tuple[type, str], str] = {}
        self.aliases: set[int] = set()
        """The PEP 695 type aliases whose value is being compiled: one met again inside its own value ends there."""

    def compile(self, tp: Any) -> Check | None:  # noqa: C901  (one branch per kind of annotation)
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
                return None if inner is None else _or_none(inner)
            return None if nullable or Any in rest else _not_none(tp)
        if origin is Literal:
            return None if None in args else _not_none(tp)
        if isinstance(tp, type) and is_object_output(tp):
            return self.object_check(tp)
        if is_model_class(tp):
            return _instance(tp)
        if origin in (list, set, frozenset) or (origin is tuple and len(args) == 2 and args[1] is Ellipsis):
            item = self.compile(args[0]) if args else None
            return _collection(tp, cast(type, origin), item)
        if origin is dict and len(args) == 2:
            value = self.compile(args[1])
            return _not_none(tp) if value is None else _mapping_values(tp, value)
        return _not_none(tp)

    def object_check(self, cls: type) -> Check:
        known = self.objects.get(cls)
        if known is not None:
            return known
        # The fields of the class that need a check, in three kinds, so the common case runs at C speed:
        # `required` (mapping: keys that must be present, checked at once), `plain` (a value that may not be
        # None and needs no other check) and `rest` (anything else).
        mapping = is_typeddict(cls)
        label = type_label(cls)
        required: set[str] = set()
        plain: list[str] = []
        # (name, further check of a value that is not None, whether None may stand there, exclude_if, may be missing)
        rest: list[tuple[str, Check | None, bool, Callable[[Any], bool] | None, bool]] = []

        def check(value: Any) -> None:
            if not (isinstance(value, dict) if mapping else isinstance(value, cls)):
                raise _Refused(label, type(value).__qualname__)
            if mapping and not required <= value.keys():
                name = next(name for name in sorted(required) if name not in value)
                refused = _Refused(f"its required key {name!r}", "no such key")
                refused.path.append(name)
                raise refused
            for name in plain:
                if (value[name] if mapping else getattr(value, name)) is None:
                    refused = _Refused(self.labels[(cls, name)], "NoneType")
                    refused.path.append(name)
                    raise refused
            for name, inner, nullable, exclude_if, may_be_missing in rest:
                if mapping:
                    if name not in value:
                        continue  # a required key is present (checked above): this one may be missing
                    item = value[name]
                else:
                    item = getattr(value, name)
                if item is None:
                    if nullable or may_be_missing or (exclude_if is not None and exclude_if(item)):
                        continue
                    refused = _Refused(self.labels[(cls, name)], "NoneType")
                    refused.path.append(name)
                    raise refused
                if inner is None or (exclude_if is not None and exclude_if(item)):
                    continue
                try:
                    inner(item)
                except _Refused as refused:
                    refused.path.append(name)
                    raise

        self.objects[cls] = check
        for field in object_fields(cls) or ():
            if field.excluded:
                continue
            inner = self.compile(field.annotation)
            nullable = field.may_be_missing or inner is None or getattr(inner, "or_none", False)
            if getattr(inner, "not_none_only", False):
                inner = None
            elif getattr(inner, "or_none", False):
                inner = cast(Any, inner).inner
            self.labels[(cls, field.name)] = type_label(_bare(field.annotation))
            if mapping and not field.may_be_missing:
                required.add(field.name)
            if nullable and inner is None:
                continue  # nothing to check
            if not nullable and inner is None and field.exclude_if is None:
                plain.append(field.name)
            else:
                rest.append((field.name, inner, nullable, field.exclude_if, field.may_be_missing))
        return check


def _bare(tp: Any) -> Any:
    while typing.get_origin(tp) is Annotated:
        tp = typing.get_args(tp)[0]
    return tp


def _or_none(inner: Check) -> Check:
    def check(value: Any) -> None:
        if value is not None:
            inner(value)

    check.or_none = True  # pyright: ignore[reportFunctionMemberAccess]  (read by `_Compiler.object_check`)
    check.inner = inner  # pyright: ignore[reportFunctionMemberAccess]
    return check


def _not_none(tp: Any) -> Check:
    label = type_label(tp)

    def check(value: Any) -> None:
        if value is None:
            raise _Refused(label, "NoneType")

    check.not_none_only = True  # pyright: ignore[reportFunctionMemberAccess]  (read by `_Compiler.object_check`)
    return check


def _instance(cls: type) -> Check:
    """A record's position: Pydantic's dump checks the instance only in JSON mode, this in every mode."""
    label = type_label(cls)

    def check(value: Any) -> None:
        if not isinstance(value, cls):
            raise _Refused(label, type(value).__qualname__)

    return check


def _collection(tp: Any, kind: type, item: Check | None) -> Check:
    label = type_label(tp)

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


def _mapping_values(tp: Any, item: Check) -> Check:
    label = type_label(tp)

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
        _locate(output_type, value, set())
    except _Refused as refused:
        return mismatch(output_type, refused.expected, refused.got, refused.path)
    return mismatch(output_type, type_label(output_type), type(value).__qualname__)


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
    from pydantic_core import PydanticSerializationError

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
    other object classes. Decided once per class and kept in the class's own `__dict__` (the class and the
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


def _holds(tp: Any, seen: set[int]) -> bool:  # noqa: C901  (one branch per kind of annotation)
    while typing.get_origin(tp) is Annotated:
        tp = typing.get_args(tp)[0]
    if tp is Any or tp is object or isinstance(tp, str | typing.ForwardRef | typing.TypeVar | typing.TypeAliasType):
        return True
    if is_model_class(tp):
        return True
    if tp in _CONTAINERS or tp is typing.Union:
        return True  # unparameterized: holds anything
    origin = typing.get_origin(tp)
    if origin is Literal:
        return False
    if isinstance(tp, type) and is_object_output(tp):
        if id(tp) in seen:
            return False
        seen.add(id(tp))
        found = object_field_types(tp)
        return found is None or any(_holds(arg, seen) for arg in found)
    if _is_page(tp):
        return True
    if origin is not None:
        return any(_holds(arg, seen) for arg in typing.get_args(tp) if arg is not Ellipsis)
    from pydantic import BaseModel

    if isinstance(tp, type) and issubclass(tp, BaseModel):  # a RootModel
        return True
    return False
