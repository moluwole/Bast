"""Keeping `search_entries` in step with the records a context writes, in the same transaction.

A listener on `BastSession`'s `after_flush` finds the searchable records the flush wrote (a model with
`Meta.search`):

- created: its entry is inserted from its current values (`entry_values`), with no delete before it; none is
  written when every searched field is empty;
- updated with a change to a searched (`Meta.search` text) field: its entry is replaced from its current values,
  or removed when every searched field is now empty (`entry_writes`);
- deleted: its entries are deleted.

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
unknown): each logs a warning naming `panther search:reindex`. Raw SQL is not seen at all.

The listeners are added once per process, the first time an app with the `search` feature is built, and do
nothing while no search runtime is installed."""

import logging
import weakref
from collections.abc import Generator, Iterable, Sequence
from itertools import groupby
from typing import TYPE_CHECKING, Any, Final, cast

from sqlalchemy import ColumnElement, CursorResult, Executable, Result, column, delete, event, func, insert, select, table, update
from sqlalchemy.orm import ORMExecuteState, Session, SessionTransaction, UOWTransaction, attributes

from bast._context import Context
from bast._dialects import MYSQL_FAMILY
from bast._lazy import is_model_class
from bast.database.dialect import dialect_name, for_update
from bast.hooks import get_hooks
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
        values={column: getattr(record, column) for column in (*spec.filters, *spec.facets)},
    )


def _changed(obj: object, spec: SearchSpec, external: bool) -> bool:
    """A field the entry holds changed: a searched one, or (external backends) a filter or facet."""
    state = attributes.instance_state(obj)
    names = [name for name, _ in spec.text]
    if external:
        names += [*spec.filters, *spec.facets]
    return any(state.attrs[name].history.has_changes() for name in names)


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
    for obj in session.new:
        if (found := _searched(obj)) is not None:
            written.append(found)
    for obj in session.dirty:
        if (found := _searched(obj)) is not None and _changed(obj, found[1], external):
            written.append(found)
    removed = [found[0] for found in map(_searched, session.deleted) if found is not None]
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
    for name, ids in _by_model((type(record).__bast__.name, record.id) for record in removed).items():
        connection.execute(delete(entries).where(entries.c.model == name, entries.c.record_id.in_(ids)))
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


type Write = tuple[Executable, list[dict[str, object]] | None]
"""A statement and its parameter list (one `executemany`), or None."""
type Writes = Generator[Write, Result[Any], None]
"""Statements to run in order, each sent the result of the one before (`run_writes`, `run_writes_async`)."""


def entry_writes(dialect: str, replaced: "Sequence[tuple[str, int]]", rows: Sequence[dict[str, object]]) -> Writes:
    """The statements that write `rows` (from `entry_values`) and leave each record of `replaced` (model name,
    record id: a record that may already have an entry) with only its row in `rows`, or with no own-field entry
    when it has none there. A record not in `replaced` is new: its row is inserted, with no delete before it.

    One delete per model and one insert (an `executemany`) for every row. MySQL and MariaDB never run a write
    that can find no row, since under REPEATABLE READ one that finds none takes a gap lock, and two writers'
    inserts into the same gap deadlock (1213): the replaced records' entry ids are read first (a plain read, no
    lock), each found one is updated or deleted by its id, and only the others are inserted. (MariaDB's FULLTEXT
    relevance goes wrong after `INSERT ... ON DUPLICATE KEY UPDATE` updates a row, so no upsert.) Only the
    record's own writer writes its entry, under the record's row lock, so the read sees what is there, unless
    another writer of the same record committed after this transaction's snapshot: then the insert fails on the
    entry's key, as the record's own update lost that writer's change."""
    target = _with_text_all if dialect in TEXT_ALL_DIALECTS else entries
    if dialect not in MYSQL_FAMILY:
        for name, ids in _by_model(replaced).items():
            own = (entries.c.model == name, entries.c.record_id.in_(ids), entries.c.source == "")
            yield delete(entries).where(*own), None
        if rows:
            yield insert(target), list(rows)
        return
    existing: dict[tuple[str, int], int] = {}
    for name, ids in _by_model(replaced).items():
        own = (entries.c.model == name, entries.c.record_id.in_(ids), entries.c.source == "", entries.c.passage == 0)
        found = yield select(entries.c.record_id, entries.c.id).where(*own), None
        pairs = cast("Result[int, int]", found)
        existing.update({(name, int(record_id)): int(entry_id) for record_id, entry_id in pairs})
    inserted: list[dict[str, object]] = []
    for row in rows:
        entry_id = existing.pop((cast(str, row["model"]), cast(int, row["record_id"])), None)
        if entry_id is not None:
            texts = {name: row[name] for name in (*TEXT_COLUMNS, "text_all")}
            updated = yield update(target).where(column("id") == entry_id).values(texts), None
            if cast("CursorResult[Any]", updated).rowcount:
                continue  # 0: the entry went since the read (that writer's change was lost): insert it again
        inserted.append(row)
    if existing:
        yield delete(entries).where(entries.c.id.in_(sorted(existing.values()))), None
    if inserted:
        yield insert(target), inserted


def run_writes(connection: "Connection", writes: Writes) -> None:
    """Run `writes` on a flush's connection."""
    result: Result[Any] | None = None
    while True:
        try:
            statement, parameters = writes.send(result) if result is not None else next(writes)
        except StopIteration:
            return
        result = connection.execute(statement, parameters)


async def run_writes_async(session: "AsyncSession", writes: Writes) -> None:
    """Run `writes` in `session`."""
    result: Result[Any] | None = None
    while True:
        try:
            statement, parameters = writes.send(result) if result is not None else next(writes)
        except StopIteration:
            return
        result = await session.execute(statement, parameters)


def _do_orm_execute(state: ORMExecuteState) -> None:
    if not (state.is_insert or state.is_update or state.is_delete):
        return
    if _owning(state.session) is None:
        return
    mapper = state.bind_mapper
    if mapper is None or not is_model_class(mapper.class_) or mapper.class_.__bast__.search is None:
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
