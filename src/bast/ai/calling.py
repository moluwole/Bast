"""Calling a model: the limit check, attempts with retries inside one deadline, and a usage record per attempt.

`call_model` is the one entry the public calls (and later deliveries) go through. Neither the prompt nor the
API key reaches an error or a log line: errors are Bast's own, and logs name the model and an error's type.
"""

import asyncio
import copy
import functools
import json
import logging
import math
import random
import time
import traceback
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import ROUND_CEILING, Decimal
from typing import TYPE_CHECKING, Any, Final, Literal, cast

from pydantic import BaseModel, ValidationError

from bast._context import Context, current_context
from bast.ai.config import NamedModel
from bast.ai.driver import (
    Driver,
    DriverError,
    DriverTimeout,
    Embeddings,
    Message,
    ModelReply,
    ModelRequest,
    RateLimitedError,
    RefusedError,
    TemporaryError,
    TextPart,
    ToolCall,
    Usage,
)
from bast.ai.usage_store import OUTAGE_RETRY_AFTER, Outcome, UsageRow, UsageStore
from bast.errors import AiInvalidAnswer, AiRefused, AiUnavailable, BastError, ConfigurationError, logged, unreported

if TYPE_CHECKING:
    from bast.ai.state import AiRuntime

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
    """Tokens × price ÷ 1,000,000, rounded up to 6 places (so a limit errs safe); None without a price.
    Cache-read and cache-write tokens are priced only when the model sets `cache_read` or `cache_write`: without
    one they add nothing (and a positive limit is refused for a model whose driver reports them)."""
    price = named.price
    if price is None:
        return None
    total = usage.input * price.input + usage.output * price.output
    if price.cache_read is not None:
        total += usage.cache_read * price.cache_read
    if price.cache_write is not None:
        total += usage.cache_write * price.cache_write
    return (total / MILLION).quantize(COST_PLACES, rounding=ROUND_CEILING)


BYTES_PER_TOKEN: Final = 3
"""The estimate's input tokens are the UTF-8 bytes ÷ 3, rounded up (R45): about a third over for English, and
still not under for text outside ASCII (2 to 4 bytes a character, near a token a character)."""


def _bytes(text: str) -> int:
    return len(text.encode("utf-8", "surrogatepass"))


def _json_bytes(value: Mapping[str, Any]) -> int:
    return _bytes(json.dumps(dict(value), default=str))


def _message_bytes(message: Message) -> int:
    if isinstance(message.content, str):
        return _bytes(message.content)
    total = 0
    for part in message.content:
        if isinstance(part, TextPart):
            total += _bytes(part.text)
        elif isinstance(part, ToolCall):
            total += _bytes(part.name) + _json_bytes(part.arguments)
        else:
            total += _bytes(part.content)
    return total


def input_estimate(size: int) -> int:
    """The input tokens Bast estimates for `size` UTF-8 bytes of request (R45)."""
    return math.ceil(size / BYTES_PER_TOKEN)


def estimate(named: NamedModel, request: ModelRequest) -> Usage:
    """A conservative guess at an attempt's tokens when the provider did not say (R23): input a token per 3
    UTF-8 bytes of the system prompt, the messages, the tools and the schema, rounded up (R45); output the
    model's whole `max_output`."""
    size = _bytes(request.system or "") + sum(_message_bytes(m) for m in request.messages)
    for tool in request.tools:
        size += _bytes(tool.name) + _bytes(tool.description) + _json_bytes(tool.input_schema)
    if request.output_schema is not None:
        size += _json_bytes(request.output_schema)
    return Usage(input=input_estimate(size), output=named.max_output)


@dataclass(frozen=True)
class _Call:
    """What every usage row of one call shares."""

    ctx: Context
    named: NamedModel
    purpose: str
    store: UsageStore

    async def record(
        self,
        outcome: Outcome,
        usage: Usage,
        started: float,
        *,
        estimated: bool = False,
        provider_model: str | None = None,
        refusal_category: str | None = None,
    ) -> None:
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
            provider_model=provider_model or self.named.model,
            input_tokens=usage.input,
            output_tokens=usage.output,
            cache_read_tokens=usage.cache_read,
            cache_write_tokens=usage.cache_write,
            duration_ms=max(0, round((time.monotonic() - started) * 1000)),
            outcome=outcome,
            cost=cost(self.named, usage),  # the named model's price, whichever model the provider served
            estimated=estimated,
            refusal_category=refusal_category,
        )
        write = asyncio.ensure_future(self.store.record(row))
        _writing.add(write)
        write.add_done_callback(_writing.discard)
        await asyncio.shield(write)


