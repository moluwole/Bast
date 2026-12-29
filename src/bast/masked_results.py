"""A result that holds a serializer of the app's own (`Annotated[str, PlainSerializer(mask)]`) outside an ordinary class.

Only the declared type knows such a serializer, so every door writes the result by that type (`app_serializer`). Two rules
keep what the app masks or hides from being sent another way:

- when the app starts, every type in the return type must be on one list (`_Check`), or the app does not start. A type is on
  the list only where a test shows that its right value is written and any other object is refused
  (tests/test_masked_returns.py);
- when a result is sent, each declared class takes its own instances only (`guarded_schema`).

An ordinary class masks its own fields wherever it is written, so with no serializer around it neither rule applies.
"""

import sys
import types
import typing
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, is_dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from enum import Enum, Flag
from functools import partial
from typing import Annotated, Any, Final, Literal, NoReturn, cast
from uuid import UUID

from pydantic import (
    AfterValidator,
    AllowInfNan,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    PlainSerializer,
    SerializeAsAny,
    Strict,
    StringConstraints,
    TypeAdapter,
    WrapSerializer,
)
from pydantic._internal._decorators import get_callable_return_type
from pydantic._internal._fields import pydantic_general_metadata
from pydantic._internal._forward_ref import PydanticRecursiveRef
from pydantic.types import UuidVersion
from pydantic_core import PydanticSerializationError, PydanticSerializationUnexpectedValue, PydanticUndefined

from bast._lazy import is_model_class
from bast.errors import ConfigurationError
from bast.output_types import (
    PLAIN_TYPES,
    ObjectField,
    decorators_of,
    extra_items,
    has_serializer,
    is_note,
    is_object_output,
    is_page,
    is_type_alias,
    is_typeddict,
    named_tuple_types,
    object_fields,
    type_label,
    writes_children_whole,
)
from bast.serialization import ResultMismatch, always_typed, is_bigint_marker, is_plain_leaf, is_record

_HOOK: Final = "__get_pydantic_core_schema__"
_UNIONS: Final = (typing.Union, types.UnionType)
_ANYTHING: Final = (Any, object, list, tuple, set, frozenset, dict)
_KNOWN: Final = (list, tuple, set, frozenset, dict, Mapping)
_LIMITS: Final = (Strict, StringConstraints, AfterValidator, BeforeValidator)
_GENERAL: Final = type(pydantic_general_metadata())  # the limits of a `Field` or a `condecimal`, such as `max_digits`
_LIMITS_OF: Final[dict[type, tuple[type, ...]]] = {
    type(None): (int, float, Decimal, date),  # a limit that a `conint`, a `confloat`, a `condecimal` or a `condate` leaves out
    AllowInfNan: (float, Decimal),
    UuidVersion: (UUID,),
    _GENERAL: (Decimal,),
}
"""The limits that may stand beside these plain types only."""
_AS_ANY: Final = cast(type, SerializeAsAny)
_DEPTH: Final = 8
"""How often one alias or class may be filled in anew inside itself: past it, the type grows for ever."""


def app_serializer(tp: Any, *, in_classes: bool = True) -> bool:
    """Whether a value declared `tp` holds a serializer of the app's own that only the declared type knows. It may stand in
    the type itself, in a `TypedDict` (its value is a plain dict) or in what fills a generic class (`Box[Masked]`). With
    `in_classes=False` no class but a page is looked into, only what is around them.

    `ConfigurationError` when it does and `tp` holds a type that is not on the list (`_Check`)."""
    if not _Search(rows=not always_typed(tp)).holds(tp):
        return False
    _Check(tp).check(tp, _Place())
    return in_classes or _Search(classes=False).holds(tp)


# --- reading an annotation ----------------------------------------------------------------------------


def _split(tp: Any) -> tuple[Any, tuple[Any, ...]]:
    """The class, alias or form that `tp` names, and what it is filled in with."""
    if isinstance(tp, type):
        held = cast(dict[str, Any], vars(tp).get("__pydantic_generic_metadata__") or {})
        if held.get("args"):
            return tp, tuple(held["args"])  # Pydantic made a class of it, whose fields are filled in already
    return typing.get_origin(tp) or tp, typing.get_args(tp)


def _filled(part: Any, named: Any, args: tuple[Any, ...]) -> Any:
    """`part` of the generic alias or class `named`, with `args` in the place of its type variables."""
    parameters: Any = getattr(named, "__parameters__", ()) or getattr(named, "__type_params__", ())
    if not args or not isinstance(parameters, tuple):
        return part
    if len(cast(tuple[Any, ...], parameters)) == 1 and not isinstance(parameters[0], typing.TypeVar):
        args = (args,)  # a `*Ts` takes them all
    given = list(zip(cast(tuple[Any, ...], parameters), args, strict=False))
    for variable, value in given:
        if part is variable:
            return value
    wanted = getattr(part, "__parameters__", ())
    if not isinstance(wanted, tuple) or not wanted:
        return part
    values: list[Any] = []
    for item in cast(tuple[Any, ...], wanted):
        value = next((value for variable, value in given if item is variable), item)
        values.extend(cast(tuple[Any, ...], value)) if isinstance(value, tuple) else values.append(value)
    return part[tuple(values)]


