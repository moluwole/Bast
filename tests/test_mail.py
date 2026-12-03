"""The pluggable mailer: console for development and tests, SMTP for production."""

import logging

import pytest
from pydantic import SecretStr

from bast.errors import ConfigurationError
from bast.mail import ConsoleMailer, Message, SmtpMailer, configure_mailer, get_mailer
from bast.settings import Settings


async def test_console_mailer_keeps_outbox_and_logs(caplog: pytest.LogCaptureFixture) -> None:
    mailer = ConsoleMailer()
    with caplog.at_level(logging.INFO, logger="bast.mail"):
        await mailer.send("a@example.com", "Hi", "Body")
    assert mailer.outbox == [Message(to="a@example.com", subject="Hi", body="Body")]
    assert "a@example.com" in caplog.text


def test_get_mailer_defaults_to_console_and_is_cached(settings: Settings) -> None:
    mailer = get_mailer()
    assert isinstance(mailer, ConsoleMailer)
    assert get_mailer(settings) is mailer
    other = Settings(database_url="sqlite+aiosqlite://", app_key=SecretStr("x" * 32))
    assert get_mailer(other) is not mailer


def test_configure_mailer_overrides(settings: Settings) -> None:
    custom = ConsoleMailer()
    configure_mailer(custom)
    assert get_mailer() is custom
    configure_mailer(None)
    assert get_mailer() is not custom


def test_smtp_mailer_from_settings() -> None:
    settings = Settings(
        database_url="sqlite+aiosqlite://",
        app_key=SecretStr("x" * 32),
        mail_mailer="smtp",
        mail_host="smtp.example.com",
        mail_port=587,
        mail_username="user",
        mail_password=SecretStr("pw"),
        mail_from_address="noreply@example.com",
    )
    mailer = get_mailer(settings)
    assert isinstance(mailer, SmtpMailer)
    assert (mailer.host, mailer.port, mailer.user, mailer.mail_from) == ("smtp.example.com", 587, "user", "noreply@example.com")


def test_smtp_mailer_requires_host_and_from() -> None:
    settings = Settings(database_url="sqlite+aiosqlite://", app_key=SecretStr("x" * 32), mail_mailer="smtp")
    with pytest.raises(ConfigurationError):
        get_mailer(settings)


class FakeSmtp:
    """Records what SmtpMailer does with the connection; `extensions` is what the server advertises."""

    extensions: frozenset[str] = frozenset()
    instances: list["FakeSmtp"] = []

    def __init__(self, host: str, port: int, timeout: float = 0) -> None:
        self.calls: list[str] = []
        self.tls = False
        FakeSmtp.instances.append(self)

    def __enter__(self) -> "FakeSmtp":
        return self

    def __exit__(self, *exc: object) -> None:
        self.calls.append("quit")

    def ehlo(self) -> None:
        self.calls.append("ehlo")

    def has_extn(self, name: str) -> bool:
        return name.lower() in self.extensions and not self.tls

    def starttls(self, context: object = None) -> None:
        self.tls = True
        self.calls.append("starttls")

    def login(self, user: str, password: str) -> None:
        self.calls.append(f"login:{'tls' if self.tls else 'clear'}")

    def send_message(self, message: object) -> None:
        self.calls.append(f"send:{'tls' if self.tls else 'clear'}")


@pytest.fixture
def fake_smtp(monkeypatch: pytest.MonkeyPatch) -> type[FakeSmtp]:
    import bast.mail

    FakeSmtp.instances = []
    monkeypatch.setattr(bast.mail.smtplib, "SMTP", FakeSmtp)
    return FakeSmtp


@pytest.mark.parametrize("port", [25, 587, 2525])
async def test_smtp_upgrades_to_tls_whenever_offered(fake_smtp: type[FakeSmtp], port: int) -> None:
    """M-3: STARTTLS whenever the server advertises it, on any port, before logging in."""
    fake_smtp.extensions = frozenset({"starttls"})
    mailer = SmtpMailer(host="mail", port=port, mail_from="app@example.com", user="u", password="p")
    await mailer.send("a@example.com", "Reset", "token")
    [conn] = fake_smtp.instances
    assert conn.calls == ["ehlo", "starttls", "ehlo", "login:tls", "send:tls", "quit"]


async def test_smtp_refuses_to_log_in_without_tls(fake_smtp: type[FakeSmtp]) -> None:
    fake_smtp.extensions = frozenset()
    mailer = SmtpMailer(host="mail", port=25, mail_from="app@example.com", user="u", password="p")
    with pytest.raises(ConfigurationError, match="TLS"):
        await mailer.send("a@example.com", "Reset", "token")
    [conn] = fake_smtp.instances
    assert not any(call.startswith(("login", "send")) for call in conn.calls)


async def test_smtp_without_credentials_may_send_to_a_plain_relay(fake_smtp: type[FakeSmtp]) -> None:
    fake_smtp.extensions = frozenset()
    mailer = SmtpMailer(host="relay", port=25, mail_from="app@example.com")
    await mailer.send("a@example.com", "Hi", "Body")
    [conn] = fake_smtp.instances
    assert conn.calls == ["ehlo", "send:clear", "quit"]


async def test_console_outbox_keeps_only_the_latest_messages() -> None:
    """I-8: the console outbox holds the 100 most recent messages, not every token ever sent."""
    mailer = ConsoleMailer()
    for n in range(105):
        await mailer.send(f"{n}@example.com", "Hi", "Body")
    assert len(mailer.outbox) == 100
    assert mailer.outbox[0].to == "5@example.com" and mailer.outbox[-1].to == "104@example.com"
