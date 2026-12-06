"""The realtime door's process-wide state: the settings, the served actions, the connections (`Hub`), and the
endpoint itself, built by the `realtime` feature when the app is."""

import asyncio
import logging
from collections.abc import AsyncGenerator, Sequence
from typing import Any, Final
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext

from starlette.datastructures import Headers
from starlette.websockets import WebSocket

from bast import policies
from bast._client import client_address, parse_trusted
from bast._context import Actor, open_context
from bast.actions import ActionSpec
from bast.cors import CorsConfig, url_origin
from bast.doors import audit_refused_caller, has_organization, organizations_disabled, run_caller_steps
from bast.hooks import Caller, get_hooks
from bast.errors import BastError, NotFound, PolicyDenied
from bast.realtime import CloseCode
from bast.realtime.broker import Broker, MemoryBroker, RedisBroker
from bast.realtime.channels import RECORD_CHANNEL, topic_policy
from bast.realtime.connection import CONNECT_SPEC, Connection
from bast.realtime.hub import Hub
from bast.realtime.protocol import push
from bast.serialization import dumps
from bast.rest import error_body, json_response
from bast.settings import Settings

logger = logging.getLogger("bast.realtime")

_DELIVERY_TIMEOUT: Final = 10.0
"""Seconds one publication's delivery may take before it is abandoned (a stuck re-read must not stop every
push in the process)."""

_INBOX_SIZE: Final = 10_000
"""Publications waiting for delivery in this process, at most; one more is dropped (and logged)."""


