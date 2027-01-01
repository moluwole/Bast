"""`Query`: the only way to read models. Every query runs in the current `Context`.

    orders = await Order.where(total__gte=Decimal("10")).order_by("-total").get()
    page = await Order.query().paginate(first=25, after=cursor)        # keyset: items, next_cursor
    numbered = await Order.query().page(number=2, size=25)             # offset: items, total_count, page, ...

A query is an immutable builder: every method returns a new query, so a shared
base query can be narrowed freely. When it runs, a tenant model (with the
`organizations` feature) is always filtered to the context's organization (nothing at all without one) and then
narrowed by the actor's policy scopes; neither can be bypassed through this API. A `bast.SoftDelete` model's
deleted rows are left out too, for every actor, unless the query asks for them (`with_deleted()`, `only_deleted()`).

`for_update()` reads the same rows with a row lock held until the transaction ends (on SQLite, which has no row
locks, the database's write lock): the scope above applies to the lock as to the read.
"""

import base64
import binascii
import inspect
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Final, Literal, cast
from uuid import UUID

from sqlalchemy import (
    Column,
    ColumnElement,
    Executable,
    Numeric,
    Result,
    Select,
    String,
    and_,
    bindparam,
    false,
    func,
    literal,
    or_,
    select,
    true,
)
from sqlalchemy.exc import DBAPIError, StatementError
from sqlalchemy.ext.asyncio import AsyncSession

from bast._context import Context, current_context
from bast._missing_organization import refuse
from bast.database.dialect import _LIKE_ESCAPE, _ContainsPattern, dialect_name, nulls_last  # pyright: ignore[reportPrivateUsage]
from bast.database.dialect import _locked, _sqlite_write_lock  # pyright: ignore[reportPrivateUsage]
from bast.database.refusal import is_constraint_refusal, is_refused_value, refused_input, refused_pending_change, refusal_of
from bast.errors import ConfigurationError, FieldError, InvalidInput, NotFound
from bast.json_depth import too_deep
from bast.models.fields import as_uuid, is_json_dict, literal_values
from bast.models.related_load import Tree, add_paths, load_tree, refuse_no_organization
from bast.models.related_sort import Related, RelatedSort, related_sort
from bast.models.relations import Condition, build_condition, group_of, reaches_related, related_filter
from bast.settings import get_settings

if TYPE_CHECKING:
    from bast.models.aggregate import Aggregate, Bucket, Measure
    from bast.models.base import Model

LOOKUPS: Final[frozenset[str]] = frozenset({"gt", "gte", "lt", "lte", "in", "contains", "isnull"})
_CURSOR_DEPTH: Final = 4
"""How deeply a cursor's JSON may nest: one this module writes is `{"id": …, "v": [values]}`, two deep."""
_NOTHING: Final[Tree] = {}
"""What a query loads with its records unless `with_related` names something."""
BIGINT_MIN: Final = -(2**63)
BIGINT_MAX: Final = 2**63 - 1

type Deleted = Literal["hide", "include", "only"]
"""Which rows of a `bast.SoftDelete` model a query reads: the live ones (`hide`, the default), every one, or only
the deleted ones."""


class Q:
    """A group of filters for `where()`, combined with `|` (OR) and `&` (AND) into one condition (17tnw2bv7wd).

        Customer.where(Q(name__contains=text) | Q(email__contains=text))
        Customer.where((Q(name__contains="y") & Q(nickname__isnull=False)) | Q(email__contains="ada"))

    `Q(...)` takes the filters `where()` takes, AND-ed together; at least one. The field names and values are checked
    when the group is passed to `where()`, against that query's model. The whole group is one more condition of the
    query: the organization filter and the actor's scopes still wrap it, so an OR never widens what a query can
    read. There is no negation."""

    __slots__ = ("_filters", "_operator", "_parts")

    def __init__(self, **filters: Any) -> None:
        if not filters:
            raise ConfigurationError("Q needs at least one filter")
        self._filters: dict[str, Any] = filters
        self._operator: Literal["and", "or"] = "and"
        self._parts: tuple[Q, ...] = ()

    @classmethod
    def _combined(cls, operator: Literal["and", "or"], left: "Q", right: "Q") -> "Q":
        group = cls.__new__(cls)
        group._filters = {}
        group._operator = operator
        group._parts = (left, right)
        return group

    def __or__(self, other: object) -> "Q":
        if not isinstance(other, Q):
            return NotImplemented
        return Q._combined("or", self, other)

    def __and__(self, other: object) -> "Q":
        if not isinstance(other, Q):
            return NotImplemented
        return Q._combined("and", self, other)

    def __repr__(self) -> str:
        if self._parts:
            joined = f" {'|' if self._operator == 'or' else '&'} ".join(repr(part) for part in self._parts)
            return f"({joined})"
        return f"Q({', '.join(self._filters)})"


def _mapped[M, R](items: list[M], fn: Callable[[M], R]) -> list[R]:
    """`fn` of each item, in order; an async `fn` is refused before any call (its rows would be coroutines)."""
    if inspect.iscoroutinefunction(fn) or inspect.iscoroutinefunction(getattr(fn, "__call__", None)):  # noqa: B004
        raise TypeError(
            "map takes a plain function, not an async one: load what the rows need first, in one query, then call map"
        )
    return [fn(item) for item in items]


@dataclass(frozen=True)
class Page[M]:
    """One page of results; pass `next_cursor` as `after` to get the next (None on the last page)."""

    items: list[M]
    next_cursor: str | None

    def map[R](self, fn: Callable[[M], R]) -> "Page[R]":
        """A page of `fn(item)` for each item, in order, with the same cursor: a page of records as one of rows.
        `fn` is a plain function, so load what the rows need first."""
        return Page(_mapped(self.items, fn), self.next_cursor)


