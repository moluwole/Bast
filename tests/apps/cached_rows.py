"""A small app (`database`, `cache`) for tests/cache/test_exact_cache.py (17tnw2bwg0h): cached actions returning rows
whose JSON does not read back as the row (`INEXACT`) or does (`EXACT`), counting how often each really runs."""

import asyncio
import dataclasses
import functools
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import Enum
from typing import Annotated, Any, NamedTuple, TypedDict

from pydantic import (
    AfterValidator, BaseModel, ByteSize, ConfigDict, Field, PlainSerializer, PrivateAttr, RootModel, Secret, SecretStr,
    SerializeAsAny, computed_field, field_serializer, field_validator, model_serializer, with_config,
)  # fmt: skip

from bast import Action, BigInt, Context
from bast.cache import Cached

try:
    from asyncpg.pgproto.pgproto import UUID as _DriverUUID  # pyright: ignore[reportMissingTypeStubs, reportUnknownVariableType]
except ImportError:  # the driver is optional: the row then holds an ordinary one
    _DriverUUID = uuid.UUID
DriverUUID: type[uuid.UUID] = _DriverUUID

CALLS: Counter[str] = Counter()
SECRET = "tok-secret-never-cached"
CARD = "4111111111111234"
GATES: dict[str, Any] = {}
"""Set one for a case (an `asyncio.Barrier`, say): each of its calls then awaits its `wait()`."""


class AliasRow(BaseModel):
    id: int
    restricted: bool = Field(default=False, alias="isRestricted")


class ValidationAliasRow(BaseModel):
    id: int
    restricted: bool = Field(default=False, validation_alias="isRestricted")


class SerializedAliasRow(BaseModel):
    model_config = ConfigDict(serialize_by_alias=True)

    id: int
    restricted: bool = Field(default=False, serialization_alias="isRestricted")


class ExcludeIfRow(BaseModel):
    id: int
    status: str = Field(default="clear", exclude_if=lambda value: value == "under investigation")


@dataclasses.dataclass
class GenericRow[T]:
    id: T
    restricted: bool = dataclasses.field(init=False, default=False)


class GenericHolderRow(BaseModel):
    id: int
    inner: GenericRow[int]


class ValidatorRow(BaseModel):
    id: int
    percent: float

    @field_validator("percent")
    @classmethod
    def as_percent(cls, value: float) -> float:
        return value * 100


@dataclasses.dataclass
class PostInitRow:
    id: int
    count: int

    def __post_init__(self) -> None:
        self.count += 1


class ExcludedRow(BaseModel):
    id: int
    restricted: bool = Field(default=False, exclude=True)


class MaskedRow(BaseModel):
    id: int
    card: Annotated[str, PlainSerializer(lambda value: "****" + value[-4:], return_type=str)]


class ModelSerializerRow(BaseModel):
    id: int
    restricted: bool = False

    @model_serializer
    def shown(self) -> dict[str, Any]:
        return {"id": self.id}


class PrivateRow(BaseModel):
    id: int
    _restricted: bool = PrivateAttr(default=False)


class SecretRoot(RootModel[SecretStr]):
    pass


class SecretTuple(NamedTuple):
    token: SecretStr


@dataclasses.dataclass
class SecretBox[T]:
    token: T


class RootSecretRow(BaseModel):
    id: int
    held: SecretRoot


class TupleSecretRow(BaseModel):
    id: int
    held: SecretTuple


class BoxSecretRow(BaseModel):
    id: int
    held: SecretBox[SecretStr]


class WiderRow(ExcludedRow):
    extra: int = 7


class TextRow(BaseModel):
    id: int
    text: str


class Color(Enum):
    RED = "red"


class Tag(BaseModel):
    name: str
    weight: int | None = None


class FullRow(BaseModel):
    id: int
    price: Decimal
    at: datetime
    color: Color
    tags: list[Tag]
    total: BigInt
    note: str | None = None


@dataclasses.dataclass
class PlainCard:
    id: int
    level: int = 1


@dataclasses.dataclass
class HiddenBox[T]:
    id: T
    restricted: bool = Field(default=False, exclude=True)


@dataclasses.dataclass
class CountedBox[T]:
    id: T
    count: int = 0

    def __post_init__(self) -> None:
        self.count += 1


