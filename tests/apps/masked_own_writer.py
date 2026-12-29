"""An app that does not start: the validator takes the text out of a class that writes itself, and the other member would send it."""

from typing import Annotated, Generic, TypeVar

import pydantic
from pydantic import AfterValidator, PlainSerializer, model_serializer

from bast import Action, Context

T = TypeVar("T")


def stars(value: object) -> str:
    return "***"


Masked = Annotated[str, PlainSerializer(stars)]


class Card(pydantic.BaseModel):
    token: str

    @model_serializer
    def write(self) -> dict[str, str]:
        return {"token": "***"}


def token_of(card: Card) -> str:
    return card.token


class Envelope(pydantic.BaseModel, Generic[T]):
    item: T
    either: Annotated[Card, AfterValidator(token_of)] | str


class ShowEnvelope(Action):
    """Shows it on every door."""

    policy = "public"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> Envelope[Masked]:
        return Envelope[Masked](item="a", either=Card(token="LEAK"))
