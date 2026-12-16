"""ON DELETE on a belongs-to (`field(on_delete="set_null" | "cascade" | "restrict")`).

The belongs-to's foreign key carries the clause (`registry.configure`, with `SQL_ON_DELETE`). Where the
database cannot hold it, the DDL leaves it out: SQL Server refuses two SET NULL or CASCADE keys from one table
to the same table, and any self-reference with one (error 1785), and has no RESTRICT; Oracle has no RESTRICT.
On those, and on SQLite (whose foreign keys Bast does not enforce), Bast runs the action itself when a model is
deleted (`EMULATED_ON_DELETE`), from `ModelInfo.referrers`: every belongs-to with an action that targets it.

`run_delete_actions` runs in the flush (`persistence._before_flush`), after Bast's checks of the deletes:

- On every database it fixes up the children already loaded in the session: a set_null reference reads None
  (as committed state, no I/O), and a cascaded child is taken out of the session once the flush succeeds (at
  once if it has unsaved changes, which would otherwise be written to a row that is gone).
- On `EMULATED_ON_DELETE` dialects it runs the action with plain table statements on the flush's connection
  (no ORM, no scoped query, so no flush recursion and no organization filter, as the database's own action):
  set_null nulls the column, cascade deletes the children after acting on their own referrers, restrict does
  nothing (SQL Server's NO ACTION refuses the parent's DELETE; SQLite enforces nothing). Ids go in chunks
  within the dialect's bind-parameter budget. A refused statement fails the flush exactly as a refused row of
  the flush itself does: the transaction is rolled back and the session must be rolled back before reuse.

Rows the action changes get no audit entry, no realtime event and no search-index update, as with the
database's own action.
"""

import copy
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import Connection, ForeignKeyConstraint, delete, select, update
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import InstanceState, Session, UOWTransaction
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.util import safe_reraise

from bast.models.fields import OnDelete

if TYPE_CHECKING:
    from bast.models.base import Model

SQL_ON_DELETE: Final[dict[str, str]] = {"set_null": "SET NULL", "cascade": "CASCADE", "restrict": "RESTRICT"}
"""The foreign key's `ondelete` for each `on_delete` value."""

EMULATED_ON_DELETE: Final = frozenset({"sqlite", "mssql"})
"""The dialects on which the database does not run the action, so Bast runs it in the delete's flush."""


@dataclass(frozen=True)
class Referrer:
    """A belongs-to with an `on_delete` action that points at a model: `model.<column>` references it."""

    model: "type[Model]"
    column: str
    action: OnDelete


def _without_on_delete(element: ForeignKeyConstraint, compiler: Any, **kw: Any) -> str:
    """The constraint compiled with no ON DELETE clause. A copy is compiled: the metadata's own constraint keeps
    its `ondelete`, so autogenerate and the other databases still see it."""
    bare = copy.copy(element)
    bare.ondelete = None
    return compiler.visit_foreign_key_constraint(bare, **kw)


@compiles(ForeignKeyConstraint, "mssql")
def _mssql_foreign_key(element: ForeignKeyConstraint, compiler: Any, **kw: Any) -> str:
    """SQL Server: no ON DELETE at all (NO ACTION); Bast runs the action in the flush."""
    if element.ondelete is None:
        return compiler.visit_foreign_key_constraint(element, **kw)
    return _without_on_delete(element, compiler, **kw)


@compiles(ForeignKeyConstraint, "oracle")
def _oracle_foreign_key(element: ForeignKeyConstraint, compiler: Any, **kw: Any) -> str:
    """Oracle has SET NULL and CASCADE but no RESTRICT: NO ACTION (the default) refuses the delete the same way."""
    if element.ondelete is None or element.ondelete.upper() != "RESTRICT":
        return compiler.visit_foreign_key_constraint(element, **kw)
    return _without_on_delete(element, compiler, **kw)


_CHUNK: int = 1000
"""Ids per emulated statement, at most (the dialect's bind-parameter budget may lower it). Tests lower it."""

_EXPUNGE_KEY: Final = "bast_on_delete_expunge"
"""`session.info`: the cascaded children loaded in the session, taken out once the flush succeeds."""


@dataclass
class _Run:
    """One flush's delete actions."""

    session: Session
    emulate: bool
    chunk: int
    visited: set[tuple[str, Any]]
    connection: Connection | None = None
    loaded: dict[type, list[Any]] | None = None
    expunge: list[Any] = field(default_factory=list[Any])

    def instances(self, model: type) -> list[Any]:
        """The instances of `model` in the session's identity map (indexed once per flush)."""
        if self.loaded is None:
            self.loaded = {}
            for obj in self.session.identity_map.values():
                self.loaded.setdefault(type(obj), []).append(obj)
        return self.loaded.get(model, [])


