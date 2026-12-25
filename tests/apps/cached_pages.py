"""A small app (`database`, `cache`) for tests/cache/test_typed_page_cache.py (17tnw2bwetg): cached actions returning a
page of a result class, counting how often each really runs."""

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, NotRequired, TypedDict

from pydantic import BaseModel, Field, Secret, SecretStr, SerializeAsAny

from bast import Action, Context, Model, OffsetPage, Page
from bast.cache import Cached

CALLS: Counter[str] = Counter()


class Medal(Model):
    name: str

    class Meta:
        global_model = True


class ScoreRow(BaseModel):
    at: datetime
    points: Decimal


@dataclass
class ScoreData:
    points: Decimal


class ScoreKeys(TypedDict):
    points: Decimal


class MedalRow(BaseModel):
    medal: Medal | None


class SecretRow(BaseModel):
    code: SecretStr


class FlagRow(BaseModel):
    restricted: bool = Field(default=False, exclude=True)
    status: str = Field(default="clear", exclude_if=lambda value: value == "under investigation")


class LeftOutRow(BaseModel):
    restricted: bool = Field(default=False, exclude=True)


class LeftOutSometimesRow(BaseModel):
    status: str = Field(default="clear", exclude_if=lambda value: value == "under investigation")


class LeftOutKeys(TypedDict):
    note: NotRequired[Annotated[str, Field(exclude=True)]]


class HoldsLeftOut(BaseModel):
    held: list[LeftOutRow]


@dataclass
class SetLater:
    points: int
    grade: str = field(default="none", init=False)


class GenericSecretRow(BaseModel):
    code: Secret[str]


class AsAnyRow(BaseModel):
    held: SerializeAsAny[ScoreRow]


class AsAnyListRow(BaseModel):
    held: list[SerializeAsAny[ScoreRow]]


NOT_WHOLE: tuple[Any, ...] = (
    FlagRow, LeftOutRow, LeftOutSometimesRow, LeftOutKeys, HoldsLeftOut, SetLater, GenericSecretRow, AsAnyRow, AsAnyListRow,
)
"""Rows whose JSON does not hold all of the row."""


class CachedAction(Action, abstract=True):
    policy = "public"
    mutates = False
    cached = Cached(ttl=60, tags=())


class RowScores(CachedAction):
    """Scores as a Pydantic model."""

    async def handle(self, ctx: Context) -> OffsetPage[ScoreRow]:
        CALLS["row_scores"] += 1
        return OffsetPage([ScoreRow(at=datetime(2026, 1, 1), points=Decimal("1.50"))], 41, 2, 20, True)


class DataScores(CachedAction):
    """Scores as a dataclass."""

    async def handle(self, ctx: Context) -> Page[ScoreData]:
        CALLS["data_scores"] += 1
        return Page([ScoreData(Decimal("1.50"))], "c")


class KeyScores(CachedAction):
    """Scores as a TypedDict, with a key it does not declare."""

    async def handle(self, ctx: Context) -> Page[ScoreKeys]:
        CALLS["key_scores"] += 1
        row: Any = {"points": Decimal("1.50"), "undeclared": "never-stored"}
        return Page([row], None)


class WrongScores(CachedAction):
    """A wrong row."""

    async def handle(self, ctx: Context) -> Page[ScoreRow]:
        CALLS["wrong_scores"] += 1
        row: Any = {"points": "never-stored"}
        return Page([row], None)


class Medals(CachedAction):
    """Rows that hold a record."""

    async def handle(self, ctx: Context) -> Page[MedalRow]:
        CALLS["medals"] += 1
        return Page([MedalRow(medal=None)], None)


class Flags(CachedAction):
    """Rows with values clients are not sent."""

    async def handle(self, ctx: Context) -> Page[FlagRow]:
        CALLS["flags"] += 1
        return Page([FlagRow(restricted=True, status="under investigation")], None)
