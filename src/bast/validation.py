"""Input rules shared by every app: pure functions that return problems (`bast.problems.Problem`) and never
raise for bad input, so an action can answer them as `user_errors`. A value of the wrong type, or a bad
`max_length`, is a bug in the app and raises. No database access.

    text, problems = clean_text(name, field="name", label="a name", max_length=80)
    number, problems = clean_phone_number(phone, field="phone")
    email, problems = clean_email(address)

Imports only the standard library and `bast.problems`."""

import ipaddress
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


# ZWNJ and ZWJ are the only format characters (`Cf`) a display value may hold: names in Persian and Indic scripts
# need them, and so do emoji sequences such as a family.
_JOINERS: Final = frozenset(("\u200c", "\u200d"))

# Characters outside the refused categories that show as nothing: the Hangul fillers (counted as letters, `Lo`),
# the combining grapheme joiner and two Khmer vowels Unicode says not to use, and the blank Braille pattern.
_BLANKS: Final = frozenset(map(chr, [0x115F, 0x1160, 0x3164, 0xFFA0, 0x034F, 0x17B4, 0x17B5, 0x2800]))

_REFUSED_CATEGORIES: Final = frozenset(("Cc", "Cs", "Cf", "Co", "Cn", "Zl", "Zp"))

# NFC can shorten text, but never below a quarter of its length: a character's canonical decomposition is at most
# four code points (UAX #15, "maximum expansion factors"). Text longer than this is too long once normalised too.
_NFC_SHRINK: Final = 4


def _check_max_length(max_length: int) -> None:
    if isinstance(max_length, bool) or not isinstance(max_length, int) or max_length < 1:  # pyright: ignore[reportUnnecessaryIsInstance]
        raise ValueError("max_length must be a whole number of at least 1")


def _hidden(char: str) -> bool:
    """Whether `char` is refused in a display value whatever surrounds it."""
    return (unicodedata.category(char) in _REFUSED_CATEGORIES and char not in _JOINERS) or char in _BLANKS


def is_unfit_for_display(text: str, max_length: int) -> bool:
    """Whether `text` is empty, longer than `max_length` code points, or holds a character that is invisible,
    reorders the text or is not a character at all.

    Refused: a control character (`Cc`: NUL, a newline, a tab), a lone surrogate (`Cs`), a line or paragraph
    separator (`Zl`, `Zp`), any format character (`Cf`: the direction controls in `BIDI_CONTROLS`, direction
    marks, zero-width spaces, the BOM, a soft hyphen, tags, and so the England, Scotland and Wales flag emoji)
    except the joiners ZWNJ (U+200C) and ZWJ (U+200D), a private-use character (`Co`), an unassigned code point
    or noncharacter (`Cn`), a Hangul filler (U+115F, U+1160, U+3164, U+FFA0), the combining grapheme joiner
    (U+034F), the Khmer vowels U+17B4 and U+17B5, the blank Braille pattern (U+2800), and text with no letter or
    digit at all. A character newer than the running Python's Unicode database counts as unassigned, so it is
    refused until Python is upgraded.

    Not caught: letters from other scripts that look like Latin ones (a Cyrillic `a`), variation selectors (emoji,
    kanji variants and Mongolian need them), and stacked combining marks, which `max_length` bounds.

    The length is checked first, so an oversized `text` is refused without being scanned. The text is taken as it
    is: `clean_text` normalises it to NFC first. A `max_length` that is not an `int` of at least 1 (a `bool` too)
    raises `ValueError`, because it is a bug in the app."""
    _check_max_length(max_length)
    if not text or len(text) > max_length:
        return True
    return any(_hidden(char) for char in text) or not any(
        unicodedata.category(char)[0] in ("L", "N") for char in text
    )


def clean_text(raw: str, *, field: str, label: str, max_length: int) -> tuple[str, list[Problem]]:
    """Return `(text, problems)` for a required single-line value such as a name: `raw` stripped and normalised to
    NFC, and an `INVALID_INPUT` problem on `field` if it is unfit for display (see `is_unfit_for_display`). The
    length is that of the NFC form, so a decomposed `e` and accent count as one character.

    A `raw` far longer than `max_length` is refused before it is normalised or scanned, and comes back stripped but
    not normalised. A `raw` that is not a `str` raises `TypeError`, and a `max_length` that is not an `int` of at
    least 1 raises `ValueError`: both are bugs in the app."""
    if not isinstance(raw, str):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise TypeError(f"Expected text, got {type(raw).__name__}")
    _check_max_length(max_length)
    text = raw.strip()
    if len(text) <= max_length * _NFC_SHRINK:
        text = unicodedata.normalize("NFC", text)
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


