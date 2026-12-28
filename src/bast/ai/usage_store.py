"""Usage records and the monthly limit: one record per model call attempt, and the month's total checked before
each call.

The store follows the app's features (`bast.modules.ai`): with `database`, `DatabaseUsage` keeps the records in
`bast_ai_usage` and each month's running total in `bast_ai_totals`, added to in the record's own transaction
(owner, 2026-12-14: summing the rows was 27 ms p50 at 1M rows); without it, with jobs on Redis, `RedisUsage`
logs each record and keeps the total in Redis; with neither, `LogUsage` only logs (no limit can be enforced then, so startup refuses
`AI_USAGE_LIMIT`).

The month is the UTC calendar month, `"YYYY-MM"`, decided when a record is written (`_now`). Money is a `Decimal`
everywhere in the public API; the tables hold integer millionths (`to_micros`, `from_micros`), which add up
exactly. A record holds counts, never content: no prompt, no answer, no key.
"""

import asyncio
import contextvars
import itertools
import logging
import re
import time
import uuid
import warnings
import weakref
from collections import deque
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from typing import Any, Final, Literal, Protocol

from bast._context import OWN_SAVEPOINT_KEY, Actor, Context, current_context, open_context, system
from bast.errors import AiLimitReached, AiUnavailable, BastError, ConfigurationError, InvalidInput, MissingContextError, caused_by, logged

logger = logging.getLogger(__name__)

Outcome = Literal["succeeded", "failed", "refused", "cancelled"]

MICROS: Final = 6
"""Money is kept to 6 decimal places: the cost's own precision."""

REDIS_PREFIX: Final = "bast:ai:total:"
REDIS_TTL: Final = timedelta(days=40)
"""A month's Redis total outlives its month, then goes: set on the key's first write."""

USAGE_ACTOR: Final[Actor] = system("ai.usage")

OUTAGE_LOG_EVERY: Final = 60.0
"""Seconds between two warnings about an unreachable usage store: an outage must not flood the log."""

OUTAGE_RETRY_AFTER: Final = 1
"""The `Retry-After` of the `AiUnavailable` a limit check answers with while its store is unreachable."""

RECORD_TIMEOUT: Final = 0.5
"""Seconds a caller waits for its database usage record (a pool wait included) before it goes on without it
(R37, R46). The write itself is not cancelled: it carries on in the background, its record counted as queued
meanwhile (R44), and if it fails the retry writes it. Cancelled inside the driver, a write's connection is torn
down rather than rolled back, which on SQLite could leave the transaction, and the file's one write lock, held
after the connection was closed (17tnw2btr75); so the only cancels (shutdown's) go through `cancel_safely`,
which never cancels a statement while it runs. `record_id` keeps a write that lands twice from counting twice."""

WRITES_MAX: Final = 4
"""Records' first writes running at once, in all: those whose callers wait for them and those still running
after their callers stopped waiting (`RECORD_TIMEOUT`), so the late ones are bounded by it too, however many
callers come and go. At the bound a new record waits, within its caller's `RECORD_TIMEOUT`, for one to end; if
none does, it starts no write and goes to the retry queue, which the one retry writes in batches. Each write
holds a pooled connection for as long as the database takes, so the bound is well under the pool: with the
default pool (5, plus 10 overflow) usage holds at most 5 connections, these 4 and the retry's 1, and the app's
own requests keep the other 10 (17tnw2btr75, Vera H1 and H2). A healthy database writes a record in
milliseconds, so the bound only costs a caller its turn in a burst."""

RETRY_QUEUE_SIZE: Final = 1000
"""Usage records held in memory for retry at most; past it, the oldest is dropped (and counted in the warning).
A late write's record counts here too; dropped while its write still runs, it is lost (and counted) only if that
write then fails."""

RETRY_FIRST_WAIT: Final = 0.1
"""Seconds before the first retry of the queued records; doubled after each failed retry, up to `RETRY_MAX_WAIT`."""

RETRY_MAX_WAIT: Final = 30.0

RETRY_BATCH: Final = 100
"""Queued records written in one transaction by one retry."""

NO_ORGANIZATION: Final = 0
"""The `bast_ai_totals` key of the calls made with no organization. Ids start at 1 on every database Bast
supports, so 0 is no organization's; a NULL key would not do, since a unique key lets many NULL rows in on
every database but SQL Server (and Bast's own nullable keys do so there too)."""

TOTAL_ATTEMPTS: Final = 50
"""Transactions one write may try when its total's increment conflicts with another's (each conflict means
another writer's increment landed): past them, the write fails as any other and is queued for retry."""

WRITTEN_TOTAL_TTL: Final = 60.0
"""Seconds a database store remembers the last total it wrote for an organization and month (R40): a check
answers at least that, so a reader whose snapshot is older (an action's own transaction on MySQL or MariaDB,
which read before its own calls were recorded) still sees this process's spending. The totals a context's own
calls wrote are kept on the context too, for its whole lifetime (`Context.ai_totals`, R43)."""

STALE_DELETE: Final = r"DELETE statement on table 'bast_ai_totals' expected to delete 1 row\(s\); 0 were matched"
"""The model layer's warning about an increment's delete that found no row: expected (`_set_total`)."""

SHUTDOWN_DRAIN_TIMEOUT: Final = 5.0
"""Seconds shutdown gives its one last attempt at the queued records; what it cannot write is logged as lost."""

SHUTDOWN_RETRY_GRACE: Final = 1.0
"""Seconds shutdown lets the retry finish the write it is in, while the drain runs alongside it. Past them the
retry is cancelled: a retry hung in its transaction holds SQLite's one write lock, or the month's total row
elsewhere, and so holds up every write of the drain behind it. The cancel is safe: every usage write runs
through the session provider's `cancel_safely`, so it stops at its next safe point, its transaction rolled
back and its connection invalidated, and the drain writes its records on a fresh connection (Cody r3 H1)."""

SHUTDOWN_CANCEL_GRACE: Final = 1.0
"""Seconds shutdown waits, past `SHUTDOWN_DRAIN_TIMEOUT`, for the writes it then cancels to end (Cody L3)."""


