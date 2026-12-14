"""Keeping `search_entries` in step with the records a context writes, in the same transaction.

A listener on `BastSession`'s `after_flush` finds the searchable records the flush wrote (a model with
`Meta.search`):

- created, or updated with a change to a searched (`Meta.search` text) field: the record's entry is deleted and
  written again from its current values (`entry_values`); none is written when every searched field is empty;
- deleted: its entries are deleted.

With the `database` backend this runs as Core statements on the flush's own connection (`session.connection()`),
so the entry commits with the change and a rollback takes it away with it. With the `memory` backend the changes
are noted in `Context.search_changes`, applied once the context commits.

An ORM bulk `insert`/`update`/`delete` statement on a searchable model is not indexed (which records it touched is
unknown): each logs a warning naming `panther search:reindex`. Raw SQL is not seen at all.

The listeners are added once per process, the first time an app with the `search` feature is built, and do
nothing while no search runtime is installed."""

import logging
from typing import TYPE_CHECKING, Final, cast

from sqlalchemy import column, delete, event, insert, table
from sqlalchemy.orm import ORMExecuteState, Session, UOWTransaction, attributes

from bast._context import Context
from bast._dialects import MYSQL_FAMILY
from bast._lazy import is_model_class
from bast.database.dialect import dialect_name
from bast.hooks import get_hooks
from bast.search.declaration import SearchSpec
from bast.search.sql import TABLE, TEXT_COLUMNS
from bast.search.tables import entries

if TYPE_CHECKING:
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


def install_listeners() -> None:
    """Add the indexing listeners to `BastSession` (once per process; calling again does nothing)."""
    global _installed
    if _installed:
        return
    from bast.database.session import BastSession

    event.listen(BastSession, "after_flush", _after_flush)
    event.listen(BastSession, "do_orm_execute", _do_orm_execute)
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


def _text_changed(obj: object, spec: SearchSpec) -> bool:
    state = attributes.instance_state(obj)
    return any(state.attrs[name].history.has_changes() for name, _ in spec.text)


def _after_flush(session: Session, flush_context: UOWTransaction) -> None:
    ctx = _owning(session)
    if ctx is None:
        return
    runtime = get_hooks().search
    assert runtime is not None
    written: list[tuple[Model, SearchSpec]] = []
    for obj in session.new:
        if (found := _searched(obj)) is not None:
            written.append(found)
    for obj in session.dirty:
        if (found := _searched(obj)) is not None and _text_changed(obj, found[1]):
            written.append(found)
    removed = [found[0] for found in map(_searched, session.deleted) if found is not None]
    if not (written or removed):
        return
    if runtime.backend == "memory":
        for record, spec in written:
            values = entry_values(record, spec, "memory")
            op = "delete" if values is None else "write"
            ctx.search_changes.append((op, type(record).__bast__.name, record.id, values))
        for record in removed:
            ctx.search_changes.append(("delete", type(record).__bast__.name, record.id, None))
        return
    dialect = dialect_name(session)
    connection = session.connection()
    for record in removed:
        name = type(record).__bast__.name
        connection.execute(delete(entries).where(entries.c.model == name, entries.c.record_id == record.id))
    for record, spec in written:
        name = type(record).__bast__.name
        own = (entries.c.model == name, entries.c.record_id == record.id, entries.c.source == "")
        connection.execute(delete(entries).where(*own))
        values = entry_values(record, spec, dialect)
        if values is not None:
            connection.execute(insert(_with_text_all if dialect in TEXT_ALL_DIALECTS else entries).values(values))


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
