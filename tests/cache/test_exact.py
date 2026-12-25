"""What a cached typed result must survive to be stored (`bast.cache.exact`): its JSON, read back with no default to
fill a gap, is identical to the result by a comparison of Bast's own, never `==`."""

import dataclasses
import ipaddress
import math
import uuid
from collections import defaultdict, deque
from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from enum import Enum
from functools import cached_property
from pathlib import PurePosixPath, PureWindowsPath
from typing import Annotated, Any, Generic, LiteralString, NamedTuple, NotRequired, TypedDict, TypeVar, cast
from zoneinfo import ZoneInfo

import pytest
from pydantic import AnyUrl, BaseModel, ConfigDict, Field, PrivateAttr, SecretStr, TypeAdapter, ValidationError, field_validator
from pydantic_core import PydanticCustomError, SchemaValidator, TzInfo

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


def test_saying_why_never_changes_the_callers_result() -> None:
    held = defaultdict[Any, Any](dict, {"b": 1})
    exact._unreadable(held, _error("missing", ("a",)))  # pyright: ignore[reportPrivateUsage]
    assert dict(held) == {"b": 1}


def _error(kind: LiteralString, loc: tuple[str | int, ...]) -> ValidationError:
    return ValidationError.from_exception_data("x", [{"type": PydanticCustomError(kind, "said"), "loc": loc, "input": 1}])


def test_an_apps_own_error_type_is_not_logged() -> None:
    said = exact._unreadable({}, _error("tok-secret", ()))  # pyright: ignore[reportPrivateUsage]
    assert "tok-secret" not in said and "custom error" in said


class Memo(BaseModel):
    id: int

    @cached_property
    def double(self) -> int:
        return self.id * 2


@dataclasses.dataclass
class MemoCard:
    id: int

    @cached_property
    def double(self) -> int:
        return self.id * 2


@pytest.mark.parametrize("made", [Memo(id=1), MemoCard(1)])
def test_a_cached_property_is_worked_out_again_and_compared(made: Any) -> None:
    kind = cast(type[Any], type(made))
    assert made.double == 2
    assert refusal(kind, made) is None
    made.__dict__["double"] = 3
    assert refusal(kind, made) == f"{kind.__name__}.double does not read back from its JSON as it was"


def test_keys_in_another_order_are_a_difference_that_says_so() -> None:
    said = difference(Row(id=1, note={"a": 1, "b": 2}), Row(id=1, note={"b": 2, "a": 1}))
    assert said == "Row.note holds a dict whose keys read back in another order than it was built in"


def test_a_canary_needs_every_kind_of_class_to_leave_its_defaults_out(
    fresh_canary: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A model that refuses a missing value says nothing of a dataclass that fills it."""
    real = exact._without_defaults  # pyright: ignore[reportPrivateUsage]

    schema: Any = getattr(exact, "_Canary").__pydantic_core_schema__  # noqa: B009
    fields = {name: dict(field) for name, field in schema["schema"]["fields"].items()}
    fields["inner"] = real(fields["inner"])
    changed = {**schema, "schema": {**schema["schema"], "fields": fields}}
    monkeypatch.setattr(exact, "_without_defaults", lambda _: changed)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    assert not exact.defaults_stay_out()


@pytest.mark.parametrize("name", ["double", "typed\nby a user"])
def test_an_undeclared_attribute_is_compared_but_never_named(name: str) -> None:
    before, after = Card(1), Card(1)
    setattr(before, name, 1)
    assert difference(before, after) == "Card holds an attribute it does not declare, which its JSON does not"
    setattr(after, name, 1)
    assert difference(before, after) is None
    setattr(after, name, 2)
    said = difference(before, after)
    assert said is not None and name not in said and "Card" in said


def test_names_users_choose_are_not_kept() -> None:
    held = [value for value in vars(exact).values() if hasattr(value, "cache_info")]
    before = [value.cache_info().currsize for value in held]
    for number in range(50):
        card = Card(1)
        setattr(card, f"user{number}", 1)
        difference(card, card)
    assert sum(value.cache_info().currsize for value in held) <= sum(before) + 3


def test_a_defaultdict_is_compared_with_what_it_fills_gaps_with() -> None:
    assert difference(defaultdict(int, a=1), defaultdict(int, a=1)) is None
    assert difference(defaultdict(int, a=1), defaultdict(float, a=1)) is not None
    assert difference(defaultdict(int, a=1), defaultdict(int, a=2)) is not None


def test_a_class_that_reads_back_as_another_is_named() -> None:
    assert difference([SameFields(id=1)], [Row(id=1)]) == "the result holds a SameFields, which reads back from its JSON as a Row"


def test_windows_paths_are_compared_as_written() -> None:
    assert difference(PureWindowsPath("A"), PureWindowsPath("A")) is None
    assert difference(PureWindowsPath("A"), PureWindowsPath("a")) is not None


def test_a_named_tuple_with_state_of_its_own_is_refused() -> None:
    class Loose(Pair):
        pass

    assert difference(Loose(1, 2), Loose(1, 2)) == "the result holds a Loose, which the cache cannot compare"


def test_the_drivers_uuid_is_the_same_value_as_uuids() -> None:
    DriverUUID = pytest.importorskip("asyncpg.pgproto.pgproto").UUID
    ref = uuid.uuid4()
    assert difference(DriverUUID(str(ref)), ref) is None
    assert difference(DriverUUID(str(ref)), uuid.uuid4()) is not None

    class Mine(uuid.UUID):
        pass

    assert difference(Mine(str(ref)), ref) is not None
