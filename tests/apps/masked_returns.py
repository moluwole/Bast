"""An app (`database`, `mcp`, `realtime`) whose return types hold a serializer outside a plain result class, in every form
Pydantic follows (tests/test_masked_returns.py, 17tnw2bwghq, 17tnw2bwk1a). Every value a client must not see is `LEAK`.

It is built with the `fresh_process` fixture."""
# pyright: reportIncompatibleVariableOverride=false, reportGeneralTypeIssues=false, reportUntypedFunctionDecorator=false, reportOperatorIssue=false

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from typing import Annotated, Any, Generic, Literal, NewType, TypedDict, TypeVar
from uuid import UUID

import pydantic
import typing_extensions
from pydantic import AfterValidator, BeforeValidator, Field, PlainSerializer, Strict, StringConstraints, WrapSerializer, field_serializer

from bast import Action, Context, HasMany, Model, OffsetPage, Page, field
from bast.cache import Cached
from bast.types import AsString, Id, Int32

T = TypeVar("T")
LEAK: Any = "LEAK"
STARS = "***"
NOW = datetime(2026, 1, 2, tzinfo=UTC)


def stars(value: Any) -> str:
    return STARS


def wrapped_stars(value: Any, handler: Any) -> str:
    return STARS


def written(value: Any, handler: Any) -> Any:
    """Changes nothing: what Pydantic writes of the value is what is sent."""
    return handler(value)


def written_alone(value: Any) -> Any:
    return value


def only_value(card: Any) -> dict[str, Any]:
    return {"value": card.value}


def only_id(note: Any) -> dict[str, Any]:
    return {"id": note.id}


Masked = Annotated[str, PlainSerializer(stars)]
WrapMasked = Annotated[str, WrapSerializer(wrapped_stars)]
type MaskedAlias = Annotated[str, PlainSerializer(stars)]
type MarkedAs[X] = Annotated[X, PlainSerializer(stars)]
type Quoted = "Masked"
type QuotedIn[X] = dict[str, list["Masked"] | X]
type QuotedAs[X] = list["MarkedAs[X]"]
OtherAlias = typing_extensions.TypeAliasType("OtherAlias", Masked)
NewMasked = NewType("NewMasked", Masked)  # pyright: ignore
NewerMasked = NewType("NewerMasked", NewMasked)


class Memo(Model):
    title: str
    code: str = field(hidden=True)

    class Meta:
        global_model = True


@dataclass
class Card:
    value: int
    token: str


@dataclass
class Whole:
    """What it hides is hidden where the type says nothing of it, too."""

    value: int
    token: Annotated[str, Field(exclude=True)] = "LEAK"


MaskedCard = Annotated[Card, PlainSerializer(only_value)]
NewCard = NewType("NewCard", MaskedCard)  # pyright: ignore
type CardAlias = Annotated[Card, PlainSerializer(only_value)]
MaskedMemo = Annotated[Memo, PlainSerializer(only_id)]


@dataclass
class Box(Generic[T]):
    item: T


@pydantic.dataclasses.dataclass
class PydanticBox(Generic[T]):
    item: T


class RowBox(TypedDict, Generic[T]):
    item: T


class SerializedRow(TypedDict, Generic[T]):
    value: T
    token: str

    @field_serializer("token")  # type: ignore[misc]  (Pydantic reads it, though a type checker allows no method here)
    def write(self, value: str) -> str:
        return STARS


class MarkedRow(TypedDict, Generic[T]):
    value: T
    token: Masked


@dataclass
class TextWithMemo:
    memo: Memo
    text: str


@dataclass
class BoxWithMemo(Generic[T]):
    item: T
    memo: Memo


def _memo(title: str = LEAK) -> Any:
    return Memo(id=1, title=title, code="LEAK", created_at=NOW, updated_at=NOW)


CARD = Card(1, LEAK)
ROW = {"value": 1, "token": LEAK}
SENT_ROW = {"value": 1, "token": STARS}


