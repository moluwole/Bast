"""ON DELETE on a belongs-to (`field(on_delete="set_null" | "cascade" | "restrict")`).

The belongs-to's foreign key carries the clause (`registry.configure`, with `SQL_ON_DELETE`). Where the
database cannot hold it, the DDL leaves it out. SQL Server refuses two SET NULL or CASCADE keys from one table
to the same table, and any self-reference with one (error 1785), and has no RESTRICT: there no foreign key gets
an ON DELETE, the app's own included. Oracle has no RESTRICT: it is left out of every key.
On those, and on SQLite (whose foreign keys Bast leaves off), Bast runs the action itself when a model is
deleted (`EMULATED_ON_DELETE`), from `ModelInfo.referrers`: every belongs-to with an action that targets it.

Four steps, all in the flush:

- `run_delete_actions`, at the end of `persistence._before_flush` (once every check passed), records the plan:
  the deleted rows of the models that have referrers (on SQLite, blockers too). It changes nothing.
- On `EMULATED_ON_DELETE` dialects `emulate_delete_actions`, each Bast model's `before_delete`, runs the action just before the model's DELETE,
  with plain table statements on the flush's own connection (no ORM, no scoped query, so no flush recursion
  and no organization filter, as the database's own action): set_null nulls the column, cascade deletes the
  children after acting on their own referrers, restrict does nothing (SQL Server's NO ACTION refuses the
  parent's DELETE; for SQLite, the next step). Ids go in chunks within the dialect's bind-parameter budget. A
  refused statement is a refused statement of the flush itself: the flush rolls the transaction back and the
  session must be rolled back before reuse.
- On `UNENFORCED_FOREIGN_KEYS` dialects (SQLite) `refuse_referenced_deletes` (`after_flush`) refuses the flush when a
  row still points at a deleted one through a foreign key with no ON DELETE or RESTRICT (`ModelInfo.blockers`:
  belongs-tos and `organization_id`). At the end, not before each DELETE: what the same flush deleted or moved is no
  longer in the way, so nothing has to be left out of the query. The rows an emulated cascade deletes are checked
  right after their DELETE instead, as SQL Server does, so the two give the same answer when one cascaded row points
  at another.
- `fix_up_after_flush` (`after_flush_postexec`), once the flush succeeded, fixes up the instances in the
  session, new ones included: a set_null child whose reference is a deleted row reads None (as committed state,
  no I/O), and a cascaded child leaves the session. It reaches what the emulation deleted, and recursively what
  points at deleted rows through the instances in the session; on the databases that run the action
  themselves, a loaded descendant under a child that is not loaded is not reached. A refused flush leaves the
  session as it was.

Rows the action changes get no audit entry, no realtime event and no search-index update, as with the
database's own action.
"""

import copy
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import Connection, ForeignKeyConstraint, delete, literal, select, update
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import InstanceState, Session, UOWTransaction, object_session
from sqlalchemy.orm.attributes import set_committed_value

from bast.models.fields import OnDelete

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from bast.models.base import Model

SQL_ON_DELETE: Final[dict[str, str]] = {"set_null": "SET NULL", "cascade": "CASCADE", "restrict": "RESTRICT"}
"""The foreign key's `ondelete` for each `on_delete` value."""

EMULATED_ON_DELETE: Final = frozenset({"sqlite", "mssql"})
"""The dialects on which the database does not run the action, so Bast runs it in the delete's flush."""

UNENFORCED_FOREIGN_KEYS: Final = frozenset({"sqlite"})
"""The dialects whose foreign keys refuse nothing in Bast, so Bast refuses a referenced delete itself."""


@dataclass(frozen=True)
class Referrer:
    """A belongs-to with an `on_delete` action that points at a model: `model.<column>` references it."""

    model: "type[Model]"
    column: str
    action: OnDelete


@dataclass(frozen=True)
class Blocker:
    """A foreign key that refuses deleting the row it points at while a row holds it (no ON DELETE, NO ACTION or
    RESTRICT): `model.<column>` references it. A belongs-to, or a tenant model's `organization_id`."""

    model: "type[Model]"
    column: str


