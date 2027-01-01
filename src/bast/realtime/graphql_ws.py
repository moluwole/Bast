"""GraphQL subscriptions over WebSocket at /graphql, speaking `graphql-transport-ws` (the protocol of the
graphql-ws library, which GraphiQL and Apollo use), on the realtime door's connection (`BaseConnection`): the
same send queue, limits, authentication, actor count, expiry and re-checks as /realtime.

1. The client must offer the `graphql-transport-ws` subprotocol, or the socket is accepted and closed 4406 at once
   (`Realtime.endpoint`, after the origin check and the caps on unauthenticated sockets; not counted by them).
2. Its first message must be `connection_init`, within `REALTIME_AUTH_TIMEOUT` (else 4408); a `ping` before it
   is answered, any other message closes 4401 (the protocol's code). The payload carries the credential as the
   realtime `auth` message does (`token`, `api_key`, `organization`) or as the headers GraphiQL sends from its
   headers editor (`Authorization: Bearer ...`, `X-API-Key`, the organization header; case-insensitive), read
   by `parse_init`. A refusal closes 4401 / 4403 / 4400 with nothing sent first (the protocol has no error
   frame before `connection_ack`), and is audited as on /realtime. Accepted: `connection_ack` with payload
   `{"actor": {"type", "id"}, "organization": n}`. A second `connection_init`: 4429.
3. Then `subscribe`, `complete`, `ping` and `pong`; anything else, or a malformed message, closes 4400.
   `subscribe` with the id of a subscription still running closes 4409; faster than the realtime door's subscribe
   token bucket allows, with a document (`query`) over `GRAPHQL_MAX_SUBSCRIPTION_DOCUMENT_BYTES` UTF-8 bytes or
   `GRAPHQL_MAX_DOCUMENT_LINES` lines, or over `GRAPHQL_MAX_SUBSCRIPTIONS`, it is answered `error` (code
   `rate_limited` / `bad_request`); a document over either cap is refused before it is parsed or validated (both run on the event loop), and still spends a
   subscribe token. Each subscription is a task iterating `schema.subscribe(...)` (`bast._graphql_subscriptions`):
   a document the schema refuses (syntax, its shape, validation, depth, not a subscription) is answered `error`
   with its errors, the shape (`GRAPHQL_MAX_TOKENS`, `GRAPHQL_MAX_SELECTIONS`, `GRAPHQL_MAX_OVERLAPS`) checked
   before validation as on HTTP (`bast._graphql_shape`, a schema extension); a subscribe check that refuses
   comes back as one result, answered `next` (data null and the error) then `complete`; otherwise every result
   is a `next`. Once its subscribe check passed the subscription holds its `gql/...` keys in the Hub (in the
   step that sets `stream.ready`), until it ends; `Realtime.deliver` hands it events through
   `GraphQLConnection.deliver`.
   When it ends on its own the server sends `complete` and the id may be used again (`<model>Deleted(id)` does
   once it has delivered the id, `<model>Updated(id)` once its record is deleted; an id-scoped subscription whose record its caller can no longer see is answered
   `error`, code `not_found`, instead); a client's `complete` ends it with nothing sent back, and a `complete`
   for an id not running is ignored.
4. After half `REALTIME_IDLE_TIMEOUT` with no message from the client the server sends `ping` (graphql-ws
   clients do not ping by default), once per silence; the client's `pong` counts as a message.
5. The credential is held as on /realtime (`BaseConnection`): closed 4440 at the token's expiry, and 4441 / 4442
   when a re-check finds it revoked or the member removed, ending every subscription. A re-check that finds the
   caller's roles changed gives every subscription the new caller and checks each again
   (`_recheck_subscriptions`): one refused, or whose check cannot run, is answered `error` (code `forbidden`,
   `not_found`, ..., or `internal_error` / `busy`) and ended, the connection and the others kept. Relation fields in an event load as the WebSocket door ("websocket"),
   as its re-read does.

A subscription with `REALTIME_SEND_QUEUE` events waiting to be executed (a newer `updated` row of a record
already waiting replaces it, so a burst of updates to one record waits as one) closes the connection 1013 at the next
one, as a client too slow to read its messages does. Closing the connection cancels every subscription and
releases its keys.
"""

import asyncio
import logging
from contextlib import aclosing
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Final, cast

