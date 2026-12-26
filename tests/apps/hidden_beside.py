"""An app (`database`, `mcp`) whose actions return, beside a `TypedDict` that hides a key, something only the value's own
class can hide or mask (tests/test_hidden_beside.py, 17tnw2bwghf). Every such value is `LEAK`.

It declares its model itself, so it is built with the `fresh_process` fixture."""
# pyright: reportIncompatibleVariableOverride=false, reportUntypedNamedTuple=false, reportMissingTypeArgument=false

import collections
import collections.abc
import enum
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any, Generic, NamedTuple, NewType, TypedDict, TypeVar

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    Json,
    PlainSerializer,
    RootModel,
    SecretStr,
    computed_field,
    model_serializer,
)
from pydantic_core import core_schema

from bast import Action, Context, Model

T = TypeVar("T")
Hidden = Annotated[str, Field(exclude=True)]
Masked = Annotated[str, PlainSerializer(lambda value: "***")]
type MaskedAlias = Masked
LEAK: Any = "LEAK"


class BesideNote(Model):
    title: str

    class Meta:
        global_model = True


class BesideRow(TypedDict, Generic[T]):
    v: T
    token: Hidden


class BesideCardRow(TypedDict):
    label: str
    token: Hidden


@dataclass(frozen=True)
class BesideCard:
    label: str
    token: Hidden


@dataclass
class BesideData(Generic[T]):
    v: T
    token: Hidden


R = BesideRow[int]
CARD: Any = BesideCard("a", LEAK)
DATA: Any = BesideData(1, LEAK)
CARD_ROW: Any = {"label": "a", "token": LEAK}


# --- a parent class, and a child that hides or masks more (each form has its own parent) ---------------


class BesideParent(BaseModel):
    token: str


class BesideSecretParent(BaseModel):
    token: str


class BesideSecretChild(BesideSecretParent):
    token: SecretStr  # pyright: ignore


class BesideMaskedParent(BaseModel):
    token: str


class BesideMaskedChild(BesideMaskedParent):
    token: Masked


class BesideAliasMaskedParent(BaseModel):
    token: str


class BesideAliasMaskedChild(BesideAliasMaskedParent):
    token: MaskedAlias


class BesideMaybeMaskedParent(BaseModel):
    token: str


class BesideMaybeMaskedChild(BesideMaybeMaskedParent):
    token: Masked | None  # pyright: ignore


class BesideEncoderParent(BaseModel):
    token: str


class BesideEncoderChild(BesideEncoderParent):
    model_config = ConfigDict(json_encoders={str: lambda value: "***"})


class BesideSchemaParent(BaseModel):
    token: str


class BesideSchemaChild(BesideSchemaParent):
    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: Any) -> Any:
        masked = core_schema.plain_serializer_function_ser_schema(lambda value: "***")
        return {**handler(source), "serialization": masked}


class BesideFieldMaskedParent(BaseModel):
    token: str


class BesideFieldMaskedChild(BesideFieldMaskedParent):
    token: Masked


class BesideLateParent(BaseModel):
    token: str


class BesideFieldLateParent(BaseModel):
    token: str


@dataclass
class BesideLateDataParent:
    token: str


def _late(parent: Any = BesideLateParent) -> Any:
    """An instance of a child made only now, after the app started."""

    class BesideLate(parent):
        token: Hidden

    return BesideLate(token=LEAK)


def _late_data() -> Any:
    @dataclass
    class BesideLateData(BesideLateDataParent):
        token: Hidden

    return BesideLateData(LEAK)


@dataclass
class BesideParentData:
    token: str


class BesideHides(BesideParent):
    token: Hidden


class BesideHolder(BaseModel):
    i: BesideParent


class BesideNarrowHolder(BesideHolder):
    i: BesideHides


@dataclass
class BesideHidesData(BesideParentData):
    token: Hidden


@dataclass
class BesideHolderData:
    i: BesideParentData


@dataclass
class BesideNarrowHolderData(BesideHolderData):
    i: BesideHidesData


class BesideDictHolder(BaseModel):
    i: dict[str, str]


class BesideRowHolder(BesideDictHolder):
    i: BesideCardRow  # pyright: ignore


@dataclass
class BesideAnyHolder:
    i: Any


@dataclass
class BesideCardHolder(BesideAnyHolder):
    i: BesideCard


class BesideListed(BaseModel):
    t: list[str]


class BesideMaskedListed(BesideListed):
    t: list[Masked]


class BesideComputed(BaseModel):
    a: int

    @computed_field
    @property
    def c(self) -> dict[str, str]:
        return {}


class BesideNarrowComputed(BesideComputed):
    @computed_field
    @property
    def c(self) -> BesideCardRow:  # pyright: ignore
        return CARD_ROW


class BesideRoot(RootModel[str]):
    pass


