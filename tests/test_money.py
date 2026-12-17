"""`bast.money`: money is held as exact integer minor units (cents, pence, yen), never as a float, and
the ISO 4217 table says how many decimal places each currency has."""

import time
from decimal import Decimal, Inexact, InvalidOperation, Overflow, Rounded, localcontext
from typing import Any, cast

import pytest

from bast.errors import ConfigurationError
from bast.money import _table  # pyright: ignore[reportPrivateUsage]
from bast.money import ISO_4217, MINOR_UNITS_MAX, Currencies, Currency, currency, from_minor, to_minor


def test_two_decimal_currency_round_trips() -> None:
    assert to_minor(Decimal("12.34"), "USD") == 1234
    assert from_minor(1234, "USD") == Decimal("12.34")
    assert str(from_minor(0, "USD")) == "0.00"
    assert str(from_minor(5, "USD")) == "0.05"
    assert from_minor(-1234, "USD") == Decimal("-12.34")


def test_zero_exponent_currency() -> None:
    assert currency("JPY").minor_units == 0
    assert to_minor(Decimal("500"), "JPY") == 500
    assert str(from_minor(500, "JPY")) == "500"


def test_extra_decimal_places_are_rejected_not_rounded() -> None:
    with pytest.raises(ValueError, match="USD allows 2 decimal places"):
        to_minor(Decimal("1.005"), "USD")
    with pytest.raises(ValueError, match="JPY allows 0 decimal places"):
        to_minor(Decimal("1.5"), "JPY")


def test_trailing_zeros_beyond_the_exponent_are_fine() -> None:
    assert to_minor(Decimal("1.500"), "USD") == 150
    assert to_minor(Decimal("1.0000"), "JPY") == 1


@pytest.mark.parametrize(
    ("amount", "error"),
    [
        (Decimal("NaN"), ValueError),
        (Decimal("sNaN"), ValueError),
        (Decimal("Infinity"), ValueError),
        (Decimal("-Infinity"), ValueError),
        (1.5, TypeError),
        ("1", TypeError),
        (True, TypeError),
    ],
)
def test_non_finite_and_non_decimal_are_rejected(amount: object, error: type[Exception]) -> None:
    with pytest.raises(error):
        to_minor(cast(Any, amount), "USD")


def test_exponents_come_from_the_shared_currency_table() -> None:
    assert ISO_4217
    for code, entry in ISO_4217.items():
        assert currency(code) is entry
        assert entry.code == code
        assert to_minor(from_minor(1, code), code) == 1


@pytest.mark.parametrize("code", ["XXX", "usd", "", "US", "USDX"])
def test_unknown_currency_is_rejected(code: str) -> None:
    with pytest.raises(ValueError, match="Unknown currency") as info:
        currency(code)
    assert code not in str(info.value) or code == ""


def test_the_table_pins_known_minor_units() -> None:
    expected = {"JPY": 0, "KWD": 3, "CLF": 4, "USD": 2, "NGN": 2, "XCG": 2}
    for code, units in expected.items():
        assert ISO_4217[code].minor_units == units
    assert "XAU" not in ISO_4217
    assert "HRK" not in ISO_4217
    zero = {"BIF", "CLP", "DJF", "GNF", "ISK", "JPY", "KMF", "KRW", "PYG", "RWF", "UGX", "UYI", "VND", "VUV", "XAF", "XOF", "XPF"}
    three = {"BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"}
    four = {"CLF", "UYW"}
    for code, entry in ISO_4217.items():
        want = 0 if code in zero else 3 if code in three else 4 if code in four else 2
        assert entry.minor_units == want, code
    for code in zero | three | four | {"XAD", "XCG", "ZWG", "VED", "SLE", "MRU", "MGA"}:
        assert code in ISO_4217
    for code in ("BGN", "XAG", "XPD", "XPT", "XDR", "XBA", "XBB", "XBC", "XBD", "XTS", "XXX", "XSU", "XUA",
                 "ANG", "ZWL", "SLL", "VEF", "MRO", "STD", "BYR", "LTL", "LVL"):
        assert code not in ISO_4217


