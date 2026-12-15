"""The driver interface, the driver registry and the fake driver."""

import importlib.metadata
import sys
from collections.abc import Mapping
from typing import Any

import pytest
from pydantic import SecretStr

from bast.ai.driver import (
    Capabilities,
    Driver,
    DriverError,
    DriverTimeout,
    Finished,
    Message,
    ModelReply,
    ModelRequest,
    RateLimitedError,
    RefusedError,
    RequestRejected,
    TemporaryError,
    TextDelta,
    TextPart,
    ToolCall,
    Usage,
)
from bast.ai.drivers import driver_for
from bast.ai.drivers.fake import FakeDriver
from bast.errors import ConfigurationError


def make_driver(**options: Any) -> FakeDriver:
    driver = driver_for("fake")("main", options)
    assert isinstance(driver, FakeDriver)
    return driver


def request(text: str = "hi", model: str = "m") -> ModelRequest:
    return ModelRequest(model=model, system=None, messages=[Message(role="user", content=text)])


def reply(text: str, usage: Usage | None = None) -> ModelReply:
    return ModelReply(text=text, tool_calls=[], stop="end", usage=usage or Usage())


async def test_fake_replies_in_order() -> None:
    driver = make_driver()
    driver.script(reply("one"), reply("two"))
    assert (await driver.generate(request())).text == "one"
    assert (await driver.generate(request())).text == "two"


async def test_fake_records_requests() -> None:
    driver = make_driver()
    driver.script(reply("a"), reply("b"))
    first, second = request("x"), request("y")
    await driver.generate(first)
    await driver.generate(second)
    assert driver.requests == [first, second]


async def test_fake_raises_scripted_error() -> None:
    driver = make_driver()
    driver.script(RateLimitedError(retry_after=3.0), TemporaryError("down"), reply("ok"))
    with pytest.raises(RateLimitedError) as limited:
        await driver.generate(request())
    assert limited.value.retry_after == 3.0
    with pytest.raises(DriverError):
        await driver.generate(request())
    assert (await driver.generate(request())).text == "ok"


async def test_fake_streams_pieces_then_finished() -> None:
    driver = make_driver()
    usage = Usage(input=3, output=2)
    driver.script(["Hel", "lo"], reply("scripted", usage))
    events = [event async for event in driver.stream(request())]
    assert events[:2] == [TextDelta("Hel"), TextDelta("lo")]
    last = events[-1]
    assert isinstance(last, Finished) and last.reply.text == "Hello" and len(events) == 3
    # a full reply streams as one piece, then Finished carrying its usage
    events = [event async for event in driver.stream(request())]
    assert events[0] == TextDelta("scripted")
    assert isinstance(events[-1], Finished) and events[-1].reply.usage == usage


async def test_fake_generate_joins_a_streamed_script() -> None:
    driver = make_driver()
    driver.script(["a", "b"])
    assert (await driver.generate(request())).text == "ab"


async def test_fake_embeddings_are_deterministic_and_sized() -> None:
    driver = make_driver(dimensions=5)
    first = await driver.embed("e", ["late fee", "termination"], 5.0)
    again = await driver.embed("e", ["late fee"], 5.0)
    assert [len(v) for v in first.vectors] == [5, 5]
    assert first.vectors[0] == again.vectors[0] != first.vectors[1]
    assert len((await make_driver().embed("e", ["x"], 5.0)).vectors[0]) == 8


def test_fake_capabilities_default_true_and_narrow() -> None:
    flags = vars(make_driver().capabilities)
    assert all(value for key, value in flags.items() if key != "cache_tokens")
    narrowed = make_driver(capabilities={"tools": False}).capabilities
    assert narrowed.tools is False and narrowed.streaming is True
    with pytest.raises(ConfigurationError, match="bogus"):
        make_driver(capabilities={"bogus": True})


def test_fake_options_are_checked() -> None:
    with pytest.raises(ConfigurationError, match="'colour'"):
        make_driver(colour="red")
    with pytest.raises(ConfigurationError, match="api_key is not set"):
        make_driver(api_key_required=True)
    make_driver(api_key_required=True, api_key=SecretStr("k"))
    make_driver(api_key=None)


