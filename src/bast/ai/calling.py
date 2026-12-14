"""Calling a model: the limit check, attempts with retries inside one deadline, and a usage record per attempt.

`call_model` is the one entry the public calls (and later deliveries) go through. Neither the prompt nor the
API key reaches an error or a log line: errors are Bast's own, and logs name the model and an error's type.
"""

import asyncio
import functools
import json
import logging
import math
import random
import time
import traceback
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final, cast

from pydantic import BaseModel, ValidationError

from bast._context import Context, current_context
from bast.ai.config import NamedModel
from bast.ai.driver import (
    Driver,
    DriverError,
    Embeddings,
    Message,
    ModelReply,
    ModelRequest,
    RateLimitedError,
    RefusedError,
    TemporaryError,
    Usage,
)
from bast.ai.usage_store import Outcome, UsageRow, UsageStore
from bast.errors import AiInvalidAnswer, AiRefused, AiUnavailable, BastError, ConfigurationError

logger = logging.getLogger(__name__)

MILLION: Final = Decimal(1_000_000)
COST_PLACES: Final = Decimal("0.000001")

JSON_INSTRUCTION: Final = (
    "Answer with one JSON object that matches this JSON Schema, and nothing else (no prose, no code fence):\n"
)

_writing: set[asyncio.Future[None]] = set()
"""Usage writes still running after their caller was cancelled: held so they are not collected unfinished."""


async def finish_writes() -> None:
    """Wait for the usage writes still running after their callers were cancelled (at shutdown, before the
    usage store and the drivers close). A write's own failure is the store's to log, not raised here."""
    await asyncio.gather(*_writing, return_exceptions=True)


def jitter() -> float:
    """A random factor in [0, 1) for the backoff; a function of its own so tests can fix it."""
    return random.random()


def backoff(attempt: int) -> float:
    """Seconds to wait after failed attempt `attempt` (0-based): 1 s × 2^n, with jitter (0.5 to 1.5 times)."""
    return 2**attempt * (0.5 + jitter())


def cost(named: NamedModel, usage: Usage) -> Decimal | None:
    """Tokens × price ÷ 1,000,000, rounded to 6 places; None without a price. Cache-read and cache-write tokens
    are priced only when the model sets `cache_read` or `cache_write`: without one they add nothing."""
    price = named.price
    if price is None:
        return None
    total = usage.input * price.input + usage.output * price.output
    if price.cache_read is not None:
        total += usage.cache_read * price.cache_read
    if price.cache_write is not None:
        total += usage.cache_write * price.cache_write
    return (total / MILLION).quantize(COST_PLACES)


@dataclass(frozen=True)
class _Call:
    """What every usage row of one call shares."""

    ctx: Context
    named: NamedModel
    purpose: str
    store: UsageStore

    async def record(self, outcome: Outcome, usage: Usage, started: float) -> None:
        """Write one usage row, shielded: a cancellation of the caller does not cut the write short."""
        row = UsageRow(
            organization_id=self.ctx.organization_id,
            actor_type=self.ctx.actor.type,
            actor_id=self.ctx.actor.id,
            action=self.ctx.label,
            via=self.ctx.via,
            purpose=self.purpose,
            named_model=self.named.name,
            provider=self.named.provider,
            provider_model=self.named.model,
            input_tokens=usage.input,
            output_tokens=usage.output,
            cache_read_tokens=usage.cache_read,
            cache_write_tokens=usage.cache_write,
            duration_ms=max(0, round((time.monotonic() - started) * 1000)),
            outcome=outcome,
            cost=cost(self.named, usage),
        )
        write = asyncio.ensure_future(self.store.record(row))
        _writing.add(write)
        write.add_done_callback(_writing.discard)
        await asyncio.shield(write)


class _DriverBug(Exception):
    """Marks the end of a call by a driver's bug; the caller gets a generic `BastError` instead."""


def _log_driver_bug(named: NamedModel, exc: BaseException) -> None:
    """A driver's bug at error level: its type and its traceback's frames, never its message (which can quote
    the prompt)."""
    frames = "".join(traceback.format_tb(exc.__traceback__))
    logger.error(
        "AI model %s: the driver failed (%s); its message is not logged. Traceback (most recent call last):\n%s",
        named.name, type(exc).__name__, frames,
    )


def _driver(named: NamedModel) -> tuple[Driver, UsageStore]:
    from bast.ai import runtime

    ai = runtime()
    return ai.drivers[named.provider], ai.usage


