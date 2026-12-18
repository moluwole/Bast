"""`bast.types`: `BigInt` (a 64-bit integer carried as a string in JSON), and the `Int32` and `AsString` markers."""

from typing import Annotated, Any

import pytest
from pydantic import TypeAdapter, ValidationError

from bast.errors import ConfigurationError
from bast.types import AsString, BigInt, Int32, api_marker, parse_bigint

BIGINT = TypeAdapter(BigInt)


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        (2**63 - 1, 2**63 - 1),
        (-(2**63), -(2**63)),
        ("9223372036854775807", 2**63 - 1),
        ("-9223372036854775808", -(2**63)),
        ("0", 0),
    ],
)
def test_bigint_accepts_int_and_digit_strings(given: object, expected: int) -> None:
    result = BIGINT.validate_python(given)
    assert result == expected
    assert type(result) is int


@pytest.mark.parametrize(
    "given",
    [
        True,
        1.0,
        "1.5",
        "1e3",
        " 1",
        "+1",
        "1_000",
        "",
        2**63,
        "-9223372036854775809",
        None,
    ],
)
def test_bigint_refuses(given: object) -> None:
    with pytest.raises(ValidationError) as caught:
        BIGINT.validate_python(given)
    text = str(caught.value)
    if isinstance(given, str) and given:
        assert given not in text
    if isinstance(given, int) and not isinstance(given, bool):
        assert str(given) not in text


def test_bigint_dumps_string_in_json_mode() -> None:
    assert BIGINT.dump_python(2**63 - 1, mode="json") == "9223372036854775807"
    value = BIGINT.dump_python(2**63 - 1)
    assert value == 2**63 - 1
    assert type(value) is int


def test_bigint_json_schema() -> None:
    expected = {"type": "string", "format": "int64", "pattern": r"^-?[0-9]+$"}
    assert BIGINT.json_schema(mode="validation") == expected
    assert BIGINT.json_schema(mode="serialization") == expected


def test_api_marker() -> None:
    marker = api_marker(BigInt)
    assert marker is not None
    assert marker.kind == "bigint"
    int32 = api_marker(Annotated[int, Int32])
    assert int32 is not None
    assert int32.kind == "int32"
    as_string = api_marker(Annotated[int, AsString])
    assert as_string is not None
    assert as_string.kind == "string"
    assert api_marker(int) is None
    with pytest.raises(ConfigurationError):
        api_marker(Annotated[int, Int32, AsString])


def test_bigint_from_an_int_subclass_is_a_plain_int() -> None:
    import enum

    class Level(enum.IntEnum):
        HIGH = 5

    result = BIGINT.validate_python(Level.HIGH)
    assert result == 5
    assert type(result) is int


def test_bigint_validates_json_string_and_number() -> None:
    assert BIGINT.validate_json('"9223372036854775807"') == 2**63 - 1
    assert BIGINT.validate_json("9223372036854775807") == 2**63 - 1


def test_bigint_dumps_json_as_a_string() -> None:
    assert BIGINT.dump_json(2**63 - 1) == b'"9223372036854775807"'


def test_a_long_string_of_digits_is_refused_before_it_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Past 20 digits no string fits 64 bits: it is refused on its length, never handed to `int()` (whose cost
    grows with the square of the length when `sys.set_int_max_str_digits(0)` lifts Python's own limit)."""
    import sys

    from bast import types

    read: list[str] = []

    class Spy(int):
        def __new__(cls, value: Any = 0) -> "Spy":
            read.append(value)
            return super().__new__(cls, value)

    monkeypatch.setattr(types, "int", Spy, raising=False)
    previous = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(0)
    try:
        for text in ("9" * 10_000, "-" + "9" * 10_000, "1" + "0" * 20, "-" + "0" * 3 + "9" * 21):
            with pytest.raises(ValueError, match="^A BigInt fits 64 bits, as a signed integer$"):
                parse_bigint(text)
    finally:
        sys.set_int_max_str_digits(previous)
    assert read == []
    assert parse_bigint("0" * 19 + "1") == 1  # 20 digits: read
    assert parse_bigint("0" * 21 + "1") == 1  # leading zeros are not counted
    assert parse_bigint("-" + "0" * 5000 + "9223372036854775808") == -(2**63)
    assert parse_bigint("0" * 5000) == 0
    assert parse_bigint("-9223372036854775808") == -(2**63)