@dataclass(frozen=True, slots=True)
class _Lock:
    """The row lock a query takes (`Query.for_update`)."""

    key_share: bool
    nowait: bool
    skip_locked: bool


@dataclass(frozen=True)
class OffsetPage[M]:
    """One numbered page of results, with the total: what `Query.page(number, size)` returns.

    `items` are the page's records; `total_count` is how many records the query matches (every page, not this
    one); `page` and `page_size` are the page asked for; `has_next_page` says whether a page after this one holds
    any record. A page past the last is not an error: it has no items and the real total."""

    items: list[M]
    total_count: int
    page: int
    page_size: int
    has_next_page: bool

    def map[R](self, fn: Callable[[M], R]) -> "OffsetPage[R]":
        """A page of `fn(item)` for each item, in order, with the same total and page fields: a page of records as
        one of rows. `fn` is a plain function, so load what the rows need first."""
        return OffsetPage(_mapped(self.items, fn), self.total_count, self.page, self.page_size, self.has_next_page)


def page_bounds(number: Any, size: Any) -> tuple[int, int]:
    """The page `number` and `size` that `Query.page` takes, checked: each an int of at least 1 (not a bool), the size
    `DEFAULT_PAGE_SIZE` when None (or `MAX_PAGE_SIZE`, if lower) and at most `MAX_PAGE_SIZE` (refused above it, never capped: a client counts its
    pages from the size it asked for), and the rows skipped no more than a BIGINT. `InvalidInput` naming `page` or
    `page_size` otherwise. For framework use too (a generated list answers an empty page through it)."""
    settings = get_settings()
    if size is None:  # never more than the maximum, even with MAX_PAGE_SIZE set below DEFAULT_PAGE_SIZE
        size = min(settings.default_page_size, settings.max_page_size)
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise InvalidInput("page must be a positive integer", details={"page": FieldError(code="must_be_positive", message="Must be a positive integer")})
    if isinstance(size, bool) or not isinstance(size, int) or size < 1:
        raise InvalidInput("page_size must be a positive integer", details={"page_size": FieldError(code="must_be_positive", message="Must be a positive integer")})
    if size > settings.max_page_size:
        maximum = settings.max_page_size
        raise InvalidInput(f"page_size must be at most {maximum} (max_page_size)", details={"page_size": FieldError(code="above_maximum", message=f"At most {maximum} (max_page_size)")})
    if (number - 1) * size > BIGINT_MAX:
        raise InvalidInput("page is too deep", details={"page": FieldError(code="above_maximum", message="The page starts past the most rows a list can skip")})
    return number, size


@dataclass(frozen=True)
class _Ordering:
    """One key of `order_by()`: a field of the model, or something related (`related`; `column` is then its field)."""

    column: str
    descending: bool
    related: RelatedSort | None = None


@dataclass(frozen=True, slots=True)
class _SortKey:
    """One key of the ORDER BY as SQL; a nullable one sorts its nulls last."""

    expression: ColumnElement[Any]
    nullable: bool
    descending: bool