def _is_name(named: Any) -> bool:
    """Whether `named` is another name for a type: a type alias or a `NewType`."""
    return is_type_alias(named) or isinstance(named, typing.NewType)


def _named_type(named: Any, args: tuple[Any, ...]) -> Any:
    """The type that the alias or `NewType` `named` stands for. A name in quotes is looked up in its module, as Pydantic
    does. Raises whatever evaluating it raises, also for a name that says nothing there."""
    value = named.__supertype__ if isinstance(named, typing.NewType) else named.__value__
    names = vars(sys.modules[named.__module__]) if named.__module__ in sys.modules else {}
    variables = {item.__name__: item for item in getattr(named, "__type_params__", ())}
    held = types.SimpleNamespace(__annotations__={"value": value})
    return _filled(typing.get_type_hints(held, names, variables, include_extras=True)["value"], named, args)


def _fields(named: Any, args: tuple[Any, ...]) -> list[ObjectField] | None:
    """The fields of an object class that are written, filled in with `args`; None when an annotation cannot be read."""
    found = object_fields(named)
    if found is None:
        return None
    if issubclass(named, BaseModel):  # Pydantic takes the marks of the field out of its annotation
        found = [replace(item, annotation=_marked(item.annotation, item.info)) for item in found]
    else:
        found = [replace(item, annotation=_filled(item.annotation, named, args)) for item in found]
        for name, computed in decorators_of(named).computed_fields.items():
            returned = _return_type(computed.func, computed.info.return_type)
            found.append(ObjectField(name, returned, False, computed.info, computed=True))
    return [item for item in found if not item.excluded]


def _marked(annotation: Any, info: Any) -> Any:
    marks = [mark for mark in getattr(info, "metadata", ()) if type(mark) is not _GENERAL]
    if getattr(info, "discriminator", None) is not None:
        marks.append(info)
    return Annotated[(annotation, *marks)] if marks else annotation


def _return_type(function: Any, declared: Any) -> Any:
    """What a serializer or a computed field says that it returns, as Pydantic reads it; `Any` when it does not say."""
    if declared is PydanticUndefined:
        function = getattr(function, "fget", None) or getattr(function, "func", None) or function
        declared = get_callable_return_type(function)
    return Any if declared is PydanticUndefined else declared


def _is_class(named: Any) -> bool:
    """Whether the instances of `named` write themselves, with the serializers of their class (a `TypedDict` has none)."""
    if not isinstance(named, type) or is_page(named) or is_model_class(named) or is_typeddict(named):
        return False
    return is_dataclass(named) or issubclass(named, BaseModel)


# --- whether there is a serializer --------------------------------------------------------------------


class _Search:
    """Looks for a serializer of the app's that only the declared type knows. It looks into every form, on the list or not:
    what is in one that is not on it is refused, not missed. `classes`: whether to look into a `TypedDict` and into what
    fills a generic class. `rows`: whether a `TypedDict` that is not generic counts, which a result that every door writes
    by its type masks already."""

    def __init__(self, *, classes: bool = True, rows: bool = True) -> None:
        self.classes = classes
        self.rows = rows
        self.seen: list[tuple[Any, tuple[Any, ...]]] = []
        self.around: list[Any] = []

    def holds(self, tp: Any) -> bool:
        if isinstance(tp, list):  # the arguments of a `Callable`
            return any(map(self.holds, cast(list[Any], tp)))
        named, args = _split(tp)
        if tp is None or named is Literal or any(tp is known for known in PLAIN_TYPES) or is_model_class(tp):
            return False
        if named is Annotated and args:
            marks = cast(tuple[Any, ...], tp.__metadata__)
            if any(map(has_serializer, marks)) or (any(map(_may_be_apps, marks)) and _runs_app_code(tp)):
                return True
            return self._within(any(type(mark) is _AS_ANY for mark in marks)).holds(args[0])
        if any(named is item[0] and args == item[1] for item in self.seen):
            return False
        if self.around.count(named) > _DEPTH:  # it may grow for ever, but what it is given does not
            return any(map(self.holds, args))
        if args or isinstance(named, type) or _is_name(named):
            self.seen.append((named, args))
        self.around.append(named)
        found = self._inside(tp, named, args)
        self.around.pop()
        return found

    def _inside(self, tp: Any, named: Any, args: tuple[Any, ...]) -> bool:
        if _is_name(named):
            try:
                value = _named_type(named, args)
            except Exception:  # noqa: BLE001  (whatever evaluating it raises)
                return True  # it may name a type with one: `_Check` refuses it
            return any(map(self.holds, (*args, value)))
        if is_typeddict(named):
            if not self.classes:
                return False
            counts = bool(args) or self.rows
            return _loses_a_parents(named) or (counts and (_writes_itself(named) or self._any(args, _fields(named, args))))
        if _is_class(named):
            return self.classes and (any(map(self.holds, args)) or _loses_a_parents(named))
        if _has_app_hook(named) and _runs_app_code(tp):
            return True
        # Pydantic does not look into a class that it does not know (`Collection[Row]`), and writes what it holds as it is.
        unknown = bool(args) and isinstance(named, type) and named not in (*_KNOWN, *_UNIONS) and _is_unknown(tp)
        return any(map(self._within(unknown).holds, (*args, *_parts(named))))

    def _within(self, lost: bool) -> "_Search":
        """What looks into a form: a `TypedDict` in one that does not write it by its type counts, whatever the result."""
        if self.rows or not lost:
            return self
        return _Search(classes=self.classes)

    def _any(self, args: tuple[Any, ...], found: list[ObjectField] | None) -> bool:
        return any(map(self.holds, args if found is None else [item.annotation for item in found]))


