"""A small app (`mcp`, `realtime`) for `validation_error.details` on every door (tests/test_validation_details.py).

- `name_tags` takes a `name` (1 to 5 characters) and a list of `tags`, each a `Tag` with a `label` of at least one
  character: Bast's input validation refuses what breaks either;
- `taken` refuses its `name` itself, with a hand-written `InvalidInput`;
- `pay` takes a `total` and a list of `money`, each an amount sent as `Amt` (an alias): a `Decimal` too long
  written out is refused under the path the client sent.
"""

from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, Field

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
