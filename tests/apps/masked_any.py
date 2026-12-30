"""An app that does not start: a mask in a filled generic class, beside a field with no type (tests/test_masked_returns.py)."""

from dataclasses import dataclass
from typing import Annotated, Any

from pydantic import PlainSerializer

from bast import Action, Context

type Masked = Annotated[str, PlainSerializer(lambda value: "***")]


@dataclass
class Meta[T]:
    item: T
    meta: dict[str, Any]


class ShowMeta(Action):
    """Never reached."""

    policy = "public"
    mutates = False

    async def handle(self, ctx: Context) -> Meta[Masked]:
        return Meta("LEAK", {})
