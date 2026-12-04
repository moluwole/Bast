"""`bast._address.check_address` gives the same answer on every Python: the stdlib's address parser is
lenient on older 3.12 patch releases (3.12.3, Ubuntu 24.04's system Python) and strict later, so the
rule must not lean on which one is installed."""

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
