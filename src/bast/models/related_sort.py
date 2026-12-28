"""Sorting by related records (17tnw2bvq8w): what `order_by(Related(...))` keeps until the query runs.

    Note.query().order_by(Related("notebook", "name"))                               # a field of the parent
    Project.query().order_by(-Related("tasks", Count(), Task.where(done=False)))     # a total of its records
    Product.query().order_by(-Related("variants.stock_levels", Sum("quantity")))     # a total further away

It becomes one LEFT JOIN when the query runs, of a derived table with at most one row for each record: `SELECT id, name
FROM notebook WHERE ...`, or `SELECT project_id, COUNT(*) ... GROUP BY project_id`. So a sort never changes which records
come back, or how many times. Each model on the way is read as `bast.models.relations` reads one: the organization filter,
the deleted rows it leaves out, the actor's policy scopes, then the filters. A record the caller could not read is not in
the derived table, so it moves nothing and is in no cursor.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final, Literal

from sqlalchemy import Column, ColumnElement, Numeric, Subquery, func, literal_column, select, type_coerce

from bast.errors import ConfigurationError, FieldError, InvalidInput
from bast.models.fields import is_json_dict, literal_values
from bast.models.relations import check_related, refuse_unheld, scoped_rows, target_of

if TYPE_CHECKING:
    from bast._context import Context
    from bast.models.aggregate import Measure
    from bast.models.base import Model, Relation
    from bast.models.query import Query

_ORDERED: Final = (int, float, Decimal, str, date, datetime)
"""The types every supported database has a MIN and a MAX of (PostgreSQL has none of a boolean, nor, before 18, of a uuid)."""
_SUM_DIGITS: Final = 38
"""The most digits a sum read back from a cursor may have: SQL Server's limit, the lowest."""


class Related:
    """What `order_by()` sorts by when it is not a field of the model itself.

        Note.query().order_by(Related("notebook", "name"), "-id")
        Project.query().order_by(-Related("tasks", Count(), Task.where(done=False)))
        Product.query().order_by(-Related("variants.stock_levels", Sum("quantity")))

    `relation` names a relation, as `related()` takes it. A belongs-to takes the name of a field of the parent; a has-many
    takes a total, `Count()`, `Sum(field)`, `Min(field)` or `Max(field)`, and dots lead to one further away, through
    has-many relations only. `query`, a query of the last model, says which of its records count. `-Related(...)` sorts
    descending.

    A record with nothing to sort by comes last, ascending or descending: no parent, a parent the caller may not read, or
    no records for `Min` and `Max`. With no records, `Count` and `Sum` are 0. Every page reads all the related records the
    caller can see."""

    __slots__ = ("_relation", "_value", "_query", "_descending")

    def __init__(self, relation: str, value: "str | Measure", query: "Query[Any] | None" = None) -> None:
        from bast.models.aggregate import Measure  # an app that adds nothing up never loads it
        from bast.models.query import Query

        if not isinstance(relation, str):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError(f"Related takes the name of a relation, not {relation!r}")
        if not isinstance(value, str | Measure):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError(f"Related takes the name of a field, or a total such as Count(), not {value!r}")
        if query is not None and not isinstance(query, Query):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError(f"Related takes a query of the related model, not {query!r}")
        self._relation = relation
        self._value = value
        self._query = query
        self._descending = False

    def __neg__(self) -> "Related":
        opposite = Related(self._relation, self._value, self._query)
        opposite._descending = not self._descending
        return opposite

    def __repr__(self) -> str:
        value = repr(self._value) if isinstance(self._value, str) else _said(self._value)
        return f"{'-' if self._descending else ''}Related({self._relation!r}, {value})"


@dataclass(frozen=True, slots=True, eq=False)
class _Step:
    """One relation of the path, and the query that reads its records."""

    model: "type[Model]"
    relation: "Relation"
    query: "Query[Any]"

    def rows(self, ctx: "Context", *columns: ColumnElement[Any]) -> Subquery:
        """The records of this step the caller can read: `key`, what ties each to `model`, and `columns`."""
        table = target_of(self.relation).__table__
        key = table.c[self.relation.remote_column or "id"]
        scoped = scoped_rows(self.model, self.query, ctx)
        if key.nullable:
            scoped.append(key.is_not(None))
        return select(key.label("key"), *columns).where(*scoped).subquery()


