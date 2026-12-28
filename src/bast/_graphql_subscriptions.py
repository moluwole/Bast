"""The GraphQL `Subscription` root type: one field per model change a model opted into and per declared domain
event (`bast.subscriptions`), and the root resolver each subscription runs.

Fields (built by `subscription_fields`, called by `bast.graphql.build_schema` with `subscriptions=True`):

    <singular>Created                   <Type>    subscribe check: the `list` policy, no record
    <singular>Updated(id: Int)          <Type>    the `list` policy; with `id`: the record visible + `get` policy
    <singular>Deleted(id: Int!)         Int       the record visible + `get` policy
    <event field>                       <Type>    a declared event with `model=`: its `list` policy (or `policy=`)
    <event field>                       JSON      a declared event with `policy=` alone: that policy, no record

A model gets its fields only when its `list` and `get` are both served (exposed and not internal): subscribing
is checked like `list`, delivery like `get`. A model whose operations a feature turned off simply has none.
A declared event of a model not served that way is a `ConfigurationError` at build, as is a field name GraphQL
reserves (`__...`) or two fields with one name (two events `a.b` and `a-b` both default to `aB`): the error
names both owners, as `Query` clashes do. Every root field is nullable, as in `Query`.

`deleted` requires `id`: a deleted row cannot be re-read, so the only way to never tell a subscriber about a
record it could not see is to check visibility when it subscribes.

Running one (the WebSocket connection does this): make a `SubscriptionStream` and a `SubscriptionContext`,
call `schema.subscribe(document, variables, context_value=context, operation_name=...)` and iterate it. The
root resolver checks the subscription as the caller (`check_subscribe`); a refusal is the pipeline's own
error (`forbidden`, `not_found`), so codes match queries, and comes back as the stream's one result with
`data` null and the error's `path` set. Validation errors (depth, root-field count, unknown fields) come back
the same way with no `path`. Once the check passed the resolver records on the stream the field, its
arguments and the Hub keys to hold (`stream.keys`), then calls `stream.mark_ready()` (its `on_ready` hook,
then `stream.ready`); from then on each value put into the stream (`stream.put`: a `_Row` for a model field,
the id for `deleted`, the JSON for a JSON event, as `Checked`) is executed against the document and yielded, until
`stream.close()`. Before each value the relation-load counter is reset, so `GRAPHQL_MAX_RELATION_LOADS` is per
event (counted by the subscription that runs it: those sharing its run share its result, refusal included). The subscriptions of one receiver group share the relation loads of one event
(`bast.graphql._EventLoads`, on the row the group was given), so an event costs one load per relation and level
per group, not per subscription. Its subscriptions with the same document, variables and operation name
(`document_key`) also share one run of the selection and its result (`SharedEventExecutor`, the schema's
executor), so an event is executed once per group and document, not once per subscription; two callers never
share one. Each event's run is bounded (`SubscriptionContext.event_timeout`); past it the
connection ends the subscription with `busy`. A `deleted` subscription ends (`complete`) once it has delivered
its id, an `updated(id)` one when its record is deleted (`GONE`, also `complete`), and an id-scoped one whose record its caller can no longer see ends with `not_found` (`Refused`).
"""

import asyncio
import inspect
import logging
from collections import deque
from collections.abc import AsyncGenerator, Awaitable, Callable, Hashable
from dataclasses import dataclass, field as dataclass_field
from typing import TYPE_CHECKING, Annotated, Any, Final, Literal, Optional, cast

import strawberry
from graphql import GraphQLError, OperationType
from strawberry.scalars import JSON
from strawberry.schema.schema import StrawberryGraphQLCoreExecutionContext
from strawberry.types.field import StrawberryField

from bast import policies, _json
from bast._context import Via, open_context
from bast._missing_organization import at_door, refuse
from bast._naming import camel, snake_case
from bast.actions import ActionSpec
from bast.errors import ConfigurationError, NotFound
from bast.graphql import _as_graphql_error, _Builder, _Caller, _check_name, _LoadContext, _Row  # pyright: ignore[reportPrivateUsage]
from bast.settings import Settings
from bast.subscriptions import MODEL_EVENTS, declared

if TYPE_CHECKING:
    from bast.models.base import Model

logger = logging.getLogger("bast.graphql")

_BY_ID: Final[dict[str, Literal["none", "optional", "required"]]] = {
    "created": "none",
    "updated": "optional",
    "deleted": "required",
}
"""How each model event takes `id`; see the module docstring."""

