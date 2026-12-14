"""`ai.generate`, `ai.extract` and `ai.embed`: inside a context only, retries within one deadline, and the four
AI errors, with neither the API key nor the prompt in any error or log line."""

import asyncio
import logging
import time
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar

import httpx
import pytest
from pydantic import BaseModel

import bast
from bast import Bast, Settings
from bast.ai.driver import (
    Capabilities,
    Embeddings,
    Message,
    ModelReply,
    ModelRequest,
    RateLimitedError,
    RefusedError,
    RequestRejected,
    TemporaryError,
    Usage,
)
from bast.ai.drivers.fake import FakeDriver
from bast.ai.usage_store import UsageRow
from bast.errors import AiInvalidAnswer, AiLimitReached, AiRefused, AiUnavailable, Busy, MissingContextError
from bast.hooks import get_hooks
from bast.testing.ai import fake_ai

CONFIG = """
from pydantic import SecretStr

providers = {{"main": {{"driver": "fake", "api_key": SecretStr("sk-test-123")}}}}
models = {{
    "default": {{
        "provider": "main", "model": "m-1", "timeout": {timeout}, "deadline": {deadline}, "retries": {retries},
        "price": {{"input": 3, "output": 15}},
    }},
    "embed": {{"provider": "main", "model": "e-1", "kind": "embeddings", "dimensions": 8}},
    "small": {{"provider": "main", "model": "e-small", "kind": "embeddings", "dimensions": 4}},
}}
"""

KEY = "sk-test-123"
PROMPT = "PROMPT-MARKER"


def reply(text: str = "ok", **fields: Any) -> ModelReply:
    values: dict[str, Any] = {"tool_calls": [], "stop": "end", "usage": Usage(input=5, output=3)}
    values.update(fields)
    return ModelReply(text=text, **values)


_packages = iter(range(1_000_000))


def make_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    timeout: float = 5,
    deadline: float = 10,
    retries: int = 2,
    modules: tuple[str, ...] = (),
) -> Bast:
    name = f"calling_ai_config_{next(_packages)}"
    package = tmp_path / name
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "app.py").write_text('features = ["ai"]\n')
    (package / "ai.py").write_text(CONFIG.format(timeout=timeout, deadline=deadline, retries=retries))
    monkeypatch.syspath_prepend(str(tmp_path))  # pyright: ignore[reportUnknownMemberType]
    return Bast(modules=list(modules), features=["ai"], settings=Settings(ai_model="default"), config_package=name)


@pytest.fixture(autouse=True)
def no_jitter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bast.ai.calling.jitter", lambda: 0.5)


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None) -> Bast:
    return make_app(tmp_path, monkeypatch)


@pytest.fixture
def fake(app: Bast) -> Iterator[FakeDriver]:
    with fake_ai(app) as driver:
        yield driver


class RecordingUsage:
    def __init__(self) -> None:
        self.rows: list[UsageRow] = []
        self.checked: list[int | None] = []
        self.limit_reached = False

    async def record(self, row: UsageRow) -> None:
        await asyncio.sleep(0)
        self.rows.append(row)

    async def check(self, organization_id: int | None, *, priced: bool = True) -> Decimal | None:
        self.checked.append(organization_id)
        if self.limit_reached:
            raise AiLimitReached()
        return None

    async def total(self, organization_id: int | None, month: Any) -> Decimal:
        return Decimal(0)

    async def limit_for(self, organization_id: int | None) -> Decimal | None:
        return None


@pytest.fixture
def usage(fake: FakeDriver) -> Iterator[RecordingUsage]:
    hooks = get_hooks()
    runtime = hooks.ai
    assert runtime is not None
    recording = RecordingUsage()
    hooks.ai = replace(runtime, usage=recording)
    try:
        yield recording
    finally:
        hooks.ai = runtime


def in_context(label: str = "test.call") -> Any:
    return bast.context(actor=bast.system("tester"), org=None, label=label)


class SlowDriver(FakeDriver):
    """Sleeps `delays[i]` seconds before its i-th reply (0 once they run out); `started` is set once it has
    begun an attempt."""

    def __init__(self, delays: list[float]) -> None:
        super().__init__("slow")
        self.delays = delays
        self.started = asyncio.Event()

    async def generate(self, request: ModelRequest) -> ModelReply:
        delay = self.delays.pop(0) if self.delays else 0
        self.started.set()
        await asyncio.sleep(delay)
        return await super().generate(request)


