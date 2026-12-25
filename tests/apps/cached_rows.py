"""A small app (`database`, `cache`) for tests/cache/test_exact_cache.py (17tnw2bwg0h): cached actions returning rows
whose JSON does not read back as the row (`INEXACT`) or does (`EXACT`), counting how often each really runs."""

import asyncio
import dataclasses
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from typing import Annotated, Any, NamedTuple

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer, PrivateAttr, RootModel, SecretStr, field_validator, model_serializer

from bast import Action, BigInt, Context
from bast.cache import Cached

CALLS: Counter[str] = Counter()
SECRET = "tok-secret-never-cached"
CARD = "4111111111111234"
GATES: dict[str, asyncio.Barrier] = {}
"""Set one for a case: each of its calls then waits there until enough of them are running at once."""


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
    "typed_decimals": Case(list[Decimal], lambda: [Decimal("1E+3")], lambda held: held[0].as_tuple(), Decimal("1E+3").as_tuple()),
}


NO_DOOR: dict[str, Case] = {
    "not_utf8": Case(TextRow, lambda: TextRow(id=1, text="\ud800"), lambda row: row.text, "\ud800", "JSON cannot hold it"),
}
"""A result only code can take: no door can send it."""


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
