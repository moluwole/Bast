"""The models layer of the change log (`bast.change_log`, the `audit` feature): append-only models, and recording the
changes of models that opt in (`ChangeLogged`).

An append-only model (`bast.AppendOnly`; the change log's own `ChangeEntry` is one) is never changed or deleted once
saved by any Bast session: a flush that would update or delete one is refused before anything is written, however the
change got into the session (an attribute set by hand and autoflushed, a session delete). Its table's triggers refuse
raw SQL (`bast.models.append_only`).

A `ChangeLogged` model's rows are recorded by every flush that writes them, however they got into the session
(`save()`, `delete()`, an attribute set by hand and autoflushed, `session.add`):

- `note_changes`, in the flush's `before_flush` once every check let it through (`persistence._before_flush`), notes
  each new, changed and deleted row with its saved values. A saved value not in memory (an attribute set after it was
  expired, a deleted row's expired columns) is read first: one SELECT per such row, never one for a row whose values
  are loaded, and none at all for a model that does not opt in. With no context nothing is written: MissingContextError.
- `write_noted`, in its `after_flush`, hands the noted changes to the writer the audit feature registered
  (`set_writer`) and inserts the rows it builds in one statement on the flush's own connection: they commit or roll
  back with the change, a savepoint's included. One log line per row on `bast.changes`, ids only.

`created_at` and `updated_at` are never recorded, and nor is `is_deleted`: its flip is the action (`soft_deleted`,
`restored`). Raw SQL, and the rows an `on_delete` action changes in the database, are not recorded.

`bast.models` never imports the audit feature: the feature hands this layer what it needs.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, ClassVar, Final

from sqlalchemy import event, insert, or_, select
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import InstanceState, Session, SessionTransaction, UOWTransaction

from bast._context import Context
from bast.database.engine import BastSession
from bast.errors import ConfigurationError, MissingContextError
from bast.models.append_only import is_append_only
from bast.models.base import Model
from bast.models.query import Query
from bast.models.soft_delete import is_soft_delete
from bast.models.values import check_row

NOTED: Final = "bast_changes"
"""The `session.info` key holding the changes the flush under way noted (`note_changes`), until `write_noted`."""
UNRECORDED: Final = frozenset({"created_at", "updated_at", "is_deleted"})
"""Columns a change entry never records."""

logger: Final = logging.getLogger("bast.changes")


@dataclass(frozen=True)
class Change:
    """One row a flush wrote, for the writer (`set_writer`): `before` holds the saved values (None for a new row),
    `after` the written ones (None for a deleted row); for an update, only the columns that changed."""

    action: str
    model: type[Model]
    target_id: int | None
    organization_id: int | None
    before: dict[str, Any] | None
    after: dict[str, Any] | None


type Rows = Callable[[Context, list[Change]], list[dict[str, Any]]]
"""Builds the entries' rows for `changes` written in `ctx`: column name to value."""

_writer: tuple[type[Model], Rows] | None = None


def set_writer(model: type[Model], rows: Rows) -> None:
    """Record changes as rows of `model`, built by `rows` (`bast.change_log` registers it at import)."""
    global _writer
    _writer = (model, rows)


def log_entry(row: dict[str, Any]) -> None:
    """The one log line of an entry: its action and ids, never a value."""
    logger.info(
        "change action=%s target_type=%s target_id=%s organization_id=%s actor_type=%s actor_id=%s",
        row["action"], row["target_type"], row["target_id"], row["organization_id"], row["actor_type"], row["actor_id"],
    )


def _refusal(model: type[Model]) -> ConfigurationError:
    return ConfigurationError(f"{model.__name__} is append-only: a saved one is never changed or deleted")


def is_saved(record: Model) -> bool:
    """Whether `record` is a saved row (it has an identity), not a new one."""
    return sa_inspect(record).key is not None


def _written_by_bast_only(model: type[Model]) -> bool:
    """Whether only Bast writes `model`'s rows (`_bast_written_by_bast`: the change log)."""
    return bool(getattr(model, "_bast_written_by_bast", False))


def permit_insert(record: Model) -> None:
    """Let one new row of a model only Bast writes (`_bast_written_by_bast`) be inserted: `bast.change_log`'s
    `record_event` marks the entry it built."""
    record.__dict__["_bast_insert_permitted"] = True


def _refused_insert(model: type[Model]) -> ConfigurationError:
    return ConfigurationError(f"{model.__name__} rows are written by Bast only: record a business event with record_event()")