@asynccontextmanager
async def client_for(app: Bast) -> AsyncGenerator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def swap_driver(driver: FakeDriver) -> Any:
    hooks = get_hooks()
    runtime = hooks.ai
    assert runtime is not None
    hooks.ai = replace(runtime, drivers={name: driver for name in runtime.drivers})
    return runtime


# --- generate --------------------------------------------------------------------------------------


async def test_generate_returns_text(fake: FakeDriver) -> None:
    from bast import ai

    fake.script(reply("hello"))
    async with in_context():
        assert await ai.generate("hi", system="be brief") == "hello"
    [sent] = fake.requests
    assert sent.model == "m-1"
    assert sent.system == "be brief"
    assert sent.messages == [Message(role="user", content="hi")]
    assert sent.timeout == 5


async def test_generate_takes_messages(fake: FakeDriver) -> None:
    from bast import ai

    history = [Message(role="user", content="one"), Message(role="assistant", content="two")]
    fake.script(reply("three"))
    async with in_context():
        assert await ai.generate(history) == "three"
    assert list(fake.requests[0].messages) == history


async def test_outside_context_refused(fake: FakeDriver, usage: RecordingUsage) -> None:
    from bast import ai

    fake.script(reply("never"))
    with pytest.raises(MissingContextError):
        await ai.generate("hi")
    assert fake.requests == []
    assert usage.rows == []
    assert usage.checked == []


async def test_temporary_error_retried_then_succeeds(fake: FakeDriver) -> None:
    from bast import ai

    fake.script(TemporaryError(), reply("second time"))
    async with in_context():
        assert await ai.generate("hi") == "second time"
    assert len(fake.requests) == 2


async def test_rate_limit_waits_retry_after(fake: FakeDriver, monkeypatch: pytest.MonkeyPatch) -> None:
    from bast import ai

    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    fake.script(RateLimitedError(retry_after=1.25), reply("after the wait"))
    async with in_context():
        assert await ai.generate("hi") == "after the wait"
    assert waits == [1.25]


async def test_backoff_doubles_with_jitter(fake: FakeDriver, monkeypatch: pytest.MonkeyPatch) -> None:
    from bast import ai

    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr("bast.ai.calling.jitter", lambda: 0.25)
    fake.script(TemporaryError(), TemporaryError(), reply("third"))
    async with in_context():
        assert await ai.generate("hi") == "third"
    assert waits == [0.75, 1.5]  # 1 s × 2^n × (0.5 + jitter)


async def test_out_of_retries_is_unavailable(fake: FakeDriver, monkeypatch: pytest.MonkeyPatch) -> None:
    from bast import ai

    async def sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", sleep)
    fake.script(TemporaryError(), TemporaryError(), TemporaryError(), reply("too late"))
    async with in_context():
        with pytest.raises(AiUnavailable) as raised:
            await ai.generate("hi")
    assert len(fake.requests) == 3  # retries = 2
    assert raised.value.code == "ai_unavailable"
    assert raised.value.status == 503
    assert raised.value.message == "The AI model is unavailable; try again in a moment"
    assert raised.value.retry_after is None
    assert isinstance(raised.value, Busy)


async def test_unavailable_carries_the_last_retry_after_rounded_up(
    fake: FakeDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bast import ai

    async def sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", sleep)
    fake.script(RateLimitedError(retry_after=0.5), TemporaryError(), RateLimitedError(retry_after=2.2))
    async with in_context():
        with pytest.raises(AiUnavailable) as raised:
            await ai.generate("hi")
    assert raised.value.retry_after == 3


async def test_attempt_timeout_is_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None) -> None:
    from bast import ai

    make_app(tmp_path, monkeypatch, timeout=0.05, deadline=5)
    slow = SlowDriver([1.0])
    slow.script(reply("never seen"), reply("fast"))
    swap_driver(slow)
    monkeypatch.setattr("bast.ai.calling.jitter", lambda: -0.5)  # no wait between attempts
    async with in_context():
        assert await ai.generate("hi") == "never seen"  # the first scripted reply, sent on the second attempt
    assert len(slow.requests) == 1  # the slow attempt was cut off before the driver recorded it