def _page(*items: Any) -> Any:
    return Page(list(items), None)


def _sent(*items: Any) -> Any:
    return {"items": list(items), "next_cursor": None}


NUMBERED: Any = {"total_count": 1, "page": 1, "page_size": 1, "has_next_page": False}

RETURNS: dict[str, tuple[Any, Any, Any]] = {
    # the mark in the return type itself
    "text": (Masked, LEAK, STARS),
    "wrapped": (WrapMasked, LEAK, STARS),
    "listed": (list[Masked], [LEAK], [STARS]),
    "keyed": (dict[str, Masked], {"a": LEAK}, {"a": STARS}),
    "in_a_key": (dict[Masked, int], {LEAK: 1}, {STARS: 1}),
    "optional": (Masked | None, LEAK, STARS),
    "optional_none": (Masked | None, None, None),
    "around_none": (Annotated[str | None, PlainSerializer(stars)], None, STARS),
    "fixed_tuple": (tuple[Masked, int], (LEAK, 1), [STARS, 1]),
    "any_tuple": (tuple[Masked, ...], (LEAK,), [STARS]),
    "in_a_set": (set[Masked], {LEAK}, [STARS]),
    "in_a_mapping": (Mapping[str, Masked], {"a": LEAK}, {"a": STARS}),
    "alias": (MaskedAlias, LEAK, STARS),
    "alias_listed": (list[MaskedAlias], [LEAK], [STARS]),
    "generic_alias": (MarkedAs[str], LEAK, STARS),
    "other_alias": (OtherAlias, LEAK, STARS),
    "quoted": (Quoted, LEAK, STARS),
    "quoted_listed": (list[Quoted], [LEAK], [STARS]),
    "quoted_beside": (QuotedIn[int], {"a": [LEAK], "b": 1}, {"a": [STARS], "b": 1}),
    "quoted_filled": (QuotedAs[str], [LEAK], [STARS]),
    # a serializer that writes another type
    "decimal": (Annotated[Decimal, PlainSerializer(lambda value: str(round(value)))], Decimal("1.55"), "2"),
    "number": (Annotated[datetime, PlainSerializer(lambda value: 5)], NOW, 5),
    "from_a_class": (Annotated[int, PlainSerializer(str)], 5, "5"),
    # around a Bast model
    "memo": (MaskedMemo, _memo(), {"id": 1}),
    "memo_optional": (MaskedMemo | None, _memo(), {"id": 1}),
    "memos": (list[MaskedMemo], [_memo()], [{"id": 1}]),
    "memo_page": (Page[MaskedMemo], _page(_memo()), _sent({"id": 1})),
    "around_memo_page": (Annotated[Page[Memo], PlainSerializer(stars)], _page(_memo()), STARS),
    "around_memos": (Annotated[list[Memo], PlainSerializer(stars)], [_memo()], STARS),
    # a page (17tnw2bwk1a)
    "page": (Page[MaskedCard], _page(CARD), _sent({"value": 1})),
    "page_optional": (Page[MaskedCard] | None, _page(CARD), _sent({"value": 1})),
    "page_alias": (Page[CardAlias], _page(CARD), _sent({"value": 1})),
    "page_new_type": (Page[NewCard], _page(CARD), _sent({"value": 1})),
    "page_text": (Page[Masked], _page(LEAK), _sent(STARS)),
    "pages": (list[Page[MaskedCard]], [_page(CARD)], [_sent({"value": 1})]),
    "around_page": (Annotated[Page[Card], PlainSerializer(stars)], _page(CARD), STARS),
    "offset_page": (
        OffsetPage[MaskedCard], OffsetPage(items=[CARD], **NUMBERED), {"items": [{"value": 1}], **NUMBERED},
    ),
    # a `NewType` (17tnw2bwk1a)
    "new_type": (NewCard, CARD, {"value": 1}),
    "new_type_listed": (list[NewCard], [CARD], [{"value": 1}]),
    "new_type_text": (NewMasked, LEAK, STARS),
    "newer_type_text": (NewerMasked, LEAK, STARS),
}  # fmt: skip
"""A serializer in the return type: the type, the value and what every door sends. GraphQL shows each as `JSON`."""