async def _attempts[R](
    named: NamedModel,
    purpose: str,
    run: Callable[[Driver], Awaitable[R]],
    usage_of: Callable[[R], Usage],
) -> R:
    """Run `run` against the model's driver: the limit check, then up to `retries` + 1 attempts of `timeout`
    each, all inside one `deadline`, with a usage record after each attempt.

    The deadline bounds the attempts and the waits between them, not the record of the attempt that ends the
    call: a reply, a refusal or a driver's error is held, the deadline scope left, and only then its row
    written, so a slow usage write never turns a finished answer into `AiUnavailable`."""
    ctx = current_context()  # MissingContextError outside one, before anything is attempted
    driver, store = _driver(named)
    call = _Call(ctx, named, purpose, store)
    loop = asyncio.get_running_loop()
    retry_after: int | None = None
    attempts = named.retries + 1
    # The attempt that ends the call: its outcome, usage and start, and its result or the error to raise.
    final: tuple[Outcome, Usage, float, R | None, BaseException | None] | None = None
    try:
        async with asyncio.timeout(named.deadline) as deadline:
            # Inside the deadline: a check stuck on a starved pool or a slow store fails closed (`AiUnavailable`).
            limit = await store.check(ctx.organization_id, priced=named.price is not None)
            if limit and named.price is None:  # its calls would count nothing against the limit
                raise ConfigurationError(
                    f"AI model {named.name!r} has no price, and this organization has a usage limit: give it a price"
                )
            for attempt in range(attempts):
                started = time.monotonic()
                wait = 0.0
                attempt_timer = asyncio.timeout(named.timeout)
                try:
                    async with attempt_timer:
                        result = await run(driver)
                except RateLimitedError as exc:
                    await call.record("failed", Usage(), started)
                    if exc.retry_after is not None:
                        retry_after = math.ceil(exc.retry_after)
                        wait = exc.retry_after
                    else:
                        wait = backoff(attempt)
                except TemporaryError:
                    await call.record("failed", Usage(), started)
                    wait = backoff(attempt)
                except RefusedError:
                    final = ("refused", Usage(), started, None, AiRefused())
                    break
                except asyncio.CancelledError:
                    # The deadline cancels the attempt too; only the caller's cancellation is `cancelled`.
                    await call.record("failed" if deadline.expired() else "cancelled", Usage(), started)
                    raise
                except Exception as exc:
                    if isinstance(exc, TimeoutError) and attempt_timer.expired():  # this attempt's timeout: retried
                        await call.record("failed", Usage(), started)
                        wait = backoff(attempt)
                    elif isinstance(exc, DriverError | BastError):  # RequestRejected, or Bast's own: as it is
                        if isinstance(exc, DriverError):
                            logger.error(
                                "AI model %s: the driver rejected the request (%s)", named.name, type(exc).__name__
                            )
                        final = ("failed", Usage(), started, None, exc)
                        break
                    else:  # a driver's bug (its own TimeoutError too): not retried, and its message never shown
                        _log_driver_bug(named, exc)
                        final = ("failed", Usage(), started, None, _DriverBug())
                        break
                else:
                    usage = usage_of(result)
                    if isinstance(result, ModelReply) and result.stop == "refused":
                        final = ("refused", usage, started, None, AiRefused())
                    else:
                        final = ("succeeded", usage, started, result, None)
                    break
                if attempt == attempts - 1:
                    break
                when = deadline.when()
                left = math.inf if when is None else when - loop.time()
                if wait >= left:  # the wait would outlast the deadline: say so now, not at the deadline
                    retry_after = math.ceil(wait)
                    break
                await asyncio.sleep(wait)
    except TimeoutError:
        pass  # the deadline: not retried (an attempt that had already finished is kept in `final`)
    if final is not None:
        outcome, usage, started, result, error = final
        await call.record(outcome, usage, started)
        if isinstance(error, _DriverBug):
            raise BastError() from None  # the bug's message can quote the prompt: neither chained nor shown
        if error is not None:
            raise error
        return cast("R", result)
    logger.warning(
        "AI model %s (provider %s) is unavailable: out of retries or past its deadline", named.name, named.provider
    )
    raise AiUnavailable(retry_after=retry_after)


async def call_model(named: NamedModel, request: ModelRequest, *, purpose: str) -> ModelReply:
    """Send `request` to `named`'s driver with the limit check, retries, deadline and usage records."""

    async def run(driver: Driver) -> ModelReply:
        return await driver.generate(request)

    return await _attempts(named, purpose, run, lambda reply: reply.usage)