class BesideMaskedRoot(BesideRoot):
    @model_serializer
    def _mask(self) -> str:
        return "***"


class BesideRootHolder(RootModel[BesideParent]):
    pass


class BesideNarrowRoot(BesideRootHolder):
    root: BesideHides


class BesideOpen(BaseModel, Generic[T]):
    v: T
    token: str


class BesideOpenHides(BesideOpen[T], Generic[T]):
    token: Hidden


class BesideOpenPair(NamedTuple):
    b: BesideOpen[int]


SecretNamed: Any = NewType("SecretNamed", BesideSecretParent)
MaskedNamed: Any = NewType("MaskedNamed", BesideMaskedParent)
AliasMaskedNamed: Any = NewType("AliasMaskedNamed", BesideAliasMaskedParent)
MaybeMaskedNamed: Any = NewType("MaybeMaskedNamed", BesideMaybeMaskedParent)
EncoderNamed: Any = NewType("EncoderNamed", BesideEncoderParent)
SchemaNamed: Any = NewType("SchemaNamed", BesideSchemaParent)
LateNamed: Any = NewType("LateNamed", BesideLateParent)
LateDataNamed: Any = NewType("LateDataNamed", BesideLateDataParent)
HolderNamed: Any = NewType("HolderNamed", BesideHolder)
HolderDataNamed: Any = NewType("HolderDataNamed", BesideHolderData)
DictHolderNamed: Any = NewType("DictHolderNamed", BesideDictHolder)
AnyHolderNamed: Any = NewType("AnyHolderNamed", BesideAnyHolder)
ListedNamed: Any = NewType("ListedNamed", BesideListed)
ComputedNamed: Any = NewType("ComputedNamed", BesideComputed)
OpenNamed: Any = NewType("OpenNamed", BesideOpen[int])

# --- types that Pydantic writes by guessing -----------------------------------------------------------

type NoteAlias = BesideNote
NoteNamed: Any = NewType("NoteNamed", BesideNote)
Untyped = collections.namedtuple("Untyped", ["x"])  # noqa: PYI024
Partly = collections.namedtuple("Partly", ["a", "x"])  # noqa: PYI024


class BesidePartly(Partly):
    a: int


class BesideOpenRow(TypedDict, Generic[T]):
    v: T


class BesideOuterRow(TypedDict, Generic[T]):
    o: BesideOpenRow  # pyright: ignore
    v: T


type OpenRowAlias[X] = BesideOpenRow | BesideRow[X]


class BesideExtraRow(TypedDict, Generic[T]):
    __pydantic_config__ = ConfigDict(extra="allow")  # pyright: ignore
    v: T


class BesideEnum(enum.Enum):
    A = BesideCard("a", "LEAK")


class BesideCustom:
    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: Any) -> Any:
        return core_schema.any_schema()


# --- a class beside the hidden key, in a field --------------------------------------------------------


class BesideAddress(BaseModel):
    street: str


class BesidePrivateAddress(BesideAddress):
    street: Hidden


class BesidePerson(BaseModel):
    address: BesideAddress


class BesideCustomer(BesidePerson):
    address: BesidePrivateAddress


class BesideOwned(TypedDict, Generic[T]):
    v: T
    owner: BesidePerson
    key: Hidden


class BesideOwnedPair(NamedTuple):
    row: BesideCardRow
    owner: BesidePerson


class BesideUntypedPair(NamedTuple):
    row: BesideCardRow
    q: Untyped


class BesideMaskedOwnerRow(TypedDict, Generic[T]):
    p: BesideFieldMaskedParent
    v: T
    key: Hidden


class BesideLateOwnerRow(TypedDict, Generic[T]):
    p: BesideFieldLateParent
    v: T
    key: Hidden


class BesideOuterKeyRow(TypedDict, Generic[T]):
    o: BesideOpenRow  # pyright: ignore
    v: T
    key: Hidden


