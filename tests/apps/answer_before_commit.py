"""A small app (`database`, `audit`, `mcp`, `realtime`) whose mutations save a `Bill` and answer a value GraphQL can or
cannot send (tests/test_graphql_answer_before_commit.py). `refused` names each action whose answer GraphQL refuses, each
declared by `_answering`."""

import enum
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Any, Literal, TypedDict
from uuid import UUID

from pydantic import BaseModel, RootModel, computed_field

from bast import Action, BigInt, Context, Model, OffsetPage, Page, on, policy
from bast._context import Actor, current_context_or_none

BIG = 3_000_000_000
"""More than GraphQL's 32-bit `Int` holds; every other door sends it."""

seen: list[str] = []
"""The payloads of the `bill.saved` events delivered."""


class Payer(Model):
    """Served by `get`, so `Bill.payer` is a relation field on GraphQL."""

    visits: int

    class Meta:
        global_model = True
        expose = ["get"]


@policy("payers.get")
def _anyone(actor: Actor, record: Any | None) -> bool:
    return True


class Bill(Model):
    """The row each action writes."""

    number: int
    note: str = "from handle"
    payer: Payer | None

    class Meta:
        global_model = True


class Receipt(BaseModel):
    label: str = "receipt"
    total: int


class Maybe(BaseModel):
    label: str = "maybe"
    total: int | None = None
    other: int | None = None


class Folder(BaseModel):
    """Holds itself, so a bad value can sit at any depth."""

    size: int
    inside: list["Folder"] = []


class HoldsBill(BaseModel):
    bill: Bill


class Counted(TypedDict):
    total: int


@dataclass
class Tallied:
    total: int


class Measured(BaseModel):
    size: float


class Priced(BaseModel):
    price: Decimal


class Wide(BaseModel):
    count: BigInt


class Colour(enum.StrEnum):
    RED = "red"


async def _save(number: int = 1) -> Bill:
    bill = Bill(number=number)
    await bill.save()
    return bill


refused: list[str] = []
"""The actions `_answering` declares, by name."""


def _answering(name: str, returns: Any, answer: Callable[[Bill], Any], number: int = 1) -> None:
    """Declare the action `name`: it saves a bill, emits `bill.saved`, and answers `answer(bill)`."""

    async def handle(self: Any, ctx: Context) -> Any:
        bill = await _save(number)
        ctx.emit("bill.saved", name)
        return answer(bill)

    handle.__annotations__["return"] = returns
    title = "".join(part.title() for part in name.split("_"))
    body = {"__module__": __name__, "__doc__": "Save a bill, then answer.", "policy": "public", "tool": True, "handle": handle}
    type(title, (Action,), body)
    refused.append(name)


@on("bill.saved")
async def _saved(payload: Any) -> None:
    seen.append(payload)


def _numbered(items: list[Any], total: Any = 1) -> Any:
    return OffsetPage(items=items, total_count=total, page=1, page_size=20, has_next_page=False)