FILLED: dict[str, tuple[Any, Any, Any]] = {
    "box": (Box[Masked], Box(LEAK), {"item": STARS}),
    "pydantic_box": (PydanticBox[Masked], PydanticBox(LEAK), {"item": STARS}),
    "row_box": (RowBox[Masked], {"item": LEAK}, {"item": STARS}),
    "box_new_type": (Box[NewMasked], Box(LEAK), {"item": STARS}),
    "box_list": (Box[list[Masked]], Box([LEAK]), {"item": [STARS]}),
    "boxes": (Box[Box[Masked]], Box(Box(LEAK)), {"item": {"item": STARS}}),
    "box_listed": (list[Box[Masked]], [Box(LEAK)], [{"item": STARS}]),
    "box_page": (Page[Box[Masked]], _page(Box(LEAK)), _sent({"item": STARS})),
    "serialized_row": (SerializedRow[int], ROW, SENT_ROW),
    "serialized_rows": (list[SerializedRow[int]], [ROW], [SENT_ROW]),
    "marked_row": (MarkedRow[int], ROW, SENT_ROW),
}
"""A generic class that is filled in, which only its declared type can mask (17tnw2bwkn5, cases 1 to 3)."""


# --- a child of the declared class ------------------------------------------------------------------


def _family(decorate: Any, prefix: str) -> dict[str, Any]:
    """A generic parent and its children, all made by one dataclass decorator."""

    @decorate
    class Parent(Generic[T]):
        item: T
        token: str

    @decorate
    class Hides(Parent[T], Generic[T]):
        token: Annotated[str, Field(exclude=True)]

    @decorate
    class HidesSometimes(Parent[T], Generic[T]):
        token: Annotated[str, Field(exclude_if=lambda value: value == "LEAK")]

    @decorate
    class Masks(Parent[T], Generic[T]):
        @field_serializer("token")
        def write(self, value: str) -> str:
            return STARS

    @decorate
    class Marks(Parent[T], Generic[T]):
        token: Masked

    @decorate
    class Adds(Parent[T], Generic[T]):
        more: int = 1

    @decorate
    class Narrows(Parent[str]):
        item: str

    return {f"{prefix}_{cls.__name__}": cls for cls in (Parent, Hides, HidesSometimes, Masks, Marks, Adds, Narrows)}


FAMILIES = {**_family(dataclass, "std"), **_family(pydantic.dataclasses.dataclass, "pyd")}
CHILDREN: dict[str, tuple[Any, Any]] = {}
"""An action declared to return the parent, and the child that it returns: always refused."""
for _kind in ("std", "pyd"):
    _parent = FAMILIES[f"{_kind}_Parent"]
    for _name in ("Hides", "HidesSometimes", "Masks", "Marks", "Adds", "Narrows"):
        _child = FAMILIES[f"{_kind}_{_name}"](LEAK, LEAK)
        _key = f"{_kind}_{''.join(f'_{c.lower()}' if c.isupper() else c for c in _name).strip('_')}"
        CHILDREN[_key] = (_parent[Masked], _child)
        CHILDREN[f"{_key}_listed"] = (list[_parent[Masked]], [_child])
        CHILDREN[f"{_key}_paged"] = (Page[_parent[Masked]], _page(_child))
        CHILDREN[f"{_key}_held"] = (Box[_parent[Masked]], Box(_child))

class Colour(Enum):
    RED = "red"


class Row(TypedDict):
    value: int


@dataclass
class Everything(Generic[T]):
    """A filled generic class with a field of each type that may stand beside a mask."""

    item: T
    text: str
    listed: list[T]
    keyed: dict[str, T]
    pair: tuple[T, int]
    note: str | None = None
    unlisted: Annotated[Any, Field(exclude=True)] = None


