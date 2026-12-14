"""`panther search:reindex [MODEL] [--organization ID]`: rebuild search entries from the records.

Needed after changing a model's `Meta.search`, and after writes Bast does not see (raw SQL, bulk statements). It
runs as `system("search:reindex")`, model by model (every searchable model when none is named), organization by
organization (every organization when none is named; a global model's records have none), reading the records
through each organization's own context. On the database backend it first removes the entries of records that no
longer exist. Then it rebuilds the records' entries 500 at a time: each record's own entry is replaced with one from
its current values, or removed when it has no searched text (or was deleted since). Each chunk can run again, so a
retried job resumes without losing what earlier attempts committed. An external backend has no list of what it
holds: an entry of a record deleted before the reindex (raw SQL) stays there, never a hit (every hit is re-loaded
through the scoped query). On the database backend a reindex of every organization then saves each model's
declaration fingerprint (`bast.search.state`), which quiets the startup warning.

With `jobs` (on a queue a worker can see) the command queues `ReindexSearch`, a chunked job (`ctx.chunks`: each
500 records commit together and count as progress); otherwise `reindex_inline` runs it in the command, committing
each 500 and printing progress. This module is imported only with `jobs` (the search module's `imports_with`), or by
the command."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from itertools import groupby
from typing import TYPE_CHECKING, Any, Final

from bast._context import Actor, Context, context, system
from bast.errors import InvalidInput
from bast.jobs.job import Job
from bast.policies import register_builtin
from bast.search.drivers import EntryKey
from bast.search.indexing import entry_values, external_entry, remove_orphans, replace_entries, scoped_ids, session_dialect
from bast.search.state import save_fingerprints, searchable_models

if TYPE_CHECKING:
    from bast.models.base import Model
    from bast.search.drivers import Entry

CHUNK: Final = 500
"""Records rebuilt (and committed) together."""
ACTOR: Final = "search:reindex"


class ReindexRefused(InvalidInput):
    """The reindex cannot run as asked (an unknown model, a global model in an organization)."""


def _system_only(actor: Actor, record: Any | None = None) -> bool:
    return actor.type == "system"


register_builtin("search.reindex", _system_only)
"""Only system work reindexes: the command queues the job as `system("search:reindex")`."""


@dataclass(frozen=True)
class Target:
    """One model's records in one organization (None: a global model's)."""

    model: "type[Model]"
    organization_id: int | None


@dataclass(frozen=True)
class Plan:
    models: "list[type[Model]]"
    """The models rebuilt."""
    rows: list[tuple[Target, int]]
    """Every record to rebuild, as (target, record id), target by target, in id order."""


def _features() -> frozenset[str]:
    from bast.hooks import get_hooks

    return get_hooks().features


def resolve_models(model: str | None, organization_id: int | None) -> "list[type[Model]]":
    """The searchable models a reindex of `model` (None: all) in `organization_id` rebuilds; `ReindexRefused` for
    a model that is not searchable, or a global model named with an organization."""
    features = _features()
    if organization_id is not None and "organizations" not in features:
        raise ReindexRefused("--organization needs the 'organizations' feature")
    models = searchable_models(features)
    if model is None:
        return [m for m in models if organization_id is None or m.__bast__.tenant]
    named = [m for m in models if m.__bast__.name == model]
    if not named:
        names = ", ".join(m.__bast__.name for m in models) or "none"
        raise ReindexRefused(f"{model} is not a searchable model; searchable models: {names}")
    if organization_id is not None and not named[0].__bast__.tenant:
        raise ReindexRefused(f"{model} is a global model: it has no organization")
    return named


async def _organizations(ctx: Context, organization_id: int | None) -> list[int]:
    if organization_id is not None:
        return [organization_id]
    if "organizations" not in _features():
        return []
    from bast.organizations.models import Organization

    return await scoped_ids(ctx, Organization)


async def plan_reindex(ctx: Context, model: str | None, organization_id: int | None) -> Plan:
    """What to rebuild; on the database backend, the entries of records that no longer exist are removed first
    (in `ctx`'s transaction)."""
    from bast.search import runtime

    models = resolve_models(model, organization_id)
    driver = runtime().driver
    organizations = await _organizations(ctx, organization_id) if any(m.__bast__.tenant for m in models) else []
    rows: list[tuple[Target, int]] = []
    for searched in models:
        for org in organizations if searched.__bast__.tenant else [None]:
            target = Target(searched, org)
            async with context(actor=ctx.actor, org=org, label="search.reindex.read") as reading:
                ids = await scoped_ids(reading, searched)
            if driver.kind == "in_database":
                await remove_orphans(ctx.session, searched, org)
            rows.extend((target, record_id) for record_id in ids)
    return Plan(models, rows)


async def rebuild(ctx: Context, batch: Sequence[tuple[Target, int]]) -> None:
    """Rebuild the entries of `batch`'s records: read in their organization, written in `ctx` (or to the external
    index)."""
    from bast.search import runtime

    driver = runtime().driver
    external = driver.kind == "external"
    dialect = "external" if external else session_dialect(ctx.session)
    for target, group in groupby(batch, key=lambda row: row[0]):
        ids = [record_id for _, record_id in group]
        info = target.model.__bast__
        spec = info.search
        assert spec is not None
        rows: list[dict[str, object]] = []
        indexed: list[Entry] = []
        async with context(actor=ctx.actor, org=target.organization_id, label="search.reindex.read"):
            for record in await target.model.where(id__in=ids).get():
                if external:
                    entry = external_entry(record, spec)
                    if entry is not None:
                        indexed.append(entry)
                elif (values := entry_values(record, spec, dialect)) is not None:
                    rows.append(values)
        if driver.kind == "external":
            # Idempotent, as a chunk is run again on a retry: each record's entry is replaced (`index`), and the
            # entry of one with no text now, or deleted since the plan, removed.
            await driver.index(indexed)
            kept = {entry.record_id for entry in indexed}
            await driver.remove([EntryKey(info.name, record_id) for record_id in ids if record_id not in kept])
        else:
            await replace_entries(ctx.session, info.name, ids, rows)


async def finish(ctx: Context, models: "Sequence[type[Model]]", organization_id: int | None) -> None:
    """Save the rebuilt models' fingerprints, once every organization's entries were rebuilt (`organization_id`
    None): a one-organization reindex leaves the others' entries, and so the startup warning, as they were. The
    database backend only: an external one keeps no `search_state`."""
    from bast.search import runtime

    if organization_id is None and runtime().driver.kind == "in_database":
        await save_fingerprints(ctx.session, models)


def _records(count: int) -> str:
    return f"{count} record" if count == 1 else f"{count} records"


async def reindex_inline(model: str | None, organization_id: int | None, *, echo: Callable[[str], None]) -> int:
    """Reindex in this process, committing every `CHUNK` records and reporting progress to `echo`; returns how
    many records were rebuilt. `ReindexRefused` as `resolve_models`."""
    actor = system(ACTOR)
    async with context(actor=actor, org=None, label="search.reindex") as ctx:
        plan = await plan_reindex(ctx, model, organization_id)
    for searched in plan.models:
        count = sum(1 for target, _ in plan.rows if target.model is searched)
        echo(f"{searched.__bast__.name}: {_records(count)}")
    total = len(plan.rows)
    for start in range(0, total, CHUNK):
        async with context(actor=actor, org=None, label="search.reindex") as ctx:
            await rebuild(ctx, plan.rows[start : start + CHUNK])
        echo(f"{min(start + CHUNK, total)}/{total}")
    async with context(actor=actor, org=None, label="search.reindex") as ctx:
        await finish(ctx, plan.models, organization_id)
    echo(f"Reindexed {_records(total)}")
    return total


class ReindexSearch(Job):
    """Rebuild the search entries of one model (or every searchable model), in one organization (or all of them)."""

    name = "search.reindex"
    policy = "search.reindex"
    queue = "search"
    requires = ("search",)

    async def handle(self, ctx: Context, model: str | None = None, organization_id: int | None = None) -> None:
        plan = await plan_reindex(ctx, model, organization_id)
        async for batch in ctx.chunks(plan.rows, size=CHUNK):
            await rebuild(ctx, batch)
        await finish(ctx, plan.models, organization_id)