async def test_deadline_stops_retries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None) -> None:
    from bast import ai

    make_app(tmp_path, monkeypatch, timeout=60, deadline=0.2, retries=5)
    slow = SlowDriver([60.0] * 6)
    swap_driver(slow)
    started = time.monotonic()
    async with in_context():
        with pytest.raises(AiUnavailable):
            await asyncio.wait_for(ai.generate("hi"), timeout=30)
    assert time.monotonic() - started < 30  # well inside one attempt's 60 s: the deadline cut it, not the driver
    assert len(slow.delays) == 5  # one attempt started, and none after the deadline


async def test_a_wait_longer_than_the_time_left_ends_the_call_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    from bast import ai

    make_app(tmp_path, monkeypatch, timeout=5, deadline=10, retries=3)
    driver = FakeDriver("main")
    driver.script(RateLimitedError(retry_after=29.2), reply("never"))
    swap_driver(driver)
    recording = RecordingUsage()
    runtime = get_hooks().ai
    assert runtime is not None
    get_hooks().ai = replace(runtime, usage=recording)
    waits: list[float] = []
    real_sleep = asyncio.sleep

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    async with in_context():
        with pytest.raises(AiUnavailable) as raised:
            await ai.generate("hi")
    assert raised.value.retry_after == 30  # the provider's wait, rounded up
    assert [w for w in waits if w > 0] == []  # no sleeping to the deadline
    assert len(driver.requests) == 1
    assert [row.outcome for row in recording.rows] == ["failed"]


async def test_refusal_not_retried(fake: FakeDriver) -> None:
    from bast import ai

    fake.script(RefusedError(category="self-harm detail"), reply("never"))
    async with in_context():
        with pytest.raises(AiRefused) as raised:
            await ai.generate("hi")
    assert len(fake.requests) == 1
    assert raised.value.code == "ai_refused"
    assert raised.value.status == 422
    assert raised.value.message == "The AI model declined to answer"
    assert "self-harm" not in str(raised.value)


async def test_refused_reply_is_a_refusal(fake: FakeDriver) -> None:
    from bast import ai

    fake.script(reply("", stop="refused", refusal_category="policy"))
    async with in_context():
        with pytest.raises(AiRefused):
            await ai.generate("hi")


async def test_rejected_request_is_internal_and_not_retried(
    fake: FakeDriver, caplog: pytest.LogCaptureFixture
) -> None:
    from bast import ai

    fake.script(RequestRejected("bad request body"), reply("never"))
    caplog.set_level(logging.DEBUG)
    async with in_context():
        with pytest.raises(RequestRejected):
            await ai.generate("hi")
    assert len(fake.requests) == 1
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert any("RequestRejected" in r.getMessage() for r in errors)
    assert not any("bad request body" in r.getMessage() for r in caplog.records)


def leaked(records: list[logging.LogRecord], secret: str) -> list[str]:
    """The records (any logger, any level) whose message, arguments or formatted traceback holds `secret`."""
    formatter = logging.Formatter()
    found: list[str] = []
    for record in records:
        text = record.getMessage() + repr(record.args) + (record.exc_text or "")
        if record.exc_info:
            text += formatter.formatException(record.exc_info)
        if secret in text:
            found.append(f"{record.name}:{record.levelname}")
    return found


class Buggy(FakeDriver):
    """A driver with a bug that quotes the prompt in its exception's message."""

    async def generate(self, request: ModelRequest) -> ModelReply:
        self.requests.append(request)
        raise KeyError(f"bad key in {request.messages[0].content}")