# an `int` past 32 bits, in every kind of result
_answering("big_int", int, lambda _: BIG)
_answering("big_maybe_int", int | None, lambda _: BIG)
_answering("big_in_int_list", list[int], lambda _: [1, BIG])
_answering("big_in_model", Receipt, lambda _: Receipt(total=BIG))
_answering("big_in_model_list", list[Receipt], lambda _: [Receipt(total=1), Receipt(total=BIG)])
_answering("big_in_optional_field", Maybe, lambda _: Maybe(total=BIG))
_answering("big_in_dataclass", Tallied, lambda _: Tallied(BIG))
_answering("big_in_typed_dict", Counted, lambda _: {"total": BIG})
_answering("big_in_record", Bill, lambda bill: bill, number=BIG)
_answering("big_in_record_list", list[Bill], lambda bill: [bill], number=BIG)
_answering("big_in_nested_record", HoldsBill, lambda bill: HoldsBill.model_construct(bill=bill), number=BIG)
_answering("big_in_record_page", Page[Bill], lambda bill: Page(items=[bill], next_cursor=None), number=BIG)
_answering("big_in_record_offset_page", OffsetPage[Bill], lambda bill: _numbered([bill]), number=BIG)
_answering("big_in_row_page", Page[Receipt], lambda _: Page(items=[Receipt(total=BIG)], next_cursor=None))
_answering("big_in_row_offset_page", OffsetPage[Receipt], lambda _: _numbered([Receipt(total=BIG)]))
_answering("big_total_of_records", OffsetPage[Bill], lambda _: _numbered([], BIG))
_answering("big_total_of_rows", OffsetPage[Receipt], lambda _: _numbered([], BIG))
_answering(
    "big_deep_down", Folder, lambda _: Folder(size=1, inside=[Folder(size=1, inside=[Folder(size=BIG)])]),
)
# every other value a GraphQL type refuses
_answering("wide_big_int", BigInt, lambda _: 2**70)
_answering("wide_big_int_field", Wide, lambda _: Wide.model_construct(count=2**70))
_answering("nan_float", float, lambda _: float("nan"))
_answering("infinite_field", Measured, lambda _: Measured(size=float("inf")))
_answering("nan_decimal", Decimal, lambda _: Decimal("NaN"))
_answering("long_decimal", Decimal, lambda _: Decimal("1e2000"))
_answering("long_decimal_field", Priced, lambda _: Priced(price=Decimal("1e2000")))
_answering("not_a_member", Colour, lambda _: "blue")
_answering("not_a_member_in_list", list[Colour], lambda _: [Colour.RED, "blue"])
_answering("none_in_int_list", list[int], lambda _: [1, None])
_answering("none_in_record_list", list[Bill], lambda _: [None])
_answering("none_in_record_page", Page[Bill], lambda _: Page(items=[None], next_cursor=None))  # pyright: ignore[reportArgumentType]
_answering("none_total", OffsetPage[Bill], lambda _: _numbered([], None))
_answering("text_total", OffsetPage[Bill], lambda _: _numbered([], "many"))
_answering("text_for_int", int, lambda _: "many")
_answering("text_for_bool", bool, lambda _: "yes")
_answering("dict_for_text", str, lambda _: {"a": 1})
_answering("number_for_datetime", datetime, lambda _: 5)
_answering("text_for_list", list[str], lambda _: "abc")
_answering("empty_text_for_list", list[int], lambda _: "")
_answering("dict_for_list", list[str], lambda _: {"a": 1})
_answering("text_for_inner_list", list[list[str]], lambda _: ["ab"])
_answering("number_for_list", list[int], lambda _: 5)
_answering("text_for_record", Bill, lambda _: "a bill")
_answering("list_for_page", Page[Bill], lambda bill: [bill])
_answering("plain_uuid", UUID, lambda _: UUID(int=5))
_answering("plain_time", time, lambda _: time(1))
_answering("plain_duration", timedelta, lambda _: timedelta(1))
_answering("plain_set", set[int], lambda _: {1})
_answering("plain_bytes", bytes, lambda _: b"\xff")
_answering("numbered_keys", dict[int, int], lambda _: {1: 1})


class TwoBad(Action):
    """Save a bill, then answer three values too large, in two optional fields."""

    policy = "public"

    async def handle(self, ctx: Context) -> list[Maybe]:
        await _save()
        return [Maybe(total=BIG, other=BIG), Maybe(other=BIG)]


class Fine(Action):
    """Save a bill, then answer one GraphQL can send."""

    policy = "public"

    async def handle(self, ctx: Context) -> Receipt:
        await _save()
        return Receipt(total=1)


class Wrong(BaseModel):
    code: str


class Tried(BaseModel):
    ok: bool
    error: Wrong | None = None


pins: list[str] = []
"""The PINs that reached `TryPin.handle`."""


