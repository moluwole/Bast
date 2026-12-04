"""The Amazon SES transport: SES v2 `SendEmail` over HTTP with raw MIME content, signed with Bast's
own Signature V4 (`bast.mail.sigv4`), over `httpx` (install `bast[ses]`). No AWS SDK.

The message is built by the same MIME builder SMTP uses, so HTML, Unicode and attachments behave the
same. Bcc recipients are in the request's `Destination` only, never in a header.

The secret key, the session token and the request signature never appear in the repr, in an error
or in a log line."""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from email.utils import parseaddr
from typing import TYPE_CHECKING, Any

from bast.errors import ConfigurationError
from bast.mail.message import Message
from bast.mail.mime import build_mime
from bast.mail.sigv4 import sign_request
from bast.mail.transport import MailError, RetryableMailError, Sent
from bast.mail.transports.http import HttpSession, require_httpx

if TYPE_CHECKING:
    import httpx

SERVICE = "ses"
_PATH = "/v2/email/outbound-emails"
_REGION = re.compile(r"[a-z0-9-]+")
_SIGNATURE = re.compile(r"[0-9a-fA-F]{64}")

# Errors SES names that are worth retrying whatever the status; every other 4xx is permanent
# (MessageRejected, MailFromDomainNotVerifiedException, AccountSuspendedException,
# SendingPausedException, BadRequestException, NotFoundException, ...), 429 and 5xx retry.
_RETRYABLE_CODES: dict[str, type[MailError]] = {
    code: RetryableMailError
    for code in (
        "TooManyRequestsException",
        "LimitExceededException",
        "ThrottlingException",
        "RequestLimitExceeded",
        "ServiceUnavailable",
        "InternalFailure",
    )
}


def _error_code(response: httpx.Response) -> str | None:
    """SES's error name: the `x-amzn-ErrorType` header, or `__type`/`code` in the JSON body, without
    any `namespace#` prefix or `:url` suffix."""
    raw: Any = response.headers.get("x-amzn-errortype")
    if not raw:
        try:
            body: Any = response.json()
        except ValueError:
            return None
        if isinstance(body, dict):
            raw = body.get("__type") or body.get("code")  # type: ignore[reportUnknownMemberType]
    if not isinstance(raw, str) or not raw:
        return None
    return raw.split(":", 1)[0].rpartition("#")[2] or None


def _address(value: str) -> str:
    return parseaddr(value)[1] or value


class SesTransport:
    def __init__(
        self,
        key: str,
        secret: str,
        region: str,
        token: str | None = None,
        endpoint: str | None = None,
        timeout: float = 30.0,
        *,
        client: httpx.AsyncClient | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """`client` and `clock` are for testing: a client built on an `httpx.MockTransport`, and a
        fixed signing time."""
        if not _REGION.fullmatch(region):
            raise ConfigurationError(f"The ses mail transport option 'region' is not an AWS region name: {region!r}")
        self.region = region
        self.url = (endpoint.rstrip("/") if endpoint else f"https://email.{region}.amazonaws.com") + _PATH
        self._key = key
        self._secret = secret
        self._token = token or None
        self._clock = clock or (lambda: datetime.now(UTC))
        self._session = HttpSession(
            "SES",
            timeout=timeout,
            secrets=tuple(s for s in (secret, self._token) if s),
            client=client,
            error_code=_error_code,
            code_kinds=_RETRYABLE_CODES,
            redact=(_SIGNATURE,),
        )

    def __repr__(self) -> str:
        return f"SesTransport(region={self.region!r}, url={self.url!r})"

    async def send(self, message: Message, *, sender: str) -> Sent:
        raw = build_mime(message, sender=sender)
        destination: dict[str, list[str]] = {"ToAddresses": [_address(a) for a in message.to]}
        if message.cc:
            destination["CcAddresses"] = [_address(a) for a in message.cc]
        if message.bcc:
            destination["BccAddresses"] = [_address(a) for a in message.bcc]
        payload: dict[str, Any] = {"FromEmailAddress": sender, "Destination": destination}
        if message.reply_to:
            payload["ReplyToAddresses"] = [_address(a) for a in message.reply_to]
        data = raw.as_bytes(policy=raw.policy.clone(linesep="\r\n"))  # the line ends SMTP sends
        payload["Content"] = {"Raw": {"Data": base64.b64encode(data).decode("ascii")}}
        if message.tags:
            payload["EmailTags"] = [{"Name": name, "Value": value} for name, value in message.tags.items()]
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")  # the exact bytes that are signed
        headers = {"Content-Type": "application/json"}
        headers.update(
            sign_request(
                method="POST", url=self.url, headers=headers, body=body, key=self._key, secret=self._secret,
                region=self.region, service=SERVICE, now=self._clock(), token=self._token,
            )
        )
        return await self._session.post(self.url, id_field="MessageId", headers=headers, content=body)

    async def close(self) -> None:
        await self._session.close()


def _text(value: Any) -> str:
    return str(value.get_secret_value() if hasattr(value, "get_secret_value") else value)


def ses_factory(config: Mapping[str, Any]) -> SesTransport:
    require_httpx("ses", "ses")
    for name in ("key", "secret", "region"):
        if not config.get(name):
            raise ConfigurationError(f"The ses mail transport needs the option '{name}'")
    try:
        timeout = float(config.get("timeout", 30.0))
    except (TypeError, ValueError):
        raise ConfigurationError("The ses mail transport option 'timeout' must be a number") from None
    token, endpoint = config.get("token"), config.get("endpoint")
    return SesTransport(
        _text(config["key"]),
        _text(config["secret"]),
        str(config["region"]),
        _text(token) if token else None,
        str(endpoint) if endpoint else None,
        timeout,
    )