class AppendOnly(Model, abstract=True):
    """A model whose saved rows are never changed or deleted:

        class LedgerEntry(AppendOnly):
            amount: Decimal

    `save()` of a saved row, `delete()`, a bulk update and a flush that would change or delete one raise
    `ConfigurationError`, and triggers on the table refuse raw SQL (`bast.models.append_only`). What would change a
    saved row is refused when the class is defined: `SoftDelete`, a belongs-to with `on_delete="set_null"` or
    `"cascade"`, a generated `update` or `delete`, an `updated` or `deleted` subscription. To correct the rows in a
    migration: `bast.append_only_lifted`."""

    _bast_append_only: ClassVar[bool] = True

    def __init_subclass__(cls, **kwargs: Any) -> None:
        if is_soft_delete(cls):
            raise ConfigurationError(
                f"{cls.__name__} is append-only: it cannot also be SoftDelete, which changes the row it hides"
            )
        super().__init_subclass__(**kwargs)

    async def save(self) -> None:
        """Insert this new row; a saved one is never written again (`ConfigurationError`)."""
        if is_saved(self):
            raise _refusal(type(self))
        if _written_by_bast_only(type(self)) and not self.__dict__.get("_bast_insert_permitted"):
            raise _refused_insert(type(self))
        await super().save()

    async def delete(self) -> None:
        """Always refused (`ConfigurationError`)."""
        raise _refusal(type(self))


def _refuse_append_only_changes(session: Session, flush_context: UOWTransaction, instances: Any) -> None:
    for obj in session.new:
        if (
            isinstance(obj, Model)
            and _written_by_bast_only(type(obj))
            and not obj.__dict__.get("_bast_insert_permitted")
        ):
            raise _refused_insert(type(obj))
    for obj in session.deleted:
        if isinstance(obj, Model) and is_append_only(type(obj)):
            raise _refusal(type(obj))
    for obj in session.dirty:
        if isinstance(obj, Model) and is_append_only(type(obj)) and session.is_modified(obj):
            raise _refusal(type(obj))


event.listen(BastSession, "before_flush", _refuse_append_only_changes)


def in_organization_or_none[M: Model](query: Query[M], organization_id: int) -> Query[M]:
    """`query` narrowed to rows of organization `organization_id` or of none (`organization_id IS NULL`)."""
    column = query.model.__table__.c.organization_id
    return query._and(or_(column == organization_id, column.is_(None)))  # pyright: ignore[reportPrivateUsage]


def is_change_logged(model: type[Model]) -> bool:
    """Whether `model`'s rows are recorded in the change log (`ChangeLogged`)."""
    return bool(getattr(model, "_bast_change_logged", False))


class ChangeLogged(Model, abstract=True):
    """A model whose every created, changed and deleted row is recorded in the change log (`bast.change_log`, the
    `audit` feature), in the transaction of the change: see the module docstring. An append-only model's rows are recorded when they are created; the
    change log itself cannot opt in."""

    _bast_change_logged: ClassVar[bool] = True

    def __init_subclass__(cls, **kwargs: Any) -> None:
        if _written_by_bast_only(cls):
            raise ConfigurationError(f"{cls.__name__} is written by Bast only: it cannot also be ChangeLogged")
        super().__init_subclass__(**kwargs)


READ_CHUNK: Final = 500
"""Rows per SELECT when saved values not in memory are read (`_load_saved`), within every database's bind limit."""

COMPUTED: Final = "[computed by the database]"
"""An updated column's new value when it was set to a SQL expression: the flush wrote it, and it is not in memory."""


@dataclass
class _Noted:
    action: str
    state: InstanceState[Any]
    keys: list[str] | None
    """The changed columns of an update; None: every column (a new or deleted row)."""
    before: dict[str, Any] | None


def _unrecorded(model: type[Model]) -> frozenset[str]:
    """The columns `model`'s entries never record: the timestamps, and a soft-delete model's flag (its flip is the
    action)."""
    return UNRECORDED if is_soft_delete(model) else UNRECORDED - {"is_deleted"}


def _columns(model: type[Model]) -> list[str]:
    left_out = _unrecorded(model)
    return [key for key in model.__table__.c.keys() if key not in left_out]


def _changed_columns(model: type[Model], state: InstanceState[Any]) -> list[str]:
    """The columns a flush of `state` writes: those set since it was loaded, and the key column of each belongs-to
    assigned a record (written to the column by the flush only, so its own history is still empty)."""
    columns = set(model.__table__.c.keys())
    changed = [attr.key for attr in state.attrs if attr.key in columns and attr.history.has_changes()]
    for relation in model.__bast__.relations.values():
        column = relation.column
        if relation.kind != "belongs_to" or column is None or column in changed or relation.name not in state.attrs:
            continue
        if state.attrs[relation.name].history.has_changes():
            changed.append(column)
    return changed


