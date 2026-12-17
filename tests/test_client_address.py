import re

import pytest
from starlette.datastructures import Headers

from bast._client import MAX_HOPS, MAX_PEER_LENGTH, ClientAddresses, address_bucket, client_address, parse_trusted
from bast.audit import CLIENT_ADDRESS_LENGTH
from bast.settings import Settings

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


@pytest.mark.parametrize(
    ("value", "bad"),
    [("nonsense", "nonsense"), ("10.0.0.0/33", "10.0.0.0/33"), ("10.0.0.1, bad", "bad")],
)
def test_parse_trusted_rejects_garbage(value: str, bad: str) -> None:
    with pytest.raises(ValueError, match=re.escape(repr(bad))):
        parse_trusted(value)


def test_mapped_trusted_network_is_read_as_ipv4() -> None:
    assert [str(n) for n in parse_trusted("::ffff:10.0.0.1")] == ["10.0.0.1/32"]
    assert [str(n) for n in parse_trusted("::ffff:10.0.0.0/104")] == ["10.0.0.0/8"]
    trusted = parse_trusted("::ffff:10.0.0.0/104")
    assert client_address("10.0.0.5", {"x-forwarded-for": "1.2.3.4"}, trusted) == "1.2.3.4"


def test_mapped_peer_and_entry_through_client_address() -> None:
    headers = {"x-forwarded-for": "::ffff:1.2.3.4, ::ffff:10.0.0.9"}
    assert client_address("::ffff:10.0.0.5", headers, TEN) == "1.2.3.4"


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ("1.2.3.4:5678", "1.2.3.4"),
        ("[2001:db8::1]:80", "2001:db8::1"),
        ("[2001:db8::1]", "2001:db8::1"),
        ("2001:db8::1", "2001:db8::1"),
    ],
)
def test_port_is_stripped_in_unambiguous_forms(entry: str, expected: str) -> None:
    assert client_address("10.0.0.5", {"x-forwarded-for": f"{entry}, 10.0.0.9"}, TEN) == expected


@pytest.mark.parametrize("entry", ["1.2.3.4:", "1.2.3.4:x", "[1.2.3.4]:80x", "2001:db8::1:80:"])
def test_other_port_forms_are_malformed(entry: str) -> None:
    assert client_address("10.0.0.5", {"x-forwarded-for": entry}, TEN) == "10.0.0.5"


def test_scope_id_is_dropped() -> None:
    trusted = parse_trusted("::1")
    assert client_address("::1", {"x-forwarded-for": "2001:db8::1%a b<c>"}, trusted) == "2001:db8::1"
    assert client_address("::1", {"x-forwarded-for": "[fe80::1%eth0]:80"}, trusted) == "fe80::1"
    assert client_address("fe80::1%eth0", {}, ()) == "fe80::1"


def test_clients_bad_line_before_the_proxys_line() -> None:
    for first in ("garbage", "", "6.6.6.6"):
        headers = Headers(raw=[(b"x-forwarded-for", first.encode()), (b"x-forwarded-for", b"1.2.3.4, 10.0.0.9")])
        assert client_address("10.0.0.5", headers, TEN) == "1.2.3.4"


F = "forwarded"


def _fwd(headers: dict[str, str] | Headers) -> str | None:
    return client_address("10.0.0.5", headers, TEN, F)


def test_forwarded_for_is_read() -> None:
    assert _fwd({"forwarded": "for=1.2.3.4"}) == "1.2.3.4"


def test_forwarded_quoted_ipv6_with_port() -> None:
    assert _fwd({"forwarded": 'for="[2001:db8::17]:4711";proto=https'}) == "2001:db8::17"


def test_forwarded_names_are_case_insensitive() -> None:
    assert _fwd({"forwarded": "For=1.2.3.4;By=10.0.0.1"}) == "1.2.3.4"


def test_forwarded_rightmost_untrusted_over_elements_and_lines() -> None:
    assert _fwd({"forwarded": "for=6.6.6.6, for=1.2.3.4, for=10.0.0.9"}) == "1.2.3.4"
    lines = Headers(raw=[(b"forwarded", b"for=6.6.6.6, for=5.5.5.5"), (b"forwarded", b"for=1.2.3.4;by=10.0.0.1, for=10.0.0.9")])
    assert _fwd(lines) == "1.2.3.4"


@pytest.mark.parametrize("bad", ["for=unknown", "for=_hidden", "proto=https", "for=9.9.9.9;for=8.8.8.8", "for=", "garbage"])
def test_forwarded_malformed_element_ends_the_walk(bad: str) -> None:
    assert _fwd({"forwarded": f"for=7.7.7.7, {bad}, for=10.0.0.9"}) == "10.0.0.9"
    assert _fwd({"forwarded": f"for=1.1.1.1, for=10.0.0.7, {bad}"}) == "10.0.0.5"
    assert _fwd({"forwarded": f"{bad}, for=10.0.0.7"}) == "10.0.0.7"


