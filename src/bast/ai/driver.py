"""The driver interface: Bast's own message, tool and reply types, and the contract a provider driver meets.

Nothing here imports a provider SDK. A driver maps these types to and from its provider, and raises the
driver errors below, never the provider's exceptions (nor a `BastError`: Bast passes a `BastError` from a
driver through unchanged, trusting it to carry no provider text).

The contract every driver meets (`bast.testing.ai.DriverSuite` checks what it can):

- **No provider or prompt text in an exception.** A driver error's message is a fixed phrase of the driver's
  own. Never put the provider's error body, the prompt or the answer in it, nor chain the SDK's exception
  (`raise ... from None`): the SDK's message can echo the request. Bast logs a driver error as the model, its
  type and its `request_id` only, and answers the caller with an error of its own.
- **Usage** (`Usage`) counts the provider's tokens for one attempt: `input` is uncached input only;
  `cache_read` and `cache_write` are counted apart and are never part of `input`; `output` is every output
  token billed, thinking included. Set `Capabilities.cache_tokens` when the driver reports cache tokens.
- **A refusal the provider returns as an answer** (as Anthropic does, billed) is a `ModelReply` with
  `stop="refused"`, its `refusal_category` and its usage, not a `RefusedError`. `RefusedError` is for a
  provider that refuses with an error status.
- **Errors carry what is known:** `usage` when the provider reported tokens for the failed attempt (None when
  unknown: Bast then records a conservative estimate, except for a `RateLimitedError`, which counts as zero),
  `retry_after` from the provider's header, and the provider's `request_id`. A request known not to have been
  billed passes `usage=Usage()`: a 400 or other 4xx rejection (`RequestRejected`), a 529 overloaded answer or a
  503 with no generation (`TemporaryError`), a connection that never opened. Keep None for what may have been
  billed: a timeout after sending, a dropped stream, anything unknown.
- **Which error a failure is.** `TemporaryError` (retried) is only for a failure known to be before or without
  any processing: a connection that never opened (a connect error or connect timeout), a 529 overloaded, a 503
  that generated nothing. An SDK read or response timeout after the request was sent is `DriverTimeout`, never
  `TemporaryError`: the provider may still be generating, and billing, the answer, so Bast does not retry it
  (as with its own attempt timeout) and ends the call as `AiUnavailable`. Set the SDK's own retries to 0 (Bast
  retries, inside one deadline), and give the SDK no total or read timeout shorter than `request.timeout`
  (`request.timeout` plus a margin, or none), so that Bast's own attempt timer decides.
- **Copy `output_schema` before changing it** (for a provider's strict-mode rules): the same dict is shared.
- **`Message.provider_content`** is used only when the driver recognises it as its own (tag what it stores,
  for example with the driver name); otherwise the driver rebuilds the message from `content`.
- **Tools are sent in a stable order, sorted by name**, so a provider's prompt cache can reuse the prefix.
- **`check_model` is required.** Bast calls it at startup for each named model and refuses to start without it:
  it raises `ConfigurationError` for a model id the provider does not serve and for an option the driver does
  not know, and answers `Capabilities` or None. A misconfigured model fails at boot, not on its first call.
"""

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

__all__ = [
    "Capabilities",
    "Driver",
    "DriverError",
    "DriverFactory",
    "DriverStream",
    "DriverTimeout",
    "Embeddings",
    "Finished",
    "Message",
    "ModelReply",
    "ModelRequest",
    "Part",
    "RateLimitedError",
    "RefusedError",
    "RequestRejected",
    "StreamEvent",
    "TemporaryError",
    "TextDelta",
    "TextPart",
    "ToolCall",
    "ToolDef",
    "ToolResult",
    "Usage",
]


@dataclass(frozen=True)
class TextPart:
    text: str


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: Mapping[str, Any]


@dataclass(frozen=True)
class ToolResult:
    call_id: str
    content: str
    is_error: bool = False


Part = TextPart | ToolCall | ToolResult


@dataclass(frozen=True)
class Message:
    role: Literal["user", "assistant"]
    content: str | Sequence[Part]
    provider_content: object = None
    """Set on an assistant message built from a reply; a driver sends it back unchanged instead of
    rebuilding the content from `content`."""

    @classmethod
    def from_reply(cls, reply: "ModelReply") -> "Message":
        """The assistant message that replays `reply`: its text and tool calls, and its `provider_content`."""
        parts: list[Part] = [TextPart(reply.text)] if reply.text else []
        parts.extend(reply.tool_calls)
        return cls(role="assistant", content=parts, provider_content=reply.provider_content)


@dataclass(frozen=True)
class ToolDef:
    name: str
    description: str
    input_schema: Mapping[str, Any]


@dataclass(frozen=True)
class ModelRequest:
    model: str
    system: str | None
    messages: Sequence[Message]
    tools: Sequence[ToolDef] = ()
    output_schema: Mapping[str, Any] | None = None
    max_output: int = 16000
    options: Mapping[str, Any] = field(default_factory=lambda: dict[str, Any]())
    timeout: float = 120.0
    """Seconds Bast gives the attempt (its own timer decides): the SDK's own timeouts must not be shorter."""


