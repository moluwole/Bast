"""The 1,000-character limit of a `Decimal` written out (`bast.serialization.DECIMAL_TEXT_MOST`): its length is computed
from its digits and exponent, never by writing it, so a client's `1E+999999999` is refused at once; `decimal_text`
refuses a value past it, naming no value."""

import random
from decimal import Decimal
from typing import Any

import pytest

from bast import serialization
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


def _spied(monkeypatch: pytest.MonkeyPatch, *names: str) -> list[tuple[str, Any]]:
    """Calls of `bast.serialization`'s `format` and `str` (the builtins as the module looks them up), recorded."""
    import builtins

    calls: list[tuple[str, Any]] = []
    for name in names:
        real = getattr(builtins, name)

        def spy(value: Any, *rest: Any, _name: str = name, _real: Any = real) -> Any:
            calls.append((_name, value))
            return _real(value, *rest)

        monkeypatch.setattr(serialization, name, spy, raising=False)
    return calls


def test_the_length_of_a_huge_exponent_is_computed_without_writing_it(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _spied(monkeypatch, "format", "str")
    assert decimal_text_length(Decimal("1E+999999999")) == 1_000_000_000
    assert decimal_text_length(Decimal("-1E-999999999")) == 1_000_000_002  # `-0.` and 999,999,999 figures
    assert calls == []


def test_the_limit_is_one_thousand() -> None:
    assert DECIMAL_TEXT_MOST == 1000


@pytest.mark.parametrize("value", [Decimal("1" * 1000), Decimal("1E+999"), Decimal("-1E+998"), Decimal("0." + "1" * 998)])
def test_decimal_text_writes_a_decimal_at_the_limit(value: Decimal) -> None:
    assert len(decimal_text(value)) == 1000


@pytest.mark.parametrize(
    "value", [Decimal("7" * 1001), Decimal("7E+1000"), Decimal("-7E+999"), Decimal("0." + "7" * 999), Decimal("7E+999999999")]
)
def test_decimal_text_refuses_a_decimal_past_the_limit_naming_no_value(
    value: Decimal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refused before it is written: `format` is never called for it."""
    calls = _spied(monkeypatch, "format")
    with pytest.raises(ResultMismatch) as caught:
        decimal_text(value)
    assert calls == []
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


def test_str_is_the_text_of_a_decimal_without_an_exponent() -> None:
    """`decimal_text`'s fast path: when `str` has no exponent, it is `format(value, "f")`, character for character."""
    values = [Decimal(text) for text in EDGES] + _random_decimals(20000)
    values += [Decimal("NaN"), Decimal("-Infinity"), Decimal("sNaN"), Decimal("1" * 1000), Decimal("-0." + "1" * 997)]
    plain = [value for value in values if "E" not in str(value)]
    assert len(plain) > 1000
    for value in plain:
        assert str(value) == format(value, "f"), value
        if value.is_finite():
            assert decimal_text(value) == format(value, "f")
    for value in values:
        if value.is_finite() and decimal_text_length(value) <= DECIMAL_TEXT_MOST:
            assert decimal_text(value) == format(value, "f"), value


def test_decimal_text_writes_a_decimal_without_an_exponent_by_str_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _spied(monkeypatch, "format")
    assert decimal_text(Decimal("12.50")) == "12.50"
    assert decimal_text(Decimal("-0")) == "-0"
    assert calls == []
    assert decimal_text(Decimal("1E+3")) == "1000"  # an exponent: written by `format`
    assert calls == [("format", Decimal("1E+3"))]


def test_the_walks_quick_bound_never_undercounts() -> None:
    """`bast.pipeline._written_at_most`: an upper bound on the written length of an exponent-form `Decimal`, read
    from its `str` and `adjusted()` alone, so the walk passes a short `1e3` without computing its length."""
    from bast.pipeline import _written_at_most  # pyright: ignore[reportPrivateUsage]

    rng = random.Random(2039)
    values = [Decimal(text) for text in EDGES] + _random_decimals(20000)
    for _ in range(20000):
        digits = "".join(rng.choice("0123456789") for _ in range(rng.randint(1, 39)))
        values.append(Decimal(f"{rng.choice(['', '-'])}{digits}E{rng.randint(-1200, 1200)}"))
    values += [Decimal("1E+999"), Decimal("1E-998"), Decimal("1.1E+999"), Decimal("5E-7"), Decimal("0E+999999999")]
    for value in values:
        assert _written_at_most(value, str(value)) >= decimal_text_length(value), value


def test_the_walks_exact_length_of_an_exponent_form_is_the_length_of_the_text() -> None:
    """`bast.pipeline._written_length`: the written length of a `Decimal` whose `str` has an exponent, read from that
    `str` and `adjusted()` alone (no `as_tuple()`, never written), equal to `decimal_text_length` for each."""
    import decimal

    from bast.pipeline import _written_length  # pyright: ignore[reportPrivateUsage]

    rng = random.Random(3039)
    values = [Decimal(text) for text in EDGES] + _random_decimals(20000)
    for _ in range(20000):
        digits = "".join(rng.choice("0123456789") for _ in range(rng.randint(1, 39)))
        values.append(Decimal(f"{rng.choice(['', '-'])}{digits}E{rng.randint(-1200, 1200)}"))
    values += [Decimal(text) for text in ("1E+999", "-1E+998", "1E+1000", "-1E+999", "1E-998", "1E-999", "-1E-997",
                                          "-1E-998", "1E-995", "1.1E+998", "1.1E+999", "0E+999999999", "-0E-999999999",
                                          "0E-7", "5E-7", "1E+3", "-12.5E-9", "9.99E-6")]
    for capitals in (1, 0):
        with decimal.localcontext(capitals=capitals):
            for value in values:
                text = str(value)
                if "E" in text or "e" in text:
                    assert _written_length(value, text) == decimal_text_length(value), (text, capitals)