async def test_driver_bug_is_internal_and_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None, caplog: pytest.LogCaptureFixture
) -> None:
    from bast import ai
    from bast.errors import BastError
    from bast.testing import TestClient

    app = make_app(tmp_path, monkeypatch, modules=("tests.apps.aishop",))
    buggy = Buggy("buggy")
    swap_driver(buggy)
    recording = RecordingUsage()
    runtime = get_hooks().ai
    assert runtime is not None
    get_hooks().ai = replace(runtime, usage=recording)
    caplog.set_level(logging.DEBUG)

    async with in_context():
        with pytest.raises(BastError) as raised:
            await ai.generate(PROMPT)
    assert type(raised.value) is BastError
    assert raised.value.code == "internal_error" and raised.value.status == 500
    assert raised.value.__cause__ is None and raised.value.__suppress_context__
    assert PROMPT not in str(raised.value) and PROMPT not in repr(raised.value.args)
    assert len(buggy.requests) == 1  # not retried
    assert [row.outcome for row in recording.rows] == ["failed"]
    assert PROMPT not in repr(recording.rows)
    ours = [r for r in caplog.records if r.name.startswith("bast.ai") and r.levelno == logging.ERROR]
    assert any("KeyError" in r.getMessage() for r in ours)
    assert any("generate" in r.getMessage() for r in ours)  # the frames, so the bug can be found
    assert leaked(caplog.records, PROMPT) == []

    caplog.clear()
    async with TestClient(app) as client:
        result = await client.call("ask", {"question": PROMPT})
    assert result.status == 500
    assert result.error == "internal_error"
    assert result.raw is not None and PROMPT not in result.raw.text
    door = [r for r in caplog.records if r.name.startswith("bast.rest") and r.levelno >= logging.ERROR]
    assert door  # the door logged its internal error
    assert leaked(caplog.records, PROMPT) == []


async def test_cancelled_attempt_is_recorded_and_reraised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    from bast import ai

    make_app(tmp_path, monkeypatch)
    slow = SlowDriver([10.0])
    slow.script(reply("never"))
    swap_driver(slow)
    recording = RecordingUsage()
    runtime = get_hooks().ai
    assert runtime is not None
    get_hooks().ai = replace(runtime, usage=recording)

    async def call() -> str:
        async with in_context():
            return await ai.generate("hi")

    task = asyncio.ensure_future(call())
    await slow.started.wait()  # the attempt is under way at the provider
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [row.outcome for row in recording.rows] == ["cancelled"]


# --- usage -----------------------------------------------------------------------------------------


async def test_usage_checked_first_and_recorded_per_attempt(fake: FakeDriver, usage: RecordingUsage) -> None:
    from bast import ai

    fake.script(TemporaryError(), reply("priced", usage=Usage(input=1000, output=500)))
    async with in_context(label="tickets.summarise"):
        await ai.generate("hi")
    assert usage.checked == [None]
    failed, succeeded = usage.rows
    assert failed.outcome == "failed"
    assert failed.input_tokens == 0
    assert succeeded.outcome == "succeeded"
    assert succeeded.action == "tickets.summarise"
    assert succeeded.actor_type == "system"
    assert succeeded.actor_id == "tester"
    assert succeeded.via == "internal"
    assert succeeded.purpose == "generate"
    assert succeeded.named_model == "default"
    assert succeeded.provider == "main"
    assert succeeded.provider_model == "m-1"
    assert (succeeded.input_tokens, succeeded.output_tokens) == (1000, 500)
    assert succeeded.cost == Decimal("0.010500")  # (1000 × 3 + 500 × 15) ÷ 1,000,000
    assert succeeded.duration_ms >= 0


async def test_limit_reached_attempts_nothing(fake: FakeDriver, usage: RecordingUsage) -> None:
    from bast import ai

    usage.limit_reached = True
    fake.script(reply("never"))
    async with in_context():
        with pytest.raises(AiLimitReached) as raised:
            await ai.generate("hi")
    assert raised.value.code == "ai_limit_reached"
    assert raised.value.status == 429
    assert raised.value.message == "This organization has reached its AI usage limit for the month"
    assert fake.requests == []
    assert usage.rows == []


class HangingCheck(RecordingUsage):
    """A limit check that never answers, as on a starved connection pool."""

    async def check(self, organization_id: int | None, *, priced: bool = True) -> Decimal | None:
        self.checked.append(organization_id)
        await asyncio.Event().wait()
        return None


async def test_a_hung_limit_check_fails_closed_at_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    from bast import ai

    make_app(tmp_path, monkeypatch, timeout=5, deadline=0.2)
    driver = FakeDriver("main")
    driver.script(reply("never"))
    swap_driver(driver)
    hanging = HangingCheck()
    runtime = get_hooks().ai
    assert runtime is not None
    get_hooks().ai = replace(runtime, usage=hanging)
    async with in_context():
        with pytest.raises(AiUnavailable):
            await asyncio.wait_for(ai.generate("hi"), timeout=5)
    assert hanging.checked == [None]
    assert driver.requests == []
    assert hanging.rows == []