def note_changes(session: Session, ctx: Context | None) -> None:
    """Note every row of a `ChangeLogged` model the flush is about to write, with its saved values (see the module
    docstring). Run once every check let the flush through."""
    session.info.pop(NOTED, None)  # a flush that failed after noting left its changes behind
    deleted = set(session.deleted)
    created: list[_Noted] = []
    reads: list[tuple[str, InstanceState[Any], list[str] | None, list[str]]] = []  # action, state, keys, to read
    for obj in session.new:
        if isinstance(obj, Model) and is_change_logged(type(obj)):
            created.append(_Noted("created", sa_inspect(obj), None, None))
    for obj in deleted:
        if isinstance(obj, Model) and is_change_logged(type(obj)):
            reads.append(("deleted", sa_inspect(obj), None, _columns(type(obj))))
    for obj in session.dirty:
        if not isinstance(obj, Model) or not is_change_logged(type(obj)) or obj in deleted:
            continue
        model = type(obj)
        state: InstanceState[Any] = sa_inspect(obj)
        changed = _changed_columns(model, state)
        left_out = _unrecorded(model)
        keys = [key for key in changed if key not in left_out]
        flip = "is_deleted" in changed and is_soft_delete(model)
        if keys or flip:
            reads.append(("flip" if flip else "updated", state, keys, [*keys, "is_deleted"] if flip else keys))
    saved = _load_saved(session, [(state, wanted) for _, state, _, wanted in reads])
    noted = list(created)
    for (action, state, keys, _), values in zip(reads, saved, strict=True):
        if action == "flip":
            now = bool(state.dict.get("is_deleted"))
            was = values.pop("is_deleted", None)
            if was is not None and bool(was) == now:  # set to what it already was (an expired row): no flip
                action = "updated"
                if not keys:
                    continue
            else:
                action = "soft_deleted" if now else "restored"
        noted.append(_Noted(action, state, keys, values))
    if not noted:
        return
    if ctx is None:
        raise MissingContextError(f"Writing a {noted[0].state.class_.__name__} needs a Bast context")
    session.info[NOTED] = (ctx, noted)


def _load_saved(session: Session, wanted: list[tuple[InstanceState[Any], list[str]]]) -> list[dict[str, Any]]:
    """The saved values of the columns each saved row wants: from memory where they are there, the rest read with
    one SELECT per model (an `IN` list, `READ_CHUNK` rows at a time). A row gone since it was loaded keeps only those
    in memory: its flush fails anyway."""
    found: list[dict[str, Any]] = []
    missing: dict[type[Model], dict[Any, list[str]]] = {}
    for state, keys in wanted:
        values: dict[str, Any] = {}
        for key in keys:
            history = state.attrs[key].history
            if history.deleted:
                values[key] = history.deleted[0]
            elif history.unchanged:
                values[key] = history.unchanged[0]
            elif state.key is not None:
                missing.setdefault(state.class_, {}).setdefault(state.key[1][0], []).append(key)
        found.append(values)
    loaded: dict[tuple[type[Model], Any], dict[str, Any]] = {}
    for model, by_id in missing.items():
        table = model.__table__
        names = list(dict.fromkeys(key for keys in by_id.values() for key in keys))
        ids = list(by_id)
        for start in range(0, len(ids), READ_CHUNK):
            chunk = ids[start : start + READ_CHUNK]
            with session.no_autoflush:
                rows = session.execute(select(table.c.id, *(table.c[name] for name in names)).where(table.c.id.in_(chunk)))
            for row in rows:
                loaded[(model, row[0])] = dict(zip(names, row[1:], strict=True))
    if loaded:
        for (state, keys), values in zip(wanted, found, strict=True):
            if state.key is None:
                continue
            row = loaded.get((state.class_, state.key[1][0]))
            if row is not None:
                values.update({key: row[key] for key in keys if key not in values and key in row})
    return [{key: values[key] for key in keys if key in values} for (_, keys), values in zip(wanted, found, strict=True)]


def write_noted(session: Session, flush_context: UOWTransaction) -> None:
    """Write the entries of the changes `note_changes` noted for this flush, on its own connection."""
    pending: tuple[Context, list[_Noted]] | None = session.info.pop(NOTED, None)
    if pending is None:
        return
    ctx, noted = pending
    if _writer is None:
        raise ConfigurationError("ChangeLogged models need the audit feature (bast.change_log is not loaded)")
    model, rows_of = _writer
    changes = [_change(ctx, item) for item in noted]
    rows = rows_of(ctx, changes)
    if not rows:
        return
    for row in rows:  # this insert never passes the flush's own check
        check_row(model, row)
    session.connection().execute(insert(model.__table__), rows)
    for row in rows:
        log_entry(row)


def _change(ctx: Context, item: _Noted) -> Change:
    state = item.state
    model: type[Model] = state.class_
    target_id = state.key[1][0] if state.key is not None else state.dict.get("id")
    after: dict[str, Any] | None = None
    if item.action != "deleted":
        if item.keys is None:
            after = {key: state.dict[key] for key in _columns(model) if key in state.dict}
        else:  # a column set to a SQL expression is expired by the flush: its value is the database's
            after = {key: state.dict[key] if key in state.dict else COMPUTED for key in item.keys}
    organization_id = ctx.organization_id if model.__bast__.tenant else None  # the flush checked the row is in it
    return Change(item.action, model, target_id, organization_id, item.before, after)


def _forget(session: Session, previous_transaction: SessionTransaction) -> None:
    session.info.pop(NOTED, None)


event.listen(BastSession, "after_flush", write_noted)
event.listen(BastSession, "after_soft_rollback", _forget)
