"""An app that does not start: the class keeps the value of the enum, which the other member would send without its mask."""

from enum import Enum
from typing import Annotated, Generic, TypeVar

import pydantic
from pydantic import PlainSerializer

from bast import Action, Context

T = TypeVar("T")


def stars(value: object) -> str:
    return "***"


Masked = Annotated[str, PlainSerializer(stars)]


class Colour(Enum):
    RED = "LEAK"


class Envelope(pydantic.BaseModel, Generic[T]):
    model_config = pydantic.ConfigDict(use_enum_values=True)
    item: T
    either: Annotated[Colour, PlainSerializer(stars)] | str


class ShowEnvelope(Action):
    """Shows it on every door."""

    policy = "public"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> Envelope[Masked]:
        return Envelope[Masked](item="a", either=Colour.RED)
