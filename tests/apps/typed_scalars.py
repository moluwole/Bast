"""A small app (`database`, `mcp`; one global model) whose fields and actions carry the numeric types an API names:
`BigInt`, `Annotated[int, Int32]` and `Annotated[Decimal, AsString]`, beside plain `int` and `Decimal`.

Every door test of the G39 types serves this module. `Ledger` is listed, read, created and updated; the actions echo
one value of each type, `big_int_result` returns a plain `int` that does not fit 32 bits and `big_int_overflow` a
`BigInt` that does not fit 64. `touch_ledger` tells a ledger's realtime subscribers it changed, and `Ledger` has the
`updated` GraphQL subscription. `echo_decimals` echoes a list of decimals and `float_kinds` names the types a `float` and
a `dict[str, Any]` parameter receive beside a `Decimal` (REST and MCP read a decimal sent as a JSON number exactly).
`bigint_or_text`, `bigint_or_int`, `bigint_or_line` and `bigint_pair` hold a `BigInt` in
a union or a fixed tuple, `bigint_by_name` in a dict, and `bigint_tallied` in the dict and union fields of a result
class; `bigint_none` answers `None` where a `BigInt` is declared.
`echo_small` echoes an `Annotated[int, Int32]`; `count_rows` answers 100 rows of an optional `int`, past 32 bits
when asked. `computed_decimal` and `computed_line` answer a decimal they compute, of a given length written out (the
1,000-character limit). `decimal_shapes` takes decimals as dict keys, in a named tuple and in a deque;
`bigint_named` answers a named tuple holding a `BigInt`."""

from collections import deque
from decimal import Decimal
from typing import Annotated, Any, NamedTuple

from pydantic import BaseModel

from bast import Action, BigInt, Context, Model, policy, realtime
from bast._context import Actor
from bast.errors import InvalidInput
from bast.types import AsString, Int32


class Ledger(Model):
    """A row of money and counts."""

    minor: BigInt
    maybe_minor: BigInt | None = None
    count: int = 0
    small: Annotated[int, Int32] = 0
    amount: Decimal
    shown: Annotated[Decimal, AsString] = Decimal("0")

    class Meta:
        global_model = True
        expose = ["list", "get", "create", "update"]
        tools = ["list", "get", "create", "update"]
        subscriptions = ["updated"]


@policy("ledgers.list")
@policy("ledgers.get")
@policy("ledgers.create")
@policy("ledgers.update")
def _anyone(actor: Actor, record: Any | None) -> bool:
    return True


class LedgerLine(BaseModel):
    """One line of a ledger, as an action's input and output."""

    minor: BigInt
    amount: Decimal


class EchoDecimal(Action):
    """Answer the decimal sent."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, value: Decimal) -> Decimal:
        return value


class EchoShown(Action):
    """Answer the decimal sent, carried as a string (`AsString`)."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, value: Annotated[Decimal, AsString]) -> Annotated[Decimal, AsString]:
        return value


class EchoBigint(Action):
    """Answer the `BigInt` sent."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, value: BigInt) -> BigInt:
        return value


class EchoBigints(Action):
    """Answer the list of `BigInt`s sent."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, values: list[BigInt]) -> list[BigInt]:
        return values


class EchoSmall(Action):
    """Answer the `Int32` sent."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, value: Annotated[int, Int32]) -> int:
        return value


class EchoInt(Action):
    """Answer the `int` sent."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, value: int) -> int:
        return value


class BigIntResult(Action):
    """Answer a plain `int` that does not fit 32 bits."""

    policy = "public"
    tool = True
    mutates = False

    async def handle(self, ctx: Context) -> int:
        return 2**40


class BigIntOverflow(Action):
    """Answer a `BigInt` that does not fit 64 bits."""

    policy = "public"
    tool = True
    mutates = False

    async def handle(self, ctx: Context) -> BigInt:
        return 2**63


class Entry(Action):
    """Answer the ledger line sent."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, item: LedgerLine) -> LedgerLine:
        return item


class EchoDecimals(Action):
    """Answer the list of decimals sent."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, values: list[Decimal]) -> list[Decimal]:
        return values


class FloatKinds(Action):
    """Name the types a `float` and a `dict[str, Any]` parameter received, beside the `Decimal` sent."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, value: float, extra: dict[str, Any], amount: Decimal) -> dict[str, str]:
        return {
            "value": type(value).__name__,
            "extra": type(extra["x"]).__name__,
            "nested": type(extra["more"][0]).__name__,
            "amount": str(amount),
        }


class ExponentDecimals(Action):
    """Answer decimals Python would spell with an exponent."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context) -> list[Decimal]:
        return [Decimal("1E+3"), Decimal("0E-10")]


