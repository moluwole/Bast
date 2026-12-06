"""Short-lived reuse of report results (`Report.cache_ttl`): one in-process store, reached through `remember`.

Only a report's own `handle` asks it, and the pipeline calls `handle` after it has loaded the record
parameters in the caller's organization and checked the policy: a cached result is never a way past
either. The key holds the report, the organization, the caller (actor type, id and roles) and the
validated inputs, so one organization or caller never receives another's rows.

The store is per process: each worker keeps its own. Bast's hooks are process-wide, so one app per
process is the supported setup, and the store follows the same rule: apps that coexist in one process
(tests) share it, though an app installing the `reports` feature empties it. Nothing is invalidated on
writes, so a result may be up to `cache_ttl` seconds stale. That is the trade a report opts into; short
TTLs keep it small.

Memory is bounded in cells, not only in entries: a result counts rows x columns (a series counts labels
x series, plus the labels), the store holds at most `MAX_STORED_CELLS` cells in all and `MAX_ENTRIES`
results, and a result over `MAX_ENTRY_CELLS` cells is returned but never stored (one large export must
not push out every small dashboard). Past either bound, the least recently used results go. Expired
results are dropped whenever one is stored.

What a cell costs depends on its value: measured, a cell of a short text or a number takes about 110 to
130 bytes in a rows result (the row's dict, the key slot and the value) and about 35 in a series. So a
full store of short values is in the region of 130 MB; long text values cost more per cell, and nothing
here measures bytes.
"""

import asyncio
import hashlib
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Final

import orjson

from bast._context import Context
from bast.reports.shape import ReportData
from bast.serialization import to_jsonable

MAX_ENTRIES: Final = 1024
"""The most results kept; past it, the least recently used goes."""

MAX_STORED_CELLS: Final = 1_000_000
"""The most cells kept across every result (see `cells_in`; about 130 MB when full of short text and
numbers); past it, the least recently used results go."""

MAX_ENTRY_CELLS: Final = 80_000
"""A result with more cells than this (a 20,000-row, 4-column one, say) is returned to its caller but not
stored; it is under a tenth of the store, so one result can never push out most of the others."""

_store: OrderedDict[str, tuple[float, ReportData, int]] = OrderedDict()
"""key -> (monotonic time it expires, the result, its cells), least recently used first."""

_cells = 0
"""The cells held in `_store`, kept in step with it by `_put` and `_drop`."""

_inflight: dict[str, asyncio.Future[ReportData | None]] = {}
"""key -> the result being computed for it now; None in it means the computation failed."""


def _now() -> float:
    # Its own function so a test can move the cache's clock without moving the event loop's.
    return time.monotonic()


def cells_in(data: ReportData) -> int:
    """How many cells `data` counts as against the budget: rows x columns (at least one column), or for a
    series labels x series plus the labels themselves."""
    if data.rows is not None:
        return len(data.rows) * max(1, len(data.columns))
    labels = len(data.labels or ())
    return labels * (len(data.series or ()) + 1)


def stored_cells() -> int:
    """The cells the store holds now."""
    return _cells


def cache_key(report: str, ctx: Context, inputs: Mapping[str, Any]) -> str:
    """The SHA-256 (hex) of the canonical JSON of the report name, `ctx`'s organization and caller
    (actor type, id, sorted roles) and `inputs` (JSON values; keys sorted, so their order does not count)."""
    actor = ctx.actor
    parts = [report, ctx.organization_id, actor.type, actor.id, sorted(actor.roles), to_jsonable(dict(inputs))]
    return hashlib.sha256(orjson.dumps(parts, option=orjson.OPT_SORT_KEYS)).hexdigest()


async def remember(key: str, ttl: int, compute: Callable[[], Awaitable[ReportData]]) -> ReportData:
    """The result stored under `key` if it is under `ttl` seconds old; else `await compute()`, stored
    for `ttl` seconds (unless it is over `MAX_ENTRY_CELLS` cells) and returned. An error from `compute`
    is raised and nothing is stored.

    This is the one seam between reports and their store. When the `cache` feature (ClickUp
    17tnw2bq5e4) lands, this function switches onto it (a shared store when the feature is on, this
    in-process one as the fallback) and nothing else in reports changes.

    Single flight: while one call computes a key, others that miss it wait for that result rather than
    run the same query again. If that computation fails or is cancelled, its error is neither shared
    (one caller's failure, a timeout say, is not another's) nor stored: the waiters look again, the
    first to wake computes in its place and the rest wait on that one. A computation started in another
    event loop is not waited on (it cannot be from this one).

    The stored object itself is returned, not a copy, so callers must not change it: the doors only
    serialize it, and `Report.run` hands its caller a deep copy.
    """
    loop = asyncio.get_running_loop()
    while True:
        data = _fresh(key)
        if data is not None:
            return data
        pending = _inflight.get(key)
        if pending is None or pending.get_loop() is not loop:
            break
        # Shielded: a waiter cancelled here must not cancel the leader's future under the others.
        shared = await asyncio.shield(pending)
        if shared is not None:
            return shared
        # The leader failed or was cancelled: look again, and lead if no one has taken over yet.
    future: asyncio.Future[ReportData | None] = loop.create_future()
    _inflight[key] = future
    try:
        data = await compute()
        _store_result(key, ttl, data)
    except BaseException:  # an error or a cancellation: signal the waiters to look again, never share it
        future.set_result(None)
        raise
    else:
        future.set_result(data)
    finally:
        if _inflight.get(key) is future:
            del _inflight[key]
    return data


def _fresh(key: str) -> ReportData | None:
    """The result stored under `key` if it has not expired (now the most recently used), else None."""
    entry = _store.get(key)
    if entry is None:
        return None
    expires, data, _ = entry
    if _now() < expires:
        _store.move_to_end(key)
        return data
    _drop(key)
    return None


def _store_result(key: str, ttl: int, data: ReportData) -> None:
    """Keep `data` under `key` for `ttl` seconds, unless it is too large to keep, then shrink the store
    back within its bounds."""
    now = _now()
    # TTLs differ per report, so the expired entries are anywhere in the order: scan them all
    # (at most MAX_ENTRIES, and only when a result is stored).
    for stale in [k for k, (expires, _, _) in _store.items() if expires <= now]:
        _drop(stale)
    cells = cells_in(data)
    if cells > MAX_ENTRY_CELLS:
        return
    _drop(key)  # a waiter storing after its leader failed may find an entry there already
    _put(key, (now + ttl, data, cells))
    while len(_store) > MAX_ENTRIES or _cells > MAX_STORED_CELLS:
        _drop(next(iter(_store)))


def _put(key: str, entry: tuple[float, ReportData, int]) -> None:
    global _cells
    _store[key] = entry
    _cells += entry[2]


def _drop(key: str) -> None:
    global _cells
    entry = _store.pop(key, None)
    if entry is not None:
        _cells -= entry[2]


def clear() -> None:
    """Forget every stored result and every computation in flight (an app installing its modules starts
    with none; a computation still running finishes for its own callers, but no new caller waits on it)."""
    global _cells
    _store.clear()
    _inflight.clear()
    _cells = 0