_CLOSED: Final = object()
"""Put into a stream's queue by `close`: ends the generator."""

GONE: Final = object()
"""Put into a `<model>Updated(id)` subscription's stream when its record was deleted
(`GraphQLConnection.gone`): it ends (`complete`) once the events before it have run, since it can never fire
again."""


@dataclass(frozen=True)
class SubscriptionField:
    """One field of the `Subscription` type: what it is named, which broker messages feed it and how
    subscribing to it is checked."""

    name: str
    """The GraphQL field name (`orderUpdated`, `orderApproved`)."""
    key: str
    """The broker message key feeding it: `model/<plural>/<event>` for a model change, `event/<name>` for a declared
    event (`bast.subscriptions`)."""
    model: "type[Model] | None"
    """The model a value is a record of; None for a JSON event."""
    list_spec: ActionSpec | None
    """The model's served `list` (its policy is the subscribe check with no record); None for a JSON event."""
    get_spec: ActionSpec | None
    """The model's served `get` (its policy checks a record); None for a JSON event."""
    policy: str | None
    """The subscribe policy instead of the `list` one: a declared event's `policy=`."""
    by_id: Literal["none", "optional", "required"]
    """Whether the field takes `id` (a record of `model`)."""

    @property
    def coalesces(self) -> bool:
        """A model's `updated`: a newer row of a record replaces the one still waiting in a stream (an event
        shows the record as of delivery, so nothing is lost). `created`, `deleted` and declared events never
        coalesce."""
        return self.key.startswith("model/") and self.key.endswith("/updated")


def hub_keys(field: SubscriptionField, arguments: dict[str, Any]) -> set[str]:
    """The Hub keys a subscription to `field` with `arguments` holds: `gql/<key>`, or `gql/<key>/<id>` for one
    record (no realtime channel name can contain `/`, so the two doors share one Hub index). A model's `deleted`
    also holds its record's `updated` key: those rows are re-read as the subscriber, never sent, so the
    subscription ends (`not_found`) once the subscriber can no longer see the record (`Refused`)."""
    record_id = arguments.get("id")
    if record_id is None:
        return {f"gql/{field.key}"}
    keys = {f"gql/{field.key}/{record_id}"}
    if field.by_id == "required":
        keys.add(f"gql/{field.key.removesuffix('/deleted')}/updated/{record_id}")
    return keys


@dataclass(frozen=True)
class Refused:
    """Put into an id-scoped subscription's stream when a re-read of its record for `caller` found it no longer
    visible (out of their scopes, or refused by the `get` policy) though it still exists: the subscription ends
    with `not_found`, as `<model>(id:)` would answer."""

    caller: _Caller


type Executions = dict[Hashable, "asyncio.Future[Any]"]
"""A receiver group's executions of one event, by share key (`SharedEventExecutor`)."""


@dataclass(frozen=True)
class Checked:
    """A JSON event's data, put into a subscription's stream once its declared policy let `caller` in
    (`Realtime._allowed`): skipped, as a `_Row` is, when the subscription's caller has changed since (a re-check
    replaced it), so data checked for the old caller never reaches the new one."""

    data: Any
    caller: _Caller
    executions: "Executions" = dataclass_field(default_factory=lambda: dict[Hashable, "asyncio.Future[Any]"](), compare=False, repr=False)
    """The receiver group's executions of this event (`SharedEventExecutor`), as `_EventLoads.executions`."""