LIMITED: dict[str, tuple[Any, Any, Any]] = {
    "conint": (pydantic.conint(strict=True, gt=0, multiple_of=1), 1, 1),
    "conint_bare": (pydantic.conint(), 1, 1),
    "confloat": (pydantic.confloat(strict=True, gt=0, multiple_of=0.5, allow_inf_nan=False), 1.5, 1.5),
    "confloat_bare": (pydantic.confloat(), 1.5, 1.5),
    "condecimal": (pydantic.condecimal(strict=True, max_digits=3, decimal_places=1, allow_inf_nan=False), Decimal("1.5"), "1.5"),
    "condecimal_bare": (pydantic.condecimal(), Decimal("1.5"), "1.5"),
    "condate": (pydantic.condate(strict=True, gt=date(2020, 1, 1)), date(2026, 1, 2), "2026-01-02"),
    "condate_bare": (pydantic.condate(), date(2026, 1, 2), "2026-01-02"),
    "uuid4": (pydantic.UUID4, UUID(int=1), str(UUID(int=1))),
    "uuid7": (pydantic.UUID7, UUID(int=1), str(UUID(int=1))),
    "finite": (pydantic.FiniteFloat, 1.5, 1.5),
    "id": (Id, "7", "7"),
    "int32": (Annotated[int, Int32], 7, 7),
    "decimal_as_string": (Annotated[Decimal, AsString], Decimal("1.5"), "1.5"),
}
"""Types of Pydantic's that only limit what comes in, and of Bast's that say how a door describes the value, each written as
the plain type in it."""


class Envelope(pydantic.BaseModel, Generic[T]):
    item: T


class EnvelopeOfValues(Envelope[T], Generic[T]):
    """One that keeps the value of an enum member in the place of the member."""

    model_config = pydantic.ConfigDict(use_enum_values=True)


def _constructed(tp: Any, value: Any, base: Any = Envelope) -> tuple[Any, Any]:
    """A generic model with a field of the type `tp`, filled with a mask, and an instance that skipped validation."""
    create: Any = pydantic.create_model
    model = create("Limited", __base__=(base[T], Generic[T]), limited=(tp, ...))
    return model[Masked], model[Masked].model_construct(item=LEAK, limited=value)


ALLOWED: dict[str, tuple[Any, Any, Any]] = {
    **LIMITED,
    "str": (str, "a", "a"),
    "int": (int, 1, 1),
    "float": (float, 1.5, 1.5),
    "bool": (bool, True, True),
    "bytes": (bytes, b"a", "a"),
    "decimal": (Decimal, Decimal("1.5"), "1.5"),
    "uuid": (UUID, UUID(int=1), str(UUID(int=1))),
    "date": (date, date(2026, 1, 2), "2026-01-02"),
    "datetime": (datetime, NOW, "2026-01-02T00:00:00Z"),
    "time": (time, time(1, 2), "01:02:00"),
    "timedelta": (timedelta, timedelta(seconds=1), "PT1S"),
    "enum": (Colour, Colour.RED, "red"),
    "literal": (Literal["a", 1], "a", "a"),
    "enum_literal": (Literal[Colour.RED], Colour.RED, "red"),
    "limited": (Annotated[int, Field(gt=0)], 1, 1),
    "checked_after": (Annotated[int, AfterValidator(written_alone)], 1, 1),
    "checked_before": (Annotated[int, BeforeValidator(written_alone)], 1, 1),
    "checked_text": (Annotated[str, StringConstraints(strip_whitespace=True, pattern="a")], "a", "a"),
    "strict": (Annotated[str, Strict()], "a", "a"),
    "optional": (int | None, None, None),
    "union": (int | str, "a", "a"),
    "list": (list[int], [1], [1]),
    "dict": (dict[str, int], {"a": 1}, {"a": 1}),
    "mapping": (Mapping[str, int], {"a": 1}, {"a": 1}),
    "tuple": (tuple[int, str], (1, "a"), [1, "a"]),
    "long_tuple": (tuple[int, ...], (1, 2), [1, 2]),
    "set": (set[int], {1}, [1]),
    "frozenset": (frozenset[int], frozenset({1}), [1]),
    "dataclass": (Card, Card(1, "seen"), {"value": 1, "token": "seen"}),
    "pydantic_dataclass": (PydanticBox[int], PydanticBox(1), {"item": 1}),
    "row": (Row, {"value": 1}, {"value": 1}),
    "page": (Page[int], _page(1), _sent(1)),
    "offset_page": (OffsetPage[int], OffsetPage(items=[1], **NUMBERED), {"items": [1], **NUMBERED}),
}
"""Each type that may stand beside a mask, with a value of it and what every door sends."""
for _name, (_type, _value, _written) in ALLOWED.items():
    RETURNS[f"beside_{_name}"] = (tuple[Masked, _type], (LEAK, _value), [STARS, _written])
    RETURNS[f"wrapped_{_name}"] = (
        tuple[Masked, Annotated[_type, WrapSerializer(written)]], (LEAK, _value), [STARS, _written],
    )