def test_forwarded_unclosed_quote_does_not_swallow_the_proxy_element() -> None:
    raw = Headers(raw=[(b"forwarded", b'for="6.6.6.6'), (b"forwarded", b"for=1.2.3.4")])
    assert _fwd(raw) == "1.2.3.4"
    assert _fwd({"forwarded": 'for="6.6.6.6, for=1.2.3.4'}) == "1.2.3.4"


def test_only_the_configured_header_is_read() -> None:
    assert client_address("10.0.0.5", {"x-forwarded-for": "1.2.3.4"}, TEN, F) == "10.0.0.5"
    assert client_address("10.0.0.5", {"forwarded": "for=1.2.3.4"}, TEN) == "10.0.0.5"


def test_untrusted_peer_sending_forwarded_is_the_peer() -> None:
    assert client_address("9.9.9.9", {"forwarded": "for=1.2.3.4"}, TEN, F) == "9.9.9.9"


def test_overlong_entry_is_malformed() -> None:
    assert client_address("10.0.0.5", {"x-forwarded-for": "1.2.3.4, " + "1" * 65}, TEN) == "10.0.0.5"
    assert client_address("10.0.0.5", {"x-forwarded-for": "1.2.3.4, 1.2.3.4:" + "9" * 60}, TEN) == "10.0.0.5"
    assert _fwd({"forwarded": "for=1.2.3.4, for=" + "1" * 65}) == "10.0.0.5"
    assert _fwd({"forwarded": "for=1.2.3.4, for=1.2.3.4:" + "9" * 60}) == "10.0.0.5"


def test_walk_is_bounded_by_max_hops() -> None:
    flood = ", ".join(["10.0.0.1"] * 10_000)
    assert client_address("10.0.0.5", {"x-forwarded-for": flood}, TEN) == "10.0.0.1"
    entries = ["1.2.3.4"] + [f"10.0.0.{i}" for i in range(1, 41)]
    answer = client_address("10.0.0.5", {"x-forwarded-for": ", ".join(entries)}, TEN)
    assert MAX_HOPS == 32
    assert answer == "10.0.0.9"  # 32nd from the right of 10.0.0.1 .. 10.0.0.40


def test_client_addresses_resolves_with_its_networks_and_header() -> None:
    assert ClientAddresses().resolve("::ffff:1.2.3.4", {"x-forwarded-for": "5.5.5.5"}) == "1.2.3.4"
    settings = Settings(trusted_proxies="10.0.0.0/8", trusted_proxy_header="forwarded")
    resolver = ClientAddresses.from_settings(settings)
    assert resolver.resolve("10.0.0.5", {"forwarded": "for=1.2.3.4"}) == "1.2.3.4"


def test_realistic_forwarded_element_over_64_chars_resolves() -> None:
    element = 'for="[2001:db8:cafe::17]:4711";by=10.0.0.1;proto=https;host=inventory.example.com'
    assert len(element) > 64
    assert _fwd({"forwarded": element}) == "2001:db8:cafe::17"


def test_forwarded_value_length_limit() -> None:
    assert _fwd({"forwarded": "for=1.1.1.1, for=" + "1" * 65}) == "10.0.0.5"
    assert _fwd({"forwarded": 'for=1.1.1.1, for="' + "1" * 65 + '"'}) == "10.0.0.5"


def test_a_long_host_in_the_proxy_s_element_does_not_hide_the_client() -> None:
    """Only the `for` value is capped: the rest of the element (a client-influenced `host`) may be any length."""
    assert _fwd({"forwarded": "for=203.0.113.9;host=" + "a" * 300}) == "203.0.113.9"
    assert _fwd({"forwarded": "for=203.0.113.9;host=" + "a" * 20_000 + ";proto=https"}) == "203.0.113.9"


def test_a_quoted_comma_in_the_proxy_s_host_does_not_split_its_element() -> None:
    """RFC 7239 quoting: a `host` holding a comma (and a `for=` inside it) is one value of the proxy's element."""
    haproxy = 'proto=https;host="x,for=6.6.6.6";by=10.0.0.1;for=203.0.113.9'
    assert _fwd({"forwarded": haproxy}) == "203.0.113.9"
    assert _fwd({"forwarded": 'for=203.0.113.9;host="x,for=6.6.6.6";proto=https'}) == "203.0.113.9"
    assert _fwd({"forwarded": f"for=6.6.6.6, {haproxy}"}) == "203.0.113.9"


def test_an_escaped_quote_in_the_proxy_s_host_stays_inside_it() -> None:
    assert _fwd({"forwarded": r'for=203.0.113.9;host="a\",for=6.6.6.6"'}) == "203.0.113.9"
    assert _fwd({"forwarded": r'for=203.0.113.9;host="a\\\",for=6.6.6.6"'}) == "203.0.113.9"
    assert _fwd({"forwarded": r'for=6.6.6.6, for=203.0.113.9;host="a\\"'}) == "203.0.113.9"


