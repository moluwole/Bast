"""The realtime door's process-wide state: the settings, the served actions, the connections (`Hub`), and the
endpoint itself, built by the `realtime` feature when the app is."""

import asyncio
import logging
from collections.abc import AsyncGenerator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext

from starlette.datastructures import Headers
from starlette.websockets import WebSocket

from bast._client import client_address, parse_trusted
from bast.actions import ActionSpec
from bast.cors import CorsConfig, url_origin
from bast.doors import has_organization, organizations_disabled, run_caller_steps
from bast.hooks import Caller, get_hooks
from bast.realtime import CloseCode
from bast.realtime.connection import CONNECT_SPEC, Connection
from bast.realtime.hub import Hub
from bast.rest import error_body, json_response
from bast.settings import Settings

logger = logging.getLogger("bast.realtime")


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
            return await run_caller_steps(CONNECT_SPEC, headers)

    def recheck_soon(self, connection: Connection) -> None:
        """Check `connection`'s caller again now (a call was refused as it: the credential may be gone)."""

    async def endpoint(self, websocket: WebSocket) -> None:
        if not self.origin_allowed(websocket.headers.get("origin")):
            if "websocket.http.response" in websocket.scope.get("extensions", {}):
                await websocket.send_denial_response(json_response(error_body("forbidden", "Origin not allowed"), 403))
            else:
                await websocket.close(code=CloseCode.FORBIDDEN)  # before accept: the server answers 403
            return
        connection = Connection(websocket, self)
        self.live.add(connection)
        try:
            await connection.serve()
        finally:
            self.live.discard(connection)

    async def shut_down(self, timeout: float = 5.0) -> None:
        """Close every connection 1001 and wait (at most `timeout` seconds) for them to finish."""
        for connection in list(self.live):
            connection.close_soon(CloseCode.GOING_AWAY, "Server shutting down")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while self.live and loop.time() < deadline:
            await asyncio.sleep(0.01)

    @asynccontextmanager
    async def lifespan(self) -> AsyncGenerator[None]:
        try:
            yield
        finally:
            await self.shut_down()
