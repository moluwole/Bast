"""Keeping `search_entries` in step with the records a context writes, in the same transaction.

A listener on `BastSession`'s `after_flush` finds the searchable records the flush wrote (a model with
`Meta.search`):

- created: its entry is inserted from its current values (`entry_values`), with no delete before it; none is
  written when every searched field is empty;
- updated with a change to a searched (`Meta.search` text) field: its entry is replaced from its current values,
  or removed when every searched field is now empty (`entry_writes`);
- deleted: its entries are deleted;
- on a soft-delete model (`bast.SoftDelete`), flagged deleted: its entries are deleted, as for a deleted row; flagged
  live again: its entry is written from its current values. A row that stays deleted is never indexed, whatever
  changed: no search can find it (the scoped select hides it).

Each flush writes one statement per model for the deletes and one insert (an `executemany`) for every row.

With the `database` backend this runs as Core statements on the flush's own connection (`session.connection()`),
so the entry commits with the change and a rollback takes it away with it. With an external backend (`memory`) the
changes are noted in `Context.search_changes` (an `Entry` to write, an `EntryKey` to remove), and a change to a
filter or facet field counts too, since the entry carries their values. They are handed to the driver once the
context commits (`apply_committed`: at the context's end, and at each chunk a job's `chunks` loop commits), each
exactly once. A rollback forgets the changes noted since its transaction began, a savepoint's included: each
transaction notes how many changes there were when it began (`after_transaction_create`), and its rollback cuts the
list back to that (`after_soft_rollback`).

An ORM bulk `insert`/`update`/`delete` statement on a searchable model is not indexed (which records it touched is
unknown): each logs a warning naming `panther search:reindex`. Not `Query.update()`: it refuses values a search entry
holds, so the statements it runs (marked `bast_search_safe`) change no entry and log nothing. Raw SQL is not seen at all.

The listeners are added once per process, the first time an app with the `search` feature is built, and do
nothing while no search runtime is installed."""

import logging
import weakref
from dataclasses import dataclass
from collections.abc import Generator, Iterable, Sequence
from itertools import groupby
from typing import TYPE_CHECKING, Any, Final, cast

from sqlalchemy import ColumnElement, CursorResult, Executable, Result, column, delete, event, exc, func, insert, select, table
from sqlalchemy.orm import ORMExecuteState, Session, SessionTransaction, UOWTransaction, attributes

from bast._context import Context
from bast._dialects import MYSQL_FAMILY
from bast._lazy import is_model_class
from bast.database.dialect import dialect_name, for_update
from bast.hooks import get_hooks
from bast.models.extensions import organization_column
from bast.models.soft_delete import is_soft_delete
from bast.search.declaration import SearchSpec
from bast.search.drivers import Entry, EntryKey
from bast.search.sql import TABLE, TEXT_COLUMNS
from bast.search.tables import entries

if TYPE_CHECKING:
    from sqlalchemy import Connection
    from sqlalchemy.ext.asyncio import AsyncSession

    from bast.models.base import Model

_logger: Final = logging.getLogger(__name__)

TEXT_ALL_DIALECTS: Final = frozenset({*MYSQL_FAMILY, "mssql"})
"""The databases whose `search_entries` has a `text_all` column (the four classes joined), written by the indexer."""

_with_text_all: Final = table(
    TABLE,
    *(column(c.name, c.type) for c in entries.c if c.name != "id"),
    column("text_all", entries.c.text_1.type),
)
"""`search_entries` as MySQL, MariaDB and SQL Server have it (without the generated `id`): with `text_all`."""

_installed = False
_marks: "weakref.WeakKeyDictionary[SessionTransaction, int]" = weakref.WeakKeyDictionary()
"""How many search changes the owning context had noted when each open transaction began."""


def install_listeners() -> None:
    """Add the indexing listeners to `BastSession` (once per process; calling again does nothing)."""
    global _installed
    if _installed:
        return
    from bast.database.session import BastSession

    event.listen(BastSession, "after_flush", _after_flush)
    event.listen(BastSession, "do_orm_execute", _do_orm_execute)
    event.listen(BastSession, "after_transaction_create", _after_transaction_create)
    event.listen(BastSession, "after_soft_rollback", _after_soft_rollback)
    _installed = True


