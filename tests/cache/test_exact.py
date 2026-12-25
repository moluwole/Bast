"""What a cached typed result must survive to be stored (`bast.cache.exact`): its JSON, read back with no default to
fill a gap, is identical to the result by a comparison of Bast's own, never `==`."""

import dataclasses
import ipaddress
import math
import uuid
from collections import deque
from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from enum import Enum
from pathlib import PurePosixPath
from typing import Annotated, Any, Generic, NamedTuple, NotRequired, TypedDict, TypeVar
from zoneinfo import ZoneInfo

import pytest
from pydantic import AnyUrl, BaseModel, ConfigDict, Field, PrivateAttr, SecretStr, TypeAdapter, field_validator
from pydantic_core import SchemaValidator, TzInfo

from bast.cache import exact
from bast.cache.exact import ExactReader, difference

T = TypeVar("T")
SETTING = {"level": 5}


class Color(Enum):
    RED = "red"
    BLUE = "blue"


class Pair(NamedTuple):
    left: int
    right: Any


class Text(str):
    pass


class Row(BaseModel):
    id: int
    note: Any = None


class SameFields(BaseModel):
    id: int
    note: Any = None


class AlwaysEqual(BaseModel):
    id: int

    def __eq__(self, other: object) -> bool:
        return True


class Open(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: int


class Private(BaseModel):
    id: int
    _level: int = PrivateAttr(default=1)


@dataclasses.dataclass
class Card:
    id: int
    level: int = dataclasses.field(default=1, compare=False)


@dataclasses.dataclass(slots=True)
class Slotted:
    id: int
    level: int = dataclasses.field(default=1, compare=False)


@dataclasses.dataclass
class OnADict(dict[str, int]):
    id: int = 1


def test_values_that_read_back_are_identical() -> None:
    link = AnyUrl("https://example.com/a")
    for before, after in (
        (None, None), (True, True), (1, 1), ("a", "a"), (b"a", b"a"), (1.5, 1.5), (Decimal("1.50"), Decimal("1.50")),
        (date(2026, 1, 1), date(2026, 1, 1)), (timedelta(1), timedelta(1)), (time(1, 2), time(1, 2)),
        (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=TzInfo(0))),
        (datetime(2026, 1, 1, tzinfo=timezone(timedelta(hours=1))), datetime(2026, 1, 1, tzinfo=TzInfo(3600))),
        (uuid.UUID(int=1), uuid.UUID(int=1)), (Color.RED, Color.RED), (link, AnyUrl("https://example.com/a")),
        (ipaddress.ip_address("10.0.0.1"), ipaddress.ip_address("10.0.0.1")), (PurePosixPath("a"), PurePosixPath("a")),
        ([1, [2]], [1, [2]]), ((1, 2), (1, 2)), (Pair(1, "a"), Pair(1, "a")), ({"a": 1}, {"a": 1}),
        ({1, 2, 3}, {3, 2, 1}), (frozenset({"a"}), frozenset({"a"})),
        (Row(id=1), Row(id=1, note=None)), (Open.model_validate({"id": 1, "x": 2}), Open.model_validate({"id": 1, "x": 2})),
        (Card(1, 2), Card(1, 2)), (Slotted(1, 2), Slotted(1, 2)),
    ):
        assert difference(before, after) is None, before


