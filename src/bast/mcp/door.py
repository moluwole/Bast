"""The MCP door: the app's marked actions served as tools over Streamable HTTP at `bast.mcp.PATH`.

Built on the official SDK's low-level server (raw JSON Schemas, Bast's own handlers), stateless, with
JSON responses; the SDK does not validate arguments (the pipeline does). `tools/list` answers every
marked action's definition (`bast.mcp.tools.tool_definitions`), to every caller. `tools/call` does what
the REST door does for a request (`bast.rest.handle`), in the same order: one request session (with the
`database` feature), the caller from the request's headers (the MCP door's caller steps,
`Hooks.tool_callers`, else `Hooks.callers`), then `run_action(..., via="tool")`, whose result is the
JSON REST would send, as one text item. Errors come back as tool errors (`isError`) holding REST's
error body: a client error with its code and safe details, `busy` as it is, anything else as
`internal_error` with no message of its own, logged on the `bast.mcp` logger.

Only POST reaches the SDK: the door answers any other method itself, 405 with `Allow: POST`. It is
stateless and never pushes, so the SDK's standalone event stream (a GET, which its legacy path would
hold open, carrying nothing) and session deletion (a DELETE) have nothing to serve.

The SDK's session manager runs once and must be running before it serves: the door's `lifespan()`
(entered by the app's lifespan, `Hooks.lifespans`) builds a fresh one each time the app starts.
"""

import logging
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext
from contextvars import ContextVar
from typing import Any, Final

import orjson
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp, StreamableHTTPSessionManager
from mcp.types import CallToolRequestParams, CallToolResult, ListToolsResult, PaginatedRequestParams, TextContent, Tool
from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

from bast import actions
from bast.actions import ActionSpec, runs_with
from bast.doors import audit_refused_caller, error_details, resolve_caller
from bast.errors import BastError, Busy
from bast.hooks import get_hooks
from bast.mcp.tools import tool_definitions
from bast.pipeline import run_action
from bast.rest import error_body
from bast.serialization import dumps
from bast.settings import Settings

logger = logging.getLogger("bast.mcp")

_INTERNAL_MESSAGE: Final = "Internal server error"

_request_headers: ContextVar[Headers] = ContextVar("bast_mcp_request_headers")
"""The headers of the HTTP request the SDK is handling, for the call handler (set by `McpDoor`)."""

type _Ctx = ServerRequestContext[dict[str, Any]]


class McpDoor:
    """The ASGI app served at `bast.mcp.PATH` (a class instance, so Starlette's `Route` treats it as an
    ASGI app, not a request handler). It serves only while `lifespan()` is entered, and only POST:
    any other method is answered 405 here, never reaching the SDK."""

    def __init__(self, specs: Sequence[ActionSpec], settings: Settings) -> None:
        self._tools: list[Tool] = tool_definitions(specs)  # computed once, at build
        self._settings = settings
        self._endpoint: ASGIApp | None = None

    @asynccontextmanager
    async def lifespan(self) -> AsyncGenerator[None]:
        """Run a fresh SDK session manager while entered (one runs once only, and an app may start again)."""
        manager = StreamableHTTPSessionManager(app=self._server(), json_response=True, stateless=True)
        async with manager.run():
            self._endpoint = StreamableHTTPASGIApp(manager)
            try:
                yield
            finally:
                self._endpoint = None

    def _server(self) -> Server[dict[str, Any]]:
        tools, settings = self._tools, self._settings

        async def on_list_tools(ctx: _Ctx, params: PaginatedRequestParams | None) -> ListToolsResult:
            return ListToolsResult(tools=tools)

        async def on_call_tool(ctx: _Ctx, params: CallToolRequestParams) -> CallToolResult:
            return await call_tool(params.name, params.arguments, _request_headers.get(), settings)

        # `get_tool_input_schema` answering None: the SDK never looks the schema up to check arguments.
        return Server(
            settings.app_name,
            on_list_tools=on_list_tools,
            on_call_tool=on_call_tool,
            get_tool_input_schema=lambda name: None,
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["method"] != "POST":
            await Response(status_code=405, headers={"Allow": "POST"})(scope, receive, send)
            return
        endpoint = self._endpoint
        if endpoint is None:
            raise RuntimeError("The MCP door is not running: serve the app with its lifespan (ASGI lifespan events)")
        token = _request_headers.set(Headers(scope=scope))
        try:
            await endpoint(scope, receive, send)
        finally:
            _request_headers.reset(token)


def build_mcp_app(specs: Sequence[ActionSpec], settings: Settings) -> McpDoor:
    """The MCP door's ASGI app for the marked actions among `specs`; enter its `lifespan()` before it serves."""
    return McpDoor(specs, settings)


async def call_tool(
    name: str, arguments: Mapping[str, Any] | None, headers: Headers, settings: Settings
) -> CallToolResult:
    """Run the tool `name` with `arguments` for the caller `headers` present, as the REST door runs an
    action for a request; the result (or the error) as a tool result. A BaseException (a cancellation)
    propagates."""
    spec = _tool(name)
    if spec is None:
        return _error(error_body("not_found", "Unknown tool"))
    provider = get_hooks().session
    session: AbstractAsyncContextManager[None] = nullcontext() if provider is None else provider.request()
    try:
        async with session:
            return await _call(spec, arguments, headers, settings)
    except BastError as exc:
        return _bast_error(exc, spec.name)
    except Exception:
        logger.exception("Unhandled error in tool %s", spec.name)
        return _internal_error()


async def _call(
    spec: ActionSpec, arguments: Mapping[str, Any] | None, headers: Headers, settings: Settings
) -> CallToolResult:
    try:
        try:
            caller = await resolve_caller(spec, headers, settings, steps=get_hooks().tool_callers)
        except BastError as exc:
            await audit_refused_caller(spec, headers, settings, exc, "tool")
            raise
        body: bytes = await run_action(
            spec,
            arguments or {},
            actor=caller.actor,
            organization_id=caller.organization_id,
            via="tool",
            render=dumps,
        )
        return CallToolResult(content=[TextContent(type="text", text=body.decode())])
    except BastError as exc:
        return _bast_error(exc, spec.name)
    except Exception:
        logger.exception("Unhandled error in tool %s", spec.name)
        return _internal_error()


def _tool(name: str) -> ActionSpec | None:
    """The marked action served as the tool `name`, if there is one (`check_tools` refused at startup
    every marked action the app cannot serve)."""
    spec = actions.registry.get(name)
    if spec is None or not spec.tool or not runs_with(spec, get_hooks().features):
        return None
    return spec


def _bast_error(exc: BastError, tool: str) -> CallToolResult:
    """REST's error body for `exc` as a tool error: a server-side error never shows its message; Busy
    is answered as it is (the client may retry) and logged without a traceback."""
    if isinstance(exc, Busy):
        logger.warning("Tool %s: the database was busy (lock wait timed out)", tool)
        return _error(error_body(exc.code, exc.message, {"retry_after": exc.retry_after}))  # REST's Retry-After
    if exc.status >= 500:
        logger.error("Server error in tool %s", tool, exc_info=exc)
        return _internal_error()
    return _error(error_body(exc.code, exc.message, error_details(exc)))


def _internal_error() -> CallToolResult:
    return _error(error_body("internal_error", _INTERNAL_MESSAGE))


def _error(content: dict[str, Any]) -> CallToolResult:
    return CallToolResult(is_error=True, content=[TextContent(type="text", text=orjson.dumps(content).decode())])
