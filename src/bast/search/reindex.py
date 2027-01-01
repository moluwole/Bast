"""`panther search:reindex [MODEL] [--organization ID]`: rebuild search entries from the records.

Needed after changing a model's `Meta.search`, and after writes Bast does not see (raw SQL, bulk statements). It
runs as `system("search:reindex")`, model by model (every searchable model when none is named), organization by
organization (every organization when none is named; a global model's records have none), reading the records
through each organization's own context. On the database backend it first removes the entries of records that no
longer exist. Then it rebuilds the entries 500 records at a time, up to each model's last record id when the
reindex was asked for (`id_bounds`): a keyset read of the next 500 ids past the last one rebuilt (in the one
organization, when one is named), so it costs what the records it rebuilds cost, whatever the ids between them.
Each record has its own entry replaced with one from its current values, or removed when it has no searched text.
Records created after the bounds were read are indexed as they are saved. Each chunk can run again, and a retried
job resumes after the last id an earlier attempt committed (`Keyset`, a `bast.jobs.chunks.Resumable`), so a
record deleted in between shifts nothing and nothing is skipped. An external backend has no list of what it
holds, so the reindex first clears each model's entries in the organizations it rebuilds (`clear_external`),
through a bound read with the id bounds (`read_bounds`): the larger of the model's last record id and the highest
id the index holds for it, read first, so a record saved between the two reads is rebuilt. The entry of a record
deleted behind Bast's back goes, even past the last record left or with none left, and one of a record saved
since stays (ids are never reused: SQLite tables are AUTOINCREMENT), but for one narrow race on the databases that
hand out ids at insert (`read_bounds`).
It clears inline before the first chunk, and in the job only on an attempt that starts from the beginning, never
on a retry that resumes after a committed chunk. Until each chunk is rebuilt its
records are not found there. On the database backend a reindex of every organization then saves each model's
declaration fingerprint (`bast.search.state`), which quiets the startup warning.

With `jobs` (on a queue a worker can see) the command queues `ReindexSearch` (`queue_reindex`: both bounds travel in
its inputs), a chunked job (`ctx.chunks`: each 500 records commit together and count as progress); otherwise
`reindex_inline` runs it in the command, committing each 500 and printing progress. This module is imported only
with `jobs` (the search module's `imports_with`), or by the command."""

from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from itertools import groupby
from typing import TYPE_CHECKING, Any, Final

from bast._context import Actor, Context, context, system
from bast.errors import InvalidInput
from bast.jobs.job import Job
from bast.policies import register_builtin
from bast.search.drivers import EntryKey
from bast.search.indexing import (
    count_ids,
    delete_entries,
    entry_values,
    external_entry,
    id_bounds as model_id_bounds,
    locked_records,
    next_ids,
    record_organizations,
    remove_orphans,
    replace_entries,
    scoped_ids,
    session_dialect,
)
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
    """One model's records: in one organization, or (None) in every organization (a tenant model) or none (a
    global model)."""

    model: "type[Model]"
    organization_id: int | None


type Bounds = dict[str, tuple[int, int]]
"""Each model's first and last record id (by model name) when the reindex was asked for: a model with no record
then has none."""
type Through = dict[str, int]
"""Each model's clear bound on an external backend: the entries of ids up to it are cleared (`clear_bounds`)."""


type Span = tuple[Target, int, int]
"""A target, and the first and last id it rebuilds."""


class Keyset:
    """The records to rebuild, as (target, id), target by target in id order: each target's live ids up to its
    last id in the bounds, read `CHUNK` at a time past the last one handed out (in the target's one organization,
    when it has one), in `ctx`'s transaction. A `bast.jobs.chunks.Resumable`: its checkpoint (`position`) is the
    place of the last id handed out among every id of the spans, which a record deleted in between cannot move,
    so a retry resumes right after the last id committed."""

    def __init__(self, ctx: Context, spans: Sequence[Span], total: int | None = None) -> None:
        self._ctx = ctx
        self._spans = list(spans)
        self._starts: list[int] = []
        start = 0
        for _, first, last in self._spans:
            self._starts.append(start)
            start += last - first + 1
        self.total = total
        """How many records there are to rebuild (the job's progress total)."""
        self.position = 0
        self.resumed_from: int | None = None
        """The checkpoint the last `resume` started from (0: the beginning)."""

    def __aiter__(self) -> AsyncIterator[tuple[Target, int]]:
        return self.resume(0)

    async def resume(self, checkpoint: int) -> AsyncIterator[tuple[Target, int]]:
        """The records after `checkpoint` (a `position`; 0: from the first)."""
        self.resumed_from = checkpoint
        self.position = checkpoint
        for (target, first, last), start in zip(self._spans, self._starts, strict=True):
            if checkpoint >= start + last - first + 1:
                continue  # every id of this span was handed out before
            after = first - 1 + max(checkpoint - start, 0)
            while True:
                ids = await next_ids(self._ctx.session, target.model, target.organization_id, after, last, CHUNK)
                for record_id in ids:
                    self.position = start + record_id - first + 1
                    yield target, record_id
                if len(ids) < CHUNK:
                    break
                after = ids[-1]