class Query[M: "Model"]:
    """A scoped, immutable query over one model. Build with `Model.query()` / `Model.where(...)`."""

    __slots__ = ("_model", "_conditions", "_ordering", "_limit", "_deleted", "_offset", "_lock", "_loads")

    def __init__(
        self,
        model: type[M],
        conditions: tuple[Condition, ...] = (),
        ordering: tuple[_Ordering, ...] = (),
        limit: int | None = None,
        deleted: Deleted = "hide",
        offset: int | None = None,
        lock: _Lock | None = None,
        loads: Tree = _NOTHING,
    ) -> None:
        self._model = model
        self._conditions = conditions
        self._ordering = ordering
        self._limit = limit
        self._deleted: Deleted = deleted
        self._offset = offset
        self._lock = lock
        self._loads = loads

    @property
    def model(self) -> type[M]:
        return self._model

    def __repr__(self) -> str:
        return f"<Query {self._model.__name__}: {len(self._conditions)} filter(s)>"

    # --- building -------------------------------------------------------------------------------

    def where(self, *groups: Q, **filters: Any) -> "Query[M]":
        """Add filters (all must match): `field=value` or `field__<lookup>=value`, and `bast.Q` groups for OR.

        Lookups: gt, gte, lt, lte, in, contains (case-insensitive substring, folding only ASCII
        case on SQLite; `%`, `_` and `[` are literal), isnull (bool).

        A relation's name takes a query of the related model: `Note.where(notebook=Notebook.where(name="Home"))`, and
        for a has-many `Notebook.where(notes=Note.where(pinned=True))`, the notebooks with at least one such note,
        each once. The related query is scoped as if it ran on its own (`bast.models.relations`).
        """
        for group in groups:
            if not isinstance(group, Q):  # pyright: ignore[reportUnnecessaryIsInstance]
                raise TypeError(f"where() takes filters as keywords, or bast.Q groups; got {type(group).__name__}")
        added = tuple(self._group_condition(group) for group in groups)
        added += tuple(self._filter_condition(key, value) for key, value in filters.items())
        return Query(self._model, self._conditions + added, self._ordering, self._limit, self._deleted, self._offset, self._lock, self._loads)

    def _and(self, condition: ColumnElement[bool]) -> "Query[M]":
        """This query with one more SQL `condition` (for Bast's own code; apps use `where`)."""
        return Query(self._model, self._conditions + (condition,), self._ordering, self._limit, self._deleted, self._offset, self._lock, self._loads)

    def order_by(self, *fields: str | Related) -> "Query[M]":
        """Replace the ordering: `order_by("-total", "id")`; `-` sorts descending. Nulls sort last.

        `bast.Related` sorts by a field of a parent, or by a total of the records it has:
        `order_by(Related("notebook", "name"))`, `order_by(-Related("tasks", Count()))`."""
        return Query(self._model, self._conditions, tuple(map(self._order_of, fields)), self._limit, self._deleted, self._offset, self._lock, self._loads)

    def _order_of(self, spec: str | Related) -> _Ordering:
        if isinstance(spec, Related):
            sort, descending = related_sort(self._model, spec)
            return _Ordering("" if sort.column is None else sort.column.name, descending, sort)
        descending = spec.startswith("-")
        name = spec[1:] if descending else spec
        column = self._column(name, f"Cannot order by {spec!r}")
        if is_json_dict(self._python_type(column.name)):
            raise InvalidInput(f"Cannot order by {name!r}", details={name: FieldError(code="not_orderable", message="Not orderable")})
        return _Ordering(column.name, descending)

    def with_related(self, *relations: str) -> "Query[M]":
        """Load these relations of every record the query returns, so that each reads as an attribute:

            notes = await Note.query().with_related("notebook", "tag_links.tag").get()
            notes[0].notebook.name

        A dot leads to the next relation. A belongs-to is the record, or None when there is none or the caller may not
        read it; a has-many is a list, by id, of at most `MAX_PAGE_SIZE` records for each parent. The related records are read
        as a query of their own model reads them, one statement for each relation named (more for a long list), whatever
        the number of records. Calls add up. For `get()`, `first()`, `first_or_fail()`, `paginate()` and `page()`;
        `count()` ignores it, `aggregate()` and `update()` refuse it. See `bast.models.related_load`."""
        loads = add_paths(self._model, self._loads, relations)
        return Query(self._model, self._conditions, self._ordering, self._limit, self._deleted, self._offset, self._lock, loads)

    def limit(self, n: int) -> "Query[M]":
        """Return at most `n` rows from `get()` (ignored by `paginate()`, which has its own page size)."""
        if isinstance(n, bool) or not isinstance(n, int) or n < 0:  # pyright: ignore[reportUnnecessaryIsInstance]
            raise InvalidInput("limit must be a non-negative integer", details={"limit": FieldError(code="must_be_non_negative", message="Must be a non-negative integer")})
        return Query(self._model, self._conditions, self._ordering, n, self._deleted, self._offset, self._lock, self._loads)

    def offset(self, n: int) -> "Query[M]":
        """Skip the first `n` rows of `get()`, `first()` and `count()`, in the query's order (ignored by `paginate()`
        and `page()`, which place their own pages). The rows skipped are this query's rows: the organization filter,
        the actor's scopes and the soft-delete filter apply first. A deep offset still reads every row it skips;
        see `page()`."""
        if isinstance(n, bool) or not isinstance(n, int) or n < 0:  # pyright: ignore[reportUnnecessaryIsInstance]
            raise InvalidInput("offset must be a non-negative integer", details={"offset": FieldError(code="must_be_non_negative", message="Must be a non-negative integer")})
        if n > BIGINT_MAX:
            raise InvalidInput(f"offset must be at most {BIGINT_MAX}", details={"offset": FieldError(code="above_maximum", message=f"At most {BIGINT_MAX}")})
        return Query(self._model, self._conditions, self._ordering, self._limit, self._deleted, n, self._lock, self._loads)

    def with_deleted(self) -> "Query[M]":
        """Read every row of a `bast.SoftDelete` model, deleted or not. `ConfigurationError` on any other model."""
        return self._with(self._soft_delete_state("include"))

    def only_deleted(self) -> "Query[M]":
        """Read only the deleted rows of a `bast.SoftDelete` model. `ConfigurationError` on any other model."""
        return self._with(self._soft_delete_state("only"))

    def alive(self) -> "Query[M]":
        """Read only the live rows: the default, so this undoes `with_deleted()` or `only_deleted()`. On a model
        without soft delete every row is live, and this changes nothing."""
        return self._with("hide")

    def _beyond_filters(self) -> str | None:
        """The first thing this query asks for that a related query cannot (`bast.models.relations`), or None."""
        asked = {"order_by": self._ordering, "limit": self._limit is not None, "offset": self._offset is not None, "for_update": self._lock, "with_related": self._loads}
        return next((name for name, value in asked.items() if value), None)

    def _with(self, deleted: Deleted) -> "Query[M]":
        return Query(self._model, self._conditions, self._ordering, self._limit, deleted, self._offset, self._lock, self._loads)

    def for_update(self, *, key_share: bool = False, nowait: bool = False, skip_locked: bool = False) -> "Query[M]":
        """Lock the rows this query reads until the transaction ends: `get()`, `first()`, `first_or_fail()` and
        `paginate()` then read them with a row lock, scoped as ever (the organization filter, the actor's scopes,
        the filters), and refresh any of them the context already holds.

            org = await Organization.where(id=ctx.organization_id).for_update(key_share=True).first_or_fail()
            seat = await Seat.where(member_id=member.id).for_update().first()

        `key_share`: PostgreSQL's `FOR NO KEY UPDATE`, which lets other transactions insert rows that reference the
        locked one; elsewhere the same lock. `nowait`: a row another transaction has locked is `Busy` at once, not
        waited for. `skip_locked`: rows another transaction has locked are left out. Not both. SQLite has no row
        locks: the lock takes its database write lock first, so lockers (and writers) take turns. A lock is a
        write: refused in a read-only context. `count()`, `aggregate()`, `page()` and `update()` of a locked query
        are refused. So is a lock of a global model whose rows belong to an organization through a column, unless
        the query filters that column (`=` or `__in`), as `update()` is. With `offset()`, the rows skipped may be
        locked too (PostgreSQL locks them). A later `for_update` replaces this one. See
        "Locking rows" in the models guide."""
        if nowait and skip_locked:
            raise ConfigurationError("for_update: nowait and skip_locked cannot be combined; choose one")
        lock = _Lock(key_share=key_share, nowait=nowait, skip_locked=skip_locked)
        return Query(self._model, self._conditions, self._ordering, self._limit, self._deleted, self._offset, lock, self._loads)

    def _unlocked(self, operation: str) -> None:
        """`ConfigurationError` when this query is locked: `operation` locks nothing a caller could hold."""
        if self._lock is not None:
            raise ConfigurationError(f"{operation}() of a locked query is refused: drop for_update(), which locks rows only for get(), first(), first_or_fail() and paginate()")

    def _soft_delete_state(self, deleted: Deleted) -> Deleted:
        from bast.models.soft_delete import is_soft_delete

        if not is_soft_delete(self._model):
            raise ConfigurationError(f"{self._model.__name__} has no soft delete: inherit bast.SoftDelete")
        return deleted

    def aggregate(self, **outputs: "str | Measure | Bucket") -> "Aggregate[M]":
        """Group and summarise instead of loading records: `aggregate(status="status", n=Count())`.

        Each keyword names one output column: a field name or a bucket (`Day`, `Month`, `Year`) is a
        group key, a measure (`Count`, `Sum`, `Avg`, `Min`, `Max`) summarises each group, and at least
        one measure is needed. The query's filters and scopes apply as for `get()`; its own `order_by`
        and `limit` are refused, since they are said on the aggregate. See `bast.models.aggregate`.
        """
        from bast.models.aggregate import build_aggregate

        self._unlocked("aggregate")
        return build_aggregate(self, outputs)

    # --- running --------------------------------------------------------------------------------

    async def get(self) -> list[M]:
        """Run the query and return every matching record, in the query's order.

        Scoped like every query: the actor's scopes apply, and for a model that belongs to an
        organization, only the current organization's records.
        """
        ctx = current_context()
        refuse_no_organization(ctx, self._model, self._loads)
        statement, keys = self._sorted(ctx, self._select(ctx))
        statement = statement.order_by(*_order_clauses(keys, dialect_name(ctx.session)))
        if self._limit is not None:
            statement = statement.limit(self._limit)
        if self._offset:
            statement = statement.offset(self._offset)
        result = await self._run(ctx, statement)
        records = cast(list[M], list(result.scalars().all()))
        await load_tree(records, self._loads)
        return records

    async def first(self) -> M | None:
        """The first matching record in the query's order, or None."""
        items = await self.limit(1).get()
        return items[0] if items else None

    async def _only(self) -> M | None:
        """The one record the query can match (an id lookup): scoped like any query, but with no
        ordering to add, since at most one row matches."""
        ctx = current_context()
        result = await self._run(ctx, self._select(ctx).limit(1))
        return cast(M | None, result.scalars().first())

    async def first_or_fail(self) -> M:
        """The first matching record in the query's order; `NotFound` when there is none."""
        item = await self.first()
        if item is None:
            raise NotFound(f"{self._model.__name__} not found")
        return item

    async def count(self) -> int:
        """How many records match (after the query's `offset` and at most its `limit`), scoped like `get()`."""
        self._unlocked("count")
        ctx = current_context()
        table = self._model.__table__
        inner = select(table.c.id).where(*self._scoped_conditions(ctx))
        if self._limit is not None or self._offset:
            inner, keys = self._sorted(ctx, inner)
            inner = inner.order_by(*_order_clauses(keys, dialect_name(ctx.session))).limit(self._limit).offset(self._offset or None)
        result = await _execute(ctx.session, select(func.count()).select_from(inner.subquery()))
        return int(result.scalar_one())

    async def paginate(self, first: int | None = None, after: str | None = None) -> Page[M]:
        """A page of at most `first` items (default `default_page_size`, capped at `max_page_size`).

        The cursor carries the sort values of the page's last record, so ordering by a hidden field is refused."""
        self._refuse_order_no_cursor_may_carry()
        settings = get_settings()
        size = settings.default_page_size if first is None else first
        if isinstance(size, bool) or not isinstance(size, int) or size < 1:  # pyright: ignore[reportUnnecessaryIsInstance]
            raise InvalidInput("first must be a positive integer", details={"first": FieldError(code="must_be_positive", message="Must be a positive integer")})
        size = min(size, settings.max_page_size)

        ctx = current_context()
        refuse_no_organization(ctx, self._model, self._loads)
        statement, keys = self._sorted(ctx, self._select(ctx))
        if after is not None:
            statement = statement.where(_after(keys, self._decode_cursor(after)))
        # What a cursor needs and the record does not hold: the related value of each `Related` key.
        related = [key.expression.label(f"_sort_{n}") for n, (key, order) in enumerate(zip(keys, self._full_ordering())) if order.related]
        statement = statement.add_columns(*related).order_by(*_order_clauses(keys, dialect_name(ctx.session))).limit(size + 1)
        rows = (await self._run(ctx, statement)).all()
        items = [cast(M, row[0]) for row in rows[:size]]
        next_cursor = self._encode_cursor(items[-1], rows[size - 1][1:]) if len(rows) > size else None
        await load_tree(items, self._loads)
        return Page(items=items, next_cursor=next_cursor)

    async def page(self, number: int = 1, size: int | None = None) -> OffsetPage[M]:
        """Page `number` (from 1) of `size` records (default `default_page_size`, at most `max_page_size`), with the
        total: `OffsetPage(items, total_count, page, page_size, has_next_page)`.

        Two statements, both scoped like `get()` (the organization filter, the actor's scopes, the soft-delete
        filter): a `COUNT` of every matching record, then, unless the page starts past them, the page's rows in the
        query's order (`id` last, so pages are stable) with `LIMIT size OFFSET (number - 1) * size`. A `limit` or
        `offset` already on the query is ignored, as `paginate()` ignores `limit`. A bad `number` or `size`, or a
        `size` over `max_page_size`, is `InvalidInput` (`page`, `page_size`).

        The database still reads every row an offset skips, so a deep page costs more than an early one, and the
        count reads every matching row; rows written between two calls shift the pages. `paginate()` has neither
        cost nor shift: prefer it for large or fast-changing lists, feeds and exports."""
        self._unlocked("page")  # its COUNT locks nothing, so the total could not be held
        number, size = page_bounds(number, size)
        refuse_no_organization(current_context(), self._model, self._loads)
        whole = self._unbounded()
        total = await whole.count()
        skipped = (number - 1) * size
        items: list[M] = []
        if skipped < total:
            items = await whole.offset(skipped).limit(size).get()
        return OffsetPage(items=items, total_count=total, page=number, page_size=size, has_next_page=number * size < total)

    def _unbounded(self) -> "Query[M]":
        """This query without its `limit`, `offset` and lock."""
        return Query(self._model, self._conditions, self._ordering, None, self._deleted, loads=self._loads)

    async def update(self, **values: Any) -> int:
        """Set `values` on every record the query matches, in one UPDATE; return how many rows it changed.

            await Ticket.where(id=ticket.id, completed_at=None).update(step=3)   # 1, or 0 once completed
            await Session.where(last_seen__lt=cutoff).update(active=False)       # every stale row

        The rows written are exactly the rows `get()` would return: the organization filter, the actor's scopes and
        the soft-delete filter apply. The save's rules apply too (context, read-only, organization, references,
        `updated_at` and `updated_by`); values are not converted. Refused for change-logged and append-only models,
        models with realtime subscriptions, and values in a searchable model's search entry; the query may have no
        `order_by` or `limit`. See `bast.models.bulk`."""
        from bast.models.bulk import update_rows

        self._unlocked("update")
        return await update_rows(self, values)

    # --- scoping --------------------------------------------------------------------------------

    def _scoped_conditions(self, ctx: Context, *, derived: bool = False) -> list[ColumnElement[bool]]:
        """Everything a row must meet to be read by this query in `ctx`, as SQL. `derived`: see `build_condition`."""
        from bast.models.soft_delete import is_soft_delete
        from bast.policies import apply_scopes

        scoped = apply_scopes(self._model, ctx.actor, self)
        if not isinstance(scoped, Query) or scoped.model is not self._model:  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ConfigurationError(f"A policy scope for {self._model.__name__} must return a query of it")
        # `apply_scopes` made sure that this query's own conditions come first, unchanged.
        if any(reaches_related(condition) for condition in scoped._conditions[len(self._conditions) :]):
            raise ConfigurationError(f"A policy scope for {self._model.__name__} cannot filter through a relation")
        conditions = [build_condition(condition, ctx, derived=derived) for condition in scoped._conditions]
        # The organization filter is added after the scopes, so no scope can remove or widen it.
        if self._model.__bast__.tenant:
            org_column = self._model.__table__.c["organization_id"]
            org = ctx.organization_id
            if org is None:
                refuse(ctx)
            conditions.insert(0, org_column == org if org is not None else false())
        # Then the deleted-row filter: this query's own choice, never a scope's, and for system actors too.
        if self._deleted != "include" and is_soft_delete(self._model):
            conditions.insert(1 if self._model.__bast__.tenant else 0, self._deleted_condition())
        return conditions

    def _deleted_condition(self) -> ColumnElement[bool]:
        column = self._model.__table__.c["is_deleted"]
        return column == (true() if self._deleted == "only" else false())

    def _select(self, ctx: Context) -> Select[Any]:  # Select's parameters differ in SQLAlchemy 2.0/2.1
        """The scoped SELECT of this query's records, with its row lock if it has one (`for_update`)."""
        statement = select(self._model).where(*self._scoped_conditions(ctx))
        lock = self._lock
        if lock is None:
            return statement
        if ctx.read_only:  # before any SQL is sent
            raise ctx.refuse_write()
        from bast.models.bulk import refuse_unheld_organization

        refuse_unheld_organization(self, "for_update")  # a lock never reaches another organization's rows
        locked = _locked(
            statement, self._model.__table__, key_share=lock.key_share, nowait=lock.nowait, skip_locked=lock.skip_locked
        )
        return locked.execution_options(populate_existing=True)

    async def _run(self, ctx: Context, statement: Select[Any]) -> Result[Any]:
        """Run `statement` (built by `_select`). A locked query on SQLite, which has no row locks, first takes the
        database's write lock (`_sqlite_write_lock`); with `nowait`, with no busy wait, so it is `Busy` at once
        when another transaction holds it."""
        lock = self._lock
        if lock is not None and dialect_name(ctx.session) == "sqlite":
            await _sqlite_lock(ctx.session, self._model.__table__, nowait=lock.nowait)
        return await _execute(ctx.session, statement)

    def scoped_select(self, ctx: Context) -> Select[Any]:
        """For framework use (search): the `SELECT` of this query's records in `ctx`, scoped as `get()` is
        (organization first, then the actor's policy scopes, then the query's filters), with no ordering.

        Build on it (narrow its columns, join to it), never around it: it is the only scope there is."""
        self._unlocked("scoped_select")
        return self._select(ctx)

    # --- filters --------------------------------------------------------------------------------

    def _column(self, name: str, message: str) -> Column[Any]:
        columns = self._model.__table__.c
        if name not in columns:
            raise InvalidInput(message, details={name: FieldError(code="unknown_field", message=f"Unknown field of {self._model.__name__}")})
        return columns[name]

    def _python_type(self, name: str) -> Any:
        if name in ("id", "organization_id"):
            return int
        if name in ("created_at", "updated_at"):
            return datetime
        return self._model.__bast__.fields[name].python_type

    def _related_condition(self, key: str, value: Any) -> Condition:
        """The filter `key=value` where `key` names a relation: `value` is a query of the related model."""
        relation = self._model.__bast__.relations[key]
        if isinstance(value, Query):
            return related_filter(self._model, relation, cast("Query[Any]", value))
        by_id = "" if relation.column is None else f"filter on {relation.column}, or "
        message = f"A relation: {by_id}pass a query of {relation.target_name}"
        raise InvalidInput(f"Cannot filter on {key!r}", details={key: FieldError(code="unknown_field", message=message)})

    def _filter_condition(self, key: str, value: Any) -> Condition:
        """The filter `key=value`, where `key` names a relation, or a field with or without a lookup."""
        related = key in self._model.__bast__.relations
        return self._related_condition(key, value) if related else self._condition(key, value)

    def _condition(self, key: str, value: Any) -> ColumnElement[bool]:
        name, _, lookup = key.rpartition("__")
        if not name or lookup not in LOOKUPS:
            name, lookup = key, "exact"
        column = self._column(name, f"Cannot filter on {key!r}")
        if isinstance(value, Query):
            links = self._model.__bast__.relations.values()
            use = next((f": use {link.name}=<a query of {link.target_name}>" for link in links if link.column == name), "")
            raise ConfigurationError(f"{self._model.__name__}.{key} takes a value, not a query{use}")
        invalid = _InvalidFilter(key)  # the error is built only when it is raised
        if lookup == "isnull":
            if not isinstance(value, bool):
                raise invalid()
            return column.is_(None) if value else column.is_not(None)
        if lookup == "exact" and value is None:
            return column.is_(None)
        if lookup == "contains":
            if not isinstance(value, str) or not isinstance(column.type, String):
                raise invalid()
            # `ilike` everywhere: ILIKE on Postgres, `lower(col) LIKE lower(:pattern)` elsewhere (so a
            # case-sensitive collation such as utf8mb4_bin still matches), with every wildcard of
            # every supported database escaped and an explicit `ESCAPE '/'`.
            return column.ilike(bindparam(None, value, type_=_ContainsPattern()), escape=_LIKE_ESCAPE)
        if lookup == "in":
            if isinstance(value, str | bytes) or not isinstance(value, Iterable):
                raise invalid()
            return column.in_([self._coerce(name, item, invalid) for item in cast(Iterable[Any], value)])
        coerced = self._coerce(name, value, invalid)
        if lookup == "exact":
            return column == coerced
        if lookup == "gt":
            return column > coerced
        if lookup == "gte":
            return column >= coerced
        if lookup == "lt":
            return column < coerced
        return column <= coerced

    def _group_condition(self, group: Q) -> Condition:
        """One condition for `group` (`bast.Q`), each filter checked as `where()` checks it."""
        if group._parts:  # pyright: ignore[reportPrivateUsage]
            parts = [self._group_condition(part) for part in group._parts]  # pyright: ignore[reportPrivateUsage]
            return group_of(group._operator, parts)  # pyright: ignore[reportPrivateUsage]
        return group_of("and", [self._filter_condition(key, value) for key, value in group._filters.items()])  # pyright: ignore[reportPrivateUsage]

    def filter_value(self, name: str, value: Any) -> Any:
        """For framework use (search): `value` as column `name` holds it, read as `where(name=value)` reads it
        (text forms accepted); `InvalidInput` when it is not one."""
        return self._coerce(name, value, _InvalidFilter(name))

    def _coerce(self, name: str, value: Any, invalid: Callable[[], InvalidInput]) -> Any:
        """`value` as the field's Python type (text forms accepted), or `invalid`."""
        column = self._model.__table__.c[name]
        if value is None:
            if not column.nullable:
                raise invalid()
            return None
        try:
            result = _coerce(self._python_type(name), value)
        except (ValueError, TypeError, InvalidOperation, OverflowError):
            raise invalid() from None
        if isinstance(result, Decimal) and isinstance(column.type, Numeric):
            precision, scale = column.type.precision, column.type.scale
            if precision is not None and result.copy_abs() >= Decimal(10) ** (precision - (scale or 0)):  # copy_abs: no rounding
                raise invalid()
        return result

    # --- ordering and cursors -------------------------------------------------------------------

    def _full_ordering(self) -> tuple[_Ordering, ...]:
        """The ordering plus `id` as the final tie-breaker, so the order is total."""
        if any(order.column == "id" and order.related is None for order in self._ordering):
            return self._ordering
        return (*self._ordering, _Ordering("id", descending=False))

    def _sorted[S: Select[Any]](self, ctx: Context, statement: S) -> tuple[S, list[_SortKey]]:
        """`statement` with a LEFT JOIN for each `Related` key (at most one row for each record), and its sort keys."""
        keys: list[_SortKey] = []
        for order in self._full_ordering():
            if order.related is None:
                column = self._model.__table__.c[order.column]
                keys.append(_SortKey(column, bool(column.nullable), order.descending))
                continue
            if self._lock is not None:  # MariaDB cannot lock the rows of one joined table only
                raise ConfigurationError("for_update() cannot order by Related: it would lock the related rows too")
            table, on, value = order.related.joined(ctx, dialect_name(ctx.session))
            statement = statement.outerjoin(table, on)
            keys.append(_SortKey(value, order.related.nullable, order.descending))
        return statement, keys

    def _refuse_order_no_cursor_may_carry(self) -> None:
        """`ConfigurationError` for an ordering by a hidden field, whose value would be in the cursor (17tnw2bwhac), or
        by a sum of floats. (`Related` takes no hidden field at all.)"""
        from bast._redaction import _hidden_names_of  # pyright: ignore[reportPrivateUsage]

        hidden = _hidden_names_of(self._model)
        for order in self._ordering:
            if order.related is not None:
                if order.related.inexact is not None:
                    raise ConfigurationError(
                        f"paginate() cannot order by a Sum of floats ({order.related.inexact}): two reads may differ in a "
                        "last digit, and a cursor would skip or repeat records; use page()"
                    )
            elif order.column in hidden:
                raise ConfigurationError(
                    f"{self._model.__name__}.{order.column} is hidden: paginate() cannot order by it, because the cursor "
                    "would show its value; use page()"
                )

    def _seals_cursors(self) -> bool:
        """Whether a cursor could hold the primary key of a model with a public id, which is never shown: the model
        itself, one a sort key links to (`order_by("vault_id")`), or one it is sorted through."""
        info = self._model.__bast__
        return info.public_id is not None or any(
            order.column in info.public_references if order.related is None else order.related.sealed for order in self._ordering
        )

    def _encode_cursor(self, item: M, related: Sequence[Any]) -> str:
        """The cursor after `item`; `related` holds the values of its `Related` keys, in order."""
        payload: dict[str, Any] = {"id": item.id}
        if self._ordering:
            values = iter(related)
            payload["v"] = [
                _to_json(getattr(item, order.column) if order.related is None else order.related.shown(next(values)))
                for order in self._ordering
            ]
        raw = json.dumps(payload, separators=(",", ":")).encode()
        if self._seals_cursors():
            from bast.models.ids import seal_cursor

            return seal_cursor(self._model, raw)
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    def _decode_cursor(self, cursor: str) -> list[Any]:
        """The ordering values a cursor carries (matching `_full_ordering()`), or InvalidInput."""
        invalid = _invalid_cursor
        if not isinstance(cursor, str):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise invalid()
        try:
            if self._seals_cursors():
                from bast.models.ids import open_cursor

                opened = open_cursor(self._model, cursor)
                if opened is None:
                    raise invalid()
                text = opened.decode("utf-8")
            else:
                text = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode("utf-8")
        except (ValueError, binascii.Error, UnicodeDecodeError):
            raise invalid() from None
        if too_deep(text, _CURSOR_DEPTH):  # a client's text: `json` would recurse on it (RecursionError, a 500)
            raise invalid()
        try:
            payload: Any = json.loads(text)
        except ValueError:
            raise invalid() from None
        if not isinstance(payload, dict):
            raise invalid()
        payload = cast(dict[str, Any], payload)
        expected_keys = {"id", "v"} if self._ordering else {"id"}
        last_id = payload.get("id")
        if set(payload) != expected_keys or not _is_int(last_id) or not BIGINT_MIN <= last_id <= BIGINT_MAX:
            raise invalid()
        if not self._ordering:
            return [last_id]
        raw_values = payload["v"]
        if not isinstance(raw_values, list):
            raise invalid()
        raw_values = cast(list[Any], raw_values)
        if len(raw_values) != len(self._ordering):
            raise invalid()
        values = [
            self._coerce(order.column, raw, invalid) if order.related is None else order.related.read(raw, invalid)
            for order, raw in zip(self._ordering, raw_values)
        ]
        if len(self._full_ordering()) > len(self._ordering):
            values.append(last_id)
        return values


