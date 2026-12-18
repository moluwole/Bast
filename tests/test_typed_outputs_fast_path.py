"""Typed outputs, review round 3 (Vera M3): a typed result that holds no naive datetime is rendered by Pydantic's
own JSON dump (`JsonRenderer.fast`), after a generated checker that also looks at every datetime position
(`ShapeCheck.scan`). A result with a naive datetime, or a declared type whose datetimes the checker cannot all see
(`Any`, a custom serializer, a renamed key), takes the Python-mode path (`JsonRenderer.slow`), where `_datetime`
writes it. Both paths give the same bytes wherever the fast one may run."""

import dataclasses
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from enum import Enum, IntEnum
from typing import Any, Literal, NotRequired, TypedDict
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from pydantic import BaseModel, ConfigDict, Field, SecretStr, TypeAdapter

from bast.serialization import JsonRenderer, ResultMismatch
from tests.test_typed_outputs import a_record, store  # noqa: F401  # pyright: ignore[reportUnusedImport]  (store: a fixture)

ZONES: list[Any] = [UTC, timezone.utc, timezone(timedelta(0)), ZoneInfo("UTC"), ZoneInfo("Europe/London"), timezone(timedelta(hours=5, minutes=30)), timezone(timedelta(hours=-8))]


class Colour(str, Enum):
    RED = "red"


class Level(IntEnum):
    HIGH = 3


class Line(BaseModel):
    sku: str
    qty: int
    price: Decimal
    at: datetime
    note: str | None = None


class Report(BaseModel):
    title: str
    lines: list[Line]


@dataclasses.dataclass
class Box:
    at: datetime | None
    day: date
    many: list[datetime]


class Keys(TypedDict):
    at: datetime
    later: NotRequired[datetime]
    by_name: dict[str, datetime]
    pairs: tuple[datetime, ...]
    box: Box


class Wide(BaseModel):
    ratio: float
    count: int
    flag: bool
    big: int
    colour: Colour
    level: Level
    ident: UUID
    took: timedelta
    blob: bytes
    clock: time
    secret: SecretStr
    choice: Literal["a", "b"]
    price: Decimal
    tags: set[str]
    stamps: frozenset[datetime]


def stamps(zone: Any, micro: int) -> list[datetime]:
    return [datetime(2026, 1, 2, 3, 4, 5, micro, tzinfo=zone), datetime(1, 1, 1, tzinfo=zone) if zone is not ZoneInfo("Europe/London") else datetime(1990, 6, 1, tzinfo=zone)]


def cases() -> list[tuple[str, Any, Any]]:
    found: list[tuple[str, Any, Any]] = []
    for zone in ZONES:
        for micro in (0, 6, 999999):
            at, other = stamps(zone, micro)
            label = f"{zone}-{micro}"
            lines = [Line(sku="s", qty=1, price=Decimal("2.50"), at=at), Line(sku="ü", qty=-2, price=Decimal("-0.001"), at=other, note="n")]
            found.append((f"report-{label}", Report, Report(title="r", lines=lines)))
            box = Box(at=at, day=date(2026, 1, 2), many=[at, other])
            found.append((f"keys-{label}", Keys, Keys(at=at, by_name={"a": at}, pairs=(other,), box=box)))
            found.append((f"keys-later-{label}", Keys, Keys(at=at, later=other, by_name={}, pairs=(), box=dataclasses.replace(box, at=None))))
    wide: dict[str, Any] = {
        "ratio": 2.5, "count": 3, "flag": True, "big": 2**70, "colour": Colour.RED, "level": Level.HIGH, "ident": UUID(int=5),
        "took": timedelta(days=1, seconds=1, microseconds=5), "blob": b"bytes", "clock": time(3, 4, 5),
        "secret": SecretStr("never"), "choice": "a", "price": Decimal("1000.5"), "tags": {"t"},
        "stamps": frozenset({datetime(2026, 1, 2, tzinfo=UTC)}),
    }
    found.append(("wide", Wide, Wide(**wide)))
    found.append(("wide-coerced", Wide, Wide.model_construct(None, **(wide | {"ratio": True, "count": False, "big": 2}))))  # a bool at a float, an int
    found.append(("wide-int-at-float", Wide, Wide.model_construct(None, **(wide | {"ratio": 7, "price": Decimal("NaN")}))))
    found.append(("list-of-floats", list[float], [1, True, 2.5, False, float("inf")]))
    found.append(("empty-report", Report, Report(title="", lines=[])))
    found.append(("optional-none", Report | None, None))
    return found


