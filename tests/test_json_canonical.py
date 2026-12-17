"""The canonical JSON spellings that name stored state, pinned across the JSON library switch (ticket 17tnw2bu3tw):
a cached action's input digest, a rate-limit counter's input value and a GraphQL subscription's share key.

A changed spelling would not show to a client, but it would orphan every cached result and reset every
rate-limit counter when an app upgrades. The expected strings are what orjson 3.13 wrote."""

import enum
import uuid
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from pydantic import BaseModel, HttpUrl, SecretBytes, SecretStr

from bast._graphql_subscriptions import document_key
from bast.cache.actions import input_digest_source
from bast.rate_limits.limiter import _encode  # pyright: ignore[reportPrivateUsage]


class Colour(enum.Enum):
    RED = "r"


class Inner(BaseModel):
    z: int = 1
    a: str = "é"


class Everything(BaseModel):
    name: str
    secret: SecretStr
    blob: SecretBytes
    raw: bytes
    price: Decimal
    at: datetime
    naive: datetime
    day: date
    t: time
    u: uuid.UUID
    c: Colour
    tags: set[str]
    nested: Inner
    extra: dict[str, Any]
    url: HttpUrl
    dur: timedelta
    f: float


def test_a_cached_actions_input_digest_is_spelled_as_before() -> None:
    validated = Everything(
        name="x",
        secret=SecretStr("s3"),
        blob=SecretBytes(b"\x01"),
        raw=b"\x02",
        price=Decimal("1.10"),
        at=datetime(2024, 1, 2, tzinfo=UTC),
        naive=datetime(2024, 1, 2, 3, 4, 5, 6),
        day=date(2024, 1, 2),
        t=time(1, 2, 3),
        u=uuid.UUID(int=5),
        c=Colour.RED,
        tags={"b", "a"},
        nested=Inner(),
        extra={"z": [{"y": 1, "b": None}], "a": 1.5},
        url=HttpUrl("https://e.com/x"),
        dur=timedelta(seconds=90),
        f=float("nan"),
    )
    assert input_digest_source(validated) == (
        '{"at":"2024-01-02T00:00:00+00:00","blob":{"secret_bytes":"01"},"c":"r","day":"2024-01-02",'
        '"dur":{"text":"0:01:30","type":"datetime.timedelta"},"extra":{"a":1.5,"z":[{"b":null,"y":1}]},"f":null,'
        '"naive":"2024-01-02T03:04:05.000006","name":"x","nested":{"a":"é","z":1},"price":"1.10","raw":"02",'
        '"secret":{"secret":"s3"},"t":"01:02:03","tags":["226122","226222"],"u":"00000000-0000-0000-0000-000000000005",'
        '"url":{"text":"https://e.com/x","type":"pydantic.networks.HttpUrl"}}'
    )


def test_two_secrets_never_share_a_digest() -> None:
    class Login(BaseModel):
        password: SecretStr

    assert input_digest_source(Login(password=SecretStr("a"))) != input_digest_source(Login(password=SecretStr("b")))


@pytest.mark.parametrize(
    ("value", "spelled"),
    [
        ({"b": 1, "a": {"d": 2, "c": 3}}, '{"a":{"c":3,"d":2},"b":1}'),
        ([3, 1], "[3,1]"),
        ({1: "a", 2: "b"}, '{"1":"a","2":"b"}'),
        ({1: "a", "b": 2}, '{"1":"a","b":2}'),
        ({"x": datetime(2024, 1, 2, tzinfo=UTC)}, '{"x":"2024-01-02T00:00:00+00:00"}'),
        ({"x": Decimal("1.5")}, '{"x":"1.5"}'),
        ({"u": uuid.UUID(int=3)}, '{"u":"00000000-0000-0000-0000-000000000003"}'),
        ({"d": date(2024, 1, 1)}, '{"d":"2024-01-01"}'),
        ({"e": Colour.RED}, '{"e":"r"}'),
        ({"s": {1, 2}}, '{"s":"{1, 2}"}'),
        ((1, 2), "[1,2]"),
        (1.0, "1.0"),
        (True, "true"),
        (None, "null"),
        (2**70, "1180591620717411303424"),
    ],
)
def test_a_rate_limit_input_value_is_spelled_as_before(value: object, spelled: str) -> None:
    assert _encode(value) == spelled


def test_a_subscriptions_share_key_spells_its_variables_as_before() -> None:
    assert document_key("q", {"b": 1, "a": [{"d": 1, "c": 2}]}, "Op") == ("q", b'{"a":[{"c":2,"d":1}],"b":1}', "Op")
    assert document_key("q", None, None) == ("q", b"{}", None)


def test_a_dataclass_is_written_without_its_underscore_fields() -> None:
    import dataclasses

    @dataclasses.dataclass
    class Point:
        x: int
        _cache: int = 0

    assert _encode({"p": Point(1, 2)}) == '{"p":{"x":1}}'


def test_a_report_label_with_a_lone_surrogate_is_spelled() -> None:
    from bast.reports.shape import _spell  # pyright: ignore[reportPrivateUsage]

    assert _spell("\ud800") != _spell("\ud801")


