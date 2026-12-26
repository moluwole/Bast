"""Saving, deleting and loading relations of model instances, always in the current `Context`.

Write rules are enforced at one place, the flush boundary (ruling R10): a
`before_flush` listener on every Bast session checks everything about to be
written, however it got into the session (`save()`, an attribute changed without
`save()` and then autoflushed or committed, a cascade, `session.add`). Tenant models exist only
with the `organizations` feature; without it only the read-only rule and the check of values apply.

- a new tenant row takes the context's organization (none in the context: PolicyDenied);
- `organization_id` never changes and must equal the context's organization (else PolicyDenied),
  for inserts, updates and deletes alike;
- nothing at all is written in a read-only context (an action declared `mutates = False`):
  ConfigurationError;
- every value of a new record, and every changed value of a loaded one, is one its field holds (else InvalidInput
  naming each wrong field: `bast.models.values`), so a wrong value is refused before any database sees it;
- every new or changed belongs-to id pointing at a tenant model must exist in the context's
  organization, and not be soft-deleted (else InvalidInput naming the field); with no organization in the
  context such a reference is PolicyDenied, whichever model holds it;
- the same holds for a tenant row's belongs-to a global model whose rows each belong to one organization
  (one that declares an `organization_id` or a belongs-to `Organization`: `Membership`, `Invitation`, an
  app's own): the row it points at must be of the tenant row's organization (17tnw2bux86). A global row's
  link to such a model is not checked: it belongs to no organization to compare.

Once every check passed, the flush records the deleted models' `on_delete` actions (`bast.models.on_delete`):
they run where the database does not, and the instances in the session are fixed up after the flush succeeds.

`save()` and `delete()` are thin: add (or delete) and flush (they only pre-check the same
organization rule without I/O, so a foreign instance is refused even when it has no changes). If the flush is refused they take
back their own change to the session, so a caught error leaves nothing behind to be committed.
"""

from collections.abc import Callable, Iterable, Sequence
from typing import Any, Final, Literal, cast

from sqlalchemy import ColumnElement, column, event, false, select, union_all
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import DBAPIError, StatementError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstanceState, Session, UOWTransaction
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.orm.exc import StaleDataError
from sqlalchemy.sql import visitors
from sqlalchemy.sql.elements import BindParameter, ColumnClause

from bast._context import Context, current_context, current_context_or_none
from bast._missing_organization import refuse
from bast.database.dialect import dialect_name
from bast.database.engine import BastSession
from bast.database.refusal import is_constraint_refusal, is_refused_value, refused_input, refused_write, refusal_of
from bast.database.session import SESSION_CONTEXT_KEY
from bast.errors import (
    BastError,
    ConfigurationError,
    FieldError,
    InvalidInput,
    MissingContextError,
    NotFound,
    PolicyDenied,
)
from bast.models import registry
from bast.models.base import Model
from bast.models.changes import note_changes
from bast.models.extensions import organization_column
from bast.models.on_delete import emulate_delete_actions, fix_up_after_flush, refuse_referenced_deletes, run_delete_actions
from bast.models.query import _execute  # pyright: ignore[reportPrivateUsage]
from bast.models.soft_delete import is_soft_delete
from bast.models.values import check_values
from bast.settings import get_settings
from bast.subscriptions import record_change

# Bind-parameter budget: no statement `load_related` runs may send more bind parameters than its
# database takes. A belongs-to statement sends its keys plus the organization filter's and the policy
# scopes' parameters once; a has-many statement is one bounded select per parent, each repeating those
# parameters plus its own parent key and limit. So the chunk sizes below are maxima: each load counts
# the parameters of the actual scoped conditions (an IN list counts each value) and shrinks its chunk
# until a statement fits `bind_parameter_budget` for the session's dialect.
RELATION_BATCH_CHUNK: Final = 500
"""Belongs-to keys per statement in `load_related` (one IN list), at most."""

RELATION_BATCH_HAS_MANY_CHUNK: Final = 50
"""Has-many parents per statement in `load_related` (one bounded select per parent, joined by
UNION ALL), at most."""

_BIND_PARAMETER_LIMITS: Final[dict[str, int]] = {
    "mssql": 2100,
    "sqlite": 32766,  # SQLite's default from 3.32 (Bast supports 3.35+)
    "postgresql": 32767,
    "mysql": 65535,
    "mariadb": 65535,
    "oracle": 65535,
}
_UNKNOWN_DIALECT_LIMIT: Final = 999
_BIND_PARAMETER_MARGIN: Final = 100


def bind_parameter_limit(dialect: str) -> int:
    """The most bind parameters one statement may send on `dialect` (999 for one not listed)."""
    return _BIND_PARAMETER_LIMITS.get(dialect, _UNKNOWN_DIALECT_LIMIT)


