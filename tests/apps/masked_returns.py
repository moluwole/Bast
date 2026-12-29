"""An app (`database`, `mcp`, `realtime`) whose return types hold a serializer outside a plain result class, in every form
Pydantic follows (tests/test_masked_returns.py, 17tnw2bwghq, 17tnw2bwk1a). Every value a client must not see is `LEAK`.

It is built with the `fresh_process` fixture."""
# pyright: reportIncompatibleVariableOverride=false, reportGeneralTypeIssues=false, reportUntypedFunctionDecorator=false, reportOperatorIssue=false

import collections
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, Generic, Literal, NamedTuple, NewType, TypedDict, TypeVar

import pydantic
import typing_extensions
from pydantic import Field, PlainSerializer, WrapSerializer, field_serializer
from pydantic_core import core_schema

from bast import Action, Context, Model, OffsetPage, Page, field
from bast.cache import Cached

T = TypeVar("T")
LEAK: Any = "LEAK"
STARS = "***"
NOW = datetime(2026, 1, 2, tzinfo=UTC)


def stars(value: Any) -> str:
    return STARS


def wrapped_stars(value: Any, handler: Any) -> str:
    return STARS


def only_value(card: Any) -> dict[str, Any]:
    return {"value": card.value}


def only_id(note: Any) -> dict[str, Any]:
    return {"id": note.id}


class HookMark:
    """An `Annotated` item that sets its serializer itself."""

    def __get_pydantic_core_schema__(self, source: Any, handler: Any) -> Any:
        schema = handler(source)
        schema["serialization"] = core_schema.plain_serializer_function_ser_schema(stars)
        return schema


Masked = Annotated[str, PlainSerializer(stars)]
WrapMasked = Annotated[str, WrapSerializer(wrapped_stars)]
type MaskedAlias = Annotated[str, PlainSerializer(stars)]
type MarkedAs[X] = Annotated[X, PlainSerializer(stars)]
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


class Pair(NamedTuple):
    value: int
    token: Masked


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


class PairWithMemo(NamedTuple):
    memo: Memo
    token: Masked


NewWithMemo = NewType("NewWithMemo", PairWithMemo)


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
    "in_a_deque": (collections.deque[Masked], collections.deque([LEAK]), [STARS]),
    "in_a_sequence": (Sequence[Masked], [LEAK], [STARS]),
    "in_a_mapping": (Mapping[str, Masked], {"a": LEAK}, {"a": STARS}),
    "beside_any": (tuple[Masked, Any], (LEAK, Whole(1)), [STARS, {"value": 1}]),
    "in_a_union": (Masked | int, LEAK, STARS),
    "named_tuple": (Pair, Pair(1, LEAK), [1, STARS]),
    "named_tuples": (list[Pair], [Pair(1, LEAK)], [[1, STARS]]),
    "alias": (MaskedAlias, LEAK, STARS),
    "alias_listed": (list[MaskedAlias], [LEAK], [STARS]),
    "generic_alias": (MarkedAs[str], LEAK, STARS),
    "other_alias": (OtherAlias, LEAK, STARS),
    "hook": (Annotated[str, HookMark()], LEAK, STARS),
    # a serializer that writes another type
    "decimal": (Annotated[Decimal, PlainSerializer(lambda value: str(round(value)))], Decimal("1.55"), "2"),
    "number": (Annotated[datetime, PlainSerializer(lambda value: 5)], NOW, 5),
    "from_a_class": (Annotated[str, PlainSerializer(pydantic.SecretStr)], LEAK, "**********"),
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

MISPLACED: dict[str, tuple[Any, Any]] = {
    "for_a_memo": (tuple[Masked, Memo], (LEAK, Whole(1))),
    "for_memos": (tuple[Masked, list[Memo]], (LEAK, [Whole(1)])),
    "for_a_literal": (tuple[Masked, Literal["a"]], (LEAK, Whole(1))),
    "for_a_box": (Box[Masked], Whole(1)),
    "for_text": (tuple[Masked, str], (LEAK, Whole(1))),
}
"""An object where another type is declared, beside a masked value: always refused."""


BESIDE = {"beside_a_memo": (BoxWithMemo[Masked], BoxWithMemo(LEAK, _memo("seen")), None),
          "pair_with_a_memo": (PairWithMemo, PairWithMemo(_memo("seen"), LEAK), None),
          "new_type_with_a_memo": (NewWithMemo, NewWithMemo(PairWithMemo(_memo("seen"), LEAK)), None)}  # fmt: skip
"""A record beside a masked value: a page template gets the record's visible fields."""

REFUSED = {form: (declared, value, None) for form, (declared, value) in {**CHILDREN, **MISPLACED}.items()}
ANSWERS = {**RETURNS, **FILLED, **REFUSED, **BESIDE, "card": (Card, CARD, None), "around_card": (MaskedCard, CARD, None)}


def _show(name: str, declared: Any, value: Any, prefix: str = "Show", **options: Any) -> type[Action]:
    async def handle(self: Action, ctx: Context) -> Any:
        return value

    handle.__annotations__["return"] = declared
    class_name = prefix + "".join(word.title() for word in name.split("_"))
    body = {"handle": handle, "policy": "public", "mutates": False, "tool": True, "__module__": __name__, "__doc__": name}
    return type(class_name, (Action,), {**body, **options})


for _name, (_declared, _value, _) in ANSWERS.items():
    _action = _show(_name, _declared, _value)
    globals()[_action.__name__] = _action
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
