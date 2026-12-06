"""The realtime door's process-wide state: the settings, the served actions, the connections (`Hub`), and the
endpoint itself, built by the `realtime` feature when the app is."""

import asyncio
import logging
from collections.abc import AsyncGenerator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext

from starlette.datastructures import Headers
from starlette.websockets import WebSocket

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
        self._cors = cors
        self._origin = url_origin(settings.app_url)

    def origin_allowed(self, origin: str | None) -> bool:
        """A browser's `Origin` must be the app's own (`APP_URL`) or one CORS allows; no `Origin` (not a
        browser) is allowed. Cross-site WebSocket hijacking is a page on another site opening a socket with the
        user's ambient credentials: the door takes none, but the check still refuses such a page."""
        if origin is None:
            return True
        if self._origin is not None and url_origin(origin) == self._origin:
            return True
        return self._cors is not None and self._cors.allows(origin)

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

    async def endpoint(self, websocket: WebSocket) -> None:
        if not self.origin_allowed(websocket.headers.get("origin")):
            if "websocket.http.response" in websocket.scope.get("extensions", {}):
                await websocket.send_denial_response(json_response(error_body("forbidden", "Origin not allowed"), 403))
            else:
                await websocket.close(code=CloseCode.FORBIDDEN)  # before accept: the server answers 403
            return
        await Connection(websocket, self).serve()

    @asynccontextmanager
    async def lifespan(self) -> AsyncGenerator[None]:
        try:
            yield
        finally:
            for connection in self.hub.connections():
                connection.close_soon(CloseCode.GOING_AWAY, "Server shutting down")
            await asyncio.sleep(0)
