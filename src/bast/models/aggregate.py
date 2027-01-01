"""`Query.aggregate()`: grouped counts, sums and date buckets, scoped like every query.

    rows = await (
        Order.where(status="approved")
        .aggregate(month=Month("created_at"), orders=Count(), revenue=Sum("total"))
        .order_by("-revenue")
        .limit(12)
        .get()
    )
    # [{"month": date(2026, 2, 1), "orders": 14, "revenue": Decimal("1300.00")}, ...]

Each keyword is one output column. A plain field name or a bucket (`Day`, `Month`, `Year`) is a
group key: rows with the same keys are folded into one. A measure (`Count`, `Sum`, `Avg`, `Min`,
`Max`) summarises the rows of its group. Without group keys the whole table is one group, so the
result is always exactly one row.

The rows come from the same scoped statement as `Query.get()`: the organization filter and the
actor's policy scopes apply, and neither can be bypassed through an aggregate. Hidden fields cannot be
aggregated at all (a sum of a hidden salary or a min of a hidden pin would give the secret away),
so asking for one is refused when the aggregate is built.

Buckets are computed in UTC and returned as the `date` of the first day of the bucket, so a
month is `date(2026, 2, 1)` whatever the database or the session time zone.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import ColumnElement, extract, func, select

from bast._context import current_context
from bast.database.dialect import dialect_name, nulls_last
from bast.errors import ConfigurationError, FieldError, InvalidInput

if TYPE_CHECKING:
    from bast.models.base import Model
    from bast.models.query import Query

__all__ = ["Aggregate", "build_aggregate", "Avg", "Bucket", "Count", "Day", "Max", "Measure", "Min", "Month", "Sum", "Year"]


class Measure:
    """A summary of each group's rows. Build one with `Count`, `Sum`, `Avg`, `Min` or `Max`."""

    __slots__ = ("field",)

    def __init__(self, field: str | None = None) -> None:
        self.field = field

    def _expression(self, column: ColumnElement[Any] | None) -> ColumnElement[Any]:
        raise NotImplementedError


class Count(Measure):
    """How many rows are in the group; `Count("field")` counts only the rows where `field` is set."""

    def _expression(self, column: ColumnElement[Any] | None) -> ColumnElement[Any]:
        return func.count() if column is None else func.count(column)


class _OnField(Measure):
    """A measure that needs a field to summarise."""

    __slots__ = ()

    def __init__(self, field: str) -> None:
        super().__init__(field)


class Sum(_OnField):
    """The total of a field over the group's rows (`None` when the group has no value set)."""

    def _expression(self, column: ColumnElement[Any] | None) -> ColumnElement[Any]:
        return func.sum(column)


class Avg(_OnField):
    """The average of a field over the group's rows. Its exact type is whatever the database returns."""

    def _expression(self, column: ColumnElement[Any] | None) -> ColumnElement[Any]:
        return func.avg(column)


class Min(_OnField):
    """The smallest value of a field in the group."""

    def _expression(self, column: ColumnElement[Any] | None) -> ColumnElement[Any]:
        return func.min(column)


class Max(_OnField):
    """The largest value of a field in the group."""

    def _expression(self, column: ColumnElement[Any] | None) -> ColumnElement[Any]:
        return func.max(column)


class Bucket:
    """A group key that folds a date or datetime field into calendar buckets (UTC).

    The value in a result row is the `date` of the first day of the bucket. Build one with `Day`,
    `Month` or `Year`. Week buckets are not offered: the first day of a week differs by database.
    """

    __slots__ = ("field",)
    parts: tuple[str, ...] = ()

    def __init__(self, field: str) -> None:
        self.field = field


class Year(Bucket):
    """Group by calendar year; the value is January 1st."""

    parts = ("year",)


class Month(Bucket):
    """Group by calendar month; the value is the 1st of the month."""

    parts = ("year", "month")


class Day(Bucket):
    """Group by calendar day; the value is that day."""

    parts = ("year", "month", "day")


