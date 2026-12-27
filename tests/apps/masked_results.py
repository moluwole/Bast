"""An app (`database`, `mcp`, `realtime`) whose actions return values that a serializer masks (tests/test_masked_results.py,
17tnw2bwhuc). Every value a client must not see is `LEAK`; each form says what REST writes.

It is built with the `fresh_process` fixture."""
# pyright: reportIncompatibleVariableOverride=false, reportGeneralTypeIssues=false, reportUntypedFunctionDecorator=false

import types
from dataclasses import dataclass, make_dataclass
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Generic, NamedTuple, Optional, TypeVar, TypedDict

import pydantic
from pydantic import BaseModel, ConfigDict, Field, PlainSerializer, RootModel, SerializeAsAny, WrapSerializer, computed_field, field_serializer, model_serializer

from bast import Action, BigInt, Context, Page

T = TypeVar("T")
LEAK: Any = "LEAK"
MASKED = {"value": 1, "token": "***"}
LEFT_OUT = {"value": 1}


def stars(value: Any) -> str:
    return "***"


def wrapped_stars(value: Any, handler: Any) -> str:
    return "***"


def only_value(card: Any) -> dict[str, Any]:
    return {"value": card.value}


Masked = Annotated[str, PlainSerializer(stars)]
WrapMasked = Annotated[str, WrapSerializer(wrapped_stars)]
type MaskedAlias = Annotated[str, PlainSerializer(stars)]
type MaskedAliasOfAlias = list[MaskedAlias]
type MaskedTree = Annotated[str, PlainSerializer(stars)] | list[MaskedTree]
"""A recursive alias."""
type GenericMasked[X] = Annotated[X, PlainSerializer(stars)]


# --- the parents and mix-ins ------------------------------------------------------------------------


@dataclass
class Plain:
    value: int
    token: str


@pydantic.dataclasses.dataclass
class PydanticPlain:
    value: int
    token: str


@pydantic.dataclasses.dataclass
class PydanticMasked:
    value: int
    token: str

    @field_serializer("token")
    def mask(self, value: str) -> str:
        return "***"


class Mask:
    @field_serializer("token")
    def mask(self, value: str) -> str:
        return "***"


class LeaveOut:
    @model_serializer
    def write(self: Any) -> dict[str, Any]:
        return {"value": self.value}


# --- classes with a serializer ----------------------------------------------------------------------


@dataclass
class ByField:
    value: int
    token: str

    @field_serializer("token")
    def mask(self, value: str) -> str:
        return "***"


@dataclass(slots=True)
class BySlots:
    value: int
    token: str

    @field_serializer("token")
    def mask(self, value: str) -> str:
        return "***"


@dataclass
class ByFieldWrap:
    value: int
    token: str

    @field_serializer("token", mode="wrap")
    def mask(self, value: str, handler: Any) -> str:
        return "***"


@dataclass
class ByEveryField:
    value: int
    token: str

    @field_serializer("*")
    def mask(self, value: Any) -> str:
        return "***"


@dataclass
class ByClass:
    value: int
    token: str

    @model_serializer
    def write(self) -> dict[str, Any]:
        return {"value": self.value}


@dataclass
class ByClassWrap:
    value: int
    token: str

    @model_serializer(mode="wrap")
    def write(self, handler: Any) -> dict[str, Any]:
        return {**handler(self), "token": "***"}


@dataclass
class PydanticParentField(PydanticPlain):
    @field_serializer("token")
    def mask(self, value: str) -> str:
        return "***"


@dataclass
class PydanticParentClass(PydanticPlain):
    @model_serializer
    def write(self) -> dict[str, Any]:
        return {"value": self.value}


class PydanticParentUndecorated(PydanticPlain):
    @field_serializer("token")
    def mask(self, value: str) -> str:
        return "***"


@dataclass
class PydanticParentInherits(PydanticMasked):
    pass


@pydantic.dataclasses.dataclass
class PydanticChild(ByField):
    pass


@dataclass
class StandardChild(ByField):
    pass


class UndecoratedChild(ByField):
    pass


class UndecoratedAdds(Plain):
    @field_serializer("token")
    def mask(self, value: str) -> str:
        return "***"