def test_fake_driver_satisfies_the_interface() -> None:
    driver: Driver = make_driver()
    assert driver.name == "main"


def test_driver_for_unknown_lists_names() -> None:
    with pytest.raises(ConfigurationError, match=r"'nope'.*available:.*fake"):
        driver_for("nope")


def test_driver_for_entry_point(monkeypatch: pytest.MonkeyPatch) -> None:
    def factory(name: str, options: Mapping[str, Any]) -> Driver:
        return FakeDriver(name)

    class FakeEntryPoint:
        name = "mistral"

        def load(self) -> Any:
            return factory

    def entry_points(**_: Any) -> list[FakeEntryPoint]:
        return [FakeEntryPoint()]

    monkeypatch.setattr(importlib.metadata, "entry_points", entry_points)
    assert driver_for("mistral") is factory
    with pytest.raises(ConfigurationError, match="mistral"):
        driver_for("other")


@pytest.mark.parametrize("name", ["anthropic", "openai"])
def test_unshipped_built_in_driver_is_a_configuration_error(name: str) -> None:
    # nothing stubbed: the built-in driver modules do not exist yet
    with pytest.raises(ConfigurationError) as raised:
        driver_for(name)
    assert str(raised.value) == (
        f"The {name!r} driver is not shipped yet; install a package that provides it under the bast.ai.drivers "
        "entry point."
    )
    assert "Bast[" not in str(raised.value)
    assert isinstance(raised.value.__cause__, ImportError)


def test_broken_package_driver_is_a_configuration_error(monkeypatch: pytest.MonkeyPatch) -> None:
    class BrokenEntryPoint:
        name = "mistral"

        def load(self) -> Any:
            raise ImportError("its SDK is missing")

    def entry_points(**_: Any) -> list[BrokenEntryPoint]:
        return [BrokenEntryPoint()]

    monkeypatch.setattr(importlib.metadata, "entry_points", entry_points)
    with pytest.raises(ConfigurationError, match="'mistral'") as raised:
        driver_for("mistral")
    assert isinstance(raised.value.__cause__, ImportError)

    from bast.ai.config import AiConfig, Provider, build_drivers

    config = AiConfig(providers={"main": Provider("main", "mistral", {})}, models={}, default=None)
    with pytest.raises(ConfigurationError, match=r"provider 'main'.*'mistral'"):
        build_drivers(config)