def run_delete_actions(session: Session) -> None:
    """Run the `on_delete` actions of the models deleted in this flush (see the module docstring). Sync: it
    runs inside `before_flush`."""
    session.info.pop(_EXPUNGE_KEY, None)  # left by a flush that failed
    if not session.deleted:
        return
    from bast.models.base import Model

    roots: dict[type[Model], list[Any]] = {}
    visited: set[tuple[str, Any]] = set()
    for obj in session.deleted:
        if not isinstance(obj, Model):
            continue
        state: InstanceState[Any] = sa_inspect(obj)
        if state.key is None:
            continue
        ident = state.key[1][0]
        visited.add((type(obj).__table__.name, ident))
        if type(obj).__bast__.referrers:
            roots.setdefault(type(obj), []).append(ident)
    if not roots:
        return
    from bast.database.dialect import dialect_name
    from bast.models.persistence import bind_parameter_budget  # lazy: persistence imports the registry

    dialect = dialect_name(session)
    run = _Run(session, dialect in EMULATED_ON_DELETE, max(1, min(_CHUNK, bind_parameter_budget(dialect))), visited)
    if run.emulate:
        # The flush's own subtransaction, as `Session._flush` opens it: a refused statement rolls the whole
        # transaction back and leaves the session needing a rollback, like any refused row of the flush.
        transaction = session._autobegin_t()._begin()  # pyright: ignore[reportPrivateUsage]
        try:
            run.connection = session.connection()
            for model, ids in roots.items():
                _act(run, model, ids)
        except BaseException:
            with safe_reraise():
                transaction.rollback(_capture_exception=True)
        transaction.commit()
    else:
        for model, ids in roots.items():
            _act(run, model, ids)
    if run.expunge:
        session.info[_EXPUNGE_KEY] = run.expunge


def _act(run: _Run, model: "type[Model]", ids: list[Any]) -> None:
    """Act on every referrer of `model` for its rows `ids` (being deleted)."""
    wanted = set(ids)
    for referrer in model.__bast__.referrers:
        child = referrer.model
        if not child.__bast__.mapped or referrer.action == "restrict":
            continue  # a referrer of a model forgotten since the last `configure()`; restrict: the database's
        column = referrer.column
        table = child.__table__
        pointing = [
            obj
            for obj in run.instances(child)
            if obj not in run.session.deleted and sa_inspect(obj).dict.get(column) in wanted
        ]
        if referrer.action == "set_null":
            if run.connection is not None:
                for chunk in _chunks(ids, run.chunk):
                    run.connection.execute(update(table).where(table.c[column].in_(chunk)).values({column: None}))
            relation = next(r.name for r in child.__bast__.relations.values() if r.column == column)
            for obj in pointing:
                set_committed_value(obj, column, None)
                if relation in sa_inspect(obj).dict:
                    set_committed_value(obj, relation, None)
            continue
        # cascade
        if run.connection is None:
            found = [obj.id for obj in pointing]  # the loaded ones only: the database deletes the rest
        else:
            found: list[Any] = []
            for chunk in _chunks(ids, run.chunk):
                found += run.connection.execute(select(table.c.id).where(table.c[column].in_(chunk))).scalars().all()
        fresh = [ident for ident in dict.fromkeys(found) if (table.name, ident) not in run.visited]
        if run.connection is not None and table.c[column].nullable:
            # A row already being deleted that points back here (cyclic data): unlink it first, or the database
            # would refuse deleting `ids` while it still references them. It is deleted in this flush anyway.
            back = [ident for ident in dict.fromkeys(found) if (table.name, ident) in run.visited]
            for chunk in _chunks(back, run.chunk):
                run.connection.execute(update(table).where(table.c.id.in_(chunk)).values({column: None}))
        run.visited.update((table.name, ident) for ident in fresh)
        if not fresh:
            continue
        _act(run, child, fresh)
        if run.connection is not None:
            for chunk in _chunks(fresh, run.chunk):
                run.connection.execute(delete(table).where(table.c.id.in_(chunk)))
        gone = set(fresh)
        for obj in run.instances(child):
            if obj in run.session.deleted or sa_inspect(obj).identity is None:
                continue
            if sa_inspect(obj).identity[0] in gone:
                if run.session.is_modified(obj):
                    run.session.expunge(obj)  # its changes would be written to a row that is gone
                else:
                    run.expunge.append(obj)


def _chunks(ids: list[Any], size: int) -> Iterator[list[Any]]:
    for start in range(0, len(ids), size):
        yield ids[start : start + size]


def expunge_cascaded(session: Session, flush_context: UOWTransaction) -> None:
    """After a successful flush: take the cascaded children that were loaded out of the session."""
    cascaded: Iterable[Any] = session.info.pop(_EXPUNGE_KEY, ())
    for obj in cascaded:
        if obj in session:
            session.expunge(obj)