@dataclass(frozen=True)
class _Final[R]:
    """The attempt that ends the call: its row, and its result or the error to raise."""

    outcome: Outcome
    usage: Usage
    started: float
    result: R | None = None
    error: BaseException | None = None
    estimated: bool = False
    provider_model: str | None = None
    refusal_category: str | None = None


class _DriverBug(Exception):
    """Marks the end of a call by a driver's bug; the caller gets a generic `BastError` instead."""


def _log_driver_bug(named: NamedModel, exc: BaseException) -> None:
    """A driver's bug at error level: its type and its traceback's frames, never its message (which can quote
    the prompt)."""
    frames = "".join(traceback.format_tb(exc.__traceback__))
    logger.error(
        "AI model %s: the driver failed (%s); its message is not logged. Traceback (most recent call last):\n%s",
        named.name, type(exc).__name__, frames, extra=logged(exc),
    )


def _runtime() -> "AiRuntime":
    from bast.ai import runtime

    return runtime()


def _driver(named: NamedModel) -> tuple[Driver, UsageStore]:
    ai = _runtime()
    return ai.drivers[named.provider], ai.usage


def _under_limit_fix(named: NamedModel) -> str:
    return "give it a price" if named.price is None else "give it cache_read and cache_write prices"


async def _attempts[R](
    named: NamedModel,
    purpose: str,
    run: Callable[[Driver], Awaitable[R]],
    usage_of: Callable[[R], Usage],
    guess: Callable[[], Usage],
) -> R:
    """Run `run` against the model's driver: the limit check, then up to `retries` + 1 attempts of `timeout`
    each, all inside one `deadline`, with a usage record after each attempt (`guess` its usage when the
    provider did not say, though the request may have reached it).

    The deadline bounds the attempts and the waits between them, not the record of the attempt that ends the
    call: a reply, a refusal or a driver's error is held, the deadline scope left, and only then its row
    written, so a slow usage write never turns a finished answer into `AiUnavailable`.

    A driver error never reaches the caller: it is logged as the model, its type and its request id only, and
    answered with Bast's own error, raised `from None`."""
    ctx = current_context()  # MissingContextError outside one, before anything is attempted
    ai = _runtime()
    driver, store = ai.drivers[named.provider], ai.usage
    call = _Call(ctx, named, purpose, store)
    loop = asyncio.get_running_loop()
    retry_after: int | None = None
    last: DriverError | None = None  # the last retried failure, named in the log when the call runs out
    attempts = named.retries + 1
    final: _Final[R] | None = None
    checked = False  # the limit check has answered: a deadline before then is the usage store's, not the model's

    def known(exc: DriverError) -> tuple[Usage, bool]:
        if exc.usage is not None:
            return exc.usage, False
        if isinstance(exc, RateLimitedError):  # R35: refused before it was processed, so nothing to bill
            return Usage(), False
        return guess(), True

    try:
        async with asyncio.timeout(named.deadline) as deadline:
            # Inside the deadline: a check stuck on a starved pool or a slow store fails closed (`AiUnavailable`).
            unpriced = ai.unpriced(named)
            limit = await store.check(ctx.organization_id, priced=unpriced is None)
            checked = True
            if limit and unpriced is not None:  # its calls would under-count against the limit
                raise ConfigurationError(
                    f"AI model {named.name!r} {unpriced}, and this organization has a usage limit: "
                    f"{_under_limit_fix(named)}"
                )
            for attempt in range(attempts):
                started = time.monotonic()
                attempt_timer = asyncio.timeout(named.timeout)
                try:
                    async with attempt_timer:
                        result = await run(driver)
                except (RateLimitedError, TemporaryError) as exc:
                    usage, estimated = known(exc)
                    await call.record("failed", usage, started, estimated=estimated)
                    last = exc
                    retry_after = None if exc.retry_after is None else math.ceil(exc.retry_after)  # this failure's
                    if exc.retry_after is not None:
                        wait = exc.retry_after
                    else:
                        wait = backoff(attempt) if ai.backoff else 0.0
                except DriverTimeout as exc:
                    # R42: the SDK timed out after sending; the provider may still be billing the answer.
                    usage, estimated = known(exc)
                    logger.warning(
                        "AI model %s: the driver timed out waiting for the answer (request id %s)",
                        named.name, exc.request_id,
                    )
                    final = _Final("failed", usage, started, error=AiUnavailable(), estimated=estimated)
                    break
                except RefusedError as exc:
                    usage, estimated = known(exc)
                    logger.info(
                        "AI model %s: refused (%s, category %s, request id %s)",
                        named.name, type(exc).__name__, exc.category, exc.request_id,
                    )
                    final = _Final(
                        "refused", usage, started, error=AiRefused(), estimated=estimated,
                        refusal_category=exc.category,
                    )
                    break
                except asyncio.CancelledError:
                    # The deadline cancels the attempt too; only the caller's cancellation is `cancelled`. Either
                    # way the request may have reached the provider: its tokens are estimated.
                    outcome: Outcome = "failed" if deadline.expired() else "cancelled"
                    await call.record(outcome, guess(), started, estimated=True)
                    raise
                except Exception as exc:
                    if isinstance(exc, TimeoutError) and attempt_timer.expired():
                        # This attempt's timeout: not retried, as a timed-out generation is usually still billing.
                        logger.warning("AI model %s: an attempt ran past its timeout (%ss)", named.name, named.timeout)
                        final = _Final("failed", guess(), started, error=AiUnavailable(), estimated=True)
                    elif isinstance(exc, DriverError):  # RequestRejected: the request itself was wrong
                        usage, estimated = known(exc)
                        logger.error(
                            "AI model %s: the driver rejected the request (%s, request id %s)",
                            named.name, type(exc).__name__, exc.request_id, extra=logged(exc),
                        )
                        final = _Final("failed", usage, started, error=unreported(BastError()), estimated=estimated)
                    elif isinstance(exc, BastError):  # Bast's own (the fake's "nothing scripted"): as it is
                        final = _Final("failed", Usage(), started, error=exc)
                    else:  # a driver's bug (its own TimeoutError too): not retried, and its message never shown
                        _log_driver_bug(named, exc)
                        final = _Final("failed", Usage(), started, error=_DriverBug())
                    break
                else:
                    usage = usage_of(result)
                    served = result.model if isinstance(result, ModelReply) else None
                    if isinstance(result, ModelReply) and result.stop == "refused":
                        logger.info("AI model %s: refused (category %s)", named.name, result.refusal_category)
                        final = _Final(
                            "refused", usage, started, error=AiRefused(), provider_model=served,
                            refusal_category=result.refusal_category,
                        )
                    else:
                        final = _Final("succeeded", usage, started, result=result, provider_model=served)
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
        await call.record(
            final.outcome, final.usage, final.started, estimated=final.estimated,
            provider_model=final.provider_model, refusal_category=final.refusal_category,
        )
        if isinstance(final.error, _DriverBug):
            raise unreported(BastError()) from None  # the bug's message can quote the prompt: neither chained nor shown
        if final.error is not None:
            raise final.error from None  # a driver error's text and cause never travel with Bast's own error
        return cast("R", final.result)
    if not checked:  # R38: a starved or slow store, as when its own wait ends the check
        logger.warning("AI model %s: the usage limit check ran past the deadline; the call is refused", named.name)
        raise AiUnavailable(retry_after=OUTAGE_RETRY_AFTER)
    logger.warning(
        "AI model %s (provider %s) is unavailable: out of retries or past its deadline (last error: %s, request id %s)",
        named.name, named.provider, type(last).__name__ if last else None, last.request_id if last else None,
    )
    raise AiUnavailable(retry_after=retry_after)