@dataclass
class MixinFirst(Mask, Plain):
    pass


@dataclass
class MixinLast(Plain, Mask):
    pass


@dataclass
class ClassMixin(LeaveOut, Plain):
    pass


@dataclass
class PydanticMixinFirst(Mask, PydanticPlain):
    pass


@dataclass
class PydanticMixinLast(PydanticPlain, Mask):
    pass


class PydanticMixinUndecorated(Mask, PydanticPlain):
    pass


@dataclass
class PydanticThenStandard(PydanticPlain, ByField):
    pass


@dataclass
class PydanticThenPydantic(PydanticPlain, PydanticMasked):
    pass


@dataclass
class StandardThenPydantic(Plain, PydanticMasked):
    pass


@dataclass
class MaskedGeneric(Generic[T]):
    value: T
    token: str

    @field_serializer("token")
    def mask(self, value: str) -> str:
        return "***"


@dataclass
class MaskedGenericChild(MaskedGeneric[int]):
    pass


class Row(TypedDict):
    value: int
    token: str

    @field_serializer("token")  # type: ignore[misc]  (Pydantic reads it, though a type checker allows no method here)
    def mask(self, value: str) -> str:  # pyright: ignore
        return "***"


class ClassRow(TypedDict):
    value: int
    token: str

    @model_serializer  # type: ignore[misc]
    def write(self) -> dict[str, Any]:  # pyright: ignore
        return {"value": self["value"]}  # pyright: ignore


class RowChild(Row):
    pass


# --- classes whose field, or computed field, holds the mark -------------------------------------------


@dataclass
class AnnotatedField:
    value: int
    token: Masked


@dataclass
class AnnotatedWrap:
    value: int
    token: WrapMasked


@dataclass
class AliasField:
    value: int
    token: MaskedAlias


@dataclass
class OptionalAliasField:
    value: int
    token: MaskedAlias | None


class AliasModel(BaseModel):
    value: int
    token: MaskedAlias


class AliasRow(TypedDict):
    value: int
    token: MaskedAlias


class ComputedMasked(BaseModel):
    value: int

    @computed_field
    @property
    def token(self) -> Masked:
        return LEAK


class ComputedReturnType(BaseModel):
    value: int

    @computed_field(return_type=Masked)
    @property
    def token(self) -> Any:
        return LEAK


class ComputedAlias(BaseModel):
    value: int

    @computed_field
    @property
    def token(self) -> MaskedAlias:
        return LEAK


CLASSES: dict[str, tuple[type, Any]] = {
    "by_field": (ByField, MASKED),
    "by_slots": (BySlots, MASKED),
    "by_field_wrap": (ByFieldWrap, MASKED),
    "by_every_field": (ByEveryField, {"value": "***", "token": "***"}),
    "by_class": (ByClass, LEFT_OUT),
    "by_class_wrap": (ByClassWrap, MASKED),
    "pydantic_parent_field": (PydanticParentField, MASKED),
    "pydantic_parent_class": (PydanticParentClass, LEFT_OUT),
    "pydantic_parent_undecorated": (PydanticParentUndecorated, MASKED),
    "pydantic_parent_inherits": (PydanticParentInherits, MASKED),
    "pydantic_child": (PydanticChild, MASKED),
    "standard_child": (StandardChild, MASKED),
    "undecorated_child": (UndecoratedChild, MASKED),
    "undecorated_adds": (UndecoratedAdds, MASKED),
    "mixin_first": (MixinFirst, MASKED),
    "mixin_last": (MixinLast, MASKED),
    "class_mixin": (ClassMixin, LEFT_OUT),
    "pydantic_mixin_first": (PydanticMixinFirst, MASKED),
    "pydantic_mixin_last": (PydanticMixinLast, MASKED),
    "pydantic_mixin_undecorated": (PydanticMixinUndecorated, MASKED),
    "pydantic_then_standard": (PydanticThenStandard, MASKED),
    "pydantic_then_pydantic": (PydanticThenPydantic, MASKED),
    "standard_then_pydantic": (StandardThenPydantic, MASKED),
    "masked_generic": (MaskedGeneric, MASKED),
    "masked_generic_child": (MaskedGenericChild, MASKED),
    "row": (Row, MASKED),
    "class_row": (ClassRow, LEFT_OUT),
    "row_child": (RowChild, MASKED),
}
"""Classes with a `field_serializer` or a `model_serializer`, and what REST writes of `value=1, token=LEAK`."""
MARKED: dict[str, tuple[type, Any]] = {
    "annotated_field": (AnnotatedField, MASKED),
    "annotated_wrap": (AnnotatedWrap, MASKED),
    "alias_field": (AliasField, MASKED),
    "optional_alias_field": (OptionalAliasField, MASKED),
    "alias_model": (AliasModel, MASKED),
    "alias_row": (AliasRow, MASKED),
    "computed_masked": (ComputedMasked, MASKED),
    "computed_return_type": (ComputedReturnType, MASKED),
    "computed_alias": (ComputedAlias, MASKED),
}
"""Classes whose serializer sits in the type of a field."""