def _is_unknown(tp: Any) -> bool:
    schema = _schema_of(tp)
    return schema is not None and schema["type"] == "is-instance"


def _parts(named: Any) -> list[Any]:
    """The types that a form is made of, beside its arguments."""
    if isinstance(named, typing.TypeVar):
        from typing_extensions import NoDefault  # `typing` has it from Python 3.13

        default = getattr(named, "__default__", NoDefault)
        return [item for item in (named.__bound__, *named.__constraints__, default) if item is not NoDefault]
    return named_tuple_types(named)


def _writes_itself(cls: type) -> bool:
    found = decorators_of(cls)
    return bool(found.field_serializers or found.model_serializers)


def _loses_a_parents(named: Any) -> bool:
    """Whether a dataclass or a `TypedDict` fills in a parent with a serializer (`class Row(Base[Masked])`) that a field it
    takes from there does not get: Pydantic does not fill in the fields of a parent."""
    if issubclass(named, BaseModel):
        return False
    own = getattr(named, "__parameters__", ())
    written = [item.annotation for item in object_fields(named) or [] if not item.excluded]
    left = any(variable not in own for annotation in written for variable in _variables(annotation))
    return left and any(_Search().holds(arg) for base in _bases(named) for arg in typing.get_args(base))


def _bases(cls: type) -> Iterator[Any]:
    for base in types.get_original_bases(cls):
        named = typing.get_origin(base) or base
        if is_typeddict(named) or is_dataclass(named):
            yield base
            yield from _bases(cast(type, named))


def _variables(tp: Any) -> tuple[Any, ...]:
    return (tp,) if isinstance(tp, typing.TypeVar) else tuple(getattr(tp, "__parameters__", ()) or ())


def _has_hook(mark: Any) -> bool:
    return hasattr(mark, _HOOK)


def _may_be_apps(mark: Any) -> bool:
    """Whether an `Annotated` item can set a function of the app's: Pydantic's own do only when they are given one."""
    kind: Any = mark if isinstance(mark, type) else type(mark)
    given = (getattr(mark, name, kind) for name in ("encoder", "func"))
    sets = _has_hook(mark) or hasattr(kind, "__iter__")  # one that stands for several marks
    return sets and not is_note(mark) and not (_is_library(kind) and all(map(_is_library, given)))


def _has_app_hook(cls: Any) -> bool:
    """Whether the class `cls` says itself how Pydantic writes it, in code of the app's."""
    owner = next((base for base in cls.__mro__ if _HOOK in vars(base)), None) if isinstance(cls, type) else None
    return owner is not None and not _is_library(owner)


def _is_library(item: Any) -> bool:
    return str(getattr(item, "__module__", "")).partition(".")[0] in ("pydantic", "bast")