async def call_model(named: NamedModel, request: ModelRequest, *, purpose: str) -> ModelReply:
    """Send `request` to `named`'s driver with the limit check, retries, deadline and usage records."""

    async def run(driver: Driver) -> ModelReply:
        if request.output_schema is None:
            return await driver.generate(request)
        # a copy per attempt: a driver that changes the schema (strict-mode rules) cannot change the next call's
        return await driver.generate(replace(request, output_schema=copy.deepcopy(request.output_schema)))

    return await _attempts(named, purpose, run, lambda reply: reply.usage, lambda: estimate(named, request))


def _named(model: str | None, kind: str) -> NamedModel:
    from bast.ai import runtime

    named = runtime().config.model(model)
    if named.kind != kind:
        raise ConfigurationError(f"AI model {named.name!r} is a {named.kind} model; this call needs a {kind} model")
    return named


def _messages(prompt: str | Sequence[Message]) -> list[Message]:
    """The prompt as messages; ValueError, before anything is sent, for an empty prompt or no messages."""
    messages = [Message(role="user", content=prompt)] if isinstance(prompt, str) else list(prompt)
    if not messages or prompt == "":
        raise ValueError("an AI prompt cannot be empty: pass the prompt's text, or at least one message")
    return messages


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
    """The model's text answer to `prompt` (a string, or messages of an app-built exchange). An answer cut at the
    model's `max_output` is returned as it is, with a warning in the log naming the model."""
    messages = _messages(prompt)
    named = _named(model, "chat")
    reply = await call_model(named, _request(named, system, messages), purpose="generate")
    if reply.stop == "max_output":
        logger.warning("AI model %s: the answer stopped at max_output, so it may be cut short", named.name)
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
    """`type_`'s JSON schema, built once per type. Never handed out as it is: each request gets a copy."""
    return type_.model_json_schema()


