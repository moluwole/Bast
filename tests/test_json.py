"""`bast._json`: the one JSON codec every Bast module goes through (`loads`, `dumps`).

The expected bytes and values below are what orjson 3.13 gave before the switch (ticket 17tnw2bu3tw): what
clients see must not change with the library underneath.
"""

import enum
import uuid
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest

from bast import _json
from bast.serialization import dumps as serialization_dumps


def nested_list(depth: int) -> list[Any]:
    root: list[Any] = []
    inner = root
    for _ in range(depth - 1):
        child: list[Any] = []
        inner.append(child)
        inner = child
    return root


# --- loads: what parses, and to what ---------------------------------------------------------------


READS: list[tuple[bytes, Any]] = [
    (b'{"a":1,"b":[true,false,null],"c":"x"}', {"a": 1, "b": [True, False, None], "c": "x"}),
    (b'{"a":1,"a":2}', {"a": 2}),  # a repeated key: the last one wins
    ('{"é":"ü 😀"}'.encode(), {"é": "ü 😀"}),
    (b'"\\u00e9\\ud83d\\ude00\\u0000"', "é😀\x00"),
    (b'  {"a": 1}  \n', {"a": 1}),
    (b"1.0", 1.0),
    (b"-0", 0),
    (b"1E2", 100.0),
    (b"0.1", 0.1),
    (b"1e-400", 0.0),
    (b"123456789012345678901234567890.5", 1.2345678901234568e29),
    (b"18446744073709551615", 18446744073709551615),  # the largest unsigned 64-bit integer stays an int
    (b"-9223372036854775808", -9223372036854775808),  # the smallest signed one too
    (b'"12345678901234567890123"', "12345678901234567890123"),  # digits in a string are a string
]


@pytest.mark.parametrize(("text", "value"), READS)
def test_loads_reads_json_values(text: bytes, value: Any) -> None:
    assert _json.loads(text) == value
    assert type(_json.loads(text)) is type(value)


@pytest.mark.parametrize(
    ("text", "value"),
    [
        (b"18446744073709551616", 1.8446744073709552e19),
        (b"-9223372036854775809", -9.223372036854776e18),
        (b'{"a":[1,{"b":99999999999999999999999}]}', {"a": [1, {"b": 1e23}]}),
    ],
)
def test_loads_reads_an_integer_past_64_bits_as_a_float(text: bytes, value: Any) -> None:
    assert _json.loads(text) == value
    found = _json.loads(text)
    leaf = found if not isinstance(found, dict) else found["a"][1]["b"]  # pyright: ignore[reportUnknownVariableType]
    assert isinstance(leaf, float)


@pytest.mark.parametrize("kind", [bytes, bytearray, memoryview, str])
def test_loads_takes_bytes_and_text(kind: Any) -> None:
    text = '{"k":"é"}'
    data = text if kind is str else kind(text.encode())
    assert _json.loads(data) == {"k": "é"}


REFUSALS: list[bytes] = [
    b"",
    b" ",
    b"NaN",
    b"[Infinity]",
    b"[-Infinity]",
    b"1.5e400",
    b"-1.5e400",
    b"[" + b"1" * 400 + b".0]",
    b"9" * 5000,
    b"\xef\xbb\xbf{}",  # a UTF-8 byte order mark
    b"\xff",
    b'"\xff"',
    b'"\\ud800"',  # a lone surrogate, escaped
    b'"\x00"',  # a raw control character in a string
    b'"\\x"',
    b"[1,]",
    b'{"a":1,}',
    b"1 2",
    b"{'a': 1}",
    b'{"a"}',
]


@pytest.mark.parametrize("text", REFUSALS)
def test_loads_refuses_what_is_not_json(text: bytes) -> None:
    with pytest.raises(_json.JSONDecodeError):
        _json.loads(text)


def test_loads_refuses_text_with_a_lone_surrogate() -> None:
    with pytest.raises(_json.JSONDecodeError):
        _json.loads('"\ud800"')


def test_a_decode_error_is_a_value_error_that_quotes_nothing_of_the_text() -> None:
    with pytest.raises(ValueError) as caught:
        _json.loads(b'{"secret": NaN}')
    assert isinstance(caught.value, _json.JSONDecodeError)
    assert "secret" not in str(caught.value)
    assert caught.value.__cause__ is None


def test_loads_reads_200_levels() -> None:
    assert _json.loads(b"[" * 200 + b"]" * 200) == nested_list(200)


# --- dumps: the bytes clients see -----------------------------------------------------------------


class Colour(enum.Enum):
    RED = "red"


@pytest.mark.parametrize(
    ("value", "spelled"),
    [
        ({"b": 1, "a": [1, 2.5, "x", True, False, None]}, b'{"b":1,"a":[1,2.5,"x",true,false,null]}'),
        ({"é": "ü <>&'😀"}, '{"é":"ü <>&\'😀"}'.encode()),
        ("\x00\x1f\x7f\"\\\n", b'"\\u0000\\u001f\x7f\\"\\\\\\n"'),
        (float("nan"), b"null"),
        (float("inf"), b"null"),
        (float("-inf"), b"null"),
        (1e20, b"1e+20"),
        (1e16, b"1e+16"),
        (1e-7, b"1e-7"),
        (0.1, b"0.1"),
        (1.0, b"1.0"),
        (-0.0, b"-0.0"),
        (123456789.123, b"123456789.123"),
        (2**63, b"9223372036854775808"),
        (2**64 - 1, b"18446744073709551615"),
        (-(2**63), b"-9223372036854775808"),
        ((1, "a"), b'[1,"a"]'),
        (datetime(2024, 1, 2, 3, 4, 5, 6), b'"2024-01-02T03:04:05.000006"'),
        (date(2024, 1, 2), b'"2024-01-02"'),
        (uuid.UUID(int=1), b'"00000000-0000-0000-0000-000000000001"'),
        (Colour.RED, b'"red"'),
        ({}, b"{}"),
        ([], b"[]"),
    ],
)
def test_dumps_writes_compact_json(value: Any, spelled: bytes) -> None:
    assert _json.dumps(value) == spelled


def test_dumps_writes_254_levels() -> None:
    assert _json.dumps(nested_list(254)) == b"[" * 254 + b"]" * 254


@pytest.mark.parametrize("value", ["\ud800", {"k": object()}, nested_list(300)])
def test_dumps_raises_an_encode_error_a_type_error(value: Any) -> None:
    with pytest.raises(TypeError) as caught:
        _json.dumps(value)
    assert isinstance(caught.value, _json.JSONEncodeError)