def _runs_app_code(tp: Any) -> bool:
    """Whether a function that is not Pydantic's nor Bast's writes a value of `tp`, which holds a mark or a class that sets
    how it is written itself: only the schema that Pydantic builds says so. One that cannot be built may hold one."""
    pending: list[Any] = [_schema_of(tp)]
    if pending == [None]:
        return True
    seen: set[int] = set()
    while pending:
        node = pending.pop()
        if isinstance(node, list | tuple):
            pending.extend(cast(list[Any], node))
        elif isinstance(node, dict) and id(cast(object, node)) not in seen:
            seen.add(id(cast(object, node)))
            found = cast(dict[str, Any], node)
            writer = cast(dict[str, Any], found.get("serialization") or {"type": "any"})
            if writer.get("type") not in ("any", "to-string") and not _is_own(found, writer):
                function = writer.get("function")
                encoder = getattr(getattr(function, "__self__", None), "encoder", None)  # of `EncodedStr`, `EncodedBytes`
                if not _is_library(function) or not (encoder is None or _is_library(encoder)):
                    return True
            if found.get("type") not in ("model", "dataclass"):  # a class masks its own fields
                pending.extend(found.values())
    return False


def _schema_of(tp: Any) -> Any:
    for config in (None, ConfigDict(arbitrary_types_allowed=True)):
        try:
            adapter: Any = TypeAdapter(tp, config=config)
            if not adapter.pydantic_complete:
                adapter.rebuild(raise_errors=True)
            return adapter.core_schema
        except Exception:  # noqa: BLE001, S112  (whatever building a schema raises, the app's own hooks included)
            continue
    return None


# --- the list of types that may stand beside one ------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Place:
    """Where a type stands in the declared one."""

    where: str = ""
    writer: str | None = None
    """How a serializer around the type writes the same value: `plain` (in its place) or `wrap`; None for no serializer."""
    hashed: bool = False
    """In a set or a key, where a class or a list, written as a dict or a list, cannot stand."""
    returned: bool = False
    """In what a serializer returns: what has no type there is written as where no type is declared (`guarded_schema`)."""
    member: bool = False
    """A member of a union, whose serializer may be given a value of its own type only."""

    def inside(self, where: str, *, hashed: bool = False) -> "_Place":
        return replace(self, where=f"{where}{self.where and ' in '}{self.where}", writer=None, hashed=hashed, member=False)


