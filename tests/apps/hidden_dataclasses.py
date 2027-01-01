"""An app (`database`, `mcp`, `realtime`) whose actions return a standard dataclass built on a Pydantic one, and the
dataclass forms that docs/limitations.md tells readers to write (tests/test_hidden_dataclasses.py, 17tnw2bwgqy).
Every value a client must not see is `LEAK`.

It is built with the `fresh_process` fixture."""
# pyright: reportIncompatibleVariableOverride=false, reportGeneralTypeIssues=false

import dataclasses
from dataclasses import dataclass
from typing import Annotated, Any, ClassVar, Generic, NamedTuple, TypedDict, TypeVar

import pydantic
from pydantic import BaseModel, Field, computed_field

from bast import Action, BigInt, Context, Model, Page

T = TypeVar("T")
Hidden = Annotated[str, Field(exclude=True)]
Sometimes = Annotated[str, Field(exclude_if=lambda value: value == "LEAK")]
Token = str  # some classes below have a `Token` of their own, which is hidden
LEAK: Any = "LEAK"


# --- the Pydantic parents ---------------------------------------------------------------------------


@pydantic.dataclasses.dataclass
class Card:
    value: int
    token: str


@pydantic.dataclasses.dataclass
class DefaultCard:
    value: int = 1
    token: str = "none"


@pydantic.dataclasses.dataclass
class FieldCard:
    value: int = 1
    token: str = Field("none", description="The parent's text")


@pydantic.dataclasses.dataclass(slots=True)
class SlotsCard:
    value: int
    token: str


@pydantic.dataclasses.dataclass(frozen=True)
class FrozenCard:
    value: int
    token: str


@pydantic.dataclasses.dataclass(kw_only=True)
class KeywordCard:
    value: int
    token: str


@pydantic.dataclasses.dataclass
class Box(Generic[T]):
    value: T
    token: str


@pydantic.dataclasses.dataclass
class MarkedCard:
    value: int
    token: Hidden


@pydantic.dataclasses.dataclass
class MarkedDefaultCard:
    value: int = 1
    token: Hidden = "none"


@pydantic.dataclasses.dataclass
class MarkedFieldCard:
    value: int
    token: str = Field(exclude=True)


@pydantic.dataclasses.dataclass
class SometimesCard:
    value: int
    token: Sometimes


# --- their standard children, which hide `token` ----------------------------------------------------


@dataclass
class Marked(Card):
    token: Hidden


@dataclass
class MarkedByField(Card):
    token: str = Field(exclude=True)


@dataclass
class MarkedDefault(DefaultCard):
    token: Hidden = "none"


@dataclass
class MarkedFieldDefault(DefaultCard):
    token: str = Field("none", exclude=True)


@dataclass
class MarkedStandardField(DefaultCard):
    token: Hidden = dataclasses.field(default="none")


@dataclass
class MarkedOverField(FieldCard):
    token: str = Field("none", exclude=True)


@dataclass
class MarkedSometimes(Card):
    token: Sometimes


@dataclass(slots=True)
class MarkedSlots(SlotsCard):
    token: Hidden


@dataclass(frozen=True)
class MarkedFrozen(FrozenCard):
    token: Hidden


@dataclass(kw_only=True)
class MarkedKeyword(KeywordCard):
    token: Hidden


@dataclass
class MarkedBox(Box[int]):
    token: Hidden


@dataclass
class HiddenToken:
    token: Hidden


@dataclass
class MarkedByMixin(HiddenToken, Card):
    pass


@dataclass
class Unmarked(Card):
    pass


@dataclass
class MarkedGrandchild(Unmarked):
    token: Hidden


@dataclass
class Grandchild(Marked):
    pass


class Undecorated(Marked):
    pass


@dataclass
class Inherited(MarkedCard):
    pass


@pydantic.dataclasses.dataclass
class Holder:
    row: Marked


@dataclass
class StillMarked(MarkedFieldCard):
    """It has no default of its own, so it takes the parent's `Field`, and the mark in it."""

    token: str


