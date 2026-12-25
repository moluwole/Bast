"""A small app (`database`, `cache`) for tests/cache/test_typed_page_cache.py (17tnw2bwetg): cached actions returning a
page of a result class, counting how often each really runs."""

from collections import Counter
from decimal import Decimal

from pydantic import BaseModel

from bast import Action, Context, OffsetPage, Page
from bast.cache import Cached

CALLS: Counter[str] = Counter()


class ScoreRow(BaseModel):
    points: Decimal


class CachedAction(Action, abstract=True):
    policy = "public"
    mutates = False
    cached = Cached(ttl=60, tags=())


class Scores(CachedAction):
    """Scores by cursor."""

    async def handle(self, ctx: Context) -> Page[ScoreRow]:
        CALLS["scores"] += 1
        return Page([ScoreRow(points=Decimal("1.50"))], "c")


class NumberedScores(CachedAction):
    """Scores by number."""

    async def handle(self, ctx: Context) -> OffsetPage[ScoreRow]:
        CALLS["numbered_scores"] += 1
        return OffsetPage([ScoreRow(points=Decimal("1.50"))], 41, 2, 20, True)