def test_near_misses_are_differences() -> None:
    paris = ZoneInfo("Europe/Paris")
    noon = datetime(2026, 1, 1, 12)
    for before, after in (
        (True, 1), (1, 1.0), (0.0, -0.0), (math.nan, math.nan), (Decimal("1E+3"), Decimal("1000")), (Decimal("1.5"), Decimal("1.50")),
        (noon.replace(tzinfo=paris), noon.replace(tzinfo=TzInfo(3600))), (noon.replace(tzinfo=paris), noon.replace(tzinfo=paris)),
        (noon, noon.replace(tzinfo=UTC)), (noon.replace(fold=1), noon),
        (noon.replace(tzinfo=UTC), noon.replace(hour=13, tzinfo=TzInfo(3600))), (time(1, fold=1), time(1)),
        (Color.RED, Color.BLUE), (Color.RED, "red"), ([1], (1,)), ([1], [1, 2]), ([1], [True]), (Pair(1, 2), (1, 2)),
        (Pair(1, 1), Pair(1, True)), ({"a": 1}, {"a": True}), ({1: "a"}, {True: "a"}), ({"a": 1, "b": 2}, {"b": 2, "a": 1}),
        ({1}, {True}), ({1}, {2}), (Text("a"), Text("a")), (Text("a"), "a"), (deque([1]), deque([1])),
        (SecretStr("a"), SecretStr("a")), (object, object),
        (Row(id=1, note=1), Row(id=1, note=True)), (Row(id=1), SameFields(id=1)), (AlwaysEqual(id=1), AlwaysEqual(id=2)),
        (Open.model_validate({"id": 1, "x": 2}), Open(id=1)), (Private(id=1), Private(id=1)),
        (Card(1, 2), Card(1, 3)), (Slotted(1, 2), Slotted(1, 3)), (OnADict(), OnADict()),
    ):
        assert difference(before, after) is not None, (before, after)


def test_an_attribute_the_class_does_not_declare_is_a_difference() -> None:
    card = Card(1)
    card.extra = "x"  # pyright: ignore[reportAttributeAccessIssue]
    assert difference(card, Card(1)) is not None
    unset = Slotted(1)
    del unset.level
    assert difference(Slotted(1), unset) is not None


def test_a_difference_names_the_class_and_field_and_no_value() -> None:
    said = difference([Row(id=1, note={"ada@x.io": "hunter2"})], [Row(id=1, note={"ada@x.io": "other"})])
    assert said is not None and "Row.note" in said
    assert "ada" not in said and "hunter2" not in said and "other" not in said


# --- reading back with no defaults --------------------------------------------------------------------------------


class HiddenModel(BaseModel):
    id: int
    level: int = Field(default_factory=lambda: SETTING["level"], exclude=True)


@dataclasses.dataclass
class HiddenCard:
    id: int
    level: Annotated[int, Field(exclude=True)] = dataclasses.field(default_factory=lambda: SETTING["level"])


@dataclasses.dataclass
class AliasCard:
    id: int
    level: Annotated[int, Field(validation_alias="Level")] = 5


@dataclasses.dataclass
class LateCard(Generic[T]):
    id: T
    level: int = dataclasses.field(init=False, default_factory=lambda: SETTING["level"])
    kind: str = dataclasses.field(init=False, default="plain")


@dataclasses.dataclass
class ClassDefaultCard:
    id: int
    restricted: bool = dataclasses.field(init=False, default=False)


class HiddenKeys(TypedDict):
    id: int
    level: Annotated[int, Field(default_factory=lambda: SETTING["level"], exclude=True)]


class OptionalKeys(TypedDict):
    id: int
    level: NotRequired[int]


class NamedLikeASchema(BaseModel):
    """Fields named as the keys of a Pydantic core schema."""

    type: int = Field(default=1, exclude=True)
    metadata: int = 1
    cls: int = 1


class HiddenMetadata(BaseModel):
    metadata: int = Field(default=1, exclude=True)


class HiddenMembers(TypedDict):
    members: Annotated[int, Field(default=1, exclude=True)]


class Holder(BaseModel):
    model: HiddenModel | None = None
    card: HiddenCard | None = None
    keys: list[HiddenKeys] = []


def refusal(tp: Any, value: Any) -> str | None:
    adapter: TypeAdapter[Any] = TypeAdapter(tp)
    return ExactReader(adapter).refusal(adapter.dump_json(value), value)


@pytest.mark.parametrize(
    ("tp", "value"),
    [
        (list[HiddenModel], [HiddenModel(id=1)]), (list[HiddenCard], [HiddenCard(1)]), (AliasCard, AliasCard(1)),
        (LateCard[int], LateCard(1)), (list[HiddenKeys], [{"id": 1, "level": 5}]), (Holder, Holder(model=HiddenModel(id=1))),
        (Holder, Holder(card=HiddenCard(1))), (Holder, Holder(keys=[{"id": 1, "level": 5}])),
        (NamedLikeASchema, NamedLikeASchema()), (HiddenMetadata, HiddenMetadata()), (HiddenMembers, {"members": 1}),
    ],
)
def test_a_value_only_a_default_gives_back_is_refused_even_when_it_matches(tp: Any, value: Any) -> None:
    """The default may depend on something that changes: it matches now and would differ later. This also pins
    pydantic-core's `_use_prebuilt=False`: without it the nested cases get their defaults back."""
    assert TypeAdapter(tp).validate_json(TypeAdapter(tp).dump_json(value)) == value  # the ordinary reader sees nothing
    assert refusal(tp, value) is not None


