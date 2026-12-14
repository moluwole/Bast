"""Usage records and the monthly limit: one record per model call attempt, and the month's total checked before
each call.

The store follows the app's features (`bast.modules.ai`): with `database`, `DatabaseUsage` keeps the records in
`bast_ai_usage` and the month's total is their sum; without it, with jobs on Redis, `RedisUsage` logs each record
and keeps the total in Redis; with neither, `LogUsage` only logs (no limit can be enforced then, so startup refuses
`AI_USAGE_LIMIT`).

The month is the UTC calendar month, `"YYYY-MM"`, decided when a record is written (`_now`). Money is a `Decimal`
everywhere in the public API; the tables hold integer millionths (`to_micros`, `from_micros`), which `Sum` adds
exactly. A record holds counts, never content: no prompt, no answer, no key.
"""

import logging
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any, Final, Literal, Protocol

from bast._context import Actor, Context, current_context, open_context, system
from bast.errors import AiLimitReached, MissingContextError

logger = logging.getLogger(__name__)

Outcome = Literal["succeeded", "failed", "refused", "cancelled"]

MICROS: Final = 6
"""Money is kept to 6 decimal places: the cost's own precision."""

REDIS_PREFIX: Final = "bast:ai:total:"
REDIS_TTL: Final = timedelta(days=40)
"""A month's Redis total outlives its month, then goes: set on the key's first write."""

USAGE_ACTOR: Final[Actor] = system("ai.usage")


def _now() -> datetime:
    """The usage clock (UTC); a function of its own so tests can move it."""
    return datetime.now(UTC)


def current_month() -> str:
    """The current UTC calendar month, `"YYYY-MM"`."""
    return _now().strftime("%Y-%m")


def to_micros(amount: Decimal) -> int:
    """`amount` in integer millionths, rounded half to even."""
    return int((amount * 10**MICROS).quantize(Decimal(1), rounding=ROUND_HALF_EVEN))


def from_micros(micros: int) -> Decimal:
    """Integer millionths as a `Decimal` amount."""
    return Decimal(micros).scaleb(-MICROS)


@dataclass(frozen=True)
class UsageRow:
    """One model call attempt that reached a provider: counts, never content."""

    organization_id: int | None
    actor_type: str
    actor_id: str | None
    action: str
    """The context's label: the action or job name."""
    via: str
    purpose: str
    """What asked: "generate", "extract", "embed" (later "stream", "agent", "answer")."""
    named_model: str
    provider: str
    provider_model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    duration_ms: int
    outcome: Outcome
    cost: Decimal | None
    """Tokens × price ÷ 1,000,000, to 6 places; None when the model has no price."""
    agent_run_id: int | None = None
    """The agent run the call belongs to (agent runs come in a later delivery)."""


@dataclass(frozen=True)
class UsageSummary:
    """An organization's spending for one month, and its limit (None: no limit)."""

    month: str
    total: Decimal
    limit: Decimal | None


class UsageStore(Protocol):
    async def record(self, row: UsageRow) -> None: ...

    async def check(self, organization_id: int | None) -> None:
        """Raise `AiLimitReached` when the organization is at its limit."""
        ...

    async def total(self, organization_id: int | None, month: str) -> Decimal: ...

    async def limit_for(self, organization_id: int | None) -> Decimal | None:
        """The organization's monthly limit; None or 0 means no limit."""
        ...


def limit_reached(total: Decimal, limit: Decimal | None) -> bool:
    """Whether `total` is at `limit`: never for no limit (None or 0)."""
    return limit is not None and limit > 0 and total >= limit


def _log(row: UsageRow) -> None:
    """The row as one info line with its fields as structured fields (`extra`): counts only, no content."""
    fields: dict[str, Any] = asdict(row)
    fields["cost"] = None if row.cost is None else str(row.cost)
    logger.info("AI usage: %s %s on %s", row.purpose, row.outcome, row.named_model, extra=fields)


class LogUsage:
    """Without a shared store: one log line per record, no totals, no limit."""

    async def record(self, row: UsageRow) -> None:
        _log(row)

    async def check(self, organization_id: int | None) -> None:
        return None

    async def total(self, organization_id: int | None, month: str) -> Decimal:
        return Decimal(0)

    async def limit_for(self, organization_id: int | None) -> Decimal | None:
        return None


def redis_key(organization_id: int | None, month: str, prefix: str = REDIS_PREFIX) -> str:
    """The Redis key of an organization's (or the app's) total for `month`."""
    return f"{prefix}{'app' if organization_id is None else organization_id}:{month}"


