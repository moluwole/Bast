"""The SMTP transport: the standard library's `smtplib`, run off the event loop.

Port 465 uses implicit TLS. On any other port the connection is upgraded with STARTTLS whenever
the server offers it. Credentials are never sent without TLS: with a username set and no TLS the
message is refused (`PermanentMailError`). Without a username a server that offers no TLS (a
local relay) gets the message in cleartext.
"""

import asyncio
import smtplib
import ssl
from collections.abc import Mapping
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import getaddresses, parseaddr
from typing import Any

from bast.errors import ConfigurationError
from bast.mail.message import Message
from bast.mail.mime import build_mime
from bast.mail.transport import MailError, PermanentMailError, RetryableMailError, Sent

IMPLICIT_TLS_PORT = 465


def _classify(error: Exception) -> MailError:
    """The mail error for an smtplib or socket failure. The message names the class and the SMTP
    code only: server reply text and credentials never travel in it."""
    name = type(error).__name__
    code = getattr(error, "smtp_code", None)
    if isinstance(error, (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPAuthenticationError)):
        return PermanentMailError(f"SMTP {name}" + (f" ({code})" if code else ""))
    if isinstance(error, smtplib.SMTPResponseException):
        # SMTPConnectError (a 4xx greeting or a refused connection) and every other reply by code class.
        if isinstance(error, smtplib.SMTPConnectError) or 400 <= error.smtp_code < 500:
            return RetryableMailError(f"SMTP {name} ({error.smtp_code})")
        return PermanentMailError(f"SMTP {name} ({error.smtp_code})")
    if isinstance(error, smtplib.SMTPServerDisconnected):
        return RetryableMailError(f"SMTP {name}")
    if isinstance(error, smtplib.SMTPException):
        return PermanentMailError(f"SMTP {name}")  # not supported, helo refused, bad argument: retrying cannot help
    return RetryableMailError(f"SMTP connection failed: {name}")  # OSError, timeouts


@dataclass
class SmtpTransport:
    host: str
    port: int = 587
    username: str | None = None
    password: str | None = field(default=None, repr=False)
    timeout: float = 30.0

    async def send(self, message: Message, *, sender: str) -> Sent:
        mime = build_mime(message, sender=sender)
        envelope_from = parseaddr(sender)[1]
        recipients = [address for _, address in getaddresses([*message.to, *message.cc, *message.bcc])]
        try:
            await asyncio.to_thread(self._send, mime, envelope_from, recipients)
        except MailError:
            raise
        except (smtplib.SMTPException, OSError) as error:
            raise _classify(error) from (None if isinstance(error, smtplib.SMTPAuthenticationError) else error)
        return Sent()

    def _send(self, mime: EmailMessage, envelope_from: str, recipients: list[str]) -> None:
        context = ssl.create_default_context()
        implicit = self.port == IMPLICIT_TLS_PORT
        if implicit:
            smtp: smtplib.SMTP = smtplib.SMTP_SSL(self.host, self.port, timeout=self.timeout, context=context)
        else:
            smtp = smtplib.SMTP(self.host, self.port, timeout=self.timeout)
        with smtp:
            secure = implicit
            if not secure:
                smtp.ehlo()
                if smtp.has_extn("starttls"):
                    smtp.starttls(context=context)
                    smtp.ehlo()  # the server's extensions may differ once encrypted
                    secure = True
            if self.username is not None:
                if not secure:
                    raise PermanentMailError(
                        f"The SMTP server {self.host}:{self.port} offers no TLS; refusing to send credentials "
                        "in cleartext (use port 465, or a server that supports STARTTLS)"
                    )
                smtp.login(self.username, self.password or "")
            smtp.send_message(mime, from_addr=envelope_from, to_addrs=recipients)

    async def close(self) -> None:
        return None  # a connection lives for one send


def smtp_factory(config: Mapping[str, Any]) -> SmtpTransport:
    host = config.get("host")
    if not host:
        raise ConfigurationError("The smtp mail transport needs the option 'host' (the SMTP server to send through)")
    password = config.get("password")
    if password is not None and hasattr(password, "get_secret_value"):
        password = password.get_secret_value()
    return SmtpTransport(
        host=str(host),
        port=int(config.get("port", 587)),
        username=config.get("username"),
        password=password,
        timeout=float(config.get("timeout", 30.0)),
    )
