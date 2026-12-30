"""An app that does not start: the validator makes text of the number, which the other member would send without its mask."""

from typing import Annotated, Generic, TypeVar

import pydantic
from pydantic import AfterValidator, PlainSerializer

from bast import Action, Context

T = TypeVar("T")


def stars(value: object) -> str:
    return "***"


Masked = Annotated[str, PlainSerializer(stars)]


class Envelope(pydantic.BaseModel, Generic[T]):
    item: T
    either: Annotated[int, AfterValidator(str), PlainSerializer(stars)] | str


class ShowEnvelope(Action):
    """Shows it on every door."""

    policy = "public"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> Envelope[Masked]:
        return Envelope[Masked](item="a", either=5)