async def check_subscribe(field: SubscriptionField, arguments: dict[str, Any], caller: _Caller) -> None:
    """Raise the GraphQL error (code `forbidden`, `not_found`, ...) refusing `caller` a subscription to `field`
    with `arguments`; return when it is allowed. Run when subscribing and again on each re-check (a role
    change), in a read-only context of its own as the caller.

    With `id`: the record, read in the caller's organization and scopes (`NotFound` when it cannot be seen,
    exactly as `get`), then the `get` policy for it. Without: the field's `policy`, else the model's `list`
    policy, with no record."""
    try:
        async with open_context(
            actor=caller.actor,
            org=caller.organization_id,
            via="websocket",
            label=f"graphql.subscribe {field.name}",
            defer_events=True,
            read_only=True,
            audit_writes=False,
            missing_organization=at_door("websocket", caller.actor, caller.organization_id),
        ) as ctx:
            record_id = arguments.get("id")
            if record_id is not None:
                assert field.model is not None and field.get_spec is not None  # only model fields take `id`
                from bast.models.ids import find_by_key, load_record

                # Held as its primary key once a public id was resolved (`_primary_key`); else the id the client sent.
                held = _has_public_id(field.model)
                record = await (find_by_key(field.model, record_id) if held else load_record(field.model, record_id))
                if record is None:
                    raise NotFound(f"{field.model.__name__} not found")
                await policies.check(field.get_spec.policy, caller.actor, record)
                return
            policy = field.policy
            if policy is None:
                assert field.list_spec is not None  # a JSON event always has a policy
                policy = field.list_spec.policy
            # An organization's records reach no subscriber outside it: said now, not left silent for ever.
            unreachable = field.model is not None and field.model.__bast__.tenant and caller.organization_id is None
            if unreachable and caller.actor.type != "anonymous":
                refuse(ctx)
            await policies.check(policy, caller.actor, None)
            if unreachable:
                refuse(ctx)
    except Exception as exc:
        raise _as_graphql_error(exc, f"subscription {field.name}", via="websocket") from None


class _Pending:
    """A stream's values waiting to be executed, in order: at most `maxsize`, where a value put with a
    coalescing key (a record and the caller it was read for) a waiting value already has replaces that one in
    place (`SubscriptionStream.put`). One consumer."""

    def __init__(self, maxsize: int) -> None:
        self._maxsize = maxsize
        self._items: deque[list[Any]] = deque()
        """Each waiting value and its coalescing key (or None) in a list, so a newer row can replace it in place."""
        self._by_record: dict[Hashable, list[Any]] = {}
        """The waiting slot of each value that may be replaced, by its coalescing key."""
        self._waiting = asyncio.Event()

    def qsize(self) -> int:
        return len(self._items)

    def empty(self) -> bool:
        return not self._items

    def put(self, value: Any, record: Hashable | None = None) -> bool:
        """Queue `value` (replacing the waiting value put with the same `record` key, if any); False when full."""
        if record is not None:
            slot = self._by_record.get(record)
            if slot is not None:
                slot[0] = value
                return True
        if len(self._items) >= self._maxsize:
            return False
        slot = [value, record]
        self._items.append(slot)
        if record is not None:
            self._by_record[record] = slot
        self._waiting.set()
        return True

    def end(self, marker: Any) -> None:
        """Drop every waiting value and queue `marker` alone (room for it whatever `maxsize` is)."""
        self._items.clear()
        self._by_record.clear()
        self._items.append([marker, None])
        self._waiting.set()

    async def get(self) -> Any:
        while not self._items:
            self._waiting.clear()
            await self._waiting.wait()
        slot = self._items.popleft()
        record = slot[1]
        if record is not None and self._by_record.get(record) is slot:
            del self._by_record[record]
        return slot[0]


class SubscriptionStream:
    """One subscription's queue of values to execute, and what its root resolver learnt when it subscribed.

    The connection makes it and puts values in (`put`); the resolver sets `field`, `arguments` and `keys`
    once the subscribe check passed, then calls `mark_ready`. A subscription refused never sets `ready`: its
    result (the error) ends the stream instead."""

    def __init__(self, maxsize: int) -> None:
        self.events = _Pending(maxsize)
        """Values waiting to be executed, at most `maxsize`."""
        self.keys: set[str] = set()
        """The Hub keys to hold (`hub_keys`), set before `ready`."""
        self.field: SubscriptionField | None = None
        """The field subscribed to, set before `ready`."""
        self.arguments: dict[str, Any] = {}
        """Its arguments (`{"id": 42}`, or empty), set before `ready`."""
        self.ready = asyncio.Event()
        """Set once the subscribe check passed and `keys` are known (`mark_ready`)."""
        self.on_ready: Callable[[], None] | None = None
        """Called by `mark_ready` just before `ready` is set, in the same step: the connection holds `keys`
        there, so no value published once the check passed can miss the stream."""
        self.closed = False
        self.ending: GraphQLError | None = None
        """The error the subscription ended with on its own (`Refused`: `not_found`): answered as an `error`
        frame instead of `complete`."""

    def mark_ready(self) -> None:
        """The subscribe check passed and `keys` are set: run `on_ready`, then set `ready`."""
        if self.on_ready is not None:
            self.on_ready()
        self.ready.set()

    def put(self, value: Any) -> bool:
        """Queue `value` to be executed; False when the queue is full (the subscriber is too slow). For a field
        that coalesces (`SubscriptionField.coalesces`: a model's `updated`), a row of a record that already has
        one waiting, read for the same caller, replaces it instead, in its place (rows read for different callers
        never replace each other: a row read for the caller before a re-check, skipped when its turn comes, must
        not take the place of one read for the caller now). A value put into a closed stream is dropped (True: there
        is nothing to slow down), as is a row put into a `deleted` subscription (its record's updates are only
        watched for `Refused`, and it ends on its own id, not on `GONE`)."""
        if self.closed:
            return True
        field = self.field
        if field is not None and field.by_id == "required" and (isinstance(value, _Row) or value is GONE):
            return True
        record = value.record.id if field is not None and field.coalesces and isinstance(value, _Row) else None
        return self.events.put(value, (record, value.caller) if isinstance(record, int) else None)

    def close(self) -> None:
        """End the subscription: the values still waiting are dropped and the generator returns."""
        if self.closed:
            return
        self.closed = True
        self.events.end(_CLOSED)


