"""Short-lived reuse of report results (`Report.cache_ttl`): one in-process store, reached through `remember`.

Only a report's own `handle` asks it, and the pipeline calls `handle` after it has loaded the record
parameters in the caller's organization and checked the policy: a cached result is never a way past
either. The key holds the report, the organization, the caller (actor type, id and roles) and the
validated inputs, so one organization or caller never receives another's rows.

The store is per process: each worker keeps its own, and apps that coexist in one process (tests;
production runs one app per process) share it, though an app installing the `reports` feature empties it.
Nothing is invalidated on writes, so a result may be up to `cache_ttl` seconds stale. That is the trade a
report opts into; short TTLs keep it small.

Memory: at most `MAX_ENTRIES` results, each at most its report's `max_rows` rows (5000 by default), so the
worst case is `MAX_ENTRIES x max_rows` rows held at once. Expired results are dropped whenever one is stored.
"""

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

_store: OrderedDict[str, tuple[float, ReportData]] = OrderedDict()
"""key -> (monotonic time it expires, the result), least recently used first."""


def _now() -> float:
    # Its own function so a test can move the cache's clock without moving the event loop's.
    return time.monotonic()


def cache_key(report: str, ctx: Context, inputs: Mapping[str, Any]) -> str:
    """The SHA-256 (hex) of the canonical JSON of the report name, `ctx`'s organization and caller
    (actor type, id, sorted roles) and `inputs` (JSON values; keys sorted, so their order does not count)."""
    actor = ctx.actor
    parts = [report, ctx.organization_id, actor.type, actor.id, sorted(actor.roles), to_jsonable(dict(inputs))]
    return hashlib.sha256(orjson.dumps(parts, option=orjson.OPT_SORT_KEYS)).hexdigest()


async def remember(key: str, ttl: int, compute: Callable[[], Awaitable[ReportData]]) -> ReportData:
    """The result stored under `key` if it is under `ttl` seconds old; else `await compute()`, stored
    for `ttl` seconds and returned. An error from `compute` is raised and nothing is stored.

    This is the one seam between reports and their store. When the `cache` feature (ClickUp
    17tnw2bq5e4) lands, this function switches onto it (a shared store when the feature is on, this
    in-process one as the fallback) and nothing else in reports changes.

    `ReportData` is frozen, so the stored object itself is returned, not a copy; its rows are lists
    and dicts, which callers (the doors serialize it) must not change. There is no single flight:
    two calls that miss the same key at once both compute, and the later one is kept.
    """
    now = _now()
    entry = _store.get(key)
    if entry is not None:
        expires, data = entry
        if now < expires:
            _store.move_to_end(key)
            return data
        del _store[key]
    data = await compute()
    now = _now()
    # TTLs differ per report, so the expired entries are anywhere in the order: scan them all
    # (at most MAX_ENTRIES, and only when a result is stored).
    for stale in [k for k, (expires, _) in _store.items() if expires <= now]:
        del _store[stale]
    _store[key] = (now + ttl, data)
    _store.move_to_end(key)
    while len(_store) > MAX_ENTRIES:
        _store.popitem(last=False)
    return data


def clear() -> None:
    """Forget every stored result (an app installing its modules starts with none)."""
    _store.clear()