def _owning(session: Session) -> Context | None:
    if get_hooks().search is None:
        return None
    from bast.database.session import owning_context

    return owning_context(session)


def _searched(obj: object) -> "tuple[Model, SearchSpec] | None":
    """`obj` and what it searches, when it is a record of a searchable model."""
    model = type(obj)
    if not is_model_class(model) or model.__bast__.search is None:
        return None
    return cast("Model", obj), model.__bast__.search


def entry_values(record: "Model", spec: SearchSpec, dialect: str) -> dict[str, object] | None:
    """The `search_entries` row for `record`'s own fields (source `""`, passage 0), or None when every field
    `spec` searches is empty (None, or only whitespace). Several fields of one weight class are joined a line
    apart into its `text_n`; on MySQL, MariaDB and SQL Server `text_all` holds the classes joined, the same way."""
    info = type(record).__bast__
    classes: dict[int, list[str]] = {}
    for name, weight_class in spec.text:
        value = getattr(record, name)
        if isinstance(value, str) and value.strip():
            classes.setdefault(weight_class, []).append(value)
    if not classes:
        return None
    texts = {name: "\n".join(classes[n]) if n in classes else None for n, name in enumerate(TEXT_COLUMNS, start=1)}
    values: dict[str, object] = {
        "model": info.name,
        "record_id": record.id,
        "organization_id": getattr(record, "organization_id") if info.tenant else None,
        "source": "",
        "passage": 0,
        **texts,
    }
    if dialect in TEXT_ALL_DIALECTS:
        values["text_all"] = "\n".join(text for text in texts.values() if text is not None)
    return values


def external_entry(record: "Model", spec: SearchSpec) -> Entry | None:
    """The `Entry` an external driver indexes for `record`'s own fields, with its filter and facet values; None
    when every field `spec` searches is empty."""
    values = entry_values(record, spec, "external")
    if values is None:
        return None
    info = type(record).__bast__
    return Entry(
        model=info.name,
        record_id=record.id,
        organization_id=cast("int | None", values["organization_id"]),
        texts=tuple(cast("str | None", values[name]) for name in TEXT_COLUMNS),
        values={column: getattr(record, column) for column in _indexed_values(type(record), spec)},
    )


def _indexed_values(model: "type[Model]", spec: SearchSpec) -> set[str]:
    """The columns an external entry holds as values: the filters, the facets and, for a global model whose rows belong
    to an organization, the column that names it, which a search in one organization filters on
    (`bast.search.database`)."""
    columns = {*spec.filters, *spec.facets}
    if not model.__bast__.tenant and "organizations" in get_hooks().features:
        owner = organization_column(model)
        if owner is not None:
            columns.add(owner)
    return columns


def _changed(obj: object, spec: SearchSpec, external: bool) -> bool:
    """A field the entry holds changed: a searched one, or (external backends) a value it is filtered or counted by."""
    state = attributes.instance_state(obj)
    names = [name for name, _ in spec.text]
    if external:
        names += _indexed_values(type(cast("Model", obj)), spec)
    return any(state.attrs[name].history.has_changes() for name in names)


def _soft_deleted(obj: object) -> bool:
    """`obj` is a row of a soft-delete model flagged deleted."""
    return is_soft_delete(type(cast("Model", obj))) and bool(attributes.instance_state(obj).dict.get("is_deleted"))


def _flag_flipped(obj: object) -> bool:
    """This flush flagged `obj` (a row of a soft-delete model) deleted or live again."""
    return is_soft_delete(type(cast("Model", obj))) and attributes.instance_state(obj).attrs["is_deleted"].history.has_changes()


def _external(session: Session) -> Context | None:
    """The context owning `session`, when the installed backend is an external one."""
    ctx = _owning(session)
    if ctx is None:
        return None
    runtime = get_hooks().search
    return ctx if runtime is not None and runtime.driver.kind == "external" else None