def _order_clauses(keys: Sequence[_SortKey], dialect: str) -> list[ColumnElement[Any]]:
    """ORDER BY keys: a nullable one sorts its nulls last in either direction (`nulls_last`)."""
    clauses: list[ColumnElement[Any]] = []
    for key in keys:
        clause = key.expression.desc() if key.descending else key.expression.asc()
        clauses.extend(nulls_last(clause, dialect) if key.nullable else (clause,))
    return clauses


def _after(keys: Sequence[_SortKey], values: Sequence[Any]) -> ColumnElement[bool]:
    """Rows strictly after `values` in the order of `keys` (keyset pagination).

    Compares key by key in the order `_order_clauses` sorts: for a nullable one, its null rank (non-null before null, the
    first key of `nulls_last`) and then its value in the requested direction. So a row after a non-null value is one beyond
    it or a null, and after a null only a null with a later tie-breaker. The predicates are plain comparisons and
    `IS NULL` tests (index-friendly), the same on every database."""
    alternatives: list[ColumnElement[bool]] = []
    equal_so_far: list[ColumnElement[bool]] = []
    for key, value in zip(keys, values, strict=True):
        if value is None:  # nothing sorts after a null except the following keys
            equal_so_far.append(key.expression.is_(None))
            continue
        bound = literal(value, key.expression.type)  # SQLAlchemy refuses `>` with a plain True or False
        beyond = key.expression < bound if key.descending else key.expression > bound
        if key.nullable:
            beyond = or_(beyond, key.expression.is_(None))
        alternatives.append(and_(*equal_so_far, beyond))
        equal_so_far.append(key.expression == value)
    return or_(*alternatives) if alternatives else false()


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _coerce(python_type: Any, value: Any) -> Any:
    """Convert a filter or cursor value to `python_type`; raises ValueError/TypeError if it isn't one."""
    if isinstance(value, bool) and python_type is not bool:
        raise TypeError("a bool is not a number, text or date")
    if python_type is int:
        number = value if isinstance(value, int) else int(value) if isinstance(value, str) else None
        if number is None or not BIGINT_MIN <= number <= BIGINT_MAX:
            raise ValueError("not a 64-bit integer")
        return number
    if python_type is float:
        if not isinstance(value, int | float | str):
            raise TypeError("not a number")
        result = float(value)
        if result != result or result in (float("inf"), float("-inf")):
            raise ValueError("not a finite number")
        return result
    if python_type is Decimal:
        if isinstance(value, float):
            value = str(value)
        if not isinstance(value, Decimal | int | str):
            raise TypeError("not a number")
        result = Decimal(value)
        if not result.is_finite():
            raise ValueError("not a finite number")
        return result
    if python_type is bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.lower() in ("true", "false", "1", "0"):
            return value.lower() in ("true", "1")
        raise ValueError("not a boolean")
    if python_type is datetime:
        if isinstance(value, datetime):
            return value
        if isinstance(value, str):
            return datetime.fromisoformat(value)
        raise TypeError("not a datetime")
    if python_type is date:
        if isinstance(value, date) and not isinstance(value, datetime):
            return value
        if isinstance(value, str):
            return date.fromisoformat(value)
        raise TypeError("not a date")
    if python_type is UUID:
        return as_uuid(value)
    if python_type is str or literal_values(python_type) is not None:
        if isinstance(value, str):
            value.encode()  # a UnicodeEncodeError is a ValueError: half a character, which no driver can send
            return value
        raise TypeError("not text")
    raise TypeError("this field cannot be compared")  # JSON fields: only `isnull` / `=None`


