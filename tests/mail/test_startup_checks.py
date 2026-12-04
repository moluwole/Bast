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


# --- from addresses -------------------------------------------------------------------------------------

BAD_FROM = ["shop.example.com", "Shop <shop@>", "shop@", "a@b.com\r\nBcc: x@evil.com", "notanaddress", "@example.com"]


@pytest.mark.parametrize("bad", BAD_FROM)
def test_mail_from_address_that_is_not_an_address_stops_startup_in_settings_mode(bad: str) -> None:
    with pytest.raises(ConfigurationError, match="MAIL_FROM_ADDRESS") as info:
        build(mail_mailer="smtp", mail_host="smtp.example.com", mail_from_address=bad)
    assert bad not in str(info.value)


@pytest.mark.parametrize("bad", BAD_FROM)
def test_mail_from_address_is_checked_even_for_a_non_delivering_mailer(bad: str) -> None:
    with pytest.raises(ConfigurationError, match="MAIL_FROM_ADDRESS"):
        build(mail_mailer="console", mail_from_address=bad)


@pytest.mark.parametrize("bad", BAD_FROM)
def test_a_mailers_own_from_that_is_not_an_address_stops_startup(bad: str) -> None:
    config = {"billing": {"transport": "smtp", "host": "h", "from": bad}}
    with pytest.raises(ConfigurationError, match=r"'from' of mailer 'billing'") as info:
        build(config, mail_mailer="billing", mail_from_address="shop@example.com")
    assert "MAIL_FROM_ADDRESS" not in str(info.value) and bad not in str(info.value)


@pytest.mark.parametrize("bad", BAD_FROM)
def test_mail_from_address_used_by_a_configured_mailer_is_named(bad: str) -> None:
    config = {"billing": {"transport": "smtp", "host": "h"}}
    with pytest.raises(ConfigurationError, match=r"MAIL_FROM_ADDRESS.*'billing'"):
        build(config, mail_mailer="billing", mail_from_address=bad)


@pytest.mark.parametrize("bad", BAD_FROM)
def test_a_failovers_own_from_is_checked(bad: str) -> None:
    config = {"a": {"transport": "smtp", "host": "h", "from": "a@x.co"}, "main": {"transport": "failover", "mailers": ["a"], "from": bad}}
    with pytest.raises(ConfigurationError, match=r"'from' of mailer 'main'"):
        build(config, mail_mailer="main")


@pytest.mark.parametrize("good", ["shop@example.com", "Shop <shop@example.com>", '"Shop, Inc." <shop@example.com>'])
def test_good_from_addresses_start(good: str) -> None:
    assert build(mail_mailer="smtp", mail_host="h", mail_from_address=good).get().sender == good
    config = {"billing": {"transport": "smtp", "host": "h", "from": good}}
    assert build(config, mail_mailer="billing").get().sender == good


@pytest.mark.parametrize("sender", ["shop@", "Shop <shop@>", "shop"])
def test_build_mime_never_makes_a_message_id_without_a_domain(sender: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from bast.mail import mime
    from bast.mail.message import Message
    from bast.mail.transport import PermanentMailError

    def no_call(**kwargs: Any) -> str:
        raise AssertionError("make_msgid called with no domain (it would use the host's name)")

    monkeypatch.setattr(mime, "make_msgid", no_call)
    with pytest.raises(PermanentMailError, match="domain"):
        mime.build_mime(Message(to=("a@example.com",), subject="Hi", text="Body"), sender=sender)