async def extract[T: BaseModel](
    type_: type[T], prompt: str | Sequence[Message], *, model: str | None = None, system: str | None = None
) -> T:
    """The model's answer to `prompt` as a `type_`. An answer that does not validate is retried once, told the
    error; a second invalid one raises `AiInvalidAnswer`. The corrective retry is a second model call with its
    own retries and deadline, so `extract` can take up to twice the model's deadline. An answer cut at the
    model's `max_output` is not retried (it would be cut again): it raises `AiInvalidAnswer` at once."""
    messages = _messages(prompt)
    named = _named(model, "chat")
    schema = _schema(type_)
    if _runtime().capabilities(named).structured_output:
        fields: dict[str, Any] = {"output_schema": copy.deepcopy(schema)}
    else:
        instruction = JSON_INSTRUCTION + json.dumps(schema)
        system = f"{system}\n\n{instruction}" if system else instruction
        fields = {}
    for attempt in range(2):
        reply = await call_model(named, _request(named, system, messages, **fields), purpose="extract")
        if reply.stop == "max_output":
            logger.warning("AI model %s: the typed answer stopped at max_output; not retried", named.name)
            break
        try:
            return type_.model_validate_json(_unfenced(reply.text))
        except ValidationError as exc:
            if attempt == 0:
                messages = [*messages, Message.from_reply(reply), Message(role="user", content=_correction(exc))]
    raise AiInvalidAnswer()  # outside the `except`: the invalid answer is not chained


async def embed(
    texts: Sequence[str], *, model: str | None = None, purpose: Literal["query", "document"] | None = None
) -> list[list[float]]:
    """One vector per text, from an embeddings model, each the model's `dimensions` long. `purpose` says whether
    the texts are search queries or stored documents, for models whose embeddings differ by input type. A bare
    string is refused (`TypeError`); no texts answer `[]` with no call. A driver that answers otherwise is a bug:
    logged (counts only) and raised as a generic `BastError`."""
    if isinstance(texts, str):
        raise TypeError("ai.embed takes a list of texts, not one string: pass a list of texts")
    batch = list(texts)
    named = _named(model, "embeddings")
    if not batch:
        return []

    async def run(driver: Driver) -> Embeddings:
        return await driver.embed(named.model, batch, named.timeout, purpose=purpose)

    def guess() -> Usage:
        return Usage(input=input_estimate(sum(_bytes(text) for text in batch)))

    result = await _attempts(named, "embed", run, lambda embeddings: embeddings.usage, guess)
    vectors = result.vectors
    wrong = 0 if named.dimensions is None else sum(len(vector) != named.dimensions for vector in vectors)
    if len(vectors) != len(batch) or wrong:
        driver, _ = _driver(named)
        logger.error(
            "AI model %s: the driver (%s) answered %d vectors for %d texts, %d of them not %s long",
            named.name, type(driver).__name__, len(vectors), len(batch), wrong, named.dimensions,
            extra=logged("WrongEmbeddings", report=False),  # the error raised here is the event
        )
        raise BastError()
    return vectors