@dataclasses.dataclass
class TokenBox[T]:
    id: T
    token: SecretStr


@dataclasses.dataclass
class GenericBox[T]:
    id: T


class HiddenKeys[T](TypedDict):
    id: T
    token: Annotated[str, Field(exclude=True)]


class HiddenItems(NamedTuple):
    id: int
    row: ExcludedRow


class HiddenList(RootModel[list[ExcludedRow]]):
    pass


type HiddenAlias = list[ExcludedRow]


class FieldSerializerRow(BaseModel):
    id: int
    card: str

    @field_serializer("card")
    def shown(self, value: str) -> str:
        return "****" + value[-4:]


class AnyHolderRow(BaseModel):
    id: int
    held: SerializeAsAny[Tag]


class WiderTag(Tag):
    extra: int = 7


class SecretFieldRow(BaseModel):
    id: int
    held: Secret[str]


class ComputedRow(BaseModel):
    id: int

    @computed_field
    @functools.cached_property
    def double(self) -> int:
        return self.id * 2


class DriverRow(BaseModel):
    ref: uuid.UUID


class DeferredRow(BaseModel):
    model_config = ConfigDict(defer_build=True)

    id: int


class SizedRow(BaseModel):
    size: ByteSize


class CachedKeys(TypedDict):
    id: int
    name: str


@with_config(ConfigDict(strict=True))
class StrictKeys(TypedDict):
    on: date


class OnKeys(TypedDict):
    on: date


class TextKeys(TypedDict):
    on: str


@dataclasses.dataclass
class DerivedRow:
    id: int

    def __post_init__(self) -> None:
        self.double = self.id * 2


class SecretNamedRow(BaseModel):
    id: int
    token: SecretStr


class StampedItem(NamedTuple):
    id: Annotated[int, PlainSerializer(lambda value: value + 1, return_type=int)]


class Narrow(BaseModel):
    id: int


class Wide(BaseModel):
    id: int
    level: int = 1


REF = uuid.UUID("12345678-1234-5678-1234-567812345678")


def _generic() -> GenericHolderRow:
    inner = GenericRow(1)
    inner.restricted = True
    return GenericHolderRow(id=1, inner=inner)


def _private() -> PrivateRow:
    row = PrivateRow(id=1)
    row._restricted = True  # pyright: ignore[reportPrivateUsage]
    return row


def _full(at: datetime) -> FullRow:
    return FullRow(id=1, price=Decimal("1.50"), at=at, color=Color.RED, tags=[Tag(name="a"), Tag(name="b", weight=2)], total=2**63 - 1)


@dataclasses.dataclass(frozen=True)
class Case:
    """An action returning `make()`, declared to return `returns`; `seen` reads what app code would act on."""

    returns: Any
    make: Callable[[], Any]
    seen: Callable[[Any], Any]
    expected: Any
    names: str = ""
    """What the warning names (an `INEXACT` one's)."""


def _restricted(rows: Any) -> bool:
    return rows[0].restricted


