"""A small app (`database`, `mcp`, `realtime`) for tests/test_typed_page_doors.py (17tnw2bwetg): actions returning a page
of a result class, of each kind of class, made with `map`; one that writes a record and then answers a wrong row; and
tools whose pages do or do not get an output schema.

It declares its models itself, so it is built with the `fresh_process` fixture."""

from dataclasses import dataclass
from typing import Any, TypedDict

from pydantic import BaseModel, ConfigDict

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


class HoldingRow(BaseModel):
    """Rows holding a record and a `BigInt`."""

    player: Player
    others: list[Player]
    score: BigInt


class Opaque:
    """A type with no JSON Schema."""


class OpaqueRow(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    player_id: int
    opaque: Opaque | None = None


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


class Holdings(Action):
    """Rows that hold records."""

    policy = "public"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> OffsetPage[HoldingRow]:
        found = await _numbered(1, 2)
        return found.map(lambda player: HoldingRow(player=player, others=[player], score=2**60))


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


class Opaques(Action):
    """A page whose rows have no JSON Schema."""

    policy = "public"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> Page[OpaqueRow]:
        return Page([OpaqueRow(player_id=1)], None)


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