class SubscriptionContext(_LoadContext):
    """The GraphQL context of one subscription: its caller (who every event is executed as), its stream, and
    what relation fields need (`_LoadContext`).

    `slots` is shared by every subscription of the process (whoever makes the contexts makes it, with 8
    turns): a burst of events to many subscribers cannot take more database connections than that for
    relation loads. `nested_lock` and the relation-load counter are this subscription's own; the loads
    themselves are shared with the other subscriptions of its receiver group, per event (`_EventLoads`)."""

    via: Via = "websocket"
    unit: str = "event"

    def __init__(
        self,
        caller: _Caller,
        stream: SubscriptionStream,
        settings: Settings,
        slots: asyncio.Semaphore,
        event_timeout: float | None = None,
        document: Hashable | None = None,
        *,
        checks: asyncio.Semaphore | None = None,
        statement_timeout: float | None = None,
    ) -> None:
        super().__init__(slots, settings.graphql_max_relation_loads)
        self.statement_timeout = statement_timeout
        """Seconds the database may take over any one statement of its relation loads (`_LoadContext`); None: no
        bound. The connection passes `Realtime.statement_timeout`."""
        self.checks = checks
        """The process-wide turns its subscribe check takes (`Realtime.subscribe_slots`), within `event_timeout`
        (the wait for a turn included); None: the check runs at once, unbounded."""
        self.caller = caller
        """Who the subscription runs as: replaced by the connection when a re-check finds the caller's roles
        changed (`GraphQLConnection._recheck_subscriptions`)."""
        self.stream = stream
        self.event_timeout = event_timeout
        """Seconds one event may take to run, from the moment it is taken from the stream; None: no bound."""
        self.deadline: asyncio.Timeout | None = None
        """Set by whoever iterates the subscription (`GraphQLConnection._run`), around it: `_deliver` arms it
        with `event_timeout` as it yields an event, and disarms it when the next is asked for."""
        self.document = document
        """What, besides the caller, decides an event's result: the document, variables and operation name
        (`document_key`). None: this subscription never shares an execution."""
        self.shared: tuple[_Caller, Executions] | None = None
        """Set by `_deliver` as it yields an event: the caller the event was read or checked for, and the receiver
        group's executions of it (`SharedEventExecutor`); None for an event that is not shared (`deleted`'s id)."""


def document_key(query: str, variables: dict[str, Any] | None, operation_name: str | None) -> Hashable | None:
    """The part of a subscription's share key that is not its caller: the document as sent, its variables (in
    one canonical spelling) and the operation name. Two subscriptions share an event's execution only when
    this and the caller are equal; anything else that differs (even spelling) runs apart. None (the
    subscription never shares) for variables that cannot be spelled so: nested deeper than `bast._json` writes,
    though the message's JSON parsed."""
    try:
        spelled = _json.dumps(variables or {}, sort_keys=True)
    except _json.JSONEncodeError:
        return None
    return (query, spelled, operation_name)


