"""A small app (`database`, `mcp`, `realtime`; no table used) whose tools return naive and aware datetimes inside
a TypedDict, a dataclass and a nested Pydantic model: every door sends a naive one as UTC, with `Z`, as REST
always sent one in a plain result (tests/test_typed_outputs_datetimes.py)."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, TypedDict

from pydantic import BaseModel

from bast import Action, Context

NAIVE = datetime(2026, 1, 2, 3, 4, 5)
AWARE = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
PRECISE = datetime(2026, 1, 2, 3, 4, 5, 123, tzinfo=UTC)
OFFSET = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=1)))
DAY = date(2026, 1, 2)


class Stamps(TypedDict):
    naive: datetime
    aware: datetime
    precise: datetime
    offset: datetime
    day: date
    price: Decimal
    meta: dict[str, Any]


@dataclass
class DataclassStamps:
    naive: datetime
    aware: datetime
    maybe: datetime | None
    many: list[datetime]


class InnerStamps(BaseModel):
    naive: datetime
    aware: datetime


class OuterStamps(BaseModel):
    inner: InnerStamps
    many: list[InnerStamps]
    keys: Stamps
    plain: DataclassStamps


def stamps() -> Stamps:
    return {
        "naive": NAIVE, "aware": AWARE, "precise": PRECISE, "offset": OFFSET, "day": DAY, "price": Decimal("2.50"),
        "meta": {"at": NAIVE, "nested": [NAIVE, {"day": DAY}]},
    }


def dataclass_stamps() -> DataclassStamps:
    return DataclassStamps(naive=NAIVE, aware=AWARE, maybe=NAIVE, many=[NAIVE, AWARE])


class TypedDictTimes(Action):
    """Datetimes in a TypedDict."""

    policy = "public"
    tool = True
    mutates = False

    async def handle(self, ctx: Context) -> Stamps:
        return stamps()


class DataclassTimes(Action):
    """Datetimes in a dataclass."""

    policy = "public"
    tool = True
    mutates = False

    async def handle(self, ctx: Context) -> DataclassStamps:
        return dataclass_stamps()


class NestedModelTimes(Action):
    """Datetimes in a Pydantic model nested in another, holding a TypedDict and a dataclass."""

    policy = "public"
    tool = True
    mutates = False

    async def handle(self, ctx: Context) -> OuterStamps:
        inner = InnerStamps(naive=NAIVE, aware=AWARE)
        return OuterStamps(inner=inner, many=[inner, inner], keys=stamps(), plain=dataclass_stamps())


class BigNumbers(TypedDict):
    """Integers beyond 64 bits: sent as numbers, as Pydantic's JSON writes them (GraphQL's `Int` is 32 bits)."""

    big: int
    negative: int
    many: list[int]
    anything: dict[str, Any]


BIG = 2**70 + 1  # (not a power of two: a float cannot hold it exactly, so a float on the way shows)


class BigNumbersResult(Action):
    """Integers beyond 64 bits in a typed result."""

    policy = "public"
    tool = True
    mutates = False

    async def handle(self, ctx: Context) -> BigNumbers:
        return {"big": BIG, "negative": -BIG, "many": [1, BIG], "anything": {"n": BIG}}


class Blob(BaseModel):
    """A `bytes` field: REST writes it as UTF-8 text."""

    data: bytes


class BadBlobResult(Action):
    """A `bytes` field holding bytes that are not UTF-8: no JSON spelling."""

    policy = "public"
    tool = True
    mutates = False

    async def handle(self, ctx: Context) -> Blob:
        return Blob(data=b"\xff\xfe")