@dataclass(frozen=True, slots=True, eq=False)
class RelatedSort:
    """A `Related` checked against the model it sorts. Build one with `related_sort`."""

    steps: tuple[_Step, ...]
    column: Column[Any] | None  # the field sorted by or totalled; None for `Count()`
    total: "Measure | None"
    adds: Literal["count", "sum"] | None  # None: a field, or a `Min` or `Max` of one, so a value of its type
    python_type: Any  # the field's type; int for a count

    @property
    def nullable(self) -> bool:
        """Whether a record may have nothing to sort by (it then comes last): a count and a sum are 0 instead."""
        return self.adds is None

    @property
    def sealed(self) -> bool:
        """Whether a cursor must be sealed: a model on the path, or one the field links to, has a public id, so its own id
        is never shown."""
        models = [target_of(step.relation) for step in self.steps]
        if self.column is not None:
            links = models[-1].__bast__.relations.values()
            models += [target_of(link) for link in links if link.column == self.column.name]
        return any(model.__bast__.public_id is not None for model in models)

    @property
    def inexact(self) -> str | None:
        """The field, when this is a sum of floats: two reads may add them in two orders and differ in a last digit."""
        if self.adds == "sum" and self.python_type is float and self.column is not None:
            return f"{self.steps[-1].query.model.__name__}.{self.column.name}"
        return None

    def joined(self, ctx: "Context", dialect: str) -> tuple[Subquery, ColumnElement[bool], ColumnElement[Any]]:
        """The derived table to LEFT JOIN, its ON clause, and what to sort by."""
        first = self.steps[0]
        columns = () if self.column is None else (self.column.label("value"),)
        rows = [step.rows(ctx, target_of(step.relation).__table__.c.id.label("id")) for step in self.steps[:-1]]
        last = self.steps[-1].rows(ctx, *columns)
        if self.total is None:
            assert first.relation.column is not None
            return last, first.model.__table__.c[first.relation.column] == last.c.key, last.c.value
        source: Any = last
        key = last.c.key
        for step in reversed(rows):  # each record's row joins its parent's, up to the model that is sorted
            source = source.join(step, key == step.c.id)
            key = step.c.key
        total = self._total(None if self.column is None else last.c.value, dialect)
        grouped = select(key.label("key"), total.label("value")).select_from(source).group_by(key).subquery()
        value = grouped.c.value if self.nullable else func.coalesce(grouped.c.value, literal_column("0"))
        return grouped, first.model.__table__.c.id == grouped.c.key, value

    def _total(self, column: ColumnElement[Any] | None, dialect: str) -> ColumnElement[Any]:
        assert self.total is not None
        total = self.total._expression(column)  # pyright: ignore[reportPrivateUsage]
        if self.adds != "sum" or self.python_type is not Decimal:
            return total
        assert self.column is not None and isinstance(self.column.type, Numeric)
        places = self.column.type.scale or 0
        if dialect == "sqlite":  # it adds decimals as floats: 0.1 + 0.2 must tie with 0.3
            total = func.round(total, places)
        return type_coerce(total, Numeric(scale=places))  # a sum may have more digits than its field

    def shown(self, value: Any) -> Any:
        """A value the database gave, for a cursor: a whole number is an int (some databases sum them as decimals)."""
        return int(value) if value is not None and self.python_type is int else value

    def read(self, raw: Any, invalid: Callable[[], InvalidInput]) -> Any:
        """The value a cursor carries, or `invalid`: a client may have written it."""
        from bast.models.query import _coerce  # pyright: ignore[reportPrivateUsage]

        if raw is None:
            if not self.nullable:
                raise invalid()
            return None
        if self.nullable:
            assert self.column is not None
            return self.steps[-1].query._coerce(self.column.name, raw, invalid)  # pyright: ignore[reportPrivateUsage]
        try:
            value = _coerce(self.python_type, raw)
        except (ValueError, TypeError, ArithmeticError):
            raise invalid() from None
        if isinstance(value, Decimal) and value.adjusted() >= _SUM_DIGITS:
            raise invalid()
        return value


