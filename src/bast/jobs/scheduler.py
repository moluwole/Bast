"""The scheduler: queues the fires of the `config/schedule.py` entries, at most once each, even with
several schedulers running (`panther scheduler`).

Each fire has a claim in the queue's store, named by the entry and the fire's UTC minute (and the
organization, for an entry run per organization). The scheduler that wins the claim queues the job;
the others skip it. A fire is therefore queued at most once, not exactly once: a scheduler that dies
between claiming and queuing loses that fire. A failed queue releases its claim and the next pass of
`serve` tries that fire again; a queue that failed after the job was in fact written (a timeout) is
not queued twice, because a fire's job id is derived from its claim key (`job_id_for`) and the
queue refuses an id it already holds (only without an APP_KEY of at least 32 bytes, where ids are
random, could it be).
Fires missed while no scheduler ran are not backfilled; a running scheduler catches up on at most `MAX_CATCH_UP_MINUTES`
minutes it slept through, and logs how many older fires it dropped.

Within a pass the entries run concurrently, each on its own time budget (`PASS_BUDGET`), so a slow
or failing entry neither delays nor stops the others: an entry that fails is logged and skipped
for the pass, and an entry out of time leaves the rest of its fires to the next pass. An entry run
per organization reads the organization ids a page at a time, each read bounded by the time left in
its budget (a read that hangs skips the entry for the pass), and queues `FANOUT_CONCURRENCY` fires
at once.
"""

import asyncio
import base64
import hashlib
import hmac
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

from bast._context import context, current_context, system
from bast.actors import ref_of
from bast.errors import logged
from bast.jobs.cron import fires_between
from bast.jobs.job import new_job_id, queue_as
from bast.jobs.runtime import runtime
from bast.jobs.schedule import Schedule
from bast.keys import derived_key

logger = logging.getLogger("bast.jobs")

MAX_CATCH_UP_MINUTES: Final = 60
"""The most minutes of missed fires a pass queues; older ones are dropped (and logged)."""

CLAIM_TTL: Final = 10_800
"""How long a fire's claim lasts (seconds): the catch-up window (an hour) plus two hours for the
schedulers' clocks to disagree. Schedulers whose clocks are more than two hours apart could queue a
fire twice."""

FANOUT_CONCURRENCY: Final = 32
"""How many fires of an entry run per organization are claimed and queued at once."""

ORGANIZATION_PAGE: Final = 1_000
"""How many organization ids an entry run per organization reads at a time."""

PASS_BUDGET: Final = 50.0
"""Seconds each entry may spend in one pass of `serve`; fires it has not reached by then are left
to the next pass (a minute later)."""

READ_CLEANUP_GRACE: Final = 0.5
"""Seconds a timed-out organization read is given to clean up before the pass goes on without it."""

_DROPPED_COUNT_WINDOW: Final = timedelta(days=1)
"""How far back dropped fires are counted for the log (beyond it: "at least")."""

_JOB_ID_LABEL: Final = b"bast.schedule"

type Report = Callable[[str, str, bool], None]
"""Told the entry name and job id of each job as it is queued, and whether it was queued now
(False: an earlier attempt had queued it, and the queue refused the same id again)."""


@dataclass(frozen=True)
class _Window:
    """Where an entry's next pass starts (`since`, exclusive), and what earlier passes did before
    it: they tried every fire up to `tried`, and left `unqueued` unqueued. So a fire dropped by the
    catch-up limit is counted only if it was never queued."""

    since: float
    tried: float
    unqueued: frozenset[datetime] = frozenset()

    @classmethod
    def fresh(cls, since: float) -> "_Window":
        return cls(since, since)