def _after_transaction_create(session: Session, transaction: SessionTransaction) -> None:
    ctx = _external(session)
    if ctx is not None:
        _marks[transaction] = len(ctx.search_changes)


def _after_soft_rollback(session: Session, previous_transaction: SessionTransaction) -> None:
    ctx = _external(session)
    mark = _marks.pop(previous_transaction, None)
    if ctx is not None and mark is not None:
        del ctx.search_changes[mark:]


async def apply_committed(ctx: Context) -> None:
    """Hand the changes `ctx` committed to the external driver, in order, and forget them: called once each commit
    of `ctx` has happened. A driver that fails is logged; the commit stands."""
    changes, ctx.search_changes = ctx.search_changes, []
    runtime = get_hooks().search
    if runtime is None or not changes:
        return
    driver = runtime.driver
    if driver.kind != "external":
        return
    try:
        for writing, run in groupby(changes, key=lambda change: isinstance(change, Entry)):  # in the order noted
            batch = list(run)
            if writing:
                await driver.index([change for change in batch if isinstance(change, Entry)])
            else:
                await driver.remove([change for change in batch if isinstance(change, EntryKey)])
    except Exception:
        _logger.exception("Applying committed changes to the %r search backend failed; the commit stands", runtime.backend)


def _after_flush(session: Session, flush_context: UOWTransaction) -> None:
    ctx = _owning(session)
    if ctx is None:
        return
    runtime = get_hooks().search
    assert runtime is not None
    external = runtime.driver.kind == "external"
    written: list[tuple[Model, SearchSpec]] = []
    removed: list[Model] = []
    for obj in session.new:
        if (found := _searched(obj)) is not None and not _soft_deleted(obj):
            written.append(found)
    for obj in session.dirty:
        if (found := _searched(obj)) is None:
            continue
        flipped = _flag_flipped(obj)
        if _soft_deleted(obj):
            if flipped:
                removed.append(found[0])
        elif flipped or _changed(obj, found[1], external):
            written.append(found)
    removed += [found[0] for found in map(_searched, session.deleted) if found is not None]
    if not (written or removed):
        return
    if external:
        for record, spec in written:
            entry = external_entry(record, spec)
            ctx.search_changes.append(EntryKey(type(record).__bast__.name, record.id) if entry is None else entry)
        for record in removed:
            ctx.search_changes.append(EntryKey(type(record).__bast__.name, record.id))
        return
    dialect = dialect_name(session)
    connection = session.connection()
    run_writes(connection, removal_writes(dialect, [(type(record).__bast__.name, record.id) for record in removed]))
    created = {id(obj) for obj in session.new}
    replaced = [(type(record).__bast__.name, record.id) for record, _ in written if id(record) not in created]
    rows = [values for record, spec in written if (values := entry_values(record, spec, dialect)) is not None]
    run_writes(connection, entry_writes(dialect, replaced, rows))


def _by_model(keys: "Iterable[tuple[str, int]]") -> dict[str, list[int]]:
    """Record ids by model name, in the order given."""
    grouped: dict[str, list[int]] = {}
    for name, record_id in keys:
        grouped.setdefault(name, []).append(record_id)
    return grouped


@dataclass(frozen=True, slots=True)
class Guarded:
    """A statement run in a savepoint: if it fails on a unique key (MySQL's 1062), the savepoint is rolled back and
    the runner sends back None instead of a result."""

    statement: Executable
    parameters: list[dict[str, object]] | None = None


type Write = tuple[Executable, list[dict[str, object]] | None] | Guarded
"""A statement and its parameter list (one `executemany`), or None; or a `Guarded` one."""
type Writes = Generator[Write, Result[Any] | None, None]
"""Statements to run in order, each sent the result of the one before (`run_writes`, `run_writes_async`)."""

DUPLICATE_KEY: Final = 1062
"""MySQL's and MariaDB's error for a row that repeats a unique key."""


