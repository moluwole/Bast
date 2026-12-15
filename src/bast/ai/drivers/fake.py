"""The fake driver: scripted replies, tool calls and stream pieces, with every request recorded, for tests."""

import hashlib
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields, replace
from typing import Any, Literal, cast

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

_OPTIONS = ("api_key", "api_key_required", "dimensions", "capabilities", "known_options", "known_models", "model_capabilities")


@dataclass(frozen=True)
class EmbedRequest:
    """One `embed` call the fake received."""

    model: str
    texts: list[str]
    timeout: float
    purpose: Literal["query", "document"] | None = None


@dataclass(frozen=True)
class _Streamed:
    pieces: list[str]
    reply: ModelReply
    error: DriverError | None = None


Scripted = ModelReply | DriverError | Sequence[str] | _Streamed


class FakeStream:
    """One streamed reply: its pieces, then `Finished` (or the scripted error); `usage` is its tokens so far."""

    def __init__(self, driver: "FakeDriver", request: ModelRequest) -> None:
        self._driver = driver
        self._request = request
        self._events: deque[StreamEvent | DriverError] | None = None
        self._final = Usage()
        self._closed = False
        self.usage = Usage()
        """The input tokens once the stream started; the whole reply's (or the error's) once it ended."""

    def __aiter__(self) -> "FakeStream":
        return self

    async def __anext__(self) -> StreamEvent:
        if self._closed:
            raise StopAsyncIteration
        if self._events is None:
            try:
                item = self._driver._next(self._request)  # pyright: ignore[reportPrivateUsage]
            except BaseException:
                self._closed = True  # a scripted error on the first event ends the stream: nothing is sent again
                raise
            reply = FakeDriver._as_reply(item)  # pyright: ignore[reportPrivateUsage]
            if isinstance(item, _Streamed):
                pieces, error = item.pieces, item.error
            elif isinstance(item, ModelReply):
                pieces, error = [item.text] if item.text else [], None
            else:
                pieces, error = list(item), None
            events: deque[StreamEvent | DriverError] = deque(TextDelta(piece) for piece in pieces)
            events.append(error if error is not None else Finished(reply))
            self._events = events
            self._final = (error.usage or Usage(input=reply.usage.input)) if error is not None else reply.usage
            self.usage = Usage(input=reply.usage.input)
        if not self._events:
            self._closed = True
            raise StopAsyncIteration
        event = self._events.popleft()
        if isinstance(event, DriverError):
            self._closed = True
            self.usage = self._final
            raise event
        if isinstance(event, Finished):
            self.usage = self._final
        return event

    async def aclose(self) -> None:
        self._closed = True