from starlette.websockets import WebSocket

from bast import _json
from bast.errors import public_code
from bast.json_depth import too_deep, too_deep_message
from bast.realtime import CloseCode
from bast.realtime.connection import BaseConnection, TurnTimedOut, turn
from bast.realtime.protocol import MAX_ID_LENGTH, MAX_ORGANIZATION_TEXT, Auth, ProtocolError, public_organizations

if TYPE_CHECKING:  # strawberry is imported only once a subscription runs
    from bast._graphql_subscriptions import SubscriptionContext, SubscriptionField, SubscriptionStream
    from bast.graphql import _Caller  # pyright: ignore[reportPrivateUsage]
    from bast.realtime.runtime import Realtime

logger = logging.getLogger("bast.realtime")

GRAPHQL_TRANSPORT_WS: Final = "graphql-transport-ws"
"""The one subprotocol served at /graphql."""

_PING: Final = b'{"type":"ping"}'
_PONG: Final = b'{"type":"pong"}'
_INTERNAL_MESSAGE: Final = "Internal server error"
_TOO_LONG: Final = "An event took too long to run: subscribe again"


@dataclass(frozen=True)
class _Init:
    payload: object


@dataclass(frozen=True)
class _Ping:
    pass


@dataclass(frozen=True)
class _Pong:
    pass


@dataclass(frozen=True)
class _Subscribe:
    id: str
    query: str
    variables: dict[str, Any] | None
    operation_name: str | None


@dataclass(frozen=True)
class _Complete:
    id: str


type _Message = _Init | _Ping | _Pong | _Subscribe | _Complete


def parse_message(text: str, *, max_depth: int) -> _Message:
    """The client message `text` holds; `ProtocolError` for anything that is not one, or for one nested more
    than `max_depth` deep (`REQUEST_MAX_JSON_DEPTH`): the connection then closes 4400. Fields a message does
    not use are ignored."""
    if too_deep(text, max_depth):
        raise ProtocolError(too_deep_message(max_depth))
    try:
        decoded: object = _json.loads(text)
    except _json.JSONDecodeError:
        raise ProtocolError("The message is not valid JSON") from None
    if not isinstance(decoded, dict):
        raise ProtocolError("A message must be a JSON object")
    data = cast(dict[str, object], decoded)
    kind = data.get("type")
    if kind == "connection_init":
        return _Init(data.get("payload"))
    if kind == "ping":
        return _Ping()
    if kind == "pong":
        return _Pong()
    if kind not in ("subscribe", "complete"):
        raise ProtocolError("Unknown message type: send connection_init, subscribe, complete, ping or pong")
    id = data.get("id")
    if not isinstance(id, str) or not id or len(id) > MAX_ID_LENGTH:
        raise ProtocolError(f"A {kind} message needs an id of 1 to {MAX_ID_LENGTH} characters")
    if kind == "complete":
        return _Complete(id)
    payload = data.get("payload")
    if not isinstance(payload, dict):
        raise ProtocolError("A subscribe message needs a payload object")
    fields = cast(dict[str, object], payload)
    query, variables, operation_name = fields.get("query"), fields.get("variables"), fields.get("operationName")
    if not isinstance(query, str):
        raise ProtocolError("A subscribe payload needs a query string")
    if variables is not None and not isinstance(variables, dict):
        raise ProtocolError("A subscribe payload's variables must be an object")
    if operation_name is not None and not isinstance(operation_name, str):
        raise ProtocolError("A subscribe payload's operationName must be a string")
    return _Subscribe(id, query, cast(dict[str, Any] | None, variables), operation_name)