async def _execute(session: AsyncSession, statement: Executable, params: Mapping[str, Any] | None = None) -> Result[Any]:
    """Run a statement (with `params` for its bound parameters); a value the database rejects is the caller's
    input error, not a crash."""
    try:
        return await session.execute(statement, params)
    except StatementError as exc:
        if isinstance(exc, DBAPIError) and not is_refused_value(exc):
            raise
        refused = refused_pending_change(exc)
        if refused is None and is_constraint_refusal(exc):  # the statement's own row: `update()` answers it
            raise
        refused = refused or refused_input("Invalid query value", refusal_of(exc))
    # Raised outside the `except`: no __cause__ or __context__ (the error holds the values the query compared).
    raise refused


async def _sqlite_lock(session: AsyncSession, table: Any, *, nowait: bool) -> None:
    """Take SQLite's write lock for the session's transaction: on its connection, so the ORM's bulk-write hooks
    (cache invalidation, the search warning) never see it. With `nowait`, the connection's busy timeout is 0
    for that one statement and then put back."""
    connection = await session.connection()
    if not nowait:
        await connection.execute(_sqlite_write_lock(table))
        return
    waited = int((await connection.exec_driver_sql("PRAGMA busy_timeout")).scalar_one())
    try:
        await connection.exec_driver_sql("PRAGMA busy_timeout = 0")
        await connection.execute(_sqlite_write_lock(table))
    except BaseException:
        await _put_back_busy_timeout(connection, waited, failing=True)
        raise
    await _put_back_busy_timeout(connection, waited, failing=False)