class TryPin(Action):
    """Record each wrong PIN with the answer that says so, as an app that limits attempts does."""

    policy = "public"

    async def handle(self, ctx: Context, pin: str) -> Tried:
        pins.append(pin)
        if pin == "right":
            return Tried(ok=True)
        await _save()
        return Tried(ok=False, error=Wrong(code="wrong_pin"))


class Checked(BaseModel):
    ok: bool
    data: Any = None


class CheckPin(Action):
    """As `TryPin`, with the reason or the secret in a field of any type: `None` for a wrong PIN."""

    policy = "public"

    async def handle(self, ctx: Context, pin: str) -> Checked:
        if pin == "right":
            return Checked(ok=True, data="secret")
        await _save()
        return Checked(ok=False)


class Level(enum.Enum):
    NONE = None
    HIGH = 1


class MaybeCount(RootModel[int | None]):
    pass


class Empty(BaseModel):
    """`None` wherever its types allow it."""

    anything: Any = None
    either: int | str | None = None
    one_of: Literal["a", None] = None
    things: list[Any] = [None, 1]
    eithers: list[int | str | None] = [None, "a"]
    level: Level = Level.NONE
    root: MaybeCount = MaybeCount(None)

    @computed_field
    @property
    def computed(self) -> Any:
        return None


class AnswersEmpty(Action):
    """Save a bill, then answer every `None` a result type may hold."""

    policy = "public"

    async def handle(self, ctx: Context) -> Empty:
        await _save()
        return Empty()


class AnswersNoneItems(Action):
    """Save a bill, then answer a list of anything holding `None`."""

    policy = "public"

    async def handle(self, ctx: Context) -> list[Any]:
        await _save()
        return [None, 1]


class AnswersNothing(Action):
    """Save a bill, then answer None where the type allows it."""

    policy = "public"

    async def handle(self, ctx: Context) -> list[Bill] | None:
        await _save()
        return None


class ReturnsNone(Action):
    """Save a bill, and declare no answer."""

    policy = "public"

    async def handle(self, ctx: Context) -> None:
        await _save()


class PaidBill(Action):
    """Save a bill whose payer's visits do not fit."""

    policy = "public"

    async def handle(self, ctx: Context) -> Bill:
        payer = Payer(visits=BIG)
        await payer.save()
        bill = Bill(number=1, payer=payer)
        await bill.save()
        return bill


class ReadBig(Action):
    """Answer a value too large in an optional field, writing nothing."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context) -> Maybe:
        return Maybe(total=BIG)


class Unsaved(Action):
    """Add a bill without flushing it: its id, times and `before_insert` note come from the flush."""

    policy = "public"

    async def handle(self, ctx: Context) -> Bill:
        bill = Bill(number=1, note="fill me")
        ctx.session.add(bill)
        return bill


class Renumber(Action):
    """Change a bill without saving it: its `updated_at` comes from the flush."""

    policy = "public"

    async def handle(self, ctx: Context, bill: Bill) -> Bill:
        bill.number = 2
        return bill


class HandlerChangesRecord(Action):
    """Answer the record an event handler changes after the commit."""

    policy = "public"

    async def handle(self, ctx: Context) -> Bill:
        bill = await _save()
        ctx.emit("bill.handled", bill)
        return bill


@on("bill.handled")
async def _change_note(payload: Bill) -> None:
    payload.note = "from the event handler"


class HandlerChangesDict(Action):
    """Answer the dict an event handler adds a key to after the commit."""

    policy = "public"

    async def handle(self, ctx: Context) -> dict[str, Any]:
        answer: dict[str, Any] = {"saved": True}
        ctx.emit("answer.handled", answer)
        return answer


@on("answer.handled")
async def _add_key(payload: dict[str, Any]) -> None:
    payload["late"] = True


class Inside(BaseModel):
    label: str = "inside"

    @computed_field
    @property
    def in_action(self) -> bool:
        return current_context_or_none() is not None


class WhereAmI(Action):
    """Answer a computed field that asks whether an action is running."""

    policy = "public"

    async def handle(self, ctx: Context) -> Inside:
        return Inside()