def _without_on_delete(element: ForeignKeyConstraint, compiler: Any, **kw: Any) -> str:
    """The constraint compiled with no ON DELETE clause. A copy is compiled: the metadata's own constraint keeps
    its `ondelete`, so autogenerate and the other databases still see it."""
    bare = copy.copy(element)
    bare.ondelete = None
    return compiler.visit_foreign_key_constraint(bare, **kw)


@compiles(ForeignKeyConstraint, "mssql")
def _mssql_foreign_key(element: ForeignKeyConstraint, compiler: Any, **kw: Any) -> str:
    """SQL Server: no foreign key gets an ON DELETE (NO ACTION), Bast's or the app's own; Bast runs a
    belongs-to's action in the flush. Every key, because a migration's key carries nothing that says whose it
    is, and history is replayed against the models of the moment: a kept SET NULL or CASCADE can be refused
    (error 1785), and NO ACTION fails closed (the delete is refused, never widened)."""
    if element.ondelete is None:
        return compiler.visit_foreign_key_constraint(element, **kw)
    return _without_on_delete(element, compiler, **kw)


@compiles(ForeignKeyConstraint, "oracle")
def _oracle_foreign_key(element: ForeignKeyConstraint, compiler: Any, **kw: Any) -> str:
    """Oracle has SET NULL and CASCADE but no RESTRICT: NO ACTION (the default) refuses the delete the same way.
    Left out of every key, Bast's or not: Oracle cannot compile the keyword at all."""
    if element.ondelete is None or element.ondelete.upper() != "RESTRICT":
        return compiler.visit_foreign_key_constraint(element, **kw)
    return _without_on_delete(element, compiler, **kw)


_CHUNK: int = 1000
"""Ids per emulated statement, at most (the dialect's bind-parameter budget may lower it). Tests lower it."""

_PLAN_KEY: Final = "bast_on_delete_plan"
"""`session.info`: the flush's `_Plan`, recorded by `before_flush` and used up once the flush succeeds."""


@dataclass
class _Plan:
    """One flush's delete actions: what `before_flush` recorded, and what the emulation then deleted."""

    chunk: int
    visited: set[tuple[str, Any]]
    roots: "dict[type[Model], list[Any]]"  # the rows the flush itself deletes
    checked: bool  # the foreign keys refuse nothing, so Bast does (`UNENFORCED_FOREIGN_KEYS`)
    deleted: "dict[type[Model], set[Any]]"  # every row deleted: the flush's own, then the emulated cascade's
    pending: "dict[type[Model], list[Any]]" = field(default_factory=dict["type[Model]", list[Any]])


def run_delete_actions(session: Session) -> None:
    """Record the plan of the `on_delete` actions of the models deleted in this flush (see the module
    docstring). It changes no instance and sends nothing. Sync: it runs at the end of `before_flush`, once
    every check of the flush has passed."""
    session.info.pop(_PLAN_KEY, None)  # left by a flush that failed
    if not session.deleted:
        return
    from bast.database.dialect import dialect_name
    from bast.models.base import Model

    roots: dict[type[Model], list[Any]] = {}
    visited: set[tuple[str, Any]] = set()
    dialect = dialect_name(session)
    checked = dialect in UNENFORCED_FOREIGN_KEYS
    for obj in session.deleted:
        if not isinstance(obj, Model):
            continue
        state: InstanceState[Any] = sa_inspect(obj)
        if state.key is None:
            continue
        ident = state.key[1][0]
        visited.add((type(obj).__table__.name, ident))
        info = type(obj).__bast__
        if info.referrers or (checked and info.blockers):
            roots.setdefault(type(obj), []).append(ident)
    if not roots:
        return
    session.info[_PLAN_KEY] = _Plan(
        chunk=_chunk_size(dialect),
        visited=visited,
        roots=dict(roots),
        checked=checked,
        deleted={model: set(ids) for model, ids in roots.items()},
        pending=roots if dialect in EMULATED_ON_DELETE else {},
    )