def parse_init(payload: object, organization_header: str) -> Auth:
    """The credential a `connection_init` payload carries, as the realtime `auth` message would: `token`,
    `api_key` and `organization` (a positive integer), or their header spellings, matched without regard to
    case: `Authorization` (`Bearer <token>` only), `X-API-Key` and `organization_header` (a string of digits).
    Other keys are ignored; no payload (or null) is anonymous. `ProtocolError` for a value of the wrong kind,
    one credential given twice (in both spellings, or twice in different cases), or both a token and an API
    key."""
    if payload is None:
        return Auth(token=None, api_key=None, organization=None)
    if not isinstance(payload, dict):
        raise ProtocolError("connection_init: the payload must be an object")
    found: dict[str, object] = {}

    def keep(name: str, value: object) -> None:
        if value is None:
            return
        if name in found:
            raise ProtocolError(f"connection_init: {name} is given more than once")
        found[name] = value

    headers = {"authorization": "token", "x-api-key": "api_key", organization_header.lower(): "organization"}
    for key, value in cast(dict[object, object], payload).items():
        if key in ("token", "api_key", "organization"):
            keep(key, _body_value(key, value))
        elif isinstance(key, str) and key.lower() in headers:
            name = headers[key.lower()]
            keep(name, _header_value(name, key, value))
    if "token" in found and "api_key" in found:
        raise ProtocolError("connection_init: send either a token or an API key, not both")
    return Auth(
        token=cast(str | None, found.get("token")),
        api_key=cast(str | None, found.get("api_key")),
        organization=cast(int | str | None, found.get("organization")),
    )


def _body_value(name: str, value: object) -> object:
    if value is None:
        return None
    if name == "organization":
        if public_organizations():  # its public id: the organization header resolver checks its form
            if not isinstance(value, str) or not 0 < len(value) <= MAX_ORGANIZATION_TEXT:
                raise ProtocolError("connection_init: organization must be an organization id (its public id)")
            return value
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ProtocolError("connection_init: organization must be an organization id (a positive integer)")
        return value
    if not isinstance(value, str) or not value:
        raise ProtocolError(f"connection_init: {name} must be a non-empty string")
    return value


def _header_value(name: str, key: str, value: object) -> object:
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ProtocolError(f"connection_init: {key} must be a non-empty string")
    if name == "token":
        scheme, _, token = value.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise ProtocolError("connection_init: Authorization must be 'Bearer <access token>'")
        return token.strip()
    if name == "organization":
        if public_organizations():  # as the header would carry it: the organization header resolver reads it
            if len(value) > MAX_ORGANIZATION_TEXT:
                raise ProtocolError(f"connection_init: {key} must be an organization id")
            return value
        if not value.isascii() or not value.isdigit() or int(value) < 1:
            raise ProtocolError(f"connection_init: {key} must be an organization id (digits)")
        return int(value)
    return value


def _frame(id: str, kind: str, payload: object = None) -> bytes:
    if payload is None:
        return _json.dumps({"id": id, "type": kind})
    return _json.dumps({"id": id, "type": kind, "payload": payload})


def _refusal(id: str, code: str, message: str) -> bytes:
    """An `error` answering subscription `id` before it ran."""
    return _frame(id, "error", [{"message": message, "extensions": {"code": public_code(code)}}])


