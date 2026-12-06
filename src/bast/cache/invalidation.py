"""Invalidating model tags when a context writes the models, once it commits.

Listeners on `BastSession` note what a context's session writes, in `Context.invalidates` as
`(organization segment, tag)` pairs (segment None: across organizations):

- a flushed insert, update or delete of a tenant row: the model's tag (its plural) in the row's organization;
- of a global model's row: the model's tag across organizations (every organization may hold an entry on it);
- an ORM bulk `insert`/`update`/`delete` statement: its model's tag across organizations (which
  organizations' rows it touched is unknown).

`open_context` hands the pairs to `CacheRuntime.invalidate_written` after the context's transaction
committed, before the context returns, so whoever wrote reads their own write. A rollback invalidates
nothing. Raw SQL text is not attributed to a model: invalidate after it yourself (`cache.invalidate`, or an
action's `invalidates`).

The listeners are added once per process, the first time an app with the `cache` feature is built, and do
nothing while no cache is installed.
"""

from typing import Any

from sqlalchemy import event
from sqlalchemy.orm import ORMExecuteState, Session, UOWTransaction

from bast._lazy import is_model_class
from bast.hooks import get_hooks

_installed = False


def install_listeners() -> None:
    global _installed
    if _installed:
        return
    from bast.database.session import BastSession

    event.listen(BastSession, "after_flush", _after_flush)
    event.listen(BastSession, "do_orm_execute", _do_orm_execute)
    _installed = True


def _owning(session: Session) -> Any:
    if get_hooks().cache is None:
        return None
    from bast.database.session import owning_context

    return owning_context(session)


def _tag_of(model: type[Any]) -> str:
    return model.__bast__.plural


def _after_flush(session: Session, flush_context: UOWTransaction) -> None:
    ctx = _owning(session)
    if ctx is None:
        return
    written = [*session.new, *session.deleted, *(obj for obj in session.dirty if session.is_modified(obj))]
    for obj in written:
        model: type[Any] = type(obj)  # pyright: ignore[reportUnknownVariableType]
        if not is_model_class(model):
            continue
        if model.__bast__.tenant:
            org = getattr(obj, "organization_id", None)
            ctx.invalidates.add((None if org is None else str(org), _tag_of(model)))
        else:
            ctx.invalidates.add((None, _tag_of(model)))


def _do_orm_execute(state: ORMExecuteState) -> None:
    if not (state.is_insert or state.is_update or state.is_delete):
        return
    ctx = _owning(state.session)
    if ctx is None:
        return
    mapper = state.bind_mapper
    if mapper is not None and is_model_class(mapper.class_):
        ctx.invalidates.add((None, _tag_of(mapper.class_)))