class _Check:
    """The one list of the types that may stand in a return type that holds a serializer. Whatever is not named here is
    refused, so a type that Pydantic adds is too. What is on it:

    - `str`, `int`, `float`, `bool`, `bytes`, `None`, `Decimal`, `UUID`, `date`, `datetime`, `time`, `timedelta`, a `Literal`
      and an `Enum` of plain values;
    - `list`, `dict`, `Mapping`, `tuple`, `set` and `frozenset`, filled in; unions; `Page` and `OffsetPage`;
    - a Bast model;
    - a Pydantic model, a dataclass and a `TypedDict`, whose every field that is written is of a type on the list;
    - `Annotated` with one `PlainSerializer` or `WrapSerializer`, a `Field`, limits (`_LIMITS`, and `_LIMITS_OF` beside the
      type they belong to), a validator that runs before or after, and Bast's `Id`, `Int32` and `AsString` (not `BigInt`);
    - a type alias and a `NewType` of a type on the list.

    One serializer writes each value: a second one is refused."""

    def __init__(self, declared: Any) -> None:
        self.declared = declared
        self.entered: list[tuple[Any, tuple[Any, ...], _Place]] = []
        self.seen: list[tuple[Any, tuple[Any, ...], _Place]] = []

    def refuse(self, what: str, at: _Place, advice: str) -> NoReturn:
        place = f", in {at.where}," if at.where else ""
        filled = [named for named, args, _ in self.entered if is_object_output(named) and any(map(_Search().holds, args))]
        if filled:  # an ordinary class masks its own fields, so the list does not apply to what holds it
            name = _origin(filled[-1]).__name__
            advice += f". Or declare a class with the masked value as its field, and write {name}[Card] for a class Card"
        raise ConfigurationError(
            f"The return type {type_label(self.declared)} holds {what}{place} beside a serializer. A value there could be sent "
            f"without its mask. {advice}"
        )

    def check(self, tp: Any, at: _Place) -> None:
        named, args = _split(tp)
        if named is Annotated and args:
            return self.marked(tp, at)
        if _is_name(named):
            if self.enter(named, args, at):
                try:
                    value = _named_type(named, args)
                except Exception:  # noqa: BLE001  (whatever evaluating it raises)
                    name = getattr(named, "__name__", type_label(named))
                    self.refuse(f"{name}, which cannot be read", at, "Write the types in it without quotes")
                self.check(value, at)
                self.entered.pop()
            return None
        if isinstance(tp, PydanticRecursiveRef):
            return None  # the class that this is in, being looked into
        if named in _UNIONS and args:
            return self.union(args, at)
        if at.writer and is_object_output(named) and decorators_of(cast(type, named)).model_serializers:
            self.refuse_second(tp, at)
        if at.writer == "plain":  # it is given the value as it is, so what the value is made of need not be on the list
            if _Search().holds(tp):
                self.refuse_unrun(at)
            if not at.member:
                return None
        if tp is None or any(tp is known for known in PLAIN_TYPES) or (named is Literal and args) or _is_plain_enum(tp):
            return None
        if at.returned and any(tp is known for known in _ANYTHING):
            return None
        if at.hashed:
            self.refuse(f"{type_label(tp)} in a set or a key", at, "Declare a list")
        if is_model_class(tp):
            return None
        if getattr(tp, "__unpacked__", False):
            self.refuse("an unpacked tuple", at, "Declare a list, or a tuple with each item written out")
        return self.container(tp, named, args, at)

    def container(self, tp: Any, named: Any, args: tuple[Any, ...], at: _Place) -> None:
        if named in (list, set, frozenset) and len(args) == 1:
            return self.check(args[0], at.inside(f"the items of a {named.__name__}", hashed=named is not list))
        if named in (dict, Mapping) and len(args) == 2:
            self.check(args[0], at.inside("the keys of a dict", hashed=True))
            return self.check(args[1], at.inside("the values of a dict"))
        if named is tuple and args:
            if len(args) == 2 and args[1] is Ellipsis:
                return self.check(args[0], at.inside("the items of a tuple"))
            for number, arg in enumerate(args, 1):
                self.check(arg, at.inside(f"item {number} of a tuple"))
            return None
        if is_page(tp) and len(args) == 1:
            return self.check(args[0], at.inside("the items of a page"))
        if is_object_output(named):
            return self.object(tp, named, args, at)
        if named_tuple_types(named) or (isinstance(named, type) and issubclass(named, tuple)):
            self.refuse(type_label(tp), at, "Declare a dataclass, or a tuple with each item written out")
        return self.refuse(
            type_label(tp), at,
            "Declare a list, a dict, a dataclass or a plain type such as str, or put a PlainSerializer on it that returns one",
        )  # fmt: skip

    def marked(self, tp: Any, at: _Place) -> None:
        inner, marks = typing.get_args(tp)[0], cast(tuple[Any, ...], tp.__metadata__)
        for number, mark in enumerate(marks):
            if type(mark) is PlainSerializer or type(mark) is WrapSerializer:
                if at.writer:
                    self.refuse_second(tp, at)
                self.returns(mark.func, mark.return_type, at)
                at = replace(at, writer="plain" if type(mark) is PlainSerializer else "wrap")
            elif not is_note(mark) and type(mark) not in _LIMITS and not _limits(mark, inner):
                if is_bigint_marker(mark):
                    if any(type(later) is PlainSerializer for later in marks[number:]):
                        continue  # which writes the number in its place
                    self.refuse("BigInt", at, "Write Annotated[BigInt, PlainSerializer(str)]")
                name = type_label(mark) if isinstance(mark, type) else type(mark).__name__
                self.refuse(f"{name} on {type_label(inner)}", at, "Leave it out, or put a PlainSerializer in its place")
        self.check(inner, at)

    def returns(self, function: Any, declared: Any, at: _Place) -> None:
        """Checks what the serializer `function` says that it returns: Pydantic writes the returned value by it."""
        found = _return_type(function, declared)
        place = replace(at.inside("what a serializer returns"), returned=True)
        if _Search().holds(found):
            self.refuse("a second serializer", place, "Let the first one return the value that is sent")
        self.check(found, place)

    def refuse_second(self, tp: Any, at: _Place) -> NoReturn:
        self.refuse(f"a second serializer for one value ({type_label(tp)})", at, "Only one may write a value: join them")

    def refuse_unrun(self, at: _Place) -> NoReturn:
        self.refuse(
            "a serializer that is never run, inside what another one writes", at,
            "Leave it out, or make the one around it a WrapSerializer, which writes the inner ones too",
        )  # fmt: skip

    def union(self, members: tuple[Any, ...], at: _Place) -> None:
        """Checks each member, and that a value says which one it is of: Pydantic takes the first that can write it."""
        others = sum(member is not type(None) for member in members) > 1
        for member in members:
            self.check(member, replace(at, member=at.member or others))
        for number, one in enumerate(members):
            for other in members[number + 1 :]:
                if type(None) in (one, other):
                    continue
                common, either = _kinds(one) & _kinds(other), _kinds(one) | _kinds(other)
                if dict in common or ((common or object in either) and (_Search().holds(one) or _Search().holds(other))):
                    self.refuse(
                        f"a union whose value does not say which member it is ({type_label(one)} or {type_label(other)})", at,
                        "Declare a class for each",
                    )  # fmt: skip

    def object(self, tp: Any, named: Any, args: tuple[Any, ...], at: _Place) -> None:
        if not self.enter(named, args, at):
            return
        label = type_label(named)
        found, written = decorators_of(named), _fields(named, args)
        if not _is_pydantics(named):
            self.refuse(f"{label}, which sets its own Pydantic schema", at, "Take the method out, and mark its fields instead")
        if _takes_extra(named):
            self.refuse(f'{label}, which takes extra fields (extra="allow")', at, "Declare the fields")
        if any(item.info.mode == "plain" for item in found.field_validators.values()):
            self.refuse(f"{label}, with a validator in the place of a field's type", at, "Use a validator that runs after")
        if written is None:
            self.refuse(f"{label}, with a field whose type cannot be read", at, "Import the names of its types in its module")
        for own in found.model_serializers.values():
            self.returns(own.func, own.info.return_type, at.inside(label))
            if own.info.mode == "plain":
                if any(map(_Search().holds, (*args, *(item.annotation for item in written if is_typeddict(named))))):
                    self.refuse_unrun(at.inside(label))
                written = []
        for own in found.field_serializers.values():
            self.returns(own.func, own.info.return_type, at.inside(label))
        for item in written:
            writer = next(
                (own.info.mode for own in found.field_serializers.values() if {"*", item.name} & set(own.info.fields)), None
            )
            self.check(item.annotation, _Place(f"{label}.{item.name}", writer, returned=at.returned))
        self.entered.pop()

    def enter(self, named: Any, args: tuple[Any, ...], at: _Place) -> bool:
        """Whether to look into an alias or a class: once for each kind of place, as a type that is not on the list ends the
        check. One that fills itself in with more each time is refused."""
        place = replace(at, where="")
        if any(named is item[0] and (args, place) == item[1:] for item in self.seen):
            return False
        self.seen.append((named, args, place))
        if sum(item[0] is named for item in self.entered) > _DEPTH:
            self.refuse(f"{getattr(named, '__name__', named)}, which grows each time it is filled in", at, "Declare a class")
        self.entered.append((named, args, at))
        return True


