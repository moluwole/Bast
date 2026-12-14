"""The driver interface: Bast's own message, tool and reply types, and the contract a provider driver meets.

Nothing here imports a provider SDK. A driver maps these types to and from its provider, and raises the
driver errors below, never the provider's exceptions.
"""

import math
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

__all__ = [
    "Capabilities",
    "Driver",
    "DriverError",
    "DriverFactory",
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
    timeout: float = 60.0


@dataclass(frozen=True)
class Usage:
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0


@dataclass(frozen=True)
class ModelReply:
    text: str
    tool_calls: Sequence[ToolCall]
    stop: Literal["end", "max_output", "tool_calls", "refused"]
    usage: Usage
    provider_content: object = None
    refusal_category: str | None = None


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


class DriverError(Exception):
    """A provider failure, in Bast's terms. The provider's own message is not carried."""


class TemporaryError(DriverError):
    """Connection, timeout, 5xx or overloaded: worth retrying."""


class RateLimitedError(DriverError):
    """The provider's rate limit: worth retrying after `retry_after` seconds when it says."""

    def __init__(self, message: str = "rate limited", *, retry_after: float | None = None) -> None:
        if retry_after is not None and not (math.isfinite(retry_after) and retry_after >= 0):
            raise ValueError(f"retry_after must be a finite number of seconds, zero or more, got {retry_after!r}")
        super().__init__(message)
        self.retry_after = retry_after


class RefusedError(DriverError):
    """The model refused the request. Not retried."""

    def __init__(self, message: str = "refused", *, category: str | None = None) -> None:
        super().__init__(message)
        self.category = category


class RequestRejected(DriverError):
    """The provider rejected the request (a 4xx other than a rate limit). Not retried."""


class Driver(Protocol):
    name: str
    capabilities: Capabilities

    async def generate(self, request: ModelRequest) -> ModelReply: ...

    def stream(self, request: ModelRequest) -> AsyncIterator[StreamEvent]: ...

    async def embed(self, model: str, texts: list[str], timeout: float) -> Embeddings: ...

    async def close(self) -> None: ...


# (provider name, options) to a driver; raises ConfigurationError for a bad option.
DriverFactory = Callable[[str, Mapping[str, Any]], Driver]