class FakeDriver:
    def __init__(
        self,
        name: str,
        *,
        dimensions: int = 8,
        capabilities: Capabilities | None = None,
        model_dimensions: Mapping[str, int] | None = None,
        known_options: Sequence[str] | set[str] | frozenset[str] | None = None,
        model_capabilities: Mapping[str, Capabilities] | None = None,
        known_models: Sequence[str] | set[str] | frozenset[str] | None = None,
    ) -> None:
        self.name = name
        self.dimensions = dimensions
        """The length of a vector for a model `model_dimensions` does not name."""
        self.model_dimensions: Mapping[str, int] = dict(model_dimensions or {})
        """The length of each provider model's vectors (`fake_ai` sets each embeddings model's `dimensions`)."""
        self.capabilities = capabilities or Capabilities(True, True, True, True)
        self.known_options: frozenset[str] | None = None if known_options is None else frozenset(known_options)
        """The model options `check_model` accepts; None accepts any."""
        self.known_models: frozenset[str] | None = None if known_models is None else frozenset(known_models)
        """The provider model ids `check_model` accepts; None accepts any."""
        self.model_capabilities: Mapping[str, Capabilities] = dict(model_capabilities or {})
        """What `check_model` answers for a provider model id; the driver's own for any other."""
        self.requests: list[ModelRequest] = []
        """Every `generate` and `stream` request, as the fake would send it (its tools sorted by name)."""
        self.embed_requests: list[EmbedRequest] = []
        """Every `embed` call."""
        self._script: deque[Scripted] = deque()

    def script(self, *replies: ModelReply | DriverError | Sequence[str]) -> None:
        """Queue replies, in order. A sequence of strings is one streamed reply of those pieces."""
        self._script.extend(replies)

    def script_stream(
        self,
        pieces: Sequence[str],
        usage: Usage,
        *,
        error: DriverError | None = None,
        stop: Literal["end", "max_output", "refused"] = "end",
        refusal_category: str | None = None,
    ) -> None:
        """Queue one streamed reply of `pieces` whose final usage is `usage`, its `stop` (and `refusal_category`).
        With `error`, the stream raises it after the pieces instead of finishing."""
        text = "".join(pieces)
        reply = ModelReply(text=text, tool_calls=[], stop=stop, usage=usage, refusal_category=refusal_category)
        self._script.append(_Streamed(list(pieces), reply, error))

    def check_model(self, model: str, kind: str, options: Mapping[str, Any]) -> Capabilities | None:
        if self.known_models is not None and model not in self.known_models:
            known = ", ".join(sorted(self.known_models)) or "none"
            raise ConfigurationError(f"unknown model {model!r} (known: {known})")
        if self.known_options is not None:
            unknown = sorted(set(options) - self.known_options)
            if unknown:
                known = ", ".join(sorted(self.known_options)) or "none"
                raise ConfigurationError(f"unknown model option {unknown[0]!r} (known: {known})")
        return self.model_capabilities.get(model)

    def _next(self, request: ModelRequest) -> ModelReply | Sequence[str] | _Streamed:
        if request.tools:
            request = replace(request, tools=sorted(request.tools, key=lambda tool: tool.name))
        self.requests.append(request)
        if not self._script:
            raise ConfigurationError(
                f"the fake driver has no scripted reply left (request #{len(self.requests)}): script one with "
                "fake.script(...)"
            )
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
        item = self._next(request)
        if isinstance(item, _Streamed) and item.error is not None:
            raise item.error
        return self._as_reply(item)

    def stream(self, request: ModelRequest) -> FakeStream:
        return FakeStream(self, request)

    async def embed(
        self, model: str, texts: list[str], timeout: float, *, purpose: Literal["query", "document"] | None = None
    ) -> Embeddings:
        self.embed_requests.append(EmbedRequest(model=model, texts=list(texts), timeout=timeout, purpose=purpose))
        size = self.model_dimensions.get(model, self.dimensions)
        vectors = [self._vector(text, size) for text in texts]
        return Embeddings(vectors=vectors, usage=Usage(input=sum(len(t.split()) for t in texts)))

    @staticmethod
    def _vector(text: str, size: int) -> list[float]:
        digest = hashlib.sha256(text.encode()).digest()
        return [digest[i % len(digest)] / 255 + (i // len(digest)) * 0.001 for i in range(size)]

    async def close(self) -> None:
        return None


def _capabilities(raw: object, base: Capabilities | None = None) -> Capabilities:
    """`raw` (a dict of capability flags) over `base`, or over the fake's defaults (all on but cache tokens)."""
    flags = {f.name: getattr(base, f.name) if base else f.name != "cache_tokens" for f in fields(Capabilities)}
    for key, value in dict(cast("Mapping[str, Any]", raw or {})).items():
        if key not in flags:
            raise ConfigurationError(f"Unknown capability {key!r} (known: {', '.join(flags)})")
        flags[key] = bool(value)
    return Capabilities(**flags)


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
    capabilities = _capabilities(options.get("capabilities"))
    per_model = {
        str(model): _capabilities(flags, capabilities)
        for model, flags in dict(cast("Mapping[str, Any]", options.get("model_capabilities") or {})).items()
    }
    known = options.get("known_options")
    models = options.get("known_models")
    if models is not None and not (
        isinstance(models, (list, tuple, set, frozenset))
        and all(isinstance(m, str) for m in cast("Sequence[Any]", models))
    ):
        raise ConfigurationError("known_models must be a list of model ids (strings)")
    return FakeDriver(
        name,
        dimensions=dimensions,
        capabilities=capabilities,
        known_options=None if known is None else frozenset(str(k) for k in cast("Sequence[Any]", known)),
        model_capabilities=per_model,
        known_models=None if models is None else frozenset(cast("Sequence[str]", models)),
    )
