"""`Report`: a read-only action whose `query` produces rows that leave as `ReportData`.

    class SalesByMonth(Report):
        \"\"\"Revenue and order count per month.\"\"\"

        policy = "reports.sales"
        columns = (Column("month", type="date"), Column("orders", type="integer"))
        series = Series(x="month")

        async def query(self, ctx: Context, start: date, end: date):
            return Order.where(created_at__gte=start, created_at__lt=end).aggregate(
                month=Month("created_at"), orders=Count()
            )

A report is an ordinary action: its `handle` is built from `query`'s signature (record parameters,
validation, policy, organization scoping and the doors all work as for any action), and runs the
query, reads at most `max_rows` rows and shapes them by `columns` and `series`. From code (a job),
`await SalesByMonth.run(start=..., end=...)` runs it through the same pipeline (see `Report.run`).
"""

import inspect
import itertools
import sys
import typing
from collections.abc import AsyncIterable, Callable, Coroutine, Iterable, Mapping
from datetime import UTC, datetime
from typing import Any, ClassVar, Final, cast

from pydantic import BaseModel, Secret, SecretBytes, SecretStr

from bast._context import Context, current_context
from bast._naming import snake_case
from bast.actions import Action, ActionSpec, registry, spec_for
from bast.errors import ConfigurationError
from bast.models.aggregate import Aggregate
from bast.models.query import Query
from bast.pipeline import run_action
from bast.reports import cache
from bast.reports.shape import COLUMN_TYPES, Column, ReportData, Series, shape

MAX_CACHE_TTL: Final = 3600
"""The longest a report may be cached, in seconds."""

MAX_ROWS_CEILING: Final = 100_000
"""The largest `max_rows` a report may set: every row it reads is held in memory (and, cached, kept)."""

_SYNTHESIZED: Final = "__bast_report_handle__"