def _own(name: str, ids: Sequence[int]) -> tuple[ColumnElement[bool], ...]:
    """A record's own-field entry (source `""`, passage 0) of the records `ids` of model `name`."""
    return (entries.c.model == name, entries.c.record_id.in_(ids), entries.c.source == "", entries.c.passage == 0)


def removal_writes(dialect: str, removed: "Sequence[tuple[str, int]]") -> Writes:
    """The statements that delete every entry of the records `removed` (model name, record id). On MySQL and
    MariaDB by primary key, the ids read first (a plain read), so no delete takes a gap lock; when fewer go than
    were read (a writer of the same record replaced its entry after this transaction's snapshot), by the record
    again, a current read. (One that writer created after the snapshot, of a record that had none, is not seen: it
    joins no record, so no search finds it, and a reindex removes it.)"""
    for name, ids in _by_model(removed).items():
        by_record = delete(entries).where(entries.c.model == name, entries.c.record_id.in_(ids))
        if dialect not in MYSQL_FAMILY:
            yield by_record, None
            continue
        found = yield select(entries.c.id).where(entries.c.model == name, entries.c.record_id.in_(ids)), None
        entry_ids = sorted(int(entry_id) for entry_id in cast("Result[Any]", found).scalars())
        if not entry_ids:
            continue
        gone = yield delete(entries).where(entries.c.id.in_(entry_ids)), None
        if cast("CursorResult[Any]", gone).rowcount < len(entry_ids):
            yield by_record, None


def entry_writes(dialect: str, replaced: "Sequence[tuple[str, int]]", rows: Sequence[dict[str, object]]) -> Writes:
    """The statements that write `rows` (from `entry_values`) and leave each record of `replaced` (model name,
    record id: a record that may already have an entry) with only its row in `rows`, or with no own-field entry
    when it has none there. A record not in `replaced` is new: its row is inserted, with no delete before it.

    One delete per model and one insert (an `executemany`) for every row. MySQL and MariaDB never run a write
    that can find no row, since under REPEATABLE READ one that finds none takes a gap lock, and two writers'
    inserts into the same gap deadlock (1213): the replaced records' entry ids are read first (a plain read, no
    lock), those are deleted by primary key, and the rows are inserted. (MariaDB's FULLTEXT relevance goes wrong
    after `INSERT ... ON DUPLICATE KEY UPDATE` updates a row, so no upsert.)

    The record's own writer writes its entry, under the record's row lock, but the plain read sees this
    transaction's snapshot, which may predate the commit of another writer of the same record (two requests that
    both loaded it). That shows as fewer entries deleted than read, or, for a record the snapshot shows with no
    entry, as the insert failing on the entry's key (run in a savepoint, so only it is undone). Either way the
    replaced records' entries are then read again with a locking read, which sees what is there now, deleted by
    primary key, and the rows inserted: the save stands, with this writer's text."""
    target = _with_text_all if dialect in TEXT_ALL_DIALECTS else entries
    if dialect not in MYSQL_FAMILY:
        for name, ids in _by_model(replaced).items():
            own = (entries.c.model == name, entries.c.record_id.in_(ids), entries.c.source == "")
            yield delete(entries).where(*own), None
        if rows:
            yield insert(target), list(rows)
        return
    by_model = _by_model(replaced)
    existing: set[tuple[str, int]] = set()
    entry_ids: list[int] = []
    for name, ids in by_model.items():
        found = yield select(entries.c.record_id, entries.c.id).where(*_own(name, ids)), None
        for record_id, entry_id in cast("Result[int, int]", found):
            existing.add((name, int(record_id)))
            entry_ids.append(int(entry_id))
    current = True
    if entry_ids:
        gone = yield delete(entries).where(entries.c.id.in_(sorted(entry_ids))), None
        current = cast("CursorResult[Any]", gone).rowcount == len(entry_ids)
    if current and rows:
        unseen = set(replaced) - existing  # replaced records the snapshot shows with no entry
        if not any((cast(str, row["model"]), cast(int, row["record_id"])) in unseen for row in rows):  # every row is a new record's or replaces an entry just deleted: none can repeat a key
            yield insert(target), list(rows)
            return
        if (yield Guarded(insert(target), list(rows))) is not None:
            return
    for name, ids in by_model.items():  # the snapshot was stale: what is there now, locked
        found = yield for_update(select(entries.c.id).where(*_own(name, ids)), entries), None
        if stale := sorted(int(entry_id) for entry_id in cast("Result[Any]", found).scalars()):
            yield delete(entries).where(entries.c.id.in_(stale)), None
    if rows:
        yield insert(target), list(rows)