FILLED["everything"] = (
    Everything[Masked], Everything(LEAK, "a", [LEAK], {"a": LEAK}, (LEAK, 1), None, Whole(1)),
    {"item": STARS, "text": "a", "listed": [STARS], "keyed": {"a": STARS}, "pair": [STARS, 1], "note": None},
)

MISPLACED: dict[str, tuple[Any, Any]] = {
    **{f"for_{name}": (tuple[Masked, tp], (LEAK, Whole(1))) for name, (tp, _, _) in ALLOWED.items()},
    **{
        f"for_wrapped_{name}": (tuple[Masked, Annotated[tp, WrapSerializer(written)]], (LEAK, Whole(1)))
        for name, (tp, _, _) in ALLOWED.items()
    },
    "for_a_wrapped_memo": (tuple[Masked, Annotated[Memo, WrapSerializer(written)]], (LEAK, Whole(1))),
    "for_a_memo": (tuple[Masked, Memo], (LEAK, Whole(1))),
    "for_memos": (tuple[Masked, list[Memo]], (LEAK, [Whole(1)])),
    "for_a_literal": (tuple[Masked, Literal["a"]], (LEAK, Whole(1))),
    "for_a_box": (Box[Masked], Whole(1)),
}
"""An object where another type is declared, beside a masked value: always refused."""

class OwnMask(pydantic.BaseModel):
    token: Masked


HoldsBox: Any = pydantic.create_model("HoldsBox", held=(Box[Masked], ...))
HoldsRow: Any = pydantic.create_model("HoldsRow", held=(SerializedRow[int], ...))
FILLED["box_held"] = (HoldsBox, HoldsBox(held=Box(LEAK)), {"held": {"item": STARS}})
FILLED["serialized_row_held"] = (HoldsRow, HoldsRow.model_construct(held={"value": 1, "token": LEAK}), {"held": {"value": 1, "token": STARS}})


class OwnWriter(pydantic.BaseModel):
    token: str

    @pydantic.model_serializer
    def write(self) -> dict[str, str]:
        return {"token": STARS}


class OwnWriterChild(OwnWriter):
    """It writes itself as its parent does."""


