"""An app (`database`, `mcp`, `realtime`) whose results hold an object that hides or masks a value where the declared type does not
name its class, and where it does (tests/test_open_types.py). Every hidden value is `LEAK`."""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Annotated, Any, NamedTuple, TypedDict

import pydantic
from pydantic import BaseModel, ConfigDict, Field, PlainSerializer, SerializationInfo, computed_field

from bast import Action, Context

Masked = Annotated[str, PlainSerializer(lambda _: "***")]
MaskedForJson = Annotated[str, PlainSerializer(lambda _: "***", when_used="json")]
Hidden = Annotated[str, Field(exclude=True)]


def _by_mode(value: str, info: SerializationInfo) -> str:
    return "***" if info.mode == "json" else value


class ModelMasks(BaseModel):
    token: Masked = "LEAK"


class ModelHides(BaseModel):
    token: Hidden = "LEAK"


class ModelMasksForJson(BaseModel):
    token: MaskedForJson = "LEAK"


class ModelMasksByMode(BaseModel):
    token: Annotated[str, PlainSerializer(_by_mode)] = "LEAK"


@pydantic.dataclasses.dataclass
class PydanticDataclassMasks:
    token: Masked = "LEAK"


@dataclass
class DataclassMasks:
    token: Masked = "LEAK"


@dataclass
class DataclassHides:
    token: Hidden = "LEAK"


class RowMasks(TypedDict):
    token: Masked


class RowShows(TypedDict):
    token: str


class RowHides(TypedDict):
    token: Hidden


class TupleMasks(NamedTuple):
    token: Masked = "LEAK"


class Card(BaseModel):
    token: str = "shown"


class CardHides(Card):
    token: Hidden = "LEAK"


class CardMasks(Card):
    token: Masked = "LEAK"


class HoldsAny(BaseModel):
    held: Any


class HoldsADict(BaseModel):
    held: dict[str, Any]


class HoldsExtra(BaseModel):
    model_config = ConfigDict(extra="allow")


class HoldsCard(BaseModel):
    held: Card


class HoldsChild(BaseModel):
    held: CardHides


class HoldsDataclass(BaseModel):
    held: DataclassMasks


class HoldsCards(BaseModel):
    held: Iterable[Card]


class ComputesACard(BaseModel):
    @computed_field
    @property
    def held(self) -> Card:
        return CardHides()


class Out(BaseModel):
    details: Any


OBJECTS: dict[str, Any] = {
    "model_masks": ModelMasks,
    "model_hides": ModelHides,
    "model_masks_for_json": ModelMasksForJson,
    "model_masks_by_mode": ModelMasksByMode,
    "pydantic_dataclass_masks": PydanticDataclassMasks,
    "dataclass_masks": DataclassMasks,
    "dataclass_hides": DataclassHides,
    "row_masks": lambda: RowMasks(token="LEAK"),
    "row_hides": lambda: RowHides(token="LEAK"),
    "tuple_masks": TupleMasks,
    "child_hides": CardHides,
    "any_holds_a_model": lambda: HoldsAny(held=ModelMasks()),
    "any_holds_a_dataclass": lambda: HoldsAny(held=DataclassMasks()),
    "dict_holds_a_dataclass": lambda: HoldsADict(held={"one": DataclassMasks()}),
    "extra_holds_a_dataclass": lambda: HoldsExtra.model_validate({"held": DataclassMasks()}),
    "any_holds_a_child": lambda: HoldsAny(held=CardHides()),
    "field_names_the_parent": lambda: HoldsCard(held=CardHides()),
    "field_names_the_child": lambda: HoldsChild(held=CardHides()),
    "field_names_the_dataclass": lambda: HoldsDataclass(held=DataclassMasks()),
    "iterator_of_children": lambda: HoldsCards(held=iter([CardHides()])),
    "computed_child": ComputesACard,
}
"""Makes each object that stands where no type names its class."""

DECLARED: dict[str, tuple[Any, Any]] = {
    "dataclass_masks": (DataclassMasks, DataclassMasks),
    "dataclass_hides": (list[DataclassHides], lambda: [DataclassHides()]),
    "dataclass_in_a_field": (HoldsDataclass, lambda: HoldsDataclass(held=DataclassMasks())),
    "row_masks": (RowMasks, lambda: RowMasks(token="LEAK")),
    "row_hides": (RowHides, lambda: RowHides(token="LEAK")),
    "row_first_in_a_union": (RowHides | RowShows, lambda: RowHides(token="LEAK")),
    "row_after_one_that_shows": (RowShows | RowHides, lambda: RowHides(token="LEAK")),
    "child": (CardHides, CardHides),
    "child_in_a_field": (HoldsChild, lambda: HoldsChild(held=CardHides())),
    "parent_of_one_that_hides": (Card, CardHides),
    "parent_of_one_that_masks": (list[Card], lambda: [CardMasks()]),
    "parent_in_a_field": (HoldsCard, lambda: HoldsCard(held=CardHides())),
    "computed_child": (ComputesACard, ComputesACard),
    "masks_by_mode": (ModelMasksByMode, ModelMasksByMode),
}
"""Return types that name a class, and what makes the result."""


def _action(name: str, output: Any, make: Any) -> None:
    async def handle(self: Any, ctx: Context) -> Any:
        return make()

    handle.__annotations__["return"] = output
    members = {"__module__": __name__, "__doc__": "Shows it.", "policy": "public", "mutates": False, "tool": True, "handle": handle}
    type(name.title().replace("_", ""), (Action,), members)


for _name, _make in OBJECTS.items():
    _action(f"typed_{_name}", Out, lambda make=_make: Out(details=make()))
    _action(f"plain_{_name}", dict[str, Any], lambda make=_make: {"held": make()})
    _action(f"listed_{_name}", list[Any], lambda make=_make: [make()])
    _action(f"whole_{_name}", Any, _make)
for _name, (_output, _make) in DECLARED.items():
    _action(f"declared_{_name}", _output, _make)
