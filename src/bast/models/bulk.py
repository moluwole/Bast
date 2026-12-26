"""`Query.update(**values)`: one scoped UPDATE, returning how many rows it changed (17tnw2bv7wd).

The statement's WHERE is the query's read scope (`Query._scoped_conditions`): the context's organization, the live
rows of a soft-delete model unless the query asks for the deleted ones, the actor's policy scopes, then the query's
filters. So nobody updates a row they could not read, and a filter on a value that must still hold makes the call a
compare-and-set: `Ticket.where(id=t.id, completed_at=None).update(step=3)` returns 1 or 0.

The statement never reaches the flush, where `save()`'s rules are enforced (`bast.models.persistence`), so this
module enforces them itself, before the statement:

- a context (MissingContextError), a writable one (an action declared `mutates = False`: ConfigurationError), and an
  organization for a tenant model (PolicyDenied, as for a save);
- at least one value, each for a declared field, of the field's own type (no conversion: `"5"` is not an int) and
  within its rules (a `Literal`'s values, `max_length`, a `Decimal`'s digits, None only where the field allows it);
  never `id`, `created_at`, `updated_at`, `organization_id` or `is_deleted` (InvalidInput naming the field);
- a belongs-to id must name a row the save's reference check accepts (`persistence.check_reference`): checked once,
  since every row gets the same value;
- `updated_at` moves (the column's own `onupdate`), and a model with `updated_by` (`bast.auth.UserStamps`) is stamped
  with the acting user unless the values set it.

Refused outright (ConfigurationError), because their every write must be recorded row by row and one statement does
not say which rows it wrote: a `bast.ChangeLogged` model, an append-only model, a model with realtime subscriptions,
and, on a searchable model, values touching a field its search entry holds (`Meta.search` text, filters, facets).
Values touching none leave every entry as it is, so the search layer's bulk-write warning is not logged for them
(`SEARCH_SAFE`). A query with `order_by` or `limit` is refused too: an UPDATE with a LIMIT is not portable.

A global model whose rows belong to an organization through a column (`organization_id`, or a belongs-to
`Organization`, as `Membership` and `Invitation` do: `extensions.organization_column`) gets no organization filter,
for a read as for an update. So `update()` on one is refused (ConfigurationError naming the model and the column)
unless the query itself filters that column, with `=` or `in` outside any OR, in every context, a system job's
too. Its value is never set either: a row does not move to another organization.

Pending changes in the session are flushed first, through the flush's checks. Records of the model already loaded in
the session read the new values afterwards (`synchronize_session="fetch"`). A value the database refuses (a unique
clash) is InvalidInput, as for a save. The count is the rows the WHERE matched: each of them is written, since
`updated_at` changes, so it is the rows changed on every database.
"""

from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final, cast
from uuid import UUID

from sqlalchemy import BinaryExpression, BooleanClauseList, ColumnElement, CursorResult, Numeric, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.sql import operators

from bast._context import current_context
from bast._missing_organization import refuse
from bast.database.refusal import is_constraint_refusal, refused_input, refusal_of
from bast.errors import ConfigurationError, FieldError, InvalidInput, PolicyDenied
from bast.models.fields import FieldSpec, fits_digits, is_json_dict, literal_values

if TYPE_CHECKING:
    from bast.models.base import Model
    from bast.models.query import Query

SEARCH_SAFE: Final = "bast_search_safe"
"""The execution option `update()` sets once it checked its values leave every search entry as it is: the search
layer's warning about bulk writes (`bast.search.indexing`) is not logged for such a statement."""
NOT_UPDATED: Final[frozenset[str]] = frozenset({"id", "created_at", "updated_at", "organization_id", "is_deleted"})
"""Columns `update()` never sets: generated ones, the organization, and the soft-delete flag (`soft_delete()`)."""


async def update_rows(query: "Query[Any]", values: dict[str, Any]) -> int:
    """`query.update(**values)`: see the module docstring."""
    from bast.models.persistence import check_reference, stamp_user_id
    from bast.models.query import _execute  # pyright: ignore[reportPrivateUsage]

    model = query.model
    _refuse_model(query, values)
    ctx = current_context()
    if ctx.read_only:
        raise ctx.refuse_write()
    info = model.__bast__
    if info.tenant and ctx.organization_id is None:
        refuse(ctx)
        raise PolicyDenied(f"A {model.__name__} belongs to an organization, and this context has none")
    if not values:
        raise InvalidInput("update() needs at least one value")
    owned_by = _organization_column(model)
    written = {name: _value(model, name, value, owned_by) for name, value in values.items()}
    for name, value in written.items():
        spec = info.fields[name]
        if spec.relation is not None and value is not None:
            await check_reference(ctx, model, name, info.relations[spec.relation], value)
    stamp = info.relations.get("updated_by") if "updated_by" in info.stamps else None
    if stamp is not None and stamp.column is not None and stamp.column not in written:
        written[stamp.column] = stamp_user_id(ctx)
    statement = (
        update(model)
        .where(*query._scoped_conditions(ctx))  # pyright: ignore[reportPrivateUsage]
        .values(**written)
        .execution_options(synchronize_session="fetch", **{SEARCH_SAFE: True})
    )
    try:
        result = cast("CursorResult[Any]", await _execute(ctx.session, statement))  # a refused value: InvalidInput
    except DBAPIError as exc:
        if not is_constraint_refusal(exc):
            raise
        refused = refusal_of(exc)
    else:
        return result.rowcount
    # Raised outside the `except`: no __cause__ or __context__ (the error holds the values written).
    raise refused_input(f"This update of {model.__name__} conflicts with existing data or is missing a required value", refused)