def clean_phone_number(raw: str, *, field: str) -> tuple[str, list[Problem]]:
    """Return `(number, problems)`; the number is in E.164 form (`+442079460958`), and an `INVALID_PHONE_NUMBER`
    problem is on `field`, the input's name as the app's API spells it (`clean_phone_number(raw, field="phone")`).

    The client sends the international form (a `+` and the country code). Only whitespace (anywhere), `-`, `.`
    and round brackets are removed: a non-breaking hyphen, an en dash, a minus sign or square brackets make the
    number invalid. A leading `00` is not read as `+`, and only ASCII digits count:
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


# The address rule of Django 6.1's `django.core.validators.EmailValidator` (BSD-3, Django Software Foundation and
# individual contributors; see bast/auth/COMMON-PASSWORDS-LICENSE), ported with its patterns and flags unchanged.
_EMAIL_MAX_LENGTH: Final = 320
_UNICODE_LETTERS: Final = "\u00a1-\uffff"
_HOSTNAME: Final = r"[a-z" + _UNICODE_LETTERS + r"0-9](?:[a-z" + _UNICODE_LETTERS + r"0-9-]{0,61}[a-z" + _UNICODE_LETTERS + r"0-9])?"
_DOMAIN: Final = r"(?:\.(?!-)[a-z" + _UNICODE_LETTERS + r"0-9-]{1,63}(?<!-))*"
_TLD: Final = r"\.(?!-)(?:[a-z" + _UNICODE_LETTERS + "-]{2,63}" + r"|xn--[a-z0-9]{1,59})(?<!-)"
_EMAIL_USER: Final = re.compile(
    r"(^[-!#$%&'*+/=?^_`{}|~0-9A-Z]+(\.[-!#$%&'*+/=?^_`{}|~0-9A-Z]+)*\Z"
    r'|^"([\001-\010\013\014\016-\037!#-\[\]-\177]|\\[\001-\011\013\014\016-\177])*"\Z)',
    re.IGNORECASE,
)
_EMAIL_DOMAIN: Final = re.compile(r"^" + _HOSTNAME + _DOMAIN + _TLD + r"\Z", re.IGNORECASE)
_EMAIL_LITERAL: Final = re.compile(r"\[([A-F0-9:.]+)\]\Z", re.IGNORECASE)
_EMAIL_DOMAIN_ALLOWLIST: Final = frozenset({"localhost"})
_IPV6_MAX_LENGTH: Final = 39


def _is_ip_address(text: str) -> bool:
    """Django's `validate_ipv46_address`: an IPv4 address, or an IPv6 one of at most 39 characters."""
    try:
        ipaddress.IPv4Address(text)
        return True
    except ValueError:
        pass
    if len(text) > _IPV6_MAX_LENGTH:
        return False
    try:
        ipaddress.IPv6Address(text)
    except ValueError:
        return False
    return True


def _django_accepts_email(value: str) -> bool:
    """Whether Django 6.1's `validate_email` accepts `value`."""
    if not value or "@" not in value or len(value) > _EMAIL_MAX_LENGTH:
        return False
    user, domain = value.rsplit("@", 1)
    if not _EMAIL_USER.match(user):
        return False
    if domain in _EMAIL_DOMAIN_ALLOWLIST or _EMAIL_DOMAIN.match(domain):
        return True
    literal = _EMAIL_LITERAL.match(domain)
    return literal is not None and _is_ip_address(literal[1])


def clean_email(raw: str, *, field: str = "email") -> tuple[str, list[Problem]]:
    """Return `(email, problems)`: `raw` stripped and lower-cased, and an `INVALID_EMAIL` problem on `field` unless
    Bast's default address rule accepts it. That rule needs an ASCII local part (a dot-atom, or a quoted string
    such as `"a b"@x.com`) and a domain that is `localhost`, a hostname whose last label is two or more letters or
    `xn--` punycode (`a@x.com`, `a@bücher.de`; no `a@intranet`, `a@x.c0`, `_`, a label starting or ending with `-`,
    a trailing dot), or an IP literal (`a@[127.0.0.1]`, `a@[::1]`); at most 320 characters. An international domain is
    kept as given, lower-cased, never converted to punycode. The local part must be ASCII once lower-cased, so
    `ſam@x.com` and `ıd@x.com` (U+017F, U+0131, look-alikes of `s` and `i` that a case-insensitive pattern would let
    through) are refused; the Kelvin sign lower-cases to `k` and is accepted.

    This is the rule alone. `auth` uses it as the default address policy (`bast.auth.DefaultAddress`, which an app
    replaces with `Bast(email_policy=...)`) and also asks that an account's address be one the mail module can send
    to, so a quoted local part and an IP literal pass here but are refused there. A `raw` that is not a `str` raises `TypeError`."""
    if not isinstance(raw, str):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise TypeError(f"Expected text, got {type(raw).__name__}")
    email = raw.strip().lower()
    # One departure from Django: its case-insensitive `[A-Z]` lets `ſ` (U+017F) and `ı` (U+0131) into the local
    # part, look-alikes of `s` and `i`. Once lower-cased, the local part must be ASCII.
    if not _django_accepts_email(email) or not email.rpartition("@")[0].isascii():
        return email, [Problem(ErrorCodes.INVALID_EMAIL, "Enter a valid email address.", field)]
    return email, []