@dataclass
class OnlyHidden(Card):
    value: Annotated[int, Field(exclude=True)]
    token: Hidden


@dataclass
class HiddenNone(Card):
    """Its hidden field holds what its type does not allow: no door sends it, so none refuses it."""

    token: Hidden


# --- children where the nearest annotation of `token` is not the one that counts: Pydantic takes the field that the
# --- dataclass machinery kept, and a class with no decorator, or a field that another parent replaces, adds none ------


class HasToken:
    token: str


class HasMark:
    token: Hidden


@dataclass
class StandardCard:
    value: int
    token: str


@dataclass
class StandardMarked:
    value: int
    token: Hidden


@dataclass
class HiddenBehindMixin(HasToken, MarkedCard):
    pass


class HiddenInUndecorated(MarkedCard):
    token: str


@dataclass
class HiddenLeft(MarkedCard):
    pass


@dataclass
class ShownRight(MarkedCard):
    token: str


@dataclass
class HiddenDiamond(HiddenLeft, ShownRight):
    pass


@pydantic.dataclasses.dataclass
class PydanticLeft(MarkedCard):
    pass


@pydantic.dataclasses.dataclass
class PydanticRight(MarkedCard):
    token: str


@dataclass
class HiddenPydanticDiamond(PydanticLeft, PydanticRight):
    pass


@dataclass
class StandardBehindMixin(HasToken, StandardMarked):
    pass


class StandardUndecorated(StandardMarked):
    token: str


@dataclass
class StandardLeft(StandardMarked):
    pass


@dataclass
class StandardRight(StandardMarked):
    token: str


@dataclass
class StandardDiamond(StandardLeft, StandardRight):
    pass


@dataclass
class SometimesBehindMixin(HasToken, SometimesCard):
    pass


@dataclass
class ShownBehindMixin(HasMark, Card):
    pass


class ShownInUndecorated(Card):
    token: Hidden


@dataclass
class ShownDiamond(Unmarked, Marked):
    pass


class ShownInStandard(StandardCard):
    token: Hidden


@pydantic.dataclasses.dataclass
class OwnName:
    """`Token` is the name in the class body, not the module's: Pydantic reads it so."""

    Token = Hidden
    value: int
    token: "Token"


@dataclass
class OwnNameChild(OwnName):
    pass


class OwnNameUndecorated(OwnName):
    pass


@dataclass
class OwnNameMarked(Card):
    Token = Hidden
    token: "Token"


@pydantic.dataclasses.dataclass
class OwnClassVar:
    Token: ClassVar[Any] = Hidden
    value: int
    token: "Token"


@dataclass
class OwnClassVarChild(OwnClassVar):
    pass


@pydantic.dataclasses.dataclass
class FactoryCard:
    value: int
    token: str = Field(default_factory=str, exclude=True)


@dataclass
class HiddenByFactory(FactoryCard):
    """A `Field` with a factory carries over to the child. One with a plain default does not: `ShownOverDefault`."""

    token: str


@pydantic.dataclasses.dataclass
class DefaultFieldCard:
    value: int
    token: str = Field("none", exclude=True)


@dataclass
class ShownOverDefault(DefaultFieldCard):
    token: str


# --- standard children that show again the `token` their parent hides --------------------------------


@dataclass
class Shown(MarkedCard):
    token: str


@dataclass
class ShownDefault(MarkedDefaultCard):
    token: str = "new"


@dataclass
class ShownByField(MarkedFieldCard):
    token: str = Field("new")


@dataclass
class ShownSometimes(SometimesCard):
    token: str


# --- the forms the docs tell readers to write -------------------------------------------------------


class CardRow(TypedDict):
    value: int
    token: Hidden


class CardModel(BaseModel):
    value: int
    token: Hidden


@pydantic.dataclasses.dataclass
class PydanticChild(Card):
    token: Hidden


@pydantic.dataclasses.dataclass
class WholeType(Card):
    token: Annotated[str | None, Field(exclude=True)]