def related_sort(model: "type[Model]", related: Related) -> tuple[RelatedSort, bool]:
    """`related` checked against `model`, and whether it sorts descending. A name that is not one is `InvalidInput`, as
    in any `order_by`; what cannot be sorted by is `ConfigurationError`."""
    path, value, query = related._relation.split("."), related._value, related._query  # pyright: ignore[reportPrivateUsage]
    if isinstance(value, str):
        sort = _by_field(model, related, path, value, query)
    else:
        sort = _by_total(model, path, value, query)
    return sort, related._descending  # pyright: ignore[reportPrivateUsage]


def _by_field(model: "type[Model]", related: Related, path: list[str], name: str, query: "Query[Any] | None") -> RelatedSort:
    said = repr(related).removeprefix("-")
    if len(path) > 1:
        raise ConfigurationError(f"{said}: a field sorts by one belongs-to, not by a path")
    if query is not None:
        raise ConfigurationError(f"{said}: only a total takes a query")
    relation = _relation(model, path[0])
    if relation.kind != "belongs_to":
        raise ConfigurationError(f"{model.__name__}.{relation.name} is a has-many: sort by a total, such as Count()")
    parents = target_of(relation).query()
    refuse_unheld(f"{model.__name__}.{relation.name}", model, relation, parents, "cannot be sorted by")
    column = _field(parents, name)
    if is_json_dict(parents._python_type(name)):  # pyright: ignore[reportPrivateUsage]
        raise InvalidInput(f"Cannot order by {name!r}", details={name: FieldError(code="not_orderable", message="Not orderable")})
    return RelatedSort((_Step(model, relation, parents),), column, None, None, parents._python_type(name))  # pyright: ignore[reportPrivateUsage]


def _by_total(model: "type[Model]", path: list[str], total: "Measure", query: "Query[Any] | None") -> RelatedSort:
    from bast.models.aggregate import Avg, Count, Max, Min, Sum

    if type(total) not in (Count, Sum, Min, Max):
        why = ": databases round an average differently, so the order would differ" if isinstance(total, Avg) else ""
        raise ConfigurationError(f"Cannot order by {_said(total)}{why}; use Count(), Sum(), Min() or Max()")
    steps: list[_Step] = []
    for position, name in enumerate(path, start=1):
        relation = _relation(model, name)
        where = f"{model.__name__}.{relation.name}"
        if relation.kind != "has_many":
            how = "name one of its fields to sort by" if len(path) == 1 else "every step to a total must be a has-many"
            raise ConfigurationError(f"{where} is a belongs-to: {how}")
        if position == len(path):
            records = target_of(relation).query() if query is None else query
            check_related(model, relation, records)
        else:
            records = target_of(relation).query()
            refuse_unheld(where, model, relation, records, "cannot be a step to a total")
        steps.append(_Step(model, relation, records))
        model = target_of(relation)
    records = steps[-1].query
    if total.field is None:
        return RelatedSort(tuple(steps), None, total, "count", int)
    column = _field(records, total.field)
    python_type = records._python_type(total.field)  # pyright: ignore[reportPrivateUsage]
    adds: Literal["count", "sum"] | None = None
    if isinstance(total, Count):
        adds, python_type = "count", int
    elif isinstance(total, Sum):
        adds = "sum"
        if python_type not in (int, float, Decimal):
            raise ConfigurationError(f"{_said(total)}: {model.__name__}.{total.field} is not a number")
    elif python_type not in _ORDERED and literal_values(python_type) is None:
        raise ConfigurationError(f"{_said(total)}: {model.__name__}.{total.field} has no order every database shares")
    return RelatedSort(tuple(steps), column, total, adds, python_type)


def _said(total: "Measure") -> str:
    return f"{type(total).__name__}({'' if total.field is None else repr(total.field)})"


def _relation(model: "type[Model]", name: str) -> "Relation":
    relation = model.__bast__.relations.get(name)
    if relation is None:
        raise InvalidInput(
            f"{model.__name__} has no relation {name!r}", details={name: FieldError(code="unknown_relation", message="Unknown relation")}
        )
    return relation


def _field(query: "Query[Any]", name: str) -> Column[Any]:
    from bast._redaction import _hidden_names_of  # pyright: ignore[reportPrivateUsage]

    column = query._column(name, f"Cannot order by {name!r}")  # pyright: ignore[reportPrivateUsage]
    if name in _hidden_names_of(query.model):
        raise ConfigurationError(f"{query.model.__name__}.{name} is hidden: it cannot be sorted by through a relation")
    return column
