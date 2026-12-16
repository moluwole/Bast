"""Typed outputs: a datetime renders the same inside a typed result as in a plain one, on every door. A naive
datetime is taken as UTC and written with `Z`, as REST always wrote one in a plain result; an aware one in UTC
is written with `Z` too, and another offset is kept. One function decides the spelling: `serialization._datetime`.

The declared type is dumped once in Python mode and turned into JSON values by `to_jsonable`'s rules, so a
serializer that runs only in JSON mode would silently stop applying: such a return type is refused when the app
starts, naming the action and the class."""

import json
import logging
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import Enum, IntEnum
from pathlib import Path
from typing import Annotated, Any, Literal, TypedDict
from uuid import UUID

import pytest
from pydantic import BaseModel, ConfigDict, Field, PlainSerializer, SerializeAsAny, TypeAdapter, WrapSerializer, field_serializer

from bast import Bast
from bast.actions import spec_for
from bast.database import engine as bast_db
from bast.errors import ConfigurationError
from bast.serialization import JsonRenderer, ResultMismatch, encode, json_values, renderer_for, renderer_of, to_jsonable
from bast.testing import TestClient
from bast.testing.database import create_tables, drop_tables, test_database_url
from tests.test_graphql_outputs import action
from tests.test_typed_outputs import a_record, store  # noqa: F401  # pyright: ignore[reportUnusedImport]  (store: a fixture)

MODULE = "tests.apps.typed_datetimes"
Z = "2026-01-02T03:04:05Z"
STAMPS = {
    "naive": Z, "aware": Z, "precise": "2026-01-02T03:04:05.000123Z", "offset": "2026-01-02T03:04:05+01:00",
    "day": "2026-01-02", "price": "2.50", "meta": {"at": Z, "nested": [Z, {"day": "2026-01-02"}]},
}
DATACLASS = {"naive": Z, "aware": Z, "maybe": Z, "many": [Z, Z]}
EXPECTED: dict[str, Any] = {
    "typed_dict_times": STAMPS,
    "dataclass_times": DATACLASS,
    "nested_model_times": {
        "inner": {"naive": Z, "aware": Z}, "many": [{"naive": Z, "aware": Z}] * 2, "keys": STAMPS, "plain": DATACLASS,
    },
}
DOORS = ("rest", "graphql", "tool", "websocket", "internal")


@pytest.fixture
async def client(tmp_path: Path, settings: Any, fresh_process: None) -> AsyncIterator[TestClient]:
    sys.modules.pop(MODULE, None)
    app = Bast(
        modules=[MODULE], features=("database", "mcp", "realtime"),
        settings=settings.model_copy(update={"database_url": test_database_url(tmp_path)}),
    )
    engine = app.database.engine
    try:
        await create_tables(engine)
        async with TestClient(app) as test_client:
            yield test_client
    finally:
        try:
            await drop_tables(engine)
        finally:
            await engine.dispose()
            bast_db.reset()


@pytest.mark.parametrize("name", sorted(EXPECTED))
@pytest.mark.parametrize("via", DOORS)
async def test_a_naive_datetime_is_sent_as_utc_on_every_door(client: TestClient, via: Any, name: str) -> None:
    result = await client.call(name, {}, via=via)
    assert result.error is None, (via, result.message)
    assert result.data == EXPECTED[name], via


async def test_graphql_spells_a_datetime_as_rest_does(client: TestClient) -> None:
    """The `DateTime` leaves themselves, not only the mapped-back data: the scalar says UTC is `Z`."""
    body = await client.graphql("{ nestedModelTimes { inner { naive aware } keys { naive precise offset day meta } } }")
    assert body == {"data": {"nestedModelTimes": {
        "inner": {"naive": Z, "aware": Z},
        "keys": {"naive": Z, "precise": STAMPS["precise"], "offset": STAMPS["offset"], "day": "2026-01-02", "meta": STAMPS["meta"]},
    }}}, body