CASES = cases()


@pytest.mark.parametrize(("declared", "value"), [(declared, value) for _, declared, value in CASES], ids=[name for name, _, _ in CASES])
def test_the_fast_and_slow_paths_give_the_same_bytes(declared: Any, value: Any) -> None:
    render = JsonRenderer(declared)
    assert render.fast, "every datetime position of this type is seen by the checker"
    assert render.takes_fast_path(value), "no naive datetime: the fast path is taken"
    assert render(value) == render.slow(value) == TypeAdapter(declared).dump_json(value)


def test_a_decimal_with_an_exponent_takes_the_slow_path() -> None:
    """Pydantic's JSON writes `str(Decimal("1E+3"))`; every door writes it without the exponent (`decimal_text`)."""
    render = JsonRenderer(Wide)
    wide = next(value for name, _, value in CASES if name == "wide")
    value = wide.model_copy(update={"price": Decimal("1E+3")})
    assert not render.takes_fast_path(value)
    assert b'"price":"1000"' in render(value)
    assert render(value) == render.slow(value)


def test_a_record_is_written_the_same_on_both_paths(store: Any) -> None:
    class Held(BaseModel):
        ware: store  # pyright: ignore[reportInvalidTypeForm]
        wares: list[store]  # pyright: ignore[reportInvalidTypeForm]
        at: datetime

    render = JsonRenderer(Held)
    value = Held(ware=a_record(store), wares=[a_record(store)], at=datetime(2026, 1, 2, tzinfo=UTC))
    assert render.fast and render.takes_fast_path(value)
    assert render(value) == render.slow(value)
    assert b"secret_code" not in render(value)


NAIVE = datetime(2026, 1, 2, 3, 4, 5)


@pytest.mark.parametrize(
    ("declared", "value"),
    [
        (Report, Report(title="r", lines=[Line(sku="s", qty=1, price=Decimal("1"), at=datetime(2026, 1, 2, tzinfo=UTC)), Line(sku="s", qty=1, price=Decimal("1"), at=NAIVE)])),
        (Keys, Keys(at=datetime(2026, 1, 2, tzinfo=UTC), by_name={"a": NAIVE}, pairs=(), box=Box(at=None, day=date(2026, 1, 2), many=[]))),
        (Keys, Keys(at=datetime(2026, 1, 2, tzinfo=UTC), later=NAIVE, by_name={}, pairs=(), box=Box(at=None, day=date(2026, 1, 2), many=[]))),
        (Keys, Keys(at=datetime(2026, 1, 2, tzinfo=UTC), by_name={}, pairs=(NAIVE,), box=Box(at=None, day=date(2026, 1, 2), many=[]))),
        (Keys, Keys(at=datetime(2026, 1, 2, tzinfo=UTC), by_name={}, pairs=(), box=Box(at=NAIVE, day=date(2026, 1, 2), many=[]))),
        (Keys, Keys(at=datetime(2026, 1, 2, tzinfo=UTC), by_name={}, pairs=(), box=Box(at=None, day=date(2026, 1, 2), many=[NAIVE]))),
        (Wide, Wide.model_construct(stamps=frozenset({NAIVE}))),
    ],
    ids=["report", "dict-value", "not-required", "tuple", "dataclass", "dataclass-list", "frozenset"],
)
def test_a_naive_datetime_anywhere_takes_the_slow_path(declared: Any, value: Any) -> None:
    render = JsonRenderer(declared)
    assert not render.takes_fast_path(value)
    if declared is not Wide:
        assert render(value) == render.slow(value)
        assert b"03:04:05Z" in render(value)


SUB_MINUTE: list[tuple[str, datetime]] = [
    ("thirty-seconds", datetime(2026, 1, 1, tzinfo=timezone(timedelta(seconds=30)))),
    ("dublin-1900", datetime(1900, 6, 1, tzinfo=ZoneInfo("Europe/Dublin"))),
    ("monrovia-1960", datetime(1960, 6, 1, tzinfo=ZoneInfo("Africa/Monrovia"))),
]


