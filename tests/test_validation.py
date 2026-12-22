"""`bast.validation` and `Currencies.clean`: the shared input rules, pure functions that return problems."""

import time
import unicodedata
from pathlib import Path

import pytest

from bast.money import Currencies
from bast.problems import ErrorCodes
from bast.validation import _NFC_SHRINK  # pyright: ignore[reportPrivateUsage]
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
    assert clean("\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645")[1] == []  # ZWNJ between letters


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
        "line sep\u2028here",
        "para sep\u2029here",
        "\u202eevil",
        "\u2066isolate",
        "\u200b\u200b",  # invisible only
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


# Invisible or unassigned characters, refused wherever they are. ZWNJ and ZWJ are the only format characters
# allowed. U+0378 is unassigned in the Unicode database of the running Python.
INVISIBLE = [
    "\u200b",  # zero width space
    "\u200e",  # left-to-right mark
    "\u200f",  # right-to-left mark
    "\u061c",  # Arabic letter mark
    "\u2060",  # word joiner
    "\ufeff",  # zero width no-break space (BOM)
    "\u00ad",  # soft hyphen
    "\u2062",  # invisible times
    "\u180e",  # Mongolian vowel separator
    "\ufff9",  # interlinear annotation anchor
    "\U000e0041",  # tag Latin capital A
    "\ue000",  # private use
    "\uffff",  # noncharacter
    "\u0378",  # unassigned
]
HANGUL_FILLERS = ["\u115f", "\u1160", "\u3164", "\uffa0"]
# Marks Unicode says not to use, and the blank Braille pattern: they show as nothing.
BLANK_MARKS = [
    "\u034f",  # combining grapheme joiner
    "\u17b4",  # Khmer vowel inherent aq
    "\u17b5",  # Khmer vowel inherent aa
    "\u2800",  # Braille pattern blank
]


@pytest.mark.parametrize("char", INVISIBLE + HANGUL_FILLERS + BLANK_MARKS)
def test_clean_text_refuses_an_invisible_character_inside_text(char: str) -> None:
    text, problems = clean(f"Ada{char}Lovelace")
    assert text == f"Ada{char}Lovelace"
    assert [(p.code, p.field) for p in problems] == [(ErrorCodes.INVALID_INPUT, "name")]


@pytest.mark.parametrize("char", INVISIBLE + HANGUL_FILLERS + BLANK_MARKS)
def test_clean_text_refuses_an_invisible_character_alone(char: str) -> None:
    assert [p.code for p in clean(char)[1]] == [ErrorCodes.INVALID_INPUT]


def test_is_unfit_for_display_refuses_a_format_character() -> None:
    assert is_unfit_for_display("Ada\u200bLovelace", 20)
    assert is_unfit_for_display("Ada\u3164", 20)


@pytest.mark.parametrize(
    "text",
    [
        "Ada \u2764\ufe0f",  # emoji presentation selector
        "\u845b\U000e0100",  # a kanji with an ideographic variation selector
        "\u1820\u180b",  # Mongolian with a free variation selector
    ],
)
def test_clean_text_accepts_a_variation_selector(text: str) -> None:
    assert clean(text)[1] == []


def test_a_subdivision_flag_is_refused_because_it_uses_tag_characters() -> None:
    england = "\U0001f3f4\U000e0067\U000e0062\U000e0065\U000e006e\U000e0067\U000e007f"
    assert [p.code for p in clean(f"Ada {england}")[1]] == [ErrorCodes.INVALID_INPUT]


def test_clean_text_accepts_an_emoji_joined_with_zwj_beside_a_letter() -> None:
    family = "\U0001f468\u200d\U0001f469\u200d\U0001f467"
    assert clean(f"Ada {family}") == (f"Ada {family}", [])


def test_clean_text_returns_nfc_and_counts_its_length() -> None:
    decomposed = "e\u0301" * 10  # twenty code points, ten characters once composed
    assert clean(decomposed, max_length=10) == ("\u00e9" * 10, [])
    assert clean("  Zoe\u0308  ") == ("Zo\u00eb", [])


def test_clean_text_normalises_before_it_checks_the_length() -> None:
    text, problems = clean("e\u0301" * 11, max_length=10)
    assert text == "\u00e9" * 11
    assert [p.code for p in problems] == [ErrorCodes.INVALID_INPUT]


