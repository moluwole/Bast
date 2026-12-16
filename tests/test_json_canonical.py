"""The canonical JSON spellings that name stored state, pinned across the JSON library switch (ticket 17tnw2bu3tw):
a cached action's input digest, a rate-limit counter's input value and a GraphQL subscription's share key.

A changed spelling would not show to a client, but it would orphan every cached result and reset every
rate-limit counter when an app upgrades. The expected strings are what orjson 3.13 wrote."""

import enum
import uuid
from datetime import UTC, date, datetime, time, timedelta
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