def _limits(mark: object, inner: Any) -> bool:
    """Whether `mark` is one that may stand beside the plain type `inner`: it leaves how a value is written as it is."""
    from bast.types import AsString, Id, Int32  # on use: the kernel takes no feature module at import

    own: list[tuple[object, type]] = [(typing.get_args(Id)[1], str), (Int32, int), (AsString, Decimal)]
    if any(type(mark) is type(known) and mark == known and inner is tp for known, tp in own):
        return True
    if type(mark) is _GENERAL and not vars(mark).keys() <= {"max_digits", "decimal_places"}:
        return False  # Pydantic keeps any setting of a field in this one
    return any(inner is tp for tp in _LIMITS_OF.get(type(mark), ()))


def _is_plain_enum(tp: Any) -> bool:
    if not isinstance(tp, type) or not issubclass(tp, Enum) or issubclass(tp, Flag):
        return False  # Pydantic writes a member only, and the value of a `Flag` may be several
    members: type[Enum] = tp
    return len(members) > 0 and is_plain_leaf(members) and not _has_hook(members)


def _is_pydantics(cls: type) -> bool:
    """Whether Pydantic alone says how the object class `cls` is written."""
    if not issubclass(cls, BaseModel):
        return not _has_hook(cls)
    return getattr(getattr(cls, _HOOK), "__func__", None) is cast(Any, BaseModel.__get_pydantic_core_schema__).__func__


def _takes_extra(cls: type) -> bool:
    config = cast(dict[str, Any], getattr(cls, "model_config", None) or getattr(cls, "__pydantic_config__", None) or {})
    return config.get("extra") == "allow" or extra_items(cls)


def _kinds(tp: Any, depth: int = 0) -> set[Any]:
    """The classes whose values a member of a union takes: `object` for one that takes any."""
    named, args = _split(tp)
    if depth > _DEPTH:
        return {object}
    if named is Annotated:
        return _kinds(args[0], depth + 1)
    if _is_name(named):
        return _kinds(_named_type(named, args), depth + 1)
    if named in _UNIONS:
        return {kind for arg in args for kind in _kinds(arg, depth + 1)}
    if named is Literal:
        return {kind for value in args for kind in _kinds(type(value), depth + 1)}
    if tp is None:
        return {type(None)}
    if tp in (int, float, bool):
        return {int}
    if tp in (date, datetime):
        return {date}
    if named is Mapping or is_typeddict(named):
        return {dict}
    if not isinstance(named, type):
        return {object}
    if issubclass(named, Enum):
        return {named, *(base for base in (str, int) if issubclass(named, base))}
    return {_origin(named)}


# --- the check when a result is sent ------------------------------------------------------------------

