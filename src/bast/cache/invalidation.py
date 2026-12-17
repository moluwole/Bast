"""Invalidating model tags when a context writes the models, once it commits.

Listeners on `BastSession` note what a context's session writes, in `Context.invalidates` as
`(organization segment, tag)` pairs (segment None: across organizations):

- a flushed insert, update or delete of a tenant row: the model's tag (its plural) in the row's organization;
- of a global model's row: the model's tag across organizations (every organization may hold an entry on it);
- a delete of a row whose model others reference with `on_delete` (`ModelInfo.referrers`): each set_null or
  cascade referrer's tag too, and the cascade's own referrers' in turn, since the action changes their rows
  without the session writing them: in the parent's organization for a tenant child of a tenant parent,
  across organizations otherwise;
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
    deleted = session.deleted
    for obj in written:
        model: type[Any] = type(obj)  # pyright: ignore[reportUnknownVariableType]
        if not is_model_class(model):
            continue
        segment: str | None = None
        if model.__bast__.tenant:
            org = getattr(obj, "organization_id", None)
            segment = None if org is None else str(org)
        ctx.invalidates.add((segment, _tag_of(model)))
        if model.__bast__.referrers and obj in deleted:
            _invalidate_referrers(ctx, model, segment, set())


def _invalidate_referrers(ctx: Any, model: type[Any], segment: str | None, seen: set[type[Any]]) -> None:
    """The tags of the models whose rows deleting a `model` row in `segment` changes through `on_delete`."""
    seen.add(model)
    for referrer in model.__bast__.referrers:
        child = referrer.model
        if not child.__bast__.mapped or referrer.action == "restrict":
            continue
        child_segment = segment if child.__bast__.tenant else None
        ctx.invalidates.add((child_segment, _tag_of(child)))
        if referrer.action == "cascade" and child not in seen:
            _invalidate_referrers(ctx, child, child_segment, seen)


def _do_orm_execute(state: ORMExecuteState) -> None:
    if not (state.is_insert or state.is_update or state.is_delete):
        return
    ctx = _owning(state.session)
    if ctx is None:
        return
    mapper = state.bind_mapper
    if mapper is not None and is_model_class(mapper.class_):
        ctx.invalidates.add((None, _tag_of(mapper.class_)))