@dataclass(frozen=True)
class Plan:
    models: "list[type[Model]]"
    """The models rebuilt."""
    organizations: list[int]
    """The organizations a tenant model's records are rebuilt in (every one, or the one asked for)."""
    spans: list[Span]
    """What each target rebuilds."""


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


async def id_bounds(ctx: Context, models: "Sequence[type[Model]]") -> Bounds:
    """Each of `models`' first and last record id now, in every organization (read in `ctx`'s transaction): the
    ids a reindex rebuilds."""
    bounds: Bounds = {}
    for searched in models:
        if (found := await model_id_bounds(ctx.session, searched)) is not None:
            bounds[searched.__bast__.name] = found
    return bounds


async def plan_reindex(ctx: Context, model: str | None, organization_id: int | None, bounds: Bounds) -> Plan:
    """What to rebuild, within `bounds`; on the database backend, the entries of records that no longer exist are
    removed first (in `ctx`'s transaction)."""
    from bast.search import runtime

    models = resolve_models(model, organization_id)
    driver = runtime().driver
    organizations = await _organizations(ctx, organization_id) if any(m.__bast__.tenant for m in models) else []
    spans: list[Span] = []
    for searched in models:
        info = searched.__bast__
        if driver.kind == "in_database":
            for org in organizations if info.tenant else [None]:
                await remove_orphans(ctx.session, searched, org)
        if info.name in bounds:
            first, last = bounds[info.name]
            spans.append((Target(searched, organization_id if info.tenant else None), first, last))
    return Plan(models, organizations, spans)


async def rebuild(ctx: Context, batch: Sequence[tuple[Target, int]]) -> int:
    """Rebuild the entries of `batch`'s ids: each record read through its own organization's scoped query, in
    `ctx`'s transaction and locked until it commits, and written in `ctx` (or to the external index, before that
    commit); the entry of an id with no record removed. Returns how many records were rebuilt.

    The lock keeps a concurrent edit from being overwritten with the text read before it: the edit waits for the
    chunk, then writes its own entry. SQLite has no row locks, so there the entries are deleted first, which takes
    the database's write lock before the records are read. An external backend is indexed under the same row
    locks; but on SQLite, and with the snapshot an edit hands it after its commit, an edit committed between the
    read and the index call can still lose to the older text, until the record is next saved."""
    from bast.search import runtime

    driver = runtime().driver
    external = driver.kind == "external"
    dialect = "external" if external else session_dialect(ctx.session)
    rebuilt = 0
    for target, group in groupby(batch, key=lambda row: row[0]):
        ids = [record_id for _, record_id in group]
        info = target.model.__bast__
        spec = info.search
        assert spec is not None
        replaced, organizations = await _owners(ctx, target, ids)
        if dialect == "sqlite":  # no row locks: hold the write lock from before the read
            await delete_entries(ctx.session, info.name, replaced)
        rows: list[dict[str, object]] = []
        indexed: list[Entry] = []
        for org in organizations:
            records = await locked_records(ctx, target.model, org, ids)
            rebuilt += len(records)
            for record in records:
                if external:
                    entry = external_entry(record, spec)
                    if entry is not None:
                        indexed.append(entry)
                elif (values := entry_values(record, spec, dialect)) is not None:
                    rows.append(values)
        if driver.kind == "external":
            # Idempotent, as a chunk is run again on a retry: each record's entry is replaced (`index`), and the
            # entry of one with no text now, or with no record, removed. Called under the chunk's row locks, not
            # after its commit: an edit waiting on a lock then hands its own entry to the driver after this one, so
            # the older text never lands last. No call is made with nothing in it.
            if indexed:
                await driver.index(indexed)
            kept = {entry.record_id for entry in indexed}
            if gone := [EntryKey(info.name, record_id) for record_id in replaced if record_id not in kept]:
                await driver.remove(gone)
        else:
            await replace_entries(ctx.session, info.name, replaced, rows)
    return rebuilt


