"""The Resend transport: `POST {endpoint}/emails` with JSON, over `httpx` (install `bast[resend]`).
No Resend SDK."""

from __future__ import annotations

import base64
import logging
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from bast.errors import ConfigurationError
from bast.mail.message import Message
from bast.mail.mime import check_attachments
from bast.mail.transport import PermanentMailError, RetryableMailError, Sent, idempotency_key
from bast.mail.transports.http import HttpSession, check_endpoint, require_httpx

if TYPE_CHECKING:
    import httpx

logger = logging.getLogger("bast.mail")

# Resend tag names and values (others are dropped, logged by name at debug level): ASCII letters, numbers, underscores and dashes, at most 256 characters.
_TAG = re.compile(r"[A-Za-z0-9_-]{1,256}")

_CODE_KINDS: dict[str, type[RetryableMailError] | type[PermanentMailError]] = {
    # The first request with this key is still being handled: once it is done, a retry gets its answer.
    "concurrent_idempotent_requests": RetryableMailError,
    # The key was used within 24 hours for a different message: sending this one again cannot succeed.
    "invalid_idempotent_request": PermanentMailError,
}


def _error_code(response: httpx.Response) -> str | None:
    """Resend's error name, the `name` field of its JSON error body."""
    try:
        body: Any = response.json()
    except ValueError:
        return None
    name: Any = body.get("name") if isinstance(body, dict) else None  # type: ignore[reportUnknownMemberType]
    return name if isinstance(name, str) and name else None


class ResendTransport:
    def __init__(
        self,
        key: str,
        endpoint: str = "https://api.resend.com",
        timeout: float = 30.0,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        """`client` is for testing: a client built on an `httpx.MockTransport`."""
        self.endpoint = endpoint.rstrip("/")
        self._key = key
        self._session = HttpSession(
            "Resend", timeout=timeout, secrets=(key,), client=client, error_code=_error_code, code_kinds=_CODE_KINDS
        )

    def __repr__(self) -> str:
        return f"ResendTransport(endpoint={self.endpoint!r})"

    async def send(self, message: Message, *, sender: str) -> Sent:
        check_attachments(message)
        tags: list[dict[str, str]] = []
        for name, value in message.tags.items():
            if _TAG.fullmatch(name) and _TAG.fullmatch(value):
                tags.append({"name": name, "value": value})
            else:  # tags are optional metadata: send without this one, as SES does
                logger.debug("Resend cannot carry the tag %r; sending without it", name)
        body: dict[str, Any] = {"from": sender, "to": list(message.to)}
        if message.cc:
            body["cc"] = list(message.cc)
        if message.bcc:
            body["bcc"] = list(message.bcc)
        if message.reply_to:
            body["reply_to"] = list(message.reply_to)
        body["subject"] = message.subject
        if message.text is not None:
            body["text"] = message.text
        if message.html is not None:
            body["html"] = message.html
        if message.headers:
            body["headers"] = dict(message.headers)
        if message.attachments:
            body["attachments"] = [
                {
                    "filename": a.filename,
                    "content": base64.b64encode(a.content).decode("ascii"),
                    "content_type": a.content_type,
                }
                for a in message.attachments
            ]
        if tags:
            body["tags"] = tags
        headers = {"Authorization": f"Bearer {self._key}"}
        key = idempotency_key()
        if key is not None:  # a queued mail: its retries carry the same key, so Resend sends it once
            headers["Idempotency-Key"] = key
        return await self._session.post(f"{self.endpoint}/emails", headers=headers, json=body)

    async def close(self) -> None:
        await self._session.close()


def resend_factory(config: Mapping[str, Any]) -> ResendTransport:
    require_httpx("resend", "resend")
    key = config.get("key")
    if not key:
        raise ConfigurationError("The resend mail transport needs the option 'key' (your Resend API key)")
    try:
        timeout = float(config.get("timeout", 30.0))
    except (TypeError, ValueError):
        raise ConfigurationError("The resend mail transport option 'timeout' must be a number") from None
    secret = key.get_secret_value() if hasattr(key, "get_secret_value") else key
    return ResendTransport(str(secret), check_endpoint("resend", str(config.get("endpoint") or "https://api.resend.com")), timeout)
