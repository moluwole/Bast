"""The secret-name rule (`bast._redaction.SENSITIVE_NAME`, `is_sensitive_name`), shared by the audit log's input
redaction and the change log's masking (17tnw2bu95x, item 5): the ticket's list is masked, and business names that
only look alike (a bare `code`, `machine`, `mac_address`) are not."""

import pytest

from bast._redaction import REDACTED, is_sensitive_name
from bast.audit import redact


@pytest.mark.parametrize(
    "name",
    [
        "reset_code",
        "resetCode",
        "recovery_code",
        "recoveryCode",
        "backup_code",
        "mfa_code",
        "mfaCode",
        "totp",
        "totp_secret",
        "invite_link",
        "inviteLink",
        "link_token",
        "signature",
        "request_signature",
        "mac",
        "MAC",
        "request_mac",
        "requestMac",
        "hmac",
        "request_hmac",
        "X-Mac",
        "mac_key",
        "macKey",
        "hmac_key",
        "webhook_mac",
        "webhook_hmac",
    ],
)
def test_ticket_names_are_sensitive(name: str) -> None:
    assert is_sensitive_name(name) is True


@pytest.mark.parametrize(
    "name",
    [
        "code",
        "sku_code",
        "warehouse_code",
        "machine",
        "macro",
        "mac_address",
        "macAddress",
        "macaddr",
        "tarmac",
        "imac",
        "author",
        "authority",
        "author_id",
        "otpimizer",
        "pin_code",
        "spinner",
    ],
)
def test_business_names_are_not_sensitive(name: str) -> None:
    assert is_sensitive_name(name) is False


@pytest.mark.parametrize(
    "name",
    ["passphrase", "wifi_passcode", "bearer", "bearer_value", "auth", "basic_auth", "auth_header", "otp", "otp_seed", "sms_otp"],
)
def test_more_secret_names_are_sensitive(name: str) -> None:
    assert is_sensitive_name(name) is True


@pytest.mark.parametrize("name", ["password", "api_key", "session_id", "Authorization"])
def test_existing_names_still_sensitive(name: str) -> None:
    assert is_sensitive_name(name) is True


def test_audit_redacts_new_names() -> None:
    assert redact({"mfa_code": "123456", "code": "A-1", "nested": {"signature": "s"}}) == {
        "mfa_code": REDACTED,
        "code": "A-1",
        "nested": {"signature": REDACTED},
    }