async def test_refusal_recorded_as_refused(fake: FakeDriver, usage: RecordingUsage) -> None:
    from bast import ai

    fake.script(RefusedError())
    async with in_context():
        with pytest.raises(AiRefused):
            await ai.generate("hi")
    assert [row.outcome for row in usage.rows] == ["refused"]


def test_cache_tokens_are_priced_only_when_their_price_is_set(app: Bast) -> None:
    from bast.ai.calling import cost
    from bast.ai.config import Price

    runtime = get_hooks().ai
    assert runtime is not None
    named = runtime.config.model("default")  # input 3, output 15, no cache prices
    tokens = Usage(input=1000, output=0, cache_read=1000, cache_write=1000)
    assert cost(named, tokens) == Decimal("0.003000")  # cache tokens add nothing without a price of their own
    priced = replace(
        named, price=Price(input=Decimal(3), output=Decimal(15), cache_read=Decimal("0.3"), cache_write=Decimal("3.75"))
    )
    assert cost(priced, tokens) == Decimal("0.007050")  # (3000 + 300 + 3750) ÷ 1,000,000


async def test_a_drivers_own_timeout_error_is_a_driver_bug(
    fake: FakeDriver, usage: RecordingUsage, caplog: pytest.LogCaptureFixture
) -> None:
    from bast import ai
    from bast.errors import BastError

    fake.script(reply("never"))

    class TimesOutItself(FakeDriver):
        async def generate(self, request: ModelRequest) -> ModelReply:
            self.requests.append(request)
            raise TimeoutError(f"the driver's own, about {request.messages[0].content}")

    driver = TimesOutItself("own-timeout")
    swap_driver(driver)
    caplog.set_level(logging.DEBUG)
    async with in_context():
        with pytest.raises(BastError) as raised:
            await ai.generate(PROMPT)
    assert type(raised.value) is BastError and raised.value.code == "internal_error"
    assert len(driver.requests) == 1  # not retried
    assert [row.outcome for row in usage.rows] == ["failed"]
    assert any("TimeoutError" in r.getMessage() for r in caplog.records if r.name.startswith("bast.ai"))
    assert leaked(caplog.records, PROMPT) == []


DEADLINE = 0.5


class SlowUsage(RecordingUsage):
    """Writes each record in more than the whole deadline."""

    async def record(self, row: UsageRow) -> None:
        await asyncio.sleep(DEADLINE * 2)
        self.rows.append(row)


async def test_the_deadline_does_not_discard_a_finished_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    from bast import ai

    make_app(tmp_path, monkeypatch, timeout=5, deadline=DEADLINE)  # ample for the check and the reply
    driver = FakeDriver("main")
    driver.script(reply("finished"))
    swap_driver(driver)
    slow = SlowUsage()
    runtime = get_hooks().ai
    assert runtime is not None
    get_hooks().ai = replace(runtime, usage=slow)
    async with in_context():
        assert await ai.generate("hi") == "finished"
    assert [row.outcome for row in slow.rows] == ["succeeded"]


async def test_retry_after_is_at_least_one_second(fake: FakeDriver, monkeypatch: pytest.MonkeyPatch) -> None:
    from bast import ai

    assert AiUnavailable(retry_after=0).retry_after == 1
    assert AiUnavailable().retry_after is None

    async def sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", sleep)
    fake.script(*[RateLimitedError(retry_after=0)] * 3)
    async with in_context():
        with pytest.raises(AiUnavailable) as raised:
            await ai.generate("hi")
    assert raised.value.retry_after == 1


async def test_unpriced_model_has_no_cost(fake: FakeDriver, usage: RecordingUsage) -> None:
    from bast import ai

    async with in_context():
        await ai.embed(["one"], model="embed")
    [row] = usage.rows
    assert row.cost is None
    assert row.purpose == "embed"


# --- extract ---------------------------------------------------------------------------------------


class Weather(BaseModel):
    city: str
    temperature: float


async def test_extract_validates(fake: FakeDriver) -> None:
    from bast import ai

    fake.script(reply('{"city": "Lagos", "temperature": 31.5}'))
    async with in_context():
        answer = await ai.extract(Weather, "weather in Lagos?")
    assert answer == Weather(city="Lagos", temperature=31.5)
    assert fake.requests[0].output_schema == Weather.model_json_schema()