class SharedEventExecutor(StrawberryGraphQLCoreExecutionContext):
    """Strawberry's executor, which runs a subscription event once per receiver group and document.

    graphql-core runs each subscription's events in that subscription's own loop (its `execute_operation`,
    with the event as root value). For a `SubscriptionContext` whose event `_deliver` marked as shared, the
    first subscription of the group to run it with a given share key, `(caller, document_key)`, runs it and
    leaves a future in the group's `executions`. The others with that key await it and get the same result.
    The executions live on what the group was given for that one publication (`_EventLoads` of its `_Row`, or
    its `Checked`), which no other caller holds. The key repeats the caller, and the event is shared only
    while the subscription's caller is the one the event was read for, so a result never reaches anyone it
    was not computed for. If the subscription running it ends first (its client's `complete`, its deadline,
    the connection closing), the next one waiting runs it (`run_shared`). Every other operation (queries, mutations, an
    event not shared) runs as Strawberry's executor runs it."""

    def execute_operation(self, serially: bool | None = None) -> Any:
        context = self.context_value
        if self.operation.operation is OperationType.SUBSCRIPTION and isinstance(context, SubscriptionContext):
            shared = take_share(context)
            if shared is not None:
                executions, key = shared
                return run_shared(executions, key, lambda: self._execute_here(serially))
        return super().execute_operation(serially)

    async def _execute_here(self, serially: bool | None) -> Any:
        """Run the event in this subscription, as Strawberry's executor would."""
        result: Any = super().execute_operation(serially)
        return await result if inspect.isawaitable(result) else result


def take_share(context: SubscriptionContext) -> tuple[Executions, Hashable] | None:
    """The receiver group's executions of the event `_deliver` just yielded and this subscription's share key in
    them, `(caller, document_key)`; None when the event is not to be shared: none was marked (`deleted`'s id),
    the subscription has no document key, or its caller is not the one the event was read for (a re-check
    replaced it). Clears the mark, so it serves one execution only."""
    shared, context.shared = context.shared, None
    if shared is None or context.document is None:
        return None
    caller, executions = shared
    if caller != context.caller:
        return None
    return executions, (caller, context.document)


async def run_shared(executions: Executions, key: Hashable, execute: Callable[[], Awaitable[Any]]) -> Any:
    """`execute()`'s result, run once for every subscription sharing `key` in `executions`: the first to come
    runs it and leaves a future there, the others await that future.

    A waiter's own cancellation (its client's `complete`, its deadline, its connection closing) ends only that
    waiter. The runner's ends the shared run: the future is cancelled and dropped, and the waiters take it
    over (the first runs it, the rest wait for that one). An error from `execute()` is shared like a result:
    every subscription waiting fails with it, and it runs once."""
    while True:
        future = executions.get(key)
        if future is not None and future.cancelled():  # a run that ended: never awaited again (no busy loop)
            del executions[key]
            future = None
        if future is None:
            future = executions[key] = asyncio.get_running_loop().create_future()
            try:
                result = await execute()
            except Exception as exc:
                future.set_exception(exc)
                future.exception()  # retrieved: with no one waiting, asyncio must not log it as lost
                raise
            except BaseException:
                if executions.get(key) is future:
                    del executions[key]
                future.cancel()  # those waiting take it over
                raise
            if not future.cancelled():
                future.set_result(result)
            return result
        try:
            # Shielded: cancelling this waiter must not cancel the future the others wait on.
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if not future.cancelled() or (task is not None and task.cancelling()):
                raise  # this subscription itself was cancelled
        # The subscription running it ended first: take it over (or wait for whoever did).


