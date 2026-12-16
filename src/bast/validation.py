"""Input rules shared by every app: pure functions that return problems (`bast.problems.Problem`) and never
raise for bad input, so an action can answer them as `user_errors`. No database access.

    text, problems = clean_text(name, field="name", label="a name", max_length=80)
    number, problems = clean_phone_number(phone)

Imports only the standard library and `bast.problems`."""

import re
import unicodedata
from typing import Final

from bast.problems import ErrorCodes, Problem

BIDI_CONTROLS: Final = frozenset(map(chr, [*range(0x202A, 0x202F), *range(0x2066, 0x206A)]))
"""Direction embeddings, overrides and isolates (U+202A-U+202E, U+2066-U+2069): they can make a name display as
something it is not. Built from code points, not written literally, so this file does not itself trip a
trojan-source check."""

MAX_PHONE_LENGTH: Final = 16
"""The longest a phone number can be once cleaned: a `+` and fifteen digits (E.164)."""

_E164: Final = re.compile(r"\+[1-9][0-9]{7,14}", re.ASCII)
_PHONE_SEPARATORS: Final = re.compile(r"[\s\-.()]")


def has_control_or_surrogate(text: str) -> bool:
    """Whether `text` holds a control character (`Cc`: NUL, a newline, a tab) or a lone surrogate (`Cs`).

    PostgreSQL rejects NUL, and a lone surrogate cannot be encoded as UTF-8, so it would fail on its way to the
    database or a password hasher."""
    return any(unicodedata.category(char) in ("Cc", "Cs") for char in text)


def is_unfit_for_display(text: str, max_length: int) -> bool:
    """Whether `text` is empty, longer than `max_length`, or could display as something it is not: it has a
    control character, a line or paragraph separator, a direction control, or no letter or digit at all.

    A joiner (ZWNJ, ZWJ) inside a real name, as Persian and Indic names need, still passes."""
    categories = {unicodedata.category(char) for char in text}
    return (
        not text
        or len(text) > max_length
        or has_control_or_surrogate(text)
        or bool(categories & {"Zl", "Zp"})
        or any(char in BIDI_CONTROLS for char in text)
        or not any(category[0] in ("L", "N") for category in categories)
    )


def clean_text(raw: str, *, field: str, label: str, max_length: int) -> tuple[str, list[Problem]]:
    """Return `(text, problems)` for a required single-line value such as a name: `raw` stripped, and an
    `INVALID_INPUT` problem on `field` if it is unfit for display. A `raw` that is not a `str` raises `TypeError`."""
    if not isinstance(raw, str):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise TypeError(f"Expected text, got {type(raw).__name__}")
    text = raw.strip()
    if is_unfit_for_display(text, max_length):
        return text, [
            Problem(
                ErrorCodes.INVALID_INPUT,
                f"Enter {label} (up to {max_length} characters, with at least one letter or number, "
                "and without line breaks).",
                field,
            )
        ]
    return text, []


def clean_phone_number(raw: str, *, field: str = "phoneNumber") -> tuple[str, list[Problem]]:
    """Return `(number, problems)`; the number is in E.164 form (`+2348012345678`).

    The client sends the international form (a `+` and the country code). Spaces, dashes, dots and brackets, and
    whitespace at either end, are removed. A leading `00` is not read as `+`, and only ASCII digits count:
    full-width and Arabic-Indic digits are refused, not converted. Whether the number exists in its country needs
    a numbering-plan library and is not checked. A `raw` that is not a `str` raises `TypeError`."""
    if not isinstance(raw, str):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise TypeError(f"Expected text, got {type(raw).__name__}")
    number = _PHONE_SEPARATORS.sub("", raw)
    if not _E164.fullmatch(number):
        return number, [
            Problem(
                ErrorCodes.INVALID_PHONE_NUMBER,
                "Enter a phone number in international format, starting with + and the country code.",
                field,
            )
        ]
    return number, []