def test_odd_decimal_forms() -> None:
    assert to_minor(Decimal("1E+2"), "USD") == 10000
    assert to_minor(Decimal("1E+2"), "JPY") == 100
    assert to_minor(Decimal("0E-10"), "USD") == 0
    assert to_minor(Decimal("-0"), "USD") == 0
    assert to_minor(Decimal("-0.00"), "USD") == 0
    assert to_minor(Decimal("000.50"), "USD") == 50
    assert to_minor(Decimal("100E-2"), "USD") == 100
    assert to_minor(Decimal("-12.34"), "USD") == -1234
    assert to_minor(Decimal("12.3"), "USD") == 1230
    assert to_minor(Decimal("1.234"), "KWD") == 1234
    assert to_minor(Decimal("0.0001"), "CLF") == 1


def test_results_ignore_the_decimal_context() -> None:
    with localcontext() as ctx:
        ctx.prec = 1
        ctx.traps[Inexact] = True
        ctx.traps[Rounded] = True
        ctx.traps[InvalidOperation] = True
        ctx.traps[Overflow] = True
        big = Decimal("12345678901234567.89")
        assert to_minor(big, "USD") == 1234567890123456789
        assert from_minor(1234567890123456789, "USD") == big
        assert str(from_minor(-1234567890123456789, "USD")) == "-12345678901234567.89"
        assert to_minor(12345, "USD") == 1234500


def test_the_64_bit_bound() -> None:
    assert MINOR_UNITS_MAX == 2**63 - 1
    assert to_minor(Decimal("92233720368547758.07"), "USD") == 2**63 - 1
    with pytest.raises(ValueError):
        to_minor(Decimal("92233720368547758.08"), "USD")
    assert to_minor(Decimal("-92233720368547758.07"), "USD") == -(2**63 - 1)
    with pytest.raises(ValueError):
        to_minor(Decimal("-92233720368547758.08"), "USD")
    with pytest.raises(ValueError):
        from_minor(2**63, "USD")
    with pytest.raises(ValueError):
        from_minor(-(2**63), "USD")
    assert from_minor(2**63 - 1, "USD") == Decimal("92233720368547758.07")


def test_a_huge_exponent_fails_fast() -> None:
    started = time.perf_counter()
    with pytest.raises(ValueError):
        to_minor(Decimal("1E+999999999"), "USD")
    with pytest.raises(ValueError):
        to_minor(Decimal("1E-999999999"), "USD")
    assert to_minor(Decimal("0E+999999999"), "USD") == 0
    assert time.perf_counter() - started < 0.1


def test_int_amounts() -> None:
    assert to_minor(5, "USD") == 500
    assert to_minor(-5, "JPY") == -5
    assert to_minor(0, "USD") == 0
    with pytest.raises(ValueError):
        to_minor(10**30, "USD")


def test_bool_is_refused() -> None:
    with pytest.raises(TypeError):
        to_minor(True, "USD")
    with pytest.raises(TypeError):
        from_minor(cast(Any, True), "USD")
    with pytest.raises(TypeError):
        from_minor(cast(Any, 1.0), "USD")


def test_a_custom_currency_object_is_used_as_given() -> None:
    mine = Currency("ZZZ", "Test money", 3)
    assert currency(mine) is mine
    assert to_minor(Decimal("1.234"), mine) == 1234
    assert from_minor(1234, mine) == Decimal("1.234")


@pytest.mark.parametrize(
    ("code", "units"),
    [("usd", 2), ("US", 2), ("USDD", 2), ("U1D", 2), ("", 2), ("ÜSD", 2), ("USD", 5), ("USD", -1), ("USD", True), ("USD", 1.0)],
)
def test_currency_refuses_a_bad_code_or_minor_units(code: str, units: object) -> None:
    with pytest.raises(ValueError):
        Currency(code, "x", cast(Any, units))


def mayventory() -> Currencies:
    return Currencies(
        ["NGN", "USD", "GBP", "CAD"],
        fallback="USD",
        defaults={"NG": "NGN", "US": "USD", "GB": "GBP", "CA": "CAD"},
    )