class Realtime:
    """What the door needs while the app runs (one per built app; see the module docstring)."""

    def __init__(self, settings: Settings, specs: Sequence[ActionSpec], cors: CorsConfig | None) -> None:
        self.settings = settings
        self.specs: dict[str, ActionSpec] = {spec.name: spec for spec in specs}
        self.hub = Hub(settings.realtime_max_connections_per_user)
        self.live: set[Connection] = set()
        """Every connection being served, authenticated or not."""
        self._cors = cors
        self._trusted = parse_trusted(settings.trusted_proxies)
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
        self._worker: asyncio.Task[None] | None = None
        self.stopping = False
        """Shutting down: a new connection is accepted and closed 1001 at once (a client sees why)."""

    def origin_allowed(self, origin: str | None) -> bool:
        """A browser's `Origin` must be the app's own (`APP_URL`) or one CORS allows; no `Origin` (not a
        browser) is allowed. Cross-site WebSocket hijacking is a page on another site opening a socket with the
        user's ambient credentials: the door takes none, but the check still refuses such a page."""
        if origin is None:
            return True
        if self._origin is not None and url_origin(origin) == self._origin:
            return True
        # Only origins CORS names: `*` lets any page read responses that carry no credential, but it must not
        # let any page open a socket (as the MCP door, which allows only its own origin).
        return self._cors is not None and self._cors.allows(origin) and not self._cors.any_origin

    def client_address(self, peer: str | None, headers: Headers) -> str | None:
        """The client's address behind `TRUSTED_PROXIES`, as the rate limiter reads it."""
        return client_address(peer, headers, self._trusted)

    async def resolve(self, headers: Headers) -> Caller:
        """The caller `headers` stand for, as the doors resolve one for an action that is not public, in a
        request session of its own (with `database`)."""
        if has_organization(headers, self.settings) and "organizations" not in get_hooks().features:
            raise organizations_disabled(self.settings)
        hooks = get_hooks()
        if not hooks.callers:
            return Caller()
        provider = hooks.session
        session: AbstractAsyncContextManager[None] = nullcontext() if provider is None else provider.request()
        async with session:
            try:
                return await run_caller_steps(CONNECT_SPEC, headers)
            except BastError as exc:
                await audit_refused_caller(CONNECT_SPEC, headers, self.settings, exc, "websocket")
                raise

    # --- channels --------------------------------------------------------------------------------------

    async def check_subscribe(self, channel: str, actor: Actor, organization_id: int | None) -> None:
        """Raise NotFound for a channel that does not exist (or a record `actor` cannot see in the
        organization), PolicyDenied for one its policy refuses `actor`."""
        policy = topic_policy(channel)
        if policy is not None:
            await policies.check(policy, actor, None)
            return
        matched = RECORD_CHANNEL.match(channel)
        spec = self._records.get(matched.group(1)) if matched else None
        if matched is None or spec is None or spec.resource is None:
            raise NotFound("Unknown channel")
        async with open_context(
            actor=actor, org=organization_id, via="websocket", label="realtime.subscribe",
            defer_events=True, read_only=True, audit_writes=False,
        ):
            record = await spec.resource.where(id=int(matched.group(2))).first()
            if record is None:
                raise NotFound()
            await policies.check(spec.policy, actor, record)

    async def receive(self, published: dict[str, Any]) -> None:
        """A broker message for this process: a re-check is done at once; a publication waits its turn. One
        task delivers them, one at a time, in the order received, so pushes keep their order and a burst
        never holds more than one database session for re-reads."""
        if published.get("kind") == "recheck":
            self._recheck(published)
            return
        try:
            self._inbox.put_nowait(published)
        except asyncio.QueueFull:
            logger.warning("Realtime delivery is %d publications behind: one was dropped", _INBOX_SIZE)
            return
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._deliver_all())

    async def _deliver_all(self) -> None:
        while True:
            published = await self._inbox.get()
            try:
                await asyncio.wait_for(self.deliver(published), _DELIVERY_TIMEOUT)
            except TimeoutError:
                logger.warning("Delivering a realtime publication took over %.0f s: abandoned", _DELIVERY_TIMEOUT)
            except Exception:
                logger.exception("Delivering a realtime publication failed")

    async def deliver(self, published: dict[str, Any]) -> None:
        """Hand a broker message to this process's connections: those in exactly its organization subscribed
        to its channel; a record re-read per receiver group (see the module docstring)."""
        if published.get("kind") == "recheck":
            self._recheck(published)
            return
        organization, channel, event = published.get("organization"), published["channel"], published["event"]
        receivers = [
            connection
            for connection in self.hub.connections()
            if channel in connection.subscriptions and connection.caller.organization_id == organization
            and not connection.closing
        ]
        if not receivers:
            return
        if published["kind"] == "topic":
            _send(receivers, channel, push(channel, event, dumps(published.get("data"))))
            return
        if event == "deleted":
            _send(receivers, channel, push(channel, event, dumps({"id": published["id"]})))
            return
        spec = self._records.get(published["model"])
        if spec is None or spec.resource is None:
            return
        groups: dict[tuple[Actor, int | None], list[Connection]] = {}
        for connection in receivers:
            groups.setdefault((connection.caller.actor, organization), []).append(connection)
        for (actor, org), members in groups.items():
            try:
                body = await self._read_as(spec, actor, org, published["id"])
            except Exception:
                logger.exception("Re-reading a published %s record for its subscribers failed", published["model"])
                continue
            if body is None:
                continue
            _send(members, channel, push(channel, event, body))  # still subscribed, after the re-read

    def _recheck(self, published: dict[str, Any]) -> None:
        """Re-check, now, this process's connections of the actor a credential change names (in the
        organization it names, when it names one)."""
        actor_type, actor_id = published.get("actor_type"), published.get("actor_id")
        if not isinstance(actor_type, str) or not isinstance(actor_id, str):
            return
        organization = published.get("organization")
        for connection in self.hub.of_actor(actor_type, actor_id):
            if organization is None or connection.caller.organization_id == organization:
                connection.recheck_soon(force=True)

    async def _read_as(self, spec: ActionSpec, actor: Actor, org: int | None, record_id: int) -> bytes | None:
        """The record rendered as `actor` in `org` would get it from the `get` action; None when they cannot."""
        assert spec.resource is not None
        async with open_context(
            actor=actor, org=org, via="websocket", label="realtime.push",
            defer_events=True, read_only=True, audit_writes=False,
        ):
            record = await spec.resource.where(id=record_id).first()
            if record is None:
                return None
            try:
                await policies.check(spec.policy, actor, record)
            except PolicyDenied:
                return None
            return dumps(record)

    def recheck_soon(self, connection: Connection) -> None:
        """Check `connection`'s caller again soon (a call was refused as it: the credential may be gone)."""
        connection.recheck_soon()

    async def endpoint(self, websocket: WebSocket) -> None:
        if not self.origin_allowed(websocket.headers.get("origin")):
            if "websocket.http.response" in websocket.scope.get("extensions", {}):
                await websocket.send_denial_response(json_response(error_body("forbidden", "Origin not allowed"), 403))
            else:
                await websocket.close(code=CloseCode.FORBIDDEN)  # before accept: the server answers 403
            return
        connection = Connection(websocket, self)
        self.live.add(connection)
        if self.stopping:  # accepted, then closed 1001 at once: a code a client can tell from a refusal
            connection.close_soon(CloseCode.GOING_AWAY, "Server shutting down")
        try:
            await connection.serve()
        finally:
            self.live.discard(connection)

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


def _send(connections: list[Connection], channel: str, data: bytes) -> None:
    """Queue `data` to each of `connections` still subscribed to `channel` now."""
    for connection in connections:
        if channel in connection.subscriptions:
            connection.send(data)