def test_dumps_sorts_keys_at_every_level_when_asked() -> None:
    value = {"b": {"z": 1, "a": [{"y": 1, "x": 2}]}, "a": 1, "é": 2, "B": 3, "aa": 4}
    assert _json.dumps(value, sort_keys=True) == '{"B":3,"a":1,"aa":4,"b":{"a":[{"x":2,"y":1}],"z":1},"é":2}'.encode()
    assert _json.dumps(value) == '{"b":{"z":1,"a":[{"y":1,"x":2}]},"a":1,"é":2,"B":3,"aa":4}'.encode()


# --- what a response holds (serialization.dumps, on every door) -----------------------------------


def test_a_response_spells_decimals_datetimes_and_dates_as_before() -> None:
    value = {
        "price": Decimal("12.50"),
        "at_utc": datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC),
        "naive": datetime(2024, 1, 2, 3, 4, 5, 6),
        "offset": datetime(2024, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=1))),
        "day": date(2024, 1, 2),
        "name": "Café",
        "items": [1, 2.0, None],
    }
    assert serialization_dumps(value) == (
        '{"price":"12.50","at_utc":"2024-01-02T03:04:05Z","naive":"2024-01-02T03:04:05.000006Z",'
        '"offset":"2024-01-02T03:04:05+01:00","day":"2024-01-02","name":"Café","items":[1,2.0,null]}'
    ).encode()


# --- round 1 review: deep values read back, the 64-bit scan, text input ---------------------------


def nested_dict(depth: int) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for _ in range(depth - 1):
        value = {"a": value}
    return value


@pytest.mark.parametrize("value", [nested_list(202), nested_list(255), nested_dict(230), [nested_dict(250)]])
def test_what_dumps_writes_loads_reads_back(value: Any) -> None:
    """pydantic_core decodes about 200 levels and encodes 255: a cached value or a broker message nested between
    the two must still read back (the doors refuse such text before decoding it: REQUEST_MAX_JSON_DEPTH)."""
    assert _json.loads(_json.dumps(value)) == value


@pytest.mark.parametrize(
    "inner",
    [b"NaN", b"Infinity", b"1e400", b'"\\ud800"', b'"\xff"', b"1,", b'"\x01"'],
)
def test_a_deep_text_is_refused_as_a_shallow_one_is(inner: bytes) -> None:
    with pytest.raises(_json.JSONDecodeError):
        _json.loads(b"[" * 230 + inner + b"]" * 230)


def test_a_deep_text_reads_numbers_as_a_shallow_one_does() -> None:
    text = b"[" * 230 + b"18446744073709551616, 18446744073709551615, 1.5, true" + b"]" * 230
    found: Any = _json.loads(text)
    for _ in range(229):
        found = found[0]
    assert found == [1.8446744073709552e19, 18446744073709551615, 1.5, True]
    assert [type(v) for v in found] == [float, int, float, bool]


def test_a_text_deeper_than_dumps_writes_is_refused() -> None:
    with pytest.raises(_json.JSONDecodeError):
        _json.loads(b"[" * 300 + b"]" * 300)


def test_text_input_reads_an_integer_past_64_bits_as_a_float() -> None:
    assert _json.loads('{"a": [18446744073709551616]}') == {"a": [1.8446744073709552e19]}
    with pytest.raises(_json.JSONDecodeError):
        _json.loads("[1e400]")


@pytest.mark.parametrize(
    "text",
    [
        b'{"id": "12345678901234567890123", "card": "4111111111111111111"}',
        b'{"hash": "3e555f0e1234", "note": "x1E999"}',
        b'{"id": "5f0e1234-7e99-4e12-9e00-0e0000000000", "sha": "9e1234567890123456789e+999"}',
    ],
)
def test_digits_that_cannot_overflow_are_not_read_again(text: bytes, monkeypatch: pytest.MonkeyPatch) -> None:
    def reread(data: Any) -> Any:
        raise AssertionError("read again")

    monkeypatch.setattr(_json, "_reread", reread)
    _json.loads(text)