CUSTOMER: Any = BesideCustomer(address=BesidePrivateAddress(street=LEAK))
SEEN_ROW: Any = {"label": "a", "token": "k"}
Note: Any = BesideNote
FORMS: dict[str, tuple[Any, Callable[[], Any]]] = {
    # a child class hides or masks more than its parent, the declared class
    "generic_model": (OpenNamed | R, lambda: BesideOpenHides[int](v=1, token=LEAK)),
    "generic_model_pair": (BesideOpenPair | R, lambda: BesideOpenPair(BesideOpenHides[int](v=1, token=LEAK))),
    "narrow_model": (HolderNamed | R, lambda: BesideNarrowHolder(i=BesideHides(token=LEAK))),
    "narrow_data": (HolderDataNamed | R, lambda: BesideNarrowHolderData(BesideHidesData(LEAK))),
    "narrow_dict": (DictHolderNamed | R, lambda: BesideRowHolder(i=CARD_ROW)),
    "narrow_any": (AnyHolderNamed | R, lambda: BesideCardHolder(CARD)),
    "secret_child": (SecretNamed | R, lambda: BesideSecretChild(token=LEAK)),
    "masked_child": (MaskedNamed | R, lambda: BesideMaskedChild(token=LEAK)),
    "alias_masked_child": (AliasMaskedNamed | R, lambda: BesideAliasMaskedChild(token=LEAK)),
    "maybe_masked_child": (MaybeMaskedNamed | R, lambda: BesideMaybeMaskedChild(token=LEAK)),
    "masked_list_child": (ListedNamed | R, lambda: BesideMaskedListed(t=[LEAK])),
    "root_child": (BesideRoot | R, lambda: BesideMaskedRoot(LEAK)),
    "root_model_child": (BesideRootHolder | R, lambda: BesideNarrowRoot(BesideHides(token=LEAK))),
    "late_child": (LateNamed | R, _late),
    "late_data_child": (LateDataNamed | R, _late_data),
    "encoder_child": (EncoderNamed | R, lambda: BesideEncoderChild(token=LEAK)),
    "computed_child": (ComputedNamed | R, lambda: BesideNarrowComputed(a=1)),
    "schema_child": (SchemaNamed | R, lambda: BesideSchemaChild(token=LEAK)),
    # a record in a union, which makes Pydantic guess
    "record_alias": (NoteAlias | BesideData[int] | R, lambda: DATA),
    "record_new_type": (NoteNamed | BesideData[int] | R, lambda: DATA),
    "record_annotated": (Annotated[Note, "x"] | BesideData[int] | R, lambda: DATA),
    "record_lists": (list[Note] | list[BesideData[int]] | R, lambda: [DATA]),
    "record_tuples": (tuple[Note] | tuple[BesideData[int]] | R, lambda: (DATA,)),
    "record_dicts": (dict[str, Note] | dict[str, BesideData[int]] | R, lambda: {"a": DATA}),
    # a serializer in a union
    "serializer": (Annotated[int, PlainSerializer(str)] | BesideData[int] | R, lambda: DATA),
    "serializer_same": (Annotated[int, PlainSerializer(lambda value: value)] | BesideData[int] | R, lambda: DATA),
    "secret": (SecretStr | BesideData[int] | R, lambda: DATA),
    # a type written by guessing
    "untyped_tuple": (Untyped | R, lambda: Untyped(CARD)),
    "partly_typed_tuple": (BesidePartly | R, lambda: BesidePartly(1, CARD)),
    "untyped_tuple_list": (list[Untyped | R], lambda: [Untyped(CARD)]),
    "open_row": (BesideOuterRow[int] | R, lambda: {"o": {"v": CARD}, "v": 1}),
    "open_row_alias": (OpenRowAlias[int], lambda: {"v": CARD}),
    "extra_row": (BesideExtraRow[int] | R, lambda: {"v": 1, "x": CARD}),
    "bare_json": (Json | R, lambda: CARD),
    "hashable": (collections.abc.Hashable | R, lambda: CARD),
    "enum": (BesideEnum | R, lambda: BesideEnum.A),
    "custom_schema": (BesideCustom | R, lambda: CARD),
    # the same, in a field beside the hidden key: that key is sent, as before
    "field_child": (BesideOwned[int], lambda: {"v": 1, "owner": CUSTOMER, "key": "k"}),
    "field_masked_child": (BesideMaskedOwnerRow[int], lambda: {"p": BesideFieldMaskedChild(token=LEAK), "v": 1, "key": "k"}),
    "field_late_child": (BesideLateOwnerRow[int], lambda: {"p": _late(BesideFieldLateParent), "v": 1, "key": "k"}),
    "field_open_row": (BesideOuterKeyRow[int], lambda: {"o": {"v": CARD}, "v": 1, "key": "k"}),
    "pair_child": (BesideOwnedPair, lambda: BesideOwnedPair(SEEN_ROW, CUSTOMER)),
    "pair_untyped_tuple": (BesideUntypedPair, lambda: BesideUntypedPair(SEEN_ROW, Untyped(CARD))),
}
"""A name, the return annotation and what makes the value answered."""


def _action(name: str, returns: Any, make: Callable[[], Any]) -> None:
    async def handle(self: Action, ctx: Context) -> Any:
        return make()

    handle.__annotations__ = {"ctx": Context, "return": returns}
    body = {"__doc__": f"{name}.", "__module__": __name__, "policy": "public", "mutates": False, "tool": True, "handle": handle}
    type("Beside" + name.title().replace("_", ""), (Action,), {**body, "name": f"beside_{name}"})


for _name, (_tp, _make) in FORMS.items():
    _action(_name, _tp, _make)