def test_a_typed_result_spells_a_datetime_as_a_plain_one() -> None:
    from tests.apps.typed_datetimes import NAIVE, OuterStamps, Stamps, stamps

    assert renderer_for(Stamps)(stamps()) == renderer_for(dict[str, Any])(stamps())
    plain = to_jsonable({"at": NAIVE})
    render = renderer_for(OuterStamps)
    assert isinstance(render, JsonRenderer)
    typed = to_jsonable(render.values(
        OuterStamps.model_validate({"inner": {"naive": NAIVE, "aware": NAIVE}, "many": [], "keys": stamps(),
                                    "plain": {"naive": NAIVE, "aware": NAIVE, "maybe": None, "many": []}})
    ))
    assert typed["inner"]["naive"] == plain["at"] == Z


# --- serializers that run only in JSON mode are refused at start ---------------------------------------


class FieldJsonOnly(BaseModel):
    at: datetime

    @field_serializer("at", when_used="json")
    def _at(self, value: datetime) -> str:
        return "custom"


class FieldJsonUnlessNone(BaseModel):
    at: datetime | None

    @field_serializer("at", when_used="json-unless-none")
    def _at(self, value: datetime) -> str:
        return "custom"


class PlainJsonOnly(TypedDict):
    code: Annotated[str, PlainSerializer(lambda value: value.upper(), when_used="json")]


@dataclass
class WrapJsonOnly:
    code: Annotated[str, WrapSerializer(lambda value, handler: handler(value), when_used="json-unless-none")]


class TimedeltaAsFloat(BaseModel):
    model_config = ConfigDict(ser_json_timedelta="float")
    took: timedelta


class BytesAsBase64(BaseModel):
    model_config = ConfigDict(ser_json_bytes="base64")
    blob: bytes


class InfNanAsConstants(BaseModel):
    model_config = ConfigDict(ser_json_inf_nan="constants")
    ratio: float


class HoldsJsonOnly(BaseModel):
    """The refused class sits deep inside the declared type."""

    items: list[dict[str, FieldJsonOnly | None]]


REFUSED: list[tuple[Any, str]] = [
    (FieldJsonOnly, "FieldJsonOnly"),
    (FieldJsonUnlessNone, "FieldJsonUnlessNone"),
    (PlainJsonOnly, "PlainJsonOnly"),
    (WrapJsonOnly, "WrapJsonOnly"),
    (TimedeltaAsFloat, "TimedeltaAsFloat"),
    (BytesAsBase64, "BytesAsBase64"),
    (InfNanAsConstants, "InfNanAsConstants"),
    (HoldsJsonOnly, "FieldJsonOnly"),
    (list[FieldJsonOnly] | None, "FieldJsonOnly"),
]


@pytest.mark.parametrize(("returns", "cls"), REFUSED, ids=[cls for _, cls in REFUSED])
def test_a_serializer_that_runs_only_in_json_mode_is_refused_naming_the_action_and_the_class(returns: Any, cls: str) -> None:
    spec = spec_for(action("ShowJsonOnly", returns))
    with pytest.raises(ConfigurationError, match=rf"ShowJsonOnly \(show_json_only\).*{cls}") as raised:
        renderer_of(spec)
    assert "JSON mode" in str(raised.value)


def test_a_serializer_that_always_runs_applies() -> None:
    class Always(BaseModel):
        at: datetime
        code: Annotated[str, PlainSerializer(lambda value: value.upper())]

        @field_serializer("at")
        def _at(self, value: datetime) -> str:
            return "always"

    body = renderer_for(Always)(Always(at=datetime(2026, 1, 2, tzinfo=UTC), code="ab"))
    assert body == b'{"at":"always","code":"AB"}'


