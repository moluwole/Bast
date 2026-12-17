"""`bast.money`: money is held as exact integer minor units (cents, pence, yen), never as a float, and
the ISO 4217 table says how many decimal places each currency has."""

import time
from decimal import Decimal, Inexact, InvalidOperation, Overflow, Rounded, localcontext
from typing import Any, cast

import pytest

from bast.errors import ConfigurationError
from bast.money import _table  # pyright: ignore[reportPrivateUsage]
from bast.money import (
    ISO_4217,
    MINOR_UNITS_MAX,
    Currencies,
    Currency,
    clean_amount,
    currency,
    from_minor,
    to_minor,
)
from bast.problems import ErrorCodes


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


@pytest.mark.parametrize("amount", [10**100000, -(10**100000)], ids=["positive", "negative"])
def test_a_huge_int_fails_fast(amount: int) -> None:
    started = time.perf_counter()
    with pytest.raises(ValueError, match="amount is too large"):
        to_minor(amount, "USD")
    assert time.perf_counter() - started < 0.05


def test_the_int_bound_counts_the_currency_s_places() -> None:
    assert to_minor(MINOR_UNITS_MAX // 100, "USD") == MINOR_UNITS_MAX // 100 * 100
    with pytest.raises(ValueError, match="amount is too large"):
        to_minor(MINOR_UNITS_MAX // 100 + 1, "USD")
    assert to_minor(MINOR_UNITS_MAX, "JPY") == MINOR_UNITS_MAX
    assert to_minor(-MINOR_UNITS_MAX, "JPY") == -MINOR_UNITS_MAX
    with pytest.raises(ValueError, match="amount is too large"):
        to_minor(MINOR_UNITS_MAX + 1, "JPY")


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
    [("usd", 2), ("US", 2), ("USDD", 2), ("U1D", 2), ("", 2), ("\u00dcSD", 2), ("USD", 5), ("USD", -1), ("USD", True), ("USD", 1.0)],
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


def test_the_fallback_and_defaults_may_be_currency_objects() -> None:
    mine = Currency("ZZZ", "Test money", 3)
    supported = Currencies(
        ["NGN", "USD", mine], fallback=ISO_4217["USD"], defaults={"NG": ISO_4217["NGN"], "ZZ": mine, "US": "USD"}
    )
    assert supported.fallback is ISO_4217["USD"]
    assert supported.default_for("NG") is ISO_4217["NGN"]
    assert supported.default_for("ZZ") is mine
    assert supported.default_for("US") is ISO_4217["USD"]


@pytest.mark.parametrize(
    ("fallback", "defaults", "message"),
    [
        (ISO_4217["EUR"], None, "EUR"),
        ("USD", {"FR": ISO_4217["EUR"]}, "EUR"),
        (Currency("USD", "US Dollar", 3), None, "USD"),
        ("USD", {"US": Currency("USD", "Other dollars", 2)}, "USD"),
    ],
)
def test_a_currency_object_must_be_one_that_is_supported(
    fallback: str | Currency, defaults: dict[str, str | Currency] | None, message: str
) -> None:
    with pytest.raises(ConfigurationError, match=message):
        Currencies(["USD", "NGN"], fallback=fallback, defaults=defaults)


def test_one_string_is_not_a_list_of_currencies() -> None:
    with pytest.raises(ConfigurationError, match="supported must be a list of currencies, not one string"):
        Currencies("USD", fallback="USD")


@pytest.mark.parametrize("supported", [None, 840, b"USD", bytearray(b"USD")])
def test_supported_that_is_not_a_list_is_a_configuration_error(supported: object) -> None:
    with pytest.raises(ConfigurationError, match="supported"):
        Currencies(cast(Any, supported), fallback="USD")


@pytest.mark.parametrize("supported", [{"USD"}, frozenset({"USD"})])
def test_supported_must_have_an_order(supported: object) -> None:
    with pytest.raises(ConfigurationError, match="supported must be an ordered list"):
        Currencies(cast(Any, supported), fallback="USD")


@pytest.mark.parametrize("defaults", [[("US", "USD")], "US", 1, {"US"}])
def test_defaults_that_are_not_a_mapping_are_a_configuration_error(defaults: object) -> None:
    with pytest.raises(ConfigurationError, match="defaults"):
        Currencies(["USD"], fallback="USD", defaults=cast(Any, defaults))


@pytest.mark.parametrize("value", [["USD"], {"USD"}, 840, None, b"USD"])
def test_a_default_that_is_not_a_code_is_a_configuration_error(value: object) -> None:
    with pytest.raises(ConfigurationError):
        Currencies(["USD"], fallback="USD", defaults=cast(Any, {"US": value}))


@pytest.mark.parametrize("fallback", [["USD"], 840, None])
def test_a_fallback_that_is_not_a_code_is_a_configuration_error(fallback: object) -> None:
    with pytest.raises(ConfigurationError):
        Currencies(["USD"], fallback=cast(Any, fallback))


@pytest.mark.parametrize("country", [["NG"], {"NG": 1}, 5, b"NG", ISO_4217["NGN"]])
def test_default_for_a_value_that_is_not_text_is_the_fallback(country: object) -> None:
    assert mayventory().default_for(cast(Any, country)).code == "USD"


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


# --- clean_amount: a client's decimal string --------------------------------------------------------------------

AS_TEXT = 'Enter the amount as text, such as "12.50".'
AN_AMOUNT = 'Enter an amount, such as "12.50".'


def problem_of(raw: object, code: str | Currency = "USD", **options: Any) -> tuple[str, str, str | None]:
    minor, problems = clean_amount(raw, code, **options)
    assert minor is None
    assert len(problems) == 1
    return problems[0].code, problems[0].message, problems[0].field


@pytest.mark.parametrize(
    ("raw", "code", "expected"),
    [
        ("12.50", "USD", 1250),
        ("12.5", "USD", 1250),
        ("12", "USD", 1200),
        ("  12.34  ", "USD", 1234),
        ("+3", "USD", 300),
        ("0", "USD", 0),
        ("-0", "USD", 0),
        ("-0.00", "USD", 0),
        ("007.10", "USD", 710),
        ("12.500", "USD", 1250),
        ("500", "JPY", 500),
        ("500.000", "JPY", 500),
        ("1.234", "KWD", 1234),
        ("0.0001", "CLF", 1),
        ("99999999999999.99", "USD", 9999999999999999),
        ("92233720368547758.07", "USD", MINOR_UNITS_MAX),
    ],
)
def test_clean_amount_reads_a_decimal_string_exactly(raw: str, code: str, expected: int) -> None:
    assert clean_amount(raw, code) == (expected, [])


def test_clean_amount_takes_a_currency_object() -> None:
    assert clean_amount("1.234", Currency("ZZZ", "Test money", 3)) == (1234, [])


@pytest.mark.parametrize("raw", [12.5, 1250, Decimal("12.50"), None, True, b"12.50", ["12.50"]])
def test_clean_amount_refuses_a_value_that_is_not_text(raw: object) -> None:
    assert problem_of(raw) == (ErrorCodes.INVALID_INPUT, AS_TEXT, "amount")


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "1e3",
        "1E3",
        "NaN",
        "nan",
        "Infinity",
        "-Infinity",
        "inf",
        "1_000",
        "1,000",
        ".5",
        "5.",
        "--5",
        "+-5",
        "1.2.3",
        "12 50",
        "$12",
        "0x10",
        "\uff11\uff12",  # full-width digits
        "\u0661\u0662",  # Arabic-Indic digits
        "1" * 65,
        "0" * 63 + "12",
    ],
)
def test_clean_amount_refuses_text_that_is_not_a_plain_decimal(raw: str) -> None:
    assert problem_of(raw) == (ErrorCodes.INVALID_INPUT, AN_AMOUNT, "amount")