type _Schema = dict[str, Any]
_LEAVES: Final = (
    "str", "int", "float", "bool", "bytes", "none", "decimal", "uuid", "date", "datetime", "time", "timedelta", "enum",
    "definition-ref",
)  # fmt: skip
_HOLDERS: Final[dict[str, tuple[str, ...]]] = {
    "list": ("items_schema",),
    "set": ("items_schema",),
    "frozenset": ("items_schema",),
    "tuple": ("items_schema",),
    "dict": ("keys_schema", "values_schema"),
    "nullable": ("schema",),
    "union": ("choices",),
    "default": ("schema",),
    "function-before": ("schema",),
    "function-after": ("schema",),
    "function-wrap": ("schema",),
    "model": ("schema",),
    "dataclass": ("schema",),
    "model-fields": ("fields", "computed_fields"),
    "dataclass-args": ("fields", "computed_fields"),
    "typed-dict": ("fields", "computed_fields"),
    "model-field": ("schema",),
    "dataclass-field": ("schema",),
    "typed-dict-field": ("schema",),
    "computed-field": ("return_schema",),
}
"""The kinds of core schema that the types on the list are made of, and the keys that hold more schemas."""
_SAME_VALUE: Final = ("nullable", "default", "function-before", "function-after", "function-wrap")
"""Those whose schema inside is given the same value."""


def guarded_schema(schema: Any, write: Callable[[Any], Any]) -> Any:
    """The core schema `schema` of a type that `_Check` took, with each declared class refusing an object of any other class
    (`ResultMismatch`), each record and `Literal` refusing any other value, and what a serializer returns written by `write`
    where it says no type. `ConfigurationError` for a kind of schema that no type on the list is made of."""
    loose: _Schema = {"type": "any", "serialization": {"type": "function-plain", "function": partial(_loosely, write)}}

    known: dict[str, _Schema] = {}
    made_of: dict[tuple[str, bool, bool], _Schema | None] = {}

    def defined(ref: str, returned: bool, member: bool) -> str:
        """The name of a definition that a place refers to, copied the first time: one that is not written is left out."""
        name, key = f"{ref}{returned and ':returned' or ''}{member and ':member' or ''}", (ref, returned, member)
        if key not in made_of:
            made_of[key] = None
            bare = {name: item for name, item in known[ref].items() if name != "ref"}
            made_of[key] = {**copied(bare, returned, member), "ref": name}
        return name

    def inside(value: Any, returned: bool, member: bool = False) -> Any:
        if isinstance(value, list):
            return [inside(item, returned, member) for item in cast(list[Any], value)]
        if isinstance(value, tuple):  # a member of a union, and its label
            item, label = cast(tuple[Any, Any], value)
            return (copied(item, returned, member), label)
        node = cast(_Schema, value)
        if "type" in node and isinstance(node["type"], str):
            return copied(node, returned, member)
        return {name: copied(item, returned) for name, item in node.items()}  # the fields of a class

    def copied(node: _Schema, returned: bool, member: bool = False) -> _Schema:
        kind, writer = node["type"], cast(_Schema | None, node.get("serialization"))
        if kind == "definitions":
            known.update({item["ref"]: item for item in node["definitions"]})
            return copied(node["schema"], returned, member)
        if node.get("serialization_exclude") is True or node.get("init_only") is True:
            return {**node, "schema": {"type": "any"}}  # it is not written
        named: _Schema = {key: node[key] for key in ("ref",) if key in node}
        if (members := _kept_values(node, writer)) is not None:
            return {**named, "type": "any", "serialization": _only(partial(_is_one_of, members))}
        if writer is not None and writer["type"] in ("function-plain", "function-wrap") and not is_record(node):
            made = {**writer, "return_schema": inside(writer.get("return_schema", {"type": "any"}), True)}
            wraps, own = writer["type"] == "function-wrap", _is_own(node, writer)
            if wraps or (member and not own):  # what its handler writes: the same place, with no serializer
                bare = {key: item for key, item in node.items() if key not in ("serialization", "ref")}
                made["schema"] = inside(writer.get("schema") or bare, returned)
            if member and not own:
                made |= {"type": "function-wrap", "function": _of_its_member(writer["function"], wraps)}
            written: _Schema = {"type": "any", "serialization": made}
            return {**named, **(_only_class(node["cls"], written) if own else written)}
        if returned and kind == "any" and writer is None:
            return {**named, **loose}
        containers = ("list", "tuple", "set", "frozenset", "dict")
        if returned and kind in containers and not any(key in node for key in _HOLDERS[kind]):
            return {**named, **loose}
        if kind == "is-instance" and is_model_class(node.get("cls")):
            return {**node, "serialization": _only(partial(_is_a, node["cls"]))}
        if writer is not None or not (kind in _LEAVES or kind in _HOLDERS or kind == "literal"):
            raise ConfigurationError(
                f"Pydantic writes a type in the result in a way that Bast does not know ({kind}), beside a serializer. Declare "
                "another type there"
            )
        if kind == "definition-ref":
            return {**node, "schema_ref": defined(node["schema_ref"], returned, member)}
        if kind == "literal":
            return {**node, "serialization": _only(partial(_is_one_of, tuple(node["expected"])))}
        parts, member = _HOLDERS.get(kind, ()), kind == "union" or (member and kind in _SAME_VALUE)
        made = {key: inside(item, returned, member) if key in parts else item for key, item in node.items() if key != "ref"}
        return {**named, **(_only_class(node["cls"], made) if kind in ("model", "dataclass") else made)}

    written = copied(schema, False)
    return {"type": "definitions", "schema": written, "definitions": list(made_of.values())} if made_of else written


