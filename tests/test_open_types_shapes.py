"""What Bast sends today when a child class hides or masks a field that its declared class shows, in each shape that a field can
declare the parent in, under a result type that says nothing (`Any`).

These tests record a gap, they do not say how it should be: docs/limitations.md, "Where no type names the class". Every hidden
value is `LEAK`. When Bast covers more, change `sent_today`."""

from collections import OrderedDict, deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, make_dataclass
from types import SimpleNamespace
from typing import Annotated, Any, NamedTuple, TypedDict, cast

import pydantic
import pytest
from pydantic import (
    AfterValidator, BaseModel, ConfigDict, Field, InstanceOf, PlainSerializer, RootModel, SerializationInfo, SerializeAsAny,
    field_serializer, model_serializer,
)  # fmt: skip
from pydantic_core import core_schema

from bast import system
from bast.cache.api import encode_value
from bast.doors import error_details
from bast.errors import BastError
from bast.graphql import _leaf
from bast.reports.cache import cache_key
from bast.serialization import dumps, renderer_for, to_jsonable


def _mask(_: object) -> str:
    return "***"


def _masked_schema(*_: Any) -> Any:
    return core_schema.any_schema(serialization=core_schema.plain_serializer_function_ser_schema(_mask))


def _masked_around(_: Any, source: Any, handler: Any) -> Any:
    writer = core_schema.plain_serializer_function_ser_schema(_mask)
    return core_schema.no_info_after_validator_function(lambda value: value, handler(source), serialization=writer)


type Masked = Annotated[str, PlainSerializer(_mask)]
MaskedText = Annotated[str, PlainSerializer(_mask)]
ForJson = Annotated[str, PlainSerializer(_mask, when_used="json")]


def _by_mode(value: str, info: SerializationInfo) -> str:
    return "***" if info.mode == "json" else value


@dataclass
class Card:
    token: str = "shown"


class CardModel(BaseModel):
    token: str = "shown"


class _ByField:
    @field_serializer("token", check_fields=False)
    def write_token(self, _: str) -> str:
        return "***"


class _Whole:
    @model_serializer
    def write(self) -> dict[str, str]:
        return {"token": "***"}


class _WholeForJson:
    @model_serializer(mode="wrap", when_used="json")
    def write(self, _: Any) -> dict[str, str]:
        return {"token": "***"}


def _child(name: str, annotation: Any = str, *mixed: type, **members: Any) -> Card:
    namespace = {"__annotations__": {"token": annotation}, "token": "LEAK", **members}
    return cast(Any, dataclass(type(name, (*mixed, Card), namespace)))()


CHILDREN: dict[str, Card] = {
    "masked": _child("MasksIt", MaskedText),
    "excluded": _child("Excludes", Annotated[str, Field(exclude=True)]),
    "excluded_if": _child("ExcludesIf", Annotated[str, Field(exclude_if=lambda _: True)]),
    "for_json": _child("MasksForJson", ForJson),
    "by_mode": _child("MasksByMode", Annotated[str, PlainSerializer(_by_mode)]),
    "by_field": _child("MasksByField", str, _ByField),
    "whole": _child("WritesItself", str, _Whole),
    "whole_for_json": _child("WritesItselfForJson", str, _WholeForJson),
    "own_schema": _child("HasASchema", str, __get_pydantic_core_schema__=classmethod(_masked_schema)),
    "around_schema": _child("HasAWriter", str, __get_pydantic_core_schema__=classmethod(_masked_around)),
    "optional": _child("MasksOptional", Annotated[str | None, PlainSerializer(_mask)]),
    "alias": _child("MasksByAlias", Masked),
}
CHILDREN["undecorated"] = type("Undecorated", (type(CHILDREN["masked"]),), {})()
CHILDREN["pydantic"] = pydantic.dataclasses.dataclass(
    type("OfPydantic", (Card,), {"__annotations__": {"token": MaskedText}, "token": "LEAK"})
)()  # fmt: skip


class ModelMasks(CardModel):
    token: MaskedText = "LEAK"


class ModelExcludes(CardModel):
    token: str = Field("LEAK", exclude=True)


class ModelMasksForJson(CardModel):
    token: ForJson = "LEAK"


class ModelByField(CardModel):
    token: str = "LEAK"

    @field_serializer("token")
    def write_token(self, _: str) -> str:
        return "***"


