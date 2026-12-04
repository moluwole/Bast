"""What a mailer's configuration must hold up to before the app starts: provider endpoints over
https (plain http only to this machine), and a from address that is an address."""

from typing import Any

import pytest

from bast.errors import ConfigurationError
from bast.mail.mailers import Mailers, build_mailers
from bast.settings import Settings

STATIC_SES = {"key": "AKIAEXAMPLE", "secret": "secret", "region": "eu-west-1"}
ENTRIES: dict[str, dict[str, Any]] = {
    "mailgun": {"transport": "mailgun", "domain": "mg.example.com", "secret": "key-secret"},
    "resend": {"transport": "resend", "key": "re_secret"},
    "ses": {"transport": "ses", **STATIC_SES},
}


def build(config: dict[str, dict[str, Any]] | None = None, **settings: Any) -> Mailers:
    return build_mailers(Settings(**settings), config)


# --- endpoints ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("transport", list(ENTRIES))
@pytest.mark.parametrize(
    "endpoint",
    ["http://api.example.com", "http://10.0.0.5:8080", "ftp://api.example.com", "api.example.com", "http://localhost.evil.com", "https://"],
)
def test_an_endpoint_that_is_not_https_stops_startup(transport: str, endpoint: str) -> None:
    config = {"main": {**ENTRIES[transport], "endpoint": endpoint, "from": "shop@example.com"}}
    with pytest.raises(ConfigurationError) as info:
        build(config, mail_mailer="main")
    assert "'main'" in str(info.value) and "'endpoint'" in str(info.value) and "https" in str(info.value)


@pytest.mark.parametrize("transport", list(ENTRIES))
@pytest.mark.parametrize(
    "endpoint",
    ["https://api.example.com", "http://localhost:8025", "http://127.0.0.1:9000", "http://127.8.9.10", "http://[::1]:8080", "HTTPS://API.EXAMPLE.COM/v1"],
)
def test_https_or_loopback_endpoints_are_accepted(transport: str, endpoint: str) -> None:
    config = {"main": {**ENTRIES[transport], "endpoint": endpoint, "from": "shop@example.com"}}
    assert build(config, mail_mailer="main").get().name == "main"


def test_mailgun_endpoint_setting_must_be_https() -> None:
    with pytest.raises(ConfigurationError, match="MAILGUN_ENDPOINT") as info:
        build(
            mail_mailer="mailgun", mailgun_domain="mg.example.com", mailgun_secret="key-secret",
            mailgun_endpoint="http://api.mailgun.net", mail_from_address="shop@example.com",
        )
    assert "https" in str(info.value)
