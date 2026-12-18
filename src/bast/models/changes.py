"""The models layer of the change log (`bast.change_log`, the `audit` feature): append-only models, and recording the
changes of models that opt in (`ChangeLogged`).

An append-only model (`_bast_append_only = True`, `bast.change_log.ChangeEntry`) is never changed or deleted once saved
by any Bast session: a flush that would update or delete one is refused before anything is written, however the change
got into the session (an attribute set by hand and autoflushed, a session delete).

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
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar, Final

from sqlalchemy import event, insert, select
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import InstanceState, Session, SessionTransaction, UOWTransaction

from bast._context import Context
from bast.database.engine import BastSession
from bast.errors import ConfigurationError, MissingContextError
from bast.models.base import Model
from bast.models.soft_delete import is_soft_delete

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


def is_append_only(model: type[Model]) -> bool:
    """Whether `model`'s saved rows are never changed or deleted (`_bast_append_only`)."""
    return bool(getattr(model, "_bast_append_only", False))


class AppendOnly(Model, abstract=True):
    """A model whose saved rows are never changed or deleted: `save()` of a saved row and `delete()` raise
    `ConfigurationError`, and so does a flush that would update or delete one."""

    _bast_append_only: ClassVar[bool] = True

    async def save(self) -> None:
        """Insert this new row; a saved one is never written again (`ConfigurationError`)."""
        if is_saved(self):
            raise _refusal(type(self))
        await super().save()

    async def delete(self) -> None:
        """Always refused (`ConfigurationError`)."""
        raise _refusal(type(self))


def _refuse_append_only_changes(session: Session, flush_context: UOWTransaction, instances: Any) -> None:
    for obj in session.deleted:
        if isinstance(obj, Model) and is_append_only(type(obj)):
            raise _refusal(type(obj))
    for obj in session.dirty:
        if isinstance(obj, Model) and is_append_only(type(obj)) and session.is_modified(obj):
            raise _refusal(type(obj))


event.listen(BastSession, "before_flush", _refuse_append_only_changes)


def is_change_logged(model: type[Model]) -> bool:
    """Whether `model`'s rows are recorded in the change log (`ChangeLogged`)."""
    return bool(getattr(model, "_bast_change_logged", False))


class ChangeLogged(Model, abstract=True):
    """A model whose every created, changed and deleted row is recorded in the change log (`bast.change_log`, the
    `audit` feature), in the transaction of the change: see the module docstring. An append-only model cannot opt in."""

    _bast_change_logged: ClassVar[bool] = True

    def __init_subclass__(cls, **kwargs: Any) -> None:
        if is_append_only(cls):
            raise ConfigurationError(f"{cls.__name__} is append-only: it cannot also be ChangeLogged")
        super().__init_subclass__(**kwargs)


@dataclass
class _Noted:
    action: str
    state: InstanceState[Any]
    keys: list[str] | None
    """The changed columns of an update; None: every column (a new or deleted row)."""
    before: dict[str, Any] | None


def _columns(model: type[Model]) -> list[str]:
    return [key for key in model.__table__.c.keys() if key not in UNRECORDED]


def note_changes(session: Session, ctx: Context | None) -> None:
    """Note every row of a `ChangeLogged` model the flush is about to write, with its saved values (see the module
    docstring). Run once every check let the flush through."""
    session.info.pop(NOTED, None)  # a flush that failed after noting left its changes behind
    noted: list[_Noted] = []
    deleted = set(session.deleted)
    for obj in session.new:
        if isinstance(obj, Model) and is_change_logged(type(obj)):
            noted.append(_Noted("created", sa_inspect(obj), None, None))
    for obj in deleted:
        if isinstance(obj, Model) and is_change_logged(type(obj)):
            state: InstanceState[Any] = sa_inspect(obj)
            noted.append(_Noted("deleted", state, None, _saved(session, state, _columns(type(obj)))))
    for obj in session.dirty:
        if not isinstance(obj, Model) or not is_change_logged(type(obj)) or obj in deleted:
            continue
        state = sa_inspect(obj)
        columns = set(type(obj).__table__.c.keys())
        changed = [attr.key for attr in state.attrs if attr.key in columns and attr.history.has_changes()]
        action = "updated"
        if "is_deleted" in changed and is_soft_delete(type(obj)):
            action = "soft_deleted" if state.dict.get("is_deleted") else "restored"
        keys = [key for key in changed if key not in UNRECORDED]
        if keys or action != "updated":
            noted.append(_Noted(action, state, keys, _saved(session, state, keys)))
    if not noted:
        return
    if ctx is None:
        raise MissingContextError(f"Writing a {noted[0].state.class_.__name__} needs a Bast context")
    session.info[NOTED] = (ctx, noted)


def _saved(session: Session, state: InstanceState[Any], keys: Sequence[str]) -> dict[str, Any]:
    """The saved values of `keys` of a saved row: from memory where they are there, the rest read in one SELECT
    (a row gone since it was loaded keeps only those in memory: its flush fails anyway)."""
    values: dict[str, Any] = {}
    missing: list[str] = []
    for key in keys:
        history = state.attrs[key].history
        if history.deleted:
            values[key] = history.deleted[0]
        elif history.unchanged:
            values[key] = history.unchanged[0]
        else:
            missing.append(key)
    if missing and state.key is not None:
        table = state.class_.__table__
        with session.no_autoflush:
            row = session.execute(select(*(table.c[key] for key in missing)).where(table.c.id == state.key[1][0])).one_or_none()
        if row is not None:
            values.update(zip(missing, row, strict=True))
    return {key: values[key] for key in keys if key in values}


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
    session.connection().execute(insert(model.__table__), rows)
    for row in rows:
        log_entry(row)


def _change(ctx: Context, item: _Noted) -> Change:
    state = item.state
    model: type[Model] = state.class_
    target_id = state.key[1][0] if state.key is not None else state.dict.get("id")
    after: dict[str, Any] | None = None
    if item.action != "deleted":
        keys = _columns(model) if item.keys is None else item.keys
        after = {key: state.dict[key] for key in keys if key in state.dict}
    organization_id = ctx.organization_id if model.__bast__.tenant else None  # the flush checked the row is in it
    return Change(item.action, model, target_id, organization_id, item.before, after)


def _forget(session: Session, previous_transaction: SessionTransaction) -> None:
    session.info.pop(NOTED, None)


event.listen(BastSession, "after_flush", write_noted)
event.listen(BastSession, "after_soft_rollback", _forget)
