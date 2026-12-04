"""The Mailgun transport: `POST {endpoint}/v3/{domain}/messages` with a multipart form, over `httpx`
(install `bast[mailgun]`). No Mailgun SDK."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from bast.errors import ConfigurationError
from bast.mail.message import Message
from bast.mail.mime import check_attachments
from bast.mail.transport import Sent
from bast.mail.transports.http import HttpSession, check_endpoint, require_httpx

if TYPE_CHECKING:
    import httpx


class MailgunTransport:
    def __init__(
        self,
        domain: str,
        secret: str,
        endpoint: str = "https://api.mailgun.net",
        timeout: float = 30.0,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        """`client` is for testing: a client built on an `httpx.MockTransport`."""
        self.domain = domain
        self.endpoint = endpoint.rstrip("/")
        self._secret = secret
        self._session = HttpSession("Mailgun", timeout=timeout, secrets=(secret,), client=client)

    def __repr__(self) -> str:
        return f"MailgunTransport(domain={self.domain!r}, endpoint={self.endpoint!r})"

    async def send(self, message: Message, *, sender: str) -> Sent:
        check_attachments(message)
        data: list[tuple[str, str]] = [("from", sender)]
        data += [("to", address) for address in message.to]
        data += [("cc", address) for address in message.cc]
        data += [("bcc", address) for address in message.bcc]
        if message.reply_to:
            data.append(("h:Reply-To", ", ".join(message.reply_to)))
        data.append(("subject", message.subject))
        if message.text is not None:
            data.append(("text", message.text))
        if message.html is not None:
            data.append(("html", message.html))
        data += [(f"h:{name}", value) for name, value in message.headers.items()]
        data += [(f"v:{name}", value) for name, value in message.tags.items()]
        # Every field goes as a multipart part (a filename-less file entry), so the body is always
        # multipart and httpx can stream it asynchronously.
        parts: list[tuple[str, tuple[str | None, str | bytes] | tuple[str, bytes, str]]] = [
            (name, (None, value)) for name, value in data
        ]
        parts += [("attachment", (a.filename, a.content, a.content_type)) for a in message.attachments]
        url = f"{self.endpoint}/v3/{quote(self.domain, safe='')}/messages"
        # Credentials are given per request, so they live in no client header and no repr.
        return await self._session.post(url, auth=("api", self._secret), files=parts)

    async def close(self) -> None:
        await self._session.close()


def _secret_text(value: Any) -> str:
    return str(value.get_secret_value() if hasattr(value, "get_secret_value") else value)


def mailgun_factory(config: Mapping[str, Any]) -> MailgunTransport:
    require_httpx("mailgun", "mailgun")
    domain, secret = config.get("domain"), config.get("secret")
    if not domain:
        raise ConfigurationError("The mailgun mail transport needs the option 'domain' (your Mailgun sending domain)")
    if not secret:
        raise ConfigurationError("The mailgun mail transport needs the option 'secret' (your Mailgun API key)")
    try:
        timeout = float(config.get("timeout", 30.0))
    except (TypeError, ValueError):
        raise ConfigurationError("The mailgun mail transport option 'timeout' must be a number") from None
    return MailgunTransport(
        str(domain), _secret_text(secret), check_endpoint("mailgun", str(config.get("endpoint") or "https://api.mailgun.net")), timeout
    )