@dataclass
class StandardWholeType(Card):
    token: Annotated[str | None, Field(exclude=True)]


@dataclass
class Data(Generic[T]):
    value: T
    token: Hidden


@pydantic.dataclasses.dataclass
class PydanticData(Generic[T]):
    value: T
    token: Hidden


@dataclass
class Shelf(Generic[T]):
    item: T


@dataclass
class CardShelf(Shelf[CardRow]):
    item: CardRow


@pydantic.dataclasses.dataclass
class PydanticShelf(Generic[T]):
    item: T


@dataclass
class StandardCardShelf(PydanticShelf[CardRow]):
    item: CardRow


@dataclass
class WithProperty:
    value: int

    @property
    def token(self) -> str:
        return LEAK


@pydantic.dataclasses.dataclass
class WithComputed:
    value: int

    @computed_field
    def first(self) -> CardRow:
        return {"value": 1, "token": LEAK}


class RowModel(BaseModel, Generic[T]):
    value: T
    token: Hidden


class Pair(NamedTuple):
    first: CardRow
    second: int


class CardNote(Model):
    title: str

    class Meta:
        global_model = True


type Cards = list[CardRow]

ROW: CardRow = {"value": 1, "token": LEAK}
CHILDREN: dict[str, tuple[Any, Any]] = {
    "marked": (Marked, Marked(1, LEAK)),
    "marked_by_field": (MarkedByField, MarkedByField(1, LEAK)),
    "marked_default": (MarkedDefault, MarkedDefault(1, LEAK)),
    "marked_field_default": (MarkedFieldDefault, MarkedFieldDefault(1, LEAK)),
    "marked_standard_field": (MarkedStandardField, MarkedStandardField(1, LEAK)),
    "marked_over_field": (MarkedOverField, MarkedOverField(1, LEAK)),
    "marked_slots": (MarkedSlots, MarkedSlots(1, LEAK)),
    "marked_frozen": (MarkedFrozen, MarkedFrozen(1, LEAK)),
    "marked_keyword": (MarkedKeyword, MarkedKeyword(value=1, token=LEAK)),
    "marked_box": (MarkedBox, MarkedBox(1, LEAK)),
    "marked_by_mixin": (MarkedByMixin, MarkedByMixin(value=1, token=LEAK)),
    "marked_grandchild": (MarkedGrandchild, MarkedGrandchild(1, LEAK)),
    "grandchild": (Grandchild, Grandchild(1, LEAK)),
    "undecorated": (Undecorated, Undecorated(1, LEAK)),
    "inherited": (Inherited, Inherited(1, LEAK)),
    "still_marked": (StillMarked, StillMarked(1, LEAK)),
    "hidden_behind_mixin": (HiddenBehindMixin, HiddenBehindMixin(1, LEAK)),
    "hidden_in_undecorated": (HiddenInUndecorated, HiddenInUndecorated(1, LEAK)),
    "hidden_diamond": (HiddenDiamond, HiddenDiamond(1, LEAK)),
    "hidden_pydantic_diamond": (HiddenPydanticDiamond, HiddenPydanticDiamond(1, LEAK)),
    "standard_behind_mixin": (StandardBehindMixin, StandardBehindMixin(1, LEAK)),
    "standard_undecorated": (StandardUndecorated, StandardUndecorated(1, LEAK)),
    "standard_diamond": (StandardDiamond, StandardDiamond(1, LEAK)),
    "own_name_child": (OwnNameChild, OwnNameChild(1, LEAK)),
    "own_name_undecorated": (OwnNameUndecorated, OwnNameUndecorated(1, LEAK)),
    "own_name_marked": (OwnNameMarked, OwnNameMarked(1, LEAK)),
    "own_class_var": (OwnClassVarChild, OwnClassVarChild(1, LEAK)),
    "hidden_by_factory": (HiddenByFactory, HiddenByFactory(1, LEAK)),
    "hidden_none": (HiddenNone, HiddenNone(1, None)),  # pyright: ignore[reportArgumentType]
}
OTHERS: dict[str, tuple[Any, Any]] = {
    "sometimes": (MarkedSometimes, MarkedSometimes(1, LEAK)),
    "sometimes_shown": (MarkedSometimes, MarkedSometimes(1, "shown")),
    "sometimes_behind_mixin": (SometimesBehindMixin, SometimesBehindMixin(1, LEAK)),
    "only_hidden": (OnlyHidden, OnlyHidden(1, LEAK)),
    "held": (Holder, Holder(Marked(1, LEAK))),
    "listed": (list[Marked], [Marked(1, LEAK)]),
    "optional": (Marked | None, Marked(1, LEAK)),
    "paged": (Page[Marked], Page([Marked(1, LEAK)], None)),
}
SHOWN: dict[str, tuple[Any, Any]] = {
    "shown": (Shown, Shown(1, "seen")),
    "shown_default": (ShownDefault, ShownDefault(1, "seen")),
    "shown_by_field": (ShownByField, ShownByField(1, "seen")),
    "shown_sometimes": (ShownSometimes, ShownSometimes(1, "seen")),
    "shown_behind_mixin": (ShownBehindMixin, ShownBehindMixin(1, "seen")),
    "shown_in_undecorated": (ShownInUndecorated, ShownInUndecorated(1, "seen")),
    "shown_diamond": (ShownDiamond, ShownDiamond(1, "seen")),
    "shown_in_standard": (ShownInStandard, ShownInStandard(1, "seen")),
    "shown_over_default": (ShownOverDefault, ShownOverDefault(1, "seen")),
}
WRONG: dict[str, tuple[Any, Any]] = {name: (declared, declared(1, "seen")) for name, (declared, _) in SHOWN.items()}
for _, _value in WRONG.values():
    _value.token = None  # not in the constructor: an undecorated child has its Pydantic parent's, which refuses it
