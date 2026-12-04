"""`bast._address.check_address` gives the same answer on every Python: the stdlib's address parser is
lenient on older 3.12 patch releases (3.12.3, Ubuntu 24.04's system Python) and strict later, so the
rule must not lean on which one is installed."""

import random
from collections.abc import Iterable
from email._parseaddr import AddressList  # pyright: ignore[reportPrivateUsage]

import pytest

from bast import _address
from bast._address import check_address


def lenient_getaddresses(fieldvalues: Iterable[str]) -> list[tuple[str, str]]:
    """`email.utils.getaddresses` as CPython 3.12.3 has it: the legacy parser with no strict checks."""
    return AddressList(", ".join(fieldvalues)).addresslist


@pytest.fixture(params=["installed", "lenient"])
def parser(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """Each test runs against this interpreter's parser and against 3.12.3's lenient one."""
    if request.param == "lenient":
        monkeypatch.setattr(_address, "getaddresses", lenient_getaddresses)
    return request.param


DOMAIN_LITERALS = ["user@[127.0.0.1]", "a@[IPv6:::1]", "a@[1.2.3.4", '"a[b"@x.com']


@pytest.mark.parametrize("bare", [True, False])
@pytest.mark.parametrize("address", DOMAIN_LITERALS)
def test_an_address_with_a_bracket_is_refused(parser: str, address: str, bare: bool) -> None:
    with pytest.raises(ValueError, match="not a valid address") as info:
        check_address("The sender", address, bare=bare)
    assert address not in str(info.value)


def test_a_named_domain_literal_is_refused(parser: str) -> None:
    with pytest.raises(ValueError, match="not a valid address"):
        check_address("The sender", "Name <a@[1.2.3.4]>")


REFUSED = [
    "shop@", "Shop <shop@>", "@example.com", "shop.example.com", "notanaddress", "a@x.com, b@y.com", "a@x.com,",
    "Name <a@x.com> <b@y.com>", "a@x.com>", "a@b]", "a;b@x.com", "a,b@x.com", "a@b@c.com", "a@ x.com", "<>", "Name <>",
    "Name a@x.com>", "x@\"y\"", "",
]
ACCEPTED = ["a@x.com", "<a@x.com>", "Shop <shop@example.com>", '"Shop, Inc." <shop@example.com>', "Zoë <zoe@münchen.de>", "a+tag@x.com"]


@pytest.mark.parametrize("address", REFUSED)
def test_malformed_addresses_are_refused_by_either_parser(parser: str, address: str) -> None:
    with pytest.raises(ValueError, match="not a valid address"):
        check_address("The sender", address)


@pytest.mark.parametrize("address", ACCEPTED)
def test_valid_addresses_are_accepted_by_either_parser(parser: str, address: str) -> None:
    check_address("The sender", address)


# Inputs 3.12.3's lenient parser let through and the strict one refuses: specials in a bare addr-spec, and an
# unquoted display name holding a special (":", ",", "(", ...). The rule states both, so every Python agrees.
@pytest.mark.parametrize("address", ['x.com\\"("q":"a@b.com', 'a"b@x.com', "a(b)@x.com", "a:b@x.com", "a\\b@x.com", "a<b@x.com"])
def test_a_special_character_in_a_bare_address_is_refused(parser: str, address: str) -> None:
    with pytest.raises(ValueError, match="not a valid address"):
        check_address("An email address", address, bare=True)


@pytest.mark.parametrize(
    "address",
    [":)<c@d.com>", ".:)<c@d.com>", " :,<c@d.com>", "(,>)<c@d.com>", '"q"<c@d.com>(<c@d.com>', '/\\"S, I." `<c@d.com>',
     ".:,?&aName <c@d.com>", "Shop, Inc. <shop@example.com>", "Shop; Inc <shop@example.com>", "a@b <c@d.com>"],
)
def test_an_unquoted_special_in_a_display_name_is_refused(parser: str, address: str) -> None:
    with pytest.raises(ValueError, match="not a valid address"):
        check_address("The sender", address)


@pytest.mark.parametrize("address", ['"Shop, Inc." <shop@example.com>', '"a (b): c" <c@d.com>', "Ada L. <ada@mail.example.co.uk>", "Shop-1 <c@d.com>"])
def test_a_quoted_or_plain_display_name_is_accepted(parser: str, address: str) -> None:
    check_address("The sender", address)


def _verdicts(values: list[str]) -> list[str]:
    verdicts: list[str] = []
    for value in values:
        for bare in (False, True):
            try:
                check_address("x", value, bare=bare)
                verdicts.append("accept")
            except ValueError:
                verdicts.append("refuse")
    return verdicts


def test_the_installed_parser_and_3_12_3s_agree_on_a_generated_corpus(monkeypatch: pytest.MonkeyPatch) -> None:
    rnd = random.Random(7)
    alphabet = [*'ab@.<>"(),;:[]\\ ', "x.com", "a@b.com", "<c@d.com>", '"q"', "Name "]
    corpus = sorted({"".join(rnd.choice(alphabet) for _ in range(rnd.randint(1, 9))) for _ in range(30000)})
    installed = _verdicts(corpus)
    monkeypatch.setattr(_address, "getaddresses", lenient_getaddresses)
    lenient = _verdicts(corpus)
    differ = [value for value, a, b in zip([v for v in corpus for _ in (0, 1)], installed, lenient, strict=True) if a != b]
    assert differ == []
