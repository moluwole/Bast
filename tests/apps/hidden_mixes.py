"""An app (`database`, `mcp`) whose actions return a hidden key beside something else: a parent class that shows it, a loose
type, a record (tests/test_hidden_mixes.py, 17tnw2bwghf). Every hidden value is `LEAK`.

It declares its model itself, so it is built with the `fresh_process` fixture."""

import collections
import enum
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Generic, Literal, NamedTuple, NewType, TypedDict, TypeVar

import annotated_types
import typing_extensions
from pydantic import BaseModel, Field, JsonValue, PlainSerializer, SerializeAsAny, field_serializer

from bast import Action, Context, Model, Page

T = TypeVar("T")
Hidden = Annotated[str, Field(exclude=True)]


class MixedNote(Model):
    title: str

    class Meta:
        global_model = True


@dataclass
class MixedShows:
    token: str


@dataclass
class MixedHides(MixedShows):
    token: Hidden


@dataclass
class MixedHidesLater(MixedHides):
    pass


@dataclass
class MixedTop:
    token: str


@dataclass
class MixedMiddle(MixedTop):
    pass


@dataclass
class MixedLow(MixedMiddle):
    token: Hidden


class MixedClear(BaseModel):
    token: str


class MixedMasking(MixedClear):
    @field_serializer("token")
    def _mask(self, value: str) -> str:
        return "***"


@dataclass
class MixedMarked:
    token: Hidden


@dataclass
class MixedMarkedChild(MixedMarked):
    token: Hidden


class MixedShowsModel(BaseModel):
    token: str


class MixedHidesModel(MixedShowsModel):
    token: Hidden


@dataclass
class MixedOpen(Generic[T]):
    value: T
    token: str


@dataclass
class MixedOpenHides(MixedOpen[int]):
    token: Hidden


@dataclass
class MixedCard:
    token: Hidden


@dataclass
class MixedData(Generic[T]):
    value: T
    token: Hidden


class MixedRow(TypedDict, Generic[T]):
    value: T
    token: Hidden


class MixedLaterRow(typing_extensions.TypedDict, Generic[T]):
    value: T
    token: Hidden


class MixedMetaRow(TypedDict, Generic[T]):
    value: T
    meta: Any
    token: Hidden


class MixedFlag(enum.Flag):
    ON = 1


class MixedColor(enum.StrEnum):
    RED = "red"


class MixedPlainClass:
    pass


class MixedMaskedRow(TypedDict, Generic[T]):
    value: T
    name: Annotated[str, PlainSerializer(lambda value: "***")]
    token: Hidden


class MixedNotedRow(TypedDict, Generic[T]):
    value: T
    note: Annotated[str, Field(max_length=5), annotated_types.MinLen(1), "a note"]
    token: Hidden


class MixedBareRow(TypedDict, Generic[T]):
    value: T


class MixedOuterRow(TypedDict, Generic[T]):
    value: T
    row: MixedRow[int]


class MixedPairShows(NamedTuple):
    shown: MixedShows


class MixedPairLoose(NamedTuple):
    row: MixedCard
    extra: Any


class MixedPairObject(NamedTuple):
    row: MixedCard
    extra: object


class MixedPairRowShows(NamedTuple):
    row: MixedRow[int]
    shown: MixedShows


class MixedPairRowLoose(NamedTuple):
    row: MixedRow[int]
    extra: Any


@dataclass
class MixedBox(Generic[T]):
    row: T


type MixedAny = Any | MixedData[int]
type MixedAnyRow = Any | MixedRow[int]
type MixedOf[X] = tuple[X, MixedRow[int]]
MixedShowsNamed: Any = NewType("MixedShowsNamed", MixedShows)
MixedTopNamed: Any = NewType("MixedTopNamed", MixedTop)
MixedClearNamed: Any = NewType("MixedClearNamed", MixedClear)
MixedShowsModelNamed: Any = NewType("MixedShowsModelNamed", MixedShowsModel)