def _refuse_model(query: "Query[Any]", values: dict[str, Any]) -> None:
    from bast.models.changes import is_append_only, is_change_logged

    model = query.model
    name = model.__name__
    if is_change_logged(model):
        raise ConfigurationError(f"{name} is ChangeLogged: update() would leave its changes unrecorded; save each record")
    if is_append_only(model):
        raise ConfigurationError(f"{name} is append-only: its rows are never changed")
    if model.__bast__.subscriptions:
        raise ConfigurationError(
            f"{name} has realtime subscriptions: update() would publish no change; save each record"
        )
    search = model.__bast__.search
    if search is not None:
        held = {field for field, _ in search.text} | set(search.filters) | set(search.facets)
        touched = sorted(_search_columns(model, held) & set(values))
        if touched:
            raise ConfigurationError(
                f"{name}.{touched[0]} is in its search entry: update() would leave the entry stale; save each record"
            )
    refuse_unheld_organization(query, "update")
    if query._ordering:  # pyright: ignore[reportPrivateUsage]
        raise ConfigurationError("update() takes no order_by: it writes every matching row")
    if query._limit is not None:  # pyright: ignore[reportPrivateUsage]
        raise ConfigurationError("update() takes no limit: it writes every matching row")
    if query._offset:  # pyright: ignore[reportPrivateUsage]
        raise ConfigurationError("update() takes no offset: it writes every matching row")


def refuse_unheld_organization(query: "Query[Any]", operation: str) -> None:
    """`ConfigurationError` when `query` is of a global model whose rows belong to an organization through a column
    and does not filter that column to one organization (`=` or `in`, outside any OR): `operation` (`update`, or
    `for_update`, `Query.for_update`'s lock) would then reach every organization's rows."""
    owned_by = _organization_column(query.model)
    if owned_by is not None and not _holds_to_one_organization(query, owned_by):
        raise ConfigurationError(
            f"{query.model.__name__} rows belong to an organization through {owned_by}, and a global model gets no "
            f"organization filter: {operation}() needs the query to filter {owned_by} (`where({owned_by}=...)`)"
        )


def _organization_column(model: type["Model"]) -> str | None:
    """The column tying each row of a global model to an organization, or None (a tenant model's own filter
    covers it)."""
    from bast.models.extensions import organization_column

    return None if model.__bast__.tenant else organization_column(model)


def _holds_to_one_organization(query: "Query[Any]", column_name: str) -> bool:
    """Whether the query's own filters fix `column_name` with `=` or `in`: a condition every row must meet,
    so one outside any OR (an AND of them is looked into)."""
    column = query.model.__table__.c[column_name]
    pending: list[ColumnElement[Any]] = list(query._conditions)  # pyright: ignore[reportPrivateUsage]
    while pending:
        condition = pending.pop()
        if isinstance(condition, BooleanClauseList) and condition.operator is operators.and_:
            pending.extend(condition.clauses)  # pyright: ignore[reportArgumentType]
        elif (
            isinstance(condition, BinaryExpression)
            and condition.left is column
            and condition.operator in (operators.eq, operators.in_op)
        ):
            return True
    return False


def _search_columns(model: type["Model"], held: set[str]) -> set[str]:
    """The fields `held` names (`Meta.search`), as `update()` takes them: a belongs-to's name stands for its
    `<name>_id`."""
    columns = set(held)
    for name in held:
        relation = model.__bast__.relations.get(name)
        if relation is not None and relation.column is not None:
            columns.add(relation.column)
    return columns


def _value(model: type["Model"], name: str, value: Any, owned_by: str | None) -> Any:
    """`value`, if `update()` may write it to field `name`; else InvalidInput naming the field. `owned_by` is the
    column tying a global model's rows to an organization, which is never set."""
    if name in NOT_UPDATED or name == owned_by:
        hint = ": use soft_delete() or restore()" if name == "is_deleted" else ""
        raise InvalidInput(f"update() cannot set {name}{hint}", details={name: FieldError(code="cannot_be_updated", message="Cannot be updated")})
    spec = model.__bast__.fields.get(name)
    if spec is None:
        raise InvalidInput(f"Cannot update {name!r}", details={name: FieldError(code="unknown_field", message=f"Unknown field of {model.__name__}")})
    if not _is_value_of(model, spec, value):
        raise InvalidInput(f"Invalid value for {name!r}", details={name: FieldError(code="invalid_value", message="Invalid value")})
    return value


def _is_value_of(model: type["Model"], spec: FieldSpec, value: Any) -> bool:
    """Whether `value` is one field `spec` holds, as it is: no conversion."""
    if value is None:
        return spec.nullable
    python_type = spec.python_type
    if isinstance(value, bool):
        return python_type is bool
    if python_type is int:
        return isinstance(value, int) and -(2**63) <= value < 2**63
    if python_type is float:
        if isinstance(value, int):
            return -(2**63) <= value < 2**63  # as an int field holds it, not a number no float can be
        return isinstance(value, float) and value == value and value not in (float("inf"), float("-inf"))
    if python_type is Decimal:
        if not isinstance(value, Decimal | int) or (isinstance(value, Decimal) and not value.is_finite()):
            return False
        column_type = model.__table__.c[spec.name].type
        if isinstance(column_type, Numeric) and column_type.precision is not None:  # as the input check reads it
            return fits_digits(value, column_type.precision, column_type.scale or 0)
        return True
    if python_type is datetime:
        return isinstance(value, datetime)
    if python_type is date:
        return isinstance(value, date) and not isinstance(value, datetime)
    if python_type is UUID:
        return isinstance(value, UUID)
    if is_json_dict(python_type):
        return isinstance(value, dict)
    allowed = literal_values(python_type)
    if allowed is not None:
        return isinstance(value, str) and value in allowed
    if python_type is str:
        return isinstance(value, str) and (spec.max_length is None or len(value) <= spec.max_length)
    return False