class ModelWhole(CardModel):
    token: str = "LEAK"

    @model_serializer
    def write(self) -> dict[str, str]:
        return {"token": "***"}


class ModelHasAWriter(CardModel):
    token: str = "LEAK"
    __get_pydantic_core_schema__ = classmethod(_masked_around)  # pyright: ignore


MODELS: dict[str, CardModel] = {
    cls.__name__: cls() for cls in (ModelMasks, ModelExcludes, ModelMasksForJson, ModelByField, ModelWhole, ModelHasAWriter)
}

# --- the shapes a field declares its class in ---------------------------------------------------------


class CardRow(TypedDict):
    card: Card


class CardModelRow(TypedDict):
    card: CardModel


class CardPair(NamedTuple):
    card: Card


class CardModelPair(NamedTuple):
    card: CardModel


type Cards = list[Card]
type CardModels = list[CardModel]


@dataclass
class Box[T]:
    item: T


def _shapes(declared: Any, row: Any, pair: Any, alias: Any) -> dict[str, tuple[Any, Callable[[Any], Any]]]:
    return {
        "itself": (declared, lambda card: card),
        "optional": (declared | None, lambda card: card),
        "union": (declared | int, lambda card: card),
        "text_or": (str | declared | None, lambda card: card),
        "list": (list[declared], lambda card: [card]),
        "sequence": (Sequence[declared], lambda card: [card]),
        "iterable": (Iterable[declared], lambda card: iter([card])),
        "deque": (deque[declared], lambda card: deque([card])),
        "pair": (tuple[int, declared], lambda card: (1, card)),
        "tuple": (tuple[declared, ...], lambda card: (card,)),
        "dict": (dict[str, declared], lambda card: {"a": card}),
        "mapping": (Mapping[str, declared], lambda card: {"a": card}),
        "ordered": (OrderedDict[str, declared], lambda card: OrderedDict(a=card)),
        "lists_by_name": (dict[str, list[declared | None]], lambda card: {"a": [None, card]}),
        "typed_dict": (row, lambda card: {"card": card}),
        "typed_dicts": (list[row], lambda card: [{"card": card}]),
        "named_tuple": (pair, pair),
        "alias": (alias, lambda card: [card]),
        "generic": (Box[declared], Box),
        "generic_list": (Box[list[declared]], lambda card: Box([card])),
        "annotated": (Annotated[declared, Field(description="x")], lambda card: card),
        "validated": (Annotated[declared, AfterValidator(lambda value: value)], lambda card: card),
        "instance_of": (InstanceOf[declared], lambda card: card),
        "as_any": (SerializeAsAny[declared], lambda card: card),
    }


@dataclass
class Middle:
    card: Card


@dataclass
class Chain:
    card: Card
    after: "Chain | None" = None
    others: "list[Chain]" = field(default_factory=lambda: list[Chain]())


@dataclass
class Several:
    first: Card
    middle: Middle
    cards: list[Card]
    last: Card | None = None


@dataclass
class MasksToo:
    card: Card
    own: MaskedText = "LEAK"


@dataclass
class HidesToo:
    card: Card
    own: Annotated[str, Field(exclude=True)] = "LEAK"


@dataclass
class HoldsOneThatMasks:
    held: MasksToo


class HoldsInAModel(BaseModel):
    held: Middle


@pydantic.dataclasses.dataclass
class OfPydantic:
    card: InstanceOf[Card]


def _around(card: Card) -> dict[str, Callable[[], object]]:
    return {
        "deeper": lambda: make_dataclass("Outer", [("held", Middle)])(Middle(card)),
        "chain": lambda: Chain(Card(), Chain(Card(), None, [Chain(card)])),
        "several": lambda: Several(Card(), Middle(Card()), [Card(), card]),
        "two_of_a_class": lambda: make_dataclass("Two", [("a", Middle), ("b", Middle)])(Middle(Card()), Middle(card)),
        "masks_too": lambda: MasksToo(card),
        "hides_too": lambda: HidesToo(card),
        "holds_one_that_masks": lambda: HoldsOneThatMasks(MasksToo(card)),
        "in_a_model": lambda: HoldsInAModel(held=Middle(card)),
        "of_pydantic": lambda: OfPydantic(card),
        "beside": lambda: make_dataclass("Beside", [("card", Card), ("more", Any)])(Card(), [card, {"a": card}]),
    }