class _Pass:
    """What one pass shares between its entries: where to report, when it is out of time, and
    each entry's fires left for the next pass."""

    def __init__(self, report: Report, budget: float | None) -> None:
        self.report = report
        self.deadline = None if budget is None else time.monotonic() + budget
        self.left: dict[str, set[datetime]] = {}

    def out_of_time(self) -> bool:
        return self.deadline is not None and time.monotonic() >= self.deadline

    def time_left(self) -> float | None:
        """Seconds left in the budget (None: no budget)."""
        return None if self.deadline is None else max(0.0, self.deadline - time.monotonic())

    def unfinished(self, entry: Schedule, *fires: datetime) -> None:
        self.left.setdefault(entry.name, set()).update(fires)

    def window(self, entry: Schedule, until: float) -> _Window:
        """Where the entry's next pass starts: `until`, or just before its earliest fire left
        unqueued (the window's start is exclusive: a second before the fire takes the fire in)."""
        left = self.left.get(entry.name)
        if not left:
            return _Window.fresh(until)
        return _Window(min(left).timestamp() - 1, until, frozenset(left))


def job_id_for(key: str) -> str:
    """The job id of the fire claimed as `key`: the same every time it is queued, so a fire queued
    again (its queue timed out after the job was written) is not queued twice. HMAC-SHA256 of the
    key, with a key derived from APP_KEY ("bast.schedule"), URL-safe and as long as a random id;
    random without an APP_KEY of at least 32 bytes."""
    secret = derived_key(_JOB_ID_LABEL)
    if secret is None:
        return new_job_id()
    digest = hmac.new(secret, key.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode()[: len(new_job_id())]


def _ignore(message: str) -> None:
    return None


async def _organization_page(entry: Schedule, after: int) -> list[int]:
    """The ids of up to `ORGANIZATION_PAGE` live organizations with ids above `after`, in order: a soft-deleted
    organization gets no per-organization fire (restored, it gets the fires from then on)."""
    # Imported here: an app without a database (and SQLAlchemy) can still run the scheduler.
    from sqlalchemy import false, select

    from bast.organizations.models import Organization

    table = Organization.__table__
    async with context(actor=system(entry.actor_name), org=None, label="scheduler"):
        live = (table.c.id > after, table.c.is_deleted == false())
        statement = select(table.c.id).where(*live).order_by(table.c.id).limit(ORGANIZATION_PAGE)
        result = await current_context().session.execute(statement)
        return [int(organization) for organization in result.scalars()]


async def missing_organizations(entries: Sequence[Schedule]) -> list[tuple[Schedule, int]]:
    """The entries whose fixed `organization` does not exist, with that id (one ids-only query;
    none when no entry names an organization)."""
    wanted = {entry.organization for entry in entries if entry.organization is not None}
    if not wanted:
        return []
    from sqlalchemy import select

    from bast.organizations.models import Organization

    table = Organization.__table__
    async with context(actor=system("scheduler"), org=None, label="scheduler"):
        result = await current_context().session.execute(select(table.c.id).where(table.c.id.in_(sorted(wanted))))
        found = {int(organization) for organization in result.scalars()}
    return [
        (entry, entry.organization)
        for entry in entries
        if entry.organization is not None and entry.organization not in found
    ]


async def _fire(entry: Schedule, fire: datetime, organization: int | None, run: _Pass) -> None:
    """Claim and queue one fire; a failed queue releases the claim and leaves the fire to the next pass."""
    jobs = runtime()
    key = f"schedule:{entry.name}@{fire:%Y-%m-%dT%H:%MZ}"
    if organization is not None and entry.per_organization:
        key += f"#{organization}"
    if not await jobs.driver.claim(key, ttl=CLAIM_TTL):
        return
    try:
        queued = await queue_as(
            entry.job, entry.inputs, ref_of(system(entry.actor_name), organization), job_id=job_id_for(key)
        )
    except Exception as exc:
        # Never the inputs or str(exc): it can hold the queue's URL.
        logger.error("schedule entry %r: a fire was not queued (%s)", entry.name, type(exc).__name__, extra=logged(exc))
        run.unfinished(entry, fire)
        try:
            await jobs.driver.release(key)
        except Exception as release_exc:
            logger.error(
                "schedule entry %r: its claim was not released (%s)", entry.name, type(release_exc).__name__,
                extra=logged(release_exc),
            )
        return
    if not queued.queued:
        logger.info("schedule entry %r: already queued as job %s", entry.name, queued.job_id)
    run.report(entry.name, queued.job_id, queued.queued)


async def _read_page(entry: Schedule, after: int, run: _Pass) -> list[int]:
    """A page of organization ids, within the time left in the pass: a read that hangs raises
    TimeoutError (the entry is skipped for the pass, and its fires are tried again by the next).

    The timed-out read is cancelled but not waited for beyond `READ_CLEANUP_GRACE`: its cleanup
    (rolling back and closing its session) may need the same hung database, and finishes, or
    fails, in the background."""
    read = asyncio.ensure_future(_organization_page(entry, after))
    try:
        done, _ = await asyncio.wait({read}, timeout=run.time_left())
    except asyncio.CancelledError:
        read.cancel()  # the pass itself was cancelled: never leave the read running behind it
        raise
    if read in done:
        return read.result()
    read.cancel()
    # Held before the grace, not after it: a pass cancelled during the grace (shutdown) must not drop
    # the only strong reference to a read that is still cleaning up. `_forget` lets go once it ends.
    _abandoned.add(read)
    read.add_done_callback(_forget)
    await asyncio.wait({read}, timeout=READ_CLEANUP_GRACE)
    raise TimeoutError


_abandoned: set[asyncio.Future[list[int]]] = set()
"""Timed-out reads still cleaning up (held so they are not garbage-collected mid-cleanup)."""


def _forget(read: asyncio.Future[list[int]]) -> None:
    _abandoned.discard(read)
    if not read.cancelled():
        read.exception()  # retrieved: its failure was already logged as the entry's TimeoutError


async def _fan_out(entry: Schedule, fires: list[datetime], run: _Pass) -> None:
    """Every fire in every organization, a page of ids at a time, `FANOUT_CONCURRENCY` at once."""
    after: int | None = 0
    reached = 0

    def out_of_time() -> bool:
        if not run.out_of_time():
            return False
        logger.warning(
            "schedule entry %r: out of time this pass after %d runs; the next pass continues", entry.name, reached
        )
        run.unfinished(entry, *fires)  # none is queued in every organization yet
        return True

    while after is not None:
        if out_of_time():  # never start a read with no time left: it could only time out
            return
        ids = await _read_page(entry, after, run)
        if not ids:
            return
        after = ids[-1] if len(ids) == ORGANIZATION_PAGE else None  # a short page is the last
        for fire in fires:
            for start in range(0, len(ids), FANOUT_CONCURRENCY):
                if out_of_time():
                    return
                batch = ids[start : start + FANOUT_CONCURRENCY]
                results = await asyncio.gather(
                    *(_fire(entry, fire, organization, run) for organization in batch), return_exceptions=True
                )
                for result in results:
                    if isinstance(result, BaseException):
                        raise result
                reached += len(batch)


async def _run_entry(entry: Schedule, window: _Window, start: datetime, end: datetime, run: _Pass) -> None:
    """Queue the entry's fires in `(start, end]`; `window` is where the pass was asked to start
    (fires before `start` are dropped). A failure skips this entry for the pass, never the others."""
    fires: list[datetime] = []
    done: set[datetime] = set()
    try:
        if datetime.fromtimestamp(window.since, UTC) < start:
            _log_dropped(entry, window, start)
        fires = fires_between(entry.parsed, entry.zone, start, end)
        if not fires:
            return
        if entry.per_organization:
            await _fan_out(entry, fires, run)
            return
        for index, fire in enumerate(fires):
            if run.out_of_time():
                logger.warning("schedule entry %r: out of time this pass; the next pass continues", entry.name)
                run.unfinished(entry, *fires[index:])
                return
            await _fire(entry, fire, entry.organization, run)
            done.add(fire)
    except Exception as exc:
        # The class only: the message can hold a database or queue URL.
        logger.error("schedule entry %r: skipped this pass (%s)", entry.name, type(exc).__name__, extra=logged(exc))
        run.unfinished(entry, *(fire for fire in fires if fire not in done))


def _log_dropped(entry: Schedule, window: _Window, start: datetime) -> None:
    """Log how many fires before `start` were never queued: those an earlier pass left unqueued,
    and those no pass tried."""
    since = datetime.fromtimestamp(window.since, UTC)
    counted_from = max(since, start - _DROPPED_COUNT_WINDOW)
    dropped = sum(
        1
        for fire in fires_between(entry.parsed, entry.zone, counted_from, start)
        if fire in window.unqueued or fire.timestamp() > window.tried
    )
    if dropped:
        logger.warning(
            "schedule entry %r: %s%d fires older than the %d-minute catch-up were dropped",
            entry.name,
            "at least " if counted_from > since else "",
            dropped,
            MAX_CATCH_UP_MINUTES,
        )


async def _due(
    entries: Sequence[Schedule],
    windows: Mapping[str, _Window],
    until: float,
    report: Report,
    budget: float | None = None,
) -> dict[str, _Window]:
    """Queue the fires of each entry in `(windows[name].since, until]` (held to the catch-up
    limit), the entries concurrently, each on `budget` seconds; each entry's next window: from
    `until`, or from just before its earliest fire left unqueued (failed, skipped or out of time)."""
    end = datetime.fromtimestamp(until, UTC)
    cut = until - MAX_CATCH_UP_MINUTES * 60
    run = _Pass(report, budget)
    await asyncio.gather(
        *(
            _run_entry(
                entry,
                windows[entry.name],
                datetime.fromtimestamp(max(windows[entry.name].since, cut), UTC),
                end,
                run,
            )
            for entry in entries
        )
    )
    return {entry.name: run.window(entry, until) for entry in entries}


async def run_due(
    entries: Sequence[Schedule], *, since: float, until: float, budget: float | None = None
) -> list[str]:
    """Queue every fire of `entries` in `(since, until]` (epoch seconds) that no scheduler has
    queued yet; the ids of the jobs queued here (one found already queued, by an earlier attempt
    whose queue timed out, included). `since` is held to the catch-up limit; with `budget`, each
    entry stops starting new fires after that many seconds."""
    ids: list[str] = []
    windows = {entry.name: _Window.fresh(since) for entry in entries}
    await _due(entries, windows, until, lambda name, job_id, new: ids.append(job_id), budget)
    return ids


async def serve(*, stop: asyncio.Event, report: Callable[[str], None] = _ignore) -> None:
    """Run a pass once a minute on the runtime's clock until `stop` is set; each job is passed to
    `report` as it is queued. A fire left unqueued (a failed queue, a skipped entry, an entry out of
    time) is tried again by the next pass: that entry's window does not move past it (the claims
    keep the fires already queued from being queued again). A pass that fails is logged and tried
    again."""
    jobs = runtime()
    first = jobs.clock() // 60 * 60 - 60  # one minute back, so the current minute is evaluated
    last = {entry.name: _Window.fresh(first) for entry in jobs.schedule}

    def queued(name: str, job_id: str, new: bool) -> None:
        report(f"{'queued' if new else 'already queued'} {name} as job {job_id}")

    while not stop.is_set():
        now = jobs.clock()
        try:
            last = await _due(jobs.schedule, last, now, queued, PASS_BUDGET)
        except Exception as exc:
            logger.error("scheduler pass failed, retrying next minute (%s)", type(exc).__name__, extra=logged(exc))
        await _next_minute(jobs.clock, now // 60, stop)


async def _next_minute(clock: Callable[[], float], minute: float, stop: asyncio.Event) -> None:
    """Wait until `clock` is past `minute` (or `stop` is set): a timer that fires a little early
    never starts a second pass in the same minute."""
    while not stop.is_set() and clock() // 60 <= minute:
        try:
            await asyncio.wait_for(stop.wait(), timeout=max(0.01, 60 - clock() % 60))
        except TimeoutError:
            pass