def test_the_record_hook_is_not_a_json_only_serializer(store: Any) -> None:
    """A Bast model inside a result dumps through its output model in JSON mode only: that one is Bast's own, and
    a held record is written through its output model, never a hidden field."""

    class HoldsRecord(BaseModel):
        record: store  # pyright: ignore[reportInvalidTypeForm]
        at: datetime

    body = renderer_for(HoldsRecord)(HoldsRecord(record=a_record(store), at=datetime(2026, 1, 2, 3, 4, 5)))
    assert b'"at":"2026-01-02T03:04:05Z"' in body and b"secret" not in body


# --- the conversion writes what Pydantic's JSON mode writes, a naive datetime aside -------------------


class Colour(str, Enum):
    RED = "red"


class Level(IntEnum):
    HIGH = 3


class Spelled(BaseModel):
    at: datetime
    day: date
    price: Decimal
    count: int
    ratio: float
    flag: bool
    tags: set[str]
    pair: tuple[int, ...]
    by_day: dict[str, date]
    keyed: dict[int, Decimal]
    either: int | str
    choice: Literal["a", 1]
    colour: Colour
    level: Level
    ident: UUID
    took: timedelta
    blob: bytes
    meta: dict[str, Any]
    maybe: Decimal | None = None
    shout: Annotated[str, PlainSerializer(lambda value: value.upper())] = "x"


class Loose(BaseModel):
    model_config = ConfigDict(extra="allow")
    at: datetime


class Aliased(BaseModel):
    model_config = ConfigDict(serialize_by_alias=True)
    at: datetime = Field(serialization_alias="when")
    n: int = Field(alias="count")


class Base(BaseModel):
    at: datetime


class Sub(Base):
    extra_at: datetime


class Wrapper(BaseModel):
    base: SerializeAsAny[Base]
    plain: Base
    loose: Loose
    aliased: Aliased
    tree: "Wrapper | None" = None


AT = datetime(2026, 1, 2, 3, 4, 5, 6, tzinfo=UTC)


def spelled(**changes: Any) -> Spelled:
    values: dict[str, Any] = {
        "at": AT, "day": date(2026, 1, 2), "price": Decimal("1.50"), "count": 3, "ratio": 2.5, "flag": True,
        "tags": {"a"}, "pair": (1, 2), "by_day": {"x": date(2026, 1, 3)}, "keyed": {1: Decimal("2")}, "either": "s",
        "choice": 1, "colour": Colour.RED, "level": Level.HIGH, "ident": UUID(int=5), "took": timedelta(seconds=90),
        "blob": b"bytes", "meta": {"at": AT, "n": [AT, Decimal("3")], "deep": {"set": {1}}},
    } | changes
    return Spelled.model_construct(**values)


SPELLED: list[tuple[Any, Any]] = [
    (Spelled, spelled()),
    (Spelled, spelled(count=True, ratio=2)),  # a bool at an int is a number, an int at a float a float
    (Spelled, spelled(count=False, ratio=True)),  # and a bool at a float a float (Vera I9)
    (dict[str, list[float]], {"xs": [1, True, 2.5, False]}),
    (list[Spelled], [spelled(), spelled(maybe=Decimal("9"))]),
    (Wrapper, Wrapper(
        base=Sub(at=AT, extra_at=AT), plain=Sub(at=AT, extra_at=AT), loose=Loose(at=AT, more=AT),  # pyright: ignore[reportCallIssue]
        aliased=Aliased(at=AT, count=2), tree=Wrapper(base=Base(at=AT), plain=Base(at=AT), loose=Loose(at=AT), aliased=Aliased(at=AT, count=1)),
    )),
    (dict[str, list[Spelled]] | None, {"k": [spelled()]}),
    (tuple[Base, ...], (Base(at=AT),)),
]