@dataclass(frozen=True)
class _Output:
    """One validated output column: how to select it for a dialect and how to read it back."""

    name: str
    expressions: Callable[[str], tuple[ColumnElement[Any], ...]]  # for a dialect; a bucket selects its parts
    group: bool  # a group key (grouped by, and ordered by by default) rather than a measure
    build: Callable[[tuple[Any, ...]], Any]  # the output value from the selected values


def _plain(value: tuple[Any, ...]) -> Any:
    return value[0]


def _date_of(value: tuple[Any, ...]) -> date | None:
    if value[0] is None:
        return None
    year, month, day = (*(int(part) for part in value), 1, 1)[:3]
    return date(year, month, day)


class Aggregate[M: "Model"]:
    """An immutable aggregation over one model. Build with `Query.aggregate(...)`."""

    __slots__ = ("_query", "_outputs", "_ordering", "_limit")

    def __init__(
        self,
        query: "Query[M]",
        outputs: tuple[_Output, ...],
        ordering: tuple[tuple[_Output, bool], ...] | None = None,
        limit: int | None = None,
    ) -> None:
        self._query = query
        self._outputs = outputs
        # Default order: the group keys ascending, so the same data always comes back the same way.
        self._ordering = ordering if ordering is not None else tuple((o, False) for o in outputs if o.group)
        self._limit = limit

    def __repr__(self) -> str:
        return f"<Aggregate {self._query.model.__name__}: {', '.join(o.name for o in self._outputs)}>"

    def order_by(self, *names: str) -> "Aggregate[M]":
        """Replace the ordering by output names: `order_by("-revenue", "month")`; `-` sorts descending."""
        by_name = {o.name: o for o in self._outputs}
        ordering: list[tuple[_Output, bool]] = []
        for spec in names:
            descending = spec.startswith("-")
            name = spec[1:] if descending else spec
            if name not in by_name:
                raise InvalidInput(f"Cannot order by {spec!r}", details={name: FieldError(code="not_an_aggregate_output", message="Not an output of this aggregate")})
            ordering.append((by_name[name], descending))
        return Aggregate(self._query, self._outputs, tuple(ordering), self._limit)

    def limit(self, n: int) -> "Aggregate[M]":
        """Return at most `n` rows (groups) from `get()`."""
        if isinstance(n, bool) or not isinstance(n, int) or n < 0:  # pyright: ignore[reportUnnecessaryIsInstance]
            raise InvalidInput("limit must be a non-negative integer", details={"limit": FieldError(code="must_be_non_negative", message="Must be a non-negative integer")})
        return Aggregate(self._query, self._outputs, self._ordering, n)

    async def get(self) -> list[dict[str, Any]]:
        """Run the aggregation: one dict per group, keyed by output name in declaration order."""
        from bast.models.query import _execute  # pyright: ignore[reportPrivateUsage]

        ctx = current_context()
        dialect = dialect_name(ctx.session)
        parts = {o.name: o.expressions(dialect) for o in self._outputs}
        keys = [e for o in self._outputs if o.group for e in parts[o.name]]
        # Group in a subquery whose columns are labelled, then order the outer query by those labels: an
        # ORDER BY that wraps a grouped expression (nulls_last's CASE on extract(...)) is refused by MySQL's
        # only_full_group_by, which cannot see it depends only on the GROUP BY. Ordering a derived table's
        # columns is plain SQL on every database.
        labels: dict[str, list[str]] = {}
        selected: list[ColumnElement[Any]] = []
        for output in self._outputs:
            names = labels.setdefault(output.name, [])
            for expression in parts[output.name]:
                names.append(f"c{len(selected)}")
                selected.append(expression.label(names[-1]))
        grouped = (
            select(*selected)
            .select_from(self._query.model.__table__)
            .where(*self._query._scoped_conditions(ctx))  # pyright: ignore[reportPrivateUsage]
        )
        if keys:
            grouped = grouped.group_by(*keys)
        derived = grouped.subquery("aggregated")
        statement = select(*derived.c)
        order: list[ColumnElement[Any]] = []
        for output, descending in self._ordering:
            for label in labels[output.name]:
                column = derived.c[label]
                order.extend(nulls_last(column.desc() if descending else column.asc(), dialect))
        if order:
            statement = statement.order_by(*order)
        if self._limit is not None:
            statement = statement.limit(self._limit)
        rows: list[dict[str, Any]] = []
        for row in (await _execute(ctx.session, statement)).all():
            values = tuple(row)
            item: dict[str, Any] = {}
            position = 0
            for output in self._outputs:
                width = len(parts[output.name])
                item[output.name] = output.build(values[position : position + width])
                position += width
            rows.append(item)
        return rows