def _named(model: str | None, kind: str) -> NamedModel:
    from bast.ai import runtime

    named = runtime().config.model(model)
    if named.kind != kind:
        raise ConfigurationError(f"AI model {named.name!r} is a {named.kind} model; this call needs a {kind} model")
    return named


def _messages(prompt: str | Sequence[Message]) -> list[Message]:
    return [Message(role="user", content=prompt)] if isinstance(prompt, str) else list(prompt)


def _request(named: NamedModel, system: str | None, messages: Sequence[Message], **fields: Any) -> ModelRequest:
    return ModelRequest(
        model=named.model,
        system=system,
        messages=messages,
        max_output=named.max_output,
        options=named.options,
        timeout=named.timeout,
        **fields,
    )


async def generate(prompt: str | Sequence[Message], *, model: str | None = None, system: str | None = None) -> str:
    """The model's text answer to `prompt` (a string, or messages of an app-built exchange)."""
    named = _named(model, "chat")
    reply = await call_model(named, _request(named, system, _messages(prompt)), purpose="generate")
    return reply.text


def _unfenced(text: str) -> str:
    """`text` without a Markdown code fence around it, which models add when asked for JSON in prose."""
    stripped = text.strip()
    if stripped.startswith("```") and stripped.endswith("```"):
        stripped = stripped[3:-3]
        first, _, rest = stripped.partition("\n")
        stripped = rest if first.strip().isalpha() or not first.strip() else stripped
    return stripped.strip()


def _correction(error: ValidationError) -> str:
    """What was wrong with an answer, for the model's corrective retry: field paths and messages, no input."""
    problems = "; ".join(
        f"{'.'.join(str(part) for part in e['loc']) or 'the answer'}: {e['msg']}"
        for e in error.errors(include_url=False, include_input=False)
    )
    return f"That answer did not match the schema ({problems}). Answer again with only the corrected JSON object."


@functools.lru_cache(maxsize=256)
def _schema(type_: type[BaseModel]) -> dict[str, Any]:
    """`type_`'s JSON schema, built once per type: drivers read it and do not change it."""
    return type_.model_json_schema()


async def extract[T: BaseModel](
    type_: type[T], prompt: str | Sequence[Message], *, model: str | None = None, system: str | None = None
) -> T:
    """The model's answer to `prompt` as a `type_`. An answer that does not validate is retried once, told the
    error; a second invalid one raises `AiInvalidAnswer`. The corrective retry is a second model call with its
    own retries and deadline, so `extract` can take up to twice the model's deadline."""
    named = _named(model, "chat")
    driver, _ = _driver(named)
    schema = _schema(type_)
    if driver.capabilities.structured_output:
        fields: dict[str, Any] = {"output_schema": schema}
    else:
        instruction = JSON_INSTRUCTION + json.dumps(schema)
        system = f"{system}\n\n{instruction}" if system else instruction
        fields = {}
    messages = _messages(prompt)
    for attempt in range(2):
        reply = await call_model(named, _request(named, system, messages, **fields), purpose="extract")
        try:
            return type_.model_validate_json(_unfenced(reply.text))
        except ValidationError as exc:
            if attempt == 0:
                messages = [*messages, Message.from_reply(reply), Message(role="user", content=_correction(exc))]
    raise AiInvalidAnswer()  # outside the `except`: the invalid answer is not chained


async def embed(texts: Sequence[str], *, model: str | None = None) -> list[list[float]]:
    """One vector per text, from an embeddings model, each the model's `dimensions` long. A driver that answers
    otherwise is a bug: logged (counts only) and raised as a generic `BastError`."""
    named = _named(model, "embeddings")
    batch = list(texts)

    async def run(driver: Driver) -> Embeddings:
        return await driver.embed(named.model, batch, named.timeout)

    result = await _attempts(named, "embed", run, lambda embeddings: embeddings.usage)
    vectors = result.vectors
    wrong = 0 if named.dimensions is None else sum(len(vector) != named.dimensions for vector in vectors)
    if len(vectors) != len(batch) or wrong:
        driver, _ = _driver(named)
        logger.error(
            "AI model %s: the driver (%s) answered %d vectors for %d texts, %d of them not %s long",
            named.name, type(driver).__name__, len(vectors), len(batch), wrong, named.dimensions,
        )
        raise BastError()
    return vectors
