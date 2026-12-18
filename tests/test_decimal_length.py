"""The 1,000-character limit of a `Decimal` written out (`bast.serialization.DECIMAL_TEXT_MOST`): its length is computed
from its digits and exponent, never by writing it, so a client's `1E+999999999` is refused at once; `decimal_text`
refuses a value past it, naming no value."""

import random
import time
from decimal import Decimal

import pytest

from bast.serialization import DECIMAL_TEXT_MOST, ResultMismatch, decimal_text, decimal_text_length

EDGES = ["0", "-0", "0E+5", "-0E+5", "0E-5", "-0E-5", "0.0", "1", "-1", "1E+3", "-1E+3", "1.5", "-1.5", "0.001",
         "-0.001", "12.5E-5", "1.0E+7", "1E-7", "-1E-7", "123.456", "100", "1.00", "9E+0", "0.1", "10.01"]


def _random_decimals(count: int) -> list[Decimal]:
    rng = random.Random(1039)
    found: list[Decimal] = []
    for _ in range(count):
        digits = "".join(rng.choice("0123456789") for _ in range(rng.randint(1, 40)))
        found.append(Decimal(f"{rng.choice(['', '-'])}{digits}E{rng.randint(-60, 60)}"))
    return found


def test_the_length_is_the_length_of_the_text() -> None:
    for value in [Decimal(text) for text in EDGES] + _random_decimals(20000):
        assert decimal_text_length(value) == len(format(value, "f")), value


def test_the_length_of_a_huge_exponent_is_computed_at_once() -> None:
    started = time.perf_counter()
    assert decimal_text_length(Decimal("1E+999999999")) == 1_000_000_000
    assert decimal_text_length(Decimal("-1E-999999999")) == 1_000_000_002  # `-0.` and 999,999,999 figures
    assert time.perf_counter() - started < 0.01


def test_the_limit_is_one_thousand() -> None:
    assert DECIMAL_TEXT_MOST == 1000


@pytest.mark.parametrize("value", [Decimal("1" * 1000), Decimal("1E+999"), Decimal("-1E+998"), Decimal("0." + "1" * 998)])
def test_decimal_text_writes_a_decimal_at_the_limit(value: Decimal) -> None:
    assert len(decimal_text(value)) == 1000


@pytest.mark.parametrize(
    "value", [Decimal("7" * 1001), Decimal("7E+1000"), Decimal("-7E+999"), Decimal("0." + "7" * 999), Decimal("7E+999999999")]
)
def test_decimal_text_refuses_a_decimal_past_the_limit_naming_no_value(value: Decimal) -> None:
    started = time.perf_counter()
    with pytest.raises(ResultMismatch) as caught:
        decimal_text(value)
    assert time.perf_counter() - started < 0.01
    assert "77" not in str(caught.value)
    assert "1000" in str(caught.value) or "1,000" in str(caught.value)


def test_the_scan_sends_a_long_decimal_with_no_exponent_to_the_slow_path() -> None:
    """A `Decimal` with no exponent in its `str` is written out as that `str`: its length is the guard there."""
    from bast.output_types import shape_check

    check = shape_check(list[Decimal])
    assert check is not None
    check.scan([Decimal("1" * 1000)])
    with pytest.raises(Exception):  # noqa: B017, PT011  (the scan's refusal: take the slow path)
        check.scan([Decimal("1" * 1001)])