UNIONS: dict[str, tuple[Any, Any, Any]] = {
    "union_of_classes": (OwnMask | Whole, OwnMask(token=LEAK), {"token": STARS}),
    "union_of_the_other_class": (OwnMask | Whole, Whole(1), {"value": 1}),
    "union_of_a_class_and_text": (tuple[Masked, OwnMask | str], (LEAK, OwnMask(token=LEAK)), [STARS, {"token": STARS}]),
    "union_of_the_text": (tuple[Masked, OwnMask | str], (LEAK, "a"), [STARS, "a"]),
    "union_of_a_record": (tuple[Masked, Memo | OwnMask], (LEAK, OwnMask(token=LEAK)), [STARS, {"token": STARS}]),
    "union_of_a_filled_class": (Box[Masked] | int, Box(LEAK), {"item": STARS}),
    "union_of_a_number": (Box[Masked] | int, 5, 5),
    "union_of_a_masked_list": (list[Masked] | str, [LEAK], [STARS]),
    "union_with_none": (Box[Masked | None], Box(LEAK), {"item": STARS}),
    "union_with_none_of_a_field": (Box[Masked | None], Box(None), {"item": None}),
    "union_of_one_that_writes_itself": (tuple[Masked, OwnWriter | None], (LEAK, OwnWriter(token=LEAK)), [STARS, {"token": STARS}]),
    "union_of_none_or_one": (tuple[Masked, None | OwnWriterChild], (LEAK, OwnWriterChild(token=LEAK)), [STARS, {"token": STARS}]),
    "union_that_no_mask_is_beside": (OwnWriter | str, OwnWriter(token=LEAK), {"token": STARS}),
    "union_under_a_serializer": (Annotated[int | str, PlainSerializer(stars)], LEAK, STARS),
}
MISPLACED.update({
    "for_a_class_or_text": (tuple[Masked, OwnMask | str], (LEAK, Whole(1))),
    "for_a_filled_class_or_a_number": (Box[Masked] | int, Whole(1)),
})  # fmt: skip
RETURNS.update(UNIONS)


BESIDE = {"beside_a_memo": (BoxWithMemo[Masked], BoxWithMemo(LEAK, _memo("seen")), None),
          "tuple_with_a_memo": (tuple[Memo, Masked], (_memo("seen"), LEAK), None),
          "class_with_a_memo": (tuple[Masked, TextWithMemo], (LEAK, TextWithMemo(_memo("seen"), "seen")), None)}  # fmt: skip
"""A record beside a masked value: a page template gets the record's visible fields."""

FILLED.update({f"constructed_{name}": (*_constructed(tp, value), {"item": STARS, "limited": sent}) for name, (tp, value, sent) in LIMITED.items()})
MISPLACED.update({f"for_constructed_{name}": _constructed(tp, Whole(1)) for name, (tp, _, _) in LIMITED.items()})
ENUMS: dict[str, tuple[Any, Any]] = {
    "enum": (Colour, "red"),
    "str_enum": (Enum("Text", {"A": "a"}, type=str), "a"),
    "int_enum": (Enum("Number", {"A": 1}, type=int), 1),
    "float_enum": (Enum("Part", {"A": 1.5}, type=float), 1.5),
    "optional_enum": (Colour | None, "red"),
}
for name, (tp, value) in ENUMS.items():
    FILLED[f"value_of_{name}"] = (*_constructed(tp, value, EnvelopeOfValues), {"item": STARS, "limited": value})
    MISPLACED[f"for_value_of_{name}"] = _constructed(tp, Whole(1), EnvelopeOfValues)
    MISPLACED[f"for_value_of_{name}_in_a_dict"] = _constructed(tp, {"a": Whole(1)}, EnvelopeOfValues)
class Plain(pydantic.BaseModel):
    value: int


class PlainChild(Plain):
    secret: str = Field(default="LEAK", exclude=True)


@dataclass
class WholeChild(Whole):
    """Another class than the declared one."""


KeptAlias = typing_extensions.TypeAliasType("KeptAlias", Whole)
KeptName = NewType("KeptName", Whole)
FILLED["model"] = (tuple[Masked, Plain], (LEAK, Plain(value=1)), [STARS, {"value": 1}])
MISPLACED.update({
    "for_model": (tuple[Masked, Plain], (LEAK, Whole(1))),
    "child_for_model": (tuple[Masked, Plain], (LEAK, PlainChild(value=1))),
    "for_alias": (tuple[Masked, KeptAlias], (LEAK, WholeChild(1))),
    "for_new_type": (tuple[Masked, KeptName], (LEAK, WholeChild(1))),
    "for_none": (tuple[Masked, None], (LEAK, Whole(1))),
})
REFUSED = {form: (declared, value, None) for form, (declared, value) in {**CHILDREN, **MISPLACED}.items()}
ANSWERS = {**RETURNS, **FILLED, **REFUSED, **BESIDE, "card": (Card, CARD, None), "around_card": (MaskedCard, CARD, None)}