@dataclass(frozen=True)
class Usage:
    """One attempt's tokens, as the provider counts them."""

    input: int = 0
    """Uncached input tokens only: cache reads and writes are never part of it."""
    output: int = 0
    cache_read: int = 0
    """Input tokens read from the provider's prompt cache."""
    cache_write: int = 0
    """Input tokens written to the provider's prompt cache. Priced at the model's one `cache_write` price, which
    is right while every write uses one cache lifetime: a provider that prices its lifetimes apart (Anthropic's
    5-minute writes at 1.25 times input, its 1-hour writes at 2 times) needs the price of the lifetime used."""


@dataclass(frozen=True)
class ModelReply:
    text: str
    tool_calls: Sequence[ToolCall]
    stop: Literal["end", "max_output", "tool_calls", "refused"]
    usage: Usage
    provider_content: object = None
    refusal_category: str | None = None
    """Set with `stop == "refused"`: the provider's classification of the refusal (never shown to callers)."""
    model: str | None = None
    """The provider's id of the model that actually answered, when it says (a server-side fallback can answer
    from another model); recorded as the usage row's `provider_model`."""


@dataclass(frozen=True)
class TextDelta:
    text: str


@dataclass(frozen=True)
class Finished:
    reply: ModelReply


StreamEvent = TextDelta | Finished


@dataclass(frozen=True)
class Embeddings:
    vectors: list[list[float]]
    usage: Usage


@dataclass(frozen=True)
class Capabilities:
    tools: bool
    structured_output: bool
    streaming: bool
    embeddings: bool
    cache_tokens: bool = False
    """The driver reports cache reads and writes (`Usage.cache_read`, `Usage.cache_write`): a positive limit then
    needs the model's `cache_read` and `cache_write` prices."""


class DriverError(Exception):
    """A provider failure, in Bast's terms. The message is the driver's own fixed phrase: never the provider's
    text or the prompt's.

    `usage` is the attempt's tokens when the provider reported them (None: unknown, and Bast records an
    estimate, or zero for a `RateLimitedError`; `Usage()`: known not to have been billed, as a 400 or a 529 is),
    `retry_after` the provider's wait in seconds, and `request_id` the provider's id of the request, which Bast
    logs."""

    def __init__(
        self,
        message: str = "",
        *,
        usage: Usage | None = None,
        retry_after: float | None = None,
        request_id: str | None = None,
    ) -> None:
        if retry_after is not None and not (math.isfinite(retry_after) and retry_after >= 0):
            raise ValueError(f"retry_after must be a finite number of seconds, zero or more, got {retry_after!r}")
        super().__init__(message)
        self.usage = usage
        self.retry_after = retry_after
        self.request_id = request_id


class TemporaryError(DriverError):
    """A failure known to be before or without any processing, so worth retrying (after `retry_after` seconds
    when it says): a connection that never opened, a 529 overloaded, a 503 that generated nothing. Never a
    timeout after the request was sent: that is `DriverTimeout`."""


class DriverTimeout(DriverError):
    """The SDK's read or response timeout after the request was sent (R42). The provider may still be generating,
    and billing, the answer, so Bast treats it as its own attempt timeout: not retried, the attempt's `usage`
    recorded when the provider reported it (else an estimate), and the call ended as `AiUnavailable`."""


class RateLimitedError(DriverError):
    """The provider's rate limit: worth retrying after `retry_after` seconds when it says."""

    def __init__(self, message: str = "rate limited", **fields: Any) -> None:
        super().__init__(message, **fields)


class RefusedError(DriverError):
    """The model refused the request with an error status. Not retried. (A refusal returned as an answer is a
    `ModelReply` with `stop="refused"` instead.)"""

    def __init__(self, message: str = "refused", *, category: str | None = None, **fields: Any) -> None:
        super().__init__(message, **fields)
        self.category = category


class RequestRejected(DriverError):
    """The provider rejected the request (a 4xx other than a rate limit). Not retried."""


class DriverStream(Protocol):
    """A streamed answer: its events, in order, ending in `Finished`; and `usage`, the tokens seen so far."""

    @property
    def usage(self) -> Usage:
        """The tokens the provider has reported so far for this stream (its input once the stream starts, the
        whole reply's once it finishes); still readable after `aclose()`."""
        ...

    def __aiter__(self) -> "DriverStream": ...

    async def __anext__(self) -> StreamEvent: ...

    async def aclose(self) -> None: ...


class Driver(Protocol):
    name: str
    capabilities: Capabilities
    """The driver's own; `check_model` can answer a named model's instead."""

    def check_model(self, model: str, kind: str, options: Mapping[str, Any]) -> Capabilities | None:
        """Required: called at startup for each named model on this driver (`model` the provider's id, `kind`
        "chat" or "embeddings", `options` the model's). Raise `ConfigurationError` for a model id the provider does
        not serve (when the driver can know it without a call) and for an option the driver does not know, and
        answer the model's capabilities, or None for the driver's own. Startup refuses a driver without its own
        `check_model` (this `...` body, inherited by subclassing the protocol, does not count)."""
        ...

    async def generate(self, request: ModelRequest) -> ModelReply: ...

    def stream(self, request: ModelRequest) -> DriverStream: ...

    async def embed(
        self, model: str, texts: list[str], timeout: float, *, purpose: Literal["query", "document"] | None = None
    ) -> Embeddings:
        """One vector per text, in order. `purpose` says whether the texts are search queries or stored
        documents, for providers whose embeddings differ by input type; a driver that does not need it ignores
        it."""
        ...

    async def close(self) -> None: ...


# (provider name, options) to a driver; raises ConfigurationError for a bad option.
DriverFactory = Callable[[str, Mapping[str, Any]], Driver]
