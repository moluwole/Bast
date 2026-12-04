"""The scheduler: queues every fire of every `config/schedule.py` entry exactly once, even with
several schedulers running (`panther scheduler`).

Each fire has a claim in the queue's store, named by the entry and the fire's UTC minute (and the
organization, for an entry run per organization). The scheduler that wins the claim queues the job;
the others skip it. A fire is therefore queued at most once, never twice: a scheduler that dies
between claiming and queuing loses that fire, and a failed queue releases its claim. Fires missed
while no scheduler ran are not backfilled; a running scheduler catches up on at most
`MAX_CATCH_UP_MINUTES` minutes it slept through.
"""

import asyncio
import logging
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Final

from bast._context import context, system
from bast.actors import ref_of
from bast.jobs.cron import fires_between
from bast.jobs.job import queue_as
from bast.jobs.runtime import runtime
from bast.jobs.schedule import Schedule

logger = logging.getLogger("bast.jobs")

MAX_CATCH_UP_MINUTES: Final = 60
"""The most minutes of missed fires a pass queues; older ones are dropped."""

CLAIM_TTL: Final = 172_800
"""How long a fire's claim lasts (seconds): far longer than the catch-up window."""


def _ignore(message: str) -> None:
    return None


async def _organization_ids(entry: Schedule) -> list[int]:
    from bast.organizations.models import Organization  # here: an app without a database has no SQLAlchemy

    async with context(actor=system(entry.actor_name), org=None, label="scheduler"):
        rows = await Organization.where().order_by("id").get()
        return [row.id for row in rows]


async def _fire(entry: Schedule, fire: datetime, organization: int | None, queued: list[tuple[str, str]]) -> None:
    jobs = runtime()
    key = f"schedule:{entry.name}@{fire:%Y-%m-%dT%H:%MZ}"
    if organization is not None and entry.per_organization:
        key += f"#{organization}"
    if not await jobs.driver.claim(key, ttl=CLAIM_TTL):
        return
    try:
        job_id = await queue_as(entry.job, entry.inputs, ref_of(system(entry.actor_name), organization))
    except Exception as exc:
        # Never the inputs or str(exc): it can hold the queue's URL.
        logger.error("schedule entry %r: a fire was not queued (%s)", entry.name, type(exc).__name__)
        try:
            await jobs.driver.release(key)
        except Exception as release_exc:
            logger.error(
                "schedule entry %r: its claim was not released (%s)", entry.name, type(release_exc).__name__
            )
        return
    queued.append((entry.name, job_id))


async def _due(entries: Sequence[Schedule], since: float, until: float) -> list[tuple[str, str]]:
    since = max(since, until - MAX_CATCH_UP_MINUTES * 60)
    start, end = datetime.fromtimestamp(since, UTC), datetime.fromtimestamp(until, UTC)
    queued: list[tuple[str, str]] = []
    for entry in entries:
        fires = fires_between(entry.parsed, entry.zone, start, end)
        if not fires:
            continue
        targets: list[int | None] = [entry.organization]
        if entry.per_organization:
            targets = list(await _organization_ids(entry))
        for fire in fires:
            for organization in targets:
                await _fire(entry, fire, organization, queued)
    return queued


async def run_due(entries: Sequence[Schedule], *, since: float, until: float) -> list[str]:
    """Queue every fire of `entries` in `(since, until]` (epoch seconds) that no scheduler has
    queued yet; the ids of the jobs queued here. `since` is held to the catch-up limit."""
    return [job_id for _, job_id in await _due(entries, since, until)]


async def serve(*, stop: asyncio.Event, report: Callable[[str], None] = _ignore) -> None:
    """Run `run_due` once a minute on the runtime's clock until `stop` is set; each job queued is
    passed to `report`. A pass that fails (the queue is down) is logged and tried again next minute."""
    jobs = runtime()
    last = jobs.clock() // 60 * 60 - 60  # one minute back, so the current minute is evaluated
    while not stop.is_set():
        now = jobs.clock()
        try:
            for name, job_id in await _due(jobs.schedule, last, now):
                report(f"queued {name} as job {job_id}")
            last = now
        except Exception as exc:
            logger.error("scheduler pass failed, retrying next minute (%s)", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=60 - jobs.clock() % 60)
        except TimeoutError:
            pass