def test_the_longest_decomposition_still_fits_the_length_bound() -> None:
    longest = unicodedata.normalize("NFD", "\u1f82")  # four code points: alpha and three marks
    assert len(longest) == _NFC_SHRINK
    assert clean(longest * 10, max_length=10) == ("\u1f82" * 10, [])
    _, problems = clean(longest * 11, max_length=10)
    assert [p.code for p in problems] == [ErrorCodes.INVALID_INPUT]


def test_no_character_decomposes_to_more_than_the_length_bound() -> None:
    started = time.perf_counter()
    longer = [
        f"U+{point:04X}"
        for point in range(0x110000)
        if not 0xD800 <= point <= 0xDFFF
        and unicodedata.decomposition(chr(point))
        and len(unicodedata.normalize("NFD", chr(point))) > _NFC_SHRINK
    ]
    assert longer == []
    assert time.perf_counter() - started < 2


@pytest.mark.parametrize("raw", ["x" * 10_000_000, "e\u0301" * 5_000_000, "\u200b" * 10_000_000])
def test_clean_text_refuses_a_huge_input_without_scanning_it(raw: str) -> None:
    started = time.perf_counter()
    _, problems = clean(raw, max_length=80)
    elapsed = time.perf_counter() - started
    assert [p.code for p in problems] == [ErrorCodes.INVALID_INPUT]
    assert elapsed < 0.05


@pytest.mark.parametrize("max_length", [0, -1, True, False, 1.5, "10", None])
def test_a_bad_max_length_is_an_app_bug(max_length: object) -> None:
    with pytest.raises(ValueError):
        clean_text("Ada", field="name", label="a name", max_length=max_length)  # pyright: ignore[reportArgumentType]
    with pytest.raises(ValueError):
        is_unfit_for_display("Ada", max_length)  # pyright: ignore[reportArgumentType]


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
    assert clean_phone_number(raw, field="phone") == (expected, [])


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
        "\uff0b\uff12\uff13\uff14\uff18\uff10\uff11\uff12\uff13\uff14\uff15\uff16\uff17\uff18",  # full-width
        "+\u0662\u0663\u0664\u0668\u0660\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668",  # Arabic-Indic
        "+234801\u0662345678",  # one Arabic-Indic digit among ASCII ones
        "+234\u2011801\u20112345678",  # non-breaking hyphens
        "+234\u2013801\u20132345678",  # en dashes
        "+234\u2212801\u22122345678",  # minus signs
        "+234[801]2345678",  # square brackets
    ],
)
def test_clean_phone_number_refuses_what_is_not_e164(raw: str) -> None:
    number, problems = clean_phone_number(raw, field="phoneNumber")
    assert [p.code for p in problems] == [ErrorCodes.INVALID_PHONE_NUMBER]
    assert problems[0].field == "phoneNumber"
    assert "international format" in problems[0].message
    assert " " not in number


def test_a_refused_phone_s_message_does_not_contain_the_input() -> None:
    _, problems = clean_phone_number("+23480abc5678secret", field="phone")
    assert "abc5678secret" not in problems[0].message
    assert "+23480" not in problems[0].message


def test_clean_phone_number_names_the_field_the_caller_gives() -> None:
    _, problems = clean_phone_number("nope", field="phone")
    assert problems[0].field == "phone"


def test_clean_phone_number_needs_the_field_it_reports_on() -> None:
    """No default field name: the caller names its own input, in whatever case its API uses."""
    with pytest.raises(TypeError, match="field"):
        clean_phone_number("+2348012345678")  # pyright: ignore[reportCallIssue]


def test_the_longest_phone_is_sixteen_characters() -> None:
    assert MAX_PHONE_LENGTH == 16


def test_clean_phone_number_refuses_a_value_that_is_not_text() -> None:
    with pytest.raises(TypeError):
        clean_phone_number(None, field="phone")  # pyright: ignore[reportArgumentType]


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


# --- the sources hold no invisible characters ----------------------------------------------------------------

REPO = Path(__file__).resolve().parents[1]


def test_the_sources_hold_no_invisible_characters() -> None:
    found = [
        f"{path.name}: U+{ord(char):04X}"
        for path in (
            REPO / "src/bast/validation.py",
            REPO / "src/bast/money.py",
            Path(__file__),
            REPO / "tests/test_money.py",
        )
        for char in path.read_text(encoding="utf-8")
        if unicodedata.category(char) in ("Cf", "Zl", "Zp", "Cc") and char != "\n"
    ]
    assert found == []


def test_clean_phone_number_strips_a_no_break_space_and_a_crlf_as_separators() -> None:
    assert clean_phone_number("+234\u00a0801\u00a02345678\r\n", field="phone") == ("+2348012345678", [])