# --- the class inside another type, and a mark around a whole type ------------------------------------


@dataclass
class Holder:
    row: ByField


class ModelHolder(BaseModel):
    row: ByField


class RowHolder(TypedDict):
    row: ByField


class TupleHolder(NamedTuple):
    row: ByField


@dataclass
class ListHolder:
    rows: list[ByField]


@dataclass
class Box(Generic[T]):
    item: T


@dataclass
class BoxChild(Box[ByField]):
    item: ByField


@dataclass
class Node:
    token: str
    children: "list[Node]"

    @field_serializer("token")
    def mask(self, value: str) -> str:
        return "***"


@dataclass
class AliasListField:
    tokens: MaskedAliasOfAlias


@dataclass
class TreeField:
    tree: MaskedTree


@dataclass
class GenericAliasField:
    token: GenericMasked[str]


Whole = Annotated[Plain, PlainSerializer(only_value)]
type WholeAlias = Annotated[Plain, PlainSerializer(only_value)]
type WholeOptional = Annotated[Plain, PlainSerializer(only_value)] | None


@dataclass
class WholeAliasField:
    row: WholeAlias


class Shown(BaseModel):
    value: int
    token: str


class ShownMasked(Shown):
    @field_serializer("token")
    def mask(self, value: str) -> str:
        return "***"


type ShownAlias = SerializeAsAny[Shown]


class AsAnyAliasField(BaseModel):
    row: ShownAlias


class AsAnyComputed(BaseModel):
    @computed_field
    @property
    def row(self) -> SerializeAsAny[Shown]:
        return ShownMasked(value=1, token=LEAK)


CARD = ByField(1, LEAK)
PLAIN = Plain(1, LEAK)
FORMS: dict[str, tuple[Any, Any, Any]] = {
    "holder": (Holder, Holder(CARD), {"row": MASKED}),
    "model_holder": (ModelHolder, ModelHolder(row=CARD), {"row": MASKED}),
    "row_holder": (RowHolder, {"row": CARD}, {"row": MASKED}),
    "tuple_holder": (TupleHolder, TupleHolder(CARD), [MASKED]),
    "list_holder": (ListHolder, ListHolder([CARD]), {"rows": [MASKED]}),
    "box": (Box[ByField], Box(CARD), {"item": MASKED}),
    "box_child": (BoxChild, BoxChild(CARD), {"item": MASKED}),
    "node": (Node, Node(LEAK, [Node(LEAK, [])]), {"token": "***", "children": [{"token": "***", "children": []}]}),
    "listed": (list[ByField], [CARD], [MASKED]),
    "optional": (ByField | None, CARD, MASKED),
    "keyed": (dict[str, ByField], {"a": CARD}, {"a": MASKED}),
    "either": (ByField | AnnotatedField, CARD, MASKED),
    "paged": (Page[ByField], Page([CARD], None), {"items": [MASKED], "next_cursor": None}),
    "filled_generic": (MaskedGeneric[int], MaskedGeneric(1, LEAK), MASKED),
    "alias_list_field": (AliasListField, AliasListField([LEAK]), {"tokens": ["***"]}),
    "tree_field": (TreeField, TreeField(LEAK), {"tree": "***"}),
    "generic_alias_field": (GenericAliasField, GenericAliasField(LEAK), {"token": "***"}),
    "whole": (Whole, PLAIN, LEFT_OUT),
    "whole_alias": (WholeAlias, PLAIN, LEFT_OUT),
    "whole_optional": (WholeOptional, PLAIN, LEFT_OUT),
    "whole_none": (WholeOptional, None, None),
    "whole_listed": (list[Whole], [PLAIN], [LEFT_OUT]),
    "whole_list": (Annotated[list[Plain], PlainSerializer(len)], [PLAIN], 1),
    "whole_alias_field": (WholeAliasField, WholeAliasField(PLAIN), {"row": LEFT_OUT}),
    "as_any": (SerializeAsAny[Shown], ShownMasked(value=1, token=LEAK), MASKED),
    "as_any_listed": (list[SerializeAsAny[Shown]], [ShownMasked(value=1, token=LEAK)], [MASKED]),
    "as_any_alias_field": (AsAnyAliasField, AsAnyAliasField(row=ShownMasked(value=1, token=LEAK)), {"row": MASKED}),
    "as_any_computed": (AsAnyComputed, AsAnyComputed(), {"row": MASKED}),
}
"""Each other form: its return type, the value, and what REST writes."""