async def _owners(ctx: Context, target: Target, ids: list[int]) -> tuple[list[int], Sequence[int | None]]:
    """Of `ids`, those whose entry the rebuild replaces (all of them), and the organizations their records are
    read in."""
    if not target.model.__bast__.tenant:
        return ids, [None]
    if target.organization_id is not None:  # the keyset read only this organization's ids
        return ids, [target.organization_id]
    owner = await record_organizations(ctx.session, target.model, ids)
    return ids, sorted(set(owner.values()))


async def held_ids(ctx: Context, models: "Sequence[type[Model]]", organization_id: int | None) -> Through:
    """With an external backend, the highest id the index holds for each of `models` in any organization rebuilt
    (`highest_id`; a model it holds nothing for is left out). Empty on the database backend. Read it before the
    id bounds, in an earlier transaction (`read_bounds`)."""
    from bast.search import runtime

    driver = runtime().driver
    if driver.kind != "external":
        return {}
    organizations = await _organizations(ctx, organization_id) if any(m.__bast__.tenant for m in models) else []
    held: Through = {}
    for searched in models:
        name = searched.__bast__.name
        found = [
            highest
            for org in (organizations if searched.__bast__.tenant else [None])
            if (highest := await driver.highest_id(name, org)) is not None
        ]
        if found:
            held[name] = max(found)
    return held


def clear_bounds(held: Through, bounds: Bounds) -> Through:
    """Each model's clear bound: the larger of the highest id the index held (`held`) and its last record id
    (`bounds`), so the entries of records deleted behind Bast's back go even past the last record left, or with
    none left. A model with neither has no bound. Empty on the database backend (`held` is, and nothing is
    cleared there)."""
    from bast.search import runtime

    if runtime().driver.kind != "external":
        return {}
    through = dict(held)
    for name, (_, last) in bounds.items():
        through[name] = max(through.get(name, last), last)
    return through


async def read_bounds(
    actor: Actor, models: "Sequence[type[Model]]", organization_id: int | None
) -> tuple[Bounds, Through]:
    """The id bounds and the clear bounds of a reindex, read now: what the index holds first, then (in a new
    transaction, so a snapshot taken earlier cannot hide a later commit) the last record ids. A record saved in
    between is indexed after it commits, so it is at most the last record id (rebuilt); one saved after both
    reads has an id above both (left as indexed).

    One narrow case can still lose an entry until the record is next saved: PostgreSQL, MySQL, MariaDB and SQL
    Server hand out an id when a record is inserted, not when it commits, so a transaction that holds an id open
    while a later record is created, deleted behind Bast's back (its id read as the index's highest) and the
    bounds are read, then commits before the clear, has its entry cleared above the last record id, and is not
    rebuilt. SQLite gives ids in commit order, so there it cannot happen."""
    async with context(actor=actor, org=None, label="search.reindex") as ctx:
        held = await held_ids(ctx, models, organization_id)
    async with context(actor=actor, org=None, label="search.reindex") as ctx:
        bounds = await id_bounds(ctx, models)
    return bounds, clear_bounds(held, bounds)


async def clear_external(plan: Plan, through: Through) -> None:
    """With an external backend, remove every entry of the plan's models in its organizations (a global model's:
    in none) whose record id is at most the model's bound in `through` (`clear_bounds`), before they are rebuilt:
    an external index keeps no list of what it holds, so this is how the entry of a record deleted behind Bast's
    back (raw SQL) goes away. A model with no bound holds nothing to clear. Nothing on the database backend,
    whose orphans `plan_reindex` removes."""
    from bast.search import runtime

    driver = runtime().driver
    if driver.kind != "external":
        return
    for searched in plan.models:
        name = searched.__bast__.name
        if name not in through:
            continue
        for org in plan.organizations if searched.__bast__.tenant else [None]:
            await driver.clear(name, org, through_id=through[name])


