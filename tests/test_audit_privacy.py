"""The audit logs' personal-data policy (17tnw2bvnj4): the transforms in `bast._redaction`, and the one marker
(17tnw2bq0z6)."""

import ipaddress
import random
from typing import Any

import pytest

import bast.audit
from bast import _redaction
from bast._redaction import (
    DEFAULT_AUDIT_REDACTION,
    REDACTED,
    AuditPrivacy,
    redact_personal,
    stored_address,
    stored_user_agent,
)

KEY = b"k" * 32


def _policy(**keys: str) -> AuditPrivacy:
    return AuditPrivacy(keys=keys, hash_key=KEY)  # pyright: ignore[reportArgumentType]


def test_marker_is_defined_once() -> None:
    assert bast.audit.REDACTED is _redaction.REDACTED


def test_default_masks_bast_address_keys() -> None:
    assert dict(DEFAULT_AUDIT_REDACTION) == {"email": "mask", "new_email": "mask"}
    with pytest.raises(TypeError):
        DEFAULT_AUDIT_REDACTION["phone"] = "mask"  # type: ignore[index]
    assert AuditPrivacy().keys == DEFAULT_AUDIT_REDACTION
    assert AuditPrivacy().client_address == "truncate"
    assert AuditPrivacy().user_agent == "keep"


def test_mask_email() -> None:
    assert redact_personal({"email": "ada@example.com"}, _policy(email="mask")) == {"email": "a***@example.com"}


def test_mask_other_values() -> None:
    policy = _policy(phone="mask")
    assert redact_personal({"phone": "5551234567"}, policy) == {"phone": "***67"}
    assert redact_personal({"phone": "Ada"}, policy) == {"phone": "***"}
    assert redact_personal({"phone": 42}, policy) == {"phone": REDACTED}
    assert redact_personal({"phone": {"a": 1}}, policy) == {"phone": REDACTED}
    assert redact_personal({"phone": "a@b@c"}, policy) == {"phone": "***@c"}  # not one `@`: not an email


def test_remove() -> None:
    assert redact_personal({"name": "Ada", "sku": "X1"}, _policy(name="remove")) == {"name": REDACTED, "sku": "X1"}


def test_hash_is_stable_and_keyed() -> None:
    one = redact_personal({"tax_id": "AB123"}, _policy(tax_id="hash"))["tax_id"]
    again = redact_personal({"tax_id": "AB123"}, _policy(tax_id="hash"))["tax_id"]
    other_key = redact_personal({"tax_id": "AB123"}, AuditPrivacy(keys={"tax_id": "hash"}, hash_key=b"x" * 32))["tax_id"]
    assert one == again
    assert one.startswith("hmac:") and len(one) == len("hmac:") + 32
    assert int(one[5:], 16) >= 0
    assert other_key != one
    assert "AB123" not in one


def test_hash_of_non_string_is_of_its_canonical_json() -> None:
    policy = _policy(ids="hash")
    assert redact_personal({"ids": {"b": 1, "a": 2}}, policy) == redact_personal({"ids": {"a": 2, "b": 1}}, policy)


def test_matches_exact_names_ignoring_case() -> None:
    policy = _policy(name="remove", Email="mask")
    out = redact_personal({"Name": "Ada", "organization_name": "Acme", "EMAIL": "ada@example.com"}, policy)
    assert out == {"Name": REDACTED, "organization_name": "Acme", "EMAIL": "a***@example.com"}


def test_any_depth_through_lists_of_dicts() -> None:
    out = redact_personal({"members": [{"email": "bo@x.io", "role": "admin"}], "t": ({"email": "c@y.io"},)}, _policy(email="mask"))
    assert out == {"members": [{"email": "b***@x.io", "role": "admin"}], "t": [{"email": "c***@y.io"}]}


def test_already_redacted_value_stays_redacted() -> None:
    assert redact_personal({"email": REDACTED}, _policy(email="mask")) == {"email": REDACTED}
    assert redact_personal({"email": REDACTED}, _policy(email="hash")) == {"email": REDACTED}