HOLDERS: dict[str, tuple[Callable[[Any], object], dict[str, Any], Any]] = {}
"""How a card is held, by name; the cards that hide their value, and one that shows it."""
for _prefix, _shape_of, _wrong, _right in (
    ("", _shapes(Card, CardRow, CardPair, Cards), CHILDREN, Card()),
    ("model_", _shapes(CardModel, CardModelRow, CardModelPair, CardModels), MODELS, CardModel()),
):
    for _name, (_declared, _made) in _shape_of.items():
        _cls = make_dataclass(f"Holds_{_prefix}{_name}", [("held", _declared)])
        HOLDERS[_prefix + _name] = (lambda card, cls=_cls, made=_made: cls(made(card)), _wrong, _right)
for _name in _around(Card()):
    HOLDERS[_name] = (lambda card, name=_name: _around(card)[name](), CHILDREN, Card())

# --- the shapes that need classes of their own --------------------------------------------------------


@dataclass
class Counts:
    counts: dict[str, int] = field(default_factory=lambda: {"shown": 1})


@dataclass
class MasksItsKeys(Counts):
    counts: dict[MaskedText, int] = field(default_factory=lambda: {"LEAK": 1})


class CountsModel(BaseModel):
    counts: dict[str, int] = {"shown": 1}


class ModelMasksItsKeys(CountsModel):
    counts: dict[MaskedText, int] = {"LEAK": 1}


class Code(RootModel[str]):
    root: str = "shown"


class MasksItsRoot(Code):
    root: MaskedText = "LEAK"


class MasksItsRootForJson(Code):
    root: ForJson = "LEAK"


class WritesItsRoot(Code):
    root: str = "LEAK"

    @field_serializer("root")
    def write_root(self, _: str) -> str:
        return "***"


class Codes(RootModel[list[str]]):
    root: list[str] = ["shown"]


class MasksInItsRoot(Codes):
    root: list[MaskedText] = ["LEAK"]


class Open(BaseModel):
    model_config = ConfigDict(polymorphic_serialization=True)
    token: str = "shown"


class OpenMasks(Open):
    token: MaskedText = "LEAK"


class OpenMasksForJson(Open):
    token: ForJson = "LEAK"
    more: Any = None


@dataclass
class HidesItsToken:
    token: MaskedText = "LEAK"


@dataclass
class ShowsItAgain(HidesItsToken):
    token: str = "LEAK"


@dataclass
class Named[T]:
    token: T


@dataclass
class NamedMasks(Named[str]):
    token: MaskedText = "LEAK"


class ReturnsMaskedKeys(BaseModel):
    counts: str = "x"

    @field_serializer("counts", mode="wrap")
    def write_counts(self, _: str, __: Any) -> dict[MaskedText, int]:
        return {"LEAK": 1}


PAIRS: dict[str, tuple[Any, object, object]] = {
    "keys": (Counts, MasksItsKeys(), Counts()),
    "model_keys": (CountsModel, ModelMasksItsKeys(), CountsModel()),
    "root": (Code, MasksItsRoot(), Code()),
    "root_for_json": (Code, MasksItsRootForJson(), Code()),
    "root_by_field": (Code, WritesItsRoot(), Code()),
    "root_list": (Codes, MasksInItsRoot(), Codes()),
    "polymorphic": (Open, OpenMasks(), Open()),
    "polymorphic_for_json": (Open, OpenMasksForJson(), Open()),
    "shown_again": (HidesItsToken, ShowsItAgain(), None),
    "generic_parent": (Named[str], NamedMasks(), Named("shown")),
    "bare_generic_parent": (Named, NamedMasks(), Named("shown")),
}
"""The class that a field declares, a child that hides its value, and an instance that shows it."""


def _held(declared: Any, value: object, right: object) -> list[object]:
    one = make_dataclass("HoldsOne", [("held", declared)])
    many = make_dataclass("HoldsMany", [("one", declared), ("many", list[declared])])
    return [one(value), many(right or value, [right or value, value])]


