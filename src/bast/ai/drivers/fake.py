"""The fake driver: scripted replies, tool calls and stream pieces, with every request recorded, for tests."""

import hashlib
from collections import deque
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, fields
from typing import Any

from pydantic import SecretStr

from bast.ai.driver import (
    Capabilities,
    DriverError,
    Embeddings,
    Finished,
    ModelReply,
    ModelRequest,
    StreamEvent,
    TextDelta,
    Usage,
)
from bast.errors import ConfigurationError

_OPTIONS = ("api_key", "api_key_required", "dimensions", "capabilities")


@dataclass(frozen=True)
class _Streamed:
    pieces: list[str]
    reply: ModelReply


class FakeDriver:
    def __init__(
        self,
        name: str,
        *,
        dimensions: int = 8,
        capabilities: Capabilities | None = None,
        model_dimensions: Mapping[str, int] | None = None,
    ) -> None:
        self.name = name
        self.dimensions = dimensions
        """The length of a vector for a model `model_dimensions` does not name."""
        self.model_dimensions: Mapping[str, int] = dict(model_dimensions or {})
        """The length of each provider model's vectors (`fake_ai` sets each embeddings model's `dimensions`)."""
        self.capabilities = capabilities or Capabilities(True, True, True, True)
        self.requests: list[ModelRequest] = []
        self.last_usage: Usage | None = None
        """The input tokens of the reply whose stream was last closed early; None until then."""
        self._script: deque[ModelReply | DriverError | Sequence[str] | _Streamed] = deque()

    def script(self, *replies: ModelReply | DriverError | Sequence[str]) -> None:
        """Queue replies, in order. A sequence of strings is one streamed reply of those pieces."""
        self._script.extend(replies)

    def script_stream(self, pieces: Sequence[str], usage: Usage) -> None:
        """Queue one streamed reply of `pieces` whose final usage is `usage`."""
        text = "".join(pieces)
        self._script.append(_Streamed(list(pieces), ModelReply(text=text, tool_calls=[], stop="end", usage=usage)))

    def _next(self, request: ModelRequest) -> ModelReply | Sequence[str] | _Streamed:
        self.requests.append(request)
        if not self._script:
            raise AssertionError("the fake driver has no scripted reply left")
        item = self._script.popleft()
        if isinstance(item, DriverError):
            raise item
        return item

    @staticmethod
    def _as_reply(item: ModelReply | Sequence[str] | _Streamed) -> ModelReply:
        if isinstance(item, _Streamed):
            return item.reply
        if isinstance(item, ModelReply):
            return item
        return ModelReply(text="".join(item), tool_calls=[], stop="end", usage=Usage())

    async def generate(self, request: ModelRequest) -> ModelReply:
        return self._as_reply(self._next(request))

    async def stream(self, request: ModelRequest) -> AsyncIterator[StreamEvent]:
        self.last_usage = None
        item = self._next(request)
        reply = self._as_reply(item)
        pieces = item.pieces if isinstance(item, _Streamed) else [item.text] if isinstance(item, ModelReply) else item
        try:
            for piece in pieces:
                yield TextDelta(piece)
        except GeneratorExit:
            self.last_usage = Usage(input=reply.usage.input)
            raise
        yield Finished(reply)

    async def embed(self, model: str, texts: list[str], timeout: float) -> Embeddings:
        size = self.model_dimensions.get(model, self.dimensions)
        vectors = [self._vector(text, size) for text in texts]
        return Embeddings(vectors=vectors, usage=Usage(input=sum(len(t.split()) for t in texts)))

    @staticmethod
    def _vector(text: str, size: int) -> list[float]:
        digest = hashlib.sha256(text.encode()).digest()
        return [digest[i % len(digest)] / 255 + (i // len(digest)) * 0.001 for i in range(size)]

    async def close(self) -> None:
        return None


def fake_factory(name: str, options: Mapping[str, Any]) -> FakeDriver:
    unknown = sorted(set(options) - set(_OPTIONS))
    if unknown:
        raise ConfigurationError(f"Unknown fake driver option {unknown[0]!r} (known: {', '.join(_OPTIONS)})")
    api_key: SecretStr | None = options.get("api_key")
    if options.get("api_key_required", False) and api_key is None:
        raise ConfigurationError("api_key is not set")
    dimensions = options.get("dimensions", 8)
    if not isinstance(dimensions, int) or isinstance(dimensions, bool) or dimensions < 1:
        raise ConfigurationError(f"dimensions must be a positive integer, got {dimensions!r}")
    flags = {f.name: True for f in fields(Capabilities)}
    for key, value in dict(options.get("capabilities") or {}).items():
        if key not in flags:
            raise ConfigurationError(f"Unknown capability {key!r} (known: {', '.join(flags)})")
        flags[key] = bool(value)
    return FakeDriver(name, dimensions=dimensions, capabilities=Capabilities(**flags))