@pytest.mark.parametrize(("declared", "value"), SPELLED, ids=range(len(SPELLED)))
def test_the_conversion_writes_what_json_mode_writes(declared: Any, value: Any) -> None:
    """Aware datetimes only: everything else is spelled as Pydantic's JSON mode spells it, by the compiled
    conversion and by `json_values`, its rules in full."""
    render = JsonRenderer(declared)
    assert render(value) == TypeAdapter(declared).dump_json(value)  # bytes: `true` is not `1.0`, though `True == 1.0`
    expected = json.loads(TypeAdapter(declared).dump_json(value))
    generic = json.loads(encode(json_values(TypeAdapter(declared).dump_python(value))))
    if declared is Spelled and value is SPELLED[0][1] or declared is not Spelled and declared != dict[str, list[float]]:
        # `json_values` alone does not know the declared type: it keeps a bool a bool
        assert generic == expected


def test_the_compiled_conversion_is_generated_per_class() -> None:
    render = JsonRenderer(Wrapper)
    assert render.convert is not None and render.convert.__code__.co_filename == "<bast.serialization converter>"
    assert JsonRenderer(InnerOnlyText).convert is None  # nothing to convert: the dump is sent as it is


class InnerOnlyText(BaseModel):
    name: str
    tags: list[str]
    flag: bool | None


def test_many_datetimes_are_written_as_one_is() -> None:
    """The converter writes a result's datetimes together (`_datetimes`), by `_datetime`'s rules, in order."""
    from datetime import timezone
    from zoneinfo import ZoneInfo

    from bast.serialization import _datetime, _datetimes  # pyright: ignore[reportPrivateUsage]

    values = [
        datetime(2026, 1, 2, 3, 4, 5), datetime(2026, 1, 2, 3, 4, 5, 6, tzinfo=UTC),
        datetime(2026, 1, 2, tzinfo=timezone(timedelta(hours=2))), datetime(1, 1, 1), datetime.max,
        datetime(2026, 6, 1, 12, tzinfo=ZoneInfo("UTC")), datetime(2026, 6, 1, 12, tzinfo=ZoneInfo("Europe/Paris")),
        datetime(2026, 1, 2, tzinfo=timezone(timedelta(seconds=30))), datetime(999, 12, 31, 23, 59, 59, 999999),
    ]
    assert _datetimes(values) == [_datetime(value) for value in values]
    assert _datetimes(values)[:2] == ["2026-01-02T03:04:05Z", "2026-01-02T03:04:05.000006Z"]
    assert _datetimes([]) == []


class Timeline(TypedDict):
    stamps: list[datetime]
    by_name: dict[str, datetime | None]
    pairs: tuple[datetime, ...]


def test_datetimes_in_containers_are_written_by_the_same_rules() -> None:
    naive = datetime(2026, 1, 2, 3, 4, 5)
    render = JsonRenderer(Timeline)
    body = json.loads(render(Timeline(stamps=[naive, AT], by_name={"a": naive, "b": None}, pairs=(naive,))))
    assert body == {
        "stamps": ["2026-01-02T03:04:05Z", "2026-01-02T03:04:05.000006Z"],
        "by_name": {"a": "2026-01-02T03:04:05Z", "b": None},
        "pairs": ["2026-01-02T03:04:05Z"],
    }


# --- integers beyond 64 bits (Cody L1, round 3) -------------------------------------------------------------


@pytest.mark.parametrize("via", ("rest", "tool", "internal"))
async def test_an_int_beyond_64_bits_is_sent_on_every_door(client: TestClient, via: Any) -> None:
    from tests.apps.typed_datetimes import BIG

    result = await client.call("big_numbers_result", {}, via=via)
    assert result.error is None, (via, result.message)
    assert result.data == {"big": BIG, "negative": -BIG, "many": [1, BIG], "anything": {"n": BIG}}, via