def test_a_late_field_is_refused_only_once_the_instance_sets_it() -> None:
    """Unset, it is the class's own attribute, the same on both; set, the JSON cannot give it back."""
    card = ClassDefaultCard(1)
    assert refusal(ClassDefaultCard, card) is None
    card.restricted = True
    assert refusal(ClassDefaultCard, card) is not None


def test_results_whose_json_holds_everything_are_not_refused() -> None:
    assert refusal(list[Row], [Row(id=1), Row(id=2, note=[1])]) is None
    assert refusal(list[OptionalKeys], [{"id": 1}, {"id": 1, "level": 2}]) is None
    assert refusal(Card, Card(1)) is None
    assert refusal(Holder, Holder()) is None


class Wide(BaseModel):
    id: int
    flag: bool = False


class Narrow(BaseModel):
    id: int


def test_a_union_is_read_as_the_member_that_was_stored() -> None:
    adapter: TypeAdapter[Any] = TypeAdapter(list[Wide | Narrow])
    payload = adapter.dump_json([Narrow(id=1)])
    assert type(adapter.validate_json(payload)[0]) is Wide  # why a hit cannot use the ordinary reader
    reader = ExactReader(adapter)
    assert reader.refusal(payload, [Narrow(id=1)]) is None
    assert type(reader.read(payload)[0]) is Narrow


class Picky(BaseModel):
    names: dict[str, str]
    hidden: int = Field(default=1, exclude=True)

    @field_validator("names")
    @classmethod
    def refuse(cls, value: dict[str, str]) -> dict[str, str]:
        if "ada@x.io" in value and value["ada@x.io"] == "hunter2":
            raise ValueError(f"refused {value}")
        return value


def test_a_refusal_names_the_missing_field_and_never_quotes_a_value() -> None:
    row = HiddenModel(id=1)
    said = refusal(dict[str, HiddenModel], {"ada@x.io": row})
    assert said is not None and "HiddenModel.level" in said and "ada" not in said
    said = refusal(Picky, Picky.model_construct(names={"ada@x.io": "hunter2"}, hidden=1))
    assert said is not None and "Picky" in said and "ada" not in said and "hunter2" not in said


class Unhashed(BaseModel):
    id: int

    def __getattribute__(self, name: str) -> Any:
        if name == "__pydantic_extra__":
            raise RuntimeError("hunter2")
        return super().__getattribute__(name)


def test_a_comparison_that_raises_is_a_refusal() -> None:
    reader = ExactReader(TypeAdapter(Unhashed))
    said = reader.refusal(b'{"id":1}', Unhashed(id=1))
    assert said is not None and "hunter2" not in said


# --- pydantic-core changing under us ------------------------------------------------------------------------------


@pytest.fixture
def fresh_canary() -> Iterator[None]:
    exact.defaults_stay_out.cache_clear()
    yield
    exact.defaults_stay_out.cache_clear()


def _refuses_the_option(schema: Any, config: Any = None) -> SchemaValidator:
    return SchemaValidator(schema, config)


def _ignores_the_option(schema: Any, config: Any = None, **ignored: Any) -> SchemaValidator:
    return SchemaValidator(schema, config)


@pytest.mark.parametrize("changed", [_refuses_the_option, _ignores_the_option])
def test_nothing_is_exact_when_the_reader_cannot_leave_defaults_out(
    changed: Any, monkeypatch: pytest.MonkeyPatch, fresh_canary: None
) -> None:
    monkeypatch.setattr(exact, "SchemaValidator", changed)
    assert refusal(Row, Row(id=1)) is not None