@pytest.mark.parametrize(("label", "at"), SUB_MINUTE, ids=[label for label, _ in SUB_MINUTE])
def test_an_offset_with_seconds_takes_the_slow_path(label: str, at: datetime) -> None:
    """Pydantic's JSON writer drops the seconds of a UTC offset: such a datetime goes to the slow path, which
    writes them (Cody M1, round 4)."""
    render = JsonRenderer(Report)
    value = Report(title=label, lines=[Line(sku="s", qty=1, price=Decimal("1"), at=at)])
    assert not render.takes_fast_path(value)
    assert render(value) == render.slow(value)
    offset = at.utcoffset()
    assert offset is not None and at.isoformat()[-9:].encode() in render(value)


def test_a_datetime_at_a_date_takes_the_slow_path() -> None:
    render = JsonRenderer(Box)
    value = Box(at=None, day=datetime(2026, 1, 2, tzinfo=UTC), many=[])
    assert not render.takes_fast_path(value)
    with pytest.raises(ResultMismatch):  # refused, as the Python-mode dump refuses it
        render(value)


class Loose(BaseModel):
    model_config = ConfigDict(extra="allow")
    at: datetime


class Renamed(TypedDict):
    at: datetime


@pytest.mark.parametrize(
    "declared",
    [dict[str, Any], Loose, list[Any], dict[int, datetime], datetime | str, Literal[1, 2.5], Box | Line],
    ids=["any", "extra-allow", "list-any", "int-keys", "union", "float-literal", "object-union"],
)
def test_a_type_whose_datetimes_the_checker_cannot_all_see_always_takes_the_slow_path(declared: Any) -> None:
    assert not JsonRenderer(declared).fast


def test_a_mismatch_is_refused_on_the_fast_path_as_on_the_slow() -> None:
    render = JsonRenderer(Report)
    bads: list[Any] = [
        Report.model_construct(title=None, lines=[]),
        Report.model_construct(title="t", lines=[Line.model_construct(sku="s", qty="x", price=Decimal(1), at=datetime(2026, 1, 2, tzinfo=UTC))]),
        Report.model_construct(title="t", lines=None),
        {"title": "t", "lines": []},
    ]
    for bad in bads:
        with pytest.raises(ResultMismatch):
            render(bad)


def test_a_value_holding_itself_is_refused() -> None:
    class Node(BaseModel):
        at: datetime
        child: "Node | None" = None

    node = Node(at=datetime(2026, 1, 2, tzinfo=UTC))
    node.child = node
    with pytest.raises(ValueError, match="Circular reference"):  # as Pydantic's dump refuses it, on either path
        JsonRenderer(Node)(node)


def test_an_excluded_field_is_never_scanned() -> None:
    class Hidden(BaseModel):
        at: datetime
        gone: datetime = Field(default=NAIVE, exclude=True)

    render = JsonRenderer(Hidden)
    value = Hidden(at=datetime(2026, 1, 2, tzinfo=UTC))
    assert render.takes_fast_path(value) and render(value) == render.slow(value)


def test_a_computed_field_is_scanned() -> None:
    from pydantic import computed_field

    class Computed(BaseModel):
        at: datetime

        @computed_field
        @property
        def later(self) -> datetime:
            return NAIVE

    render = JsonRenderer(Computed)
    value = Computed(at=datetime(2026, 1, 2, tzinfo=UTC))
    assert render.fast and not render.takes_fast_path(value)
    assert render(value) == b'{"at":"2026-01-02T00:00:00Z","later":"2026-01-02T03:04:05Z"}'


def test_a_value_the_fast_dump_cannot_write_is_retried_on_the_slow_path() -> None:
    """A string that is not valid UTF-8 matches its type but cannot be encoded: the fast path does not call that a
    mismatch ("expected Report, got Report"); the slow path says why, naming no value (Cody L2, round 4)."""
    render = JsonRenderer(Report)
    value = Report(title="\ud800", lines=[])
    assert render.takes_fast_path(value)
    with pytest.raises(TypeError, match="not valid UTF-8") as raised:
        render(value)
    assert not isinstance(raised.value, ResultMismatch) and "\ud800" not in str(raised.value)
