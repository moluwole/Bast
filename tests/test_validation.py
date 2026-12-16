"""`bast.validation` and `Currencies.clean`: the shared input rules, pure functions that return problems."""

import pytest

from bast.money import Currencies
from bast.problems import ErrorCodes
from bast.validation import (
    BIDI_CONTROLS,
    MAX_PHONE_LENGTH,
    clean_phone_number,
    clean_text,
    has_control_or_surrogate,
    is_unfit_for_display,
)


def clean(raw: str, max_length: int = 20):
    return clean_text(raw, field="name", label="a name", max_length=max_length)


def test_clean_text_strips_and_accepts_a_name() -> None:
    assert clean("  Ada Lovelace  ") == ("Ada Lovelace", [])


def test_clean_text_accepts_joiners_inside_a_real_name() -> None:
    assert clean("می‌خواهم")[1] == []  # ZWNJ between letters


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "x" * 21,
        "line\nbreak",
        "tab\there",
        "nul\x00byte",
        "lone\ud800surrogate",
        "line sep here",
        "para sep here",
        "‮evil",
        "⁦isolate",
        "​​",  # invisible only
        "!!!",  # punctuation only
    ],
)
def test_clean_text_refuses_text_that_cannot_be_shown_safely(raw: str) -> None:
    text, problems = clean(raw)
    assert text == raw.strip()
    assert [p.code for p in problems] == [ErrorCodes.INVALID_INPUT]
    assert problems[0].field == "name"
    assert "Enter a name" in problems[0].message
    assert "up to 20 characters" in problems[0].message


def test_clean_text_allows_exactly_the_maximum_length() -> None:
    assert clean("x" * 20)[1] == []


def test_a_digit_alone_is_enough() -> None:
    assert clean("7")[1] == []


def test_clean_text_refuses_a_value_that_is_not_text() -> None:
    with pytest.raises(TypeError):
        clean_text(None, field="name", label="a name", max_length=20)  # pyright: ignore[reportArgumentType]


def test_bidi_controls_are_exactly_the_embedding_override_and_isolate_points() -> None:
    assert BIDI_CONTROLS == frozenset(
        map(chr, [0x202A, 0x202B, 0x202C, 0x202D, 0x202E, 0x2066, 0x2067, 0x2068, 0x2069])
    )


def test_has_control_or_surrogate() -> None:
    assert has_control_or_surrogate("a\nb")
    assert has_control_or_surrogate("a\x00b")
    assert has_control_or_surrogate("a\ud800b")
    assert not has_control_or_surrogate("plain text")


def test_is_unfit_for_display_lets_a_caller_pick_the_length() -> None:
    assert is_unfit_for_display("abcd", 3)
    assert not is_unfit_for_display("abc", 3)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("+2348012345678", "+2348012345678"),
        ("+234 (801) 234-5678", "+2348012345678"),
        ("+1.415.555.2671", "+14155552671"),
        ("+12345678", "+12345678"),  # eight digits: the shortest accepted
        ("+123456789012345", "+123456789012345"),  # fifteen: the longest
        ("+2348012345678\n", "+2348012345678"),  # trailing whitespace is a separator
        ("  +2348012345678\t", "+2348012345678"),
    ],
)
def test_clean_phone_number_returns_e164_without_separators(raw: str, expected: str) -> None:
    assert clean_phone_number(raw) == (expected, [])


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "08012345678",
        "002348012345678",
        "+0123456789",
        "+1234567",
        "+1234567890123456",
        "+23480abc5678",
        "2348012345678",
        "＋２３４８０１２３４５６７８",  # full-width
        "+٢٣٤٨٠١٢٣٤٥٦٧٨",  # Arabic-Indic
        "+234801٢345678",  # one Arabic-Indic digit among ASCII ones
    ],
)
def test_clean_phone_number_refuses_what_is_not_e164(raw: str) -> None:
    number, problems = clean_phone_number(raw)
    assert [p.code for p in problems] == [ErrorCodes.INVALID_PHONE_NUMBER]
    assert problems[0].field == "phoneNumber"
    assert "international format" in problems[0].message
    assert " " not in number


def test_a_refused_phone_s_message_does_not_contain_the_input() -> None:
    _, problems = clean_phone_number("+23480abc5678secret")
    assert "abc5678secret" not in problems[0].message
    assert "+23480" not in problems[0].message


def test_clean_phone_number_names_the_field_the_caller_gives() -> None:
    _, problems = clean_phone_number("nope", field="phone")
    assert problems[0].field == "phone"


def test_the_longest_phone_is_sixteen_characters() -> None:
    assert MAX_PHONE_LENGTH == 16


def test_clean_phone_number_refuses_a_value_that_is_not_text() -> None:
    with pytest.raises(TypeError):
        clean_phone_number(None)  # pyright: ignore[reportArgumentType]


# --- Currencies.clean ---------------------------------------------------------------------------------------

CURRENCIES = Currencies(["NGN", "USD"], fallback="USD")


def test_currencies_clean_returns_a_supported_code_unchanged() -> None:
    assert CURRENCIES.clean("NGN") == ("NGN", [])


@pytest.mark.parametrize("raw", ["GBP", "ngn", " NGN", "NGN ", ""])
def test_currencies_clean_refuses_an_unsupported_code(raw: str) -> None:
    text, problems = CURRENCIES.clean(raw)
    assert text == raw
    assert [(p.code, p.message, p.field) for p in problems] == [
        (ErrorCodes.INVALID_INPUT, "Choose a supported currency.", "currency")
    ]


@pytest.mark.parametrize("raw", [None, 1, b"NGN", ["NGN"]])
def test_currencies_clean_answers_a_value_that_is_not_text_with_a_problem(raw: object) -> None:
    text, problems = CURRENCIES.clean(raw)
    assert text == ""
    assert [p.code for p in problems] == [ErrorCodes.INVALID_INPUT]


def test_currencies_clean_names_the_field_the_caller_gives() -> None:
    assert CURRENCIES.clean("GBP", field="price_currency")[1][0].field == "price_currency"