class _Outages:
    """One warning per `OUTAGE_LOG_EVERY` seconds about a store's outage, naming the error's type only (an error's
    text can quote the store's URL, and with it a password), and what it means for the call or the record: a
    record's warning counts the records queued, dropped or skipped since the last warning."""

    def __init__(self, store: str, clock: Callable[[], float] = time.monotonic) -> None:
        self._store = store
        self._clock = clock
        self._logged_at: float | None = None
        self._queued = 0
        self._dropped = 0
        self._skipped = 0

    def _due(self) -> bool:
        now = self._clock()
        if self._logged_at is not None and now - self._logged_at < OUTAGE_LOG_EVERY:
            return False
        self._logged_at = now
        return True

    def _warn(self, during: str, exc: BaseException, consequence: str) -> None:
        logger.warning(
            "AI usage store (%s) unavailable during %s (%s): %s", self._store, during, type(exc).__name__, consequence
        )

    def refused(self, exc: BaseException) -> None:
        """A limit check failed: the call is refused (`AiUnavailable`)."""
        if self._due():
            self._warn("a limit check", exc, "the call is refused")

    def skipped(self, exc: BaseException) -> None:
        """A record could not be written and is not kept."""
        self._skipped += 1
        if self._due():
            self._warn("a record", exc, f"the record is skipped ({self._skipped} skipped since the last warning)")
            self._skipped = 0

    def queued(self, during: str, exc: BaseException, *, queued: int = 0, dropped: int = 0) -> None:
        """A record (or a retry of the queued ones) could not be written: `queued` more were kept for retry, and
        `dropped` older ones let go as the queue was full."""
        self._queued += queued
        self._dropped += dropped
        if self._due():
            what = "the record is queued for retry" if queued else "the queued records wait for the next retry"
            counts = f"{self._queued} queued, {self._dropped} dropped as the queue was full, since the last warning"
            self._warn(during, exc, f"{what} ({counts})")
            self._queued = self._dropped = 0


def _now() -> datetime:
    """The usage clock (UTC); a function of its own so tests can move it."""
    return datetime.now(UTC)


def current_month() -> str:
    """The current UTC calendar month, `"YYYY-MM"`."""
    return _now().strftime("%Y-%m")


def to_micros(amount: Decimal) -> int:
    """`amount` in integer millionths, rounded up (so a limit errs safe)."""
    return int((amount * 10**MICROS).quantize(Decimal(1), rounding=ROUND_CEILING))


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
    estimated: bool = False
    """The tokens are Bast's conservative estimate (the provider did not say, though the request may have
    reached it): input from the request's length, output the model's `max_output`."""
    refusal_category: str | None = None
    """The provider's classification of a refusal (`outcome` "refused"), when it gave one."""


@dataclass(frozen=True)
class UsageSummary:
    """An organization's spending for one month, and its limit (None: no limit)."""

    month: str
    total: Decimal
    limit: Decimal | None


class UsageStore(Protocol):
    async def record(self, row: UsageRow) -> None: ...

    async def check(self, organization_id: int | None, *, priced: bool = True) -> Decimal | None:
        """The organization's limit for this call (None or 0: no limit); `AiLimitReached` when it is at it.

        With `priced` False (the model has no price, so its calls add nothing) the month's total is not read: the
        limit alone is answered, and the caller refuses a positive one."""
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

    async def check(self, organization_id: int | None, *, priced: bool = True) -> Decimal | None:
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
    `INCRBY` in Redis (exact, and atomic across workers), the limit `AI_USAGE_LIMIT` alone.

    The client gives up after `timeout` seconds (0.5), as the rate-limit store's does: it sits on every call.
    With no limit, `check` asks Redis nothing. With one, an unreachable Redis fails the check closed
    (`AiUnavailable`), while a record it cannot write is skipped with a warning, so the answer is kept."""

    def __init__(self, url: str, *, limit: Decimal | None, prefix: str = REDIS_PREFIX, timeout: float = 0.5) -> None:
        import redis.asyncio as aioredis

        self._redis: aioredis.Redis = aioredis.from_url(
            url, decode_responses=True, socket_timeout=timeout, socket_connect_timeout=timeout
        )
        self._limit = limit
        self._prefix = prefix
        self._outages = _Outages("redis")

    async def record(self, row: UsageRow) -> None:
        from redis.exceptions import RedisError

        _log(row)
        if row.cost is None:
            return
        key = redis_key(row.organization_id, current_month(), self._prefix)
        try:
            async with self._redis.pipeline(transaction=True) as pipe:
                pipe.incrby(key, to_micros(row.cost))
                pipe.expire(key, REDIS_TTL, nx=True)
                await pipe.execute()
        except (RedisError, OSError) as exc:  # OSError covers TimeoutError
            self._outages.skipped(exc)

    async def check(self, organization_id: int | None, *, priced: bool = True) -> Decimal | None:
        from redis.exceptions import RedisError

        if not self._limit or not priced:
            return self._limit  # no limit, or nothing to add up for an unpriced model: nothing to ask
        try:
            total = await self.total(organization_id, current_month())
        except (RedisError, OSError) as exc:
            self._outages.refused(exc)
            raise AiUnavailable(retry_after=OUTAGE_RETRY_AFTER) from None
        if limit_reached(total, self._limit):
            raise AiLimitReached()
        return self._limit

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


def _holding_context() -> Context | None:
    """The current context when its session is in a transaction (it has queried or written), and so holds a
    connection of the pool until its transaction ends."""
    try:
        ctx = current_context()
    except MissingContextError:
        return None
    return ctx if ctx.has_session and ctx.session.in_transaction() else None


SESSION_TURN: Final = "bast_ai_turn"
"""The key of the turn lock in a session's `info` (`_session_turn`)."""


def _session_turn(ctx: Context) -> asyncio.Lock:
    """The lock that model calls take turns on `ctx`'s session with (R48): a session runs one operation at a
    time, and SQLAlchemy refuses a second savepoint opened while one is being set up, so calls gathered in one
    context (`asyncio.gather`) would otherwise fail each other's checks. Kept in the session's `info`, not on
    the context (R53): contexts sharing one session (those that join a request) take turns too, so no two
    checks' savepoints, which have one name (`CHECK_SAVEPOINT`), are ever open on a session at once."""
    info = ctx.session.info
    lock = info.get(SESSION_TURN)
    if lock is None:
        lock = info[SESSION_TURN] = asyncio.Lock()
    return lock


@asynccontextmanager
async def _check_reading() -> AsyncGenerator[None]:
    """Where a limit check reads (R36): in the current context's own transaction when it already holds a
    connection, so a check never waits on the pool for a second one while the caller holds the first (a pool of
    N, with N such callers, would otherwise deadlock until its timeout); else in a short context of its own, so
    a caller that has not queried still holds no connection across the model call. Read in the caller's
    transaction, the check sees the committed usage and the caller's own; it reads there inside a savepoint
    (`_check_savepoint`), so a statement of the check that fails is rolled back to it and does not leave the
    caller's transaction aborted (as Postgres would), and on the session's turn (`_session_turn`)."""
    holder = _holding_context()
    if holder is None:
        async with _reading():
            yield
        return
    async with _session_turn(holder), _check_savepoint(holder):
        yield


CHECK_SAVEPOINT: Final = "bast_ai_check"
"""The name of the check's savepoint, the same on every call (R52)."""


