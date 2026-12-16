"""ON DELETE on a belongs-to (`field(on_delete="set_null" | "cascade" | "restrict")`).

The belongs-to's foreign key carries the clause (`registry.configure`, with `SQL_ON_DELETE`). Where the
database cannot hold it, the DDL leaves it out: SQL Server refuses two SET NULL or CASCADE keys from one table
to the same table, and any self-reference with one (error 1785), and has no RESTRICT; Oracle has no RESTRICT.
On those, and on SQLite (whose foreign keys Bast does not enforce), Bast runs the action itself when a model is
deleted (`EMULATED_ON_DELETE`), from `ModelInfo.referrers`: every belongs-to with an action that targets it.

Three steps, all in the flush:

- `run_delete_actions`, at the end of `persistence._before_flush` (once every check passed), records the plan:
  the deleted rows of the models that have referrers. It changes nothing.
- On `EMULATED_ON_DELETE` dialects `emulate_delete_actions`, each Bast model's `before_delete`, runs the action just before the model's DELETE,
  with plain table statements on the flush's own connection (no ORM, no scoped query, so no flush recursion
  and no organization filter, as the database's own action): set_null nulls the column, cascade deletes the
  children after acting on their own referrers, restrict does nothing (SQL Server's NO ACTION refuses the
  parent's DELETE; SQLite enforces nothing). Ids go in chunks within the dialect's bind-parameter budget. A
  refused statement is a refused statement of the flush itself: the flush rolls the transaction back and the
  session must be rolled back before reuse.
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
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import Connection, ForeignKeyConstraint, delete, select, update
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import InstanceState, Session, UOWTransaction, object_session
from sqlalchemy.orm.attributes import set_committed_value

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


BAST_ON_DELETE: Final = "bast_on_delete"
"""`ForeignKeyConstraint.info` key: set on the belongs-to keys with an `on_delete` that `registry.configure` builds."""


def is_bast_on_delete_key(element: ForeignKeyConstraint) -> bool:
    """Whether `element` is the foreign key of a Bast belongs-to with an `on_delete`: marked so in its `info`
    (the model's own constraint, in `create_all`), or joining the same table, column and target table as a
    mapped belongs-to that declares one (a migration's `op.create_table` or `op.create_foreign_key`, whose
    constraint is built from the revision and carries no `info`). Any other key is the app's own."""
    if element.info.get(BAST_ON_DELETE):
        return True
    table = getattr(element, "table", None)
    if table is None or len(element.column_keys) != 1:
        return False
    target = str(element.elements[0].target_fullname).split(".")[-2]
    return (str(table.name), str(element.column_keys[0]), target) in _declared_on_delete_keys()


def _declared_on_delete_keys() -> set[tuple[str, str, str]]:
    from bast.models import registry  # lazy: the registry imports this module

    keys: set[tuple[str, str, str]] = set()
    for model in registry.models.values():
        if not model.__bast__.mapped:
            continue
        for relation in model.__bast__.relations.values():
            if relation.kind == "belongs_to" and relation.on_delete is not None and relation.target is not None:
                assert relation.column is not None
                keys.add((model.__table__.name, relation.column, relation.target.__table__.name))
    return keys


@compiles(ForeignKeyConstraint, "mssql")
def _mssql_foreign_key(element: ForeignKeyConstraint, compiler: Any, **kw: Any) -> str:
    """SQL Server: a Bast belongs-to's key gets no ON DELETE at all (NO ACTION); Bast runs the action in the
    flush. The app's own keys keep theirs."""
    if element.ondelete is None or not is_bast_on_delete_key(element):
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
    deleted: "dict[type[Model], set[Any]]"  # every row deleted: the flush's own, then the emulated cascade's
    pending: "dict[type[Model], list[Any]]" = field(default_factory=dict["type[Model]", list[Any]])


def run_delete_actions(session: Session) -> None:
    """Record the plan of the `on_delete` actions of the models deleted in this flush (see the module
    docstring). It changes no instance and sends nothing. Sync: it runs at the end of `before_flush`, once
    every check of the flush has passed."""
    session.info.pop(_PLAN_KEY, None)  # left by a flush that failed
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
    session.info[_PLAN_KEY] = _Plan(
        chunk=max(1, min(_CHUNK, bind_parameter_budget(dialect))),
        visited=visited,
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


def _chunks(ids: list[Any], size: int) -> Iterator[list[Any]]:
    for start in range(0, len(ids), size):
        yield ids[start : start + size]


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