def test_a_dataclass_is_written_with_its_init_fields_only() -> None:
    import dataclasses

    @dataclasses.dataclass
    class Base:
        a: int = 1
        b: int = dataclasses.field(default=2, init=False)

    @dataclasses.dataclass
    class Child(Base):
        d: int = 4

    assert _encode([Base(), Child()]) == '[{"a":1},{"a":1,"d":4}]'


def test_a_plain_subclass_of_a_dataclass_is_written_by_the_default() -> None:
    import dataclasses

    from bast import _json

    @dataclasses.dataclass
    class Base:
        a: int = 1

    class Plain(Base):
        pass

    assert _json.canonical([Base(), Plain()], lambda value: "default") == [{"a": 1}, "default"]


def test_float_and_tuple_subclasses_are_written_by_the_default() -> None:
    class Ratio(float):
        pass

    class Pair(tuple[int, int]):
        pass

    assert _encode({"r": Ratio(1.5), "p": Pair((1, 2)), "f": 1.5, "t": (1, 2)}) == (
        '{"f":1.5,"p":"(1, 2)","r":"1.5","t":[1,2]}'
    )


@pytest.mark.parametrize(
    ("seconds", "offset"),
    [
        (29, "+00:00"),
        (30, "+00:01"),
        (90, "+00:02"),
        (3599, "+00:60"),
        (5445, "+01:31"),
        (-1, "-00:00"),
        (-90, "-00:02"),
        (0.5, "+00:00"),  # an offset's fraction of a second is dropped downwards, as orjson dropped it
        (-0.5, "-00:00"),
        (-29.5, "-00:01"),
        (89.75, "+00:01"),
        (59.999999, "+00:01"),
        (-59.000001, "-00:01"),
    ],
)
def test_a_sub_minute_offset_is_spelled_as_before(seconds: float, offset: str) -> None:
    from datetime import timezone

    at = datetime(2024, 1, 1, 1, 2, 3, 4, tzinfo=timezone(timedelta(seconds=seconds)))
    assert _encode({"at": at}) == f'{{"at":"2024-01-01T01:02:03.000004{offset}"}}'


def test_a_digest_refuses_a_key_that_is_not_a_string() -> None:
    from bast import _json

    with pytest.raises(TypeError):
        _json.canonical({1: "a"}, str)


def test_the_limiter_writes_keys_that_would_repeat_another_way() -> None:
    """`1` and `"1"` would both be written `"1"`: the canonical form refuses them, and the value is still
    counted (the standard library's spelling), never a server error."""
    from bast import _json

    with pytest.raises(TypeError):
        _json.canonical({1: "a", "1": "b"}, str, non_str_keys=True)
    assert _encode({1: "a", "1": "b"}) != _encode({1: "b", "1": "a"})


def test_the_canonical_form_refuses_what_orjson_refused() -> None:
    from bast import _json

    for value in (2**64, -(2**63) - 1, time(1, tzinfo=UTC)):
        with pytest.raises(_json.JSONEncodeError):
            _json.canonical({"v": value}, str)
    assert _json.canonical([2**64 - 1, -(2**63), time(1)], str) == [2**64 - 1, -(2**63), "01:00:00"]


def test_a_value_nested_past_pythons_recursion_is_refused_not_crashed() -> None:
    from bast import _json

    deep: Any = 1
    for _ in range(5000):
        deep = [deep]
    with pytest.raises(_json.JSONEncodeError):
        _json.canonical(deep, str)
    with pytest.raises(_json.JSONEncodeError):
        _json.dumps(deep, sort_keys=True)
    with pytest.raises(_json.JSONEncodeError):
        _json.dumps(deep)


class _Number(enum.Enum):
    THREE = 3


class _Text(enum.Enum):
    X = "x"


@pytest.mark.parametrize(
    ("key", "text"),
    [
        (_Number.THREE, "3"),
        (_Text.X, "x"),
        (None, "null"),
        (True, "true"),
        (False, "false"),
        (0, "0"),
        (-5, "-5"),
        (2**63, "9223372036854775808"),
        (1.5, "1.5"),
        (0.1, "0.1"),
        (-0.0, "-0.0"),
        (1e20, "1e+20"),
        (1e-7, "1e-7"),
        (3.0, "3.0"),
        (float("nan"), "null"),
        (float("inf"), "null"),
        (date(2026, 1, 2), "2026-01-02"),
        (time(1, 2, 3, 4), "01:02:03.000004"),
        (datetime(2026, 1, 2, 3, 4, 5, 6), "2026-01-02T03:04:05.000006"),
        (datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=-5))), "2026-01-02T03:04:05-05:00"),
        (uuid.UUID(int=7), "00000000-0000-0000-0000-000000000007"),
    ],
)
def test_a_key_that_is_not_a_string_is_spelled_as_orjson_spelled_it(key: Any, text: str) -> None:
    """As orjson 3.13 wrote each with `OPT_NON_STR_KEYS` (read off orjson itself, review round 3)."""
    from bast import _json

    assert _json.canonical({key: 1}, str, non_str_keys=True) == {text: 1}