def _show(name: str, declared: Any, value: Any, prefix: str = "Show", **options: Any) -> type[Action]:
    async def handle(self: Action, ctx: Context) -> Any:
        return value

    handle.__annotations__["return"] = declared
    class_name = prefix + "".join(word.title() for word in name.split("_"))
    body = {"handle": handle, "policy": "public", "mutates": False, "tool": True, "__module__": __name__, "__doc__": name}
    return type(class_name, (Action,), {**body, **options})


for _name, (_declared, _value, _written) in ANSWERS.items():
    _action = _show(_name, _declared, _value)
    globals()[_action.__name__] = _action


class Folder(Model):
    name: str
    code: str = field(hidden=True)
    sheets: HasMany["Sheet"]

    class Meta:
        global_model = True


class Sheet(Model):
    text: str
    folder: Folder

    class Meta:
        global_model = True


@dataclass
class SheetInFolder(Generic[T]):
    item: T
    sheet: Sheet
    folder: Folder
    sheets: list[Sheet]


RELATED: dict[str, tuple[Any, Callable[[Any, Any], Any]]] = {
    "beside": (tuple[Masked, Sheet], lambda sheet, folder: (LEAK, sheet)),
    "boxed": (Box[tuple[Masked, Sheet]], lambda sheet, folder: Box((LEAK, sheet))),
    "wrapped": (tuple[Masked, Annotated[Sheet, WrapSerializer(written)]], lambda sheet, folder: (LEAK, sheet)),
    "paged": (Page[tuple[Masked, Sheet]], lambda sheet, folder: _page((LEAK, sheet))),
    "many": (tuple[Masked, Folder], lambda sheet, folder: (LEAK, folder)),
    "declared": (SheetInFolder[Masked], lambda sheet, folder: SheetInFolder(LEAK, sheet, sheet.folder, list(folder.sheets))),
}
"""A record with a relation that `with_related` loaded: the return type, and the result made of it."""


async def _related() -> tuple[Sheet, Folder]:
    return (
        await Sheet.query().with_related("folder").first_or_fail(),
        await Folder.query().with_related("sheets").first_or_fail(),
    )


def _show_related(name: str, declared: Any, made: Any) -> type[Action]:
    async def handle(self: Action, ctx: Context) -> Any:
        return made(*await _related())

    handle.__annotations__["return"] = declared
    body = {"handle": handle, "policy": "public", "mutates": False, "tool": True, "__module__": __name__, "__doc__": name}
    return type(f"Related{name.title()}", (Action,), body)


for _name, (_declared, _made) in RELATED.items():
    _action = _show_related(_name, _declared, _made)
    globals()[_action.__name__] = _action


class SaveSheet(Action):
    """Saves a sheet in a folder."""

    policy = "public"

    async def handle(self, ctx: Context) -> int:
        folder = Folder(name="FOLDER", code="LEAK")
        await folder.save()
        await Sheet(text="SHEET", folder=folder).save()
        return 1


CachedText = _show("text", Masked, LEAK, "Cached", cached=Cached(ttl=60, tags=()))
CachedBox = _show("box", Box[Masked], Box(LEAK), "Cached", cached=Cached(ttl=60, tags=()))


class SaveAndMismatch(Action):
    """Saves a record, then returns a value that is not of its masked type."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context) -> Box[Masked]:
        await Memo(title="saved", code="LEAK").save()
        wrong: Any = {"item": "LEAK"}
        return wrong