def test_clean_amount_reads_up_to_sixty_four_characters() -> None:
    assert clean_amount("0" * 62 + "12", "USD") == (1200, [])


@pytest.mark.parametrize(
    ("raw", "code", "message"),
    [
        ("12.345", "USD", "Enter at most 2 decimal places for USD."),
        ("1.2345", "KWD", "Enter at most 3 decimal places for KWD."),
        ("0.00001", "CLF", "Enter at most 4 decimal places for CLF."),
        ("12.5", "JPY", "Enter a whole amount for JPY."),
        ("12.01", "JPY", "Enter a whole amount for JPY."),
    ],
)
def test_clean_amount_refuses_more_places_than_the_currency_has(raw: str, code: str, message: str) -> None:
    assert problem_of(raw, code) == (ErrorCodes.INVALID_INPUT, message, "amount")


@pytest.mark.parametrize("raw", ["92233720368547758.08", "9" * 64])
def test_clean_amount_refuses_an_amount_too_large(raw: str) -> None:
    assert problem_of(raw) == (ErrorCodes.INVALID_INPUT, "Enter a smaller amount.", "amount")
    assert problem_of(f"-{raw}"[:64], allow_negative=True) == (
        ErrorCodes.INVALID_INPUT,
        "Enter an amount nearer zero.",
        "amount",
    )


@pytest.mark.parametrize("raw", ["-92233720368547758.08", "-" + "9" * 63, "-1", "-0.01"])
def test_a_negative_amount_is_refused_as_negative_before_its_size(raw: str) -> None:
    assert problem_of(raw) == (ErrorCodes.INVALID_INPUT, "Enter an amount that is not negative.", "amount")


def test_clean_amount_refuses_a_negative_amount_unless_allowed() -> None:
    assert problem_of("-12.50") == (ErrorCodes.INVALID_INPUT, "Enter an amount that is not negative.", "amount")
    assert clean_amount("-12.50", "USD", allow_negative=True) == (-1250, [])


def test_clean_amount_names_the_field_the_caller_gives() -> None:
    for raw in (12, "x", "1.234", "-1", "9" * 30):
        assert problem_of(raw, field="price")[2] == "price"


def test_a_refused_amount_s_message_does_not_contain_the_input() -> None:
    for raw in ("12.345secret", "123456789.123", "-987654321", "9" * 40):
        _, message, _ = problem_of(raw)
        assert raw not in message
        assert raw.strip("-")[:6] not in message


@pytest.mark.parametrize("code", ["XXX", "usd", ""])
def test_clean_amount_with_an_unknown_currency_is_an_app_bug(code: str) -> None:
    with pytest.raises(ValueError, match="Unknown currency"):
        clean_amount("12.50", code)
    with pytest.raises(ValueError, match="Unknown currency"):
        clean_amount(12.5, code)