class Report(Action, abstract=True):
    """Base class for reports: a docstring, a `policy`, `columns`, and `async def query(self, ctx,
    ...)` returning an `Aggregate`, a `Query`, or rows in hand (an iterable or async iterable of
    mappings or objects).

    - `columns`: the columns that leave the report, in order (see `Column`).
    - `series`: None for a table of rows; a `Series` to send the values as series along an axis.
    - `max_rows`: the most rows read (1 to 100000); more, and the first `max_rows` are sent with `truncated` set.
    - `cache_ttl`: seconds a result may be reused (1 to 3600), or None not to cache it. Refused on a report
      with a secret or excluded parameter, or a model parameter holding one at any depth, whose value the
      cache key cannot hold.

    `query`'s parameters after `ctx` are the report's parameters, with every rule of an action's
    `handle` (a parameter typed as a Model is loaded, org-scoped, and the first one is the record
    the policy is checked on); an `Upload` parameter is refused: a report reads, it takes no files.
    A report never mutates, needs the `reports` feature, and is served at `/reports/<name>` (with
    `_` as `-`) unless the class itself sets `path`. Its `handle` is built for it: defining one is refused.
    """

    columns: ClassVar[tuple[Column, ...]]
    series: ClassVar[Series | None] = None
    max_rows: ClassVar[int] = 5000
    cache_ttl: ClassVar[int | None] = None
    mutates: ClassVar[bool] = False

    def __init_subclass__(cls, *, abstract: bool = False, **kwargs: Any) -> None:
        if abstract:
            super().__init_subclass__(abstract=True, **kwargs)
            return
        query = _check(cls)
        if "reports" not in cls.requires:
            cls.requires = ("reports", *cls.requires)
        if "path" not in cls.__dict__:  # never inherited: a subclass sharing its parent's path would clash
            name = cls.__dict__.get("name")
            name = name if isinstance(name, str) and name else snake_case(cls.__name__)
            cls.path = f"/reports/{name.replace('_', '-')}"
        cls.handle = _make_handle(cls, query)  # pyright: ignore[reportAttributeAccessIssue]
        super().__init_subclass__(**kwargs)
        spec = spec_for(cls)
        if spec.upload_params:
            del registry[spec.name]
            raise ConfigurationError(
                f"Report {cls.__name__}: query takes an Upload ({', '.join(spec.upload_params)}); a report reads, "
                "it takes no files"
            )
        lossy = _lossy_input(spec) if cls.cache_ttl is not None else None
        if lossy is not None:
            del registry[spec.name]
            raise ConfigurationError(
                f"Report {cls.__name__} sets cache_ttl, but query parameter {lossy!r} is a secret or excluded field, "
                "which the cache key cannot hold (callers giving different values would share one result); "
                "drop cache_ttl or the parameter"
            )

    @classmethod
    async def run(cls, **params: Any) -> ReportData:
        """Run the report from code (a job, an export, a schedule), as the doors would for the
        current context's actor in its organization.

        It goes through the one pipeline, `via="internal"`: `params` are validated as a door's
        input is (InvalidInput), record parameters are loaded in the organization, the policy is
        checked for the actor (PolicyDenied), and the report runs read-only in a context of its
        own and is audited like any read. So a report reached from a job sees exactly what the
        same caller would see over REST. Outside a context (`bast.context(...)`): MissingContextError.
        It does not pass the doors' action middleware, so no rate limit applies: the code calling it
        decides how often it runs. A record parameter is given by id, as the doors take it:
        `await CustomerOrders.run(customer_id=7)`.

        The result is the caller's to change: for a cached report it is a deep copy, never the object the
        cache keeps (the doors only serialize theirs, so they take the stored one without copying); an
        uncached report's result is held by nothing else, so it is handed back as it is.
        """
        ctx = current_context()
        result = cast(
            ReportData,
            await run_action(
                spec_for(cls), params, actor=ctx.actor, organization_id=ctx.organization_id, via="internal"
            ),
        )
        return result if cls.cache_ttl is None else result.model_copy(deep=True)

    async def _compute(self, ctx: Context, kwargs: Mapping[str, Any]) -> ReportData:
        """Run `query` with `kwargs`, read at most `max_rows` rows, and shape them."""
        cls = type(self)
        query = cast(Callable[..., Coroutine[Any, Any, object]], getattr(self, "query"))
        rows, truncated = await _collect(cls, await query(ctx, **kwargs), cls.max_rows)
        name = spec_for(cls).name
        return shape(name, cls.columns, cls.series, rows, truncated, generated_at=datetime.now(UTC))


def _check(cls: type[Report]) -> Callable[..., Any]:
    """Refuse a report declared wrong (ConfigurationError naming it); return its `query`."""
    label = f"Report {cls.__name__}"
    own_handle = cls.__dict__.get("handle")
    if own_handle is not None and not getattr(own_handle, _SYNTHESIZED, False):
        raise ConfigurationError(f"{label} defines handle: a report defines `async def query(self, ctx, ...)` instead")
    query = getattr(cls, "query", None)
    if query is None or not inspect.iscoroutinefunction(query):
        raise ConfigurationError(f"{label} must define `async def query(self, ctx, ...)`")
    if len(inspect.signature(query).parameters) < 2:
        raise ConfigurationError(f"{label}: query must take `self` and `ctx: Context` first")
    if cls.mutates:
        raise ConfigurationError(f"{label} sets mutates: a report only reads")
    keys = _check_columns(cls, label)
    _check_series(cls, label, keys)
    max_rows: object = getattr(cls, "max_rows")  # a class body can set anything
    if isinstance(max_rows, bool) or not isinstance(max_rows, int) or not 1 <= max_rows <= MAX_ROWS_CEILING:
        raise ConfigurationError(
            f"{label}: max_rows must be a whole number from 1 to {MAX_ROWS_CEILING}, got {max_rows!r}"
        )
    ttl: object = getattr(cls, "cache_ttl")
    if ttl is not None and (isinstance(ttl, bool) or not isinstance(ttl, int) or not 1 <= ttl <= MAX_CACHE_TTL):
        raise ConfigurationError(
            f"{label}: cache_ttl must be None or a whole number of seconds from 1 to {MAX_CACHE_TTL}, got {ttl!r}"
        )
    return query


