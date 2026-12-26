"""The realtime door's process-wide state: the settings, the served actions, the connections (`Hub`), and the
endpoints themselves (`/realtime`, and `/graphql` for GraphQL subscriptions when the schema has any), built by
the `realtime` feature when the app is."""

import asyncio
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, cast
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext

from starlette.datastructures import Headers
from starlette.websockets import WebSocket

from bast import policies
from bast._client import ClientAddresses, address_bucket
from bast._context import Actor, open_context
from bast._missing_organization import at_door
from bast.actions import ActionSpec
from bast.cors import CorsConfig, parse_origin, url_origin
from bast.doors import audit_refused_caller, has_organization, organizations_disabled, run_caller_steps
from bast.hooks import Caller, get_hooks
from bast.errors import BastError, NotFound, PolicyDenied, Unauthenticated
from bast.realtime import CloseCode
from bast.realtime.broker import Broker, MemoryBroker, RedisBroker
from bast.realtime.channels import topic_policy
from bast.realtime.connection import CONNECT_SPEC, BaseConnection, Connection
from bast.realtime.hub import Hub
from bast.realtime.protocol import push
from bast.serialization import dumps
from bast.rest import error_body, json_response
from bast.settings import Settings
from bast.subscriptions import BATCH, MESSAGES_PER_PUBLISH

if TYPE_CHECKING:
    import strawberry

    from bast.models.base import Model
    from bast.realtime.graphql_ws import GraphQLConnection

logger = logging.getLogger("bast.realtime")

_GROUP_TIMEOUT: Final = 5.0
"""Seconds one receiver group's re-read of a pushed record may take; past it that group misses the push
(logged), and the other groups do not wait for it."""

_PUBLICATION_DEADLINE: Final = 30.0
"""Seconds one publication's re-reads may take in all (a stalled database must not hold the one delivery
worker for a wave of `_GROUP_TIMEOUT` per eight groups); the groups not done by then miss it (logged)."""

_READ_CONCURRENCY: Final = 8
"""Receiver groups of one publication re-read at the same time, at most (each holds a database session)."""

_RECHECK_CONCURRENCY: Final = 8
"""Subscriptions of this process re-checked at the same time, at most (after a caller's roles changed)."""

_CREDENTIAL_CONCURRENCY: Final = 4
"""Connections of this process re-resolving their credential at the same time, at most: turns of their own, so
subscription re-checks holding every `_RECHECK_CONCURRENCY` turn never delay noticing a revoked credential."""

_SUBSCRIBE_CONCURRENCY: Final = 8
"""Subscribe checks running in this process at the same time, at most, across every connection of both doors
(each holds a database session): the per-connection pace alone does not bound many connections at once."""

_INBOX_SIZE: Final = 10_000
"""Publications waiting for delivery in this process, at most, each entry of a GraphQL batch counted; a message that
would pass it is dropped whole (and logged with its count)."""

_REFUSAL_SECONDS: Final = 1.0
"""How long accepting and closing a socket refused for its subprotocol may each take."""

_REFUSED: Final = object()
"""A GraphQL re-read's answer for a group that can no longer see a record that still exists (`_deliver_graphql`)."""

_STATEMENT_GRACE: Final = 0.5
"""Seconds past `Realtime.event_timeout` the database lets any one statement of subscription delivery run
(`Realtime.statement_timeout`): the event's own bound ends it first (`busy`), and the database then stops a
statement that bound could not (a shared, shielded relation load), freeing its slot and connection."""

_GRAPHQL_RELATION_SLOTS: Final = 8
"""Relation loads every GraphQL subscription of this process runs at the same time, at most (each holds a
database session): a burst of events to many subscribers cannot exhaust the pool."""