def _duplicate_key(error: exc.IntegrityError) -> bool:
    args = getattr(error.orig, "args", ())
    return bool(args) and args[0] == DUPLICATE_KEY


def run_writes(connection: "Connection", writes: Writes) -> None:
    """Run `writes` on a flush's connection."""
    result: Result[Any] | None = None
    started = False
    while True:
        try:
            write = writes.send(result) if started else next(writes)
        except StopIteration:
            return
        started = True
        if not isinstance(write, Guarded):
            result = connection.execute(*write)
            continue
        savepoint = connection.begin_nested()
        try:
            result = connection.execute(write.statement, write.parameters)
        except exc.IntegrityError as error:
            savepoint.rollback()
            if not _duplicate_key(error):
                raise
            result = None
        else:
            savepoint.commit()


async def run_writes_async(session: "AsyncSession", writes: Writes) -> None:
    """Run `writes` in `session`."""
    result: Result[Any] | None = None
    started = False
    while True:
        try:
            write = writes.send(result) if started else next(writes)
        except StopIteration:
            return
        started = True
        if not isinstance(write, Guarded):
            result = await session.execute(*write)
            continue
        connection = await session.connection()
        savepoint = await connection.begin_nested()
        try:
            result = await connection.execute(write.statement, write.parameters)
        except exc.IntegrityError as error:
            await savepoint.rollback()
            if not _duplicate_key(error):
                raise
            result = None
        else:
            await savepoint.commit()


def _do_orm_execute(state: ORMExecuteState) -> None:
    if not (state.is_insert or state.is_update or state.is_delete):
        return
    if _owning(state.session) is None:
        return
    mapper = state.bind_mapper
    if mapper is None or not is_model_class(mapper.class_) or mapper.class_.__bast__.search is None:
        return
    if state.execution_options.get("bast_search_safe"):  # `Query.update()` checked it leaves every entry as it is
        return
    name = mapper.class_.__bast__.name
    kind = "insert" if state.is_insert else "update" if state.is_update else "delete"
    _logger.warning(
        "A bulk %s of %s is not indexed for search: run `panther search:reindex %s` once it commits", kind, name, name
    )


# --- rebuilding entries (`panther search:reindex`, `bast.search.reindex`) ---------------------------------------


def session_dialect(session: "AsyncSession") -> str:
    """The dialect `session` runs on, as `entry_values` takes it."""
    return dialect_name(session)


async def scoped_ids(ctx: Context, model: "type[Model]") -> list[int]:
    """The ids of the records of `model` that `ctx` may see (its organization, then the actor's scopes, as `get()`
    is), in id order."""
    table_ = model.__table__
    statement = model.query().scoped_select(ctx).with_only_columns(table_.c.id).order_by(table_.c.id)
    return [int(record_id) for record_id in (await ctx.session.execute(statement)).scalars()]


def _in_organization(organization_id: int | None) -> ColumnElement[bool]:
    column_ = entries.c.organization_id
    return column_.is_(None) if organization_id is None else column_ == organization_id


async def remove_orphans(session: "AsyncSession", model: "type[Model]", organization_id: int | None) -> None:
    """Delete the entries of `model` in `organization_id` (None: the global model's) with no record of that id in
    that organization: the record is gone, or (a stray entry) belongs to another one. A correlated `NOT EXISTS` on
    the record's id (and organization), so each entry costs one primary-key lookup however large the table; a
    `NOT IN` over every id of the table is re-read for each entry on PostgreSQL once the ids outgrow `work_mem`."""
    info = model.__bast__
    table_ = model.__table__
    record = [table_.c.id == entries.c.record_id]
    if info.tenant:
        record.append(table_.c.organization_id == entries.c.organization_id)
    live = select(table_.c.id).where(*record).exists()
    await session.execute(
        delete(entries).where(entries.c.model == info.name, _in_organization(organization_id), ~live)
    )


