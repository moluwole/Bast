"""`bast.validation.clean_email`: Django 6.1's `validate_email` rule, on the stripped, lower-cased address."""

import pytest

from bast.problems import ErrorCodes, Problem
from bast.validation import clean_email

INVALID = [Problem(ErrorCodes.INVALID_EMAIL, "Enter a valid email address.", "email")]


def accepted(raw: str) -> bool:
    return clean_email(raw)[1] == []


def test_a_plain_address_is_stripped_and_lower_cased() -> None:
    assert clean_email("  Ada@Example.COM ") == ("ada@example.com", [])


def test_a_refusal_names_the_field_given() -> None:
    assert clean_email("nope", field="newEmail") == (
        "nope",
        [Problem(ErrorCodes.INVALID_EMAIL, "Enter a valid email address.", "newEmail")],
    )


@pytest.mark.parametrize("raw", ["a@intranet", "a@com"])
def test_the_domain_needs_a_dot(raw: str) -> None:
    assert clean_email(raw) == (raw, INVALID)


def test_localhost_needs_no_dot() -> None:
    assert accepted("a@localhost") and accepted("a@LOCALHOST")


@pytest.mark.parametrize("raw", ["a@-x.com", "a@x-.com", "a@x.-com", "a@x.com-", "a@exa_mple.com", "a@x..com", "a@.x.com"])
def test_labels_are_hostname_labels(raw: str) -> None:
    assert not accepted(raw)


def test_a_label_is_at_most_63_characters() -> None:
    assert accepted(f"a@{'x' * 63}.com")
    assert not accepted(f"a@{'x' * 64}.com")
    assert accepted(f"a@x.{'y' * 63}.com")
    assert not accepted(f"a@x.{'y' * 64}.com")


@pytest.mark.parametrize(("raw", "ok"), [("a@x.c0", False), ("a@x.c", False), ("a@x.co", True), ("a@x.xn--p1ai", True)])
def test_the_top_level_domain_is_letters_or_punycode(raw: str, ok: bool) -> None:
    assert accepted(raw) is ok


def test_a_trailing_dot_is_refused() -> None:
    assert not accepted("a@example.com.")


def test_an_international_domain_is_kept_as_given_lower_cased() -> None:
    assert clean_email("Ada@Bücher.DE") == ("ada@bücher.de", [])
    assert accepted("a@xn--bcher-kva.de")


@pytest.mark.parametrize("raw", ["a@[127.0.0.1]", "a@[::1]", "a@[2001:db8::1]"])
def test_an_ip_literal_is_accepted(raw: str) -> None:
    assert accepted(raw)


@pytest.mark.parametrize("raw", ["a@[127.0.0.256]", "a@[1.2.3]", "a@[IPv6:::1]", "a@[gggg::1]", "a@127.0.0.1"])
def test_a_bad_ip_literal_is_refused(raw: str) -> None:
    assert not accepted(raw)


@pytest.mark.parametrize("raw", ['"ab"@example.com', '"a@b"@example.com', '"a\\"b"@example.com'])
def test_a_quoted_local_part_is_accepted(raw: str) -> None:
    assert accepted(raw)


def test_a_quoted_local_part_holds_no_space() -> None:  # as in Django: the quoted-string class leaves out the space
    assert not accepted('"a b"@example.com')


@pytest.mark.parametrize("raw", ["josé@example.com", "a b@example.com", "a..b@example.com", ".a@example.com", "a.@example.com", "a(b)@example.com"])
def test_the_local_part_is_an_ascii_dot_atom(raw: str) -> None:
    assert not accepted(raw)


def test_the_dot_atom_characters_are_accepted() -> None:
    assert accepted("a.b+tag!#$%&'*/=?^_`{|}~-@example.com")


@pytest.mark.parametrize("raw", ["", "   ", "example.com", "@example.com", "a@", "a@b@example.com"])
def test_an_address_needs_one_unquoted_at_with_both_sides(raw: str) -> None:
    assert not accepted(raw)


def test_at_most_320_characters() -> None:
    local = "a" * 64
    domain = ".".join(["b" * 63] * 3) + ".com"
    fits = f"{local}@{domain}"
    assert len(fits) <= 320 and accepted(fits)
    too_long = f"{'a' * 301}@{'b' * 15}.com"
    assert len(too_long) > 320 and not accepted(too_long)


def test_text_is_required() -> None:
    with pytest.raises(TypeError):
        clean_email(None)  # type: ignore[arg-type]


@pytest.mark.parametrize("raw", ["ſam@x.com", "ıd@x.com"])
def test_a_local_part_that_is_not_ascii_once_lower_cased_is_refused(raw: str) -> None:
    # A deliberate departure from Django, whose case-insensitive [A-Z] lets U+017F and U+0131 through.
    assert clean_email(raw) == (raw, INVALID)


def test_the_kelvin_sign_lower_cases_to_ascii_and_is_accepted() -> None:
    assert clean_email("\u212aim@x.com") == ("kim@x.com", [])
