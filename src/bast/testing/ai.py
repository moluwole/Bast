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
`scripted_tool_call`, `scripted_parallel_tool_calls`, `scripted_error`, `scripted_stream` and
`received_requests` to prime and read its recording, or the cases that need them skip (fail, with
`strict = True`). `unknown_model_option` names options its `check_model` must refuse, and `unknown_model` a
model id it must refuse (None for a driver that cannot check ids at startup: that case skips, or fails with
`strict = True`).

`cancel_mid_stream_reports_usage` reads the stream's own `usage` (`DriverStream.usage`) after closing it early.

Importing this module needs the `testing` extra (it imports pytest).

`bast.ai` is imported inside functions only: nothing outside `bast.ai` imports it at module level.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, ClassVar, NoReturn

import pytest

if TYPE_CHECKING:
    from bast import Bast
    from bast.ai.driver import Driver, DriverError, ModelReply, ModelRequest
    from bast.ai.drivers.fake import FakeDriver

__all__ = ["DriverSuite", "fake_ai"]

ERROR_KINDS = ("temporary", "timeout", "rate_limited", "refused", "rejected")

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
    """The error each kind maps to, carrying what the provider's answer says: a 529 overloaded (`temporary`), a 429
    (`rate_limited`) and a 400 (`rejected`) are known not to have been billed (`Usage()`); a refusal with an error
    status reports its tokens; an SDK read timeout after sending (`timeout`) knows none (None)."""
    from bast.ai.driver import DriverTimeout, RateLimitedError, RefusedError, RequestRejected, TemporaryError, Usage

    errors: dict[str, DriverError] = {
        "temporary": TemporaryError("temporary", usage=Usage(), request_id="req_suite"),
        "timeout": DriverTimeout("timed out", request_id="req_suite"),
        "rate_limited": RateLimitedError("rate limited", retry_after=1.5, usage=Usage(), request_id="req_suite"),
        "refused": RefusedError("refused", category="policy", usage=Usage(input=5), request_id="req_suite"),
        "rejected": RequestRejected("rejected", usage=Usage(), request_id="req_suite"),
    }
    return errors[kind]


CANARY = "BAST-SUITE-CANARY-7f3a"
"""Sent in the prompt and system of the no-leak case: it must appear in no error the driver raises."""


def _reply(text: str = "", **fields: Any) -> ModelReply:
    from bast.ai.driver import ModelReply, Usage

    values: dict[str, Any] = {"tool_calls": [], "stop": "end", "usage": Usage(input=5, output=3)}
    values.update(fields)
    return ModelReply(text=text, **values)


def _request(model: str, *messages: Any, **fields: Any) -> ModelRequest:
    from bast.ai.driver import Message, ModelRequest

    parts = [m if not isinstance(m, str) else Message(role="user", content=m) for m in messages]
    fields.setdefault("system", None)
    return ModelRequest(model=model, messages=parts, **fields)


def _parts(request: ModelRequest) -> list[Any]:
    return [part for message in request.messages if not isinstance(message.content, str) for part in message.content]


def _texts(exc: BaseException) -> str:
    """`exc`'s message and arguments, and those of every exception in its cause and context chain."""
    seen: set[int] = set()
    texts: list[str] = []
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        texts.extend((str(current), repr(current.args)))
        current = current.__cause__ or current.__context__
    return "\n".join(texts)