SAFE: dict[str, tuple[Any, Any]] = {
    "pydantic_child": (PydanticChild, PydanticChild(1, LEAK)),
    "whole_type": (WholeType, WholeType(1, LEAK)),
    "standard_whole_type": (StandardWholeType, StandardWholeType(1, LEAK)),
    "generic": (Data[int], Data(1, LEAK)),
    "pydantic_generic": (PydanticData[int], PydanticData(1, LEAK)),
    "shelf": (Shelf[CardRow], Shelf(ROW)),
    "shelf_child": (CardShelf, CardShelf(ROW)),
    "standard_shelf_child": (StandardCardShelf, StandardCardShelf(ROW)),
    "shelf_of_models": (Shelf[CardModel], Shelf(CardModel(value=1, token=LEAK))),
    "with_property": (WithProperty, WithProperty(1)),
    "with_computed": (WithComputed, WithComputed(1)),
    "row": (CardRow, ROW),
    "row_list": (list[CardRow], [ROW]),
    "row_alias": (Cards, [ROW]),
    "row_page": (Page[CardRow], Page([ROW], None)),
    "row_pair": (Pair, Pair(ROW, 2)),
    "model": (CardModel, CardModel(value=1, token=LEAK)),
    "model_of_any": (RowModel[Any], RowModel[Any](value=1, token=LEAK)),
    "model_or_record": (CardNote | CardModel, CardModel(value=1, token=LEAK)),
    "model_or_bigint": (BigInt | CardModel, CardModel(value=1, token=LEAK)),
}


def _declare(name: str, declared: Any, value: Any) -> None:
    async def handle(self: Any, ctx: Context) -> Any:
        return value

    handle.__annotations__["return"] = declared
    cls = "Show" + name.title().replace("_", "")
    body = {"handle": handle, "policy": "public", "mutates": False, "tool": True, "__module__": __name__, "__doc__": name}
    globals()[cls] = type(cls, (Action,), body)


for _name, (_declared, _value) in {**CHILDREN, **OTHERS, **SHOWN, **SAFE}.items():
    _declare(_name, _declared, _value)
for _name, (_declared, _value) in WRONG.items():
    _declare(f"wrong_{_name}", _declared, _value)