# --- a child written by its own class, a mark around a `BigInt` -------------------------------------------


class Polymorphic(BaseModel):
    model_config = ConfigDict(polymorphic_serialization=True)
    value: int
    token: str


class PolymorphicMasked(Polymorphic):
    @field_serializer("token")
    def mask(self, value: str) -> str:
        return "***"


@pydantic.dataclasses.dataclass(config=ConfigDict(polymorphic_serialization=True))
class PolymorphicCard:
    value: int
    token: str


@pydantic.dataclasses.dataclass
class PolymorphicCardMasked(PolymorphicCard):
    @field_serializer("token")
    def mask(self, value: str) -> str:
        return "***"


SECRET = 424242424242
POLYMORPHIC = PolymorphicMasked(value=1, token=LEAK)
FORMS.update({
    "polymorphic": (Polymorphic, POLYMORPHIC, MASKED),
    "polymorphic_listed": (list[Polymorphic], [POLYMORPHIC], [MASKED]),
    "polymorphic_paged": (Page[Polymorphic], Page([POLYMORPHIC], None), {"items": [MASKED], "next_cursor": None}),
    "polymorphic_card": (PolymorphicCard, PolymorphicCardMasked(1, LEAK), MASKED),
    "big": (Annotated[BigInt, PlainSerializer(stars)], SECRET, "***"),
    "big_optional": (Optional[Annotated[BigInt, PlainSerializer(stars)]], SECRET, "***"),
    "big_listed": (list[Annotated[BigInt, PlainSerializer(stars)]], [SECRET], ["***"]),
    "big_list": (Annotated[list[BigInt], PlainSerializer(stars)], [SECRET], "***"),
    "big_keyed": (Annotated[dict[str, BigInt], PlainSerializer(stars)], {"a": SECRET}, "***"),
    "none_masked": (Annotated[Plain | None, PlainSerializer(stars)], None, "***"),
})  # fmt: skip


# --- a `TypedDict` with two parents, a generic alias around the result, a child that adds a field ------------


class PlainRow(TypedDict):
    value: int
    token: str


class RowGrandchild(RowChild):
    pass


class RowTwoParents(PlainRow, Row):
    pass


class ShownMore(Shown):
    extra: str


type GenericWhole[X] = Annotated[X, PlainSerializer(only_value)]

FORMS.update({
    "row_grandchild": (RowGrandchild, {"value": 1, "token": LEAK}, MASKED),
    "row_two_parents": (RowTwoParents, {"value": 1, "token": LEAK}, MASKED),
    "generic_whole": (GenericWhole[Plain], PLAIN, LEFT_OUT),
    "as_any_more": (SerializeAsAny[Shown], ShownMore(value=1, token="t", extra="more"),
                    {"value": 1, "token": "t", "extra": "more"}),
})  # fmt: skip


# --- `SerializeAsAny` around a container of no result class, a `BigInt` in it or not --------------------------


class Name(RootModel[str]):
    pass


class MaskedName(Name):
    @model_serializer
    def mask(self) -> str:
        return "***"


