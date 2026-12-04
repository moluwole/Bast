"""The HTTP pieces shared by the API transports (Mailgun, Resend, SES): the lazy `httpx` import,
one owned `httpx.AsyncClient`, and the mapping of responses and failures to `Sent`,
`RetryableMailError` and `PermanentMailError`.

Importing this module never imports `httpx`; only a transport that is built or used does.

Secrets stay out of every error: messages carry the status and the provider's short error text
(redacted of the transport's secrets, cut to 200 characters) and never the request, its headers or
its body, and an `httpx` exception, which holds the request, is never chained to the error raised.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from types import ModuleType
from typing import TYPE_CHECKING, Any

from bast.errors import ConfigurationError
from bast.mail.transport import MailError, PermanentMailError, RetryableMailError, Sent

if TYPE_CHECKING:
    import httpx

MAX_ERROR_TEXT = 200


def require_httpx(transport: str, extra: str) -> ModuleType:
    """The `httpx` module, or a ConfigurationError naming the extra that installs it."""
    try:
        import httpx
    except ImportError:
        raise ConfigurationError(
            f"the {transport} transport needs bast[{extra}]: pip install 'bast[{extra}]'"
        ) from None
    return httpx


def _provider_text(response: httpx.Response) -> str:
    """The provider's own short error text from a JSON body, or '' (an unstructured body, which may
    be an HTML page or echo the request, is never quoted)."""
    try:
        body: Any = response.json()
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    for key in ("message", "error", "detail"):
        value: Any = body.get(key)  # type: ignore[reportUnknownMemberType]
        if isinstance(value, dict):
            value = value.get("message")  # type: ignore[reportUnknownMemberType]
        if isinstance(value, str) and value.strip():
            return value
    return ""


ErrorCode = Callable[["httpx.Response"], "str | None"]
_CODE = re.compile(r"[A-Za-z0-9_.]{1,64}")


def error_message(
    provider: str,
    response: httpx.Response,
    *,
    secrets: Sequence[str],
    code: str | None = None,
    redact: Sequence[re.Pattern[str]] = (),
) -> str:
    """`<provider> API returned <status> (<code>): <short error text>`, safe to raise and log.
    `redact` patterns are masked in the text as well as the `secrets` (for values not known up front,
    such as a request signature the provider echoes)."""
    text = " ".join(_provider_text(response).split())
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    for pattern in redact:
        text = pattern.sub("***", text)
    text = text[:MAX_ERROR_TEXT]
    label = f" ({code})" if code else ""
    return f"{provider} API returned {response.status_code}{label}" + (f": {text}" if text else "")


def classify_response(
    provider: str,
    response: httpx.Response,
    *,
    secrets: Sequence[str],
    id_field: str = "id",
    error_code: ErrorCode | None = None,
    code_kinds: Mapping[str, type[MailError]] | None = None,
    redact: Sequence[re.Pattern[str]] = (),
) -> Sent | MailError:
    """`Sent` for 2xx; a retryable error for 429 and 5xx; a permanent one for anything else.

    A provider that names its errors passes `error_code` (the code from a failed response) and
    `code_kinds` (code to error class); a known code decides the class whatever the status. A code that
    is not a plain identifier is dropped."""
    status = response.status_code
    if 200 <= status < 300:
        try:
            body: Any = response.json()
        except ValueError:
            return Sent(None)
        provider_id: Any = body.get(id_field) if isinstance(body, dict) else None  # type: ignore[reportUnknownMemberType]
        return Sent(provider_id if isinstance(provider_id, str) else None)
    kind: type[MailError] = RetryableMailError if status == 429 or status >= 500 else PermanentMailError
    code = error_code(response) if error_code is not None else None
    if code is not None and not _CODE.fullmatch(code):
        code = None
    if code is not None and code_kinds is not None and code in code_kinds:
        kind = code_kinds[code]
    return kind(error_message(provider, response, secrets=secrets, code=code, redact=redact))


def classify_exception(provider: str, error: Exception) -> MailError:
    """Network errors, timeouts and undecodable responses are worth retrying; an unusable URL or
    scheme and a redirect loop are not (the same configuration fails again). Names the class only."""
    import httpx  # the error came from httpx, so it is installed

    name = type(error).__name__
    if isinstance(error, httpx.InvalidURL):
        return PermanentMailError(f"{provider} endpoint is not a valid URL")
    if isinstance(error, (httpx.UnsupportedProtocol, httpx.TooManyRedirects)):
        return PermanentMailError(f"{provider} request failed: {name}")
    return RetryableMailError(f"{provider} request failed: {name}")


class HttpSession:
    """The one `httpx.AsyncClient` a transport owns: created on first use, closed by `close()`.

    `client` is for tests: pass a client built on an `httpx.MockTransport`."""

    def __init__(
        self,
        provider: str,
        *,
        timeout: float,
        secrets: Sequence[str],
        client: httpx.AsyncClient | None = None,
        error_code: ErrorCode | None = None,
        code_kinds: Mapping[str, type[MailError]] | None = None,
        redact: Sequence[re.Pattern[str]] = (),
    ) -> None:
        self._provider = provider
        self._timeout = timeout
        self._secrets = tuple(secrets)
        self._client = client
        self._error_code = error_code
        self._code_kinds = code_kinds
        self._redact = tuple(redact)

    async def post(self, url: str, *, id_field: str = "id", **request: Any) -> Sent:
        """POST and map the outcome: `Sent`, or a raised `MailError` (never chained to an httpx error)."""
        httpx = require_httpx(self._provider.lower(), self._provider.lower())
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout)
        outcome: Sent | MailError
        try:
            response = await self._client.post(url, **request)
        except (httpx.RequestError, httpx.InvalidURL) as error:
            outcome = classify_exception(self._provider, error)
        else:
            outcome = classify_response(
                self._provider, response, secrets=self._secrets, id_field=id_field,
                error_code=self._error_code, code_kinds=self._code_kinds, redact=self._redact,
            )
        if isinstance(outcome, MailError):
            raise outcome  # outside the except block: no __context__ holding the request
        return outcome

    async def close(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()

