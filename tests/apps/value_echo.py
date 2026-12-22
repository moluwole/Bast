"""A small app (`mcp`, `realtime`) for the value-echo tests (tests/test_value_free_doors.py, 17tnw2bu3tv): one action
whose input takes values Pydantic refuses with messages built from the input (a UUID, a tagged union, a list with a
minimum length), an object that takes no extra keys, and a free mapping of names to numbers; and one GraphQL-typed
action (`send`) whose input object nests a list of objects, an enum and a `Decimal`."""

import enum
import uuid
from decimal import Decimal
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ByteSize, ConfigDict, Field

from bast import Action, Context


class Cat(BaseModel):
    kind: Literal["cat"]


class Dog(BaseModel):
    kind: Literal["dog"]


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    nickname: str = ""
    first_name: str = Field("", alias="first-name")


class Take(Action):
    """Take values of every kind the value-echo tests send."""

    policy = "public"
    tool = True

    async def handle(
        self,
        ctx: Context,
        ident: uuid.UUID | None = None,
        pet: Annotated[Cat | Dog, Field(discriminator="kind")] | None = None,
        codes: Annotated[list[int], Field(min_length=2)] | None = None,
        profile: Profile | None = None,
        scores: dict[str, int] | None = None,
        tz: ZoneInfo | None = None,
        size: ByteSize | None = None,
    ) -> int:
        return 0


class Role(enum.Enum):
    ADMIN = "admin"
    MEMBER = "member"


class Item(BaseModel):
    name: str
    qty: int
    tags: list[str] = []


class Invite(BaseModel):
    email: str
    flag: bool = False
    role: Role = Role.MEMBER
    amount: Decimal | None = None
    items: list[Item] = []


class Send(Action):
    """Take an invitation and loose scalars, as GraphQL types them."""

    policy = "public"

    async def handle(
        self, ctx: Context, invite: Invite, flag: bool = False, name: str = "", f: float = 0.0, n: int = 0
    ) -> int:
        return 0
