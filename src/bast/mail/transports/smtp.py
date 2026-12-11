"""The SMTP transport: the standard library's `smtplib`, run off the event loop.

Port 465 uses implicit TLS. On any other port the connection is upgraded with STARTTLS whenever
the server offers it. Credentials are never sent without TLS: with a username set and no TLS the
message is refused (`PermanentMailError`). Without a username a server that offers no TLS (a
local relay) gets the message in cleartext.
"""

import asyncio
import logging
import smtplib
import ssl
from collections.abc import Mapping
from dataclasses import dataclass, field
from email.errors import MessageError
from email.message import EmailMessage
from email.utils import getaddresses, parseaddr
from typing import Any

from bast.errors import ConfigurationError
from bast.mail.message import Message
from bast.mail.mime import build_mime
from bast.mail.transport import MailError, PermanentMailError, RetryableMailError, Sent

logger = logging.getLogger("bast.mail")

IMPLICIT_TLS_PORT = 465


def _kind(code: int) -> type[MailError]:
    return RetryableMailError if 400 <= code < 500 else PermanentMailError


def _classify(error: Exception) -> MailError:
    """The mail error for an smtplib or socket failure, by SMTP reply code where there is one. The
    message names the class and the code only: server reply text and credentials never travel in it."""
    name = type(error).__name__
    if isinstance(error, smtplib.SMTPRecipientsRefused):
        codes = [code for code, _ in error.recipients.values()]
        # One temporary refusal makes a retry worthwhile (greylisting); all permanent means it cannot help.
        kind = RetryableMailError if any(400 <= code < 500 for code in codes) else PermanentMailError
        return kind(f"SMTP {name} ({', '.join(str(code) for code in codes)})")
    if isinstance(error, smtplib.SMTPConnectError):
        return RetryableMailError(f"SMTP {name} ({error.smtp_code})")
    if isinstance(error, smtplib.SMTPResponseException):  # includes SenderRefused and AuthenticationError
        return _kind(error.smtp_code)(f"SMTP {name} ({error.smtp_code})")
    if isinstance(error, smtplib.SMTPServerDisconnected):
        return RetryableMailError(f"SMTP {name}")
    if isinstance(error, smtplib.SMTPException):
        return PermanentMailError(f"SMTP {name}")  # not supported, helo refused, bad argument: retrying cannot help
    if isinstance(error, ssl.SSLCertVerificationError):
        return PermanentMailError(f"SMTP TLS certificate check failed: {name}")  # the same certificate fails again
    return RetryableMailError(f"SMTP connection failed: {name}")  # OSError, timeouts


@dataclass
class SmtpTransport:
    host: str
    port: int = 587
    username: str | None = None
    password: str | None = field(default=None, repr=False)
    timeout: float = 30.0

    async def send(self, message: Message, *, sender: str) -> Sent:
        envelope_from = parseaddr(sender)[1]
        if "@" not in envelope_from:
            raise PermanentMailError("The mail sender has no address that SMTP can use as the envelope sender")
        mime = build_mime(message, sender=sender)
        recipients = [address for _, address in getaddresses([*message.to, *message.cc, *message.bcc])]
        refused: dict[str, tuple[int, bytes]] = {}
        failed: MailError | None = None
        unwritable = False
        try:
            refused = await asyncio.to_thread(self._send, mime, envelope_from, recipients)
        except MailError:
            raise
        except MessageError:  # a header the email package refuses to write: the same on every retry
            unwritable = True
        except (smtplib.SMTPException, OSError) as error:
            failed = _classify(error)  # its message names the class and the reply code: the summary operators need
        if unwritable:  # raised outside the `except`, so the exception has no __context__ (the message's header)
            raise PermanentMailError("The message could not be written as MIME (a header the email package refuses)")
        if failed is not None:
            # Raised outside the `except`, so it has no __cause__ or __context__: smtplib's errors hold the server's
            # reply and the addresses (`SMTPRecipientsRefused.recipients`, `SMTPSenderRefused.sender`).
            raise failed
        if refused:
            # Some recipients were accepted, so raising would make a retry send to them again.
            logger.warning(
                "SMTP refused %d of %d recipients (codes %s)",
                len(refused), len(recipients), ", ".join(str(code) for code, _ in refused.values()),
            )
        return Sent(provider_id=str(mime["Message-ID"]))

    def _send(self, mime: EmailMessage, envelope_from: str, recipients: list[str]) -> dict[str, tuple[int, bytes]]:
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
            return smtp.send_message(mime, from_addr=envelope_from, to_addrs=recipients)

    async def close(self) -> None:
        return None  # a connection lives for one send


def _number(config: Mapping[str, Any], option: str, default: float) -> float:
    value = config.get(option, default)
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ConfigurationError(f"The smtp mail transport option {option!r} must be a number, not {value!r}") from None


def smtp_factory(config: Mapping[str, Any]) -> SmtpTransport:
    host = config.get("host")
    if not host:
        raise ConfigurationError("The smtp mail transport needs the option 'host' (the SMTP server to send through)")
    password = config.get("password")
    if password is not None and hasattr(password, "get_secret_value"):
        password = password.get_secret_value()
    return SmtpTransport(
        host=str(host),
        port=int(_number(config, "port", 587)),
        username=config.get("username"),
        password=password,
        timeout=float(_number(config, "timeout", 30.0)),
    )
