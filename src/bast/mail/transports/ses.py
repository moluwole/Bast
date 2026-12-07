"""The Amazon SES transport: SES v2 `SendEmail` over HTTP with raw MIME content, signed with Bast's
own Signature V4 (`bast.mail.sigv4`), over `httpx` (install `bast[ses]`). Signing is Bast's own;
aiobotocore is used only to find AWS credentials (the chain below), never to call SES.

Credentials are the `key`/`secret` (and `token`) options, or, with neither, AWS's standard chain
(environment, `~/.aws` profile, EC2/ECS/Lambda roles, IRSA, SSO; `bast.mail.transports.aws_credentials`),
read again when they expire.

The message is built by the same MIME builder SMTP uses, so HTML, Unicode and attachments behave the
same. Bcc recipients are in the request's `Destination` only, never in a header.

The secret key, the session token and the request signature never appear in the repr, in an error
or in a log line."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import json
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from email.utils import formataddr, parseaddr
from typing import TYPE_CHECKING, Any

from bast.errors import ConfigurationError
from bast.mail.message import Message
from bast.mail.mime import build_mime, check_attachments
from bast.mail.sigv4 import sign_request
from bast.mail.transport import MailError, PermanentMailError, RetryableMailError, Sent
from bast.mail.transports.aws_credentials import ChainCredentials, CredentialsFailed, NoCredentials, require_aiobotocore
from bast.mail.transports.http import HttpSession, check_endpoint, require_httpx

if TYPE_CHECKING:
    import httpx

logger = logging.getLogger("bast.mail")

SERVICE = "ses"
_PATH = "/v2/email/outbound-emails"
_REGION = re.compile(r"[a-z0-9-]+")
# SES tag names and values: ASCII letters, digits, underscores and dashes, at most 256 characters.
_TAG = re.compile(r"[A-Za-z0-9_-]{1,256}")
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


def _ascii_address(value: str, *, keep_name: bool = False) -> str:
    """The address with its domain in Punycode (IDNA); with `keep_name`, the display name too as an
    RFC 2047 encoded word, so the result is 7-bit ASCII. Without a name it is the bare address."""
    name, address = parseaddr(value)
    address = address or value
    local, at, domain = address.rpartition("@")
    if at:
        try:
            domain = domain.encode("idna").decode("ascii")
        except UnicodeError:
            pass  # not encodable: SES refuses it with a permanent error
        address = f"{local}@{domain}"
    if keep_name and name:
        return formataddr((name, address), charset="utf-8")
    return address


def _wire(addresses: Sequence[str]) -> tuple[str, ...]:
    return tuple(_ascii_address(a, keep_name=True) for a in addresses)


def _address(value: str) -> str:
    return _ascii_address(value)


class SesTransport:
    def __init__(
        self,
        key: str | None,
        secret: str | None,
        region: str,
        token: str | None = None,
        endpoint: str | None = None,
        timeout: float = 30.0,
        *,
        profile: str | None = None,
        client: httpx.AsyncClient | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """`key` and `secret` both given: static credentials. Both None: AWS's standard chain
        (`profile` names the `~/.aws` profile). `client` and `clock` are for testing: a client built
        on an `httpx.MockTransport`, and a fixed signing time."""
        if (key is None) != (secret is None):
            raise ConfigurationError(
                f"The ses mail transport needs the option '{'secret' if secret is None else 'key'}' "
                "as well (or neither, to use AWS's credential chain)"
            )
        if not _REGION.fullmatch(region):
            raise ConfigurationError(f"The ses mail transport option 'region' is not an AWS region name: {region!r}")
        self.region = region
        self.url = (endpoint.rstrip("/") if endpoint else f"https://email.{region}.amazonaws.com") + _PATH
        if profile and key is not None:
            raise ConfigurationError(
                "The ses mail transport option 'profile' (SES_PROFILE) cannot be combined with the static "
                "'key' and 'secret' (SES_KEY, SES_SECRET): use one or the other"
            )
        self._timeout = timeout
        self._static = (key, secret, token or None) if key is not None and secret is not None else None
        self._chain = None if self._static else ChainCredentials(profile)
        self._known_secrets: list[str] = [s for s in (secret, token) if s]  # shared with the HttpSession
        self._current: tuple[str, ...] = ()  # the chain's latest secret and token
        self._previous: tuple[str, ...] = ()
        self._clock = clock or (lambda: datetime.now(UTC))
        self._session = HttpSession(
            "SES",
            timeout=timeout,
            secrets=self._known_secrets,
            client=client,
            error_code=_error_code,
            code_kinds=_RETRYABLE_CODES,
            redact=(_SIGNATURE,),
        )

    def __repr__(self) -> str:
        return f"SesTransport(region={self.region!r}, url={self.url!r})"

    def check_credentials(self) -> None:
        """Startup check: the chain, if used, yields credentials now (bounded; ConfigurationError if not)."""
        if self._chain is not None:
            self._chain.check_at_startup()

    async def _credentials(self) -> tuple[str, str, str | None]:
        if self._static is not None:
            key, secret, token = self._static
            return key, secret, token
        assert self._chain is not None
        try:
            key, secret, token = await asyncio.wait_for(self._chain.current(), self._timeout)
        except NoCredentials:  # startup found some, so this is a lookup that failed quietly: worth a retry
            raise RetryableMailError("SES found no AWS credentials this time") from None
        except CredentialsFailed as error:
            raise RetryableMailError(f"SES could not resolve AWS credentials ({error})") from None
        except TimeoutError:
            raise RetryableMailError("SES timed out resolving AWS credentials") from None
        current = tuple(v for v in (secret, token) if v)
        if current != self._current:  # rotated: redact this and the previous pair, forget older ones
            self._previous, self._current = self._current, current
            self._known_secrets[:] = [*self._previous, *self._current]  # in place: the HttpSession holds this list
        return key, secret, token

    async def send(self, message: Message, *, sender: str) -> Sent:
        check_attachments(message)
        mime_message: Message | None = None
        kind = ""
        try:
            mime_message = dataclasses.replace(
                message, to=_wire(message.to), cc=_wire(message.cc), reply_to=_wire(message.reply_to)
            )
        except ValueError as error:  # a field changed after `Message` checked it
            kind = type(error).__name__
        if mime_message is None:  # raised outside the `except`, so the exception has no __context__ (it may quote the message)
            raise PermanentMailError(f"The message could not be built as MIME ({kind})")
        raw = build_mime(mime_message, sender=_ascii_address(sender, keep_name=True))
        destination: dict[str, list[str]] = {"ToAddresses": [_address(a) for a in message.to]}
        if message.cc:
            destination["CcAddresses"] = [_address(a) for a in message.cc]
        if message.bcc:
            destination["BccAddresses"] = [_address(a) for a in message.bcc]
        payload: dict[str, Any] = {"FromEmailAddress": _ascii_address(sender, keep_name=True), "Destination": destination}
        if message.reply_to:
            payload["ReplyToAddresses"] = [_address(a) for a in message.reply_to]
        data = raw.as_bytes(policy=raw.policy.clone(linesep="\r\n"))  # the line ends SMTP sends
        payload["Content"] = {"Raw": {"Data": base64.b64encode(data).decode("ascii")}}
        tags: list[dict[str, str]] = []
        for name, value in message.tags.items():
            if _TAG.fullmatch(name) and _TAG.fullmatch(value):
                tags.append({"Name": name, "Value": value})
            else:
                logger.debug("SES cannot carry the tag %r; sending without it", name)  # tags are optional metadata
        if tags:
            payload["EmailTags"] = tags
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")  # the exact bytes that are signed
        key, secret, token = await self._credentials()
        headers = {"Content-Type": "application/json"}
        headers.update(
            sign_request(
                method="POST", url=self.url, headers=headers, body=body, key=key, secret=secret,
                region=self.region, service=SERVICE, now=self._clock(), token=token,
            )
        )
        return await self._session.post(self.url, id_field="MessageId", headers=headers, content=body)

    async def close(self) -> None:
        await self._session.close()


def _text(value: Any) -> str:
    return str(value.get_secret_value() if hasattr(value, "get_secret_value") else value)


def ses_factory(config: Mapping[str, Any]) -> SesTransport:
    require_httpx("ses", "ses")
    if not config.get("region"):
        raise ConfigurationError("The ses mail transport needs the option 'region'")
    key, secret = config.get("key"), config.get("secret")
    for name, value in (("key", key), ("secret", secret)):
        if not value and (key or secret):
            raise ConfigurationError(
                f"The ses mail transport needs the option '{name}' as well (or neither, to use AWS's credential chain)"
            )
    try:
        timeout = float(config.get("timeout", 30.0))
    except (TypeError, ValueError):
        raise ConfigurationError("The ses mail transport option 'timeout' must be a number") from None
    token, endpoint, profile = config.get("token"), config.get("endpoint"), config.get("profile")
    if not key:
        require_aiobotocore()
    transport = SesTransport(
        _text(key) if key else None,
        _text(secret) if secret else None,
        str(config["region"]),
        _text(token) if token else None,
        check_endpoint("ses", str(endpoint)) if endpoint else None,
        timeout,
        profile=str(profile) if profile else None,
    )
    transport.check_credentials()
    return transport