@asynccontextmanager
async def _check_savepoint(ctx: Context) -> AsyncGenerator[None]:
    """A savepoint around the check's reads in `ctx`'s transaction, with one name on every call (R52). The
    session's `begin_nested` numbers its savepoints per connection (`sa_savepoint_1`, `_2`, ...), each a new
    statement text, which asyncpg prepares again and caches, evicting others: past about 50-100 checks in one
    context the check's p99 neared 10 ms (Vera M1). As `begin_nested` does, pending changes are flushed first,
    so none is flushed inside the savepoint (and undone by its rollback, unseen by the session). The statements
    are the dialect's own (`do_savepoint`, `do_rollback_to_savepoint`, `do_release_savepoint`, through the
    connection's `run_sync`), as `begin_nested` sends them: SQL Server's `SAVE TRANSACTION` with no release,
    and no RELEASE on Oracle, which has none (R53). Only the session's and dialect's public API is used:
    `bast.ai` imports no SQLAlchemy. The session's turn (`_session_turn`) is held, so no other savepoint of
    `bast.ai` is open on the session meanwhile."""
    session = ctx.session
    await session.flush()
    connection = await session.connection()
    await connection.run_sync(lambda c: c.dialect.do_savepoint(c, CHECK_SAVEPOINT))
    try:
        # A statement this task has refused here is undone here, and does not finish the context.
        session.info[OWN_SAVEPOINT_KEY] = asyncio.current_task()
        try:
            yield
        finally:
            del session.info[OWN_SAVEPOINT_KEY]
    except BaseException:
        try:
            await connection.run_sync(lambda c: c.dialect.do_rollback_to_savepoint(c, CHECK_SAVEPOINT))
            await connection.run_sync(lambda c: c.dialect.do_release_savepoint(c, CHECK_SAVEPOINT))
        except Exception:  # the connection is gone (an outage): the check's own error is the one to raise
            logger.debug("AI usage limit check: its savepoint could not be rolled back", exc_info=True)
        raise
    await connection.run_sync(lambda c: c.dialect.do_release_savepoint(c, CHECK_SAVEPOINT))


_SQLALCHEMY_OUTAGES: Final = frozenset({"DBAPIError", "TimeoutError", "DisconnectionError"})
"""SQLAlchemy's errors that say the database could not be used: a driver's error (its `DBAPIError`), the pool
giving up waiting for a connection (its own `TimeoutError`, not the built-in one) and a dropped connection."""


def _outage(exc: BaseException) -> bool:
    """Whether `exc` says the database could not be used: a connection or timeout error (`OSError`), a driver's
    error, the pool giving up or a dropped connection (SQLAlchemy's `_SQLALCHEMY_OUTAGES`, matched by name and
    module: `bast.ai` imports no SQLAlchemy), or an increment that kept conflicting. Anything else (a misused
    session, a warning raised as an error) is a fault, which is not logged as the store being down (R48, R51)."""
    if isinstance(exc, (OSError, InvalidInput, _Conflict, _Backlogged)):
        return True
    return any(
        cls.__name__ in _SQLALCHEMY_OUTAGES and cls.__module__ == "sqlalchemy.exc" for cls in type(exc).__mro__
    )


def _current_or_none() -> Context | None:
    try:
        return current_context()
    except MissingContextError:
        return None


