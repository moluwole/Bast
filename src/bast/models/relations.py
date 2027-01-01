"""Filters through a relation (17tnw2bvq8w): what `where(notebook=Notebook.where(...))` keeps until the query runs.

    Note.where(notebook=Notebook.where(name="Home"))      # belongs-to: the notebook matches
    Notebook.where(notes=Note.where(pinned=True))         # has-many: at least one such note; each notebook once

The related side is a `Query` of the other model. It becomes SQL when the outer query runs, in that query's context,
from its own `Query._scoped_conditions`: the organization filter, the deleted rows it leaves out, the actor's policy
scopes, then its filters. So a filter never tells a caller about a related row they could not read, at any depth. That
is the only way a related SELECT is built here.

The SQL is `key IN (SELECT key FROM related WHERE ...)`: no join, so no record comes back twice, and nothing to alias
when a model is linked to itself. `correlate(None)` says that it never refers to the statement around it; SQLAlchemy would
not correlate a SELECT of one table anyway. A has-many's empty links are left out, so its `NOT` would be right too.

A related model that is global but whose rows belong to an organization (`Membership`, `Invitation`, an app's own:
`extensions.organization_column`) has no organization filter of its own. Reached from an organization's model, it is held to
the context's organization. Reached from a global model, the related query must filter the organization itself, as
`update()` and `for_update()` need, unless the link is that organization.

`bast.models.related_sort` reads the related rows of a sort through the same functions.

Framework-internal: apps pass a query to `where()` or `bast.Q`.
"""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import Column, ColumnElement, Select, and_, false, or_, select
from sqlalchemy.sql import visitors

from bast.errors import ConfigurationError

if TYPE_CHECKING:
    from bast._context import Context
    from bast.models.base import Model, Relation
    from bast.models.query import Query

type Condition = ColumnElement[bool] | RelatedFilter | ConditionGroup
"""One condition of a query: SQL already, or one that needs the context to become SQL."""


@dataclass(frozen=True, slots=True, eq=False)
class ConditionGroup:
    """A `bast.Q` group that holds a relation filter somewhere (any other group is one SQL condition)."""

    operator: Literal["and", "or"]
    parts: tuple[Condition, ...]


@dataclass(frozen=True, slots=True, eq=False)
class RelatedFilter:
    """`where(<relation>=query)` on `model`. Build one with `related_filter`, which checks it."""

    model: "type[Model]"
    relation: "Relation"
    query: "Query[Any]"


def related_filter(model: "type[Model]", relation: "Relation", query: "Query[Any]") -> RelatedFilter:
    """The filter of `model` by `query` through `relation`; `ConfigurationError` for a query it cannot take."""
    check_related(model, relation, query)
    return RelatedFilter(model, relation, query)


def check_related(model: "type[Model]", relation: "Relation", query: "Query[Any]") -> None:
    """`ConfigurationError` unless `query` can say which records of `relation` are meant: one of the related model, of
    filters only, naming no hidden field, and held to one organization where nothing else holds it."""
    where = f"{model.__name__}.{relation.name}"
    target = target_of(relation)
    if query.model is not target:
        raise ConfigurationError(f"{where} is a {target.__name__}: pass a query of {target.__name__}, not of {query.model.__name__}")
    extra = query._beyond_filters()  # pyright: ignore[reportPrivateUsage]
    if extra is not None:
        raise ConfigurationError(f"{where}: a related query takes filters only, not {extra}()")
    _refuse_hidden(query)
    refuse_unheld(where, model, relation, query)


def group_of(operator: Literal["and", "or"], parts: Sequence[Condition]) -> Condition:
    """`parts` joined: one SQL condition when every part is one, else a `ConditionGroup`."""
    plain = [part for part in parts if isinstance(part, ColumnElement)]
    if len(plain) < len(parts):
        return ConditionGroup(operator, tuple(parts))
    return or_(*plain) if operator == "or" else and_(*plain)