def _check_columns(cls: type[Report], label: str) -> list[str]:
    columns: object = getattr(cls, "columns", None)
    if not isinstance(columns, tuple) or not columns:
        raise ConfigurationError(f"{label}: columns must be a non-empty tuple of Column")
    items = cast(tuple[object, ...], columns)
    keys: list[str] = []
    for column in items:
        if not isinstance(column, Column):
            raise ConfigurationError(f"{label}: columns must be a tuple of Column, got {type(column).__name__}")
        if not column.key.isidentifier():
            raise ConfigurationError(f"{label}: column key {column.key!r} must be a valid identifier")
        if column.key in keys:
            raise ConfigurationError(f"{label}: two columns have the key {column.key!r}")
        if column.type not in COLUMN_TYPES:
            raise ConfigurationError(
                f"{label}: column {column.key!r} has type {column.type!r}; the types are {', '.join(sorted(COLUMN_TYPES))}"
            )
        keys.append(column.key)
    return keys


def _check_series(cls: type[Report], label: str, keys: list[str]) -> None:
    series: object = getattr(cls, "series")
    if series is None:
        return
    if not isinstance(series, Series):
        raise ConfigurationError(f"{label}: series must be a Series or None, got {type(series).__name__}")
    named = [("x", series.x)]
    if series.split_by is not None:
        named.append(("split_by", series.split_by))
    figures = series.figures_of(cls.columns)
    named += [("figures", figure) for figure in figures]
    for what, key in named:
        if key not in keys:
            raise ConfigurationError(f"{label}: series {what} names {key!r}, which is not one of its columns")
    if series.split_by is not None and series.x == series.split_by:
        raise ConfigurationError(f"{label}: series x and split_by are both {series.x!r}")
    for figure in figures:
        if figure in (series.x, series.split_by):
            raise ConfigurationError(f"{label}: series figure {figure!r} is also its x or split_by")
    if not figures:
        raise ConfigurationError(f"{label}: series needs at least one figure (a value column)")
    if series.split_by is not None and len(figures) != 1:
        raise ConfigurationError(
            f"{label}: a series split_by {series.split_by!r} takes exactly one figure, got {len(figures)}"
        )


def _make_handle(cls: type[Report], query: Callable[..., Any]) -> Callable[..., Any]:
    """`handle(self, ctx, <query's parameters>) -> ReportData`, so the action's spec is built from
    `query`'s signature the ordinary way."""
    module = sys.modules.get(cls.__module__)
    try:
        hints = typing.get_type_hints(query, globalns=dict(vars(module)) if module else {}, include_extras=True)
    except Exception as exc:
        raise ConfigurationError(f"Report {cls.__name__}.query has annotations that cannot be resolved: {exc}") from exc
    rest = [
        param.replace(annotation=hints.get(param.name, param.annotation))
        for param in list(inspect.signature(query).parameters.values())[2:]
    ]

    async def handle(self: Report, ctx: Context, **kwargs: Any) -> ReportData:
        # The pipeline calls handle after loading the records and checking the policy: a cached
        # result is reused only once the caller has been let in, as for a computed one.
        compute = self._compute  # pyright: ignore[reportPrivateUsage]
        ttl = cls.cache_ttl
        if ttl is None:
            return await compute(ctx, kwargs)
        spec = spec_for(cls)
        key = cache.cache_key(spec.name, ctx, _cache_inputs(spec, kwargs))
        return await cache.remember(key, ttl, lambda: compute(ctx, kwargs))

    base = [
        inspect.Parameter("self", inspect.Parameter.POSITIONAL_OR_KEYWORD),
        inspect.Parameter("ctx", inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=Context),
    ]
    handle.__signature__ = inspect.Signature(base + rest, return_annotation=ReportData)  # pyright: ignore[reportFunctionMemberAccess]
    handle.__annotations__ = (
        {"ctx": Context} | {p.name: hints[p.name] for p in rest if p.name in hints} | {"return": ReportData}
    )
    setattr(handle, _SYNTHESIZED, True)
    handle.__qualname__ = f"{cls.__qualname__}.handle"
    return handle