class DriverSuite:
    """The cases every driver passes. Subclass it and supply `driver`, `chat_model` and `embeddings_model`.

    A case that needs what the driver cannot script (a recorded driver without that exchange) skips; set
    `strict = True` on the subclass to make those skips failures, so a driver cannot pass by skipping. The
    built-in drivers' suites are strict."""

    strict: ClassVar[bool] = False

    def cannot(self, reason: str) -> NoReturn:
        """Skip the case for `reason`, or fail it on a `strict` suite."""
        if self.strict:
            pytest.fail(f"strict DriverSuite: {reason}")
        pytest.skip(reason)

    def _scriptable(self, driver: Driver) -> Callable[..., None]:
        script = getattr(driver, "script", None)
        if script is None:
            self.cannot("this driver cannot be scripted: override the script fixtures with recorded exchanges")
        return script

    @pytest.fixture
    def driver(self) -> Driver:
        raise NotImplementedError("DriverSuite subclasses supply a `driver` fixture")

    @pytest.fixture
    def chat_model(self) -> str:
        raise NotImplementedError("DriverSuite subclasses supply a `chat_model` fixture")

    @pytest.fixture
    def embeddings_model(self) -> tuple[str, int] | None:
        """(model, dimensions), or None to skip the embeddings cases."""
        return None

    @pytest.fixture
    def unknown_model_option(self) -> dict[str, Any]:
        """Model options the driver does not know, which `check_model` must refuse."""
        return {"bast_suite_surely_unknown_option": 1}

    @pytest.fixture
    def unknown_model(self) -> str | None:
        """A provider model id the driver's `check_model` must refuse, or None for a driver that cannot check model
        ids at startup (that case then skips, or fails on a `strict` suite)."""
        return "bast-suite-surely-unknown-model"

    @pytest.fixture
    def script(self, driver: Driver) -> Callable[..., None]:
        """`script(*replies)` queues what the driver's next requests return. Override to prime recordings."""
        return self._scriptable(driver)

    @pytest.fixture
    def scripted_tool_call(self, driver: Driver) -> Callable[[], None]:
        """Arrange a tool call `c1` to `lookup` with `{"q": "x"}`, then a final text reply `done`."""
        script = self._scriptable(driver)

        def arrange() -> None:
            from bast.ai.driver import ToolCall

            script(
                _reply(tool_calls=[ToolCall(id="c1", name="lookup", arguments={"q": "x"})], stop="tool_calls"),
                _reply("done"),
            )

        return arrange

    @pytest.fixture
    def scripted_parallel_tool_calls(self, driver: Driver) -> Callable[[], None]:
        """Arrange one reply with two tool calls, `c1` and `c2` to `lookup`, then a final text reply `done`."""
        script = self._scriptable(driver)

        def arrange() -> None:
            from bast.ai.driver import ToolCall

            calls = [ToolCall(id="c1", name="lookup", arguments={"q": "x"}), ToolCall(id="c2", name="lookup", arguments={"q": "y"})]
            script(_reply(tool_calls=calls, stop="tool_calls"), _reply("done"))

        return arrange

    @pytest.fixture
    def scripted_error(self, driver: Driver) -> Callable[[str], None]:
        """`scripted_error(kind)` makes the next call fail as that kind (see `ERROR_KINDS`): the provider's answer
        has request id `req_suite`, a refusal reports `Usage(input=5)` and `category="policy"`, a rate limit
        `retry_after=1.5`, and a 529 (`temporary`), a 429 and a 400 (`rejected`) report no tokens, as they are
        not billed. `timeout` is the SDK's read timeout after the request was sent (`DriverTimeout`), with no
        usage known. A recorded driver records those answers."""
        script = self._scriptable(driver)
        return lambda kind: script(_error_for(kind))

    @pytest.fixture
    def received_requests(self, driver: Driver) -> Callable[[], Sequence[ModelRequest]]:
        """What the driver received (or sent), as requests. The default reads the `requests` a recording driver
        (the fake) keeps; override it to read a recorded exchange."""
        recorded = getattr(driver, "requests", None)
        if recorded is None:
            self.cannot("this driver does not record what it receives: override received_requests")
        return lambda: recorded

    @pytest.fixture
    def replies_carry_provider_content(self) -> bool:
        """Override with False for a driver whose replies legitimately carry no `provider_content`."""
        return True

    @pytest.fixture
    def scripted_stream(self, driver: Driver) -> Callable[..., None]:
        """`scripted_stream(pieces, usage, **reply)` arranges one streamed reply of those pieces ending in that
        usage (`stop` and `refusal_category` as given)."""
        script_stream = getattr(driver, "script_stream", None)
        if script_stream is None:
            self.cannot("this driver cannot script a stream: override scripted_stream with a recording")
        return script_stream

    # --- answers ---------------------------------------------------------------------------------------

    async def test_text(self, driver: Driver, chat_model: str, script: Callable[..., None]) -> None:
        script(_reply("hello"))
        reply = await driver.generate(_request(chat_model, "hi"))
        assert reply.text == "hello"
        assert reply.stop == "end"
        assert reply.tool_calls == []

    async def test_typed_answer_matches_schema(
        self,
        driver: Driver,
        chat_model: str,
        script: Callable[..., None],
        received_requests: Callable[[], Sequence[ModelRequest]],
    ) -> None:
        if not driver.capabilities.structured_output:
            pytest.skip("this driver has no native structured output (the JSON-in-prompt case covers it)")
        script(_reply(json.dumps({"city": "Lagos", "temperature": 31.5})))
        reply = await driver.generate(_request(chat_model, "weather?", output_schema=_SCHEMA))
        assert _conforms(json.loads(reply.text), _SCHEMA)
        assert received_requests()[-1].output_schema == _SCHEMA  # the schema reached the provider

    async def test_typed_answer_through_the_prompt(
        self,
        driver: Driver,
        chat_model: str,
        script: Callable[..., None],
        received_requests: Callable[[], Sequence[ModelRequest]],
    ) -> None:
        """The JSON-in-prompt path Bast takes for a driver without `structured_output`: no schema sent, the
        instruction in the system prompt, an answer that parses."""
        from bast.ai.calling import JSON_INSTRUCTION

        system = JSON_INSTRUCTION + json.dumps(_SCHEMA)
        script(_reply(json.dumps({"city": "Lagos", "temperature": 31.5})))
        reply = await driver.generate(_request(chat_model, "weather?", system=system))
        assert _conforms(json.loads(reply.text), _SCHEMA)
        sent = received_requests()[-1]
        assert sent.output_schema is None
        assert sent.system == system

    async def test_refusal_returned_as_a_reply(self, driver: Driver, chat_model: str, script: Callable[..., None]) -> None:
        """A provider that answers a refusal (billed) maps it to a reply, with its category and its usage."""
        from bast.ai.driver import Usage

        script(_reply("", stop="refused", refusal_category="policy", usage=Usage(input=5, output=1)))
        reply = await driver.generate(_request(chat_model, "something refused"))
        assert reply.stop == "refused"
        assert reply.refusal_category
        assert reply.usage.input > 0

    async def test_max_output_stop(self, driver: Driver, chat_model: str, script: Callable[..., None]) -> None:
        script(_reply("cut sh", stop="max_output"))
        reply = await driver.generate(_request(chat_model, "write a lot", max_output=3))
        assert reply.stop == "max_output"

    async def test_cache_tokens_are_reported_apart_from_input(
        self, driver: Driver, chat_model: str, script: Callable[..., None]
    ) -> None:
        """`Usage.input` is uncached input only; cache reads and writes are counted apart."""
        from bast.ai.driver import Usage

        if not driver.capabilities.cache_tokens:
            pytest.skip("this driver does not report cache tokens")
        script(_reply("cached", usage=Usage(input=3, output=2, cache_read=4000, cache_write=1000)))
        usage = (await driver.generate(_request(chat_model, "hi"))).usage
        assert usage.cache_read > 0 and usage.cache_write > 0
        assert usage.input < usage.cache_read  # the cached prefix is not counted again as input

    async def test_system_and_tools_reach_the_driver_sorted_by_name(
        self,
        driver: Driver,
        chat_model: str,
        script: Callable[..., None],
        received_requests: Callable[[], Sequence[ModelRequest]],
    ) -> None:
        from bast.ai.driver import ToolDef

        tools = [
            ToolDef(name="zeta", description="the last", input_schema={"type": "object", "properties": {"z": {"type": "string"}}}),
            ToolDef(name="alpha", description="the first", input_schema={"type": "object"}),
        ]
        script(_reply("ok"))
        await driver.generate(_request(chat_model, "hi", system="be brief", tools=tools))
        sent = received_requests()[-1]
        assert sent.system == "be brief"
        assert [tool.name for tool in sent.tools] == ["alpha", "zeta"]
        assert {tool.name: dict(tool.input_schema) for tool in sent.tools} == {
            tool.name: dict(tool.input_schema) for tool in tools
        }

    # --- tools and replay ------------------------------------------------------------------------------

    async def test_tool_call_round_trip(
        self,
        driver: Driver,
        chat_model: str,
        scripted_tool_call: Callable[[], None],
        received_requests: Callable[[], Sequence[ModelRequest]],
    ) -> None:
        """The reply is replayed through `Message.from_reply`, as an agent does (thinking blocks and tool calls
        together)."""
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
            Message.from_reply(first),
            Message(role="user", content=[ToolResult(call_id=c.id, content="found") for c in first.tool_calls]),
        ]
        final = await driver.generate(_request(chat_model, *history, tools=tools))
        sent = received_requests()[-1]
        assert ToolResult(call_id=call.id, content="found") in _parts(sent)
        assert call in _parts(sent)  # the replayed call
        assert final.text == "done"
        assert final.stop == "end"

    async def test_parallel_tool_calls_and_an_error_result(
        self,
        driver: Driver,
        chat_model: str,
        scripted_parallel_tool_calls: Callable[[], None],
        received_requests: Callable[[], Sequence[ModelRequest]],
    ) -> None:
        """Two calls in one reply; both results go back in one user message, one of them an error result."""
        from bast.ai.driver import Message, ToolDef, ToolResult

        tools = [ToolDef(name="lookup", description="look something up", input_schema={"type": "object"})]
        scripted_parallel_tool_calls()
        first = await driver.generate(_request(chat_model, "find x and y", tools=tools))
        assert first.stop == "tool_calls"
        assert len(first.tool_calls) == 2
        assert len({call.id for call in first.tool_calls}) == 2
        ok, failed = first.tool_calls
        results = [ToolResult(call_id=ok.id, content="found"), ToolResult(call_id=failed.id, content="no such record", is_error=True)]
        history = [Message(role="user", content="find x and y"), Message.from_reply(first), Message(role="user", content=results)]
        final = await driver.generate(_request(chat_model, *history, tools=tools))
        assert final.text == "done"
        sent = received_requests()[-1]
        [answer] = [m for m in sent.messages if m.role == "user" and not isinstance(m.content, str)]
        assert list(answer.content) == results  # both results in one message, the error flag kept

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

    # --- streams ---------------------------------------------------------------------------------------

    async def test_stream_order_and_final_usage(
        self, driver: Driver, chat_model: str, scripted_stream: Callable[..., None]
    ) -> None:
        from bast.ai.driver import Finished, TextDelta, Usage

        scripted_stream(["a", "b", "c"], Usage(input=11, output=4))
        stream = driver.stream(_request(chat_model, "hi"))
        events = [event async for event in stream]
        *deltas, last = events
        assert all(isinstance(e, TextDelta) for e in deltas)
        assert [e.text for e in deltas if isinstance(e, TextDelta)] == ["a", "b", "c"]
        assert isinstance(last, Finished)
        assert last.reply.text == "abc"
        assert last.reply.usage.input > 0
        assert last.reply.usage.output > 0
        assert stream.usage == last.reply.usage  # the stream's own usage, once it finished

    @pytest.mark.parametrize("kind", ERROR_KINDS)
    async def test_stream_error_before_the_first_piece(
        self, driver: Driver, chat_model: str, scripted_error: Callable[[str], None], kind: str
    ) -> None:
        from bast.ai.driver import DriverError

        scripted_error(kind)
        stream = driver.stream(_request(chat_model, "hi"))
        with pytest.raises(DriverError) as raised:
            await anext(stream)
        assert type(raised.value) is type(_error_for(kind))

    async def test_streamed_tool_call_reply(
        self, driver: Driver, chat_model: str, scripted_tool_call: Callable[[], None]
    ) -> None:
        from bast.ai.driver import Finished, ToolDef

        tools = [ToolDef(name="lookup", description="look something up", input_schema={"type": "object"})]
        scripted_tool_call()
        events = [event async for event in driver.stream(_request(chat_model, "find x", tools=tools))]
        last = events[-1]
        assert isinstance(last, Finished)
        assert last.reply.stop == "tool_calls"
        assert [call.name for call in last.reply.tool_calls] == ["lookup"]

    async def test_refusal_mid_stream(
        self, driver: Driver, chat_model: str, scripted_stream: Callable[..., None]
    ) -> None:
        """A refusal after text has streamed ends in `Finished` with `stop == "refused"`."""
        from bast.ai.driver import Finished, Usage

        scripted_stream(["Sure, here", "..."], Usage(input=9, output=2), stop="refused", refusal_category="policy")
        events = [event async for event in driver.stream(_request(chat_model, "hi"))]
        last = events[-1]
        assert isinstance(last, Finished)
        assert last.reply.stop == "refused"
        assert last.reply.usage.input > 0

    async def test_cancel_mid_stream_reports_usage(
        self, driver: Driver, chat_model: str, script: Callable[..., None]
    ) -> None:
        script(_reply("abc", usage=_usage(input=7, output=2)))
        stream = driver.stream(_request(chat_model, "hi"))
        first = await anext(stream)
        assert first is not None
        await stream.aclose()
        assert stream.usage.input > 0  # the stream's own tokens so far, readable after it closed

    # --- embeddings ------------------------------------------------------------------------------------

    async def test_embeddings_dimensions(self, driver: Driver, embeddings_model: tuple[str, int] | None) -> None:
        if embeddings_model is None:
            pytest.skip("this driver has no embeddings model")
        model, dimensions = embeddings_model
        result = await driver.embed(model, ["one two", "three"], 30.0)
        assert len(result.vectors) == 2
        assert all(len(vector) == dimensions for vector in result.vectors)

    async def test_embeddings_keep_order(self, driver: Driver, embeddings_model: tuple[str, int] | None) -> None:
        """Each vector of a batch is nearest (by cosine similarity) to its own text's vector embedded alone: a
        provider's embeddings are not bit-stable between calls, so they are compared by direction, not value."""
        if embeddings_model is None:
            pytest.skip("this driver has no embeddings model")
        model, _ = embeddings_model
        texts = ["late fee", "termination clause", "notice period"]
        together = (await driver.embed(model, texts, 30.0, purpose="document")).vectors
        alone = [(await driver.embed(model, [text], 30.0, purpose="document")).vectors[0] for text in texts]
        assert len(together) == len(texts)
        for position, joined in enumerate(together):
            similarities = [_cosine(joined, single) for single in alone]
            assert max(range(len(alone)), key=similarities.__getitem__) == position
            assert similarities[position] > 0.99

    async def test_embeddings_of_nothing(self, driver: Driver, embeddings_model: tuple[str, int] | None) -> None:
        if embeddings_model is None:
            pytest.skip("this driver has no embeddings model")
        model, _ = embeddings_model
        assert (await driver.embed(model, [], 30.0, purpose="query")).vectors == []

    # --- errors ----------------------------------------------------------------------------------------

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

    @pytest.mark.parametrize("kind", ERROR_KINDS)
    async def test_error_detail_is_carried(
        self, driver: Driver, chat_model: str, scripted_error: Callable[[str], None], kind: str
    ) -> None:
        """The provider's `request_id` on each; `retry_after` on a rate limit, `category` on a refusal; and the
        usage the provider's answer reported, no more: a refusal's tokens, `Usage()` for a request known not to
        have been billed (a 529 or a 400; a 429 may also say None, which counts as zero), None for a timeout
        after sending, whose tokens nobody knows."""
        from bast.ai.driver import DriverError, RateLimitedError, RefusedError, Usage

        scripted_error(kind)
        with pytest.raises(DriverError) as raised:
            await driver.generate(_request(chat_model, "hi"))
        error = raised.value
        assert error.request_id == "req_suite"
        if isinstance(error, RateLimitedError):
            assert error.retry_after == 1.5
            assert error.usage in (None, Usage())
        elif isinstance(error, RefusedError):
            assert error.category
            assert error.usage is not None and error.usage.input > 0
        else:
            assert error.usage == _error_for(kind).usage

    @pytest.mark.parametrize("kind", ERROR_KINDS)
    async def test_errors_carry_no_prompt_text(
        self, driver: Driver, chat_model: str, scripted_error: Callable[[str], None], kind: str
    ) -> None:
        """A canary in the prompt and the system prompt is in no error's message, arguments or cause chain."""
        from bast.ai.driver import DriverError

        scripted_error(kind)
        with pytest.raises(DriverError) as raised:
            await driver.generate(_request(chat_model, f"say {CANARY}", system=f"remember {CANARY}"))
        assert CANARY not in _texts(raised.value)

    # --- models ----------------------------------------------------------------------------------------

    def test_unknown_model_option_refused(
        self, driver: Driver, chat_model: str, unknown_model_option: dict[str, Any]
    ) -> None:
        from bast.errors import ConfigurationError

        driver.check_model(chat_model, "chat", {})  # no options: accepted
        with pytest.raises(ConfigurationError):
            driver.check_model(chat_model, "chat", unknown_model_option)

    def test_unknown_model_refused(self, driver: Driver, chat_model: str, unknown_model: str | None) -> None:
        from bast.errors import ConfigurationError

        if unknown_model is None:
            self.cannot("this driver cannot check model ids at startup (its unknown_model fixture is None)")
        driver.check_model(chat_model, "chat", {})  # the suite's own model: accepted
        try:
            driver.check_model(unknown_model, "chat", {})
        except ConfigurationError:
            return
        pytest.fail(f"check_model accepted the unknown model id {unknown_model!r}: refuse it at startup")


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norm = (sum(x * x for x in a) * sum(y * y for y in b)) ** 0.5
    return dot / norm if norm else 0.0


def _usage(**fields: int) -> Any:
    from bast.ai.driver import Usage

    return Usage(**fields)


@contextmanager
def fake_ai(app: Bast, *, no_backoff: bool = False) -> Generator[FakeDriver]:
    """Swap every provider's driver for one `FakeDriver` while the block runs; script it, read its `requests`.
    Its embeddings are each embeddings model's `dimensions` long. With `no_backoff`, a failed attempt is retried
    at once instead of after the real backoff (a second or more); a scripted `retry_after` is still waited."""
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
    hooks.ai = replace(
        runtime, drivers={name: fake for name in runtime.drivers}, model_capabilities={},
        backoff=runtime.backoff and not no_backoff,
    )
    try:
        yield fake
    finally:
        hooks.ai = runtime