class RedisUsage:
    """Without `database`, with jobs on Redis: each record logged, the month's total in integer millionths an
    `INCRBY` in Redis (exact, and atomic across workers), the limit `AI_USAGE_LIMIT` alone."""

    def __init__(self, url: str, *, limit: Decimal | None, prefix: str = REDIS_PREFIX) -> None:
        import redis.asyncio as aioredis

        self._redis: aioredis.Redis = aioredis.from_url(url, decode_responses=True)
        self._limit = limit
        self._prefix = prefix

    async def record(self, row: UsageRow) -> None:
        _log(row)
        if row.cost is None:
            return
        key = redis_key(row.organization_id, current_month(), self._prefix)
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.incrby(key, to_micros(row.cost))
            pipe.expire(key, REDIS_TTL, nx=True)
            await pipe.execute()

    async def check(self, organization_id: int | None) -> None:
        if limit_reached(await self.total(organization_id, current_month()), self._limit):
            raise AiLimitReached()

    async def total(self, organization_id: int | None, month: str) -> Decimal:
        value = await self._redis.get(redis_key(organization_id, month, self._prefix))
        return Decimal(0) if value is None else from_micros(int(value))

    async def limit_for(self, organization_id: int | None) -> Decimal | None:
        return self._limit

    async def close(self) -> None:
        await self._redis.aclose()


def _reading() -> Any:
    return open_context(
        actor=USAGE_ACTOR, org=None, via="internal", label="ai.usage", defer_events=True, read_only=True,
        audit_writes=False,
    )


def single_writer(database_url: str | None) -> bool:
    """Whether `DATABASE_URL` names SQLite, whose one writer at a time is whoever holds its write lock."""
    return database_url is not None and database_url.split(":", 1)[0].split("+", 1)[0] == "sqlite"


def _writing_context() -> Context | None:
    """The current context when it has written in its transaction (so it holds its database's write lock)."""
    try:
        ctx = current_context()
    except MissingContextError:
        return None
    return ctx if ctx.wrote and ctx.has_session and not ctx.read_only else None


class DatabaseUsage:
    """With `database`: one `AiUsage` row per record, written in a context (and transaction) of its own, so a
    rolled-back action's calls still count; the month's total is the sum of its rows; the limit is the
    organization's `AiLimit`, else `AI_USAGE_LIMIT`.

    On SQLite (`single_writer`), a record made while the current context has written goes on that context's own
    session: a second connection could not write until the context's transaction ends. On SQLite, the usage of
    an action that rolls back (after writing) is rolled back with it."""

    def __init__(self, *, limit: Decimal | None, single_writer: bool = False) -> None:
        self._default = limit
        self._single_writer = single_writer

    async def record(self, row: UsageRow) -> None:
        from bast.ai.models import AiUsage

        fields: dict[str, Any] = asdict(row)
        cost = fields.pop("cost")
        usage = AiUsage(**fields, month=current_month(), cost_micros=None if cost is None else to_micros(cost))
        if self._single_writer and _writing_context() is not None:
            await usage.save()  # on the writing context's session, in its transaction
            return
        async with open_context(
            actor=USAGE_ACTOR, org=row.organization_id, via="internal", label="ai.usage", defer_events=True,
            read_only=False, audit_writes=False,
        ):
            await usage.save()

    async def check(self, organization_id: int | None) -> None:
        async with _reading():
            total = await self._total(organization_id, current_month())
            limit = await self._limit_for(organization_id)
        if limit_reached(total, limit):
            raise AiLimitReached()

    async def total(self, organization_id: int | None, month: str) -> Decimal:
        async with _reading():
            return await self._total(organization_id, month)

    async def limit_for(self, organization_id: int | None) -> Decimal | None:
        async with _reading():
            return await self._limit_for(organization_id)

    async def _total(self, organization_id: int | None, month: str) -> Decimal:
        from bast.ai.models import AiUsage
        from bast.models.aggregate import Sum

        [row] = await AiUsage.where(organization_id=organization_id, month=month).aggregate(
            total=Sum("cost_micros")
        ).get()
        return from_micros(int(row["total"] or 0))

    async def _limit_for(self, organization_id: int | None) -> Decimal | None:
        from bast.ai.models import AiLimit

        limit = await AiLimit.where(organization_id=organization_id).first()
        if limit is None or limit.limit_micros is None:
            return self._default
        return from_micros(limit.limit_micros)


async def summary(store: UsageStore, month: str | None = None) -> UsageSummary:
    """The current context's organization's spending for `month` (default: this month) and its limit."""
    organization_id = current_context().organization_id
    month = month or current_month()
    limit = await store.limit_for(organization_id)
    return UsageSummary(month=month, total=await store.total(organization_id, month), limit=limit or None)