@dataclass(eq=False)
class _Queued:
    """A record waiting for a retry: its `AiUsage` fields, and the context that made it (held weakly), whose
    own memory of its totals (`Context.ai_totals`) the retry updates once it lands."""

    fields: dict[str, Any]
    owner: "weakref.ref[Context] | None" = None
    writing: "asyncio.Task[dict[tuple[int, str], int]] | None" = None
    """The record's first write, while it runs on past the caller's wait: the retry leaves the record to it."""
    dropped: bool = False
    """It left a full queue while `writing` still ran: lost (and counted) only if that write fails."""
    failures: int = 0
    """Writes of it that have failed so far (a record queued behind slow writes has none yet)."""
    retrying: bool = False
    """The retry's write has it: `close` leaves it to that write while it runs."""
    landing: int | None = None
    """While a write of it commits: the month's total that commit makes. Until the commit ends, a check that
    read at least that total sees the record there, and so does not count it again (`_queued_micros`)."""

    def bucket(self) -> tuple[int, str] | None:
        """The (organization key, month) total it adds to, or None when it adds nothing (no price)."""
        if not self.fields["cost_micros"]:
            return None
        return total_key(self.fields["organization_id"]), self.fields["month"]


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
    rolled-back action's calls still count, and in the same transaction its cost added to the month's running
    total (`AiTotal`: see there for how an increment stays atomic); the limit is the organization's `AiLimit`,
    else `AI_USAGE_LIMIT`.

    `check` reads the limit first, in one query (the organization's `AiLimit` row: one may exist whatever
    `AI_USAGE_LIMIT` says), and reads the month's total (a key lookup) only when there is a limit, so an
    unlimited call costs that one lookup. It reads in the caller's own transaction when the caller already holds a connection (R36), else in a
    short context of its own. Read in the caller's transaction on MySQL or MariaDB, the total is the caller's
    snapshot, older than its own calls; so the store remembers the last total it committed per organization
    and month for `WRITTEN_TOTAL_TTL` seconds (R40), the context keeps the totals its own calls committed for
    as long as it lives (R43), and `check` and `total` answer the largest of the three, plus what this process
    still has queued for that organization and month (R44). A database it cannot reach fails the check closed
    (`AiUnavailable`).

    A caller waits `RECORD_TIMEOUT` seconds for its record (a wait for a pooled connection included). One that
    fails, or is still being written then, is kept in a queue in memory (at most `RETRY_QUEUE_SIZE`, the oldest
    dropped past it), so the answer is kept, the caller waits no longer, and a brief outage or a starved pool
    loses no usage (R37). No write is cancelled for being slow: one still running when its caller stops waiting
    carries on, and its record leaves the queue when it lands; if it fails, a background retry with backoff
    writes it. At most `WRITES_MAX` first writes run at once: past them a new record waits its turn within its
    caller's wait, then, if the database is that slow, starts no write and waits in the queue for the retry, so
    a slow database cannot take the pool from the app's own requests. A
    retry is bounded by the database's own timeouts (pool, lock, busy), not cancelled either. A check counts
    each record of this process from its start until its commit makes it visible, once (`_unwritten`). The
    row and its total are retried together. Each record carries a
    `record_id` made before its first write, and a retry skips the records already written, so a write whose
    commit landed though the caller saw it fail (a timeout) counts once; it still reads and remembers their
    months' totals, as a fresh write would (R50). `close` (at shutdown) makes one last
    attempt, within `SHUTDOWN_DRAIN_TIMEOUT` seconds: it lets the retry's write and the first writes still
    running finish, then writes the queue a record at a time (one that fails loses only itself, and one queued
    meanwhile is written too), and logs every record it could not write: only there, past that bound, is a
    write still running cancelled.

    On SQLite (`single_writer`), a record made while the current context has written goes on that context's own
    session, in a savepoint (the row and its total land or fail together): a second connection could not write
    until the context's transaction ends. Its total is not remembered, as it is not committed yet. On SQLite, the usage of
    an action that rolls back (after writing) is rolled back with it, its cost on the month's total too. Only the current context is looked at: a
    call inside a `bast.context` nested in an action that wrote can still wait on the action's lock. A job's
    `chunks` loop commits each chunk on the job's session, so after a chunk commits its rows go there too."""

    def __init__(
        self, *, limit: Decimal | None, single_writer: bool = False, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._default = limit
        self._single_writer = single_writer
        self._clock = clock
        self._written: dict[tuple[int, str], tuple[int, float]] = {}
        """The last total this process committed per (organization key, month), and when (R40)."""
        self._outages = _Outages("database")
        self._pending: deque[_Queued] = deque()
        """The records waiting for a retry, oldest first."""
        self._unwritten: set[_Queued] = set()
        """Every record of this store not yet known to be in the totals: being written, queued, or dropped from
        the queue while its write still runs. A check counts each (R44) from the record's start until its
        commit ends (`_landed`), and while it commits only if the total read is below the one that commit makes
        (`_Queued.landing`): never twice, never missed (Vera M2, Quinn F2)."""
        self._draining = False
        """`close` is writing the queue: a record queued meanwhile is left to it, with no retry of its own."""
        self._dropped = 0
        """Records dropped from a full queue since the store started."""
        self._retrier: asyncio.Task[None] | None = None
        self._retry_writing = False
        """The retry is in a write (a transaction): `close` lets it finish rather than cancel it there (Cody L2)."""
        self._first_writes: set[asyncio.Task[dict[tuple[int, str], int]]] = set()
        """Records' first writes still running, waited for by their callers or not."""
        self._late: set[asyncio.Task[dict[tuple[int, str], int]]] = set()
        """Those whose callers stopped waiting (`RECORD_TIMEOUT`): some of `_first_writes`."""
        self._first_of: dict[asyncio.Task[dict[tuple[int, str], int]], _Queued] = {}
        """Each running first write's record."""
        self._deadline: float | None = None
        """While `close` runs: its bound (event-loop time). No write's statement waits on a lock past it."""
        self._turns: dict[_Queued, asyncio.AbstractEventLoop] = {}
        """Records waiting, at `WRITES_MAX`, for a write to end so theirs can start, and their loops: in neither
        the writes nor the queue, so `drained` and `close` wait for them too (Cody r2 L1)."""
        self._watchers: list[asyncio.Future[None]] = []
        """Waiting for the store to change (`_change`)."""

    async def changed(self) -> None:
        """Return once the store next changes: a write ends (landed or failed), a record is queued, or one
        waiting its turn stops waiting. For a caller (a test, say) waiting on a condition of the store without
        polling it."""
        await self._change()

    def _change(self) -> "asyncio.Future[None]":
        """A future of the running loop, done at the store's next change (`_notify`)."""
        watcher = asyncio.get_running_loop().create_future()
        self._watchers.append(watcher)
        return watcher

    def _notify(self) -> None:
        watchers, self._watchers = self._watchers, []
        for watcher in watchers:
            if not watcher.done() and not watcher.get_loop().is_closed():
                watcher.set_result(None)

    async def _until_changed(self, tasks: "set[asyncio.Task[Any]]") -> None:
        """Wait until one of `tasks` ends or the store changes, whichever is first: never for all of them, so
        one write that hangs holds up nothing but itself (Cody M1, Vera M1)."""
        change = self._change()
        try:
            await asyncio.wait({change, *tasks}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            change.cancel()

    def _ended(self, batch: list[_Queued], *, failed: bool) -> None:
        """A write of `batch` has ended: count a failure on each of its records, and wake `changed`."""
        if failed:
            for queued in batch:
                queued.failures += 1
        self._notify()

    async def record(self, row: UsageRow) -> None:
        fields: dict[str, Any] = asdict(row)
        cost = fields.pop("cost")
        fields.update(
            month=current_month(), cost_micros=None if cost is None else to_micros(cost), record_id=uuid.uuid4().hex
        )
        owner = _current_or_none()
        queued = _Queued(fields, None if owner is None else weakref.ref(owner))
        try:
            writer = _writing_context() if self._single_writer else None
            if writer is not None:
                # On the writing context's session, in its transaction, which holds SQLite's one write lock: no
                # other writer can increment the total meanwhile, so it cannot conflict. In a savepoint, so a
                # total that fails takes its row back with it (and the retry writes both). Not remembered: not
                # committed until the context is, and it can still roll back with it.
                async with _session_turn(writer), writer.session.begin_nested():
                    await _save_records([fields], landed_check=False)
                return
        except Exception as exc:  # the database's own errors are its driver's: Bast imports none of them here
            self._queue(queued, exc)
            return
        self._abandon_other_loops()
        self._unwritten.add(queued)  # counted from now on, until its commit makes it visible
        loop = asyncio.get_running_loop()
        timeout = _record_timeout()
        deadline = None if timeout is None else loop.time() + timeout
        if any(q.writing is None and not q.retrying and not q.failures for q in self._pending):
            # Records already wait for the retry, untried: the database is behind. This one joins them rather
            # than start a write of its own: one batch writes them far faster than single writes contending
            # for the same month's total row, which only lengthened the queue (Vera r3 M1).
            self._queue(queued, _Backlogged())
            return
        self._turns[queued] = loop
        try:
            while len(self._first_writes) >= WRITES_MAX:  # the bound (Vera H1, H2): a turn, within the caller's wait
                left = None if deadline is None else deadline - loop.time()
                if self._draining or (left is not None and left <= 0):
                    self._queue(queued, _Backlogged())  # the database is that slow (or shutting down): queued
                    return
                change = self._change()  # `close` begins, say
                try:
                    await asyncio.wait(
                        {change, *self._first_writes}, timeout=left, return_when=asyncio.FIRST_COMPLETED
                    )
                finally:
                    change.cancel()
        except asyncio.CancelledError:  # the caller is cancelled before its write began: the retry writes it
            self._queue(queued, _Backlogged())
            raise
        finally:
            self._turns.pop(queued, None)
            self._notify()
        # A task of its own, waited for but never cancelled by this wait (R46, 17tnw2btr75): see `RECORD_TIMEOUT`.
        write = asyncio.ensure_future(self._write([queued]))
        self._first_writes.add(write)
        self._first_of[write] = queued
        write.add_done_callback(self._first_writes.discard)
        write.add_done_callback(lambda task: self._first_of.pop(task, None))
        try:
            left = None if deadline is None else max(0.0, deadline - loop.time())
            done, _ = await asyncio.wait({write}, timeout=left)
        except asyncio.CancelledError:  # the caller is cancelled: its write still lands or is retried
            self._write_on(queued, write)
            raise
        if not done:
            self._write_on(queued, write)
            return
        try:
            write.result()  # landed: `_write` took it out of `_unwritten` as it committed
        except ConfigurationError:
            self._unwritten.discard(queued)
            raise  # a mistake in the app or in Bast, not an outage
        except Exception as exc:
            self._queue(queued, exc)

    def _write_on(self, queued: _Queued, write: "asyncio.Task[dict[tuple[int, str], int]]") -> None:
        """The caller stopped waiting for `write`, its record's first write: the record is queued, counted as
        such (R44), and left to `write` while it runs. Once it lands the record leaves the queue in its commit's
        step (`_landed`); if it fails, the retry writes it."""
        if write.done():  # it ended in the very step the caller's wait did (Cody L1)
            if write.cancelled():
                self._queue(queued, TimeoutError())
            elif (exc := write.exception()) is not None:
                self._queue(queued, exc)
            return  # else landed, and already out of the counts
        queued.writing = write
        self._late.add(write)
        self._queue(queued, TimeoutError())

        def finished(task: "asyncio.Task[dict[tuple[int, str], int]]") -> None:
            self._late.discard(task)
            queued.writing = None
            exc = None if task.cancelled() else task.exception()  # retrieved, so never reported as unhandled
            if not task.cancelled() and exc is None:
                return
            if queued.dropped:  # it left the full queue while this write ran, and the write failed: it is lost
                self._unwritten.discard(queued)
                self._dropped += 1
                self._outages.queued("a record", exc or TimeoutError(), dropped=1)
            elif task.cancelled():
                return  # `close`, past its bound, or the loop's end: the record stays queued, and counted
            else:
                logger.debug("AI usage record's late write failed (%s): the retry writes it", type(exc).__name__)

        write.add_done_callback(finished)

    @property
    def _waiting_turn(self) -> int:
        return len(self._turns)

    def _abandon_other_loops(self) -> None:
        """Forget the writes of event loops other than the running one (Cody M2): nothing here can wait on them,
        and a loop that has closed never finishes them. Their records go back to the ordinary path: the retry
        or `close` writes them (`record_id` keeps one that did land from counting twice)."""
        loop = asyncio.get_running_loop()
        for queued in [q for q, waiting_on in self._turns.items() if waiting_on is not loop]:
            del self._turns[queued]  # its loop ended while it waited its turn: queued for the retry (Cody r3 L1)
            self._pending.append(queued)
        for task in [t for t in self._first_writes | self._late if t.get_loop() is not loop]:
            self._first_writes.discard(task)
            self._late.discard(task)
            queued = self._first_of.pop(task, None)
            if queued is not None and queued.writing is None and queued in self._unwritten:
                self._pending.append(queued)  # its caller still waited for it, on that loop: queued for the retry
        for queued in list(self._unwritten):
            if queued.writing is not None and queued.writing.get_loop() is not loop:
                queued.writing = None
                if queued.dropped:  # out of the queue, and its write gone with its loop: lost
                    self._unwritten.discard(queued)
                    self._dropped += 1
        if self._retrier is not None and self._retrier.get_loop() is not loop:
            self._retrier = None

    async def _write(self, batch: list[_Queued], *, retrying: bool = False) -> dict[tuple[int, str], int]:
        """`batch` as `AiUsage` rows and their costs added to the months' totals, in one context and transaction
        of its own, and the totals it committed, by (organization key, month). A conflicting increment (another
        writer's landed first) rolls the whole transaction back and tries again, up to `TOTAL_ATTEMPTS` times.
        A retry (`retrying`, or a second attempt) first skips the records whose `record_id` is already written:
        a write that failed after its commit landed. While it commits, each record carries the total its commit
        makes (`_Queued.landing`); once committed, the records leave the counts (`_landed`).

        Every `InvalidInput` is taken for a conflict, as the model layer reports any integrity refusal so; a
        refusal that is not one (a NOT NULL a hand-edited migration added, say) costs `TOTAL_ATTEMPTS`
        transactions per write before the record is queued: a known cost of a broken schema (Cody S2)."""
        try:
            written = await self._write_once(batch, retrying=retrying)
        except BaseException:
            self._ended(batch, failed=True)
            raise
        self._ended(batch, failed=False)
        return written

    async def _write_once(self, batch: list[_Queued], *, retrying: bool) -> dict[tuple[int, str], int]:
        """`_write`'s transactions, until one commits or the conflicts run out."""
        fields = [queued.fields for queued in batch]
        from bast.hooks import get_hooks

        session = get_hooks().session
        for attempt in itertools.count(1):

            async def transaction(landed_check: bool = retrying or attempt > 1) -> dict[tuple[int, str], int]:
                async with _writing():
                    written = await _save_records(fields, landed_check=landed_check)
                    # The commit (the context's exit) makes these totals visible. Until it ends, the month's total
                    # is the old one or this one: this transaction holds the total's row, so no other increment
                    # can commit in between, and a check tells which it read by comparing (`_queued_micros`).
                    for queued in batch:
                        bucket = queued.bucket()
                        queued.landing = None if bucket is None else written.get(bucket)
                return written

            try:
                # Never cancelled inside the driver: a cancel (shutdown's, past its bound) stops it at a safe
                # point, its connection invalidated and its transaction rolled back (17tnw2btr75).
                written = await (
                    transaction() if session is None
                    else session.cancel_safely(transaction, deadline=self._deadline)
                )
                self._landed(batch, written)  # committed: the context closed without an error
                return written
            except (InvalidInput, _Conflict):  # a unique key refused a row: an increment that lost, or a landed record
                if attempt >= TOTAL_ATTEMPTS:
                    raise
            finally:
                for queued in batch:
                    queued.landing = None
        raise AssertionError("unreachable")  # pragma: no cover

    def _landed(self, batch: list[_Queued], written: dict[tuple[int, str], int]) -> None:
        """`batch` is committed: its totals remembered (R40) and on its contexts (R43), and its records out of
        the counts and the queue, in one step. A check whose read began before the commit and answers after it
        still sees them, in the remembered total."""
        self._remember(written)
        landed = {id(queued) for queued in batch}
        for queued in batch:
            self._unwritten.discard(queued)
        if any(id(queued) in landed for queued in self._pending):
            self._pending = deque(queued for queued in self._pending if id(queued) not in landed)
        _remember_on_owners(batch, written)

    def _queue(self, queued: _Queued, exc: BaseException) -> None:
        self._unwritten.add(queued)
        dropped = 0
        if len(self._pending) >= RETRY_QUEUE_SIZE:
            oldest = self._pending.popleft()
            if oldest.retrying or (oldest.writing is not None and not oldest.writing.done()):
                oldest.dropped = True  # a write of it still runs: still counted, lost only if that write fails
            else:
                self._unwritten.discard(oldest)
                self._dropped += 1
                dropped = 1
        self._pending.append(queued)
        self._notify()
        if _outage(exc):
            self._outages.queued("a record", exc, queued=1, dropped=dropped)
        else:
            logger.error(
                "AI usage record failed (%s), not an outage: it is queued for retry",
                type(exc).__name__,
                extra=logged(exc),
            )
        if self._draining:
            return  # `close` is writing the queue, this record too
        loop = asyncio.get_running_loop()
        if self._retrier is None or self._retrier.done() or self._retrier.get_loop() is not loop:
            # In a fresh contextvars context: the retry is nobody's action, and outlives the caller's.
            self._retrier = loop.create_task(self._retry(), context=contextvars.Context())

    async def _retry(self) -> None:
        """Write the queued records, a batch at a time, until none is left; wait longer after each failure. It
        stops between writes once `close` has begun (which writes the rest)."""
        wait = RETRY_FIRST_WAIT
        while self._pending and not self._draining:
            await asyncio.sleep(wait)
            if self._draining:
                return
            self._abandon_other_loops()
            batch = list(itertools.islice((q for q in self._pending if q.writing is None), RETRY_BATCH))
            if not batch:
                if running := {q.writing for q in self._pending if q.writing is not None}:
                    # Every queued record's first write still runs: the first to end, or a record queued, wakes it.
                    await self._until_changed(running)
                continue  # (or the queue emptied while the retry slept)
            self._retry_writing = True
            for queued in batch:
                queued.retrying = True
            try:
                # Not bounded here: a write cancelled inside the driver is torn down, not rolled back (see
                # `RECORD_TIMEOUT`). The database's own timeouts (pool, lock, busy) end one that cannot proceed.
                await self._write(batch, retrying=True)
            except BaseException as exc:
                self._lose_dropped(batch, exc)
                if not isinstance(exc, Exception):
                    raise
                if _outage(exc):
                    self._outages.queued("a retry", exc)
                else:
                    logger.error(
                        "AI usage retry failed (%s), not an outage: it is tried again",
                        type(exc).__name__,
                        extra=logged(exc),
                    )
                wait = min(max(wait, RETRY_FIRST_WAIT / 2) * 2, RETRY_MAX_WAIT)
                continue
            finally:
                self._retry_writing = False
                for queued in batch:
                    queued.retrying = False
            wait = 0.0  # it landed: the next batch at once (a backlog drains at the batches' own pace, Vera r3 M1)

    async def _drain(self, batch: list[_Queued], refused: set[int]) -> str:
        """`close`'s write of `batch`: at once, or, if that fails, a record at a time. The name of the last
        error, if any ("" if none)."""
        try:
            await self._write(batch, retrying=True)
            return ""
        except Exception as exc:
            if len(batch) == 1:
                refused.add(id(batch[0]))  # it stays unwritten: counted as lost
                return type(exc).__name__
        error = ""
        for queued in batch:
            if queued in self._unwritten:  # (a batch that failed after its commit landed)
                error = await self._drain([queued], refused) or error
        return error

    def _lose_dropped(self, batch: list[_Queued], exc: BaseException) -> None:
        """The retry's write of `batch` failed: those of its records that left the full queue meanwhile are
        lost now, and counted (they were dropped, but kept counted while their write ran)."""
        lost = [q for q in batch if q.dropped and q in self._unwritten]
        for queued in lost:
            self._unwritten.discard(queued)
        if lost:
            self._dropped += len(lost)
            self._outages.queued("a retry", exc if isinstance(exc, Exception) else TimeoutError(), dropped=len(lost))

    def _queued_micros(self, key: int, month: str, known: int) -> int:
        """The cost of this process's records for `key` and `month` that `known` (the total read, or remembered)
        does not hold yet (R44): being written, queued, or dropped from the queue while their write still runs.
        One whose commit is in progress is in `known` once `known` reaches the total that commit makes."""
        return sum(
            queued.fields["cost_micros"]
            for queued in self._unwritten
            if queued.bucket() == (key, month) and (queued.landing is None or queued.landing > known)
        )

    async def drained(self) -> None:
        """Return once no record is queued for retry or being written (tests, and operators who want the queue
        written)."""
        loop = asyncio.get_running_loop()
        while True:
            self._abandon_other_loops()
            if self._retrier is not None and not self._retrier.done():
                await asyncio.wait({self._retrier})
            elif writes := {task for task in self._first_writes if task.get_loop() is loop}:
                await asyncio.wait(writes)  # a record's first write, still running: it lands, or the retry has it
            elif self._waiting_turn:  # a record waiting its turn: it writes, or is queued
                await self.changed()
            elif self._pending and not self._draining:  # queued on a loop that has gone: retried on this one
                self._retrier = loop.create_task(self._retry(), context=contextvars.Context())
            else:
                return

    async def close(self) -> None:
        """At shutdown, within `SHUTDOWN_DRAIN_TIMEOUT` seconds plus `SHUTDOWN_CANCEL_GRACE` for the writes it
        cancels (6 s by default, Vera r5 L1): stop the retry (letting the write it is
        in finish, within `SHUTDOWN_RETRY_GRACE`), and write the queue alongside the writes still running, never
        waiting for all of them, so a write that hangs costs only its own record (Cody M1, Vera M1); once the
        rest is written, a record whose first write still runs is written again alongside it, as that write
        may never end (as 38bd2301's drain wrote every queued record). The queue goes a batch at a time; a batch
        that fails is written a record at a time, so a record the database refuses loses only itself. A record
        queued while the drain runs, or waiting its turn at `WRITES_MAX`, is written too. Past the bound, the
        writes still running are cancelled (the only place one is, with the retry past its grace) and given
        `SHUTDOWN_CANCEL_GRACE` seconds to end. Every record still unwritten then is logged as lost. A write
        begun here waits on a lock no longer than the time left before the bound (`cancel_safely`'s deadline), so
        a lock another connection never lets go cannot hold shutdown past it (Cody r4 M1)."""
        self._draining = True
        # Every write from here on gives up its lock wait by the bound, in the database itself (Cody r4 M1): a
        # cancel at the bound then never waits on a statement, and none is left running to take a lock later.
        self._deadline = asyncio.get_running_loop().time() + SHUTDOWN_DRAIN_TIMEOUT
        self._notify()  # records waiting their turn queue themselves for the drain
        stop_retry: asyncio.TimerHandle | None = None
        error = ""
        refused: set[int] = set()  # records the drain wrote alone and the database refused: not tried again
        doubled: set[int] = set()  # records the drain wrote alongside their first write, which still ran
        try:
            async with asyncio.timeout(SHUTDOWN_DRAIN_TIMEOUT):
                self._abandon_other_loops()
                retrier = self._retrier
                if retrier is not None and not retrier.done():
                    if not self._retry_writing:
                        retrier.cancel()  # asleep, or waiting on first writes: nothing of its own to cut off
                        await asyncio.gather(retrier, return_exceptions=True)
                    else:  # it finishes the write it is in, within its grace
                        stop_retry = asyncio.get_running_loop().call_later(SHUTDOWN_RETRY_GRACE, retrier.cancel)
                while True:
                    self._abandon_other_loops()
                    ready = [
                        q for q in self._pending if q.writing is None and not q.retrying and id(q) not in refused
                    ]
                    if ready:
                        error = await self._drain(ready[:RETRY_BATCH], refused) or error
                        continue
                    # Nothing else to write: the queued records whose first write still runs are written
                    # alongside it, as a hung write may never end (`record_id` keeps the one that lands second
                    # from counting twice).
                    alongside = [
                        q for q in self._pending
                        if q.writing is not None and not q.retrying and id(q) not in refused | doubled
                    ]
                    if alongside:
                        doubled.update(id(q) for q in alongside)
                        error = await self._drain(alongside[:RETRY_BATCH], refused) or error
                        continue
                    if not self._waiting_turn and all(id(q) in refused for q in self._unwritten):
                        break  # every record is written but those the database refused
                    busy: set[asyncio.Task[Any]] = set(self._first_writes)
                    if self._retrier is not None and not self._retrier.done():
                        busy.add(self._retrier)  # finishing the write it is in
                    if not busy and not self._waiting_turn:
                        break
                    await self._until_changed(busy)  # the first to end, or a record queued
        except TimeoutError:
            error = "TimeoutError"
        finally:
            # Past the bound, or with every record written: the writes still running are cancelled, and given
            # their grace to end. On a clean close those are only first writes whose records the drain wrote
            # alongside them, so they add nothing; the cancel is safe (`cancel_safely`: no statement is cut
            # off, the transaction is rolled back, the connection never reused), and waiting for them would
            # hold shutdown to the bound for nothing (Cody r3 L2, kept on purpose).
            stuck: set[asyncio.Task[Any]] = set(self._first_writes)
            if self._retrier is not None:
                stuck.add(self._retrier)
            stuck = {task for task in stuck if not task.done()}
            for task in stuck:
                task.cancel()
            if stuck:
                await asyncio.wait(stuck, timeout=SHUTDOWN_CANCEL_GRACE)
            if stop_retry is not None:
                stop_retry.cancel()
            self._draining = False
            self._deadline = None
            self._retrier = None
        lost = len(self._unwritten)
        self._unwritten.clear()
        self._pending.clear()
        if lost:
            logger.warning(
                "AI usage store (database): %d usage records could not be written before shutdown (%s) and are lost",
                lost, error,
            )
        if self._dropped:
            logger.warning(
                "AI usage store (database): %d usage records were dropped from a full retry queue since start-up",
                self._dropped,
            )

    async def check(self, organization_id: int | None, *, priced: bool = True) -> Decimal | None:
        total, limit = Decimal(0), None
        owner = _current_or_none()
        try:
            async with _check_reading():
                limit = await self._limit_for(organization_id)
                if limit and priced:
                    total = await self._total(organization_id, current_month(), owner)
        except ConfigurationError:
            raise
        except Exception as exc:
            if not _outage(exc):  # a fault (R48): an internal error, named by its type only
                logger.error(
                    "AI usage limit check failed (%s), not an outage: the call is refused",
                    type(exc).__name__,
                    extra=logged(exc, report=False),
                )
                raise caused_by(BastError(), exc) from None
            self._outages.refused(exc)
            raise AiUnavailable(retry_after=OUTAGE_RETRY_AFTER) from None
        if limit_reached(total, limit):
            raise AiLimitReached()
        return limit

    async def total(self, organization_id: int | None, month: str) -> Decimal:
        owner = _current_or_none()
        async with _reading():
            return await self._total(organization_id, month, owner)

    async def limit_for(self, organization_id: int | None) -> Decimal | None:
        async with _reading():
            return await self._limit_for(organization_id)

    async def _total(self, organization_id: int | None, month: str, owner: Context | None) -> Decimal:
        """The month's total: the largest of the row read, what this process last committed (while fresh, R40)
        and what `owner`'s own calls committed (R43), plus what this process has queued for it (R44)."""
        key = total_key(organization_id)
        total = await _current_total(key, month)
        read = 0 if total is None else total.total_micros
        own = 0 if owner is None or owner.ai_totals is None else owner.ai_totals.get((key, month), 0)
        known = max(read, self._remembered(key, month) or 0, own)
        return from_micros(known + self._queued_micros(key, month, known))

    def _remember(self, written: dict[tuple[int, str], int]) -> None:
        """Keep the totals a committed write left, for `WRITTEN_TOTAL_TTL` seconds (R40). A total only grows
        between repairs, so the newest is the largest; the expired entries go as new ones come."""
        now = self._clock()
        for bucket, micros in written.items():
            previous = self._written.get(bucket)
            if previous is None or previous[1] + WRITTEN_TOTAL_TTL <= now or previous[0] <= micros:
                self._written[bucket] = (micros, now)
        if len(self._written) > 1024:
            self._written = {b: e for b, e in self._written.items() if e[1] + WRITTEN_TOTAL_TTL > now}

    def _remembered(self, key: int, month: str) -> int | None:
        """The total this process last wrote for `key` and `month`, while it is fresh; else None."""
        entry = self._written.get((key, month))
        if entry is None or entry[1] + WRITTEN_TOTAL_TTL <= self._clock():
            return None
        return entry[0]

    def forget(self, month: str) -> None:
        """Drop the remembered totals of `month` (`reconcile_totals` has just rewritten them)."""
        self._written = {bucket: entry for bucket, entry in self._written.items() if bucket[1] != month}

    async def _limit_for(self, organization_id: int | None) -> Decimal | None:
        from bast.ai.models import AiLimit

        limit = await AiLimit.where(organization_id=total_key(organization_id)).first()
        if limit is None or limit.limit_micros is None:
            return self._default
        return from_micros(limit.limit_micros)


def total_key(organization_id: int | None) -> int:
    """The `bast_ai_totals` key of an organization: its id, or `NO_ORGANIZATION`."""
    return NO_ORGANIZATION if organization_id is None else organization_id


def _writing() -> Any:
    return open_context(
        actor=USAGE_ACTOR, org=None, via="internal", label="ai.usage", defer_events=True, read_only=False,
        audit_writes=False,
    )


def _remember_on_owners(written_records: list[_Queued], written: dict[tuple[int, str], int]) -> None:
    """Keep on each record's context, for its lifetime, the total its record's commit left (R43). Only the
    calling context: an action that opened it (a `bast.context` inside the action) does not get it (Cody S1,
    documented)."""
    for queued in written_records:
        owner = None if queued.owner is None else queued.owner()
        bucket = queued.bucket()
        if owner is None or bucket is None or bucket not in written:
            continue
        if owner.ai_totals is None:
            owner.ai_totals = {}
        owner.ai_totals[bucket] = max(owner.ai_totals.get(bucket, 0), written[bucket])


def _ignore_stale_deletes() -> None:
    """Install the filter that hides the stale delete's warning, unless it is installed already: checked before
    every delete, as a test framework's per-test filters drop it between tests. Only when missing, since
    `filterwarnings` clears every module's "shown once" registry each time it is called (Cody L2). Not
    `catch_warnings`: it saves and restores the process-wide list, so two increments at once would restore each
    other's filter away. `bast.models` offers no delete by key that returns a row count, which would avoid the
    warning altogether (R49). Only a filter as wide as the store's counts: any category, module and line."""
    for action, message, category, module, lineno in warnings.filters:
        if (action, category, module, lineno) == ("ignore", Warning, None, 0) and (
            message is not None and message.pattern == STALE_DELETE
        ):
            return
    warnings.filterwarnings("ignore", message=STALE_DELETE)


def _is_stale_delete(warning: Warning) -> bool:
    """Whether `warning` is the model layer's stale delete: SQLAlchemy's `SAWarning` (matched by name and module,
    as `bast.ai` imports no SQLAlchemy) with `STALE_DELETE`'s message."""
    kind = type(warning)
    return (
        kind.__name__ == "SAWarning"
        and kind.__module__ == "sqlalchemy.exc"
        and re.match(STALE_DELETE, str(warning)) is not None
    )


def _record_timeout() -> float | None:
    """`RECORD_TIMEOUT`, read when a record starts (tests set it, None to wait for every write)."""
    return RECORD_TIMEOUT


class _Backlogged(Exception):
    """`WRITES_MAX` first writes ran through a caller's whole `RECORD_TIMEOUT`: the database is slow, so its
    record is queued for the retry without a write of its own (logged as the store being unavailable)."""


class _Conflict(Exception):
    """An increment's delete found no row, under a warning filter that turns its warning into an error: another
    increment replaced the row, so it is a conflict, tried again as the insert's would be."""


async def _current_total(key: int, month: str) -> Any:
    """The month's `AiTotal` row of `key`, or None: a lookup on the table's unique key."""
    from bast.ai.models import AiTotal

    return await AiTotal.where(organization_id=key, month=month).first()


async def _set_total(key: int, month: str, current: Any, total_micros: int) -> None:
    """Replace `current` (the row read, or None) with one holding `total_micros`, under the same unique key.

    The delete first frees the key in this transaction. If another increment replaced `current` since it was
    read, the delete finds nothing, and the insert conflicts with the other's row (`InvalidInput`, after waiting
    for it to commit where it has not yet): the caller rolls back and tries again with the new total. A month
    with a row has one in every committed state, so however stale the read, the insert cannot slip in."""
    from bast.ai.models import AiTotal

    if current is not None:
        # The model layer warns about a delete that found no row: expected here, so that message is not shown
        # (`_ignore_stale_deletes`). Should it still arrive as an exception (an "error" filter put ahead of the
        # store's), it is the same conflict, and is tried again as one; any other warning raised as an error
        # is not a conflict, and ends the write as any other error would (R49).
        _ignore_stale_deletes()
        try:
            await current.delete()
        except Warning as warning:
            if not _is_stale_delete(warning):
                raise
            raise _Conflict() from None
    await AiTotal(organization_id=key, month=month, total_micros=total_micros).save()


async def _save_records(batch: list[dict[str, Any]], *, landed_check: bool) -> dict[tuple[int, str], int]:
    """In the current context's transaction: each record of `batch` as an `AiUsage` row, then each month's total
    increased by the costs it adds (one increment per organization and month, in key order, so two batches never
    wait on each other's rows in opposite orders). With `landed_check`, the records already written (by an
    earlier attempt whose commit landed) are skipped, and their months' totals are read in this transaction all
    the same (R50): what the skipped commit left is then remembered as a fresh write's total would be. Returns
    the totals written or so read, by (organization key, month)."""
    from bast.ai.models import AiUsage

    added: dict[tuple[int, str], int] = {}
    if landed_check:
        ids = [fields["record_id"] for fields in batch]
        landed = {row.record_id for row in await AiUsage.where(record_id__in=ids).get()}
        for fields in batch:
            if fields["record_id"] in landed and fields["cost_micros"]:
                added.setdefault((total_key(fields["organization_id"]), fields["month"]), 0)  # read, add nothing
        batch = [fields for fields in batch if fields["record_id"] not in landed]
    for fields in batch:
        await AiUsage(**fields).save()
        if fields["cost_micros"]:
            bucket = (total_key(fields["organization_id"]), fields["month"])
            added[bucket] = added.get(bucket, 0) + fields["cost_micros"]
    written: dict[tuple[int, str], int] = {}
    for (key, month), micros in sorted(added.items()):
        current = await _current_total(key, month)
        written[key, month] = micros + (0 if current is None else current.total_micros)
        if micros:
            await _set_total(key, month, current, written[key, month])
    return written


async def reconcile_totals(month: str) -> int:
    """Recompute every organization's running total for `month` (`"YYYY-MM"`) from its usage rows, and return how
    many totals it changed: the repair after usage rows were deleted (retention) or the totals were lost.

    Framework-internal, run from a script or a job with the `database` feature on. Each organization is redone
    in a transaction of its own: its total is read first, then its rows summed, then the total replaced as an
    increment replaces it, so a record that lands meanwhile conflicts with the repair (one of the two tries
    again) and is not lost.
    A total with no rows behind it becomes 0."""
    from bast.ai.models import AiTotal, AiUsage
    from bast.models.aggregate import Sum

    async with _reading():
        keys = {total_key(row["organization_id"]) for row in await AiUsage.where(month=month).aggregate(
            organization_id="organization_id", total=Sum("cost_micros")
        ).get()}
        keys |= {row.organization_id for row in await AiTotal.where(month=month).get()}
    changed = 0
    for key in sorted(keys):
        for attempt in itertools.count(1):
            try:
                async with _writing():
                    current = await _current_total(key, month)
                    rows = AiUsage.where(organization_id=None if key == NO_ORGANIZATION else key, month=month)
                    [summed] = await rows.aggregate(total=Sum("cost_micros")).get()
                    total = int(summed["total"] or 0)
                    if (0 if current is None else current.total_micros) != total:
                        await _set_total(key, month, current, total)
                        changed += 1
                break
            except (InvalidInput, _Conflict):
                if attempt >= TOTAL_ATTEMPTS:
                    raise
    from bast.hooks import get_hooks

    ai = get_hooks().ai
    if ai is not None and isinstance(ai.usage, DatabaseUsage):
        ai.usage.forget(month)  # a remembered total may be higher than the repaired one
    return changed


async def summary(store: UsageStore, month: str | None = None) -> UsageSummary:
    """The current context's organization's spending for `month` (default: this month) and its limit."""
    organization_id = current_context().organization_id
    month = month or current_month()
    limit = await store.limit_for(organization_id)
    return UsageSummary(month=month, total=await store.total(organization_id, month), limit=limit or None)
