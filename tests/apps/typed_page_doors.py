"""A small app (`database`, `mcp`, `realtime`) for tests/test_typed_page_doors.py (17tnw2bwetg): actions returning a page
of a result class, of each kind of class, made with `map`; one that writes a record and then answers a wrong row; and
tools returning each kind of page.

It declares its models itself, so it is built with the `fresh_process` fixture."""

from dataclasses import dataclass
from typing import Any, TypedDict, assert_type

from pydantic import BaseModel

from bast import Action, BigInt, Context, Model, OffsetPage, Page, graphql_name


class Player(Model):
    name: str

    class Meta:
        global_model = True


@graphql_name(offset_page="Roster")
class PlayerRow(BaseModel):
    player_id: int
    label: str


@dataclass
class PlayerData:
    player_id: int
    label: str


class PlayerKeys(TypedDict):
    player_id: int
    label: str


class IntRow(BaseModel):
    count: int


class BigIntRow(BaseModel):
    count: BigInt


async def _numbered(page: int, page_size: int) -> OffsetPage[Player]:
    return await Player.query().order_by("id").page(page, page_size)


class Rows(Action):
    """Players as a Pydantic model, by number."""

    policy = "public"
    mutates = False
    tool = True

    async def handle(self, ctx: Context, page: int = 1, page_size: int = 2) -> OffsetPage[PlayerRow]:
        found = await _numbered(page, page_size)
        return found.map(lambda player: PlayerRow(player_id=player.id, label=player.name.upper()))


class Datas(Action):
    """Players as a dataclass, by number."""

    policy = "public"
    mutates = False
    tool = True

    async def handle(self, ctx: Context, page: int = 1, page_size: int = 2) -> OffsetPage[PlayerData]:
        found = await _numbered(page, page_size)
        return found.map(lambda player: PlayerData(player.id, player.name.upper()))


class Keys(Action):
    """Players as a TypedDict, by number."""

    policy = "public"
    mutates = False
    tool = True

    async def handle(self, ctx: Context, page: int = 1, page_size: int = 2) -> OffsetPage[PlayerKeys]:
        found = await _numbered(page, page_size)
        return found.map(lambda player: PlayerKeys(player_id=player.id, label=player.name.upper()))


class RowsByCursor(Action):
    """Players as a Pydantic model, by cursor."""

    policy = "public"
    mutates = False
    tool = True

    async def handle(self, ctx: Context, after: str | None = None) -> Page[PlayerRow]:
        found = await Player.query().order_by("id").paginate(first=2, after=after)
        return found.map(lambda player: PlayerRow(player_id=player.id, label=player.name.upper()))


class WideKeys(Action):
    """A row with a key its class does not declare."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context) -> Page[PlayerKeys]:
        row: Any = {"player_id": 1, "label": "ADA", "undeclared": "never-sent"}
        return Page([row], None)


class BigCount(Action):
    """An `int` beyond 32 bits in a row."""

    policy = "public"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> Page[IntRow]:
        return Page([IntRow(count=2**40)], None)


class BigDeclaredCount(Action):
    """The same, declared `BigInt`."""

    policy = "public"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> Page[BigIntRow]:
        return Page([BigIntRow(count=2**40)], None)


class BigTotal(Action):
    """A total beyond 32 bits."""

    policy = "public"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> OffsetPage[IntRow]:
        return OffsetPage([], 2**40, 1, 2, True)


class SignWrongly(Action):
    """Save a player, then answer the record where a row is declared."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context) -> Page[PlayerRow]:
        player = Player(name="never-kept")
        await player.save()
        answer: Any = Page([player], None)
        return answer


class CountWrongly(Action):
    """Save a player, then answer a page whose total is text."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context) -> OffsetPage[PlayerRow]:
        await Player(name="never-kept").save()
        total: Any = "never-kept"
        return OffsetPage([], total, 1, 2, False)


class PageWrongly(Action):
    """Save a player, then answer the other kind of page."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context) -> Page[PlayerRow]:
        await Player(name="never-kept").save()
        answer: Any = OffsetPage[PlayerRow]([], 0, 1, 2, False)
        return answer


class MaybeRows(Action):
    """An optional page."""

    policy = "public"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> Page[PlayerRow] | None:
        return None


class Records(Action):
    """A page of records."""

    policy = "public"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> OffsetPage[Player]:
        return await _numbered(1, 2)


class ListedPlayers(Action):
    """Every player."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context) -> list[Player]:
        return await Player.query().get()


def check_map_types() -> None:
    """Read by pyright, never run: `map` gives a page of what the function returns."""
    assert_type(Page([1], None).map(str), Page[str])
    assert_type(OffsetPage([1], 1, 1, 20, False).map(str), OffsetPage[str])
