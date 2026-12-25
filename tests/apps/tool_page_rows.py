"""Row classes for tests/mcp/test_page_schemas.py (17tnw2bwetg): each writes a field in a way its declared type alone does
not say (an alias, a serializer, a value JSON has no number for), with a row to write."""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from typing import Annotated, Any, NotRequired, TypedDict, assert_type
from uuid import UUID

from pydantic import (
    BaseModel, ConfigDict, Field, PlainSerializer, SerializeAsAny, computed_field, field_serializer, model_serializer,
)
from pydantic.alias_generators import to_camel

from bast import Action, BigInt, Context, OffsetPage, Page


class Camel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    member_id: int


class CamelWritten(Camel):
    """Written by its aliases."""

    model_config = ConfigDict(serialize_by_alias=True)

    first_name: str

    @computed_field(alias="shoutedName")
    @property
    def shouted_name(self) -> str:
        return self.first_name.upper()


class Aliased(BaseModel):
    one: int = Field(alias="Uno")
    two: int = Field(serialization_alias="Dos")
    three: int = Field(validation_alias="Tres")

    @computed_field(alias="Cuatro")
    @property
    def four(self) -> int:
        return 4


class Nested(BaseModel):
    """Written by name, holding one written by alias and one by name."""

    row_id: int = Field(alias="rowId")
    by_alias: CamelWritten
    by_name: list[Camel]
    after: int = Field(alias="After")


class Floats(BaseModel):
    ratio: float
    bounded: Annotated[float, Field(ge=0)]
    maybe: float | None


@dataclass
class FloatData:
    ratio: float


class Plain(BaseModel):
    model_config = ConfigDict(ser_json_inf_nan="null")

    count: BigInt
    price: Decimal
    at: datetime
    day: date
    clock: time
    wait: timedelta
    key: UUID
    raw: bytes
    tags: set[str]
    pair: tuple[int, str]
    by_id: dict[int, float]
    anything: Any


class Colour(Enum):
    RED = "red"


class Keys(TypedDict):
    colour: Colour
    total: float
    note: NotRequired[str]


class Annotated1(BaseModel):
    """Serializers that say what they return."""

    n: int

    @field_serializer("n")
    def write(self, value: int) -> str:
        return f"#{value}"


class Unsaid(BaseModel):
    """A field serializer that does not."""

    n: int

    @field_serializer("n")
    def write(self, value: int):  # type: ignore[no-untyped-def]  # noqa: ANN201
        return f"#{value}"


class UnsaidPlain(BaseModel):
    n: Annotated[int, PlainSerializer(lambda value: f"#{value}")]


class UnsaidModel(BaseModel):
    x: int

    @model_serializer
    def write(self):  # type: ignore[no-untyped-def]  # noqa: ANN201
        return {"y": self.x}


class HoldsUnsaid(BaseModel):
    held: list[UnsaidModel]


class Base(BaseModel):
    n: int


class Wider(Base):
    extra: str = "x"


class AsAny(BaseModel):
    held: SerializeAsAny[Base]


INF = float("inf")
SAID: list[tuple[Any, Any]] = [
    (Camel, Camel(member_id=1)),
    (CamelWritten, CamelWritten(member_id=1, first_name="Ada")),
    (Aliased, Aliased.model_validate({"Uno": 1, "two": 2, "Tres": 3})),
    (Nested, Nested(rowId=1, by_alias=CamelWritten(member_id=1, first_name="A"), by_name=[Camel(member_id=2)], After=3)),
    (Floats, Floats(ratio=float("nan"), bounded=INF, maybe=-INF)),
    (Floats, Floats(ratio=1.5, bounded=2.0, maybe=None)),
    (FloatData, FloatData(INF)),
    (Plain, Plain(
        count=2**60, price=Decimal("1.50"), at=datetime(2026, 1, 1), day=date(2026, 1, 1), clock=time(1, 2),
        wait=timedelta(seconds=90), key=UUID(int=1), raw=b"ab", tags={"a"}, pair=(1, "b"),
        by_id={1: INF}, anything={"a": [INF]},
    )),
    (Keys, {"colour": Colour.RED, "total": INF}),
    (Annotated1, Annotated1(n=1)),
    (AsAny, AsAny(held=Wider(n=1))),
]
"""Rows whose schema can be told: each with a value."""

UNSAID: list[tuple[Any, Any]] = [
    (Unsaid, Unsaid(n=1)), (UnsaidPlain, UnsaidPlain(n=1)), (UnsaidModel, UnsaidModel(x=1)),
    (HoldsUnsaid, HoldsUnsaid(held=[UnsaidModel(x=1)])),
]
"""Rows with a serializer that does not say what it returns."""


class CamelMembers(Action):
    """Members, a row class with camelCase aliases."""

    policy = "public"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> Page[Camel]:
        return Page([Camel(member_id=1)], None)


class UnsaidMembers(Action):
    """Rows whose serializer does not say what it returns."""

    policy = "public"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> OffsetPage[UnsaidModel]:
        return OffsetPage([UnsaidModel(x=1)], 1, 1, 20, False)


def check_map_types() -> None:
    """Read by pyright, never run: `map` gives a page of what the function returns."""
    assert_type(Page([1], None).map(str), Page[str])
    assert_type(OffsetPage([1], 1, 1, 20, False).map(str), OffsetPage[str])