async def _deliver(context: SubscriptionContext) -> AsyncGenerator[Any]:
    """Yield each value put into the context's stream until it is closed. A record read, or JSON data checked
    (`Checked`), for another caller than the subscription's current one (before a re-check replaced it: other
    roles) is skipped: an event never
    shows what the caller, as they are now, could not see. `Refused` for the current caller ends the stream with
    `not_found` (`stream.ending`); a `deleted` subscription ends once it has delivered its id, and an
    `updated(id)` one at `GONE` (its record was deleted), both answered `complete`.

    An exception the stream itself raises (a bug in Bast, not a resolver's error, which graphql-core answers
    in the event's own result) is answered as `_as_graphql_error` answers a query's: logged with the field,
    `internal_error` with no detail (a `BastError` meant for the client keeps its code, a `GraphQLError` is sent as
    is). Left to Strawberry, its own message would reach the client, coded `bad_request`. Strawberry answers a
    raised error as the subscription's last result: `next` with `{"data": null, "errors": [...]}`, then
    `complete`, as a refused subscribe check is answered. The `try` also covers the `yield`; what the consumer
    throws in there is cancellation or `GeneratorExit` (a `BaseException`), never caught."""
    stream = context.stream
    loop = asyncio.get_running_loop()
    try:
        while True:
            if context.deadline is not None:
                context.deadline.reschedule(None)  # waiting for an event is not running one
            value = await stream.events.get()
            if value is _CLOSED or value is GONE or stream.closed:
                return
            if isinstance(value, Refused | _Row | Checked) and value.caller != context.caller:
                continue
            field = stream.field
            if isinstance(value, Refused):
                assert field is not None and field.model is not None  # only a record's subscribers are refused
                stream.ending = _as_graphql_error(NotFound(f"{field.model.__name__} not found"), "subscription", via="websocket")
                return
            if isinstance(value, Checked):
                context.shared = (value.caller, value.executions)
                value = value.data
            elif isinstance(value, _Row) and value.loads is not None:
                context.shared = (value.caller, value.loads.executions)
            else:
                context.shared = None
            context.relation_loads = 0  # the limit is per event
            if context.deadline is not None and context.event_timeout is not None:
                context.deadline.reschedule(loop.time() + context.event_timeout)
            yield value
            if field is not None and field.by_id == "required":
                return  # the record is gone: this subscription can never fire again
    except GraphQLError:
        raise  # already the client's answer
    except Exception as exc:
        field = stream.field  # set by the root resolver before it returns this generator
        name = field.name if field is not None else "(no field)"  # not an assert: that would replace `exc`
        raise _as_graphql_error(exc, f"subscription {name}", via="websocket") from None


async def _check_in_turn(
    context: SubscriptionContext, field: SubscriptionField, arguments: dict[str, Any], caller: _Caller
) -> None:
    """`check_subscribe` in a turn of the context's process-wide `checks`, the turn and the check together within
    `event_timeout`: past it, the field's error is `busy` (a stalled database, or a burst of subscribes across
    the process holding every turn), and the client may subscribe again."""
    checks, seconds = context.checks, context.event_timeout
    if checks is None or seconds is None:
        await check_subscribe(field, arguments, caller)
        return
    from bast.realtime.connection import CheckTimedOut, TurnTimedOut, turn  # avoids a cycle

    try:
        async with turn(checks, seconds):
            await check_subscribe(field, arguments, caller)
    except TurnTimedOut:
        logger.warning("Checking a GraphQL subscription ran past %ss", seconds)
        raise _as_graphql_error(CheckTimedOut(), f"subscription {field.name}", via="websocket") from None


def _has_public_id(model: "type[Model]") -> bool:
    """Whether `model`'s records are named by a public id (a subscription then holds the primary key)."""
    from bast.models.ids import public_id_of

    return public_id_of(model) is not None


async def _primary_key(field: SubscriptionField, named: str, caller: _Caller) -> int:
    """The primary key of the record of `field`'s model whose public id is `named`, read as `caller` in their
    organization and scopes: the subscription holds it, as the broker's messages name records by it. The
    GraphQL `not_found` error when there is none, the same for another organization's record and for an id
    of the wrong form (an integer names nothing). The `get` policy is checked after, by `check_subscribe`."""
    from bast.models.ids import load_record, parse_path_id

    assert field.model is not None  # only model fields take `id`
    try:
        async with open_context(
            actor=caller.actor,
            org=caller.organization_id,
            via="websocket",
            label=f"graphql.subscribe {field.name}",
            defer_events=True,
            read_only=True,
            audit_writes=False,
            missing_organization=at_door("websocket", caller.actor, caller.organization_id),
        ):
            try:
                record = await load_record(field.model, parse_path_id(field.model, named))
            except NotFound:
                raise NotFound() from None
            return record.id
    except Exception as exc:
        raise _as_graphql_error(exc, f"subscription {field.name}", via="websocket") from None