def build_aggregate[M: "Model"](query: "Query[M]", outputs: Mapping[str, "str | Measure | Bucket"]) -> Aggregate[M]:
    """Validate the outputs of `Query.aggregate()` and build the aggregate (refusing what cannot be run)."""
    from bast._redaction import _hidden_names_of  # pyright: ignore[reportPrivateUsage]

    if query._ordering or query._limit is not None:  # pyright: ignore[reportPrivateUsage]
        raise ConfigurationError(
            "Say order_by and limit on the aggregate, not on the query: Query.aggregate(...).order_by(...).limit(...)"
        )
    if query._offset:  # pyright: ignore[reportPrivateUsage]
        raise ConfigurationError("An aggregate takes no offset: aggregate the whole query")
    if query._loads:  # pyright: ignore[reportPrivateUsage]
        raise ConfigurationError("An aggregate takes no with_related: it returns no records")
    if not outputs:
        raise ConfigurationError("aggregate() needs at least one output")
    if not any(isinstance(spec, Measure) for spec in outputs.values()):
        raise ConfigurationError("aggregate() needs a measure: add a measure such as Count()")
    hidden = _hidden_names_of(query.model)
    built: list[_Output] = []
    for name, spec in outputs.items():
        field = spec if isinstance(spec, str) else spec.field
        if field is not None and field in hidden:
            raise ConfigurationError(f"{query.model.__name__}.{field} is hidden: a report cannot aggregate it")
        built.append(_output(query, name, spec))
    return Aggregate(query, tuple(built))


def _output(query: "Query[Any]", name: str, spec: "str | Measure | Bucket") -> _Output:
    """Validate one keyword of `aggregate()` and say how to select it."""
    if isinstance(spec, Measure):
        if spec.field is None:
            measure = spec
            return _Output(name, lambda _dialect: (measure._expression(None),), False, _plain)  # pyright: ignore[reportPrivateUsage]
        column = query._column(spec.field, f"Cannot aggregate {spec.field!r}")  # pyright: ignore[reportPrivateUsage]
        measure = spec
        return _Output(name, lambda _dialect: (measure._expression(column),), False, _plain)  # pyright: ignore[reportPrivateUsage]
    if isinstance(spec, Bucket):
        column = query._column(spec.field, f"Cannot bucket {spec.field!r}")  # pyright: ignore[reportPrivateUsage]
        if not _is_temporal(query, column.name):
            raise InvalidInput(f"Cannot bucket {spec.field!r}", details={spec.field: FieldError(code="not_a_date_field", message="Not a date or datetime field")})
        names = spec.parts
        python_type = query._python_type(column.name)  # pyright: ignore[reportPrivateUsage]
        # Only a datetime has a zone to normalise; a plain date is already a calendar day, and
        # converting it would shift it by the session's offset.
        zoned = isinstance(python_type, type) and issubclass(python_type, datetime)

        def parts(dialect: str) -> tuple[ColumnElement[Any], ...]:
            # timestamptz parts follow the session zone on PostgreSQL; the other databases store UTC.
            source = func.timezone("UTC", column) if zoned and dialect == "postgresql" else column
            return tuple(extract(part, source) for part in names)

        return _Output(name, parts, True, _date_of)
    if isinstance(spec, str):  # pyright: ignore[reportUnnecessaryIsInstance]
        column = query._column(spec, f"Cannot group by {spec!r}")  # pyright: ignore[reportPrivateUsage]
        return _Output(name, lambda _dialect: (column,), True, _plain)
    raise ConfigurationError(f"aggregate({name}=...) takes a field name, a bucket or a measure, not {spec!r}")


def _is_temporal(query: "Query[Any]", name: str) -> bool:
    python_type = query._python_type(name)  # pyright: ignore[reportPrivateUsage]
    return isinstance(python_type, type) and issubclass(python_type, date)