def test_a_quoted_for_value_is_unescaped() -> None:
    assert _fwd({"forwarded": r'for="1.2.3.\4"'}) == "1.2.3.4"
    assert _fwd({"forwarded": 'for=1.2.3.4"'}) == "10.0.0.5"


def test_unquoted_comma_in_the_proxy_s_host_is_an_unsupported_proxy_config() -> None:
    """UNSUPPORTED PROXY CONFIGURATION, pinned as it behaves: a proxy that writes `host` unquoted (against
    RFC 7239) lets a client's `Host: x,for=6.6.6.6` read as an element of its own, which nothing can tell apart
    from one a proxy wrote. docs/deployment/reverse-proxy.md says to quote every value or write `for` only."""
    assert _fwd({"forwarded": "for=203.0.113.9;host=x,for=6.6.6.6;proto=https"}) == "6.6.6.6"


def test_forwarded_trailing_comma_and_empty_last_element_end_the_walk() -> None:
    assert _fwd({"forwarded": "for=1.2.3.4,"}) == "10.0.0.5"
    assert _fwd({"forwarded": "for=1.2.3.4, "}) == "10.0.0.5"
    assert _fwd({"forwarded": "for=1.2.3.4, ,for=10.0.0.9"}) == "10.0.0.9"
    assert client_address("10.0.0.5", {"x-forwarded-for": "1.2.3.4, "}, TEN) == "10.0.0.5"
    assert client_address("10.0.0.5", {"x-forwarded-for": "1.2.3.4,,10.0.0.9"}, TEN) == "10.0.0.9"


def test_forwarded_parse_is_linear() -> None:
    import time

    started = time.perf_counter()
    for value in ('"' * 100_000, "\\" * 50_000 + '"', ", " * 100_000, '", ' * 50_000, ";" * 100_000):
        assert _fwd({"forwarded": value}) == "10.0.0.5"
    # Generous, so a loaded CI host never trips it: a quadratic scan of these 100,000-character values takes minutes.
    assert time.perf_counter() - started < 30


def test_forwarded_walk_is_bounded_by_max_hops() -> None:
    assert _fwd({"forwarded": ", ".join(["for=10.0.0.1"] * 10_000)}) == "10.0.0.1"
    entries = ["for=1.2.3.4"] + [f"for=10.0.0.{i}" for i in range(1, 41)]
    assert _fwd({"forwarded": ", ".join(entries)}) == "10.0.0.9"


@pytest.mark.parametrize("peer", ["", "a\x00b", "x" * (MAX_PEER_LENGTH + 1), "tab\there", "line\nbreak"])
def test_a_peer_with_no_usable_label_is_none(peer: str) -> None:
    assert client_address(peer, {"x-forwarded-for": "1.2.3.4"}, TEN) is None
    assert client_address(peer, {}, ()) is None
    assert ClientAddresses().resolve(peer, {}) is None
    assert ClientAddresses().resolve(peer, {}) is None  # the remembered answer too
    assert ClientAddresses(TEN).resolve(peer, {}) is None


def test_a_non_ip_peer_up_to_the_audit_column_is_kept() -> None:
    assert MAX_PEER_LENGTH == CLIENT_ADDRESS_LENGTH == 45
    peer = "p" * MAX_PEER_LENGTH
    assert client_address(peer, {}, TEN) == peer
    assert ClientAddresses().resolve(peer, {}) == peer
    assert ClientAddresses().resolve("testclient", {}) == "testclient"


@pytest.mark.parametrize("value", ["Forwarded", "FORWARDED", "X-Forwarded-For"])
def test_trusted_proxy_header_is_case_insensitive(value: str) -> None:
    assert Settings(trusted_proxy_header=value).trusted_proxy_header == value.lower()  # pyright: ignore[reportArgumentType]


def test_repr_hides_the_peer_and_the_address() -> None:
    from bast import ActionCall
    from bast._context import system
    from bast.hooks import AuditRecord
    from bast.rate_limits.limiter import CallInfo

    actor, peer, address = system("t"), "10.0.0.5", "198.51.100.7"
    shown = [
        ActionCall(action="a", via="rest", actor=actor, organization_id=None, headers={}, client=peer,
                   client_address=address, input={}),
        CallInfo(action="a", via="rest", actor=actor, organization_id=None, headers={}, client=peer,
                 client_address=address, input={}, audited=True),
        AuditRecord(actor=actor, organization_id=None, action="a", via="rest", record_id=None, inputs={},
                    outcome="succeeded", client_address=address),
    ]
    for value in shown:
        assert peer not in repr(value) and address not in repr(value), repr(value)