HIDING: dict[str, Callable[[], object]] = {
    f"{name}/{child}": lambda make=make, card=card: make(card)
    for name, (make, children, _) in HOLDERS.items()
    for child, card in children.items()
}
SHOWING: dict[str, Callable[[], object]] = {name: lambda make=make, card=card: make(card) for name, (make, _, card) in HOLDERS.items()}
for _name, (_declared, _hides, _shows) in PAIRS.items():
    for _at, _value in enumerate(_held(_declared, _hides, _shows)):
        HIDING[f"{_name}/{_at}"] = lambda value=_value: value
    if _shows is not None:
        for _at, _value in enumerate(_held(_declared, _shows, _shows)):
            SHOWING[f"{_name}/{_at}"] = lambda value=_value: value
HIDING["returned_keys/0"] = ReturnsMaskedKeys

# --- the paths ----------------------------------------------------------------------------------------


class Out(BaseModel):
    details: Any


def _details(value: object) -> Any:
    error = BastError("no")
    cast(Any, error).details = value
    return error_details(error)


def _key(value: object) -> str:
    return cache_key("r", cast(Any, SimpleNamespace(organization_id=1, actor=system("test"))), {"held": value})


def _in_key(make: Callable[[], object]) -> object:
    """A key is a hash, so this gives the plain data that has the same key."""
    data = to_jsonable(make())
    assert _key(make()) == _key(data)
    return data


_typed, _plain = renderer_for(Out), renderer_for(dict[str, Any])
PATHS: dict[str, Callable[[Callable[[], object]], object]] = {
    "typed": lambda make: _typed(Out(details=make())),
    "typed_list": lambda make: _typed(Out(details=[make(), make()])),
    "graphql": lambda make: cast(Any, _leaf(Any))(make(), None),
    "plain": lambda make: _plain({"held": make()}),
    "plain_list": lambda make: _plain({"held": [make(), make()]}),
    "in_a_model": lambda make: _plain({"held": Out(details=make())}),
    "event": lambda make: dumps(make()),
    "details": lambda make: _details(make()),
    "cached": lambda make: encode_value(make()),
    "report_key": _in_key,
}


TYPED = {"typed", "typed_list", "graphql"}
"""A result class with a field that says `Any`: an object is written by its own class, but in Python mode."""
UNTYPED = {"plain", "plain_list", "event", "details", "cached", "report_key"}
"""No declared type: an object is written by its own class, and what its fields hold by the class that each field declares."""
EVERYWHERE = {*PATHS}
WRITES_ITSELF = {"as_any", "model_as_any", "beside", "polymorphic", "polymorphic_for_json"}
"""Here the child's own class writes it."""
LOSES_THE_CHILD = {"masks_too", "hides_too", "holds_one_that_masks", "in_a_model", "of_pydantic"}
"""Here the declared class writes the child on every path."""
OF_STANDARD_DATACLASSES = {"keys", "generic_parent", "bare_generic_parent"}
FOR_JSON = {"ModelMasksForJson", "polymorphic_for_json", "root_for_json"}


def sent_today(name: str) -> set[str]:
    """The paths that send the hidden value."""
    shape, _, child = name.partition("/")
    if shape == "returned_keys":  # no gap: the serializer's own return type masks the keys
        return set()
    if shape == "shown_again":  # the parent masks the value and the child shows it
        return {*TYPED, "in_a_model"}
    if shape in LOSES_THE_CHILD | OF_STANDARD_DATACLASSES or child in CHILDREN.keys() - {"pydantic"}:
        return EVERYWHERE
    for_json = TYPED if {shape, child} & FOR_JSON else set[str]()
    return for_json if shape in WRITES_ITSELF else UNTYPED | for_json


@pytest.mark.parametrize("path", PATHS)
def test_where_the_value_that_a_child_hides_is_sent_today(path: str) -> None:
    changed: dict[str, str] = {}
    for name, make in HIDING.items():
        for _ in range(2):  # what a class keeps from its first use must say the same
            answer = str(PATHS[path](make))
            if ("LEAK" in answer) != (path in sent_today(name)):
                changed[name] = answer[:200]
    assert changed == {}


@pytest.mark.parametrize("path", PATHS)
def test_an_object_that_hides_nothing_is_sent_in_each_shape(path: str) -> None:
    assert [name for name, make in SHOWING.items() if "shown" not in str(PATHS[path](make))] == []
