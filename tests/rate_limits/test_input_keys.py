"""The text a limit keyed on an input counts by (`limiter._encode`): a record gives its model's name and id, never its
own text, and every other value keeps the key it had, so counters already stored still count (17tnw2bwxmu)."""

import datetime
import enum
import uuid
from decimal import Decimal
from typing import Any, cast

import pytest

from bast.auth.models import User
from bast.rate_limits.limiter import _encode  # pyright: ignore[reportPrivateUsage]


class Colour(enum.Enum):
    RED = "red"


LOOP: list[Any] = []
LOOP.append(LOOP)

UNCHANGED: list[tuple[object, str]] = [  # printed by the code before the change
    (["Ab", " c"], '["Ab"," c"]'),
    (7, "7"),
    (1.5, "1.5"),
    (True, "true"),
    ({"b": 1, "a": [None]}, '{"a":[null],"b":1}'),
    ({"a": [None], "b": 1}, '{"a":[null],"b":1}'),
    (2**70, "1180591620717411303424"),
    (Decimal("12.50"), '"12.50"'),
    (datetime.date(2026, 1, 2), '"2026-01-02"'),
    (datetime.datetime(2026, 1, 2, 3, 4, tzinfo=datetime.UTC), '"2026-01-02T03:04:00+00:00"'),
    (uuid.UUID(int=5), '"00000000-0000-0000-0000-000000000005"'),
    (Colour.RED, '"red"'),
    ([None], "[null]"),
    ({1: 2}, '{"1":2}'),
    ({(1, 2): "x"}, "repr:{(1, 2): 'x'}"),
    (b"ab", '"b\'ab\'"'),
    ({3}, '"{3}"'),
    (LOOP, "repr:[[...]]"),
    (datetime.timedelta(seconds=5), '"0:00:05"'),
]


@pytest.mark.parametrize(("value", "key"), UNCHANGED, ids=[key for _, key in UNCHANGED])
def test_every_other_value_keeps_its_key(value: object, key: str) -> None:
    assert _encode(value) == key


@pytest.fixture
def record(monkeypatch: pytest.MonkeyPatch) -> User:
    def printed(self: object) -> str:
        raise AssertionError("the record was printed")

    monkeypatch.setattr(User, "__str__", printed, raising=False)
    monkeypatch.setattr(User, "__repr__", printed, raising=False)
    return User(email="ada@example.com")


def test_a_record_counts_by_its_models_name_and_id(record: User) -> None:
    cast(Any, record).id = 5
    assert _encode(record) == '"User:5"'
    assert _encode([record, 1]) == '["User:5",1]'
    assert _encode({"who": record, "big": 2**70}) == '{"big": 1180591620717411303424, "who": "User:5"}'


def test_every_unsaved_record_of_a_model_counts_as_one(record: User) -> None:
    """It has no id yet, so nothing stable tells two of them apart."""
    assert _encode(record) == _encode(User(email="bob@example.com")) == '"User:None"'