def build_condition(condition: Condition, ctx: "Context", *, derived: bool = False) -> ColumnElement[bool]:
    """`condition` as SQL in `ctx`. `derived` reads each related SELECT through a derived table: MySQL refuses an
    UPDATE whose subquery reads the table it writes (error 1093), unless a derived table stands between them."""
    if isinstance(condition, ColumnElement):
        return condition
    if isinstance(condition, ConditionGroup):
        parts = [build_condition(part, ctx, derived=derived) for part in condition.parts]
        return or_(*parts) if condition.operator == "or" else and_(*parts)
    own, keys = _keys(condition, ctx)
    if derived:
        table = keys.subquery()
        keys = select(*table.c)
    return own.in_(keys)


def reaches_related(condition: Condition) -> bool:
    """Whether `condition` filters through a relation (a group only exists when it does)."""
    return not isinstance(condition, ColumnElement)


def _keys(condition: RelatedFilter, ctx: "Context") -> tuple[Column[Any], Select[Any]]:
    """The column of the filtered model, and the SELECT of the values it may have."""
    relation = condition.relation
    table = target_of(relation).__table__
    scoped = scoped_rows(condition.model, condition.query, ctx)
    if relation.kind == "belongs_to":
        assert relation.column is not None
        return condition.model.__table__.c[relation.column], select(table.c.id).where(*scoped).correlate(None)
    assert relation.remote_column is not None
    link = table.c[relation.remote_column]
    if link.nullable:
        scoped.append(link.is_not(None))
    return condition.model.__table__.c.id, select(link).where(*scoped).correlate(None)


def scoped_rows(model: "type[Model]", query: "Query[Any]", ctx: "Context") -> list[ColumnElement[bool]]:
    """Everything a row of `query` must meet to be read through a relation of `model`, as SQL."""
    scoped = query._scoped_conditions(ctx)  # pyright: ignore[reportPrivateUsage]
    owned_by = _owned_by(query.model)
    if owned_by is not None and model.__bast__.tenant:
        org = ctx.organization_id
        scoped.append(false() if org is None else query.model.__table__.c[owned_by] == org)
    return scoped


def target_of(relation: "Relation") -> "type[Model]":
    assert relation.target is not None  # set by registry.configure(), without which there is no table to query
    return relation.target


def _owned_by(target: "type[Model]") -> str | None:
    """The column tying each row of a global model to an organization, or None."""
    from bast.models.extensions import organization_column

    return None if target.__bast__.tenant else organization_column(target)


def _refuse_hidden(query: "Query[Any]") -> None:
    """A hidden field's value could be found out one filter at a time, so none is used across a relation. A related
    query inside this one was checked when it was built."""
    from bast._redaction import _hidden_names_of  # pyright: ignore[reportPrivateUsage]

    table = query.model.__table__
    hidden = _hidden_names_of(query.model)
    if not hidden:
        return
    for condition in _sql_parts(query._conditions):  # pyright: ignore[reportPrivateUsage]
        for element in visitors.iterate(condition):
            if isinstance(element, Column) and element.table is table and element.name in hidden:
                use = ", use only_deleted() or with_deleted()" if element.name == "is_deleted" else ""
                raise ConfigurationError(
                    f"{query.model.__name__}.{element.name} is hidden: a filter through a relation cannot use it{use}"
                )


def _sql_parts(conditions: Sequence[Condition]) -> Iterator[ColumnElement[bool]]:
    for condition in conditions:
        if isinstance(condition, ConditionGroup):
            yield from _sql_parts(condition.parts)
        elif isinstance(condition, ColumnElement):
            yield condition


def refuse_unheld(
    where: str, model: "type[Model]", relation: "Relation", query: "Query[Any]", said: str | None = None
) -> None:
    """`ConfigurationError` when nothing holds the rows `query` reads to one organization. `said`: what `where` cannot
    do, when the app has no query to filter."""
    from bast.models.bulk import holds_to_one_organization

    owned_by = _owned_by(query.model)
    if owned_by is None or model.__bast__.tenant or relation.remote_column == owned_by:
        return
    if not holds_to_one_organization(query, owned_by):
        raise ConfigurationError(
            f"{query.model.__name__} rows belong to an organization through {owned_by}, and a global model gets no "
            f"organization filter: {where} {said or f'needs the related query to filter {owned_by}'}"
        )