MixedBareDict: Any = dict
LEAK = "LEAK"
ROW: Any = {"value": 1, "token": LEAK}
CARD: Any = MixedCard(LEAK)
DATA: Any = MixedData(1, LEAK)
MIXES: dict[str, tuple[Any, Any]] = {
    # a child hides what its parent, the declared class, shows
    "child_new_type": (MixedShowsNamed, MixedHides(LEAK)),
    "child_new_type_model": (MixedShowsModelNamed, MixedHidesModel(token=LEAK)),
    "child_named_tuple": (MixedPairShows, MixedPairShows(MixedHides(LEAK))),
    "child_generic": (MixedOpen[int], MixedOpenHides(1, LEAK)),
    "child_beside_row": (tuple[MixedBareRow[int], MixedShowsNamed], ({"value": 1}, MixedHides(LEAK))),
    "child_or_row": (MixedShowsNamed | MixedRow[int], MixedHides(LEAK)),
    "grandchild_or_row": (MixedShowsNamed | MixedRow[int], MixedHidesLater(LEAK)),
    "grandchild_only": (MixedTopNamed | MixedRow[int], MixedLow(LEAK)),
    "child_serializer": (MixedClearNamed | MixedRow[int], MixedMasking(token=LEAK)),
    "child_model_or_row": (MixedShowsModelNamed | MixedRow[int], MixedHidesModel(token=LEAK)),
    "child_generic_or_row": (MixedOpen[int] | MixedRow[int], MixedOpenHides(1, LEAK)),
    # a class with a hidden field beside a loose type
    "record_or_data": (MixedNote | MixedData[int], DATA),
    "records_or_data": (list[MixedNote | MixedData[int]], [DATA]),
    "any_or_data": (Any | MixedData[int], DATA),
    "alias_any_or_data": (MixedAny, DATA),
    "any_beside_data": (tuple[Any, MixedData[int]], (CARD, DATA)),
    "dict_any_or_data": (dict[str, Any] | MixedData[int], {"card": CARD}),
    "named_tuple_any": (MixedPairLoose, MixedPairLoose(CARD, CARD)),
    "named_tuple_object": (MixedPairObject, MixedPairObject(CARD, CARD)),
    "as_any": (SerializeAsAny[MixedData[int]], DATA),
    # a loose type beside a `TypedDict`
    "any_beside_bare_row": (tuple[Any, MixedBareRow[int]], (CARD, {"value": 1})),
    "any_or_row": (Any | MixedRow[int], CARD),
    "alias_any_or_row": (MixedAnyRow, CARD),
    "json_or_row": (JsonValue | MixedRow[int], CARD),
    "bare_dict_or_row": (MixedBareDict | MixedRow[int], {"card": CARD}),
    "dict_any_or_row": (dict[str, Any] | MixedRow[int], {"card": CARD}),
    "as_any_or_row": (SerializeAsAny[MixedData[int]] | MixedRow[int], DATA),
    "record_or_data_or_row": (MixedNote | MixedData[int] | MixedRow[int], DATA),
    "alias_argument_any": (list[MixedOf[Any]], []),
    # a `TypedDict` that hides a key, beside nothing that could show more than before
    "later_row": (MixedLaterRow[int], ROW),
    "later_rows": (list[MixedLaterRow[int]], [ROW]),
    "outer_row": (MixedOuterRow[int], {"value": 1, "row": ROW}),
    "row_in_bare_row": (MixedBareRow[MixedRow[int]], {"value": ROW}),
    "marked_parent_beside_row": (tuple[MixedMarked, MixedRow[int]], (MixedMarkedChild(LEAK), ROW)),
    "model_or_row": (MixedClear | MixedRow[int], ROW),
    "alias_argument": (MixedOf[int], (1, ROW)),
    "rows": (tuple[MixedRow[int], ...], (ROW, ROW)),
    "described_row": (MixedNotedRow[int], {**ROW, "note": "a"}),
}
"""Forms no door may send a `LEAK` in: a name, the return annotation and the value answered."""

LIMITS: dict[str, tuple[Any, Any]] = {
    "limit_any_beside_row": (tuple[Any, MixedRow[int]], (CARD, ROW)),
    "limit_named_tuple_any": (MixedPairRowLoose, MixedPairRowLoose(ROW, CARD)),
    "limit_child_beside_row": (MixedPairRowShows, MixedPairRowShows(ROW, MixedHides(LEAK))),
    "limit_any_in_row": (MixedMetaRow[int], {**ROW, "meta": CARD}),
    "limit_any_or_row": (Any | MixedRow[int], ROW),
    "limit_record_or_row": (MixedNote | MixedRow[int], ROW),
    "limit_data_beside_row": (tuple[MixedData[int], MixedRow[int]], (DATA, ROW)),
    "limit_data_or_row": (MixedData[int] | MixedRow[int], ROW),
    "limit_box": (MixedBox[MixedRow[int]], MixedBox(ROW)),
    "limit_page_data_or_row": (Page[MixedData[int] | MixedRow[int]], Page([DATA, ROW], None)),
    "limit_enum_in_row": (MixedRow[MixedColor], {"value": MixedColor.RED, "token": LEAK}),
    "limit_literal_in_row": (MixedRow[Literal["a"]], {"value": "a", "token": LEAK}),
    "limit_sequence": (Sequence[MixedRow[int]], [ROW]),
    "limit_iterable": (Iterable[MixedRow[int]], [ROW]),
    "limit_collection": (Collection[MixedRow[int]], [ROW]),
    "limit_default_dict": (collections.defaultdict[str, MixedRow[int]], {"a": ROW}),
    "limit_masked_row": (MixedMaskedRow[int], {**ROW, "name": "seen"}),
    "limit_plain_class": (MixedRow[MixedPlainClass], ROW),
}
"""Forms where the `TypedDict`'s key is still sent, as before (docs/limitations.md, "Hidden fields")."""

FLAG: tuple[Any, Any] = (tuple[MixedFlag, MixedRow[int]], (MixedFlag.ON, ROW))
"""An enum whose value is no string is an error on every door but GraphQL, as before."""


def _action(name: str, returns: Any, value: Any) -> None:
    async def handle(self: Action, ctx: Context) -> Any:
        return value

    handle.__annotations__ = {"ctx": Context, "return": returns}
    body = {"__doc__": f"{name}.", "__module__": __name__, "policy": "public", "mutates": False, "tool": True, "handle": handle}
    type("Mixed" + name.title().replace("_", ""), (Action,), {**body, "name": name})


for _name, (_tp, _value) in (MIXES | LIMITS | {"flag_beside_row": FLAG}).items():
    _action(_name, _tp, _value)