def test_no_keys_changes_nothing() -> None:
    inputs = {"email": "ada@example.com", "nested": [{"name": "Ada"}]}
    assert redact_personal(inputs, AuditPrivacy(keys={})) == inputs


def test_circular_structure() -> None:
    loop: dict[str, object] = {"email": "ada@example.com"}
    loop["self"] = loop
    assert redact_personal(loop, _policy(email="mask")) == {"email": "a***@example.com", "self": "[circular]"}


def test_input_is_not_changed() -> None:
    inputs = {"email": "ada@example.com"}
    redact_personal(inputs, _policy(email="remove"))
    assert inputs == {"email": "ada@example.com"}


def test_keys_are_checked() -> None:
    with pytest.raises(ValueError, match="mode"):
        AuditPrivacy(keys={"email": "blur"})  # pyright: ignore[reportArgumentType]
    with pytest.raises(ValueError, match="key"):
        AuditPrivacy(keys={" ": "mask"})


@pytest.mark.parametrize(
    ("address", "mode", "stored"),
    [
        ("203.0.113.7", "truncate", "203.0.113.0"),
        ("2001:db8:abcd:12::1", "truncate", "2001:db8:abcd::"),
        ("::ffff:203.0.113.7", "truncate", "203.0.113.0"),
        ("testclient", "truncate", None),
        ("203.0.113.7", "drop", None),
        ("203.0.113.7", "keep", "203.0.113.7"),
        ("testclient", "keep", "testclient"),
        (None, "truncate", None),
        (None, "keep", None),
    ],
)
def test_stored_address(address: str | None, mode: str, stored: str | None) -> None:
    assert stored_address(address, mode) == stored  # pyright: ignore[reportArgumentType]


def _by_the_library(address: str) -> str | None:
    """`truncate` as `ipaddress` alone answers it, for text that is no IPv6 address."""
    try:
        return str(ipaddress.IPv4Network(f"{ipaddress.IPv4Address(address)}/24", strict=False).network_address)
    except ValueError:
        return None


def test_an_ordinary_ipv4_address_is_cut_without_parsing_it(monkeypatch: pytest.MonkeyPatch) -> None:
    # Every audit entry of a request stores one: parsing it costs about 80 calls (17tnw2bx7vp).
    def parsed(address: object) -> None:
        raise AssertionError(f"parsed {address!r}")

    monkeypatch.setattr(ipaddress, "ip_address", parsed)
    assert stored_address("203.0.113.7", "truncate") == "203.0.113.0"
    assert stored_address("255.249.199.99", "truncate") == "255.249.199.0"
    assert stored_address("0.0.0.0", "truncate") == "0.0.0.0"


@pytest.mark.parametrize(
    ("address", "stored"),
    [
        ("203.0.113.07", None),  # a leading zero: octal to some readers
        ("0203.0.113.7", None),
        ("00.0.0.0", None),
        (" 203.0.113.7", None),
        ("203.0.113.7 ", None),
        ("203.0.113.7\n", None),
        ("203.0. 113.7", None),
        ("203.0.113.7:8080", None),
        ("[203.0.113.7]", None),
        ("203.0.113.7/24", None),
        ("203.0.113.256", None),
        ("203.0.113.1000", None),
        ("203.0.113", None),
        ("203.0.113.7.1", None),
        ("203.0.113.", None),
        ("+203.0.113.7", None),
        ("203,0,113,7", None),
        ("0xcb.0.113.7", None),
        ("3405803783", None),
        ("\u0662\u0660\u0663.0.113.7", None),  # digits of another script
        ("\uff12\uff10\uff13.0.113.7", None),
        ("203.0.113.7, 198.51.100.1", None),
        ("", None),
        ("::1", "::"),
        ("2001:DB8:ABCD:12::1", "2001:db8:abcd::"),
        ("2001:db8:abcd:12::203.0.113.7", "2001:db8:abcd::"),
        ("fe80::1%eth0", "fe80::"),
        ("[2001:db8::1]:443", None),
        ("::ffff:203.0.113.7", "203.0.113.0"),
        ("::FFFF:cb00:7107", "203.0.113.0"),
        ("::ffff:203.0.113.07", None),
        ("::203.0.113.7", "::"),
    ],
)
def test_any_other_form_is_read_as_before(address: str, stored: str | None) -> None:
    assert stored_address(address, "truncate") == stored


