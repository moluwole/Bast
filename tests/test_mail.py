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
    other = Settings(database_url="sqlite+aiosqlite://", secret_key=SecretStr("x" * 32))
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
        secret_key=SecretStr("x" * 32),
        mail_backend="smtp",
        smtp_host="smtp.example.com",
        smtp_port=587,
        smtp_user="user",
        smtp_password=SecretStr("pw"),
        mail_from="noreply@example.com",
    )
    mailer = get_mailer(settings)
    assert isinstance(mailer, SmtpMailer)
    assert (mailer.host, mailer.port, mailer.user, mailer.mail_from) == ("smtp.example.com", 587, "user", "noreply@example.com")


def test_smtp_mailer_requires_host_and_from() -> None:
    settings = Settings(database_url="sqlite+aiosqlite://", secret_key=SecretStr("x" * 32), mail_backend="smtp")
    with pytest.raises(ConfigurationError):
        get_mailer(settings)