def emulate_delete_actions(mapper: Any, connection: Connection, target: "Model") -> None:
    """`before_delete` of every Bast model: on an emulated dialect, the first deleted instance of a model runs
    the actions for every row of that model deleted in this flush, on the flush's own connection, just before
    the model's DELETE. A refused statement fails the flush, which rolls the transaction back."""
    session = object_session(target)
    if session is None:
        return
    plan: _Plan | None = session.info.get(_PLAN_KEY)
    if plan is None:
        return
    ids = plan.pending.pop(type(target), None)
    if ids is not None:
        _emulate(plan, connection, type(target), ids)


def _emulate(plan: _Plan, connection: Connection, model: "type[Model]", ids: list[Any]) -> None:
    """Run the action of every referrer of `model` for its rows `ids` (being deleted), recording in the plan
    every row the cascade deletes."""
    for referrer in model.__bast__.referrers:
        child = referrer.model
        if not child.__bast__.mapped or referrer.action == "restrict":
            continue  # a referrer of a model forgotten since the last `configure()`; restrict: the database's
        column = referrer.column
        table = child.__table__
        if referrer.action == "set_null":
            for chunk in _chunks(ids, plan.chunk):
                connection.execute(update(table).where(table.c[column].in_(chunk)).values({column: None}))
            continue
        found: list[Any] = []
        for chunk in _chunks(ids, plan.chunk):
            found += connection.execute(select(table.c.id).where(table.c[column].in_(chunk))).scalars().all()
        found = list(dict.fromkeys(found))
        fresh = [ident for ident in found if (table.name, ident) not in plan.visited]
        if table.c[column].nullable:
            # A row already being deleted that points back here (cyclic data): unlink it first, or the database
            # would refuse deleting `ids` while it still references them. It is deleted in this flush anyway.
            back = [ident for ident in found if (table.name, ident) in plan.visited]
            for chunk in _chunks(back, plan.chunk):
                connection.execute(update(table).where(table.c.id.in_(chunk)).values({column: None}))
        if not fresh:
            continue
        plan.visited.update((table.name, ident) for ident in fresh)
        plan.deleted.setdefault(child, set()).update(fresh)
        _emulate(plan, connection, child, fresh)
        for chunk in _chunks(fresh, plan.chunk):
            connection.execute(delete(table).where(table.c.id.in_(chunk)))
        if plan.checked:  # here, where SQL Server's NO ACTION checks: a row the cascade has yet to reach refuses it
            _refuse_if_referenced(connection, child, fresh, plan.chunk)


@asynccontextmanager
async def delete_actions(session: "AsyncSession", model: "type[Model]", ids: list[Any]) -> AsyncGenerator[None]:
    """Around a plain DELETE statement of `model`'s rows `ids` (one that is no flush: the organization actions'
    cleanup of a removed member's membership), do what a flush would: before the block, run its referrers'
    `on_delete` actions where the database does not (`EMULATED_ON_DELETE`); after it, refuse rows that still point at
    a deleted one where the foreign keys do not (`UNENFORCED_FOREIGN_KEYS`). Where Bast runs the actions, an error or a
    cancellation in any of these steps, the block's own included, rolls the transaction back and leaves it failed, as
    a refused flush does: a caller that catches it cannot commit half of the delete. Instances already in the session
    are not fixed up."""
    from bast.database.dialect import dialect_name
    from bast.models.persistence import _fail_transaction  # pyright: ignore[reportPrivateUsage]  # lazy, as `_chunk_size`

    dialect = dialect_name(session)
    if not ids or dialect not in EMULATED_ON_DELETE:
        yield
        return
    plan = _Plan(
        chunk=_chunk_size(dialect),
        visited={(model.__table__.name, ident) for ident in ids},
        roots={model: ids},
        checked=dialect in UNENFORCED_FOREIGN_KEYS,
        deleted={model: set(ids)},
    )
    try:
        await session.run_sync(lambda sync: _emulate(plan, sync.connection(), model, ids))
        yield
        if plan.checked:
            await session.run_sync(lambda sync: _refuse_referenced(plan, sync.connection()))
    except BaseException as error:  # a cancellation too
        await session.run_sync(_fail_transaction, error)
        raise