def test_an_address_object_is_cut_as_its_text_is() -> None:
    for given, stored in (("203.0.113.7", "203.0.113.0"), ("2001:db8:abcd:12::1", "2001:db8:abcd::")):
        address: Any = ipaddress.ip_address(given)  # not the declared type, and always accepted
        assert stored_address(address, "truncate") == stored


def test_an_ipv4_address_is_cut_as_the_library_cuts_it() -> None:
    pick = random.Random(17)
    parts = [str(n) for n in range(301)] + [f"0{n}" for n in range(100)] + ["", " 1", "1 ", "+1", "-1", "1e1", "\u0661", "1000"]
    for number in range(256):
        for address in (f"{number}.0.113.7", f"203.{number}.113.7", f"203.0.{number}.7", f"203.0.113.{number}"):
            assert stored_address(address, "truncate") == _by_the_library(address) is not None, address
    for _ in range(20_000):
        address = ".".join(pick.choice(parts) for _ in range(pick.choice((3, 4, 4, 4, 5)))) + pick.choice(("", "", "", "\n", ":80", "/8"))
        assert stored_address(address, "truncate") == _by_the_library(address), address


def test_stored_user_agent() -> None:
    assert stored_user_agent("curl/8", "keep") == "curl/8"
    assert stored_user_agent("curl/8", "drop") is None
    assert stored_user_agent(None, "keep") is None


@pytest.mark.parametrize("mode", ["remove", "mask", "hash"])
def test_none_stays_none(mode: str) -> None:
    # An empty optional field is not a value: a first phone number must not read as if one was there before.
    privacy = AuditPrivacy(keys={"phone": mode}, hash_key=b"k" * 32)  # type: ignore[dict-item]
    assert redact_personal({"phone": None}, privacy) == {"phone": None}


def test_a_6to4_address_keeps_only_the_network_of_its_ipv4_address() -> None:
    # 2002:cb00:7107::/48 holds all of 203.0.113.7: truncating it to /48 would keep the whole client address.
    assert stored_address("2002:cb00:7107::1", "truncate") == "2002:cb00:7100::"


def test_hash_takes_text_with_no_utf8_form() -> None:
    policy = _policy(tax_id="hash")
    digest = redact_personal({"tax_id": "a\ud800"}, policy)["tax_id"]
    assert digest.startswith("hmac:")
    assert digest != redact_personal({"tax_id": "a\ud801"}, policy)["tax_id"]


@pytest.mark.parametrize("value", ["a\x00", "a\ud800", ["a\x00"], {"a\ud800": 1}, [float("nan")], 10**400, [10**5000]])
def test_hash_is_the_same_in_both_logs(value: object) -> None:
    """The audit log hashes the value as received, the change log one read back from the database (17tnw2bwj4f)."""
    policy = _policy(tax_id="hash")
    digest = redact_personal({"tax_id": value}, policy)["tax_id"]
    assert digest.startswith("hmac:")
    assert redact_personal(bast.audit.redact({"tax_id": value}), policy) == {"tax_id": digest}


@pytest.mark.parametrize("value", [{1: "a"}, [{1.5: "a"}], {None: 1}, {10**5000: 1}, {"t": {2: ("a", float("nan"))}}], ids=["int", "float", "none", "too-long", "nested"])
def test_hash_takes_keys_that_are_not_text(value: object) -> None:
    """Only an app's own `audit_record` call can send them: a door's and a job's inputs are JSON already."""
    assert redact_personal({"tax_id": value}, _policy(tax_id="hash"))["tax_id"].startswith("hmac:")


def test_a_key_too_long_to_print_does_not_fail_the_redaction() -> None:
    sent: dict[Any, Any] = {10**5000: "a"}
    assert redact_personal(_redaction.redact_names(sent), _policy(tax_id="hash")) == sent