@pytest.mark.parametrize(
    "text",
    [
        b'{"rows": [{"id": 123456789012345678, "price": 1.25e10, "at": "2026-12-16T10:00:00+00:00"}]}',
        '{"rows": [{"id": 123456789012345678, "price": 1.25e10, "note": "\u00e9t\u00e9"}]}',
        bytearray(b'[1, 2, 3e-400, "1E99"]'),
    ],
)
def test_a_body_with_no_long_digit_run_is_never_scanned(text: bytes | str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The scan for numbers that may overflow costs ~10 ns a byte; a 1 MiB body would block the loop for ~10 ms.
    A body with no run of 19 digits and no 3-digit exponent cannot hold such a number, and is never scanned."""
    def scanned(*args: Any) -> bool:
        raise AssertionError("scanned")

    monkeypatch.setattr(_json, "_careful", scanned)
    _json.loads(text)


@pytest.mark.parametrize(
    ("text", "value"),
    [
        (b"18446744073709551616", 1.8446744073709552e19),
        (b" \n-18446744073709551616", -1.8446744073709552e19),
        (b"[ 18446744073709551616]", [1.8446744073709552e19]),
        (b'{"a" :\n\t18446744073709551616}', {"a": 1.8446744073709552e19}),
        (b"[1,-99999999999999999999]", [1, -1e20]),
        (b'{"a": 1234567890123456789.5}', {"a": 1.2345678901234568e18}),
        (b'[98765432109876543210, "98765432109876543210"]', [9.876543210987655e19, "98765432109876543210"]),
    ],
)
def test_an_integer_past_64_bits_is_read_as_a_float_wherever_it_sits(text: bytes, value: Any) -> None:
    found = _json.loads(text)
    assert found == value
    assert repr(found) == repr(value)  # a float, not an int equal to it


@pytest.mark.parametrize(
    "text",
    [
        b"[1.5E+400]",
        b"[1e+400]",
        b"[12e400]",
        b"[25.5E+400]",
        b"[-12e+400]",
        b"[1e0400]",
        b"1E400",
        b'{"x": 2.5e309}',
        b'{"x":\n -2.5e309}',
        b'{"x":\r1e400}',
        b"[\r\n\t 1E+400]",
        b"[1E-5, 1e+400]",
        b"[" + b"9" * 400 + b".0]",
        b"[" + b"9" * 400 + b"]",
    ],
)
def test_a_number_past_a_floats_range_is_refused_wherever_it_sits(text: bytes) -> None:
    with pytest.raises(_json.JSONDecodeError):
        _json.loads(text)
    with pytest.raises(_json.JSONDecodeError):
        _json.loads(text.decode())


@pytest.mark.parametrize(
    "text",
    [
        b'{"a": 1e400, "a": 1}',
        b'{"a": {"b": 1e999, "b": 0}}',
        b'[{"a": ' + b"9" * 309 + b', "a": 2}]',
    ],
)
def test_a_number_past_a_floats_range_is_refused_under_a_repeated_key(text: bytes) -> None:
    """orjson refused the text, though the last of a repeated key wins and the number is not in the value."""
    with pytest.raises(_json.JSONDecodeError):
        _json.loads(text)


def test_a_repeated_key_still_keeps_the_last_value_when_the_text_is_read_again() -> None:
    assert _json.loads(b'{"a": 18446744073709551616, "a": 1, "b": 18446744073709551617}') == {
        "a": 1,
        "b": 1.8446744073709552e19,
    }


def test_strings_are_not_cached_between_reads() -> None:
    """`cache_strings=False`: one request's strings are not kept and handed to the next."""
    first = _json.loads(b'{"key_of_a_request": "value_of_a_request"}')
    second = _json.loads(b'{"key_of_a_request": "value_of_a_request"}')
    assert next(iter(first)) is not next(iter(second))
    assert first["key_of_a_request"] is not second["key_of_a_request"]


@pytest.mark.parametrize(
    "text",
    [b"[" * 230 + b"1e400" + b"]" * 230, b"[" * 230 + b'"\\ud800"' + b"]" * 230, b'{"a": 1e400, "a": 1}'],
)
def test_a_refusal_read_again_keeps_no_error_that_holds_the_text(text: bytes) -> None:
    with pytest.raises(_json.JSONDecodeError) as caught:
        _json.loads(text)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def _python_calls(run: Any) -> int:
    import sys

    calls = 0

    def count(frame: Any, event: str, arg: Any) -> None:
        nonlocal calls
        if event in ("call", "c_call"):
            calls += 1

    sys.setprofile(count)
    try:
        run()
    finally:
        sys.setprofile(None)
    return calls


@pytest.mark.parametrize(
    "unit",
    [b"[0],", b"[],", b"{},", b"1,", b'"a",', b"[[[[[[[[[[0]]]]]]]]]],", b'{"a": [1, {"b": null}]},'],
)
def test_a_number_that_may_overflow_costs_no_work_for_each_other_value(unit: bytes) -> None:
    """A client can always send one such number: the rest of the body, however many values it holds, costs only
    what decoding it costs (Shadow, review round 2 and 3; the owner asked for this to be fixed)."""
    def body(units: int) -> bytes:
        return b'{"big": -10000000000000000000, "huge": "1e400", "x": [' + unit * units + b"0]}"

    small, large = _python_calls(lambda: _json.loads(body(100))), _python_calls(lambda: _json.loads(body(20000)))
    assert large == small
    assert _json.loads(body(3))["big"] == -1e19


@pytest.mark.parametrize("count", [3, 300])
def test_many_integers_past_64_bits_are_all_read_as_floats(count: int) -> None:
    import json

    past = [2**64 + i for i in range(count)] + [-(2**63) - 1]
    kept = [2**64 - 1, -(2**63), 10**19]
    quoted = 'k\\"'  # a key holding a backslash and a quote
    text = json.dumps([*past, *kept, "18446744073709551616", {quoted: 2**64 + 1}]).encode()
    found = _json.loads(text)
    assert found[: count + 1] == [float(n) for n in past]
    assert all(type(v) is float for v in found[: count + 1])
    assert found[count + 1 : count + 4] == kept
    assert all(type(v) is int for v in found[count + 1 : count + 4])
    assert found[-2:] == ["18446744073709551616", {quoted: 1.8446744073709552e19}]


@pytest.mark.parametrize("count", [3, 300])
def test_many_large_exponents_are_read_and_one_past_a_float_is_refused(count: int) -> None:
    finite = ", ".join(["1e300", "-1.5E+308", "1e-400", "12345678901e297"] * count)
    assert _json.loads(f"[{finite}]".encode())[:2] == [1e300, -1.5e308]
    for past in ("1e309", "-1.8e308", "1" + "0" * 309, "123456789012e298"):
        with pytest.raises(_json.JSONDecodeError):
            _json.loads(f"[{finite}, {past}]".encode())
        with pytest.raises(_json.JSONDecodeError):
            _json.loads(f'{{"a": {past}, "a": [{finite}]}}'.encode())


@pytest.mark.parametrize(
    "strings",
    [
        ("\\", '\\"'),  # an escaped backslash; an escaped backslash then an escaped quote
        ('" 18446744073709551616 "', '\\\\"'),
        ('"', ", 1e400"),
        ("été", "  1e400"),
    ],
)
def test_a_string_with_escapes_beside_a_large_number_is_kept(strings: tuple[str, str]) -> None:
    import json

    first, second = strings
    text = json.dumps([first, 2**64, {second: first, "n": -(10**19)}], ensure_ascii=False).encode()
    value = [first, 1.8446744073709552e19, {second: first, "n": -1e19}]
    for form in (text, text.decode(), memoryview(text), bytearray(text)):
        found = _json.loads(form)
        assert found == value
        assert type(found[1]) is float and type(found[2]["n"]) is float  # `2**64 == 2.0**64`: the type tells them apart


@pytest.mark.parametrize(
    "text",
    [b'["a\x00", 18446744073709551616]', b'["a\x01\\\\", 18446744073709551616]', b"[18446744073709551616,"],
)
def test_a_text_that_is_not_json_with_a_large_number_is_refused(text: bytes) -> None:
    with pytest.raises(_json.JSONDecodeError):
        _json.loads(text)


def test_many_large_exponents_beside_true_and_false_are_read() -> None:
    finite = ", ".join(["1e300", "true", "false", "null"] * 300)
    assert _json.loads(f"[{finite}]".encode())[:4] == [1e300, True, False, None]


@pytest.mark.parametrize("text", [b"[18446744073709551616-]", b"[1e400-]", b"[--18446744073709551616]", b"[1e400.5]"])
def test_a_malformed_large_number_is_refused_as_not_json(text: bytes) -> None:
    with pytest.raises(_json.JSONDecodeError) as caught:
        _json.loads(text)
    assert caught.value.__context__ is None


@pytest.mark.parametrize("count", [3, 300])
@pytest.mark.parametrize(
    "shape",
    [
        '["\\ud800", {numbers}]',
        "[" * 300 + "{numbers}" + "]" * 300,
        "[{numbers}] x",
        "[{numbers}, 01]",
        '{{"a": [{numbers}],}}',
        '{{"a": "\\ud800", "a": 1, "n": [{numbers}]}}',
        '{{"a": "\\udc00x", "a": 1, "n": [{numbers}]}}',
    ],
)
def test_what_is_refused_stays_refused_beside_many_integers_past_64_bits(count: int, shape: str) -> None:
    numbers = ", ".join(["18446744073709551616"] * count)
    with pytest.raises(_json.JSONDecodeError):
        _json.loads(shape.format(numbers=numbers).encode())
    with pytest.raises(_json.JSONDecodeError):
        _json.loads(shape.format(numbers=numbers.replace("18446744073709551616", "1e300")).encode())


@pytest.mark.parametrize("count", [3, 300])
def test_a_text_nested_past_200_levels_beside_integers_past_64_bits_is_read(count: int) -> None:
    numbers = ", ".join(["18446744073709551616"] * count)
    value = _json.loads(("[" * 230 + numbers + "]" * 230).encode())
    for _ in range(230):
        value = value[0] if isinstance(value[0], list) else value
    assert value == [1.8446744073709552e19] * count


def test_a_refusal_hides_the_error_behind_it() -> None:
    for text in (b"{", b"[1e400]", b"[18446744073709551616, ", "\ud800", b"[" * 5000 + b"]" * 5000):
        with pytest.raises(_json.JSONDecodeError) as caught:
            _json.loads(text)
        assert caught.value.__cause__ is None
        assert caught.value.__suppress_context__ or caught.value.__context__ is None


@pytest.mark.parametrize("inner", [b"0", b"18446744073709551616"])
def test_a_text_past_the_standard_librarys_recursion_is_refused_not_crashed(inner: bytes) -> None:
    """20000 levels: past pydantic_core's limit, then past the C stack the standard library's decoder allows."""
    with pytest.raises(_json.JSONDecodeError) as caught:
        _json.loads(b"[" * 20000 + inner + b"]" * 20000)
    assert caught.value.__context__ is None


def test_dumps_sorts_the_keys_of_a_dict_in_a_tuple() -> None:
    assert _json.dumps(({"b": 1, "a": (2, {"d": 3, "c": 4})},), sort_keys=True) == b'[{"a":[2,{"c":4,"d":3}],"b":1}]'


@pytest.mark.parametrize("value", [123, None, [1]])
def test_loads_reads_only_bytes_and_text(value: Any) -> None:
    with pytest.raises(TypeError):
        _json.loads(value)


def test_numbers_found_by_two_searches_do_not_cut_the_others_short() -> None:
    """Review round 4 (Cody, H1): a negative integer of 20 digits is found by two of the searches; the count of
    numbers to look at one by one is of different numbers, so the 150 after them are still looked at."""
    text = "[" + ", ".join(["-11111111111111111111"] * 150 + ["-9999999999999999999"] * 150) + "]"
    found = _json.loads(text.encode())  # both below -2**63: floats, as orjson read them
    assert found == [-1.1111111111111111e19] * 150 + [-1e19] * 150
    assert all(type(v) is float for v in found)


def test_an_integer_too_large_for_a_float_after_many_numbers_found_twice_is_refused() -> None:
    numbers = ["1.00000000000000000000e300"] * 100 + ["12345678901234567890"] * 157 + ["1" + "0" * 309]
    with pytest.raises(_json.JSONDecodeError):
        _json.loads(("[" + ", ".join(numbers) + "]").encode())


@pytest.mark.parametrize("count", [3, 300])
def test_a_string_ending_in_an_escaped_backslash_beside_a_number_past_a_float_is_refused(count: int) -> None:
    text = '["a\\\\", 1e400, "b", ' + ", ".join(["1e300"] * count) + "]"
    with pytest.raises(_json.JSONDecodeError):
        _json.loads(text.encode())
    assert _json.loads(text.replace("1e400", "1").encode())[:2] == ["a\\", 1]


@pytest.mark.parametrize("repeats", [129, 130, 200, 256, 300])
def test_numbers_repeated_before_another_do_not_hide_it(repeats: int) -> None:
    """Review round 4 (Quinn, M1): the repeats come first, then the one number they must not hide."""
    found = _json.loads(("[" + "-10000000000000000000, " * repeats + "-9223372036854775809]").encode())
    assert found[-1] == -9.223372036854776e18 and type(found[-1]) is float
    with pytest.raises(_json.JSONDecodeError):
        _json.loads(("[" + "10000000000000000000e000, " * repeats + "1" + "0" * 309 + "]").encode())


@pytest.mark.parametrize("count", [3, 300])
@pytest.mark.parametrize("past", ["1e400", "1E400", "1E+400", "-1e400", "2" + "0" * 308, "-2" + "0" * 308])
def test_a_number_past_a_floats_range_among_empty_containers_is_refused(count: int, past: str) -> None:
    """Review round 4 (Quinn, L1): `[]`, `{}` and `:` beside many numbers, both spellings of the exponent, both signs,
    each way the text is looked at."""
    head = '{"a": [], "b": {}, "c": [[], {}, {"d": []}], "x": [' + ", ".join(["1E300"] * count)
    assert _json.loads((head + "]}").encode())["x"][0] == 1e300
    with pytest.raises(_json.JSONDecodeError):
        _json.loads((head + ", " + past + "]}").encode())


@pytest.mark.parametrize("count", [3, 300])
@pytest.mark.parametrize(("text", "value"), [("1" + "0" * 308, 1e308), ("-1" + "0" * 308, -1e308)])
def test_an_integer_of_309_digits_within_a_floats_range_is_read_as_a_float(count: int, text: str, value: float) -> None:
    found = _json.loads(("[" + ", ".join(["-10000000000000000000"] * count) + ", " + text + "]").encode())
    assert found[-1] == value and type(found[-1]) is float
    assert all(type(v) is float for v in found)


@pytest.mark.parametrize(
    "write",
    [
        lambda: _json.dumps(object()),
        lambda: _json.dumps({"a": [object()]}, sort_keys=True),
        lambda: _json.canonical({"a": 2**64}, str),
        lambda: _json.canonical({object(): 1}, str, non_str_keys=True),
    ],
)
def test_a_value_that_cannot_be_written_hides_the_error_behind_it(write: Any) -> None:
    with pytest.raises(_json.JSONEncodeError) as caught:
        write()
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__ or caught.value.__context__ is None


@pytest.mark.parametrize("count", [3, 300, 3000])
@pytest.mark.parametrize(
    "past",
    [
        "1" + "0" * 220 + "e99",
        "1" + "0" * 250 + ".5e80",
        "-1" + "0" * 300 + "e9",
        "1" + "0" * 400,
        "2" + "0" * 209 + "e99",
    ],
)
def test_a_long_number_with_a_short_exponent_past_a_floats_range_is_refused(count: int, past: str) -> None:
    """Review round 5 (Cody, H1): digits and an exponent of two figures past 308, among many integers past 64 bits."""
    text = "[" + ", ".join(["-10000000000000000000"] * count + [past]) + "]"
    for form in (text.encode(), text):
        with pytest.raises(_json.JSONDecodeError):
            _json.loads(form)


@pytest.mark.parametrize("count", [3, 300])
def test_many_negative_integers_just_past_64_bits_are_all_floats(count: int) -> None:
    found = _json.loads(("[" + ", ".join(["-9223372036854775809"] * count) + "]").encode())
    assert all(v == -9.223372036854776e18 and type(v) is float for v in found)


@pytest.mark.parametrize("count", [3, 300])
@pytest.mark.parametrize("escape", ["\\ud800", "\\uD800", "\\uDC00"])
def test_a_lone_surrogate_in_the_last_string_beside_many_integers_is_refused(count: int, escape: str) -> None:
    text = "[" + ", ".join(["18446744073709551616"] * count) + ', "a' + escape + '"]'
    with pytest.raises(_json.JSONDecodeError):
        _json.loads(text.encode())


@pytest.mark.parametrize("count", [3, 300])
def test_a_surrogate_pair_beside_a_string_ending_in_a_backslash_is_read(count: int) -> None:
    text = '["\\ud83d\\ude00", "a\\\\", ' + ", ".join(["18446744073709551616"] * count) + "]"
    found = _json.loads(text.encode())
    assert found[:2] == ["\U0001f600", "a\\"] and type(found[2]) is float


@pytest.mark.parametrize("count", [3, 300])
@pytest.mark.parametrize(("text", "value"), [("9" + "0" * 208 + "e99", 9e307), ("-1" + "0" * 209 + "e98", -1e307)])
def test_a_long_number_with_a_short_exponent_within_a_floats_range_is_read(
    count: int, text: str, value: float
) -> None:
    found = _json.loads(("[" + ", ".join(["-10000000000000000000"] * count + [text]) + "]").encode())
    assert found[-1] == value and type(found[-1]) is float


@pytest.mark.parametrize(
    "past", ["1" + "0" * 300 + ".0e99", "-1" + "0" * 300 + ".0e99", "9" * 308 + "e1", "2" + "0" * 209 + "E+99"]
)
def test_a_long_number_with_a_short_exponent_is_refused_in_a_body_past_the_cap(past: str) -> None:
    """Review round 5 (Shadow, M3): more numbers than `_careful` looks at one by one, then one past a float's range,
    as a value and under a key that is repeated."""
    many = ", ".join(["11111111111111111111"] * 9000)
    for text in ("[" + many + ", " + past + "]", '{"n": [' + many + '], "a": ' + past + ', "a": 1}'):
        with pytest.raises(_json.JSONDecodeError):
            _json.loads(text.encode())
    found = _json.loads(("[" + many + ", " + "9" * 209 + "e99]").encode())
    assert found[-1] == float("9" * 209 + "e99") and type(found[-1]) is float


@pytest.mark.parametrize("count", [3, 300])
@pytest.mark.parametrize("escape", ["\\ud800", "\\uD800", "\\udc00", "\\uDC00"])
def test_a_lone_surrogate_under_a_repeated_key_beside_many_integers_is_refused(count: int, escape: str) -> None:
    """Review round 5b (Cody, Low): the value does not keep the string, so only the check of every string refuses it,
    in either case of the escape."""
    text = '{"n": [' + ", ".join(["18446744073709551616"] * count) + '], "b": "' + escape + '", "b": 1}'
    for form in (text.encode(), text):
        with pytest.raises(_json.JSONDecodeError):
            _json.loads(form)


def test_loads_exact_keeps_an_integer_past_64_bits_exact() -> None:
    """For JSON Bast wrote itself (the MCP door's structured content is the same JSON as the text item: #181), not
    for request bodies, which `loads` reads with orjson's rules."""
    text = _json.dumps({"big": 2**70 + 1, "negative": -(2**70) - 1, "many": [1, 2.5, None, "x"]})
    found = _json.loads_exact(text)
    assert found == {"big": 2**70 + 1, "negative": -(2**70) - 1, "many": [1, 2.5, None, "x"]}
    assert type(found["big"]) is int
    assert _json.loads(text)["big"] == float(2**70 + 1)


@pytest.mark.parametrize("value", ["\ud800", {"a": ["x\udc00y"]}, {"\ud800": 1}])
@pytest.mark.parametrize("sort_keys", [False, True])
def test_dumps_says_a_lone_surrogate_is_not_valid_utf_8_without_naming_it(value: Any, sort_keys: bool) -> None:
    """As orjson said it (#181's renderer tells a caller why), and never the character itself."""
    with pytest.raises(_json.JSONEncodeError, match="not valid UTF-8") as raised:
        _json.dumps(value, sort_keys=sort_keys)
    assert "\ud800" not in str(raised.value) and "\udc00" not in str(raised.value) and "\\u" not in str(raised.value)


@pytest.mark.parametrize(
    "text",
    [b"[1,", b"NaN", b"[Infinity]", b'["\\ud800"]', b"[" * 300 + b"]" * 300, b"\xff", b'{"a": 1} x'],
)
def test_loads_exact_refuses_what_is_not_json_and_keeps_no_text(text: bytes) -> None:
    """Review round 6 (Cody S2, S3; Shadow L1): a refusal is `JSONDecodeError` with nothing chained, and `NaN` and
    `Infinity`, which Bast never writes, are refused as they are by `loads`."""
    with pytest.raises(_json.JSONDecodeError) as raised:
        _json.loads_exact(text)
    assert raised.value.__cause__ is None and raised.value.__context__ is None


def test_only_the_mcp_door_reads_with_loads_exact() -> None:
    """Review round 6 (Shadow L1): `loads_exact` reads JSON Bast wrote itself, never a client's text."""
    from pathlib import Path

    src = Path(_json.__file__).parent
    callers = sorted(
        str(path.relative_to(src)) for path in src.rglob("*.py") if "loads_exact(" in path.read_text(encoding="utf-8")
    )
    assert callers == ["_json.py", "mcp/door.py"]


@pytest.mark.parametrize("value", ["\ud800", {"\udc00": 1}, [{"a": "x\ud800"}]])
def test_a_refusal_to_write_keeps_no_error_behind_it(value: Any) -> None:
    """Review round 6 (Shadow I1): pydantic_core's own error names the character; it is not kept, even suppressed."""
    with pytest.raises(_json.JSONEncodeError) as raised:
        _json.dumps(value)
    assert raised.value.__cause__ is None and raised.value.__context__ is None


def test_serialization_encode_writes_what_dumps_writes() -> None:
    """Review round 6 (Cody L1, Shadow I2): `encode` is `dumps`. It gets plain JSON values only; given a key that is
    not a string, bytes or a set, it writes them as pydantic_core does, where orjson refused them."""
    from bast.serialization import encode

    assert encode({1: 2, None: 3}) == b'{"1":2,"None":3}'
    assert encode([b"ab", 2**70]) == b'["ab",1180591620717411303424]'
    with pytest.raises(TypeError):
        encode(object())


def _past_the_cap(numbers: list[bytes], *, among: bytes = b"0") -> bytes:
    """A text with more numbers that may be past 64 bits than `_careful` looks at one by one, read by `_many`."""
    count = len(numbers) * _json._FEW + 50  # pyright: ignore[reportPrivateUsage]  (past the cap however few may overflow)
    return b"[" + b",".join(numbers[i % len(numbers)] + b"," + among for i in range(count)) + b"]"


def test_many_integers_past_64_bits_are_read_by_pydantic_core_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """The bulk path decodes with pydantic_core, as the costliest ordinary body is decoded, so what it costs against
    that body does not depend on how fast the standard library's decoder is on a given CPU (owner's decision on #180's
    cost test: CI's x86 runners put that read at about twice what it costs here)."""
    import json

    def stdlib(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("read by the standard library")

    monkeypatch.setattr(json, "loads", stdlib)
    text = _past_the_cap([b"-10000000000000000000", b"18446744073709551616", b"18446744073709551615"])
    found = _json.loads(text)
    assert found[0] == -1e19 and type(found[0]) is float
    assert found[2] == float(2**64) and type(found[2]) is float
    assert found[4] == 2**64 - 1 and type(found[4]) is int


@pytest.mark.parametrize(
    ("number", "value"),
    [
        (b"-9223372036854775808", -(2**63)),
        (b"-9223372036854775809", float(-(2**63) - 1)),
        (b"18446744073709551615", 2**64 - 1),
        (b"18446744073709551616", float(2**64)),
        (b"9999999999999999999", 9999999999999999999),
        (b"-999999999999999999", -999999999999999999),
        (b"123456789012345678901234567890", 1.2345678901234568e29),
        (b"-12345678901234567890", -1.2345678901234567e19),
        (b"1.00000000000000000000001", 1.0),
        (b"1e-10000000000000000000", 0.0),
        (b"1E+00000000000000000000", 1.0),
        (b"-0.10000000000000000000", -0.1),
        (b"1" + b"0" * 250, 1e250),
        (b"12345678901234567890.5", 1.2345678901234567e19),
        (b"12345678901234567890e5", 1.2345678901234567e24),
        (b"-12345678901234567890E-5", -123456789012345.67),
        (b"123456789012345678901234567890.0e-10", 1.2345678901234568e19),
    ],
)
def test_each_number_past_the_cap_is_read_as_orjson_read_it(number: bytes, value: Any) -> None:
    found = _json.loads(_past_the_cap([number, b"10000000000000000000000"]))
    assert found[0] == value and type(found[0]) is type(value)
    assert found[2] == 1e22 and type(found[2]) is float


@pytest.mark.parametrize(
    "string",
    [
        rb'"12345678901234567890123"',
        rb'"a\"12345678901234567890123"',
        rb'"\\"',
        rb'"\\\"12345678901234567890123\\"',
        rb'"x\\\\"',
        rb'"\u00e9 -10000000000000000000"',
    ],
)
def test_strings_past_the_cap_are_kept_as_they_are(string: bytes) -> None:
    """Escaped quotes and backslashes too: only the numbers outside strings are read as floats."""
    found = _json.loads(_past_the_cap([b"-10000000000000000000"], among=string))
    assert found[1] == _json.loads(string) and found[0] == -1e19


@pytest.mark.parametrize(
    "text",
    [
        b'["\x01"]',
        b'["\x02\x02"]',
        b'["a\x03b"]',
        b"[\x03]",
        b'["\\ud800"]',
        b'{"a": "\\udc00", "a": 1}',
        b'["\\"\x01\x01"]',
        b"[1.5e999]",
        b"[-1" + b"0" * 400 + b"]",
        b"[1,]",
        b"[" * 300 + b"]" * 300,
    ],
)
def test_what_is_not_json_past_the_cap_is_refused(text: bytes) -> None:
    """A raw control character, a lone surrogate, a number past a float's range, a text deeper than `dumps` writes."""
    with pytest.raises(_json.JSONDecodeError) as raised:
        _json.loads(_past_the_cap([b"-10000000000000000000"], among=text))
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__ or raised.value.__context__ is None  # as every refusal of `loads`


@pytest.mark.parametrize("deep", [201, 252])  # with the two levels of the text, 203 and 254: the most read
def test_a_lone_surrogate_under_a_repeated_key_past_the_cap_and_past_200_levels_is_refused(deep: int) -> None:
    """Review round 7 (Cody L1): the standard library reads a text this deep, and drops the value of a key that is
    repeated; the lone surrogate there is still refused, as the previous codec refused it."""
    text = _past_the_cap([b"-10000000000000000000"], among=b'{"a": "\\ud800", "a": 1}')
    with pytest.raises(_json.JSONDecodeError) as raised:
        _json.loads(b"[" * deep + text + b"]" * deep)
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    assert _json.loads(b"[" * deep + text.replace(b"\\ud800", b"x") + b"]" * deep)


def test_a_surrogate_pair_beside_escapes_past_the_cap_and_past_200_levels_is_read() -> None:
    """Review round 7b (Cody L1): the strings are looked at as they were sent, escaped quotes and backslashes too."""
    among = b'{"a": "\\ud83d\\ude00 \\" \\\\", "a": 1}'
    text = b"[" * 201 + _past_the_cap([b"-10000000000000000000"], among=among) + b"]" * 201
    found = _json.loads(text)
    for _ in range(201):
        found = found[0]
    assert found[0] == -1e19 and found[1] == {"a": 1}


# --- the exact path (`exact_fractions`): a number with a fraction keeps its text (decision D1) ---------------------


def _floats(value: Any) -> Any:
    """`value` read exactly, with each number (`NumberText`) the float `loads` reads, as `exact_input` makes it where
    the input takes anything."""
    if type(value) is _json.NumberText:
        return float(value)
    if isinstance(value, dict):
        return {key: _floats(item) for key, item in value.items()}  # pyright: ignore[reportUnknownVariableType]
    if isinstance(value, list):
        return [_floats(item) for item in value]  # pyright: ignore[reportUnknownVariableType]
    return value


@pytest.mark.parametrize(("text", "value"), READS)
def test_the_exact_path_reads_json_values_as_loads_does(text: bytes, value: Any) -> None:
    found = _json.loads(text, exact_fractions=True)
    assert _floats(found) == value
    if isinstance(value, float):
        assert type(found) is _json.NumberText
        assert found == text.decode()
    else:
        assert type(found) is type(value)


@pytest.mark.parametrize("text", [*REFUSALS, b"[" * 230 + b"NaN" + b"]" * 230, b"[" * 20000 + b"]" * 20000])
def test_exact_path_refusals(text: bytes) -> None:
    """What `loads` refuses (tests/test_json.py's cases). How deeply a text nests is the doors' check, made before
    either decode (`bast.json_depth`); a text past what the standard library's decoder recurses to is refused."""
    with pytest.raises(_json.JSONDecodeError) as caught:
        _json.loads(text, exact_fractions=True)
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__ or caught.value.__context__ is None


DEPTHS = [
    b"[" * depth + inner + b"]" * depth for depth in (200, 254, 255, 256, 300, 5000) for inner in (b"", b"1", b"1.5")
] + [b'{"a":' * depth + b"1.5" + b"}" * depth for depth in (254, 255, 256)]


@pytest.mark.parametrize("text", DEPTHS)
def test_the_exact_path_reads_or_refuses_a_deep_text_as_loads_does(text: bytes) -> None:
    """The exact path checks the depth itself, as `loads` does (a caller may skip the doors' check)."""
    try:
        expected: Any = _json.loads(text)
    except _json.JSONDecodeError as exc:
        with pytest.raises(_json.JSONDecodeError) as caught:
            _json.loads(text, exact_fractions=True)
        assert str(caught.value) == str(exc) and type(caught.value) is type(exc)
    else:
        assert _floats(_json.loads(text, exact_fractions=True)) == expected


@pytest.mark.parametrize(
    "text",
    [
        b'{"a": [1, 2, {"b": "x"}], "c": 9223372036854775807}',
        b'{"name": "Ada", "ok": true, "none": null, "list": [-3, 0, 42]}',
        b'["one", "two", {"three": [3]}]',
        b"12345",
    ],
)
def test_a_text_with_no_fraction_or_exponent_is_read_by_pydantic_core(text: bytes, monkeypatch: pytest.MonkeyPatch) -> None:
    """A text with no number with a fraction or an exponent, and no integer that may be past 64 bits, is what `loads`
    reads: pydantic_core alone, never the standard library."""
    import json

    expected = _json.loads(text)
    called: list[bool] = []

    def stdlib(*args: Any, **kwargs: Any) -> Any:
        called.append(True)
        raise AssertionError("read by the standard library")

    monkeypatch.setattr(json, "loads", stdlib)
    assert _json.loads(text, exact_fractions=True) == expected
    assert called == []


@pytest.mark.parametrize(("extra", "refused"), [(-1, False), (0, False), (1, True)])
def test_the_cap_on_the_exact_read(extra: int, refused: bool) -> None:
    """Exactly `_EXACT_MOST` containers and fractions are read, each fraction exactly; one more is refused."""
    count = _json._EXACT_MOST + extra - 1  # pyright: ignore[reportPrivateUsage]  (one list around them)
    text = b"[" + b",".join([b"1.10"] * count) + b"]"
    if refused:
        with pytest.raises(_json.JSONTooCostly):
            _json.loads(text, exact_fractions=True)
        return
    found = _json.loads(text, exact_fractions=True)
    assert len(found) == count
    assert {str(item) for item in found} == {"1.10"}


def test_decimals_sent_as_strings_past_the_cap_are_not_counted() -> None:
    """Only JSON numbers with a fraction or an exponent, and containers, outside strings count toward the cap: a body
    of decimals sent as strings (and brackets or digit-dots inside strings) needs no exact read, and is read."""
    strings = b"[" + b",".join([b'"1.10"'] * 140000) + b"]"
    found = _json.loads(strings, exact_fractions=True)
    assert found == ["1.10"] * 140000 and type(found[0]) is str
    brackets = b"[" + b",".join([b'"[{1.5e3"'] * 70000) + b", 1.25]"
    read = _json.loads(brackets, exact_fractions=True)
    assert read[0] == "[{1.5e3" and read[-1] == "1.25" and type(read[-1]) is _json.NumberText


def test_strings_past_the_cap_beside_a_few_numbers_with_fractions_are_read_exactly() -> None:
    text = b'{"s": [' + b",".join([b'"1.10"'] * 140000) + b'], "n": [12345678901234567.89, 0.10, 7]}'
    found = _json.loads(text, exact_fractions=True)
    assert len(found["s"]) == 140000 and set(found["s"]) == {"1.10"}
    assert [str(v) for v in found["n"]] == ["12345678901234567.89", "0.10", "7"]
    assert type(found["n"][0]) is _json.NumberText


def test_containers_past_the_cap_with_no_number_fraction_are_read() -> None:
    text = b"[" + b",".join([b'["0.5"]'] * 140000) + b"]"
    assert _json.loads(text, exact_fractions=True) == [["0.5"]] * 140000


def test_numbers_with_fractions_past_the_cap_beside_strings_are_refused() -> None:
    count = _json._EXACT_MOST  # pyright: ignore[reportPrivateUsage]  (one list around them: one past the cap)
    text = b'{"s": "' + b"1.5" * 1000 + b'", "n": [' + b",".join([b"0.5"] * count) + b"]}"
    with pytest.raises(_json.JSONTooCostly):
        _json.loads(text, exact_fractions=True)


def test_a_text_too_costly_to_read_exactly_is_refused_as_such() -> None:
    """Past `_EXACT_MOST` containers and fractions the exact read is refused (`JSONTooCostly`, a `JSONDecodeError`),
    never made through a float; a text that is not JSON is refused as `loads` refuses it."""
    many = b"[" + b",".join([b"[0.5]"] * 200000) + b"]"
    with pytest.raises(_json.JSONTooCostly):
        _json.loads(many, exact_fractions=True)
    assert issubclass(_json.JSONTooCostly, _json.JSONDecodeError)
    with pytest.raises(_json.JSONDecodeError) as caught:
        _json.loads(many + b",", exact_fractions=True)
    assert type(caught.value) is _json.JSONDecodeError
    within = b"[" + b",".join([b"[0.5]"] * 1000) + b"]"
    assert _floats(_json.loads(within, exact_fractions=True))[0] == [0.5]
    assert _json.loads(b"[" + b",".join([b"[5]"] * 200000) + b"]", exact_fractions=True)[0] == [5]


@pytest.mark.parametrize(
    ("text", "refused"),
    [
        (b"[1e300, " + b", ".join([b"0.5"] * 1000) + b"]", False),
        (b"[1e308, -1.5E+300, " + b"9" * 250 + b", 0.5]", False),
        (b"[0.5, 1e309]", True),
        (b'{"a": 1e999, "a": 0.5}', True),
        (b"[0.5, " + b"9" * 400 + b"]", True),
        (b"[0.5, " + b"9" * 400 + b".5]", True),
        (b'["1e999", 0.5, "\\\\", 1e300]', False),
        (b'["\\\\\\"1e999", 0.5]', False),
        (b'["\\\\", 1e999, 0.5]', True),
    ],
)
def test_the_exact_path_looks_at_a_few_large_numbers_one_by_one(
    monkeypatch: pytest.MonkeyPatch, text: bytes, refused: bool
) -> None:
    """A text with few numbers that may be past a float's range (by `_PAST_A_FLOAT`) has each looked at before the
    read, as `loads` looks at them, outside strings: one past it is refused. The rest of the text is not checked
    (`_finite_values`), and the read makes no float: each number keeps its text."""
    checked: list[bytes] = []
    finite_values = _json._finite_values  # pyright: ignore[reportPrivateUsage]

    def spy(outside: bytes) -> bool:
        checked.append(outside)
        return finite_values(outside)

    monkeypatch.setattr(_json, "_finite_values", spy)
    if refused:
        with pytest.raises(_json.JSONDecodeError) as caught:
            _json.loads(text, exact_fractions=True)
        assert caught.value.__cause__ is None
        assert caught.value.__suppress_context__ or caught.value.__context__ is None
    else:
        assert _floats(_json.loads(text, exact_fractions=True)) == _json.loads(text)
    assert checked == []


@pytest.mark.parametrize(
    ("tail", "refused"),
    [
        (b"", False),
        (b', 1e309', True),
        (b', -1E+999', True),
        (b", " + b"9" * 400, True),
        (b', "1e999", "\\\\", "\\\\\\"1e999"', False),
        (b', {"a": 1e999, "a": 0.5}', True),
        (b', {"1e999": [true, null, false, {}, []]}', False),
    ],
)
def test_the_exact_path_checks_every_number_at_once_when_many_may_be_past_a_floats_range(
    monkeypatch: pytest.MonkeyPatch, tail: bytes, refused: bool
) -> None:
    """Past the few looked at one by one, every number of the text outside its strings is checked at once, in Rust
    (`_finite_values`, as `loads` checks a text dense with them): one past a float's range among many large ones is
    refused, and many within it are read, each keeping its text."""
    checked: list[bytes] = []
    finite_values = _json._finite_values  # pyright: ignore[reportPrivateUsage]

    def spy(outside: bytes) -> bool:
        checked.append(outside)
        return finite_values(outside)

    monkeypatch.setattr(_json, "_finite_values", spy)
    text = b"[" + b", ".join([b"1e300"] * 2000) + b", 0.5" + tail + b"]"
    if refused:
        with pytest.raises(_json.JSONDecodeError) as caught:
            _json.loads(text, exact_fractions=True)
        assert caught.value.__cause__ is None
        assert caught.value.__suppress_context__ or caught.value.__context__ is None
        assert len(checked) == 1
    else:
        found = _json.loads(text, exact_fractions=True)
        assert len(checked) == 1
        assert _floats(found) == _json.loads(text) and found[0] == "1e300"


@pytest.mark.parametrize("text", ['"\ud800"', '{"\ud800": 1}', b'{"a": "\\ud800", "a": 1}', b'{"\\udc00": 1.5}'])
def test_the_exact_path_refuses_a_lone_surrogate(text: str | bytes) -> None:
    with pytest.raises(_json.JSONDecodeError):
        _json.loads(text, exact_fractions=True)


@pytest.mark.parametrize("kind", [bytes, bytearray, memoryview, str])
def test_the_exact_path_takes_bytes_and_text(kind: Any) -> None:
    text = '{"k":"é","n":12345678901234567.89}'
    data = text if kind is str else kind(text.encode())
    found = _json.loads(data, exact_fractions=True)
    assert found["k"] == "é"
    assert str(found["n"]) == "12345678901234567.89"
    assert Decimal(str(found["n"])) == Decimal("12345678901234567.89")


@pytest.mark.parametrize("value", [123, None, [1]])
def test_the_exact_path_reads_only_bytes_and_text(value: Any) -> None:
    with pytest.raises(TypeError):
        _json.loads(value, exact_fractions=True)


def test_the_exact_path_keeps_an_integer_past_64_bits_as_its_text() -> None:
    """An integer past 64 bits keeps its text, so a `Decimal` reads it exactly; anything else, the float `loads`
    reads (`exact_input`)."""
    found = _json.loads(b'[18446744073709551616, -9223372036854775809, 18446744073709551615, 5]', exact_fractions=True)
    assert _floats(found) == [1.8446744073709552e19, -9.223372036854776e18, 18446744073709551615, 5]
    assert [type(v) for v in found] == [_json.NumberText, _json.NumberText, int, int]
    assert str(found[0]) == "18446744073709551616"


def test_the_exact_path_reads_a_deep_text_as_loads_does() -> None:
    text = b"[" * 230 + b"18446744073709551615, 1.5, true" + b"]" * 230
    assert _floats(_json.loads(text, exact_fractions=True)) == _json.loads(text)


def test_a_json_number_is_a_float_that_keeps_its_text() -> None:
    number = _json.JsonNumber("1.50")
    assert number == 1.5 and isinstance(number, float)
    assert str(number) == "1.50"
    assert _json.dumps([number]) == b"[1.5]"
    assert _json.canonical([number], str) == [1.5]