async def id_bounds(session: "AsyncSession", model: "type[Model]") -> tuple[int, int] | None:
    """`model`'s first and last record id, in every organization (ids only); None when it has no record."""
    table_ = model.__table__
    first, last = (await session.execute(select(func.min(table_.c.id), func.max(table_.c.id)))).one()
    return None if first is None else (int(first), int(last))


def _ids_in(model: "type[Model]", organization_id: int | None, after: int | None, through: int) -> list[ColumnElement[bool]]:
    table_ = model.__table__
    conditions = [table_.c.id <= through] if after is None else [table_.c.id > after, table_.c.id <= through]
    if organization_id is not None:
        conditions.append(table_.c.organization_id == organization_id)
    return conditions


async def next_ids(
    session: "AsyncSession", model: "type[Model]", organization_id: int | None, after: int, through: int, limit: int
) -> list[int]:
    """At most `limit` record ids of `model` past `after` and at most `through`, in id order (a keyset read: ids
    only, in `organization_id` alone when one is given, else in every organization)."""
    table_ = model.__table__
    statement = select(table_.c.id).where(*_ids_in(model, organization_id, after, through)).order_by(table_.c.id)
    return [int(record_id) for record_id in (await session.execute(statement.limit(limit))).scalars()]


async def count_ids(session: "AsyncSession", model: "type[Model]", organization_id: int | None, through: int) -> int:
    """How many record ids of `model` are at most `through` (in `organization_id` alone when one is given)."""
    statement = select(func.count()).select_from(model.__table__).where(*_ids_in(model, organization_id, None, through))
    return int((await session.execute(statement)).scalar_one())


async def record_organizations(session: "AsyncSession", model: "type[Model]", ids: Sequence[int]) -> dict[int, int]:
    """The organization of each of `ids` that is a record of the tenant `model` (ids and organization ids only, in
    every organization: which organizations' scoped queries to read the records through)."""
    table_ = model.__table__
    statement = select(table_.c.id, table_.c.organization_id).where(table_.c.id.in_(list(ids)))
    return {int(record_id): int(org) for record_id, org in await session.execute(statement)}


async def locked_records(ctx: Context, model: "type[Model]", organization_id: int | None, ids: Sequence[int]) -> "list[Model]":
    """The records of `ids` that `ctx`'s actor may see in `organization_id` (scoped as `get()` is), read in `ctx`'s
    transaction with their rows locked until it ends (`for_update`; SQLite has no row locks): an edit of one waits
    for the reindex's chunk to commit, rather than have its entry replaced with the text read before it."""
    scope = Context(actor=ctx.actor, organization_id=organization_id)
    statement = for_update(model.query().where(id__in=list(ids)).scoped_select(scope), model.__table__)
    return list((await ctx.session.execute(statement)).scalars().all())


async def delete_entries(session: "AsyncSession", model: str, record_ids: Sequence[int]) -> None:
    """Delete the own-field entries of `model`'s `record_ids`."""
    if record_ids:
        own = (entries.c.model == model, entries.c.record_id.in_(list(record_ids)), entries.c.source == "")
        await session.execute(delete(entries).where(*own))


async def replace_entries(
    session: "AsyncSession", model: str, record_ids: Sequence[int], rows: Sequence[dict[str, object]]
) -> None:
    """Replace the own-field entries of `model`'s `record_ids` with `rows` (from `entry_values`; a record with no
    row is left with no entry), as the flush listener writes them (`entry_writes`)."""
    if not record_ids:
        return
    await run_writes_async(session, entry_writes(session_dialect(session), [(model, i) for i in record_ids], rows))