async def finish(ctx: Context, models: "Sequence[type[Model]]", organization_id: int | None) -> None:
    """Save the rebuilt models' fingerprints, once every organization's entries were rebuilt (`organization_id`
    None): a one-organization reindex leaves the others' entries, and so the startup warning, as they were. The
    database backend only: an external one keeps no `search_state`."""
    from bast.search import runtime

    if organization_id is None and runtime().driver.kind == "in_database":
        await save_fingerprints(ctx.session, models)


def _records(count: int) -> str:
    return f"{count} record" if count == 1 else f"{count} records"


async def _count(actor: Actor, searched: "type[Model]", organizations: list[int]) -> int:
    """How many records of `searched` the reindex reads, in each of `organizations` (a global model: in none)."""
    total = 0
    for org in organizations if searched.__bast__.tenant else [None]:
        async with context(actor=actor, org=org, label="search.reindex.read"):
            total += await searched.query().count()
    return total


async def reindex_inline(model: str | None, organization_id: int | None, *, echo: Callable[[str], None]) -> int:
    """Reindex in this process, committing every `CHUNK` ids and reporting progress to `echo`; returns how many
    records were rebuilt. `ReindexRefused` as `resolve_models`."""
    actor = system(ACTOR)
    bounds, through = await read_bounds(actor, resolve_models(model, organization_id), organization_id)
    async with context(actor=actor, org=None, label="search.reindex") as ctx:
        plan = await plan_reindex(ctx, model, organization_id, bounds)
    total = 0
    for searched in plan.models:
        count = await _count(actor, searched, plan.organizations)
        total += count
        echo(f"{searched.__bast__.name}: {_records(count)}")
    await clear_external(plan, through)
    rebuilt = 0
    for target, first, last in plan.spans:
        after = first - 1
        while True:
            async with context(actor=actor, org=None, label="search.reindex") as ctx:
                ids = await next_ids(ctx.session, target.model, target.organization_id, after, last, CHUNK)
                if not ids:
                    break
                rebuilt += await rebuild(ctx, [(target, record_id) for record_id in ids])
            echo(f"{rebuilt}/{total}")
            if len(ids) < CHUNK:
                break
            after = ids[-1]
    async with context(actor=actor, org=None, label="search.reindex") as ctx:
        await finish(ctx, plan.models, organization_id)
    echo(f"Reindexed {_records(rebuilt)}")
    return rebuilt


async def queue_reindex(model: str | None, organization_id: int | None) -> str:
    """Queue `ReindexSearch` for `model` (None: every searchable model) in `organization_id` (None: every one), as
    `system("search:reindex")`, with the models' id bounds and clear bounds read now; returns the job's id.
    `ReindexRefused` as `resolve_models`."""
    actor = system(ACTOR)
    bounds, through = await read_bounds(actor, resolve_models(model, organization_id), organization_id)
    return await ReindexSearch.dispatch(
        actor=actor, model=model, organization_id=organization_id, bounds=bounds, through=through
    )


class ReindexSearch(Job):
    """Rebuild the search entries of one model (or every searchable model), in one organization (or all of them),
    within the id `bounds` read when it was queued (`queue_reindex`), clearing an external index through the
    `through` bounds read then too."""

    name = "search.reindex"
    policy = "search.reindex"
    queue = "search"
    requires = ("search",)

    async def handle(
        self,
        ctx: Context,
        bounds: Bounds,
        model: str | None = None,
        organization_id: int | None = None,
        through: Through | None = None,
    ) -> None:
        if through is None:  # queued before clear bounds travelled with the job: its last record ids
            through = {name: last for name, (_, last) in bounds.items()}
        plan = await plan_reindex(ctx, model, organization_id, bounds)
        total = 0
        for target, _, last in plan.spans:
            total += await count_ids(ctx.session, target.model, target.organization_id, last)
        rows = Keyset(ctx, plan.spans, total)
        handled = False
        async for batch in ctx.chunks(rows, size=CHUNK):
            # The external index is cleared only on an attempt that starts from the beginning (no committed
            # checkpoint): a retry resuming after a committed chunk would otherwise drop what that chunk rebuilt.
            if not handled and rows.resumed_from == 0:
                await clear_external(plan, through)
            handled = True
            await rebuild(ctx, batch)
        if not handled and rows.resumed_from == 0:
            await clear_external(plan, through)
        await finish(ctx, plan.models, organization_id)