class OwnIntError(Action):
    """Refuse with an error of the action's own whose message begins as graphql-core's `Int` refusals do."""

    policy = "public"
    tool = True
    mutates = False

    async def handle(self, ctx: Context) -> int:
        raise InvalidInput("Int cannot represent a thing of mine")


class TouchLedger(Action):
    """Tell a ledger's realtime subscribers it changed."""

    policy = "public"

    async def handle(self, ctx: Context, ledger_id: int) -> bool:
        ledger = await Ledger.find_or_fail(ledger_id)
        realtime.publish_record(ledger, event="touched")
        return True


class BigintOrText(Action):
    """Answer a `BigInt` or a string, as asked."""

    policy = "public"
    tool = True
    mutates = False

    async def handle(self, ctx: Context, text: bool = False) -> BigInt | str:
        return "x" if text else 2**63 - 1


class BigintOrInt(Action):
    """Answer an `int` where the declared type is `BigInt | int`."""

    policy = "public"
    tool = True
    mutates = False

    async def handle(self, ctx: Context) -> BigInt | int:
        return 2**63 - 1


class BigintOrLine(Action):
    """Answer a `BigInt` or a `LedgerLine`, as asked."""

    policy = "public"
    tool = True
    mutates = False

    async def handle(self, ctx: Context, line: bool = False) -> BigInt | LedgerLine:
        return LedgerLine(minor=-(2**63), amount=Decimal("1")) if line else -(2**63)


class BigintPair(Action):
    """Answer a fixed tuple of a `BigInt` and an `int`."""

    policy = "public"
    tool = True
    mutates = False

    async def handle(self, ctx: Context) -> tuple[BigInt, int]:
        return (2**63 - 1, 7)


class BigintTally(BaseModel):
    """`BigInt`s a GraphQL object type holds as `JSON` fields: in a dict, and in a union."""

    by_name: dict[str, BigInt]
    either: BigInt | str


class BigintByName(Action):
    """Answer a dict of `BigInt`s."""

    policy = "public"
    tool = True
    mutates = False

    async def handle(self, ctx: Context) -> dict[str, BigInt]:
        return {"top": 2**63 - 1}


class BigintTallied(Action):
    """Answer a `BigintTally`."""

    policy = "public"
    tool = True
    mutates = False

    async def handle(self, ctx: Context) -> BigintTally:
        return BigintTally(by_name={"low": -(2**63)}, either=2**63 - 1)


class BigintNone(Action):
    """Answer `None` where a `BigInt` (not optional) is declared."""

    policy = "public"
    tool = True
    mutates = False

    async def handle(self, ctx: Context) -> BigInt:
        return None  # pyright: ignore[reportReturnType]  (the mismatch under test)


def _sized(length: int, digits: bool) -> Decimal:
    """A positive `Decimal` whose fixed-point text is `length` characters: `length` ones, or a one and an exponent."""
    return Decimal("1" * length) if digits else Decimal(f"1E+{length - 1}")


class ComputedDecimal(Action):
    """Answer a decimal the action computes itself, `length` characters written out."""

    policy = "public"
    tool = True
    mutates = False

    async def handle(self, ctx: Context, length: int, digits: bool = False) -> Decimal:
        return _sized(length, digits)


class ComputedLine(Action):
    """Answer a ledger line whose amount the action computes itself, `length` characters written out."""

    policy = "public"
    tool = True
    mutates = False

    async def handle(self, ctx: Context, length: int, digits: bool = False) -> LedgerLine:
        return LedgerLine(minor=1, amount=_sized(length, digits))


class CountRow(BaseModel):
    """A row whose optional `int` GraphQL shows as `Int`."""

    count: int | None = None


class CountRows(Action):
    """Answer 100 rows, their counts past 32 bits when `big`."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context, big: bool = False) -> list[CountRow]:
        return [CountRow(count=2**40 + n if big else n) for n in range(100)]


class DecimalPair(NamedTuple):
    """Two decimals, as a named tuple."""

    low: Decimal
    high: Decimal


class DecimalShapes(Action):
    """Count the decimals sent as dict keys, in a named tuple and in a deque."""

    policy = "public"
    tool = True

    async def handle(
        self,
        ctx: Context,
        keyed: dict[Decimal, int] | None = None,
        pair: DecimalPair | None = None,
        queued: deque[Decimal] | None = None,
    ) -> int:
        return len(keyed or {}) + (0 if pair is None else 2) + len(queued or ())


class AmountAndCount(NamedTuple):
    """A `Decimal` and a `BigInt`, as a named tuple."""

    amount: Decimal
    tally: BigInt


class BigintNamed(Action):
    """Answer a named tuple of a `Decimal` and a `BigInt`."""

    policy = "public"
    tool = True
    mutates = False

    async def handle(self, ctx: Context) -> AmountAndCount:
        return AmountAndCount(Decimal("1E+3"), 2**62)