def _lossy_input(spec: ActionSpec) -> str | None:
    """The first input whose JSON form loses its value, so a cache key built from it could not tell
    two callers' values apart: a secret (dumped as asterisks) or a field excluded from dumps, either the
    parameter itself or anywhere inside a model it holds. None if none."""
    for name, field in spec.input_model.model_fields.items():
        if field.exclude or _loses_value(field.annotation, set()):
            return name
    return None


def _loses_value(annotation: object, seen: set[type[BaseModel]]) -> bool:
    """Whether a value of type `annotation` dumps without all of itself: a secret, or a model with a
    secret or excluded field at any depth, looking through unions, `Optional`, `Annotated` and containers.
    `seen` holds the models already being looked at, so a model that refers to itself ends the search."""
    if _is_secret(annotation):
        return True
    if typing.get_origin(annotation) is not None:
        return any(_loses_value(arg, seen) for arg in typing.get_args(annotation))
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        if annotation in seen:
            return False
        seen.add(annotation)
        return any(field.exclude or _loses_value(field.annotation, seen) for field in annotation.model_fields.values())
    return False


def _is_secret(annotation: object) -> bool:
    """Whether `annotation` is a pydantic secret type, or one inside a union or `Annotated`."""
    origin = typing.get_origin(annotation)
    if origin is not None and origin is not Secret and not (isinstance(origin, type) and issubclass(origin, Secret)):
        return any(_is_secret(arg) for arg in typing.get_args(annotation))
    target = origin if origin is not None else annotation
    return isinstance(target, type) and issubclass(target, SecretStr | SecretBytes | Secret)


def _cache_inputs(spec: ActionSpec, kwargs: Mapping[str, Any]) -> dict[str, Any]:
    """The parameters `handle` received, as they go into a cache key: in the JSON form of the
    report's input model (so every type a parameter may take has one, as the audit's inputs do),
    with a record by its id (`<name>_id`, as the doors take it; None for an optional one not given)."""
    fields: dict[str, Any] = {}
    for name, value in kwargs.items():
        if name in spec.record_params:
            fields[f"{name}_id"] = None if value is None else getattr(value, "id")
        else:
            fields[name] = value
    # The values were validated by this model already: construct, do not validate them again.
    return spec.input_model.model_construct(**fields).model_dump(mode="json")


async def _collect(cls: type[Report], result: object, max_rows: int) -> tuple[list[Any], bool]:
    """At most `max_rows` rows of what `query` returned, and whether there were more. A query or
    aggregate is run with a limit of `max_rows + 1` (or its own, if that is lower)."""
    wanted = max_rows + 1
    if isinstance(result, Aggregate | Query):
        runner = cast("Aggregate[Any] | Query[Any]", result)
        own = runner._limit  # pyright: ignore[reportPrivateUsage]
        rows: list[Any] = list(await (runner if own is not None and own < wanted else runner.limit(wanted)).get())
    elif isinstance(result, AsyncIterable):
        rows = []
        async for row in cast(AsyncIterable[Any], result):
            rows.append(row)
            if len(rows) >= wanted:
                break
        close: object = getattr(cast(object, result), "aclose", None)  # an async generator left early: let it clean up now
        if callable(close):
            await cast(Callable[[], Coroutine[Any, Any, None]], close)()
    elif isinstance(result, Iterable) and not isinstance(result, str | bytes | Mapping):
        rows = list(itertools.islice(cast(Iterable[Any], result), wanted))
    else:
        raise ConfigurationError(
            f"{cls.__name__}.query must return an Aggregate, a Query or an iterable of rows, got {type(cast(object, result)).__name__}"
        )
    return rows[:max_rows], len(rows) > max_rows