async def _put_back_busy_timeout(connection: Any, waited: int, *, failing: bool) -> None:
    """Restore the connection's busy timeout after a `nowait` lock, so the pool never hands out a connection that
    never waits. A connection already invalidated (cancelled mid-statement) is thrown away with its setting; one
    whose timeout cannot be put back is invalidated. When the lock itself failed (`failing`), a database error of the
    restore never replaces the lock's error; a cancellation, of the lock or of the restore, is always raised. (The
    context's failure audit write, next, does not replace a cancellation either: `DatabaseSessions.scope`.)"""
    if connection.invalidated:
        return
    try:
        await connection.exec_driver_sql(f"PRAGMA busy_timeout = {waited}")
    except BaseException as exc:
        await connection.invalidate()
        if not failing or not isinstance(exc, Exception):
            raise  # a cancellation of the restore itself is never swallowed


class _InvalidFilter:
    """Builds the InvalidInput for a bad value of filter `key` (only when one is raised)."""

    __slots__ = ("key",)

    def __init__(self, key: str) -> None:
        self.key = key

    def __call__(self) -> InvalidInput:
        return InvalidInput(f"Invalid filter value for {self.key!r}", details={self.key: FieldError(code="invalid_value", message="Invalid value")})


def _invalid_cursor() -> InvalidInput:
    return InvalidInput("Invalid cursor", details={"after": FieldError(code="invalid_cursor", message="Invalid cursor")})


def _to_json(value: Any) -> Any:
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Decimal | datetime | date):
        return str(value) if isinstance(value, Decimal) else value.isoformat()
    return value