def _root_field(builder: _Builder, field: SubscriptionField) -> StrawberryField:
    """The `Subscription` field for `field`: its type, its `id` argument and its root resolver. With a public
    id the model's records are named by it: `id` is an `ID`, and `deleted` answers it."""
    from bast.models.ids import public_id_of

    public = field.model is not None and public_id_of(field.model) is not None
    returns: Any
    if field.model is None:
        returns = Optional[JSON]  # noqa: UP045
    elif field.by_id == "required":  # deleted: the id, since the row cannot be re-read
        returns = Optional[strawberry.ID if public else int]  # noqa: UP045
    else:
        returns = Optional[builder.object_class(field.model)]  # noqa: UP045

    async def resolve(info: strawberry.Info, **kwargs: Any) -> AsyncGenerator[Any]:
        context = cast(SubscriptionContext, info.context)
        record_id = kwargs.get("record_id")
        if public and isinstance(record_id, str):  # named by its public id: held by its primary key
            record_id = await _primary_key(field, record_id, context.caller)
        arguments: dict[str, Any] = {"id": record_id} if isinstance(record_id, int) else {}
        while True:  # again if a re-check replaced the caller meanwhile: it only checks subscriptions ready
            caller = context.caller
            await _check_in_turn(context, field, arguments, caller)  # a refusal is this field's error
            if context.caller is caller:
                break
        stream = context.stream
        stream.field = field
        stream.arguments = arguments
        stream.keys = hub_keys(field, arguments)
        stream.mark_ready()
        return _deliver(context)

    params = [inspect.Parameter("info", inspect.Parameter.KEYWORD_ONLY, annotation=strawberry.Info)]
    if field.by_id != "none":
        required = field.by_id == "required"
        kind: Any = strawberry.ID if public else int
        params.append(
            inspect.Parameter(
                "record_id",
                inspect.Parameter.KEYWORD_ONLY,
                default=inspect.Parameter.empty if required else strawberry.UNSET,
                annotation=Annotated[kind if required else Optional[kind], strawberry.argument(name="id")],  # noqa: UP045
            )
        )
    generator = AsyncGenerator[returns, None]
    resolve.__signature__ = inspect.Signature(params, return_annotation=generator)  # pyright: ignore[reportFunctionMemberAccess]
    resolve.__annotations__ = {p.name: p.annotation for p in params} | {"return": generator}
    return cast(StrawberryField, strawberry.subscription(resolver=resolve, name=field.name))


def subscription_fields(
    builder: _Builder, exposed: tuple[ActionSpec, ...]
) -> dict[str, tuple[SubscriptionField, StrawberryField]]:
    """The `Subscription` fields serving `exposed` (the served specs `builder` was made from), by GraphQL name:
    each model change a model whose `list` and `get` are served opted into, then each declared event. The
    served `get` and `list` specs are read from `builder` (made from `exposed`). See the module docstring for
    the refusals."""
    fields: dict[str, tuple[SubscriptionField, StrawberryField]] = {}
    owners: dict[str, str] = {}

    def add(field: SubscriptionField, owner: str) -> None:
        _check_name(field.name, f"subscription field of {owner}")
        if field.name in owners:
            raise ConfigurationError(
                f"GraphQL field name clash: Subscription.{field.name} ({owner} and {owners[field.name]})"
            )
        owners[field.name] = owner
        fields[field.name] = (field, _root_field(builder, field))

    for model in [model for model in builder.list_specs if model in builder.get_specs]:
        info = model.__bast__
        singular = camel(snake_case(model.__name__))
        for event in MODEL_EVENTS:
            if event not in info.subscriptions:
                continue
            field = SubscriptionField(
                name=f"{singular}{event.capitalize()}",
                key=f"model/{info.plural}/{event}",
                model=model,
                list_spec=builder.list_specs[model],
                get_spec=builder.get_specs[model],
                policy=None,
                by_id=_BY_ID[event],
            )
            add(field, f"{model.__name__}.Meta.subscriptions ({event})")
    entries = declared()
    policies.ensure_registered(entry.policy for entry in entries.values() if entry.policy is not None)
    for entry in entries.values():
        model = entry.model
        if model is not None and (model not in builder.list_specs or model not in builder.get_specs):
            raise ConfigurationError(
                f"Subscription {entry.event!r} delivers {model.__name__} records, but GraphQL does not serve both "
                f"get and list for {model.__name__} (expose them, and keep them on, or declare it with policy= alone)"
            )
        field = SubscriptionField(
            name=entry.field,
            key=f"event/{entry.event}",
            model=model,
            list_spec=builder.list_specs[model] if model is not None else None,
            get_spec=builder.get_specs[model] if model is not None else None,
            policy=entry.policy,
            by_id="none",
        )
        add(field, f"subscription {entry.event!r}")
    return fields


__all__: list[str] = [
    "GONE", "Checked", "Executions", "Refused", "SharedEventExecutor", "SubscriptionContext", "SubscriptionField",
    "SubscriptionStream", "check_subscribe", "document_key", "hub_keys", "run_shared", "subscription_fields", "take_share",
]