class GraphQLConnection(BaseConnection):
    """One `graphql-transport-ws` connection (see the module docstring)."""

    subprotocol: ClassVar[str | None] = GRAPHQL_TRANSPORT_WS
    _idle_ping: ClassVar[bytes | None] = _PING

    def __init__(self, websocket: WebSocket, runtime: "Realtime") -> None:
        super().__init__(websocket, runtime)
        self.streams: dict[str, SubscriptionStream] = {}
        """The running subscriptions' streams (`SubscriptionStream`), by subscription id."""
        self.ids_by_key: dict[str, set[str]] = {}
        """The subscription ids holding each Hub key (`gql/...`): the connection is in the Hub under a key
        while at least one of its subscriptions holds it."""
        self._running: dict[str, asyncio.Task[None]] = {}
        self._contexts: dict[str, SubscriptionContext] = {}
        """Each running subscription's GraphQL context, whose caller a re-check replaces."""
        self._ending: set[asyncio.Task[None]] = set()
        """Subscription tasks cancelled from outside (the client's `complete`, a re-check's refusal), until they
        have finished."""

    # --- authenticating ------------------------------------------------------------------------------

    async def _authenticate_once(self) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._settings.realtime_auth_timeout
        while True:
            text = await self._next(max(0.0, deadline - loop.time()), "No connection_init in time")
            received = self._parse(text)
            if isinstance(received, _Init):
                break
            if isinstance(received, _Ping):
                self.send(_PONG)
            elif not isinstance(received, _Pong):
                self._refuse(CloseCode.UNAUTHENTICATED, "unauthenticated", "Unauthorized")
        try:
            auth = parse_init(received.payload, self._settings.organization_header)
        except ProtocolError as exc:
            self._refuse(CloseCode.BAD_MESSAGE, "bad_request", exc.message)
        caller = await self._establish(auth)
        actor = caller.actor
        actor_id, organization = await self._told(caller)
        payload = {"actor": {"type": actor.type, "id": actor_id}, "organization": organization}
        self.send(_json.dumps({"type": "connection_ack", "payload": payload}))

    def _parse(self, text: str) -> _Message:
        try:
            return parse_message(text, max_depth=self._settings.request_max_json_depth)
        except ProtocolError as exc:
            self._refuse(CloseCode.BAD_MESSAGE, "bad_request", exc.message)

    # --- messages ------------------------------------------------------------------------------------

    async def _handle(self, text: str) -> None:
        received = self._parse(text)
        if isinstance(received, _Subscribe):
            self._subscribe(received)
        elif isinstance(received, _Complete):
            self._complete(received.id)
        elif isinstance(received, _Ping):
            self.send(_PONG)
        elif isinstance(received, _Init):
            self._refuse(CloseCode.TOO_MANY_CONNECTIONS, "bad_request", "Too many initialisation requests")

    def _subscribe(self, request: _Subscribe) -> None:
        from bast._graphql_shape import lines_error

        id = request.id
        if id in self.streams:
            self._refuse(CloseCode.DUPLICATE_ID, "bad_request", f"Subscriber for {id} already exists")
        if not self._take_subscribe_token():
            self.send(_refusal(id, "rate_limited", "Too many subscribe messages: slow down"))
            return
        cap = self._settings.graphql_max_subscription_document_bytes
        if len(request.query.encode()) > cap:  # before it is parsed and validated
            self.send(_refusal(id, "bad_request", f"A subscription document may be at most {cap} bytes"))
            return
        error = lines_error(request.query, self._settings.graphql_max_document_lines)
        if error is not None:  # likewise
            self.send(_refusal(id, "bad_request", error))
            return
        limit = self._settings.graphql_max_subscriptions
        if len(self.streams) >= limit:
            self.send(_refusal(id, "bad_request", f"At most {limit} subscriptions per connection"))
            return
        from bast._graphql_subscriptions import SubscriptionContext, SubscriptionStream, document_key
        from bast.graphql import _Caller  # pyright: ignore[reportPrivateUsage]

        stream = SubscriptionStream(self._settings.realtime_send_queue)
        stream.on_ready = lambda: self._hold(id, stream)
        caller = _Caller(self.caller.actor, self.caller.organization_id)
        context = SubscriptionContext(
            caller,
            stream,
            self._settings,
            self._runtime.graphql_slots,
            self._runtime.event_timeout,
            document=document_key(request.query, request.variables, request.operation_name),
            checks=self._runtime.subscribe_slots,
            statement_timeout=self._runtime.statement_timeout,
        )
        self.streams[id] = stream
        self._contexts[id] = context
        self._running[id] = asyncio.create_task(self._run(request, context))

    def _complete(self, id: str) -> None:
        """The client ends subscription `id`: nothing is sent back. An id not running is ignored."""
        stream = self.streams.get(id)
        if stream is not None:
            self._stop(id, stream)

    def _stop(self, id: str, stream: "SubscriptionStream") -> bool:
        """End subscription `id` from outside its task (`_end`) and cancel the task; False when it had already
        ended."""
        task = self._running.get(id)
        if not self._end(id, stream):
            return False
        if task is not None:
            task.cancel()
            self._ending.add(task)
            task.add_done_callback(self._ending.discard)
        return True

    async def _run(self, request: _Subscribe, context: "SubscriptionContext") -> None:
        """Run one subscription until it ends: on its own (answered `complete`, or `error` for a document the
        schema refused), by the client's `complete`, or with the connection (cancelled)."""
        from bast.graphql import _format_error  # pyright: ignore[reportPrivateUsage]

        id, stream = request.id, context.stream
        schema = self._runtime.graphql_schema
        assert schema is not None  # the endpoint is only routed when the schema has subscriptions
        try:
            results = await schema.subscribe(
                request.query,
                variable_values=request.variables,
                context_value=context,
                operation_name=request.operation_name,
            )
            # A refused subscribe check is one result (data null, the error with its `path`) after which the
            # generator ends (Strawberry 0.345 / graphql-core 3.3): answered `next`, then `complete` below.
            # The deadline bounds each event's run (armed by the stream as it hands one over), not the waits.
            async with asyncio.timeout(None) as deadline, aclosing(results):
                context.deadline = deadline
                first = True
                async for result in results:
                    errors = result.errors or []
                    if first and not stream.ready.is_set() and errors and all(error.path is None for error in errors):
                        if self._end(id, stream):  # the document itself was refused: nothing ran
                            self.send(_frame(id, "error", [_format_error(error) for error in errors]))
                        return
                    first = False
                    if self.streams.get(id) is not stream:  # ended meanwhile (a re-check refused it)
                        return
                    payload: dict[str, Any] = {"data": result.data}
                    if errors:
                        payload["errors"] = [_format_error(error) for error in errors]
                    self.send(_frame(id, "next", payload))
            ending = stream.ending
            if self._end(id, stream):  # ended on its own: `complete`, or the error it ended with
                self.send(_frame(id, "complete") if ending is None else _frame(id, "error", [_format_error(ending)]))
        except TimeoutError:
            if context.deadline is None or not context.deadline.expired():  # another timeout: not the event's bound
                logger.exception("Unhandled error in a GraphQL subscription")
                if self._end(id, stream):
                    self.send(_refusal(id, "internal_error", _INTERNAL_MESSAGE))
                return
            logger.warning("A GraphQL subscription event ran past %ss: the subscription was ended", context.event_timeout)
            if self._end(id, stream):
                self.send(_refusal(id, "busy", _TOO_LONG))
        except Exception:
            logger.exception("Unhandled error in a GraphQL subscription")
            if self._end(id, stream):
                self.send(_refusal(id, "internal_error", _INTERNAL_MESSAGE))
        finally:
            context.deadline = None
            self._end(id, stream)

    def _hold(self, id: str, stream: "SubscriptionStream") -> None:
        """Hold the subscription's Hub keys, if it is still running: its subscribe check just passed (the
        stream's `on_ready`, called in the step that sets `ready`, so no publication after it is missed)."""
        if self.streams.get(id) is not stream or self.closing:
            return
        for key in stream.keys:
            holders = self.ids_by_key.setdefault(key, set())
            if not holders:
                self._runtime.hub.subscribe(key, self)
            holders.add(id)

    # --- delivering ----------------------------------------------------------------------------------

    def field_for(self, key: str) -> "SubscriptionField | None":
        """The field of a subscription holding Hub key `key` (every subscription holding it has the same one);
        None when none does."""
        for id in self.ids_by_key.get(key, ()):
            stream = self.streams.get(id)
            if stream is not None and stream.field is not None:
                return stream.field
        return None

    def deliver(self, key: str, record_id: int | None, value: Any) -> None:
        """Queue `value` to each subscription holding Hub key `key`, or `key/<record_id>` (one record's
        subscribers). A subscription whose queue is full (`REALTIME_SEND_QUEUE` events not yet executed)
        closes the connection 1013, as a client too slow to read its messages does."""
        keys = [key] if record_id is None else [key, f"{key}/{record_id}"]
        for held in keys:
            for id in sorted(self.ids_by_key.get(held, ())):
                stream = self.streams.get(id)
                if stream is None or stream.put(value):
                    continue
                logger.info("A GraphQL subscriber read too slowly: closed (%d events waiting)", stream.events.qsize())
                self.close_soon(CloseCode.SLOW_CLIENT, "Too slow")
                return

    def holds(self, key: str) -> bool:
        """Whether a subscription of this connection holds Hub key `key`."""
        return bool(self.ids_by_key.get(key))

    def refuse(self, key: str, caller: "_Caller") -> None:
        """Tell each subscription holding Hub key `key` (one record's: `gql/.../<id>`) that a re-read as `caller`
        found the record no longer visible: each ends with `not_found` (`Refused`), unless its caller has
        changed since. A full queue closes 1013 as `deliver` does."""
        from bast._graphql_subscriptions import Refused

        refused = Refused(caller)
        for id in sorted(self.ids_by_key.get(key, ())):
            stream = self.streams.get(id)
            if stream is None or stream.put(refused):
                continue
            logger.info("A GraphQL subscriber read too slowly: closed (%d events waiting)", stream.events.qsize())
            self.close_soon(CloseCode.SLOW_CLIENT, "Too slow")
            return

    def gone(self, key: str) -> None:
        """Tell each subscription holding Hub key `key` (a record's `gql/model/<plural>/updated/<id>`) that the
        record was deleted: an `updated(id)` subscription ends (`complete`) once the events before it have run
        (`GONE`); a `deleted` one, which also holds the key, ends on its own id instead. A full queue closes 1013
        as `deliver` does."""
        from bast._graphql_subscriptions import GONE

        for id in sorted(self.ids_by_key.get(key, ())):
            stream = self.streams.get(id)
            if stream is None or stream.put(GONE):
                continue
            logger.info("A GraphQL subscriber read too slowly: closed (%d events waiting)", stream.events.qsize())
            self.close_soon(CloseCode.SLOW_CLIENT, "Too slow")
            return

    def _end(self, id: str, stream: "SubscriptionStream") -> bool:
        """Forget subscription `id` (when `stream` is still its stream): close the stream and release the keys
        no other subscription of the connection holds. False when it had already ended."""
        if self.streams.get(id) is not stream:
            return False
        del self.streams[id]
        self._running.pop(id, None)
        self._contexts.pop(id, None)
        stream.close()
        for key in stream.keys:
            holders = self.ids_by_key.get(key)
            if holders is None or id not in holders:
                continue
            holders.discard(id)
            if not holders:
                del self.ids_by_key[key]
                self._runtime.hub.unsubscribe(key, self)
        return True

    async def _on_closed(self) -> None:
        tasks = [*self._running.values(), *self._ending]
        for id, stream in list(self.streams.items()):
            self._end(id, stream)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # --- re-checking the caller ---------------------------------------------------------------------

    async def _recheck_subscriptions(self) -> None:
        """A re-check found the caller's roles changed: every subscription runs as the new caller from now on,
        and each one whose subscribe check passed is checked again as it (`check_subscribe`). One refused
        (`forbidden`, `not_found`, ...) is answered `error` with that error and ended: its id is free again and
        its keys released; the connection and its other subscriptions go on. A check that cannot run (the
        database down: `internal_error`; past `Realtime.event_timeout`: `busy`) ends the subscription the same
        way, with that code: it fails closed, since no later re-check would see a role change to check it again;
        the client may subscribe again and be checked then. The subscriptions are checked at the same time, each
        within that bound, its wait for a turn of the process-wide `recheck_slots` included, so a stalled
        database holds a re-check about one bound in all, and no burst takes more than those turns of the pool.
        A subscription still being subscribed checks itself again as the new caller
        (its resolver sees the caller replaced). Nothing happens once the connection has stopped."""
        from graphql import GraphQLError

        from bast._graphql_subscriptions import check_subscribe
        from bast.graphql import _Caller, _format_error  # pyright: ignore[reportPrivateUsage]

        if self._stopped:
            return
        caller = _Caller(self.caller.actor, self.caller.organization_id)
        for context in self._contexts.values():
            context.caller = caller
        ready = [(id, stream) for id, stream in sorted(self.streams.items()) if stream.ready.is_set()]
        timeout = self._runtime.event_timeout

        async def again(id: str, stream: "SubscriptionStream") -> None:
            field = stream.field
            if field is None or self.streams.get(id) is not stream:
                return
            try:
                # A process-wide turn: a burst queues here instead of taking the pool. The bound covers the wait
                # for the turn as well as the check; credential re-resolves have turns of their own.
                async with turn(self._runtime.recheck_slots, timeout):
                    await check_subscribe(field, stream.arguments, caller)
            except GraphQLError as error:
                if not self._stopped and self._stop(id, stream):
                    self.send(_frame(id, "error", [_format_error(error)]))
            except TurnTimedOut:
                logger.warning("Re-checking a GraphQL subscription ran past %ss; it is ended", timeout)
                if not self._stopped and self._stop(id, stream):
                    self.send(_refusal(id, "busy", _TOO_LONG))
            except Exception:
                logger.exception("Re-checking a GraphQL subscription failed; it is ended")
                if not self._stopped and self._stop(id, stream):
                    self.send(_refusal(id, "internal_error", _INTERNAL_MESSAGE))

        await asyncio.gather(*(again(id, stream) for id, stream in ready))

__all__ = ["GRAPHQL_TRANSPORT_WS", "GraphQLConnection", "parse_init", "parse_message"]
