import pytest
from starlette.datastructures import Headers

from bast._client import address_bucket, client_address, parse_trusted

TEN = parse_trusted("10.0.0.0/8")


def test_no_trusted_uses_peer() -> None:
    assert client_address("9.9.9.9", {"x-forwarded-for": "1.2.3.4"}, ()) == "9.9.9.9"


def test_spoofed_header_ignored() -> None:
    assert client_address("9.9.9.9", {"x-forwarded-for": "1.2.3.4"}, TEN) == "9.9.9.9"


def test_peer_not_an_ip_is_returned_unchanged() -> None:
    assert client_address("testclient", {"x-forwarded-for": "1.2.3.4"}, TEN) == "testclient"
    assert client_address(None, {"x-forwarded-for": "1.2.3.4"}, TEN) is None


def test_trusted_peer_without_header_is_the_peer() -> None:
    assert client_address("10.0.0.5", {}, TEN) == "10.0.0.5"


def test_rightmost_untrusted_wins() -> None:
    headers = {"x-forwarded-for": "6.6.6.6, 1.2.3.4, 10.0.0.9"}
    assert client_address("10.0.0.5", headers, TEN) == "1.2.3.4"


def test_all_trusted_leftmost() -> None:
    assert client_address("10.0.0.5", {"x-forwarded-for": "10.0.0.1, 10.0.0.9"}, TEN) == "10.0.0.1"


def test_malformed_stops_walk() -> None:
    headers = {"x-forwarded-for": "1.2.3.4, garbage, 10.0.0.9"}
    assert client_address("10.0.0.5", headers, TEN) == "10.0.0.9"
    assert client_address("10.0.0.5", {"x-forwarded-for": "garbage"}, TEN) == "10.0.0.5"
    assert client_address("10.0.0.5", {"x-forwarded-for": "1.2.3.4,"}, TEN) == "10.0.0.5"


def test_every_copy_of_the_header_is_walked() -> None:
    headers = Headers(raw=[(b"x-forwarded-for", b"6.6.6.6"), (b"x-forwarded-for", b"1.2.3.4, 10.0.0.9")])
    assert client_address("10.0.0.5", headers, TEN) == "1.2.3.4"


def test_header_name_is_case_insensitive() -> None:
    assert client_address("10.0.0.5", {"X-Forwarded-For": "1.2.3.4"}, TEN) == "1.2.3.4"


def test_result_is_normalized() -> None:
    trusted = parse_trusted("::1")
    assert client_address("::1", {"x-forwarded-for": "2001:DB8:0::1"}, trusted) == "2001:db8::1"


def test_ipv6_grouped_by_64() -> None:
    assert address_bucket("2001:db8::1") == address_bucket("2001:db8::ffff") == "2001:db8::/64"
    assert address_bucket("2001:db8:0:1::1") == "2001:db8:0:1::/64"
    assert address_bucket("2001:db8:1:2::5") == "2001:db8:1:2::/64"


def test_mapped_ipv4() -> None:
    assert address_bucket("::ffff:1.2.3.4") == "1.2.3.4"


def test_ipv4_and_non_ip_are_themselves() -> None:
    assert address_bucket("1.2.3.4") == "1.2.3.4"
    assert address_bucket("testclient") == "testclient"


def test_none_is_unknown() -> None:
    assert address_bucket(None) == "unknown"


def test_parse_trusted() -> None:
    nets = parse_trusted(" 10.0.0.1 , 192.168.1.5/16, ::1 ,")
    assert [str(n) for n in nets] == ["10.0.0.1/32", "192.168.0.0/16", "::1/128"]
    assert parse_trusted("") == ()


@pytest.mark.parametrize("value", ["nonsense", "10.0.0.0/33", "10.0.0.1, bad"])
def test_parse_trusted_rejects_garbage(value: str) -> None:
    with pytest.raises(ValueError, match="nonsense|10.0.0.0/33|bad"):
        parse_trusted(value)