class Counted(BaseModel):
    """Counts how often its JSON schema is built."""

    built: ClassVar[int] = 0
    city: str

    @classmethod
    def model_json_schema(cls, *args: Any, **kwargs: Any) -> dict[str, Any]:
        Counted.built += 1
        return super().model_json_schema(*args, **kwargs)


async def test_extract_builds_a_types_schema_once(fake: FakeDriver) -> None:
    from bast import ai

    fake.script(reply('{"city": "Lagos"}'), reply('{"city": "Abuja"}'))
    async with in_context():
        await ai.extract(Counted, "where?")
        await ai.extract(Counted, "and now?")
    assert Counted.built == 1
    assert fake.requests[0].output_schema == fake.requests[1].output_schema == Counted.model_json_schema()


async def test_extract_retries_once_with_error_then_fails(fake: FakeDriver) -> None:
    from bast import ai

    fake.script(reply('{"city": "Lagos"}'), reply('{"city": "Lagos"}'), reply("never"))
    async with in_context():
        with pytest.raises(AiInvalidAnswer) as raised:
            await ai.extract(Weather, "weather in Lagos?")
    assert len(fake.requests) == 2
    assert raised.value.code == "ai_invalid_answer"
    assert raised.value.status == 502
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    second = fake.requests[1].messages
    assert second[1].role == "assistant"
    correction = second[-1]
    assert correction.role == "user"
    assert isinstance(correction.content, str)
    assert "temperature" in correction.content and "Field required" in correction.content


async def test_extract_second_answer_can_succeed(fake: FakeDriver) -> None:
    from bast import ai

    fake.script(reply("not json"), reply('{"city": "Lagos", "temperature": 30}'))
    async with in_context():
        assert await ai.extract(Weather, "weather?") == Weather(city="Lagos", temperature=30)


async def test_extract_json_path_without_native(fake: FakeDriver) -> None:
    from bast import ai

    fake.capabilities = Capabilities(tools=True, structured_output=False, streaming=True, embeddings=True)
    fake.script(reply('```json\n{"city": "Lagos", "temperature": 31.5}\n```'))
    async with in_context():
        answer = await ai.extract(Weather, "weather?", system="You are a forecaster.")
    assert answer.city == "Lagos"
    [sent] = fake.requests
    assert sent.output_schema is None
    assert sent.system is not None
    assert sent.system.startswith("You are a forecaster.")
    assert "JSON" in sent.system
    assert '"temperature"' in sent.system  # the schema itself


# --- embed -----------------------------------------------------------------------------------------


async def test_embed_returns_vectors_of_dimensions(fake: FakeDriver) -> None:
    from bast import ai

    async with in_context():
        vectors = await ai.embed(["late fee", "termination"], model="embed")
    assert len(vectors) == 2
    assert all(len(v) == 8 for v in vectors)


async def test_fake_ai_embeds_at_each_models_dimensions(fake: FakeDriver) -> None:
    from bast import ai

    async with in_context():
        assert [len(v) for v in await ai.embed(["a", "b"], model="small")] == [4, 4]
        assert [len(v) for v in await ai.embed(["a"], model="embed")] == [8]


class WrongVectors(FakeDriver):
    """Answers `vectors` whatever it is asked."""

    def __init__(self, vectors: list[list[float]]) -> None:
        super().__init__("wrong")
        self.vectors = vectors

    async def embed(self, model: str, texts: list[str], timeout: float) -> Embeddings:
        return Embeddings(vectors=self.vectors, usage=Usage(input=1))


@pytest.mark.parametrize(
    "vectors", [[[0.0] * 8], [[0.0] * 8, [0.0] * 8, [0.0] * 8], [[0.0] * 8, [0.0] * 7]], ids=["fewer", "more", "short"]
)
async def test_embed_refuses_a_wrong_answer(
    fake: FakeDriver, usage: RecordingUsage, caplog: pytest.LogCaptureFixture, vectors: list[list[float]]
) -> None:
    from bast import ai
    from bast.errors import BastError

    swap_driver(WrongVectors(vectors))
    caplog.set_level(logging.DEBUG)
    async with in_context():
        with pytest.raises(BastError) as raised:
            await ai.embed([PROMPT, "second text"], model="embed")
    assert type(raised.value) is BastError and raised.value.code == "internal_error"
    assert [row.outcome for row in usage.rows] == ["succeeded"]  # the provider answered, and was paid
    ours = [r for r in caplog.records if r.name.startswith("bast.ai") and r.levelno == logging.ERROR]
    assert any("WrongVectors" in r.getMessage() or "vectors" in r.getMessage() for r in ours)
    assert leaked(caplog.records, PROMPT) == []
    assert leaked(caplog.records, "second text") == []


