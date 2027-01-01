"""An app that does not start: the serializer of the row would be given the card, and write what it masks."""

from typing import Annotated, Any, Generic, TypedDict, TypeVar

import pydantic
from pydantic import PlainSerializer, model_serializer

from bast import Action, Context

T = TypeVar("T")


def stars(value: object) -> str:
    return "***"


Masked = Annotated[str, PlainSerializer(stars)]


class Row(TypedDict):
    label: str

    @model_serializer  # type: ignore[misc]
    def write(self: Any) -> dict[str, Any]:
        return dict(self)


class Card(pydantic.BaseModel):
    token: Masked


class Envelope(pydantic.BaseModel, Generic[T]):
    item: T
    either: Row | Card


class ShowEnvelope(Action):
    """Shows it on every door."""

    policy = "public"
    mutates = False
    tool = True

    async def handle(self, ctx: Context) -> Envelope[Masked]:
        return Envelope[Masked](item="a", either=Card(token="LEAK"))
