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

Memory is bounded by weight, not only in entries. A result weighs its cells (rows x columns; for a
series, labels x series), plus one per row (one per label for a series: a row's dict costs about as
much as a cell whatever its width), plus 4 per series (each is an object of its own), plus the total
length of its text and bytes values (and series keys and labels) in units of 128 (`weight_of`). The
store holds at most `MAX_STORED_WEIGHT` in all and `MAX_ENTRIES` results, and a result over
`MAX_ENTRY_WEIGHT` is returned but never stored (one large export must not push out every small
dashboard). Past either bound, the least recently used results go. Expired results are dropped whenever
one is stored.

A unit of weight is meant to be about 128 bytes. Measured with tracemalloc (20,000-row results; 1 to 12
columns; short text, integers, floats; and 1 KB text values), a unit of a rows result took 92 to 138
bytes (the most for one column of short text) and 125 to 130 with 1 KB text values; a series of short
values about 50, and of 1 KB text about 124; a series split into thousands of one-label series 123 to
128, with short or 1 KB split values. So a store full of the worst measured shape is in the region of
140 MB per process. Values are counted by `len()`, and text of characters outside Latin-1 costs Python 2
or 4 bytes a character: such text was measured at up to about 460 bytes a unit (over three times), so a
store full of it could take around 460 MB. That is a known limit of counting by length.
"""

import asyncio
import hashlib
import itertools
import json
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Any, Final

from bast._context import Context
from bast.reports.shape import ReportData
from bast.serialization import stored_jsonable

MAX_ENTRIES: Final = 1024
"""The most results kept; past it, the least recently used goes."""

MAX_STORED_WEIGHT: Final = 1_000_000
"""The most weight kept across every result (see `weight_of`; about 140 MB at the most measured per unit);
past it, the least recently used results go."""

MAX_ENTRY_WEIGHT: Final = 100_000
"""A result weighing more than this (a 20,000-row, 4-column result of numbers weighs 100,000) is returned to
its caller but not stored; it is a tenth of the store, so one result can never push out most of the others."""

_TEXT_UNIT: Final = 128
"""Bytes of text (by `len()`) that weigh as much as one cell."""

_SERIES_UNITS: Final = 4
"""What one series weighs besides its values and text: it is an object of its own (about 620 bytes
measured, with one label), so a split series of many short values is not weighed as a few cells."""

_store: OrderedDict[str, tuple[float, ReportData, int]] = OrderedDict()
"""key -> (monotonic time it expires, the result, its weight), least recently used first."""

_weight = 0
"""The weight held in `_store`, kept in step with it by `_put` and `_drop`."""

_inflight: dict[str, asyncio.Future[ReportData | None]] = {}
"""key -> the result being computed for it now; None in it means the computation failed."""


_MAX_WAITS: Final = 2
"""The most failed computations a caller waits on (the first, and one that took over) before it computes
for itself."""


def _now() -> float:
    # Its own function so a test can move the cache's clock without moving the event loop's.
    return time.monotonic()


def _shape_weight(data: ReportData) -> int:
    """The weight of `data` without its text: cells plus one per row (per label, for a series), plus
    `_SERIES_UNITS` per series."""
    if data.rows is not None:
        return len(data.rows) * (max(1, len(data.columns)) + 1)
    labels = len(data.labels or ())
    series = len(data.series or ())
    return labels * (series + 1) + series * _SERIES_UNITS


def _text_weight(data: ReportData) -> int:
    """The total `len()` of the text and bytes values in `data` (for a series, also each series' key and
    label; a label that is its key, as a split's is, is the same text and counted once), in units of
    `_TEXT_UNIT`."""
    if data.rows is not None:
        values: Iterable[object] = (value for row in data.rows for value in row.values())
    else:
        series = data.series or ()
        names = (name for s in series for name in ((s.key,) if s.label is s.key else (s.key, s.label)))
        values = itertools.chain(data.labels or (), names, *(s.data for s in series))
    return sum(len(value) for value in values if isinstance(value, str | bytes)) // _TEXT_UNIT


def weight_of(data: ReportData) -> int:
    """What `data` weighs against the budget: its cells (rows x columns, at least one column; for a series
    labels x series), plus one per row (per label for a series), plus 4 per series, plus the total length
    of its text and bytes values (and series keys and labels) // 128. One unit is about 128 bytes in memory
    (see the module's docstring)."""
    return _shape_weight(data) + _text_weight(data)


def stored_weight() -> int:
    """The weight the store holds now."""
    return _weight


def cache_key(report: str, ctx: Context, inputs: Mapping[str, Any]) -> str:
    """The SHA-256 (hex) of the canonical JSON of the report name, `ctx`'s organization and caller
    (actor type, id, sorted roles) and `inputs` (JSON values; keys sorted, so their order does not count).

    Written by the standard library's encoder, not `bast._json`, so every value has a spelling of its own:
    infinity and NaN, at any depth, are the bare `Infinity`, `-Infinity` and `NaN` (`bast._json` writes all
    three as null, so they would share None's key; and they are not the strings "Infinity" or "NaN"), an
    integer past 64 bits is its digits and a lone surrogate is kept as itself (`bast._json` refuses it). The inputs are a
    handful of values, so the slower encoder costs nothing that shows. A `Decimal` input is spelled by `str`
    (`stored_jsonable`), so a door's spelling of decimals never moves a key."""
    actor = ctx.actor
    parts = [report, ctx.organization_id, actor.type, actor.id, sorted(actor.roles), stored_jsonable(dict(inputs))]
    canonical = json.dumps(parts, sort_keys=True, ensure_ascii=False, allow_nan=True, separators=(",", ":"))
    # Not ensure_ascii: it would write a character outside the BMP and the surrogate pair that spells it the
    # same way. Written raw, surrogatepass keeps lone surrogates as bytes of their own.
    return hashlib.sha256(canonical.encode("utf-8", "surrogatepass")).hexdigest()


async def remember(key: str, ttl: int, compute: Callable[[], Awaitable[ReportData]]) -> ReportData:
    """The result stored under `key` if it is under `ttl` seconds old; else `await compute()`, stored
    for `ttl` seconds (unless it weighs over `MAX_ENTRY_WEIGHT`) and returned. An error from `compute`
    is raised and nothing is stored.

    This is the one seam between reports and their store. When the `cache` feature (ClickUp
    17tnw2bq5e4) lands, this function switches onto it (a shared store when the feature is on, this
    in-process one as the fallback) and nothing else in reports changes.

    Single flight: while one call computes a key, others that miss it wait for that result rather than
    run the same query again. If that computation fails or is cancelled, its error is neither shared
    (one caller's failure, a timeout say, is not another's) nor stored: the waiters look again, the
    first to wake computes in its place and the rest wait on that one. A caller waits on at most
    `_MAX_WAITS` computations: once two it waited on have failed, it computes for itself (leading the
    key if no one else is, else on its own), so with a query that keeps failing no caller waits through
    more than about two attempts before its own. Past that point the callers of such a key compute at the
    same time, as they would with no `cache_ttl`: the cache bounds each caller's wait at about three
    attempts, and adds no load beyond what an uncached report would. A computation started in another
    event loop is not waited on (it cannot be from this one).

    The stored object itself is returned, not a copy, so callers must not change it: the doors only
    serialize it, and `Report.run` hands its caller a deep copy.
    """
    loop = asyncio.get_running_loop()
    waited = 0
    while True:
        data = _fresh(key)
        if data is not None:
            return data
        pending = _inflight.get(key)
        if pending is None or pending.get_loop() is not loop:
            break
        if waited >= _MAX_WAITS:  # two computations failed under this caller: no queueing on a third
            # Deliberately not registered as the key's leader: another call leads it, and this one only
            # stops waiting. Its result is still stored, so a later caller may find it.
            data = await compute()
            _store_result(key, ttl, data)
            return data
        # Shielded: a waiter cancelled here must not cancel the leader's future under the others.
        shared = await asyncio.shield(pending)
        if shared is not None:
            return shared
        waited += 1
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
    weight = _shape_weight(data)
    if weight > MAX_ENTRY_WEIGHT:  # too large by its shape alone: its text need not be read
        return
    weight += _text_weight(data)  # read once, here, and kept with the entry
    if weight > MAX_ENTRY_WEIGHT:
        return
    _drop(key)  # a waiter storing after its leader failed may find an entry there already
    _put(key, (now + ttl, data, weight))
    while len(_store) > MAX_ENTRIES or _weight > MAX_STORED_WEIGHT:
        _drop(next(iter(_store)))


def _put(key: str, entry: tuple[float, ReportData, int]) -> None:
    global _weight
    _store[key] = entry
    _weight += entry[2]


def _drop(key: str) -> None:
    global _weight
    entry = _store.pop(key, None)
    if entry is not None:
        _weight -= entry[2]


def clear() -> None:
    """Forget every stored result and every computation in flight (an app installing its modules starts
    with none; a computation still running finishes for its own callers, but no new caller waits on it)."""
    global _weight
    _store.clear()
    _inflight.clear()
    _weight = 0