@pytest.mark.parametrize("error", [ImportError("circular"), ModuleNotFoundError("no dep", name="some_other_dep")])
def test_other_import_failures_are_not_reported_as_a_missing_extra(
    error: ImportError, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bast.ai.drivers as package

    (tmp_path / "anthropic.py").write_text(f"raise {error.__class__.__name__}({error.args[0]!r}, **{({'name': error.name} if error.name else {})!r})\n")
    monkeypatch.setattr(package, "__path__", [str(tmp_path), *package.__path__])
    monkeypatch.delitem(sys.modules, "bast.ai.drivers.anthropic", raising=False)
    with pytest.raises(ImportError) as info:
        driver_for("anthropic")
    assert not isinstance(info.value, ConfigurationError)
    assert str(info.value) == str(error)


def test_rate_limited_and_refused_fields_are_keyword_only() -> None:
    assert RateLimitedError(retry_after=2.5).retry_after == 2.5
    assert RefusedError(category="violence").category == "violence"
    assert str(RateLimitedError("slow down")) == "slow down"
    with pytest.raises(TypeError):
        RateLimitedError("x", 2.5)  # type: ignore[misc]
    with pytest.raises(TypeError):
        RefusedError("x", "violence")  # type: ignore[misc]


def test_message_from_reply_keeps_text_tool_calls_and_provider_content() -> None:
    sentinel = object()
    call = ToolCall(id="c1", name="lookup", arguments={"q": "x"})
    source = ModelReply(
        text="thinking aloud", tool_calls=[call], stop="tool_calls", usage=Usage(), provider_content=sentinel
    )
    message = Message.from_reply(source)
    assert message.role == "assistant"
    assert message.content == [TextPart("thinking aloud"), call]
    assert message.provider_content is sentinel


def test_message_from_reply_without_text_has_only_the_tool_calls() -> None:
    call = ToolCall(id="c1", name="lookup", arguments={})
    message = Message.from_reply(ModelReply(text="", tool_calls=[call], stop="tool_calls", usage=Usage()))
    assert message.content == [call]
    assert message.provider_content is None


@pytest.mark.parametrize("retry_after", [float("inf"), float("-inf"), float("nan"), -1, -0.5])
def test_rate_limited_refuses_a_retry_after_that_is_not_finite_or_is_negative(retry_after: float) -> None:
    with pytest.raises(ValueError, match="retry_after"):
        RateLimitedError(retry_after=retry_after)
    assert RateLimitedError(retry_after=0).retry_after == 0


# --- the driver contract (R23, R25, R27, R28, R29, R31, R34) ----------------------------------------


def test_a_driver_timeout_is_its_own_error_not_a_temporary_one() -> None:
    """R42: an SDK timeout after the request was sent is not retried, so it cannot be a `TemporaryError`."""
    import bast.ai.driver as driver_module

    assert "DriverTimeout" in driver_module.__all__
    assert issubclass(DriverTimeout, DriverError)
    assert not issubclass(DriverTimeout, TemporaryError)


async def test_a_fake_stream_whose_first_event_is_a_scripted_error_is_closed() -> None:
    """Cody S1: a later `__anext__` neither sends the request again nor takes the next scripted reply."""
    driver = FakeDriver("main")
    driver.script(TemporaryError("down"), ModelReply(text="next", tool_calls=[], stop="end", usage=Usage()))
    stream = driver.stream(request())
    with pytest.raises(TemporaryError):
        await anext(stream)
    with pytest.raises(StopAsyncIteration):
        await anext(stream)
    assert len(driver.requests) == 1
    assert (await driver.generate(request())).text == "next"


@pytest.mark.parametrize(
    "cls", [DriverError, TemporaryError, DriverTimeout, RateLimitedError, RefusedError, RequestRejected]
)
def test_every_driver_error_carries_usage_retry_after_and_request_id(cls: type[DriverError]) -> None:
    error = cls("x", usage=Usage(input=4, output=1), retry_after=2.5, request_id="req_1")
    assert error.usage == Usage(input=4, output=1)
    assert error.retry_after == 2.5
    assert error.request_id == "req_1"
    bare = cls()
    assert bare.usage is None and bare.retry_after is None and bare.request_id is None
    with pytest.raises(TypeError):
        cls("x", Usage())  # type: ignore[misc]


@pytest.mark.parametrize("retry_after", [float("inf"), float("nan"), -1])
def test_temporary_error_checks_retry_after_too(retry_after: float) -> None:
    with pytest.raises(ValueError, match="retry_after"):
        TemporaryError(retry_after=retry_after)


def test_capabilities_cache_tokens_default_false() -> None:
    assert Capabilities(True, True, True, True).cache_tokens is False
    assert make_driver().capabilities.cache_tokens is False
    assert make_driver(capabilities={"cache_tokens": True}).capabilities.cache_tokens is True


def test_model_reply_names_the_served_model() -> None:
    assert reply("x").model is None
    assert ModelReply(text="", tool_calls=[], stop="end", usage=Usage(), model="m-2025").model == "m-2025"


async def test_fake_with_nothing_scripted_is_a_configuration_error() -> None:
    driver = make_driver()
    driver.script(reply("one"))
    await driver.generate(request())
    with pytest.raises(ConfigurationError) as raised:
        await driver.generate(request())
    assert str(raised.value) == (
        "the fake driver has no scripted reply left (request #2): script one with fake.script(...)"
    )


async def test_fake_records_embed_calls() -> None:
    from bast.ai.drivers.fake import EmbedRequest

    driver = make_driver()
    await driver.embed("e", ["a", "b"], 5.0, purpose="query")
    await driver.embed("e", ["c"], 5.0)
    assert driver.embed_requests == [
        EmbedRequest(model="e", texts=["a", "b"], timeout=5.0, purpose="query"),
        EmbedRequest(model="e", texts=["c"], timeout=5.0, purpose=None),
    ]
    assert driver.requests == []


def test_fake_check_model_refuses_unknown_options_when_told_its_options() -> None:
    assert make_driver().check_model("m", "chat", {"anything": 1}) is None  # no known_options: accept anything
    strict = make_driver(known_options=["temperature"])
    assert strict.check_model("m", "chat", {"temperature": 0.2}) is None
    with pytest.raises(ConfigurationError, match="'efort'"):
        strict.check_model("m", "chat", {"efort": "low"})


def test_fake_check_model_answers_per_model_capabilities() -> None:
    driver = make_driver(model_capabilities={"small": {"structured_output": False}})
    small = driver.check_model("small", "chat", {})
    assert small is not None and small.structured_output is False and small.tools is True
    assert driver.check_model("big", "chat", {}) is None


async def test_a_stream_exposes_its_own_usage_after_it_is_closed() -> None:
    driver = make_driver()
    driver.script(
        ModelReply(text="abc", tool_calls=[], stop="end", usage=Usage(input=7, output=2)),
        ModelReply(text="xyz", tool_calls=[], stop="end", usage=Usage(input=9, output=3)),
    )
    first = driver.stream(request())
    second = driver.stream(request())
    await anext(first)
    await anext(second)
    await first.aclose()
    assert first.usage == Usage(input=7)  # the input is known once the stream starts
    events = [event async for event in second]
    assert isinstance(events[-1], Finished)
    assert second.usage == Usage(input=9, output=3)  # the whole reply's, once it finished
    assert first.usage == Usage(input=7)  # not changed by the other stream
    assert not hasattr(driver, "last_usage")


async def test_a_scripted_stream_can_fail_part_way() -> None:
    driver = make_driver()
    driver.script_stream(["a", "b"], Usage(input=3, output=1), error=TemporaryError(usage=Usage(input=3, output=1)))
    stream = driver.stream(request())
    seen: list[str] = []
    with pytest.raises(TemporaryError):
        async for event in stream:
            assert isinstance(event, TextDelta)
            seen.append(event.text)
    assert seen == ["a", "b"]


async def test_a_streamed_reply_with_tool_calls_ends_in_finished() -> None:
    driver = make_driver()
    call = ToolCall(id="c1", name="lookup", arguments={"q": "x"})
    driver.script(ModelReply(text="", tool_calls=[call], stop="tool_calls", usage=Usage(input=1, output=1)))
    events = [event async for event in driver.stream(request())]
    assert len(events) == 1
    assert isinstance(events[0], Finished) and list(events[0].reply.tool_calls) == [call]


def test_build_drivers_asks_each_model_and_keeps_its_capabilities() -> None:
    from bast.ai.config import AiConfig, NamedModel, Provider, build_drivers

    def named(name: str, model: str, options: dict[str, Any]) -> NamedModel:
        return NamedModel(
            name=name, provider="main", model=model, kind="chat", price=None, dimensions=None, max_output=10,
            options=options, timeout=1, deadline=2, retries=0,
        )

    provider = Provider("main", "fake", {"known_options": ["temperature"], "model_capabilities": {"s": {"tools": False}}})
    config = AiConfig(
        providers={"main": provider},
        models={"big": named("big", "b", {"temperature": 1}), "small": named("small", "s", {})},
        default=None,
    )
    drivers, capabilities = build_drivers(config)
    assert set(drivers) == {"main"}
    assert capabilities["big"] is None
    small = capabilities["small"]
    assert small is not None and small.tools is False
    bad = AiConfig(providers={"main": provider}, models={"big": named("big", "b", {"efort": 1})}, default=None)
    with pytest.raises(ConfigurationError, match=r"model 'big'.*'efort'"):
        build_drivers(bad)