async def test_an_int_beyond_64_bits_is_exact_on_the_websocket_wire(client: TestClient) -> None:
    """The bytes the WebSocket sends (the test socket's `receive_json` decodes through a float beyond 64 bits)."""
    from tests.apps.typed_datetimes import BIG

    async with client.websocket() as socket:
        await socket.send_json({"type": "call", "id": "big", "action": "big_numbers_result", "input": {}})
        raw = await socket.receive()
        while '"id":"big"' not in str(raw):
            raw = await socket.receive()
    text = raw.decode() if isinstance(raw, bytes) else raw
    assert '"type":"result"' in text
    assert f'"big":{BIG},"negative":-{BIG},"many":[1,{BIG}],"anything":{{"n":{BIG}}}' in text


async def test_an_int_beyond_64_bits_is_exact_in_mcp_structured_content(client: TestClient) -> None:
    """`structuredContent` is the same JSON as the text item, an int beyond 64 bits exact (Quinn L1, round 4)."""
    from bast.mcp import PATH
    from bast.testing.doors import MCP_HEADERS
    from tests.apps.typed_datetimes import BIG

    payload: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "big_numbers_result", "arguments": {}}}
    response = await client.rest.post(PATH, json=payload, headers=MCP_HEADERS)
    assert response.status_code == 200, response.text
    result = json.loads(response.text)["result"]
    assert result["structuredContent"] == {"big": BIG, "negative": -BIG, "many": [1, BIG], "anything": {"n": BIG}}
    assert result["structuredContent"] == json.loads(result["content"][0]["text"])


def test_an_int_beyond_64_bits_is_written_as_json_mode_writes_it() -> None:
    from tests.apps.typed_datetimes import BIG, BigNumbers

    value: BigNumbers = {"big": BIG, "negative": -BIG, "many": [1, BIG], "anything": {"n": BIG, "at": datetime(2026, 1, 2)}}
    assert JsonRenderer(BigNumbers)(value) == (
        b'{"big":1180591620717411303425,"negative":-1180591620717411303425,"many":[1,1180591620717411303425],'
        b'"anything":{"n":1180591620717411303425,"at":"2026-01-02T00:00:00Z"}}'
    )
    assert encode({"n": [BIG, 2**64 - 1, -(2**63)]}) == b'{"n":[1180591620717411303425,18446744073709551615,-9223372036854775808]}'
    with pytest.raises(TypeError):
        encode({"n": object()})  # anything else JSON cannot hold is still refused


# --- bytes that are not UTF-8 (Cody L1, round 5) ------------------------------------------------------------


@pytest.mark.parametrize("via", ("rest", "graphql", "tool", "websocket"))
async def test_bytes_that_are_not_utf8_are_an_internal_error_naming_no_byte(
    client: TestClient, via: Any, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG):
        result = await client.call("bad_blob_result", {}, via=via)
    assert result.failed_with("internal_error"), (via, result)
    assert "xff" not in str(result.raw.text if result.raw is not None else result.message), via
    logged = caplog.text + "".join(str(record.exc_info[1]) for record in caplog.records if record.exc_info)
    assert "expected bytes (UTF-8), got bytes at data" in logged, via  # (the shape check finds it, before the commit)
    for leak in ("0xff", "\\xff", "\xff", "0xfe"):
        assert leak not in logged, (via, leak)


def test_bytes_that_are_not_utf8_are_a_mismatch_holding_no_value() -> None:
    from tests.apps.typed_datetimes import Blob

    render = JsonRenderer(Blob)
    for attempt in (render, render.values, render.verify):  # (`verify`: the check before GraphQL's commit)
        with pytest.raises(ResultMismatch, match=r"Blob: expected bytes \(UTF-8\), got bytes at data") as raised:
            attempt(Blob(data=b"\xff"))
        assert raised.value.__cause__ is None and raised.value.__suppress_context__
        assert "xff" not in str(raised.value)


async def test_bytes_that_are_not_utf8_from_code_are_a_mismatch(client: TestClient) -> None:
    with pytest.raises(ResultMismatch) as raised:
        await client.call("bad_blob_result", {}, via="internal")
    assert "xff" not in str(raised.value) and raised.value.__cause__ is None