def test_mayventory_s_set() -> None:
    supported = mayventory()
    assert supported.codes == ("NGN", "USD", "GBP", "CAD")
    assert [c.code for c in supported] == ["NGN", "USD", "GBP", "CAD"]
    assert len(supported) == 4
    assert supported.fallback is ISO_4217["USD"]
    assert supported.get("GBP") is ISO_4217["GBP"]
    assert "NGN" in supported
    assert "EUR" not in supported
    for country, code in {"NG": "NGN", "US": "USD", "GB": "GBP", "CA": "CAD"}.items():
        assert supported.default_for(country).code == code


@pytest.mark.parametrize("country", ["FR", "ng", None, ""])
def test_default_for_falls_back(country: str | None) -> None:
    assert mayventory().default_for(country).code == "USD"


def test_get_refuses_an_unsupported_currency() -> None:
    with pytest.raises(ValueError, match="Unsupported currency"):
        mayventory().get("EUR")
    with pytest.raises(ValueError):
        mayventory().get("usd")


def test_in_with_a_non_str_is_false() -> None:
    supported = mayventory()
    assert 5 not in supported
    assert None not in supported
    assert ISO_4217["USD"] not in supported


def test_a_currency_object_may_be_supported() -> None:
    mine = Currency("ZZZ", "Test money", 3)
    supported = Currencies([mine, "USD"], fallback="ZZZ")
    assert supported.get("ZZZ") is mine
    assert supported.fallback is mine


@pytest.mark.parametrize(
    ("supported", "fallback", "defaults", "message"),
    [
        (["USD", "QQQ"], "USD", None, "QQQ"),
        (["USD", "USD"], "USD", None, "USD"),
        ([], "USD", None, "at least one"),
        (["USD"], "EUR", None, "EUR"),
        (["USD"], "USD", {"NG": "NGN"}, "NGN"),
        (["USD", "NGN"], "USD", {"ng": "NGN"}, "ng"),
        (["USD", "NGN"], "USD", {"NGA": "NGN"}, "NGA"),
        (["USD", "NGN"], "USD", {"NG": "ngn"}, "ngn"),
    ],
)
def test_a_bad_configuration_is_refused(
    supported: list[str], fallback: str, defaults: dict[str, str] | None, message: str
) -> None:
    with pytest.raises(ConfigurationError, match=message):
        Currencies(supported, fallback=fallback, defaults=defaults)


def test_the_table_is_today_s_list() -> None:
    assert "CUC" not in ISO_4217
    assert "BGN" not in ISO_4217
    assert "EUR" in ISO_4217
    assert len(ISO_4217) == 165


def test_the_arab_accounting_dinar_is_listed() -> None:
    assert ISO_4217["XAD"] == Currency("XAD", "Arab Accounting Dinar", 2)


def test_a_duplicated_table_row_is_refused() -> None:
    with pytest.raises(ValueError, match="USD"):
        _table("USD 2 One\nUSD 2 Two")


def test_a_non_str_country_key_is_a_configuration_error() -> None:
    with pytest.raises(ConfigurationError):
        Currencies(["USD"], fallback="USD", defaults=cast(Any, {1: "USD"}))


def test_a_custom_currency_may_not_contradict_the_table() -> None:
    with pytest.raises(ConfigurationError, match="USD"):
        Currencies([Currency("USD", "US Dollar", 3)], fallback="USD")
    with pytest.raises(ConfigurationError, match="USD"):
        Currencies([Currency("USD", "Not dollars", 2)], fallback="USD")
    same = Currencies([Currency("USD", "US Dollar", 2)], fallback="USD")
    assert same.codes == ("USD",)


def test_codes_and_fallback_are_read_only() -> None:
    supported = mayventory()
    with pytest.raises(AttributeError):
        supported.codes = ()  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(AttributeError):
        supported.fallback = ISO_4217["NGN"]  # pyright: ignore[reportAttributeAccessIssue]