def bind_parameter_budget(dialect: str) -> int:
    """What `load_related` lets one statement use on `dialect`: its limit less a safety margin."""
    limit = bind_parameter_limit(dialect)
    return limit - min(_BIND_PARAMETER_MARGIN, limit // 10)


def _parameter_count(conditions: Iterable[ColumnElement[Any]]) -> int:
    """The bind parameters `conditions` send: one each, an expanding IN list one per value."""
    count = 0
    for condition in conditions:
        for element in visitors.iterate(condition):
            if isinstance(element, BindParameter):
                bind = cast("BindParameter[Any]", element)
                count += len(bind.value) if bind.expanding and bind.value is not None else 1
    return count


async def save(obj: Model) -> None:
    """Insert or update `obj` and flush it, so generated values (`id`, timestamps) are set.

    NotFound when a row it writes is gone (an UPDATE matched nothing: a StaleDataError), e.g. a child an ON
    DELETE cascade deleted after it was loaded. The flush writes every pending change of the session, so the
    message does not name a model: the gone row may be another record's."""
    ctx = current_context()
    session = ctx.session
    was_attached = obj in session
    pending = set(session.new)
    watched = bool(type(obj).__bast__.subscriptions)
    change = _change(obj) if watched else None  # read before the flush, which forgets what changed
    flip = _flip(obj)
    hook = getattr(type(obj), flip, None) if flip is not None else None
    refused: InvalidInput | None = None
    gone = False
    try:
        if type(obj).__bast__.tenant:
            # Same rule as the flush check; also refuses a foreign instance with no pending
            # changes, which the flush would otherwise skip silently.
            _check_organization(ctx, obj, sa_inspect(obj))
        session.add(obj)
        if hook is None:
            await session.flush()
        else:
            await _flush_with_hook(ctx, obj, hook)
        await _load_public_references(session, obj)
    except BastError:
        await _undo_save(session, obj, was_attached, pending)
        raise
    except StatementError as exc:  # a refused row: the transaction is rolled back; the context fails as a whole
        if not is_refused_value(exc):
            raise
        refused = refused_write(f"This {type(obj).__name__}", exc)
    except StaleDataError:  # a row it writes is gone: deleted since it was loaded (an ON DELETE cascade, say)
        gone = True
    if gone:
        raise NotFound("A record this save writes no longer exists")
    if refused is not None:  # raised outside the `except`: no __cause__ or __context__ (the row's values)
        raise refused
    if change is not None:
        record_change(obj, change)


async def _flush_with_hook(ctx: Context, obj: Model, hook: Any) -> None:
    """Flush `obj`'s flip of `is_deleted` and run its hook (`_bast_soft_deleted` or `_bast_restored`) in one savepoint
    inside the context's transaction, so a hook that fails, even one whose error the caller catches, leaves neither
    the flip nor anything it wrote behind to be committed (`obj` is then read back as saved), and a context that fails
    later takes back both. Only saves that flip the flag of a model defining the hook pay for the savepoint.

    - Starting a savepoint flushes whatever else is pending first, outside it. So `obj`'s own unsaved column values
      and belongs-to assignments are set back to their saved ones for that moment, and put again inside the
      savepoint: they go or stay with the hook. A value set on an expired attribute has no saved value in memory:
      those are read first (one query).
    - SQLite's driver sends no BEGIN until the first write, and a SAVEPOINT outside a transaction opens one that its
      RELEASE commits: the transaction is begun explicitly first (`_begin_sqlite`).
    - After a failed hook, every other record written inside the savepoint is expired, not read back: read it
      again (`find`) before using it in the same context. A record the hook added is no longer in the session.
    - The events the hook emitted and the realtime changes recorded inside the savepoint go or stay with it
      (`_buffer_marks`): after a failed hook none of them is delivered, even when the caller commits.
    - A database error inside the savepoint (a refused row, a deadlock) fails the context as a whole, exactly as
      one in a save without a hook does (`_fail_transaction`); only a Bast error the hook raises leaves the context
      usable."""
    session = ctx.session
    state: InstanceState[Any] = sa_inspect(obj)
    table = type(obj).__table__
    columns = set(table.c.keys())
    await _load_unsaved_originals(session, obj, state, columns)
    if not state.attrs["is_deleted"].history.has_changes():  # read back: the flag already said so, no flip
        await session.flush()
        return
    held: dict[str, Any] = {}
    for attr in state.attrs:
        history = attr.history
        if attr.key in columns and history.has_changes() and history.deleted:
            held[attr.key] = state.dict.get(attr.key)
            setattr(obj, attr.key, history.deleted[0])
    # A belongs-to assigned on this save is written to its column only by the flush, so it is held too: expiring
    # it drops the pending assignment (no saved value is needed, nothing is read), and it is assigned again inside.
    # Has-many relations are view-only: they write nothing.
    relations = [
        relation.key for relation in state.mapper.relationships
        if not relation.viewonly and state.attrs[relation.key].history.has_changes()
    ]
    for key in relations:
        held[key] = state.dict.get(key)
    for parent in _new_parents(session, obj):  # an unsaved one too: assigned again inside, it joins the session again
        session.expunge(parent)
    if relations:
        session.expire(obj, relations)
    connection = await session.connection()
    if connection.dialect.name == "sqlite":
        await connection.run_sync(_begin_sqlite)
    nested = await session.begin_nested()
    undo_buffers = _buffer_marks(ctx)
    try:
        for key, value in held.items():
            setattr(obj, key, value)
        await session.flush()
        await hook(obj, ctx)
    except BaseException as exc:
        # A database error, raised as one or turned into a Bast error by a `save()` inside the hook (whose failed
        # flush deactivated the savepoint), fails the context as a whole, as on a save without a hook.
        # A vanished row (StaleDataError) too: there is nothing to read `obj` back from. So does a cancellation inside
        # the driver, which closed the connection: reading `obj` back would fail and replace it (17tnw2btraz).
        refused = isinstance(exc, (DBAPIError, StaleDataError)) or not nested.is_active or connection.invalidated
        await nested.rollback()  # expunges what the hook added, expires what was written inside the savepoint
        undo_buffers()
        if refused:
            await session.run_sync(_fail_transaction, exc)
        else:
            with session.no_autoflush:
                await session.refresh(obj)
        raise
    await nested.commit()


def _buffer_marks(ctx: Context) -> Callable[[], None]:
    """A function that cuts `ctx`'s event buffers back to what they hold now: the events emitted since (app events,
    queued deliveries, the commit's realtime batch when it was started since) and the realtime changes recorded since
    (the batch's messages, its dropped count, the changes seen). Run when the hook's savepoint rolls back, so a caller
    that catches the error and commits delivers none of what the savepoint took back, as search forgets its changes
    (`bast.search.indexing`)."""
    events = len(ctx.pending_events)
    batch = ctx.publish_batch
    messages = len(batch["messages"]) if batch is not None else 0
    dropped = batch["dropped"] if batch is not None else 0
    seen = set(ctx.published_changes)

    def undo() -> None:
        del ctx.pending_events[events:]
        ctx.publish_batch = batch
        if batch is not None:
            del batch["messages"][messages:]
            batch["dropped"] = dropped
        ctx.published_changes = seen

    return undo


def _fail_transaction(session: Session, error: BaseException) -> None:
    """Roll the session's transaction back and leave it failed by `error`, as SQLAlchemy does when a flush outside a
    savepoint fails: every later use of the session, its commit included, raises PendingRollbackError until it is
    rolled back. A database error inside the hook's savepoint (a refused row, a deadlock) would otherwise roll back
    only the savepoint, and a caller that caught it could go on writing and commit. Uses `Session._autobegin_t`,
    `SessionTransaction._begin` and `rollback(_capture_exception=True)`, SQLAlchemy's own flush-failure path (private
    API, pinned by tests/test_builtin_soft_delete.py)."""
    transaction = session._autobegin_t()._begin()  # pyright: ignore[reportPrivateUsage]
    try:
        raise error
    except BaseException:
        transaction.rollback(_capture_exception=True)


async def _load_unsaved_originals(
    session: AsyncSession, obj: Model, state: InstanceState[Any], columns: set[str]
) -> None:
    """Give each changed column of `obj` whose saved value is not in memory (set on an expired attribute) that saved
    value, read from its row, keeping the value set: its history then says what changed, as for a loaded one. A row
    deleted since it was loaded raises StaleDataError (`save()`: NotFound) and fails the context, as a flush whose
    UPDATE matches nothing does."""
    unknown = [
        attr.key for attr in state.attrs
        if attr.key in columns and attr.history.has_changes() and not attr.history.deleted
    ]
    if not unknown:
        return
    table = type(obj).__table__
    with session.no_autoflush:
        result = await session.execute(select(*(table.c[key] for key in unknown)).where(table.c.id == obj.id))
    saved = result.one_or_none()
    if saved is None:  # deleted since it was loaded: NotFound and a failed context, as for an UPDATE matching nothing
        gone = StaleDataError(f"The {type(obj).__name__} row being saved no longer exists")
        await session.run_sync(_fail_transaction, gone)
        raise gone
    for key, value in zip(unknown, saved, strict=True):
        current = state.dict.get(key)
        set_committed_value(obj, key, value)
        setattr(obj, key, current)


def _begin_sqlite(connection: Any) -> None:
    """Begin the transaction SQLite's driver has not begun yet (it waits for the first write), so a savepoint is
    inside it. A plain `BEGIN` is not a write (`bast.database._writes`)."""
    if not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN")


def _saved_deleted(state: InstanceState[Any]) -> bool:
    """Whether the row's saved `is_deleted` (not one set since and never saved) says deleted."""
    history = state.attrs["is_deleted"].history
    saved = history.unchanged or history.deleted
    return bool(saved[0]) if saved else False


def _flip(obj: Model) -> Literal["_bast_soft_deleted", "_bast_restored"] | None:
    """The hook a save of `obj` runs, read before the flush: `_bast_soft_deleted` when it flags a saved row of a
    soft-delete model deleted, `_bast_restored` when it flags one live again, none otherwise (a new row, a row whose
    flag does not change, a model without the mixin). A model defines either hook as `async def (self, ctx)`; `save()`
    runs it with the flip in one savepoint (`_flush_with_hook`). When the hook fails, the records it wrote are
    expired, not read back: read one again before using it in the same context.

    Only `save()` runs the hooks, and so `soft_delete()` and `restore()`. A flip written without `save()`, by an
    autoflush or the commit of an attribute set by hand, or by raw SQL, runs none: every read that checks the
    flag (the scoped queries, and the resolve-time checks of a user, membership or organization) still goes by it."""
    if not is_soft_delete(type(obj)):
        return None
    state: InstanceState[Any] = sa_inspect(obj)
    if state.key is None or not state.attrs["is_deleted"].history.has_changes():
        return None
    return "_bast_soft_deleted" if state.dict.get("is_deleted") else "_bast_restored"


def _change(obj: Model) -> Literal["created", "updated", "deleted"] | None:
    """The realtime event a save of `obj` is: `created` or `updated`, except on a soft-delete model, where flagging
    a row deleted is `deleted`, flagging it live again is `created` (it is back in every list), and a change to a row
    that stays deleted, or a new row saved deleted, is none: nobody can see it."""
    state: InstanceState[Any] = sa_inspect(obj)
    created = state.key is None
    if not is_soft_delete(type(obj)):
        return "created" if created else "updated"
    deleted = bool(state.dict.get("is_deleted"))
    if not created and state.attrs["is_deleted"].history.has_changes():
        return "deleted" if deleted else "created"
    if deleted:
        return None
    return "created" if created else "updated"


async def _load_public_references(session: AsyncSession, obj: Model) -> None:
    """Read the public ids a public id model's output shows for its `<name>_id` columns (`bast.models.ids`)
    once a save left them unread (a new record, or a changed reference): one query, only then. Never left to
    a lazy load, which an async session cannot do."""
    references = type(obj).__bast__.public_references
    if not references:
        return
    unloaded = sa_inspect(obj).unloaded
    stale = [attribute for attribute in references.values() if attribute in unloaded]
    if stale:
        await session.refresh(obj, attribute_names=stale)


async def delete(obj: Model) -> None:
    """Delete a saved `obj`."""
    ctx = current_context()
    state: InstanceState[Any] = sa_inspect(obj)
    if state.key is None:
        if type(obj).__bast__.tenant:
            _check_organization(ctx, obj, state)  # a foreign instance is denied, not "unsaved"
        raise InvalidInput(f"This {type(obj).__name__} has not been saved, so it cannot be deleted")
    session = ctx.session
    was_attached = obj in session
    # Read before the flush: afterwards it may be gone. A soft-deleted row's `deleted` went out when it was flagged.
    announced = is_soft_delete(type(obj)) and _saved_deleted(state)
    record_id = obj.id if type(obj).__bast__.subscriptions and not announced else None
    await session.delete(obj)
    refused: InvalidInput | None = None
    name = type(obj).__name__
    try:
        await session.flush()
    except BastError:
        # Refused before anything was written (another record's pending change, say): the delete is not left pending.
        if session.is_active and obj in session.deleted:
            session.add(obj)
        if not was_attached and obj in session:
            session.expunge(obj)
        raise
    except StatementError as exc:
        if is_constraint_refusal(exc):
            refused = refused_input(f"This {name} is still referenced by other records", refusal_of(exc))
        elif is_refused_value(exc):  # another record's pending change, which the same flush writes
            refused = refused_write(f"A change written while deleting this {name}", exc)
        else:
            raise
    if refused is not None:  # raised outside the `except`: no __cause__ or __context__ (the row's values)
        raise refused
    if record_id is not None:
        record_change(obj, "deleted", record_id=record_id)


async def set_deleted(obj: Model, deleted: bool) -> None:
    """Flag a saved record of a soft-delete model deleted (or live again) and save it: `SoftDelete.soft_delete()` and
    `restore()`. Nothing, no write and no event, when the flag already says so."""
    state: InstanceState[Any] = sa_inspect(obj)
    if state.key is None:
        if type(obj).__bast__.tenant:
            _check_organization(current_context(), obj, state)  # a foreign instance is denied, as `delete()` does
        raise InvalidInput(f"This {type(obj).__name__} has not been saved, so it cannot be deleted")
    if getattr(obj, "is_deleted") == deleted:  # noqa: B009  (declared on SoftDelete, not on Model)
        return
    setattr(obj, "is_deleted", deleted)  # noqa: B010
    await save(obj)  # a refused save puts the flag back (`_undo_save`)


def _refuse_unlinked(target: type[Model]) -> None:
    """A door's call that names no organization is refused a relation to `target`'s records even where the row points
    at none: whether it does is not told."""
    if target.__bast__.tenant and (ctx := current_context_or_none()) is not None:
        refuse(ctx)


async def related(obj: Model, name: str) -> Any:
    """Load a relation through the scoped query API.

    A belongs-to gives the related instance (or None); a has-many gives a list of at most
    `max_page_size` records, ordered by id (page through `Target.where(...)` for more).
    """
    relation = type(obj).__bast__.relations.get(name)
    if relation is None:
        raise InvalidInput(
            f"{type(obj).__name__} has no relation {name!r}", details={name: FieldError(code="unknown_relation", message="Unknown relation")}
        )
    target = _target(relation.target)
    if relation.kind == "belongs_to":
        assert relation.column is not None
        target_id = getattr(obj, relation.column)
        if target_id is None:
            _refuse_unlinked(target)
            return None
        return await target.find(target_id)
    assert relation.remote_column is not None
    own_id = getattr(obj, "id", None)
    if own_id is None:
        _refuse_unlinked(target)
        return []
    cap = get_settings().max_page_size
    return await target.query().where(**{relation.remote_column: own_id}).order_by("id").limit(cap).get()


async def load_related(records: Sequence[Model], name: str) -> list[Any]:
    """Load relation `name` of every record in `records` (all of one model), one result per record
    in order, with the answers of `related()` row by row: a belongs-to gives the instance or None, a
    has-many a list of at most `max_page_size` records by id (the cap applies per parent).

    Each chunk of distinct keys (`RELATION_BATCH_CHUNK` belongs-to keys, `RELATION_BATCH_HAS_MANY_CHUNK`
    has-many parents) costs one statement, scoped exactly like `Target.query()` (organization filter,
    then the actor's policy scopes). A has-many statement cuts each parent to at most `max_page_size`
    rows inside the statement (`ORDER BY id LIMIT max_page_size` per parent, as `related()` does); how
    many rows the database reads to find them depends on its plan and indexes. Internal: the GraphQL
    door batches nested relation fields with it.
    """
    if not records:
        return []
    model = type(records[0])
    if any(type(record) is not model for record in records):
        raise InvalidInput("load_related needs records of one model", details={"records": FieldError(code="mixed_models", message="Mixed models")})
    relation = model.__bast__.relations.get(name)
    if relation is None:
        raise InvalidInput(f"{model.__name__} has no relation {name!r}", details={name: FieldError(code="unknown_relation", message="Unknown relation")})
    ctx = current_context()
    target = _target(relation.target)
    if target.__bast__.tenant and ctx.organization_id is None:
        refuse(ctx)  # before looking at the keys: whether a row points at a record is not told
    if relation.kind == "belongs_to":
        assert relation.column is not None
        keys = [getattr(record, relation.column) for record in records]
        found: dict[Any, Model] = {}
        distinct = _distinct(keys)
        if not distinct:
            return [None] * len(keys)
        # Scoped once, like `Query._select` (organization filter plus the actor's policy scopes), and
        # reused to count the budget and for every chunk; never an unscoped select.
        scoped = target.query()._scoped_conditions(ctx)  # pyright: ignore[reportPrivateUsage]
        budget = bind_parameter_budget(dialect_name(ctx.session))
        size = min(RELATION_BATCH_CHUNK, max(1, budget - _parameter_count(scoped)))
        id_column = target.__table__.c.id
        for chunk in _chunks(distinct, size):
            statement = select(target).where(*scoped, id_column.in_(chunk))
            for row in (await _execute(ctx.session, statement)).scalars().all():
                found[row.id] = row
        return [None if key is None else found.get(key) for key in keys]
    # has-many: each parent's select must stay in step with `Query._select`, i.e. built on the target's
    # `_scoped_conditions` (organization filter plus the actor's policy scopes), never bypassing them.
    # Each parent returns at most `cap` rows, cut inside the statement (`ORDER BY id LIMIT cap`, as
    # `related()` does); how many rows the database reads for that depends on its plan and indexes.
    assert relation.remote_column is not None
    remote = relation.remote_column
    parents = [getattr(record, "id", None) for record in records]
    grouped: dict[Any, list[Model]] = {}
    cap = get_settings().max_page_size
    table = target.__table__
    # Typed like the table's columns: `from_statement` takes each value's result processing (Decimal,
    # datetime, booleans, type decorators) from these, so an untyped column would skip it.
    typed: dict[str, ColumnClause[Any]] = {key: column(col.name, col.type) for key, col in table.c.items()}
    # A public id model's references (`bast.models.ids`) are read in the same statement, each its mapped
    # expression labelled as its attribute, so no row is left to load them one by one.
    mapper = sa_inspect(target)
    extra = list(target.__bast__.public_references.values())
    references = [mapper.attrs[name].expression.label(name) for name in extra]
    typed.update({name: column(name, mapper.attrs[name].expression.type) for name in target.__bast__.public_references.values()})
    names = list(typed.values())
    order = [typed[remote], typed["id"]]
    distinct = _distinct(parents)
    scoped = target.query()._scoped_conditions(ctx) if distinct else []  # pyright: ignore[reportPrivateUsage]
    per_parent = _parameter_count(scoped) + 2  # the scope's parameters, the parent key and the limit
    size = min(RELATION_BATCH_HAS_MANY_CHUNK, max(1, bind_parameter_budget(dialect_name(ctx.session)) // per_parent))
    for chunk in _chunks(distinct, size):
        # Each bounded select is wrapped as a subquery: SQLite refuses ORDER BY/LIMIT on a bare member
        # of a compound select, and MySQL/MariaDB would need parentheses SQLite does not accept.
        # Members name the columns as plain `column()`s over each wrapped select: going through the
        # wrapped selects' `.c` (or an aliased entity over the UNION) would build a proxy of every
        # column for every parent, the bulk of the statement's construction cost.
        bounded = [
            select(table, *references).where(*scoped, table.c[remote] == parent).order_by(table.c.id).limit(cap).subquery()
            for parent in chunk
        ]
        members = [select(*names).select_from(member) for member in bounded]
        rows = members[0] if len(members) == 1 else union_all(*members)
        # `from_statement` loads the rows into `target` by column name.
        statement = select(target, *(typed[name] for name in extra)).from_statement(rows.order_by(*order))
        for row, *values in (await _execute(ctx.session, statement)).all():
            for name, value in zip(extra, values, strict=True):
                if name in sa_inspect(row).unloaded:
                    set_committed_value(row, name, value)
            grouped.setdefault(getattr(row, remote), []).append(row)
    return [[] if parent is None else list(grouped.get(parent, ())) for parent in parents]


def _distinct(keys: Iterable[Any]) -> list[Any]:
    """The distinct non-null `keys`, in first-seen order."""
    return [key for key in dict.fromkeys(keys) if key is not None]


def _chunks(distinct: list[Any], size: int) -> Iterable[list[Any]]:
    """`distinct` in chunks of at most `size`."""
    for start in range(0, len(distinct), size):
        yield distinct[start : start + size]


def _new_parents(session: AsyncSession, obj: Model) -> set[Any]:
    """The unsaved records `obj` holds through its belongs-to relations, and those they hold, except one that another
    record of the session holds too."""
    new = set(session.new)
    if not new:
        return new
    found: set[Any] = set()
    waiting = [obj]
    while waiting:
        for parent in _held_parents(waiting.pop()):
            if parent in new and parent is not obj and parent not in found:
                found.add(parent)
                waiting.append(parent)
    kept = [record for record in session if record is not obj and record not in found]
    while kept:
        for parent in _held_parents(kept.pop()):
            if parent in found:
                found.remove(parent)
                kept.append(parent)
    return found


def _held_parents(record: Any) -> list[Any]:
    """The records `record` holds in memory through relations it writes (a has-many is view-only); reads nothing."""
    state: InstanceState[Any] = sa_inspect(record)
    held = (state.dict.get(relation.key) for relation in state.mapper.relationships if not relation.viewonly)
    return [parent for parent in held if parent is not None]


async def _undo_save(session: AsyncSession, obj: Model, was_attached: bool, pending: set[Any]) -> None:
    """Take back what a refused `save()` put into the session: `obj`, and each new record it holds (an unsaved parent)
    that was not `pending` before, or that joined the session as it was assigned to an `obj` already in it. A loaded `obj` is read back as stored, every change of it. Nothing when the refusal came after the flush had begun to
    write (a change log row's): the transaction is rolled back, and the context fails as a whole."""
    if not session.is_active:
        return
    for added in {*(set(session.new) - pending), *(_new_parents(session, obj) if was_attached else ())}:
        if added is not obj:
            session.expunge(added)
    state: InstanceState[Any] = sa_inspect(obj)
    if not was_attached or state.key is None:
        if obj in session:
            session.expunge(obj)
        return
    columns = set(type(obj).__table__.c.keys())
    changed = [attr.key for attr in state.attrs if attr.history.has_changes()]
    relations = [key for key in changed if key not in columns]
    if relations:
        session.expire(obj, relations)
    restore = [key for key in changed if key in columns]
    if restore:
        with session.no_autoflush:
            await session.refresh(obj, attribute_names=restore)


# --- the flush boundary --------------------------------------------------------------------------


def _before_flush(session: Session, flush_context: UOWTransaction, instances: Iterable[Any] | None) -> None:
    ctx: Context | None = session.info.get(SESSION_CONTEXT_KEY)
    if ctx is not None and ctx.read_only:
        if session.new or session.deleted or any(session.is_modified(obj) for obj in session.dirty):
            raise ctx.refuse_write()
        return
    tenants = registry.has_tenants()
    deleted = set(session.deleted)
    if tenants:
        for obj in deleted:  # a foreign parent is refused before any delete action writes
            if isinstance(obj, Model) and type(obj).__bast__.tenant:
                _check_organization(ctx, obj, sa_inspect(obj))
    for obj in [*session.new, *session.dirty]:
        if not isinstance(obj, Model) or obj in deleted:
            continue
        state: InstanceState[Any] = sa_inspect(obj)
        if type(obj).__bast__.tenant:
            org = _check_organization(ctx, obj, state)
            if state.key is None and state.dict.get("organization_id") is None:
                setattr(obj, "organization_id", org)  # noqa: B010  (not declared on every model)
        check_values(obj, state)
        if tenants:  # without a tenant model no reference check can apply
            _check_references(session, ctx, obj, state)
    _stamp(session, ctx)  # global and tenant models alike, once every check let the flush through
    if registry.has_change_logged():  # after the stamps, which it records; none mapped: nothing to look for
        note_changes(session, ctx)
    run_delete_actions(session)  # last: only a flush every check let through records its delete actions


event.listen(BastSession, "before_flush", _before_flush)
event.listen(BastSession, "after_flush", refuse_referenced_deletes, insert=True)  # before any listener that records
event.listen(BastSession, "after_flush_postexec", fix_up_after_flush)
event.listen(Model, "before_delete", emulate_delete_actions, propagate=True)


_MAX_KEY: Final = 2**63
"""One past the largest id a key column holds: a larger digit string is not a user's id."""


def stamp_user_id(ctx: Context | None) -> int | None:
    """The user id a write in `ctx` stamps (`ModelInfo.stamps`): the actor's id when it is a user whose id is ASCII
    digits (a user's primary key), None for every other actor (system, API key, agent, anonymous) and without a
    context."""
    actor = None if ctx is None else ctx.actor
    if actor is None or actor.type != "user" or actor.id is None:
        return None
    if not (actor.id.isascii() and actor.id.isdigit()):
        return None
    user_id = int(actor.id)
    return user_id if user_id < _MAX_KEY else None


def _stamp(session: Session, ctx: Context | None) -> None:
    """Stamp the acting user (`stamp_user_id`) on every row the flush writes whose model has stamps:
    a new row's unset `created_by` and `updated_by`, and a changed row's `updated_by` (`session.is_modified`: a row
    with nothing to write keeps it). A stamp app code set itself is kept: on a new row, either the `<name>_id` column
    or the relation holding a record; on a saved row, `updated_by` changed since it was loaded. See `bast.auth.stamps`."""
    user_id: int | None = None
    resolved = False
    deleted = set(session.deleted)
    for obj in [*session.new, *session.dirty]:
        if not isinstance(obj, Model) or obj in deleted:
            continue
        info = type(obj).__bast__
        if not info.stamps:
            continue
        state: InstanceState[Any] = sa_inspect(obj)
        new = state.key is None
        # Only the row's own columns count: a has-many collection changed in memory is not a change. Bast's has-many
        # relations are view-only, which record no history, so `include_collections=False` is defensive: it keeps
        # that so if a writable collection is ever mapped (tests/auth/test_stamps.py pins the behaviour, not the flag).
        if not new and not session.is_modified(obj, include_collections=False):
            continue
        if not resolved:
            user_id, resolved = stamp_user_id(ctx), True
        for name in ("created_by", "updated_by") if new else ("updated_by",):
            relation = info.relations.get(name) if name in info.stamps else None
            if relation is None or relation.column is None:
                continue
            if new and (state.dict.get(relation.column) is not None or state.dict.get(name) is not None):
                continue  # set by app code
            if not new and _changed(state, relation.column, name):
                continue  # set by app code on this save
            _drop_held(session, state, name, user_id)
            setattr(obj, relation.column, user_id)


def _drop_held(session: Session, state: InstanceState[Any], name: str, user_id: int | None) -> None:
    """Forget the record (or None) relation `name` holds when it would disagree with the id the stamp writes (and, on
    a new row, write its own over it): it is read again on use, as for a row just loaded. A held None with no user to
    stamp agrees, and is kept."""
    if name not in state.dict:
        return
    if state.dict[name] is None and user_id is None:
        return
    if state.key is not None:
        session.expire(state.obj(), [name])
        return
    # A pending row has nothing to expire to, so the held value is dropped by hand. `InstanceState.committed_state`
    # is SQLAlchemy-internal (pinned below 2.2): an upgrade that changes it must break
    # tests/auth/test_stamps.py::test_sqlalchemy_internal_pin_*, not production. The public alternatives do not work
    # here: `del_attribute` records a change to None, whose many-to-one sync clears the FK the stamp just wrote, and
    # `set_committed_value` leaves the relation reading None while the column names the user.
    del state.dict[name]
    state.committed_state.pop(name, None)


def _changed(state: InstanceState[Any], *keys: str) -> bool:
    """Whether any of `keys` (attributes of `state`'s object) changed since it was loaded."""
    return any(key in state.attrs and state.attrs[key].history.has_changes() for key in keys)


def _check_organization(ctx: Context | None, obj: Model, state: InstanceState[Any]) -> int:
    """The context's organization, if `obj` may be written in it; otherwise PolicyDenied."""
    name = type(obj).__name__
    if ctx is None:
        raise MissingContextError(f"Writing a {name} needs a Bast context")
    org = ctx.organization_id
    if org is None:
        refuse(ctx)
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


def _check_references(session: Session, ctx: Context | None, obj: Model, state: InstanceState[Any]) -> None:
    """Every belongs-to id that may be written must point at a record in the context's org: of a tenant model,
    or, from a tenant row, of a global model whose rows each belong to one organization (`organization_column`).

    Rather than predicting which of the FK column and a held related instance SQLAlchemy will write,
    both are checked whenever either changed; if both changed and disagree, that is rejected.
    """
    is_new = state.key is None
    from_tenant = type(obj).__bast__.tenant
    for relation in type(obj).__bast__.relations.values():
        if relation.kind != "belongs_to":
            continue
        assert relation.column is not None
        target = _target(relation.target)
        scope = _reference_scope(from_tenant, target)
        if scope is None:
            continue
        column_changed = is_new or state.attrs[relation.column].history.has_changes()
        relation_held = relation.name in state.dict
        relation_changed = relation_held and state.attrs[relation.name].history.has_changes()
        if not (column_changed or relation_changed):
            continue
        candidates: list[Any] = []
        column_value = state.dict.get(relation.column)
        if column_value is not None:
            candidates.append(column_value)
        if relation_held and state.dict[relation.name] is not None:
            assigned_state: InstanceState[Any] = sa_inspect(state.dict[relation.name])
            if assigned_state.key is None and not target.__bast__.tenant:
                # A new tenant row is inserted under the same checks; a new row of a global model is not, so
                # the organization it is about to get must already be the context's.
                _check_pending_reference(ctx, obj, relation.column, target, assigned_state, scope)
            if assigned_state.key is not None:
                assigned_id = assigned_state.key[1][0]
                if column_changed and relation_changed and column_value not in (None, assigned_id):
                    raise InvalidInput(
                        f"{relation.column} and {relation.name} disagree; set only one of them",
                        details={relation.column: FieldError(code="relation_mismatch", message=f"Disagrees with {relation.name}")},
                    )
                candidates.append(assigned_id)
        for target_id in dict.fromkeys(candidates):
            _check_reference(session, ctx, obj, relation.column, target, target_id, scope)


def _missing_reference(column: str, target: type[Model], target_id: Any) -> InvalidInput:
    named = "" if target.__bast__.public_id is not None else f" {target_id}"  # a client never sees a public model's key
    return InvalidInput(
        f"{column}: no {target.__name__} with id{named}",
        details={column: FieldError(code="not_found", message=f"No {target.__name__} with this id")},
    )


def _check_pending_reference(
    ctx: Context | None,
    obj: Model,
    column: str,
    target: type[Model],
    assigned: InstanceState[Any],
    scope: str,
) -> None:
    """A not yet stored `target` row held in a tenant row's relation must be of the context's organization:
    its `scope` column and the stored row any belongs-to over that column holds must all be it (a held
    organization not yet stored is refused). Refused as if it did not exist (no id: it has none yet)."""
    if ctx is None:
        raise MissingContextError(f"Writing {type(obj).__name__}.{column} needs a Bast context")
    if ctx.organization_id is None:
        raise PolicyDenied(
            f"{type(obj).__name__}.{column}: a reference to a {target.__name__} requires an organization context"
        )
    # Every value the flush may write: the column, and the key of each held relation over it (the flush writes a
    # held relation's key over the column). All must be the context's organization; none at all is refused.
    written: list[Any] = [assigned.dict[scope]] if assigned.dict.get(scope) is not None else []
    for relation in target.__bast__.relations.values():
        held = assigned.dict.get(relation.name) if relation.column == scope else None
        if held is not None:
            held_state: InstanceState[Any] = sa_inspect(held)
            written.append(held_state.key[1][0] if held_state.key is not None else None)
    if not written or any(isinstance(value, bool) or value != ctx.organization_id for value in written):
        raise InvalidInput(
            f"{column}: no {target.__name__} with this id",
            details={column: FieldError(code="not_found", message=f"No {target.__name__} with this id")},
        )


def _check_reference(
    session: Session,
    ctx: Context | None,
    obj: Model,
    column: str,
    target: type[Model],
    target_id: Any,
    scope: str,
) -> None:
    """`target_id` must name a `target` row whose `scope` column is the context's organization."""
    missing = _missing_reference(column, target, target_id)
    if isinstance(target_id, bool) or not isinstance(target_id, int) or not -(2**63) <= target_id < 2**63:
        raise missing
    where = f"{type(obj).__name__}.{column}"
    if ctx is None:
        raise MissingContextError(f"Writing {where} needs a Bast context")
    if ctx.organization_id is None:
        refuse(ctx)
        raise PolicyDenied(f"{where}: a reference to a {target.__name__} requires an organization context")
    with session.no_autoflush:
        found = session.scalar(_reference_lookup(target, target_id, scope, ctx.organization_id))
    if found is None:
        raise missing


def _reference_scope(from_tenant: bool, target: type[Model]) -> str | None:
    """The column of `target` that must be the context's organization for a reference to one of its rows to be
    written (from a tenant row when `from_tenant`); None when such a reference is not checked."""
    if target.__bast__.tenant:
        return "organization_id"
    if from_tenant:
        return organization_column(target)
    return None


def _reference_lookup(target: type[Model], target_id: int, scope: str, organization_id: int) -> Any:
    """The SELECT finding the live `target` row `target_id` whose `scope` column is `organization_id`."""
    table = target.__table__
    conditions = [table.c.id == target_id, table.c[scope] == organization_id]
    if is_soft_delete(target):  # a soft-deleted row is refused as a missing one is
        conditions.append(table.c.is_deleted == false())
    return select(table.c.id).where(*conditions)


async def check_reference(ctx: Context, model: type[Model], column: str, relation: Any, target_id: Any) -> None:
    """For `update()` (`bast.models.bulk`): the flush's reference check of one belongs-to id that `model`'s rows are
    about to get in `column` (`_check_references`): InvalidInput naming the column when it names no row of the
    context's organization, PolicyDenied when the context has none."""
    target = _target(relation.target)
    scope = _reference_scope(model.__bast__.tenant, target)
    if scope is None:
        return
    missing = _missing_reference(column, target, target_id)
    if isinstance(target_id, bool) or not isinstance(target_id, int) or not -(2**63) <= target_id < 2**63:
        raise missing
    if ctx.organization_id is None:
        refuse(ctx)
        raise PolicyDenied(f"{model.__name__}.{column}: a reference to a {target.__name__} requires an organization context")
    found = await _execute(ctx.session, _reference_lookup(target, target_id, scope, ctx.organization_id))
    if found.scalar() is None:
        raise missing


def _target(target: type[Model] | None) -> type[Model]:
    if target is None:
        raise ConfigurationError("Models are not configured yet; call bast.models.registry.configure()")
    return target