def _chunk_size(dialect: str) -> int:
    from bast.models.persistence import bind_parameter_budget  # lazy: persistence imports the registry

    return max(1, min(_CHUNK, bind_parameter_budget(dialect)))


def _chunks(ids: list[Any], size: int) -> Iterator[list[Any]]:
    for start in range(0, len(ids), size):
        yield ids[start : start + size]


def refuse_referenced_deletes(session: Session, flush_context: UOWTransaction) -> None:
    """At the end of a flush on `UNENFORCED_FOREIGN_KEYS`, still inside its transaction: refuse it when a row points
    at a record it deleted (a row an emulated cascade deleted was checked then, `_emulate`). Every row the same flush deleted or moved is already gone or moved, so none of those counts.
    The first `after_flush` listener, so a refused flush records nothing (no event, change-log entry or cache tag)."""
    plan: _Plan | None = session.info.get(_PLAN_KEY)
    if plan is not None and plan.checked:
        _refuse_referenced(plan, session.connection())


def _refuse_referenced(plan: _Plan, connection: Connection) -> None:
    for model, ids in plan.roots.items():
        _refuse_if_referenced(connection, model, ids, plan.chunk)


def _refuse_if_referenced(connection: Connection, model: "type[Model]", ids: list[Any], chunk: int) -> None:
    """Raise what SQLite raises with its foreign keys on when a row points at one of `model`'s deleted rows `ids`
    through a key that refuses that (`ModelInfo.blockers`): one query per key and chunk, up to the first row found.
    Plain table reads: a row the caller may not see (another organization's, a soft-deleted one) counts, and the
    error names no table and no row."""
    for blocker in model.__bast__.blockers:
        if not blocker.model.__bast__.mapped:
            continue  # a model forgotten since the last `configure()`
        table = blocker.model.__table__
        for some in _chunks(ids, chunk):
            query = select(literal(1)).select_from(table).where(table.c[blocker.column].in_(some)).limit(1)
            if connection.execute(query).first() is not None:
                import sqlite3  # here: only an app on SQLite needs it

                refusal = sqlite3.IntegrityError("FOREIGN KEY constraint failed")
                refusal.sqlite_errorcode = sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY
                refusal.sqlite_errorname = "SQLITE_CONSTRAINT_FOREIGNKEY"
                raise IntegrityError(None, None, refusal)


def fix_up_after_flush(session: Session, flush_context: UOWTransaction) -> None:
    """After a successful flush, the instances in the session follow the database: a set_null child whose
    reference is a deleted row reads None (as committed state), and a cascaded child leaves the session,
    recursively through the instances in the session (on an emulated dialect also every row the emulation
    deleted). A refused flush never gets here, so it leaves the session as it was."""
    plan: _Plan | None = session.info.pop(_PLAN_KEY, None)
    if plan is None:
        return
    loaded: dict[type, list[Any]] = {}
    for obj in session.identity_map.values():
        loaded.setdefault(type(obj), []).append(obj)
    expunge: list[Any] = []
    for model, ids in plan.deleted.items():  # rows the emulation deleted, whatever points at them
        expunge += [obj for obj in loaded.get(model, ()) if _ident(obj) in ids]
    work = list(plan.deleted.items())
    while work:
        model, ids = work.pop()
        for referrer in model.__bast__.referrers:
            child = referrer.model
            if not child.__bast__.mapped or referrer.action == "restrict":
                continue
            column = referrer.column
            for obj in loaded.get(child, ()):
                if sa_inspect(obj).dict.get(column) not in ids:
                    continue
                if referrer.action == "set_null":
                    set_committed_value(obj, column, None)
                    relation = next(r.name for r in child.__bast__.relations.values() if r.column == column)
                    if relation in sa_inspect(obj).dict:
                        set_committed_value(obj, relation, None)
                    continue
                expunge.append(obj)
                ident = _ident(obj)
                gone = plan.deleted.setdefault(child, set())
                if ident is not None and ident not in gone:
                    gone.add(ident)
                    work.append((child, {ident}))
    for obj in expunge:
        if obj in session:
            session.expunge(obj)


def _ident(obj: Any) -> Any:
    identity = sa_inspect(obj).identity
    return None if identity is None else identity[0]