INEXACT: dict[str, Case] = {
    "alias": Case(list[AliasRow], lambda: [AliasRow(id=1, isRestricted=True)], _restricted, True, "AliasRow"),
    "validation_alias": Case(
        list[ValidationAliasRow],
        lambda: [ValidationAliasRow.model_validate({"id": 1, "isRestricted": True})], _restricted, True, "ValidationAliasRow",
    ),
    "serialized_alias": Case(
        list[SerializedAliasRow], lambda: [SerializedAliasRow(id=1, restricted=True)], _restricted, True, "SerializedAliasRow.restricted"
    ),
    "exclude_if": Case(
        list[ExcludeIfRow], lambda: [ExcludeIfRow(id=1, status="under investigation")], lambda rows: rows[0].status,
        "under investigation", "ExcludeIfRow.status",
    ),
    "generic": Case(list[GenericHolderRow], lambda: [_generic()], lambda rows: rows[0].inner.restricted, True, "GenericRow.restricted"),
    "validator": Case(list[ValidatorRow], lambda: [ValidatorRow(id=1, percent=0.5)], lambda rows: rows[0].percent, 50.0, "ValidatorRow.percent"),
    "post_init": Case(list[PostInitRow], lambda: [PostInitRow(id=1, count=0)], lambda rows: rows[0].count, 1, "PostInitRow.count"),
    "excluded": Case(list[ExcludedRow], lambda: [ExcludedRow(id=1, restricted=True)], _restricted, True, "ExcludedRow.restricted"),
    "excluded_default": Case(list[ExcludedRow], lambda: [ExcludedRow(id=1)], _restricted, False, "ExcludedRow.restricted"),
    "masked": Case(list[MaskedRow], lambda: [MaskedRow(id=1, card=CARD)], lambda rows: rows[0].card, CARD, "MaskedRow.card"),
    "model_serializer": Case(
        list[ModelSerializerRow], lambda: [ModelSerializerRow(id=1, restricted=True)], _restricted, True, "ModelSerializerRow.restricted"
    ),
    "private": Case(list[PrivateRow], lambda: [_private()], lambda rows: rows[0]._restricted, True, "PrivateRow"),
    "wider": Case(list[ExcludedRow], lambda: [WiderRow(id=1)], lambda rows: rows[0].extra, 7, "WiderRow.restricted"),
    "root_secret": Case(
        list[RootSecretRow], lambda: [RootSecretRow(id=1, held=SecretRoot(SecretStr(SECRET)))],
        lambda rows: rows[0].held.root.get_secret_value(), SECRET, "secret",
    ),
    "tuple_secret": Case(
        list[TupleSecretRow], lambda: [TupleSecretRow(id=1, held=SecretTuple(SecretStr(SECRET)))],
        lambda rows: rows[0].held.token.get_secret_value(), SECRET, "TupleSecretRow.held",
    ),
    "box_secret": Case(
        list[BoxSecretRow], lambda: [BoxSecretRow(id=1, held=SecretBox(SecretStr(SECRET)))],
        lambda rows: rows[0].held.token.get_secret_value(), SECRET, "secret",
    ),
    "subclass": Case(list[Tag], lambda: [WiderTag(name="a")], lambda rows: rows[0].extra, 7, "WiderTag"),
    "hidden_box": Case(list[HiddenBox[int]], lambda: [HiddenBox(1, True)], _restricted, True, "HiddenBox.restricted"),
    "counted_box": Case(CountedBox[int], lambda: CountedBox(1), lambda row: row.count, 1, "CountedBox.count"),
    "token_box": Case(
        TokenBox[int], lambda: TokenBox(1, SecretStr(SECRET)), lambda row: row.token.get_secret_value(), SECRET, "TokenBox.token"
    ),
    "hidden_items": Case(
        HiddenItems, lambda: HiddenItems(1, ExcludedRow(id=1, restricted=True)), lambda held: held.row.restricted, True,
        "ExcludedRow.restricted",
    ),
    "hidden_list": Case(
        HiddenList, lambda: HiddenList([ExcludedRow(id=1, restricted=True)]), lambda held: held.root[0].restricted, True,
        "ExcludedRow.restricted",
    ),
    "hidden_alias": Case(HiddenAlias, lambda: [ExcludedRow(id=1, restricted=True)], _restricted, True, "ExcludedRow.restricted"),
    "field_serializer": Case(
        list[FieldSerializerRow], lambda: [FieldSerializerRow(id=1, card=CARD)], lambda rows: rows[0].card, CARD, "FieldSerializerRow.card"
    ),
    "as_any": Case(
        AnyHolderRow, lambda: AnyHolderRow(id=1, held=WiderTag(name="a")), lambda row: row.held.extra, 7, "AnyHolderRow.held"
    ),
    "swapped_keys": Case(
        list[CachedKeys], lambda: [{"name": "a", "id": 1}], lambda rows: list(rows[0]), ["name", "id"], "another order",
    ),
    "secret_named": Case(
        list[SecretNamedRow], lambda: [SecretNamedRow(id=1, token=SecretStr(SECRET))],
        lambda rows: rows[0].token.get_secret_value(), SECRET, "SecretNamedRow.token may hold a secret",
    ),
    "stamped_item": Case(StampedItem, lambda: StampedItem(1), lambda held: held.id, 1, "the result"),
    "secret_field": Case(
        SecretFieldRow, lambda: SecretFieldRow(id=1, held=Secret(SECRET)), lambda row: row.held.get_secret_value(), SECRET,
        "SecretFieldRow.held",
    ),
    "added": Case(Annotated[int, AfterValidator(lambda value: value + 1)], lambda: 1, lambda held: held, 1, "the result"),
}

