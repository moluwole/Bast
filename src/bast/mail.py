"""Outgoing mail: a `Mailer` protocol with a console backend (development, tests) and an SMTP backend.

`get_mailer()` returns the mailer chosen by `settings.mail_backend`, built once per settings
object. `configure_mailer(m)` installs a mailer of your own (pass None to go back to settings).
"""

import asyncio
import logging
import smtplib
import ssl
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Protocol

from bast.errors import ConfigurationError
from bast.settings import Settings, get_settings

logger = logging.getLogger("bast.mail")


class Mailer(Protocol):
    async def send(self, to: str, subject: str, body: str) -> None: ...


@dataclass(frozen=True)
class Message:
    to: str
    subject: str
    body: str


@dataclass
class ConsoleMailer:
    """Logs each message (body included: development only) and keeps it in `outbox`."""

    outbox: list[Message] = field(default_factory=lambda: [])

    async def send(self, to: str, subject: str, body: str) -> None:
        message = Message(to=to, subject=subject, body=body)
        self.outbox.append(message)
        logger.info("Mail to %s: %s\n%s", to, subject, body)


@dataclass
class SmtpMailer:
    """Sends through an SMTP server with the standard library, off the event loop.

    Port 465 uses implicit TLS; port 587 upgrades with STARTTLS; other ports send as configured.
    """

    host: str
    port: int
    mail_from: str
    user: str | None = None
    password: str | None = field(default=None, repr=False)
    timeout: float = 30.0

    async def send(self, to: str, subject: str, body: str) -> None:
        message = EmailMessage()
        message["From"] = self.mail_from
        message["To"] = to
        message["Subject"] = subject
        message.set_content(body)
        await asyncio.to_thread(self._send, message)

    def _send(self, message: EmailMessage) -> None:
        context = ssl.create_default_context()
        if self.port == 465:
            smtp: smtplib.SMTP = smtplib.SMTP_SSL(self.host, self.port, timeout=self.timeout, context=context)
        else:
            smtp = smtplib.SMTP(self.host, self.port, timeout=self.timeout)
        with smtp:
            if self.port == 587:
                smtp.starttls(context=context)
            if self.user is not None:
                smtp.login(self.user, self.password or "")
            smtp.send_message(message)


_configured: Mailer | None = None
_cached: tuple[Settings, Mailer] | None = None


def configure_mailer(mailer: Mailer | None) -> None:
    """Use `mailer` for all outgoing mail; None goes back to the mailer chosen by settings."""
    global _configured
    _configured = mailer


def get_mailer(settings: Settings | None = None) -> Mailer:
    """The configured mailer, else the one `settings.mail_backend` names (built once per settings)."""
    global _cached
    if _configured is not None:
        return _configured
    settings = settings or get_settings()
    if _cached is not None and _cached[0] is settings:
        return _cached[1]
    mailer = _build(settings)
    _cached = (settings, mailer)
    return mailer


def _build(settings: Settings) -> Mailer:
    if settings.mail_backend == "console":
        return ConsoleMailer()
    if not settings.smtp_host or not settings.mail_from:
        raise ConfigurationError("The smtp mail backend needs BAST_SMTP_HOST and BAST_MAIL_FROM")
    password = settings.smtp_password.get_secret_value() if settings.smtp_password is not None else None
    return SmtpMailer(
        host=settings.smtp_host,
        port=settings.smtp_port,
        mail_from=settings.mail_from,
        user=settings.smtp_user,
        password=password,
    )
