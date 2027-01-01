"""A small app (`mcp`, `realtime`) for `validation_error.details` on every door (tests/test_validation_details.py).

- `name_tags` takes a `name` (1 to 5 characters) and a list of `tags`, each a `Tag` with a `label` of at least one
  character: Bast's input validation refuses what breaks either;
- `taken` refuses its `name` itself, with a hand-written `InvalidInput` of a bare message (code `invalid`);
- `coded` refuses its `name` with a hand-written entry that names its own code;
- `stock` takes a `sku` whose validator raises a `ValueError` (`value_error`) or Pydantic's `PydanticCustomError`
  (its own type is the code);
- `pay` takes a `total` and a list of `money`, each an amount sent as `Amt` (an alias): a `Decimal` too long
  written out is refused under the path the client sent.
"""

from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, Field, field_validator
from pydantic_core import PydanticCustomError

from bast import Action, Context
from bast.errors import InvalidInput


class Tag(BaseModel):
    """One tag."""

    label: Annotated[str, Field(min_length=1)]


class NameTags(Action):
    """Echo a name and how many tags it has."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, name: Annotated[str, Field(min_length=1, max_length=5)], tags: list[Tag]) -> int:
        return len(tags)


class Taken(Action):
    """Refuse every name as already taken."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, name: str) -> int:
        raise InvalidInput("That name is taken", details={"name": "Already taken"})


class Money(BaseModel):
    """An amount, sent as `Amt`."""

    amount: Decimal = Field(alias="Amt")


class Pay(Action):
    """Count the amounts."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, total: Decimal, money: list[Money], by_day: dict[int, Decimal] | None = None) -> int:
        return len(money)


class Coded(Action):
    """Refuse every name, with a code of the app's own."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, name: str) -> int:
        raise InvalidInput("That name is taken", details={"name": {"code": "name_taken", "message": "Already taken"}})


class Sku(BaseModel):
    """A stock-keeping unit: `none` is refused with a plain ValueError, `gone` with a code of the app's own."""

    code: str

    @field_validator("code")
    @classmethod
    def _known(cls, value: str) -> str:
        if value == "none":
            raise ValueError("No such product")
        if value == "gone":
            raise PydanticCustomError("out_of_stock", "Not enough stock")
        return value


class Stock(Action):
    """Echo a SKU's code."""

    policy = "public"
    tool = True

    async def handle(self, ctx: Context, sku: Sku) -> str:
        return sku.code
