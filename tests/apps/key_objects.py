"""An app (`database`, `mcp`, `realtime`) whose results use an object as a dictionary key (tests/test_key_objects.py, 17tnw2bx8m7).
The hidden value of each object is `LEAK`. It is built with the `fresh_process` fixture."""

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Annotated, Any

from pydantic import BaseModel, Field, PlainSerializer

from bast import Action, Context, Model
from bast.realtime import channels


class Card(BaseModel, frozen=True):
    token: str = Field(default="LEAK", exclude=True)


@dataclass(frozen=True)
class Row:
    token: str = "LEAK"


class KeySheet(Model):
    name: str
    data: dict[str, Any]


class Holder(Enum):
    CARD = Card()


class Value(Enum):
    BY_CARD = {Card(): 1}  # noqa: RUF012


class Out(BaseModel):
    held: Any


class ByCard(BaseModel):
    held: dict[Card, int]


class ByHolder(BaseModel):
    held: dict[Holder, int]


class ByHolderOrText(BaseModel):
    held: dict[Holder | str, int]


class ByWritten(BaseModel):
    held: dict[Annotated[str, PlainSerializer(lambda _: Card())], int]


def _out(_: str) -> Out:
    return Out(held={Card(): 1})


def _any(_: str) -> Any:
    return Out(held={Card(): 1})


def _sheet(**data: Any) -> KeySheet:
    sheet = KeySheet(name="LEAK", data=data)
    sheet.id, sheet.created_at, sheet.updated_at = 1, datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC)
    return sheet


UNHASHABLE = r"TypeError: (cannot use '(dict|tuple)' as a dict key \()?unhashable type: 'dict'"
"""Python 3.14 says first what was used as the key."""
NO_KEY = "TypeError: Cannot serialize a dict key of type"
MISMATCH = "ResultMismatch: The result does not match its declared type"
REFUSED: dict[str, tuple[Any, Callable[[], Any], str]] = {
    "declared": (ByCard, lambda: ByCard(held={Card(): 1}), UNHASHABLE),
    "model": (Out, lambda: Out(held={Card(): 1}), UNHASHABLE),
    "dataclass": (Out, lambda: Out(held={Row(): 1}), UNHASHABLE),
    "in_a_tuple": (Out, lambda: Out(held={(Card(), 1): 1}), UNHASHABLE),
    "in_a_dict": (dict[str, Any], lambda: {"held": {Card(): 1}}, NO_KEY),
    "enum_member_in_a_dict": (dict[str, Any], lambda: {"held": {Holder.CARD: 1}}, NO_KEY),
    "any": (Any, lambda: {Card(): 1}, NO_KEY),
    "in_a_deque": (Out, lambda: Out(held=deque([{Card(): 1}])), UNHASHABLE),
    "record": (Out, lambda: Out(held={_sheet(): 1}), MISMATCH),
    "returned_by_a_serializer_that_says_so": (Annotated[str, PlainSerializer(_out)], lambda: "x", MISMATCH),
}
"""What `main` refuses: the return type, the result and a pattern of the error in the log."""
SENT: dict[str, tuple[Any, Callable[[], Any]]] = {
    "object_in_a_dict": (dict[str, Any], lambda: {"held": Out(held={Card(): 1})}),
    "object_in_a_list": (list[Any], lambda: [Out(held={Row(): 1})]),
    "enum_member": (Out, lambda: Out(held={Holder.CARD: 1})),
    "declared_enum": (ByHolder, lambda: ByHolder(held={Holder.CARD: 1})),
    "enum_member_in_a_tuple": (Out, lambda: Out(held={(Holder.CARD, 1): 1})),
    "enum_member_in_a_deque": (Out, lambda: Out(held=deque([{Holder.CARD: 1}]))),
    "enum_member_in_a_union": (ByHolderOrText, lambda: ByHolderOrText(held={Holder.CARD: 1})),
    "object_as_object": (object, lambda: Out(held={Card(): 1})),
    "returned_by_a_serializer_that_says_any": (Annotated[str, PlainSerializer(_any)], lambda: "x"),
    "field_of_a_record": (KeySheet, lambda: _sheet(by_card={Card(): 1})),
    "value_of_an_enum": (Out, lambda: Out(held=Value.BY_CARD)),
    "returned_by_a_serializer": (Annotated[str, PlainSerializer(lambda _: Out(held={Card(): 1}))], lambda: "x"),
    "written_by_a_key_serializer": (ByWritten, lambda: ByWritten(held={"a": 1})),
}
"""Where the object's text is sent as the key."""


channels.channel("room", policy="public")


class PublishKey(Action):
    """Publishes an object, or a dictionary, with an object as a key."""

    policy = "public"

    async def handle(self, ctx: Context, in_an_object: bool) -> int:
        channels.publish("room", {"held": Out(held={Card(): 1}) if in_an_object else {Card(): 1}})
        return 1


def _action(name: str, output: Any, make: Callable[[], Any]) -> None:
    async def handle(self: Any, ctx: Context) -> Any:
        return make()

    handle.__annotations__["return"] = output
    members = {"__module__": __name__, "__doc__": "Shows it.", "policy": "public", "mutates": False, "tool": True, "handle": handle}
    type(name.title().replace("_", ""), (Action,), members)


for _name, (_output, _make, _) in REFUSED.items():
    _action(f"refused_{_name}", _output, _make)
for _name, (_output, _make) in SENT.items():
    _action(f"sent_{_name}", _output, _make)
