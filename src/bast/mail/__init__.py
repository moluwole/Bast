"""Outgoing mail: a `Mailer` protocol with a console backend (development, tests) and an SMTP backend.

`get_mailer()` returns the mailer chosen by `settings.mail_mailer`, built once per settings
object. `configure_mailer(m)` installs a mailer of your own (pass None to go back to settings).

Actions send mail with `send_after_commit(ctx, to, subject, body)`: the message travels as the
built-in event `MAIL_EVENT`, so it goes out only once the action has committed (never for a
rolled-back action, and never while the action holds a database transaction). The handler that
delivers it is registered by the `mail` feature (`register_handler()`); importing this module
registers nothing. A delivery failure
is logged, never raised: the action has already succeeded.
"""

import asyncio
import logging
import smtplib
import ssl
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import TYPE_CHECKING, Final, Protocol

from bast._context import Context
from bast.errors import ConfigurationError
from bast.events import register_builtin
from bast.settings import Settings, get_settings

if TYPE_CHECKING:
    from bast.mail.mailers import Mailers

logger = logging.getLogger("bast.mail")


class Mailer(Protocol):
    async def send(self, to: str, subject: str, body: str) -> None: ...


@dataclass(frozen=True)
class Message:
    to: str
    subject: str
    body: str


OUTBOX_LIMIT: Final = 100


@dataclass
class ConsoleMailer:
    """Delivers nothing: keeps the `OUTBOX_LIMIT` (100) most recent messages in `outbox` (tests,
    development) and logs only their recipient and subject, never the body (bodies carry reset and
    invitation tokens). The first message sent warns that mail is not being delivered."""

    outbox: list[Message] = field(default_factory=lambda: [])
    _warned: bool = field(default=False, repr=False)

    async def send(self, to: str, subject: str, body: str) -> None:
        if not self._warned:
            self._warned = True
            logger.warning(
                "Mail is not being delivered: the console mail backend only records messages "
                "(set MAIL_MAILER=smtp to send them)"
            )
        self.outbox.append(Message(to=to, subject=subject, body=body))
        del self.outbox[:-OUTBOX_LIMIT]  # bounded: a long-running process must not hoard tokens
        logger.info("Mail to %s: %s", to, subject)


@dataclass
class SmtpMailer:
    """Sends through an SMTP server with the standard library, off the event loop.

    Port 465 uses implicit TLS. On any other port the connection is upgraded with STARTTLS whenever
    the server offers it. Credentials are never sent without TLS: with `user` set and no TLS the
    message is refused (ConfigurationError, logged by the after-commit mail handler). Without
    `user` a server that offers no TLS (a local relay) gets the message in cleartext.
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
            secure = self.port == 465
            if not secure:
                smtp.ehlo()
                if smtp.has_extn("starttls"):
                    smtp.starttls(context=context)
                    smtp.ehlo()  # the server's extensions may differ once encrypted
                    secure = True
            if self.user is not None:
                if not secure:
                    raise ConfigurationError(
                        f"The SMTP server {self.host}:{self.port} offers no TLS; refusing to send credentials "
                        "in cleartext (use port 465, or a server that supports STARTTLS)"
                    )
                smtp.login(self.user, self.password or "")
            smtp.send_message(message)


MAIL_EVENT = "bast.mail.send"


def send_after_commit(ctx: Context, to: str, subject: str, body: str) -> None:
    """Queue a message on `ctx`; it is delivered after the context commits."""
    ctx.emit(MAIL_EVENT, Message(to=to, subject=subject, body=body))


async def _deliver(message: Message) -> None:
    try:
        await get_mailer().send(message.to, message.subject, message.body)
    except Exception:
        logger.exception("Could not send mail %r to %s", message.subject, message.to)


def register_handler() -> None:
    """Deliver queued messages after commit (the `mail` module's install; idempotent)."""
    register_builtin(MAIL_EVENT, _deliver)


_configured: Mailer | None = None
_cached: tuple[Settings, Mailer] | None = None


def configure_mailer(mailer: Mailer | None) -> None:
    """Use `mailer` for all outgoing mail; None goes back to the mailer chosen by settings."""
    global _configured
    _configured = mailer


class _InstalledMailer(ConsoleMailer):
    """The legacy `Mailer` view of the installed `Mailers` (until `send` takes a `Message`): delivers
    through the default mailer; for a console transport it also keeps the legacy `outbox`."""

    def __init__(self, mailers: "Mailers") -> None:
        super().__init__()
        self.mailers = mailers

    async def send(self, to: str, subject: str, body: str) -> None:
        from bast.mail.message import Message as MailMessage
        from bast.mail.transports.console import ConsoleTransport
        from bast.mail.transports.memory import MemoryTransport

        mailer = self.mailers.get()
        sender = mailer.sender
        if sender is None and isinstance(mailer.transport, ConsoleTransport | MemoryTransport):
            sender = ""  # they deliver nothing, so need none
        if sender is None:  # a delivering mailer always has one (checked at startup); never invent it
            raise ConfigurationError(
                f"The {mailer.name!r} mailer has no from address: set MAIL_FROM_ADDRESS or 'from' in config/mail.py"
            )
        await mailer.transport.send(MailMessage(to=(to,), subject=subject, text=body), sender=sender)
        if isinstance(mailer.transport, ConsoleTransport):
            self.outbox.append(Message(to=to, subject=subject, body=body))
            del self.outbox[:-OUTBOX_LIMIT]


_installed: _InstalledMailer | None = None


def get_mailer(settings: Settings | None = None) -> Mailer:
    """The configured mailer; else the installed `hooks.mail` (the `mail` feature's named mailers);
    else the one `settings.mail_mailer` names (built once per settings)."""
    global _cached, _installed
    if _configured is not None:
        return _configured
    from bast.hooks import get_hooks

    mailers = get_hooks().mail
    if mailers is not None:
        if _installed is None or _installed.mailers is not mailers:
            _installed = _InstalledMailer(mailers)
        return _installed
    settings = settings or get_settings()
    if _cached is not None and _cached[0] is settings:
        return _cached[1]
    mailer = _build(settings)
    _cached = (settings, mailer)
    return mailer


def _build(settings: Settings) -> Mailer:
    if settings.mail_mailer == "console":
        return ConsoleMailer()
    if not settings.mail_host or not settings.mail_from_address:
        raise ConfigurationError("The smtp mail backend needs MAIL_HOST and MAIL_FROM_ADDRESS")
    password = settings.mail_password.get_secret_value() if settings.mail_password is not None else None
    return SmtpMailer(
        host=settings.mail_host,
        port=settings.mail_port,
        mail_from=settings.mail_from_address,
        user=settings.mail_username,
        password=password,
    )