class Realtime:
    """What the door needs while the app runs (one per built app; see the module docstring)."""

    def __init__(
        self,
        settings: Settings,
        specs: Sequence[ActionSpec],
        cors: CorsConfig | None,
        graphql_schema: "strawberry.Schema | None" = None,
    ) -> None:
        self.settings = settings
        self.graphql_schema = graphql_schema
        """The schema GraphQL subscriptions run against (`graphql_endpoint`); None when it has none."""
        self.event_timeout: float = _GROUP_TIMEOUT
        """Seconds one GraphQL subscription may take to run one event (its selection and relation loads); past
        it the subscription ends with `error`, code `busy` (`GraphQLConnection._run`). Also the bound on each
        subscribe check, subscription re-check and credential re-resolve, its wait for a turn included (`turn`)."""
        self.graphql_slots = asyncio.Semaphore(_GRAPHQL_RELATION_SLOTS)
        """Shared by every GraphQL subscription's context (`SubscriptionContext`) for its relation loads."""
        self.specs: dict[str, ActionSpec] = {spec.name: spec for spec in specs}
        self.hub = Hub(settings.realtime_max_connections_per_user)
        self.recheck_slots = asyncio.Semaphore(_RECHECK_CONCURRENCY)
        """Bounds the subscription re-checks running at once, on both doors (`_recheck_subscriptions`)."""
        self.credential_slots = asyncio.Semaphore(_CREDENTIAL_CONCURRENCY)
        """Bounds the credential re-resolves running at once (`BaseConnection.recheck`)."""
        self.subscribe_slots = asyncio.Semaphore(_SUBSCRIBE_CONCURRENCY)
        """Bounds the subscribe checks running at once, on both doors (`Connection._subscribe`, and the
        `SubscriptionContext` of each GraphQL subscription). Every turn of these three is taken with `turn`, so
        `event_timeout` covers the wait for it as well as the check."""
        self.live: set[BaseConnection] = set()
        """Every connection being served, authenticated or not."""
        self.changing: dict[BaseConnection, _Change] = {}
        """Connections re-checking because a broker message said their credential or membership changed (`_recheck`):
        a publication waits for that re-check, within its bound, before it reaches them (`_settled`). Kept after it
        ended with an error (the caller unresolved) until a later re-check resolves it."""
        self._pending: dict[str, int] = {}
        """Connections not yet authenticated, per client address bucket (`address_bucket`)."""
        self._pending_total = 0
        self._cors = cors
        self._addresses = ClientAddresses.from_settings(settings)
        self._origin = url_origin(settings.app_url)
        self._records: dict[str, ActionSpec] = {
            spec.resource.__bast__.plural: spec
            for spec in specs
            if spec.crud_op == "get" and spec.resource is not None
        }
        """The served CRUD `get` of each model, by plural: the models with record channels."""
        self.broker: Broker = (
            RedisBroker(settings.redis_url.get_secret_value(), settings.realtime_redis_channel, self.receive)
            if settings.realtime_broker == "redis" and settings.redis_url is not None
            else MemoryBroker(self.receive)
        )
        self._inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=_INBOX_SIZE)
        self._waiting = 0
        """Publications waiting in `_inbox`, counting each entry of a GraphQL batch: at most `_INBOX_SIZE`."""
        self._worker: asyncio.Task[None] | None = None
        self.stopping = False
        """Shutting down: a new connection is accepted and closed 1001 at once (a client sees why)."""

    @property
    def statement_timeout(self) -> float:
        """Seconds the database may take over any one statement of the read-only contexts subscription delivery
        opens (group re-reads, record-existence checks, JSON policy checks, and relation loads through
        `SubscriptionContext`), on the dialects that can stop one (`open_context(statement_timeout=...)`):
        `event_timeout` plus `_STATEMENT_GRACE`."""
        return self.event_timeout + _STATEMENT_GRACE

    def origin_allowed(self, origin: str | None) -> bool:
        """A browser's `Origin` must be the app's own (`APP_URL`) or one CORS allows; no `Origin` (not a
        browser) is allowed. Cross-site WebSocket hijacking is a page on another site opening a socket with the
        user's ambient credentials: the door takes none, but the check still refuses such a page."""
        if origin is None:
            return True
        if self._origin is not None and url_origin(origin) == self._origin:
            return True
        # Only origins CORS names: `*` lets any page read responses that carry no credential, but it must not
        # let any page open a socket (as the MCP door, which allows only its own origin). Named origins
        # listed beside `*` are still let in.
        parsed = parse_origin(origin)
        return self._cors is not None and parsed is not None and any(rule.matches(parsed) for rule in self._cors.rules)

    def client_address(self, peer: str | None, headers: Headers) -> str | None:
        """The client's address behind `TRUSTED_PROXIES`, as the rate limiter reads it."""
        return self._addresses.resolve(peer, headers)

    async def resolve(self, headers: Headers, spec: ActionSpec = CONNECT_SPEC, *, client: str | None = None) -> Caller:
        """The caller `headers` stand for, as the doors resolve one for an action that is not public, in a
        request session of its own (with `database`). A refusal is audited under `spec`'s name:
        `realtime.connect`, or `realtime.recheck` for an open connection's re-check; the entry records the address
        resolved from `client`, the peer, and `headers`."""
        if has_organization(headers, self.settings) and "organizations" not in get_hooks().features:
            raise organizations_disabled(self.settings)
        hooks = get_hooks()
        if not hooks.callers:
            return Caller()
        provider = hooks.session
        session: AbstractAsyncContextManager[None] = nullcontext() if provider is None else provider.request()
        async with session:
            try:
                return await run_caller_steps(spec, headers)
            except BastError as exc:
                await audit_refused_caller(spec, headers, self.settings, exc, "websocket", client=client)
                raise

    # --- channels --------------------------------------------------------------------------------------

    async def check_subscribe(self, channel: str, actor: Actor, organization_id: int | None) -> None:
        """Raise NotFound for a channel that does not exist (or a record `actor` cannot see in the
        organization), PolicyDenied for one its policy refuses `actor`."""
        policy = topic_policy(channel)
        if policy is not None:
            await policies.check(policy, actor, None)
            return
        from bast.models.ids import load_record, parse_path_id

        plural, _, named = channel.partition(".")
        spec = self._records.get(plural) if named else None
        if spec is None or spec.resource is None:
            raise NotFound("Unknown channel")
        value = parse_path_id(spec.resource, named)  # NotFound for what names no record of it
        if str(value) != named:  # one record, one channel name: its canonical form only
            raise NotFound()
        async with open_context(
            actor=actor, org=organization_id, via="websocket", label="realtime.subscribe",
            defer_events=True, read_only=True, audit_writes=False,
            missing_organization=at_door("websocket", actor, organization_id),
        ):
            try:
                record = await load_record(spec.resource, value)
            except NotFound:
                raise NotFound() from None
            await policies.check(spec.policy, actor, record)

    async def receive(self, published: dict[str, Any]) -> None:
        """A broker message for this process: a re-check is done at once; a publication waits its turn. One
        task delivers them, one at a time, in the order received, so pushes keep their order and a burst
        never holds more than one database session for re-reads."""
        if published.get("kind") == "recheck":
            self._recheck(published)
            return
        if published.get("kind") == BATCH:  # one commit's subscription messages: only those held here wait
            entries: list[object] = published.get("messages") or []
            held = [
                message
                for message in (cast(dict[str, Any], entry) for entry in entries if isinstance(entry, dict))
                if message.get("kind") == "graphql" and self._has_receivers(message)
            ]
            if not held:
                return
            if len(held) > MESSAGES_PER_PUBLISH:  # more than Bast puts in one: not from a Bast sender
                logger.warning("Realtime: a GraphQL batch of %d messages was cut to %d", len(held), MESSAGES_PER_PUBLISH)
                held = held[:MESSAGES_PER_PUBLISH]
            published = {"kind": BATCH, "messages": held}
        elif not self._has_receivers(published):
            return  # with Redis every process sees every publication: most have no subscriber here
        count = _size(published)
        if self._waiting + count > _INBOX_SIZE:
            logger.warning("Realtime delivery is %d publications behind: %d were dropped", self._waiting, count)
            return
        try:
            self._inbox.put_nowait(published)
        except asyncio.QueueFull:  # not reached while `_waiting` bounds it; a test may shrink the queue
            logger.warning("Realtime delivery is %d publications behind: %d were dropped", self._waiting, count)
            return
        self._waiting += count
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._deliver_all())

    def _has_receivers(self, published: dict[str, Any]) -> bool:
        """Whether a connection of this process holds what `published` is for: its channel, or for a GraphQL
        subscription message its key (`gql/<key>`) or that key for its one record (`gql/<key>/<id>`)."""
        if published.get("kind") != "graphql":
            return self.hub.has_subscribers(str(published.get("channel")))
        message_key, record_id = str(published.get("key")), published.get("id")
        key = f"gql/{message_key}"
        if self.hub.has_subscribers(key):
            return True
        if not isinstance(record_id, int):
            return False
        if self.hub.has_subscribers(f"{key}/{record_id}"):
            return True
        # A record's deletion also ends its `updated(id)` subscribers.
        return message_key.endswith("/deleted") and self.hub.has_subscribers(_updated_key(message_key, record_id))

    async def _deliver_all(self) -> None:
        while True:
            published = await self._inbox.get()
            try:
                await self.deliver(published)  # bounded: each re-read has its own cut-off
            except Exception:
                logger.exception("Delivering a realtime publication failed")
            finally:
                self._waiting -= _size(published)

    async def deliver(self, published: dict[str, Any]) -> None:
        """Hand a broker message to this process's connections: those in exactly its organization subscribed
        to its channel; a record re-read per receiver group (see the module docstring). A GraphQL subscription
        message goes to `_deliver_graphql`."""
        if published.get("kind") == "recheck":
            self._recheck(published)
            return
        if published.get("kind") == "graphql":
            await self._deliver_graphql(published)
            return
        if published.get("kind") == BATCH:  # in order; one that fails does not stop the rest
            messages: list[dict[str, Any]] = published.get("messages") or []
            for message in messages:
                try:
                    await self._deliver_graphql(message)
                except Exception:
                    logger.exception("Delivering a GraphQL subscription message failed")
            return
        organization, channel, event = published.get("organization"), published["channel"], published["event"]
        receivers = await self._settled([
            connection
            for connection in self.hub.subscribers(channel)
            if connection.caller.organization_id == organization and not connection.closing
        ])
        if not receivers:
            return
        if published["kind"] == "topic":
            _send(receivers, channel, push(channel, event, dumps(published.get("data"))))
            return
        if event == "deleted":
            _send(receivers, channel, push(channel, event, dumps({"id": published.get("named", published["id"])})))
            return
        spec = self._records.get(published["model"])
        if spec is None or spec.resource is None:
            return
        record_id = published["id"]

        async def read(actor: Actor, org: int | None) -> bytes | None:
            return await self._read_as(spec, actor, org, record_id)

        def send(members: list[BaseConnection], actor: Actor, org: int | None, body: bytes) -> None:
            # Still subscribed after the re-read, and still the caller it was read for: one whose roles changed
            # meanwhile (its channel re-checked and passed already) never gets what the old roles could see.
            current = [member for member in members if member.caller.actor == actor]
            _send(current, channel, push(channel, event, body))

        await _per_group(receivers, organization, read, send, published["model"], channel)

    async def _deliver_graphql(self, published: dict[str, Any]) -> None:
        """Hand a GraphQL subscription message (`bast.subscriptions`) to the subscriptions of this process's
        GraphQL connections in exactly its organization holding its key, or its key for its one record. A record
        is re-read per receiver group (actor, organization) as `_read_record` does, and queued to each
        subscription of the group as a `_Row` with the group's caller, which its selection then runs over; one
        the group cannot read is skipped for it, and when it still exists the group's subscribers of that one
        record are told (`GraphQLConnection.refuse`: they end with `not_found`). `deleted` goes to the subscribers
        of that record only, as its id (it cannot be re-read: they were checked when they subscribed, and their
        subscription watched the record's updates since), and its `updated(id)` subscribers end (`complete`:
        `GraphQLConnection.gone`). A JSON event's data goes as it is, to the groups its declared policy still lets
        in, checked once per group (`_allowed`)."""
        from bast.realtime.graphql_ws import GraphQLConnection

        organization, record_id = published.get("organization"), published.get("id")
        key = f"gql/{published['key']}"
        scoped = None if record_id is None else f"{key}/{record_id}"
        message_key = str(published["key"])
        if message_key.startswith("model/") and message_key.endswith("/deleted"):
            if not isinstance(record_id, int) or scoped is None:
                return
            # Only to the record's own subscribers, as its id, never re-read; its `updated(id)` subscribers end.
            for connection in await self._settled(self._graphql_holders([scoped], organization)):
                connection.deliver(scoped, None, published.get("named", record_id))  # the id a client knows
            watched = _updated_key(message_key, record_id)
            for connection in await self._settled(self._graphql_holders([watched], organization)):
                connection.gone(watched)
            return
        receivers = await self._settled(self._graphql_holders([key] if scoped is None else [key, scoped], organization))
        field = None
        for connection in receivers:
            field = connection.field_for(key) or (connection.field_for(scoped) if scoped is not None else None)
            if field is not None:
                break
        if field is None:
            return
        from bast._graphql_subscriptions import Checked
        from bast.graphql import _Caller, _EventLoads, _Row  # pyright: ignore[reportPrivateUsage]

        if field.model is None:  # a JSON event: no record to re-read, but its policy is checked per group
            data, policy = published.get("data"), field.policy
            assert policy is not None  # a JSON event always has one

            async def allowed(actor: Actor, org: int | None) -> bool | None:
                return await self._allowed(policy, actor, org)

            def send_data(members: list[BaseConnection], actor: Actor, org: int | None, _: bool) -> None:
                checked = Checked(data, _Caller(actor, org))  # skipped by a subscription whose caller changed since
                for connection in members:
                    cast(GraphQLConnection, connection).deliver(key, None, checked)

            await _per_group(receivers, organization, allowed, send_data, published["key"], key)
            return
        if not isinstance(record_id, int) or scoped is None:
            return
        get_spec, model = field.get_spec, field.model
        assert get_spec is not None  # a model field has its served `get`

        existence: list[asyncio.Task[bool]] = []
        # Whether a receiver watches this one record (told when it can no longer see it): once per event.
        watched = any(connection.holds(scoped) for connection in receivers)

        async def read(actor: Actor, org: int | None) -> "Model | object | None":
            record = await self._read_record(get_spec, actor, org, record_id, label="graphql.push")
            if record is not None or not watched:
                return record
            if not existence:  # once per publication, whichever group asks first
                existence.append(asyncio.ensure_future(self._exists(model, org, record_id)))
            # Gone (deleted since this was published): its `deleted` message follows. Still there: this group
            # can no longer see it.
            return _REFUSED if await asyncio.shield(existence[0]) else None

        def send(members: list[BaseConnection], actor: Actor, org: int | None, value: "Model | object") -> None:
            caller = _Caller(actor, org)
            if value is _REFUSED:  # only the record's own subscribers learn of it, and end (`not_found`)
                for connection in members:
                    cast(GraphQLConnection, connection).refuse(scoped, caller)
                return
            row = _Row(cast("Model", value), caller, _EventLoads(caller))  # the group's relation loads, shared
            for connection in members:
                cast(GraphQLConnection, connection).deliver(key, record_id, row)  # what it still holds now

        try:
            await _per_group(receivers, organization, read, send, str(published.get("model")), key)
        finally:
            for task in existence:
                task.cancel()

    def _graphql_holders(self, keys: list[str], organization: int | None) -> "list[GraphQLConnection]":
        """This process's GraphQL connections in exactly `organization`, not closing, holding any of `keys`."""
        from bast.realtime.graphql_ws import GraphQLConnection

        holders: set[BaseConnection] = set()
        for key in keys:
            holders |= self.hub.subscribers(key)
        return [
            connection
            for connection in holders
            if isinstance(connection, GraphQLConnection)
            and connection.caller.organization_id == organization
            and not connection.closing
        ]

    async def _exists(self, model: "type[Model]", org: int | None, record_id: int) -> bool:
        """Whether the record `record_id` of `model` still exists, whoever may see it: read as the system in `org`
        (the published record's own organization), with no scope or policy. Asked only when a subscriber of that
        record could not re-read it, to tell a record they lost sight of from one deleted meanwhile; the answer
        is never sent to anyone. A soft-deleted record is gone too: its `deleted` message follows."""
        from sqlalchemy import select

        from bast._context import current_context, system
        from bast.models.soft_delete import is_soft_delete

        async with open_context(
            actor=system("graphql.push"), org=org, via="websocket", label="graphql.push",
            defer_events=True, read_only=True, audit_writes=False,
            statement_timeout=self.statement_timeout,
        ):
            table = model.__table__
            conditions = [table.c.id == record_id]
            if is_soft_delete(model):
                # `== False`, not `false()`: this push-side module may import only `select` from SQLAlchemy
                # (tests/architecture/test_doors.py). A SQL comparison: "= false", "= 0".
                conditions.append(table.c.is_deleted == False)  # noqa: E712
            statement = select(table.c.id).where(*conditions).limit(1)
            return (await current_context().session.execute(statement)).first() is not None

    def _recheck(self, published: dict[str, Any]) -> None:
        """Re-check, now, this process's connections of the actor a credential change names (in the
        organization it names, when it names one). With no actor, every connection acting in the organization it
        names (a soft-deleted organization: one message for all of them, whoever the actor)."""
        actor_type, actor_id = published.get("actor_type"), published.get("actor_id")
        organization = published.get("organization")
        if actor_type is None and actor_id is None:
            if not isinstance(organization, int) or isinstance(organization, bool):
                return
            connections = self.hub.connections()
        elif isinstance(actor_type, str) and isinstance(actor_id, str):
            connections = self.hub.of_actor(actor_type, actor_id)
        else:
            return
        for connection in connections:
            if organization is None or connection.caller.organization_id == organization:
                connection.recheck_soon(force=True)
                task = connection.rechecking  # the one just started, or the one running, which runs again
                if task is None:
                    continue
                known = self.changing.get(connection)
                if known is not None and known.task is task:
                    continue  # that re-check runs again: it keeps its bound, so changes cannot push it back
                self.changing[connection] = _Change(task, asyncio.get_running_loop().time() + self.event_timeout)
                task.add_done_callback(lambda _, connection=connection, task=task: self._changed(connection, task))

    def _changed(self, connection: BaseConnection, task: "asyncio.Task[None] | None") -> None:
        """`task`, `connection`'s re-check after a change, ended: forget the change, unless it ended with the
        caller unresolved (an error that is no refusal): then the connection gets no publication until a later
        re-check resolves it (`_settled` asks again)."""
        change = self.changing.get(connection)
        if change is None or change.task is not task:
            return
        if connection.unresolved and not connection.closing:
            change.task = None
        else:
            del self.changing[connection]

    async def _settled[C: BaseConnection](self, receivers: list[C]) -> list[C]:
        """`receivers`, minus those a credential or membership change makes wait (`changing`): the publication
        waits for their re-checks to end, each until its own bound (`event_timeout` from the change, so a stalled
        re-check holds the worker up once, not once per publication). Then those that closed meanwhile, are still
        re-checking past their bound, or ended with the caller unresolved are left out of this publication: they
        fail closed. A commit's re-checks reach the broker before its data (`bast.realtime.channels`), so its data
        is never read as a caller the same commit revoked. The list is filtered, not collected again: the send
        steps check each connection's subscriptions and caller as they are then. Nothing to wait for (no change
        under way in this process, the common case): `receivers`, as they are."""
        if not self.changing:
            return receivers
        changes = [(connection, change) for connection in receivers if (change := self.changing.get(connection))]
        if not changes:
            return receivers
        loop = asyncio.get_running_loop()
        for connection, change in changes:
            if change.task is not None and change.task.done():  # its done-callback has not run yet
                self._changed(connection, change.task)
            elif change.task is None and not connection.unresolved:  # resolved by a later re-check since
                self.changing.pop(connection, None)
        pending = {change.task for _, change in changes if change.task is not None and not change.task.done()}
        # One wait, until the latest of their bounds: a re-check with an earlier one may be waited for a little
        # longer than its own, never past `event_timeout` from the latest change.
        deadline = max((change.deadline for _, change in changes if change.task in pending), default=loop.time())
        if pending and deadline > loop.time():
            await asyncio.wait(pending, timeout=deadline - loop.time())
        late = 0
        for connection, change in changes:
            if change.task is not None and change.task.done():
                self._changed(connection, change.task)
            elif change.task is not None and not change.reported:
                change.reported = True
                late += 1
        if late:
            logger.warning(
                "Realtime: %d re-checks of a changed credential ran past %ss; their connections get no publication "
                "until they end", late, self.event_timeout,
            )
        return [connection for connection in receivers if not connection.closing and connection not in self.changing]

    async def _read_as(self, spec: ActionSpec, actor: Actor, org: int | None, record_id: int) -> bytes | None:
        """The record rendered as `actor` in `org` would get it from the `get` action; None when they cannot."""
        record = await self._read_record(spec, actor, org, record_id)
        return None if record is None else dumps(record)

    async def _read_record(
        self, spec: ActionSpec, actor: Actor, org: int | None, record_id: int, *, label: str = "realtime.push"
    ) -> "Model | None":
        """The record as `actor` in `org` would get it from `spec` (a model's `get`): read in their organization
        and list scopes, in a read-only context of their own, then checked by the `get` policy. None when they
        cannot see it or the policy refuses it."""
        assert spec.resource is not None
        async with open_context(
            actor=actor, org=org, via="websocket", label=label,
            defer_events=True, read_only=True, audit_writes=False,
            statement_timeout=self.statement_timeout,
        ):
            from bast.models.ids import find_by_key

            record = await find_by_key(spec.resource, record_id)  # the key the publication carried
            if record is None:
                return None
            try:
                await policies.check(spec.policy, actor, record)
            except (PolicyDenied, Unauthenticated):  # Unauthenticated: a refused credential kept as anonymous
                return None
            return record

    async def _allowed(self, policy: str, actor: Actor, org: int | None) -> bool | None:
        """True when `policy` (with no record) lets `actor` in `org`, checked in a read-only context of their own
        (a policy may read the database); None when it refuses."""
        async with open_context(
            actor=actor, org=org, via="websocket", label="graphql.push",
            defer_events=True, read_only=True, audit_writes=False,
            statement_timeout=self.statement_timeout,
        ):
            try:
                await policies.check(policy, actor, None)
            except (PolicyDenied, Unauthenticated):  # Unauthenticated: a refused credential kept as anonymous
                return None
            return True

    def recheck_soon(self, connection: BaseConnection) -> None:
        """Check `connection`'s caller again soon (a call was refused as it: the credential may be gone)."""
        connection.recheck_soon()

    async def endpoint(self, websocket: WebSocket, connection_class: type[BaseConnection] = Connection) -> None:
        """Serve one WebSocket as a `connection_class` (the realtime door's by default): the origin checked, the
        connections waiting to authenticate bounded (per client address and in all), and a client that does
        not offer the class's subprotocol closed 4406 (accepted first, with no subprotocol, so the client sees
        the code: a close before accepting reaches it as a bare HTTP 403, as graphql-ws's own server does)."""
        if not self.origin_allowed(websocket.headers.get("origin")):
            if "websocket.http.response" in websocket.scope.get("extensions", {}):
                await websocket.send_denial_response(json_response(error_body("forbidden", "Origin not allowed"), 403))
            else:
                await websocket.close(code=CloseCode.FORBIDDEN)  # before accept: the server answers 403
            return
        bucket = address_bucket(self.client_address(websocket.client.host if websocket.client else None, websocket.headers))
        if (
            self._pending.get(bucket, 0) >= self.settings.realtime_max_pending_per_address
            or self._pending_total >= self.settings.realtime_max_pending
        ):  # before `auth` nothing else bounds a socket: refuse at the handshake, before reading a frame
            if "websocket.http.response" in websocket.scope.get("extensions", {}):
                body = error_body("too_many_connections", "Too many connections waiting to authenticate")
                await websocket.send_denial_response(json_response(body, 429))
            else:
                await websocket.close(code=CloseCode.TOO_MANY_CONNECTIONS)
            return
        subprotocol = connection_class.subprotocol
        if subprotocol is not None and subprotocol not in websocket.scope.get("subprotocols", ()):
            await _refuse_subprotocol(websocket)  # never counted as waiting to authenticate
            return
        self._pending[bucket] = self._pending.get(bucket, 0) + 1
        self._pending_total += 1
        connection = connection_class(websocket, self)
        connection.pending = bucket
        self.live.add(connection)
        if self.stopping:  # accepted, then closed 1001 at once: a code a client can tell from a refusal
            connection.close_soon(CloseCode.GOING_AWAY, "Server shutting down")
        try:
            await connection.serve()
        finally:
            self.live.discard(connection)
            self.changing.pop(connection, None)  # one whose re-check ended unresolved would stay otherwise
            self.authenticated(connection)

    async def graphql_endpoint(self, websocket: WebSocket) -> None:
        """GraphQL subscriptions over `graphql-transport-ws` (`bast.realtime.graphql_ws`), at /graphql."""
        from bast.realtime.graphql_ws import GraphQLConnection

        await self.endpoint(websocket, GraphQLConnection)

    def authenticated(self, connection: BaseConnection) -> None:
        """`connection` no longer counts as waiting to authenticate (authenticated, refused or gone)."""
        bucket, connection.pending = connection.pending, None
        if bucket is None:
            return
        self._pending_total -= 1
        left = self._pending.get(bucket, 0) - 1
        if left > 0:
            self._pending[bucket] = left
        else:
            self._pending.pop(bucket, None)

    async def shut_down(self, timeout: float = 5.0) -> None:
        """Close every connection 1001 and wait (at most `timeout` seconds) for them to finish; refuse new ones."""
        self.stopping = True
        for connection in list(self.live):
            connection.close_soon(CloseCode.GOING_AWAY, "Server shutting down")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while self.live and loop.time() < deadline:
            await asyncio.sleep(0.01)

    @asynccontextmanager
    async def lifespan(self) -> AsyncGenerator[None]:
        await self.broker.start()
        try:
            yield
        finally:
            await self.shut_down()
            await self.broker.close()
            if self._worker is not None:
                self._worker.cancel()
                await asyncio.gather(self._worker, return_exceptions=True)


