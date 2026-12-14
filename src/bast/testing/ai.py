"""Test the `ai` module: the driver test suite every driver must pass, and `fake_ai` for app tests.

A driver's own tests subclass `DriverSuite` and supply fixtures:

    class TestMyDriver(DriverSuite):
        @pytest.fixture
        def driver(self) -> Driver: ...
        @pytest.fixture
        def chat_model(self) -> str: ...
        @pytest.fixture
        def embeddings_model(self) -> tuple[str, int] | None: ...   # None skips the embeddings case

A driver that can be scripted (it has a `script(*replies)` method, as the fake driver does) needs nothing
more. A driver that cannot (a real provider, replayed from recorded exchanges) overrides `script`,
`scripted_tool_call` and `scripted_error` to prime its recording, or the cases that need them skip.

`cancel_mid_stream_reports_usage` reads the optional `last_usage` attribute a driver exposes: the usage so
far, set when a stream is closed early. A driver without the attribute skips that case.

Importing this module needs the `testing` extra (it imports pytest).

`bast.ai` is imported inside functions only: nothing outside `bast.ai` imports it at module level.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from bast import Bast
    from bast.ai.driver import Driver, DriverError, ModelReply, ModelRequest, Usage
    from bast.ai.drivers.fake import FakeDriver

__all__ = ["DriverSuite", "fake_ai"]

ERROR_KINDS = ("temporary", "rate_limited", "refused", "rejected")

_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"city": {"type": "string"}, "temperature": {"type": "number"}},
    "required": ["city", "temperature"],
}

_TYPES: dict[str, tuple[type, ...]] = {
    "object": (dict,),
    "string": (str,),
    "number": (int, float),
    "integer": (int,),
    "boolean": (bool,),
    "array": (list,),
}


def _conforms(value: Any, schema: dict[str, Any]) -> bool:
    """Whether `value` fits the small JSON Schema subset the suite uses: type, properties, required, items."""
    expected = schema.get("type")
    if expected is not None:
        if isinstance(value, bool) and expected != "boolean":
            return False
        if not isinstance(value, _TYPES[expected]):
            return False
    if isinstance(value, dict):
        if any(key not in value for key in schema.get("required", ())):
            return False
        for key, sub in schema.get("properties", {}).items():
            if key in value and not _conforms(value[key], sub):
                return False
    if isinstance(value, list) and "items" in schema:
        items: list[Any] = value  # pyright: ignore[reportUnknownVariableType]
        return all(_conforms(item, schema["items"]) for item in items)
    return True


def _error_for(kind: str) -> DriverError:
    from bast.ai.driver import RateLimitedError, RefusedError, RequestRejected, TemporaryError

    errors: dict[str, DriverError] = {
        "temporary": TemporaryError("temporary"),
        "rate_limited": RateLimitedError("rate limited", retry_after=1.5),
        "refused": RefusedError("refused", category="policy"),
        "rejected": RequestRejected("rejected"),
    }
    return errors[kind]


def _reply(text: str = "", **fields: Any) -> ModelReply:
    from bast.ai.driver import ModelReply, Usage

    values: dict[str, Any] = {"tool_calls": [], "stop": "end", "usage": Usage(input=5, output=3)}
    values.update(fields)
    return ModelReply(text=text, **values)


def _request(model: str, *messages: Any, **fields: Any) -> ModelRequest:
    from bast.ai.driver import Message, ModelRequest

    parts = [m if not isinstance(m, str) else Message(role="user", content=m) for m in messages]
    return ModelRequest(model=model, system=None, messages=parts, **fields)


def _scriptable(driver: Driver) -> Callable[..., None]:
    script = getattr(driver, "script", None)
    if script is None:
        pytest.skip("this driver cannot be scripted: override the script fixtures with recorded exchanges")
    return script


class DriverSuite:
    """The cases every driver passes. Subclass it and supply `driver`, `chat_model` and `embeddings_model`."""

    @pytest.fixture
    def driver(self) -> Driver:
        raise NotImplementedError("DriverSuite subclasses supply a `driver` fixture")

    @pytest.fixture
    def chat_model(self) -> str:
        raise NotImplementedError("DriverSuite subclasses supply a `chat_model` fixture")

    @pytest.fixture
    def embeddings_model(self) -> tuple[str, int] | None:
        """(model, dimensions), or None to skip the embeddings case."""
        return None

    @pytest.fixture
    def script(self, driver: Driver) -> Callable[..., None]:
        """`script(*replies)` queues what the driver's next requests return. Override to prime recordings."""
        return _scriptable(driver)

    @pytest.fixture
    def scripted_tool_call(self, driver: Driver) -> Callable[[], None]:
        """Arrange a tool call `c1` to `lookup` with `{"q": "x"}`, then a final text reply `done`."""
        script = _scriptable(driver)

        def arrange() -> None:
            from bast.ai.driver import ToolCall

            script(
                _reply(tool_calls=[ToolCall(id="c1", name="lookup", arguments={"q": "x"})], stop="tool_calls"),
                _reply("done"),
            )

        return arrange

    @pytest.fixture
    def scripted_error(self, driver: Driver) -> Callable[[str], None]:
        """`scripted_error(kind)` makes the next call fail as that kind (see `ERROR_KINDS`)."""
        script = _scriptable(driver)
        return lambda kind: script(_error_for(kind))

    async def test_text(self, driver: Driver, chat_model: str, script: Callable[..., None]) -> None:
        script(_reply("hello"))
        reply = await driver.generate(_request(chat_model, "hi"))
        assert reply.text == "hello"
        assert reply.stop == "end"
        assert reply.tool_calls == []

    async def test_typed_answer_matches_schema(
        self, driver: Driver, chat_model: str, script: Callable[..., None]
    ) -> None:
        script(_reply(json.dumps({"city": "Lagos", "temperature": 31.5})))
        reply = await driver.generate(_request(chat_model, "weather?", output_schema=_SCHEMA))
        assert _conforms(json.loads(reply.text), _SCHEMA)

    async def test_tool_call_round_trip(
        self, driver: Driver, chat_model: str, scripted_tool_call: Callable[[], None]
    ) -> None:
        from bast.ai.driver import Message, ToolDef, ToolResult

        tools = [ToolDef(name="lookup", description="look something up", input_schema={"type": "object"})]
        scripted_tool_call()
        first = await driver.generate(_request(chat_model, "find x", tools=tools))
        assert first.stop == "tool_calls"
        assert len(first.tool_calls) == 1
        call = first.tool_calls[0]
        assert call.name == "lookup"
        assert call.id
        assert dict(call.arguments) == {"q": "x"}
        history = [
            Message(role="user", content="find x"),
            Message(role="assistant", content=list(first.tool_calls)),
            Message(role="user", content=[ToolResult(call_id=c.id, content="found") for c in first.tool_calls]),
        ]
        final = await driver.generate(_request(chat_model, *history, tools=tools))
        recorded = getattr(driver, "requests", None)
        if recorded is not None:
            sent = [p for m in recorded[-1].messages if not isinstance(m.content, str) for p in m.content]
            assert ToolResult(call_id=call.id, content="found") in sent
        assert final.text == "done"
        assert final.stop == "end"

    @pytest.fixture
    def received_requests(self, driver: Driver) -> Callable[[], Sequence[ModelRequest]]:
        """What the driver received, as requests, for `provider_content_replayed`. The default reads the
        `requests` a recording driver (the fake) keeps; override it to read a recorded exchange."""
        recorded = getattr(driver, "requests", None)
        if recorded is None:
            pytest.skip("this driver does not record what it receives: override received_requests")
        return lambda: recorded

    @pytest.fixture
    def replies_carry_provider_content(self) -> bool:
        """Override with False for a driver whose replies legitimately carry no `provider_content`."""
        return True

    async def test_provider_content_replayed(
        self,
        driver: Driver,
        chat_model: str,
        script: Callable[..., None],
        received_requests: Callable[[], Sequence[ModelRequest]],
        replies_carry_provider_content: bool,
    ) -> None:
        """A reply's `provider_content`, replayed through `Message.from_reply`, reaches the driver unchanged."""
        from bast.ai.driver import Message

        if not replies_carry_provider_content:
            pytest.skip("this driver's replies carry no provider_content")
        script(_reply("one", provider_content={"blocks": [{"type": "thinking", "text": "hmm"}]}), _reply("two"))
        first = await driver.generate(_request(chat_model, "hi"))
        assert first.provider_content is not None
        await driver.generate(_request(chat_model, "hi", Message.from_reply(first), "and?"))
        replayed = received_requests()[-1].messages[1]
        assert replayed.role == "assistant"
        assert replayed.provider_content is first.provider_content

    @pytest.fixture
    def scripted_stream(self, driver: Driver) -> Callable[[Sequence[str], Usage], None]:
        """`scripted_stream(pieces, usage)` arranges one streamed reply of those pieces ending in that usage."""
        script_stream = getattr(driver, "script_stream", None)
        if script_stream is None:
            pytest.skip("this driver cannot script a stream: override scripted_stream with a recording")
        return script_stream

    async def test_stream_order_and_final_usage(
        self, driver: Driver, chat_model: str, scripted_stream: Callable[[Sequence[str], Usage], None]
    ) -> None:
        from bast.ai.driver import Finished, TextDelta, Usage

        scripted_stream(["a", "b", "c"], Usage(input=11, output=4))
        events = [event async for event in driver.stream(_request(chat_model, "hi"))]
        *deltas, last = events
        assert all(isinstance(e, TextDelta) for e in deltas)
        assert [e.text for e in deltas if isinstance(e, TextDelta)] == ["a", "b", "c"]
        assert isinstance(last, Finished)
        assert last.reply.text == "abc"
        assert last.reply.usage.input > 0
        assert last.reply.usage.output > 0

    async def test_embeddings_dimensions(self, driver: Driver, embeddings_model: tuple[str, int] | None) -> None:
        if embeddings_model is None:
            pytest.skip("this driver has no embeddings model")
        model, dimensions = embeddings_model
        result = await driver.embed(model, ["one two", "three"], 30.0)
        assert len(result.vectors) == 2
        assert all(len(vector) == dimensions for vector in result.vectors)

    @pytest.mark.parametrize("kind", ERROR_KINDS)
    async def test_error_mapping(
        self, driver: Driver, chat_model: str, scripted_error: Callable[[str], None], kind: str
    ) -> None:
        from bast.ai.driver import DriverError

        expected = type(_error_for(kind))
        scripted_error(kind)
        with pytest.raises(DriverError) as raised:
            await driver.generate(_request(chat_model, "hi"))
        assert type(raised.value) is expected

    async def test_cancel_mid_stream_reports_usage(
        self, driver: Driver, chat_model: str, script: Callable[..., None]
    ) -> None:
        if not hasattr(driver, "last_usage"):
            pytest.skip("this driver does not expose last_usage")
        script(_reply("abc", usage=_usage(input=7, output=2)))
        stream = driver.stream(_request(chat_model, "hi"))
        first = await anext(stream)
        assert first is not None
        await stream.aclose()  # type: ignore[attr-defined]
        usage: Usage | None = getattr(driver, "last_usage")  # noqa: B009
        assert usage is not None
        assert usage.input > 0


def _usage(**fields: int) -> Any:
    from bast.ai.driver import Usage

    return Usage(**fields)


@contextmanager
def fake_ai(app: Bast) -> Generator[FakeDriver]:
    """Swap every provider's driver for one `FakeDriver` while the block runs; script it, read its `requests`.
    Its embeddings are each embeddings model's `dimensions` long."""
    from dataclasses import replace

    from bast.ai.drivers.fake import FakeDriver
    from bast.errors import ConfigurationError
    from bast.hooks import get_hooks

    hooks = get_hooks()
    runtime = hooks.ai
    if "ai" not in app.features or runtime is None:
        raise ConfigurationError("This app has no ai: add 'ai' to features in config/app.py")
    sizes = {m.model: m.dimensions for m in runtime.config.models.values() if m.dimensions is not None}
    fake = FakeDriver("fake", model_dimensions=sizes)
    hooks.ai = replace(runtime, drivers={name: fake for name in runtime.drivers})
    try:
        yield fake
    finally:
        hooks.ai = runtime