EXACT: dict[str, Case] = {
    "full": Case(list[FullRow], lambda: [_full(datetime(2026, 1, 2, tzinfo=UTC))], lambda rows: rows, [_full(datetime(2026, 1, 2, tzinfo=UTC))]),
    "naive": Case(FullRow, lambda: _full(datetime(2026, 1, 2)), lambda row: row, _full(datetime(2026, 1, 2))),
    "card": Case(list[PlainCard], lambda: [PlainCard(1)], lambda rows: rows, [PlainCard(1)]),
    "union": Case(list[AliasRow | Tag], lambda: [Tag(name="a")], lambda rows: rows, [Tag(name="a")]),
    "decimals": Case(
        dict[str, Any], lambda: {"tax": Decimal("0.00000000"), "big": [Decimal("1E+3")], "plain": Decimal("12.50")},
        lambda held: Decimal(held["tax"]), 0,
    ),
    "generic_box": Case(list[GenericBox[int]], lambda: [GenericBox[int](1)], lambda rows: rows, [GenericBox(1)]),
    "computed": Case(list[ComputedRow], lambda: [ComputedRow(id=2)], lambda rows: rows[0].double, 4),
    "driver_uuid": Case(list[DriverRow], lambda: [DriverRow(ref=DriverUUID(str(REF)))], lambda rows: rows[0].ref, REF),
    "deferred": Case(DeferredRow, lambda: DeferredRow(id=1), lambda row: row.id, 1),
    "sized": Case(SizedRow, lambda: SizedRow(size=ByteSize(5)), lambda row: row.size, 5),
    "strict_keys": Case(StrictKeys, lambda: {"on": date(2026, 1, 1)}, lambda held: held["on"], date(2026, 1, 1)),
    "either_keys": Case(list[OnKeys | TextKeys], lambda: [{"on": date(2026, 1, 1)}], lambda rows: rows[0]["on"], date(2026, 1, 1)),
    "derived": Case(DerivedRow, lambda: DerivedRow(2), lambda row: getattr(row, "double"), 4),  # noqa: B009
    "counts": Case(defaultdict[str, int], lambda: defaultdict(int, a=1), lambda held: (held["a"], held["b"]), (1, 0)),
    "narrow": Case(list[Wide | Narrow], lambda: [Narrow(id=1)], lambda rows: rows, [Narrow(id=1)]),
    "typed_decimals": Case(list[Decimal], lambda: [Decimal("1E+3")], lambda held: held[0].as_tuple(), Decimal("1E+3").as_tuple()),
}


NO_DOOR: dict[str, Case] = {
    "hidden_keys": Case(HiddenKeys[int], lambda: {"id": 1, "token": SECRET}, lambda held: held["token"], SECRET, "token"),
    "unstorable": Case(dict[str, Any], lambda: {"token": SecretStr(SECRET)}, lambda held: held["token"], SECRET, "JSON cannot hold it"),
    "not_utf8": Case(TextRow, lambda: TextRow(id=1, text="\ud800"), lambda row: row.text, "\ud800", "JSON cannot hold it"),
}
"""Results called from code only: text no door can send, and one whose hidden key is not the cache's to judge."""


def _declare(name: str, case: Case) -> None:
    async def handle(self: Action, ctx: Context) -> Any:
        CALLS[name] += 1
        if name in GATES:
            async with asyncio.timeout(2):
                await GATES[name].wait()
        return case.make()

    handle.__annotations__ = {"ctx": Context, "return": case.returns}
    title = "".join(part.title() for part in name.split("_"))
    body = {
        "__module__": __name__, "__doc__": f"Rows of the {name} case.", "policy": "public", "mutates": False,
        "cached": Cached(ttl=60, tags=()), "handle": handle,
    }
    globals()[f"Show{title}"] = type(f"Show{title}", (Action,), body)


for _name, _case in (INEXACT | EXACT | NO_DOOR).items():
    _declare(_name, _case)
