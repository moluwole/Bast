"""Saving, deleting and loading relations of model instances, always in the current `Context`.

A tenant model's instance belongs to exactly one organization: a new one takes
the context's organization, an existing one can only be saved or deleted from
its own organization, and its `organization_id` never changes. Every
belongs-to id it holds must point at a record in the same organization.
"""

from typing import TYPE_CHECKING, Any

from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import InstanceState

from bast.context import Context, current_context
from bast.errors import ConfigurationError, InvalidInput, PolicyDenied

if TYPE_CHECKING:
    from bast.models.base import Model


async def save(obj: "Model") -> None:
    """Insert or update `obj` and flush it, so generated values (`id`, timestamps) are set."""
    ctx = current_context()
    state: InstanceState[Any] = sa_inspect(obj)
    if not type(obj).__bast__.global_model:
        org = _check_organization(ctx, obj, state)
        if state.key is None and state.dict.get("organization_id") is None:
            setattr(obj, "organization_id", org)  # noqa: B010  (not declared on every model)
    await _check_references(ctx, obj, state)
    ctx.session.add(obj)
    await _flush(ctx, type(obj).__name__)


async def delete(obj: "Model") -> None:
    """Delete a saved `obj`."""
    ctx = current_context()
    state: InstanceState[Any] = sa_inspect(obj)
    if not type(obj).__bast__.global_model:
        _check_organization(ctx, obj, state)
    if state.key is None:
        raise InvalidInput(f"This {type(obj).__name__} has not been saved, so it cannot be deleted")
    await ctx.session.delete(obj)
    await _flush(ctx, type(obj).__name__)


async def related(obj: "Model", name: str) -> Any:
    """Load a relation through the scoped query API.

    A belongs-to gives the related instance (or None); a has-many gives a list.
    """
    info = type(obj).__bast__
    relation = info.relations.get(name)
    if relation is None:
        raise InvalidInput(
            f"{type(obj).__name__} has no relation {name!r}", details={name: "Unknown relation"}
        )
    target = relation.target
    if target is None:
        raise ConfigurationError("Models are not configured yet; call bast.models.registry.configure()")
    if relation.kind == "belongs_to":
        assert relation.column is not None
        target_id = getattr(obj, relation.column)
        if target_id is None:
            return None
        return await target.query().where(id=target_id).first()
    assert relation.remote_column is not None
    own_id = getattr(obj, "id", None)
    if own_id is None:
        return []
    return await target.query().where(**{relation.remote_column: own_id}).get()


# --- checks -------------------------------------------------------------------------------------


def _check_organization(ctx: Context, obj: "Model", state: InstanceState[Any]) -> int:
    """The context's organization, if `obj` may be written in it; otherwise PolicyDenied."""
    name = type(obj).__name__
    org = ctx.organization_id
    if org is None:
        raise PolicyDenied(f"A {name} belongs to an organization, and this context has none")
    current = state.dict.get("organization_id")
    if state.key is None:
        allowed = current is None or current == org
    else:
        history = state.attrs["organization_id"].history
        original = (history.deleted or history.unchanged or (None,))[0]
        allowed = original == org and current == org
    if not allowed:
        raise PolicyDenied(f"This {name} belongs to another organization or cannot be moved to one")
    return org


async def _check_references(ctx: Context, obj: "Model", state: InstanceState[Any]) -> None:
    """Every belongs-to must point at a saved record; tenant targets must be in this organization."""
    for relation in type(obj).__bast__.relations.values():
        if relation.kind != "belongs_to":
            continue
        assert relation.column is not None
        target = relation.target
        if target is None:
            raise ConfigurationError("Models are not configured yet; call bast.models.registry.configure()")
        if relation.name in state.dict:  # a related instance was assigned instead of an id
            assigned = state.dict[relation.name]
            if assigned is not None:
                assigned_state: InstanceState[Any] = sa_inspect(assigned)
                if assigned_state.key is None or assigned_state.modified:
                    raise InvalidInput(
                        f"Save the {target.__name__} before assigning it to {relation.name}",
                        details={relation.name: f"Unsaved {target.__name__}"},
                    )
                setattr(obj, relation.column, assigned_state.dict.get("id"))
        target_id = state.dict.get(relation.column)
        if target_id is None or target.__bast__.global_model:
            continue
        table = target.__table__
        found = await ctx.session.scalar(
            select(table.c.id).where(table.c.id == target_id, table.c.organization_id == ctx.organization_id)
        )
        if found is None:
            raise InvalidInput(
                f"{relation.column}: no {target.__name__} with id {target_id}",
                details={relation.column: f"No {target.__name__} with this id"},
            )


async def _flush(ctx: Context, name: str) -> None:
    try:
        await ctx.session.flush()
    except IntegrityError as exc:
        raise InvalidInput(
            f"This {name} conflicts with existing data or is missing a required value"
        ) from exc