def _kept_values(node: _Schema, writer: _Schema | None) -> tuple[Any, ...] | None:
    """The members of an enum that a class keeps the values of (`use_enum_values`): Pydantic writes what is there as it is."""
    held = node.get("schema") if node["type"] == "function-after" else None
    if writer is None or held is None or held["type"] != "enum" or not _is_library(writer.get("function", BaseModel)):
        return None
    return tuple(held["members"])


def _of_its_member(function: Callable[..., Any], wraps: bool) -> Callable[..., Any]:
    """The serializer `function` of one member of a union, given a value only if the type of that member can write it.
    Pydantic hands it whatever the union is given, so it could write what the class of another member hides."""

    def written(value: Any, write: Callable[[Any], Any], *info: Any) -> Any:
        write(value)  # raises for any other value, and Pydantic goes on to the next member
        return function(value, write, *info) if wraps else function(value, *info)

    return written


def _loosely(write: Callable[[Any], Any], value: Any) -> Any:
    """`value`, that a serializer returned, with each instance of a class in it written by `write`; so is anything not known
    here, which `write` refuses."""
    kind = type(cast(object, value))
    if value is None or isinstance(value, str | int | float | Decimal | date) or is_model_class(kind) or is_plain_leaf(kind):
        return value
    if isinstance(value, dict):
        items = cast(dict[Any, Any], value).items()
        return {_loosely(write, key): _loosely(write, item) for key, item in items}
    if isinstance(value, list | tuple | set | frozenset):
        return [_loosely(write, item) for item in cast(list[Any], value)]
    return write(value)


def _is_own(node: _Schema, writer: _Schema) -> bool:
    """Whether the class that `node` is of writes `node` with its own `model_serializer`."""
    cls = node.get("cls")
    if node["type"] not in ("model", "dataclass") or not isinstance(cls, type):
        return False
    return any(writer["function"] == own.func for own in decorators_of(cls).model_serializers.values())


def _only_class(cls: type, schema: _Schema) -> _Schema:
    return {"type": "any", "serialization": {"type": "function-wrap", "function": _ClassCheck(cls), "schema": schema}}


def _only(is_right: Callable[[Any], bool]) -> _Schema:
    """The serializer of a place that Pydantic checks in JSON mode only (a record) or never (a `Literal`): in Python mode it
    writes whatever object is there. The value is kept as it is, and any other is refused."""

    def kept(value: Any) -> Any:
        if not is_right(value):
            raise PydanticSerializationUnexpectedValue("Expected another value")
        return value

    return {"type": "function-plain", "function": kept}


def _is_a(cls: type, value: object) -> bool:
    return issubclass(type(value), cls)


def _is_one_of(expected: tuple[Any, ...], value: object) -> bool:
    """Whether `value` is one that a `Literal` declares, or the value of an enum member it declares (`use_enum_values` keeps
    that). Its class is compared first, so no `__eq__` of the app's decides."""
    for item in expected:
        for right in (item, item.value) if isinstance(item, Enum) else (item,):
            if type(value) is type(cast(object, right)) and value == right:
                return True
    return False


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
        # Pydantic writes a real child of a polymorphic class by the child's own fields.
        own = self.whole and issubclass(found, self.cls) and "__pydantic_serializer__" in vars(found)
        if found not in self.allowed and not own:
            name, declared = type_label(found), type_label(self.cls)
            raise ResultMismatch(
                f"The result holds a {name} where {declared} is declared. Only the declared class is sent, so that nothing "
                f"that another one hides is shown. Return a {declared}, or declare {name} in the return type"
            )
        try:
            return write(value)
        except PydanticSerializationError as exc:
            if isinstance(exc.__cause__, ResultMismatch):
                raise exc.__cause__ from None  # of a class in this one: Pydantic would keep its text alone
            raise


def _origin(cls: Any) -> Any:
    """The generic class that `cls` fills in, for a Pydantic model (`Box` for `Box[int]`); else `cls`."""
    held = cast(dict[str, Any], cast(Any, vars(cls)).get("__pydantic_generic_metadata__") or {})
    return held.get("origin") or cls