class NameRow(NamedTuple):
    name: Name
    number: BigInt


HIDDEN_NAME = MaskedName(LEAK)
FORMS.update({
    "as_any_tuple": (SerializeAsAny[tuple[Name, BigInt]], (HIDDEN_NAME, 5), ["***", 5]),
    "as_any_keyed": (SerializeAsAny[dict[str, NameRow]], {"a": NameRow(HIDDEN_NAME, 5)}, {"a": ["***", 5]}),
    "as_any_name": (SerializeAsAny[Name], HIDDEN_NAME, "***"),
    "as_any_names": (SerializeAsAny[tuple[Name, str]], (HIDDEN_NAME, "b"), ["***", "b"]),
    "as_any_name_list": (list[SerializeAsAny[Name]], [HIDDEN_NAME], ["***"]),
})  # fmt: skip


# --- the numbers of a class that has a serializer --------------------------------------------------------

BIG = 2**60 + 1


class _Numbers:
    """What each class below adds a serializer to. `id` and `ids` are written by Bast; `own` by the serializer."""

    __annotations__ = {"id": BigInt, "ids": list[BigInt], "ratio": float, "count": int, "own": BigInt}


def _own(self: Any, value: int) -> Any:
    return 7


def _wrapped(self: Any, handler: Any) -> Any:
    return {**handler(self), "own": "***", "at": datetime(2026, 1, 2)}


def _numbers(name: str, serializer: Any, make: Any, **more: Any) -> Any:
    body = {"__annotations__": dict(_Numbers.__annotations__), "write": serializer, "__module__": __name__, **more}
    return make(name, body)


def _standard(name: str, body: Any) -> Any:
    return dataclass(type(name, (), body))


def _pydantic(name: str, body: Any) -> Any:
    return pydantic.dataclasses.dataclass(type(name, (), body))


def _model(name: str, body: Any) -> Any:
    return type(name, (BaseModel,), body)


def _row(name: str, body: Any) -> Any:
    return types.new_class(name, (TypedDict,), {}, lambda space: space.update(body))


def _number_values(declared: Any) -> Any:
    value: Any = declared(id=BIG, ids=[BIG], ratio=1.5, count=1, own=BIG)
    whole = {"ratio": 1, "count": True}  # what only a door writes as the declared type
    if hasattr(value, "keys"):  # the `TypedDict`
        return {**value, **whole}
    for name, item in whole.items():
        object.__setattr__(value, name, item)
    return value


NUMBERS: dict[str, tuple[Any, Any, Any]] = {}
"""Classes with a serializer and numbers: the class, the value, and what every door sends."""
for _kind, _make in {"standard": _standard, "pydantic": _pydantic, "model": _model, "row": _row}.items():
    _field = _numbers(f"Numbers{_kind.title()}", field_serializer("own")(_own), _make)
    _wrap = _numbers(f"Wrapped{_kind.title()}", model_serializer(mode="wrap")(_wrapped), _make)
    _sent = {"id": str(BIG), "ids": [str(BIG)], "ratio": 1.0, "count": 1}
    NUMBERS[f"numbers_{_kind}"] = (_field, _number_values(_field), {**_sent, "own": 7})
    NUMBERS[f"wrapped_{_kind}"] = (_wrap, _number_values(_wrap), {**_sent, "own": "***", "at": "2026-01-02T00:00:00Z"})