async def test_embed_needs_an_embeddings_model(fake: FakeDriver) -> None:
    from bast import ai
    from bast.errors import ConfigurationError

    async with in_context():
        with pytest.raises(ConfigurationError, match="embeddings"):
            await ai.embed(["x"])
        with pytest.raises(ConfigurationError, match="chat"):
            await ai.generate("x", model="embed")


# --- secrets ---------------------------------------------------------------------------------------


async def test_key_and_prompt_never_in_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None, caplog: pytest.LogCaptureFixture
) -> None:
    from bast import ai

    make_app(tmp_path, monkeypatch)
    runtime = get_hooks().ai
    assert runtime is not None
    driver = runtime.drivers["main"]
    assert isinstance(driver, FakeDriver)  # built by the fake factory, given the key

    async def sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", sleep)
    caplog.set_level(logging.INFO)
    raised: list[BaseException] = []
    scripts: list[tuple[Any, ...]] = [
        (TemporaryError(), TemporaryError(), TemporaryError()),
        (RateLimitedError(retry_after=1), RateLimitedError(), RateLimitedError()),
        (RefusedError(category="x"),),
        (RequestRejected("rejected"),),
    ]
    async with in_context():
        for script in scripts:
            driver.script(*script)
            try:
                await ai.generate(PROMPT, system=PROMPT)
            except Exception as exc:  # noqa: BLE001
                raised.append(exc)
        driver.script(reply("{}"), reply("{}"))
        try:
            await ai.extract(Weather, PROMPT)
        except Exception as exc:  # noqa: BLE001
            raised.append(exc)
    assert [type(e) for e in raised] == [AiUnavailable, AiUnavailable, AiRefused, RequestRejected, AiInvalidAnswer]
    for exc in raised:
        assert KEY not in str(exc) and PROMPT not in str(exc)
        assert KEY not in repr(exc.args) and PROMPT not in repr(exc.args)
    for record in caplog.records:
        if record.levelno >= logging.INFO:
            text = record.getMessage() + (record.exc_text or "")
            assert KEY not in text and PROMPT not in text


# --- the REST door ---------------------------------------------------------------------------------


async def rest_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *script: Any
) -> httpx.Response:
    async def sleep(seconds: float) -> None:
        return None

    app = make_app(tmp_path, monkeypatch, modules=("tests.apps.aishop",))
    monkeypatch.setattr(asyncio, "sleep", sleep)
    with fake_ai(app) as fake:
        fake.script(*script)
        async with client_for(app) as c:
            return await c.post("/api/ask", json={"question": "hi"})


async def test_rest_answers_unavailable_with_retry_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    r = await rest_answer(tmp_path, monkeypatch, *[RateLimitedError(retry_after=4)] * 3)
    assert r.status_code == 503
    assert r.json()["error"] == {
        "code": "ai_unavailable", "message": "The AI model is unavailable; try again in a moment", "details": None
    }
    assert r.headers["Retry-After"] == "4"
    assert not any("database was busy" in rec.getMessage() for rec in caplog.records)
    assert any(rec.name.startswith("bast.ai") and rec.levelno == logging.WARNING for rec in caplog.records)


async def test_rest_answers_unavailable_without_retry_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    r = await rest_answer(tmp_path, monkeypatch, *[TemporaryError()] * 3)
    assert r.status_code == 503
    assert "Retry-After" not in r.headers


async def test_rest_answers_refused_as_422(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    r = await rest_answer(tmp_path, monkeypatch, RefusedError(category="category-xyz"))
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "ai_refused"
    assert "category-xyz" not in r.text


async def test_rest_answers_rejected_as_internal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_process: None
) -> None:
    r = await rest_answer(tmp_path, monkeypatch, RequestRejected("provider said: bad field"))
    assert r.status_code == 500
    assert r.json()["error"]["code"] == "internal_error"
    assert "bad field" not in r.text


def test_invalid_answer_is_internal_on_rest() -> None:
    from bast.rest import error_response

    response = error_response(AiInvalidAnswer(), action="ask")
    assert response.status_code == 500
    assert b"internal_error" in response.body

