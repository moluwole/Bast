"""The MCP door: the app's marked actions served as tools over Streamable HTTP at `bast.mcp.PATH`.

Built on the official SDK's low-level server (raw JSON Schemas, Bast's own handlers), stateless, with
JSON responses; the SDK does not validate arguments (the pipeline does). `tools/list` answers every
marked action's definition (`bast.mcp.tools.tool_definitions`), to every caller. `tools/call` does what
the REST door does for a request (`bast.rest.handle`), in the same order: one request session (with the
`database` feature), the caller from the request's headers (the MCP door's caller steps,
`Hooks.tool_callers`, else `Hooks.callers`), then `run_served(..., via="tool")` (`run_action` inside the
action middleware, see `bast.middleware`), whose result is the
JSON REST would send, as one text item. Errors come back as tool errors (`isError`) holding REST's
error body: a client error with its code and safe details, `busy` as it is, anything else as
`internal_error` with no message of its own, logged on the `bast.mcp` logger.

Before the SDK, in order, the door itself answers:
- a request whose `Origin` header is not the origin of `Settings.app_url`: 403 `forbidden` (REST's error
  body). A request with no `Origin` (any client but a browser) goes on; the Host is not checked.
- any method but POST: 405 with `Allow: POST`. It is stateless and never pushes, so the SDK's standalone
  event stream (a GET, which its legacy path would hold open, carrying nothing) and session deletion (a
  DELETE) have nothing to serve.
- with the `oauth` feature, a request with no credentials at all, or with an OAuth access token that is
  unknown, has the wrong secret or is expired (`bast.oauth.step.needs_sign_in`): 401 `unauthenticated`
  (REST's error body) with `WWW-Authenticate` pointing at the protected-resource metadata
  (`bast.oauth.metadata.challenge`), so the client signs in. Every request, `initialize` and `tools/list`
  too: with the feature on, an anonymous client cannot use the door, even for public actions.
- a request while the SDK's session manager is not running (the app served without its lifespan): 503
  `unavailable`, logged.
- a body over `REQUEST_MAX_BYTES` (the app's body cap, `bast.body_limit`; 1 MiB by default): 413 with a
  fixed JSON-RPC error, -32600 "Request body too large" with `{"code": "too_large", "max_bytes": N}` (the code
  as `ERROR_CODES` shows it) as its data, refused on its `Content-Length` before a byte is read or the moment it
  passes the cap. A body that is not JSON: a fixed -32700 "Parse error"; one that is not a single, well-formed JSON-RPC request or notification object: a
  fixed -32600 "Invalid Request" (both 400, echoing nothing: the SDK's legacy path quotes the input).

The caller's headers reach the call handler on the SDK's per-request context (`ctx.request`, the HTTP
request the message came in), on the 2026-07-28 path and the handshake-era one alike.

The SDK's session manager runs once and must be running before it serves: the door's `lifespan()`
(entered by the app's lifespan, `Hooks.lifespans`) builds a fresh one each time the app starts.
"""

import logging
from collections import deque
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext
from typing import Any, Final, cast

from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp, StreamableHTTPSessionManager
from mcp.types import CallToolRequestParams, CallToolResult, ListToolsResult, PaginatedRequestParams, TextContent, Tool
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from bast import _json
from bast.actions import ActionSpec, runs_with
from bast.cors import url_origin
from bast.doors import audit_refused_caller, error_details, resolve_caller, retry_after, run_served
from bast.errors import AiUnavailable, BastError, Busy, RateLimitUnavailable, TooLarge, logged, public_code
from bast.hooks import get_hooks
from bast.json_depth import too_deep
from bast.mcp.tools import declares_output_schema, tool_definitions
from bast.rest import error_body, json_response
from bast.serialization import renderer_of
from bast.settings import Settings

logger = logging.getLogger("bast.mcp")

_INTERNAL_MESSAGE: Final = "Internal server error"
_UNAVAILABLE_MESSAGE: Final = "Service unavailable"
_PARSE_ERROR: Final = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
_INVALID_REQUEST: Final = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}

type _Ctx = ServerRequestContext[dict[str, Any]]