class OpenNumbers(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: BigInt


class SometimesNumbers(BaseModel):
    id: BigInt
    token: Annotated[str, Field(exclude_if=lambda value: value == "LEAK")]


HoldsNumbers: Any = make_dataclass("HoldsNumbers", [("row", NUMBERS["numbers_standard"][0])])


NUMBERS.update({
    "open_numbers": (OpenNumbers, OpenNumbers.model_validate({"id": BIG, "more": datetime(2026, 1, 2)}),
                     {"id": str(BIG), "more": "2026-01-02T00:00:00Z"}),
    "sometimes_numbers": (SometimesNumbers, SometimesNumbers(id=BIG, token=LEAK), {"id": str(BIG)}),
    "holds_numbers": (HoldsNumbers, HoldsNumbers(NUMBERS["numbers_standard"][1]), {"row": NUMBERS["numbers_standard"][2]}),
    "polymorphic_numbers": (_numbers("PolymorphicNumbers", field_serializer("own")(_own), _model,
                                     model_config=ConfigDict(polymorphic_serialization=True)), None, None),
})  # fmt: skip
_poly = NUMBERS["polymorphic_numbers"][0]
NUMBERS["polymorphic_numbers"] = (_poly, _number_values(_poly), NUMBERS["numbers_model"][2])


# --- values a wrap `model_serializer` puts in place of the declared fields' ---------------------------------

PUT: dict[str, tuple[Any, Any, Any]] = {}
"""A declared field follows its type (an app's number under a `BigInt` is digits); the rest is sent as returned."""
TOO_BIG: dict[str, tuple[Any, Any]] = {}
"""The same, with a number past 64 bits under a `BigInt`."""
PUT_FIELDS = {"id": BigInt, "text": BigInt, "none": BigInt, "number": BigInt}
REAL = {"text": SECRET, "none": SECRET, "number": SECRET}


def _put(self: Any, handler: Any) -> Any:
    return {**handler(self), "text": "***", "none": None, "number": 5, "more": 7}


def _too_big(self: Any, handler: Any) -> Any:
    return {**handler(self), "number": 2**70}


for _kind, _make in {"standard": _standard, "pydantic": _pydantic, "model": _model, "row": _row}.items():
    _cls = _numbers(f"Put{_kind.title()}", model_serializer(mode="wrap")(_put), _make, __annotations__=PUT_FIELDS)
    PUT[f"put_{_kind}"] = (
        _cls, _cls(id=BIG, **REAL), {"id": str(BIG), "text": "***", "none": None, "number": "5", "more": 7},
    )  # fmt: skip
    _cls = _numbers(f"Big{_kind.title()}", model_serializer(mode="wrap")(_too_big), _make, __annotations__=PUT_FIELDS)
    TOO_BIG[f"too_big_{_kind}"] = (_cls, _cls(id=BIG, **REAL))


# --- what a serializer returns, and a class without one -------------------------------------------------


@dataclass
class StandardStamp:
    at: str
    price: str

    @field_serializer("at")
    def write_at(self, value: str) -> Any:
        return datetime(2026, 1, 2)

    @field_serializer("price")
    def write_price(self, value: str) -> Any:
        return Decimal("1E+3")


@pydantic.dataclasses.dataclass
class PydanticStamp:
    at: str
    price: str

    @field_serializer("at")
    def write_at(self, value: str) -> Any:
        return datetime(2026, 1, 2)

    @field_serializer("price")
    def write_price(self, value: str) -> Any:
        return Decimal("1E+3")


type Names = list[str]
type Tree = list[Tree] | None
"""A recursive alias with no serializer in it."""


@dataclass
class NoSerializer:
    value: int
    names: Names
    tree: Tree


def _card(cls: type) -> Any:
    return cls(value=1) if "token" in getattr(cls, "model_computed_fields", ()) else cls(value=1, token=LEAK)


ANSWERS: dict[str, tuple[Any, Any]] = {
    **{name: (cls, _card(cls)) for name, (cls, _) in {**CLASSES, **MARKED}.items()},
    **{name: (declared, value) for name, (declared, value, _) in {**FORMS, **NUMBERS, **PUT}.items()},
    **TOO_BIG,
    "as_any_big": (SerializeAsAny[BigInt], BIG),
    "standard_stamp": (StandardStamp, StandardStamp("x", "x")),
    "pydantic_stamp": (PydanticStamp, PydanticStamp("x", "x")),
    "no_serializer": (NoSerializer, NoSerializer(1, ["a"], [None])),
}


def _show(name: str, declared: Any, value: Any) -> type[Action]:
    async def handle(self: Action, ctx: Context) -> Any:
        return value

    handle.__annotations__["return"] = declared
    class_name = "Show" + "".join(word.title() for word in name.split("_"))
    body = {"handle": handle, "policy": "public", "mutates": False, "tool": True, "__module__": __name__, "__doc__": name}
    return type(class_name, (Action,), body)


for _name, (_declared, _value) in ANSWERS.items():
    _action = _show(_name, _declared, _value)
    globals()[_action.__name__] = _action