async def _refuse_subprotocol(websocket: WebSocket) -> None:
    """Accept (no subprotocol), then close 4406 at once; bounded, so a stalled client never keeps the handler."""
    try:
        await asyncio.wait_for(websocket.accept(), _REFUSAL_SECONDS)
        await asyncio.wait_for(
            websocket.close(code=CloseCode.SUBPROTOCOL, reason="Subprotocol not acceptable"), _REFUSAL_SECONDS
        )
    except Exception:  # the client left, or stalled, in the meantime
        pass


async def _per_group[T](
    receivers: Sequence[BaseConnection],
    organization: int | None,
    read: Callable[[Actor, int | None], Awaitable[T | None]],
    send: Callable[[list[BaseConnection], Actor, int | None, T], None],
    model: str,
    where: str,
) -> None:
    """Re-read a published record once per receiver group (actor, organization) with `read`, and `send` what
    each group may see to its members: at most `_READ_CONCURRENCY` groups at a time, each within
    `_GROUP_TIMEOUT`, all within `_PUBLICATION_DEADLINE`. A group whose read fails or is late misses this
    publication (logged); one that reads None (cannot see the record) is skipped."""
    groups: dict[tuple[Actor, int | None], list[BaseConnection]] = {}
    for connection in receivers:
        groups.setdefault((connection.caller.actor, organization), []).append(connection)
    slots = asyncio.Semaphore(_READ_CONCURRENCY)

    async def one(actor: Actor, org: int | None, members: list[BaseConnection]) -> bool:
        async with slots:
            try:
                value = await asyncio.wait_for(read(actor, org), _GROUP_TIMEOUT)
            except TimeoutError:
                return False
            except Exception:
                logger.exception("Re-reading a published %s record for its subscribers failed", model)
                return False
        if value is not None:
            send(members, actor, org, value)
        return True

    tasks = [asyncio.create_task(one(actor, org, members)) for (actor, org), members in groups.items()]
    finished, late = await asyncio.wait(tasks, timeout=_PUBLICATION_DEADLINE)
    for task in late:
        task.cancel()
    if late:
        await asyncio.gather(*late, return_exceptions=True)
    delivered = sum(1 for task in finished if not task.cancelled() and task.exception() is None and task.result())
    if delivered < len(tasks):
        logger.warning(
            "Realtime push on %s delivered to %d of %d receiver groups: the rest timed out or failed",
            where, delivered, len(tasks),
        )


@dataclass(slots=True)
class _Change:
    """A connection's re-check after a credential or membership change (`Realtime.changing`): the task (None once
    it ended with the caller unresolved), when publications stop waiting for it, and whether running past that
    was logged."""

    task: "asyncio.Task[None] | None"
    deadline: float
    reported: bool = False


def _size(published: dict[str, Any]) -> int:
    """How many publications a queued message counts as: a GraphQL batch's entries, else one."""
    return len(published["messages"]) if published.get("kind") == BATCH else 1


def _updated_key(deleted: str, record_id: int) -> str:
    """The Hub key of the `updated(id)` subscribers of the record a `model/<plural>/deleted` message names."""
    return f"gql/{deleted.removesuffix('/deleted')}/updated/{record_id}"


def _send(connections: list[BaseConnection], channel: str, data: bytes) -> None:
    """Queue `data` to each of `connections` still subscribed to `channel` now, and not re-checking it (`held`)."""
    for connection in connections:
        if channel in connection.subscriptions and channel not in connection.held:
            connection.send(data)