class McpDoor:
    """The ASGI app served at `bast.mcp.PATH` (a class instance, so Starlette's `Route` treats it as an
    ASGI app, not a request handler). It serves only while `lifespan()` is entered, and only POST:
    any other method is answered 405 here, never reaching the SDK."""

    def __init__(self, specs: Sequence[ActionSpec], settings: Settings) -> None:
        self._tools: list[Tool] = tool_definitions(specs)  # computed once, at build
        self._settings = settings
        self._origin = url_origin(settings.app_url)  # the only Origin a browser request may carry
        self._endpoint: ASGIApp | None = None

    @asynccontextmanager
    async def lifespan(self) -> AsyncGenerator[None]:
        """Run a fresh SDK session manager while entered (one runs once only, and an app may start again)."""
        # The SDK's own limit never binds: the app's body cap (REQUEST_MAX_BYTES) refuses first.
        manager = StreamableHTTPSessionManager(
            app=self._server(), json_response=True, stateless=True, max_request_body_size=self._settings.request_max_bytes
        )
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
            # The caller's headers from the request this message came in (the transport attaches it to the
            # message, on the 2026-07-28 path and the legacy one alike: tests/mcp/test_sdk_surface.py).
            request = ctx.request
            if not isinstance(request, Request):
                raise RuntimeError("The MCP door got a tool call without its HTTP request")
            client = request.client.host if request.client else None
            arguments = params.arguments
            exact = request.scope.get(_EXACT_ARGUMENTS)
            if exact is not None and exact[0] == params.name:  # the same arguments, a decimal sent as a number exact
                arguments = exact[1]
            return await call_tool(params.name, arguments, request.headers, settings, client)

        # `get_tool_input_schema` answering None: the SDK never looks the schema up to check arguments.
        return Server(
            settings.app_name,
            on_list_tools=on_list_tools,
            on_call_tool=on_call_tool,
            get_tool_input_schema=lambda name: None,
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        origin = Headers(scope=scope).get("origin")
        if origin is not None and (self._origin is None or url_origin(origin) != self._origin):
            # A browser page on another origin (DNS rebinding, a malicious page aimed at a local app): refused
            # before anything else, failing closed: with no origin of its own (APP_URL not an http(s) URL with a
            # host) the app matches no Origin at all. A request with no Origin (any non-browser client) is served.
            await json_response(error_body("forbidden", "Origin not allowed"), 403)(scope, receive, send)
            return
        if scope["method"] != "POST":
            await Response(status_code=405, headers={"Allow": "POST"})(scope, receive, send)
            return
        if "oauth" in get_hooks().features and await _needs_sign_in(scope):
            from bast.oauth.metadata import challenge

            body = error_body("unauthenticated", "Sign in required")
            await json_response(body, 401, headers={"WWW-Authenticate": challenge(self._settings)})(scope, receive, send)
            return
        endpoint = self._endpoint
        if endpoint is None:
            logger.error("The MCP door is not running: serve the app with its lifespan (ASGI lifespan events)")
            await json_response(error_body("unavailable", _UNAVAILABLE_MESSAGE), 503)(scope, receive, send)
            return
        # The envelope check, then the SDK with the same bytes. The body is read under the app's body cap
        # (`bast.body_limit`, REQUEST_MAX_BYTES): past it, a 413 JSON-RPC error before the SDK sees anything.
        try:
            await _checked(endpoint, scope, receive, send, self._settings.request_max_json_depth)
        except TooLarge as exc:
            await json_response(_too_large(exc), 413)(scope, receive, send)


async def _needs_sign_in(scope: Scope) -> bool:
    """`bast.oauth.step.needs_sign_in` for the request's headers (imported here: only with `oauth`)."""
    from bast.oauth.step import needs_sign_in

    return await needs_sign_in(Headers(scope=scope))


async def _checked(endpoint: ASGIApp, scope: Scope, receive: Receive, send: Send, max_depth: int) -> None:
    """Read the whole body; answer a body that is not one JSON-RPC request or notification object, or one
    nested more than `max_depth` deep (`REQUEST_MAX_JSON_DEPTH`), with a fixed error (the SDK's legacy path
    would echo the input, and its validator's version, back); hand anything else to `endpoint` as it came."""
    messages: list[Message] = []
    while True:
        message = await receive()
        messages.append(message)
        if message["type"] != "http.request" or not message.get("more_body", False):
            break
    body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.request")
    rejection, message = _envelope(body, max_depth)
    if rejection is not None:
        await json_response(rejection, 400)(scope, receive, send)
        return
    exact: tuple[str, Any] | None = None
    refusal: dict[str, Any] | None = None
    try:
        exact = _exact_arguments(body, message)
    except _json.JSONTooCostly:
        refusal = _too_costly(message)
    except _json.JSONDecodeError:  # never (it refuses what `loads` refuses, and `loads` read the body): no 500 if so
        refusal = _PARSE_ERROR
    if refusal is not None:  # outside the handler: the error is not kept
        await json_response(refusal, 400)(scope, receive, send)
        return
    if exact is not None:
        scope = {**scope, _EXACT_ARGUMENTS: exact}
    replay = deque(messages)

    async def replayed() -> Message:
        return replay.popleft() if replay else await receive()

    await endpoint(scope, replayed, send)


def _too_large(exc: TooLarge) -> dict[str, Any]:
    """The JSON-RPC error for a body over the cap: Invalid Request, its data naming `too_large` and the cap."""
    return {
        "jsonrpc": "2.0",
        "id": None,
        "error": {
            "code": -32600,
            "message": "Request body too large",
            "data": {"code": public_code(exc.code), "max_bytes": exc.max_bytes},
        },
    }


def _too_costly(message: dict[str, object] | None) -> dict[str, Any]:
    """The JSON-RPC error for arguments too costly to read exactly (`bast._json.JSONTooCostly`): Invalid params, its
    data naming `validation_error`, under the request's id (the envelope check took it: a string or an integer)."""
    return {
        "jsonrpc": "2.0",
        "id": None if message is None else message.get("id"),
        "error": {
            "code": -32602,
            "message": _json.TOO_COSTLY_MESSAGE,
            "data": {"code": public_code("validation_error")},
        },
    }


def _too_deep(max_depth: int) -> dict[str, Any]:
    """The JSON-RPC error for a body nested past the cap: Parse error, its data naming `bad_request` and the cap."""
    return {
        "jsonrpc": "2.0",
        "id": None,
        "error": {
            "code": -32700,
            "message": "Parse error",
            "data": {"code": public_code("bad_request"), "max_depth": max_depth},
        },
    }


def _envelope(body: bytes, max_depth: int) -> tuple[dict[str, Any] | None, dict[str, object] | None]:
    """The fixed JSON-RPC error for a body that is not JSON (-32700) or not one well-formed request or
    notification object (-32600: a batch, a response, a method that is not a string, an id that is
    neither a string nor an integer, params that are not an object), or None and the message, for a body to
    serve. A body nested past `max_depth` is refused before it is decoded (-32700, `_too_deep`)."""
    if too_deep(body, max_depth):
        return _too_deep(max_depth), None
    try:
        decoded: object = _json.loads(body)
    except _json.JSONDecodeError:
        return _PARSE_ERROR, None
    if not isinstance(decoded, dict):
        return _INVALID_REQUEST, None
    message = cast(dict[str, object], decoded)
    if message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        return _INVALID_REQUEST, None
    if "id" in message and (isinstance(message["id"], bool) or not isinstance(message["id"], str | int)):
        return _INVALID_REQUEST, None
    if message.get("params") is not None and not isinstance(message["params"], dict):
        return _INVALID_REQUEST, None
    return None, message


_EXACT_ARGUMENTS: Final = "bast.mcp.exact_arguments"
"""The scope key under which a `tools/call` of a tool whose input holds a `Decimal` carries its tool's name and its
arguments read exactly (`_exact_arguments`), for `on_call_tool`, which gets them from the SDK read through floats."""


def _exact_arguments(body: bytes, message: dict[str, object] | None) -> tuple[str, Any] | None:
    """For a `tools/call` of a tool whose input holds a `Decimal` (`ActionSpec.takes_decimal`), the tool's name and
    its arguments, read again from `body` with each number's text kept and settled for the tool's input
    (`bast._json.exact_input`), so a decimal sent as a number is exact; None for any other message, which pays
    nothing more. `JSONTooCostly` for arguments too costly to read so (`bast._json._EXACT_MOST`): refused, never
    read through a float."""
    if message is None or message.get("method") != "tools/call":
        return None
    params = cast(dict[str, object], message.get("params") or {})
    name = params.get("name")
    if not isinstance(name, str):
        return None
    spec = _tool(name)
    if spec is None or not spec.takes_decimal:
        return None
    exact: object = _json.loads(body, exact_fractions=True)  # refuses no body `loads` read, unless too costly
    arguments = cast(dict[str, object], cast(dict[str, object], exact)["params"]).get("arguments")
    if not isinstance(arguments, dict):
        return None
    return (name, cast(dict[str, Any], _json.exact_input(spec.input_model, arguments)))


def build_mcp_app(specs: Sequence[ActionSpec], settings: Settings) -> McpDoor:
    """The MCP door's ASGI app for the marked actions among `specs`; enter its `lifespan()` before it serves."""
    return McpDoor(specs, settings)


async def call_tool(
    name: str, arguments: Mapping[str, Any] | None, headers: Headers, settings: Settings, client: str | None = None
) -> CallToolResult:
    """Run the tool `name` with `arguments` for the caller `headers` present, as the REST door runs an
    action for a request; the result (or the error) as a tool result. `client`: the client's address, for
    the action middleware. A BaseException (a cancellation) propagates."""
    spec = _tool(name)
    if spec is None:
        return _error(error_body("not_found", "Unknown tool"))
    provider = get_hooks().session
    session: AbstractAsyncContextManager[None] = nullcontext() if provider is None else provider.request(read_only=not spec.mutates)
    try:
        async with session:
            return await _call(spec, arguments, headers, settings, client)
    except BastError as exc:
        return _bast_error(exc, spec.name)
    except Exception as exc:
        logger.exception("Unhandled error in tool %s", spec.name, extra=logged(exc, via="tool", action=spec.name))
        return _internal_error()


async def _call(
    spec: ActionSpec, arguments: Mapping[str, Any] | None, headers: Headers, settings: Settings, client: str | None
) -> CallToolResult:
    try:
        try:
            caller = await resolve_caller(spec, headers, settings, steps=get_hooks().tool_callers, raw_input=arguments)
        except BastError as exc:
            await audit_refused_caller(spec, headers, settings, exc, "tool", raw_input=arguments, client=client)
            raise
        body: bytes = await run_served(
            spec, arguments or {}, caller, via="tool", headers=headers, client=client, render=renderer_of(spec)
        )
        # (`loads_exact` keeps an int beyond 64 bits exact, where `loads` reads it as a float: the structured
        # content is the same JSON as the text item)
        structured = _json.loads_exact(body) if declares_output_schema(spec) else None
        return CallToolResult(content=[TextContent(type="text", text=body.decode())], structured_content=structured)
    except BastError as exc:
        return _bast_error(exc, spec.name)
    except Exception as exc:
        logger.exception("Unhandled error in tool %s", spec.name, extra=logged(exc, via="tool", action=spec.name))
        return _internal_error()


def _tool(name: str) -> ActionSpec | None:
    """The marked action served as the tool `name` (`Hooks.tools`: only what the app serves), if there is one (`check_tools` refused at startup
    every marked action the app cannot serve; an `internal` one is refused here again, in depth)."""
    hooks = get_hooks()
    spec = hooks.tools.get(name)
    if spec is None or not spec.tool or spec.internal or not runs_with(spec, hooks.features):
        return None
    return spec


def _bast_error(exc: BastError, tool: str) -> CallToolResult:
    """REST's error body for `exc` as a tool error: a server-side error never shows its message; Busy
    is answered as it is (the client may retry) and logged without a traceback."""
    if isinstance(exc, Busy):
        if not isinstance(exc, RateLimitUnavailable | AiUnavailable):  # the limiter and `bast.ai` log their own outages
            logger.warning("Tool %s: the database was busy (a lock wait or a statement timed out)", tool)
        wait = retry_after(exc)  # REST's Retry-After; none when a model outage did not say when
        return _error(error_body(exc.code, exc.message, {"retry_after": wait} if wait is not None else None))
    if exc.status >= 500:
        logger.error("Server error in tool %s", tool, exc_info=exc, extra=logged(exc, via="tool", action=tool))
        return _internal_error()
    return _error(error_body(exc.code, exc.message, error_details(exc)))


def _internal_error() -> CallToolResult:
    return _error(error_body("internal_error", _INTERNAL_MESSAGE))


def _error(content: dict[str, Any]) -> CallToolResult:
    return CallToolResult(is_error=True, content=[TextContent(type="text", text=_json.dumps(content).decode())])
